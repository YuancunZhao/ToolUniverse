"""A verified lookup miss is receipted as typed ``not_found`` observations.

`gnomad_get_variant_populations(include_frequency_evidence=true)` stores every
observation under a content id. Until now a miss returned before any
observation was built, so a caller who asked for evidence got none for the one
answer that most needs a receipt. These tests cover the miss receipt with HTTP
mocked, so nothing here reaches gnomAD:

* one typed ``not_found`` observation per applicable callset, ``ac``/``an``/
  ``af`` null, stored under its content id and reloadable by it;
* written only for the one outcome that earns it -- the positive control
  passed and gnomAD's answer to the business query was an explicit miss;
* never written for a 429, a transport or service failure, an unreadable or
  mixed answer, a refused query or a failed control, and never on a refresh
  that fails, where the prior observation is kept as before;
* never served back by ``observation_id``: a stored miss is a fact about one
  lookup, so handing one in asks gnomAD again;
* never a frequency: the shared gates refuse it as one.
"""

import json

import pytest
import requests

from tooluniverse.frequency_evidence import (
    evaluate_frequency_rule,
    generic_observation_problem,
    load_frequency_observation,
    parse_frequency_rule,
)
from tooluniverse.gnomad_tool import (
    GNOMAD_SELF_TEST_CACHE,
    gnomADGetVariantPopulations,
)

pytestmark = pytest.mark.unit

ENDPOINT = "https://gnomad.broadinstitute.org/api"
SCHEMA_URL = (
    "https://github.com/broadinstitute/gnomad-browser/blob/main/"
    "graphql-api/src/graphql/types/variant.graphql"
)
TOOL_CONFIG = {
    "type": "gnomADGetVariantPopulations",
    "name": "gnomad_get_variant_populations",
    "parameter": {
        "type": "object",
        "properties": {"variant_id": {"type": "string"}},
        "required": ["variant_id"],
    },
}
CONTROL_ID = "1-169549811-C-T"
CONTROL_RSID = "rs6025"
MISS = {"errors": [{"message": "Variant not found"}], "data": {"variant": None}}
# gnomAD's own wording for a refusal that is not a miss.
BACKEND = {"errors": [{"message": "backend failure"}], "data": {"variant": None}}


class _Response:
    def __init__(self, payload, status_code=200, retry_after=None, text=""):
        self.payload = payload
        self.status_code = status_code
        self.url = ENDPOINT
        self.text = text
        self.headers = {}
        if retry_after is not None:
            self.headers["Retry-After"] = retry_after

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(str(self.status_code), response=self)

    def json(self):
        return self.payload


def _control(rsid=CONTROL_RSID):
    return {
        "data": {
            "variant": {
                "variant_id": CONTROL_ID,
                "reference_genome": "GRCh38",
                "chrom": "1",
                "pos": 169549811,
                "ref": "C",
                "alt": "T",
                "rsid": rsid,
            }
        }
    }


def _prime_control(dataset="gnomad_r4", assembly="GRCh38"):
    """Remember a passed control check, so a lookup is one business call."""
    GNOMAD_SELF_TEST_CACHE.store((ENDPOINT, dataset, assembly), {"passed": True})


@pytest.fixture(autouse=True)
def _observation_dir(tmp_path, monkeypatch):
    directory = tmp_path / "observations"
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(directory))
    return directory


@pytest.fixture(autouse=True)
def _control_cache():
    """The control cache is module level; keep its state out of other tests."""
    GNOMAD_SELF_TEST_CACHE.clear()
    yield
    GNOMAD_SELF_TEST_CACHE.clear()


def _scripted(scripts, monkeypatch, config=TOOL_CONFIG):
    """A tool whose transport replays ``scripts``; exceptions are raised.

    The last item repeats, so a one-item list is a persistent condition.
    Backoff sleeps are swallowed.
    """
    tool = gnomADGetVariantPopulations(config)
    calls = []

    def post(url, json=None, timeout=None):  # noqa: ARG001
        calls.append(json)
        item = scripts[min(len(calls) - 1, len(scripts) - 1)]
        if isinstance(item, BaseException):
            raise item
        return item

    tool.session.post = post
    tool.session.request = post  # never the network
    monkeypatch.setattr("tooluniverse.gnomad_tool.time.sleep", lambda _seconds: None)
    return tool, calls


def _stored(directory):
    """Every observation now in the store, in file-name order."""
    if not directory.is_dir():
        return []
    return [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(directory.glob("gnomad_*.json"))
    ]


def _found(joint_only=False):
    """gnomAD's answer for an allele seen in the joint callset, and unless
    ``joint_only`` in the genome and exome callsets too."""
    block = {
        "ac": 3,
        "an": 5000,
        "homozygote_count": 0,
        "filters": [],
        "faf95": {"popmax": 0.0006, "popmax_population": "nfe"},
        "faf99": {"popmax": 0.0006, "popmax_population": "nfe"},
        "populations": [{"id": "nfe", "ac": 3, "an": 5000, "homozygote_count": 0}],
    }
    return {
        "data": {
            "variant": {
                "variant_id": "1-100-A-G",
                "reference_genome": "GRCh38",
                "chrom": "1",
                "pos": 100,
                "ref": "A",
                "alt": "G",
                "rsid": None,
                "genome": None if joint_only else dict(block),
                "exome": None if joint_only else dict(block),
                "joint": block,
            }
        }
    }


# --- the receipt itself --------------------------------------------------------


def test_a_verified_miss_writes_one_typed_not_found_observation_per_callset(
    monkeypatch, _observation_dir
):
    """gnomAD has no record of the allele in the dataset, so the miss is
    receipted for `joint` and for each callset the dataset carries."""
    _prime_control()
    tool, calls = _scripted([_Response(MISS)], monkeypatch)

    result = tool.run({"variant_id": "1-100-A-G", "include_frequency_evidence": True})

    # Still the error envelope it always was: a miss is not a success, and is
    # never cached as one.
    assert result["status"] == "error"
    assert result["error_code"] == "not_found"
    assert result["lookup_status"] == "not_found"
    assert result["data"] is None
    assert result["absence"]["status"] == "not_verified"
    assert len(calls) == 1  # the control was remembered; one business call

    receipts = result["frequency_evidence"]
    assert [o["callset"] for o in receipts] == ["joint", "genome", "exome"]
    for observation in receipts:
        # Typed as a miss, and carrying no number a consumer could read as zero.
        assert observation["lookup_status"] == "not_found"
        for key in (
            "ac",
            "an",
            "af",
            "faf95",
            "faf99",
            "fafmax",
            "homozygote_count",
            "filters",
            "populations",
        ):
            assert observation[key] is None, key
        # Bound like any observation, so a consumer can pair it exactly.
        assert observation["variant_id"] == "1-100-A-G"
        assert observation["dataset"] == "gnomad_r4"
        assert observation["dataset_release"] == "4.1"
        assert observation["reference_genome"] == "GRCh38"
        assert observation["source"] == {"api_url": ENDPOINT, "schema_url": SCHEMA_URL}
        assert observation["observation_id"].startswith("gnomad_")
        assert observation["detectability"]["status"] == "snv_site"
        assert observation["detectability"]["allele_specific"] is True

    # Each was stored, and loads back by the id the answer gave.
    for observation in receipts:
        assert load_frequency_observation(observation["observation_id"]) == observation
    on_disk = {o["observation_id"]: o for o in _stored(_observation_dir)}
    assert on_disk == {o["observation_id"]: o for o in receipts}


def test_a_miss_receipt_is_content_addressed_and_stable_across_lookups(
    monkeypatch, _observation_dir
):
    """The same miss is the same receipt: a second lookup adds nothing and
    changes nothing, so a citation stays valid."""
    _prime_control()
    first, _calls = _scripted([_Response(MISS)], monkeypatch)
    second, _calls = _scripted([_Response(MISS)], monkeypatch)

    one = first.run({"variant_id": "1-100-A-G", "include_frequency_evidence": True})
    two = second.run({"variant_id": "1-100-A-G", "include_frequency_evidence": True})

    assert one["frequency_evidence"] == two["frequency_evidence"]
    assert len(_stored(_observation_dir)) == 3

    # A different allele is a different receipt.
    other, _calls = _scripted([_Response(MISS)], monkeypatch)
    elsewhere = other.run(
        {"variant_id": "1-100-A-T", "include_frequency_evidence": True}
    )
    assert {o["observation_id"] for o in elsewhere["frequency_evidence"]}.isdisjoint(
        o["observation_id"] for o in one["frequency_evidence"]
    )


def test_the_callset_selector_narrows_the_miss_receipts(monkeypatch, _observation_dir):
    """The caller who holds one callset's site receipt asks for that callset's
    miss and gets exactly one observation."""
    _prime_control()
    tool, _calls = _scripted([_Response(MISS)], monkeypatch)

    for callset in ("exome", "genome", "joint"):
        result = tool.run(
            {
                "variant_id": "1-100-A-G",
                "include_frequency_evidence": True,
                "callset": callset,
            }
        )
        assert [o["callset"] for o in result["frequency_evidence"]] == [callset]
    assert sorted(o["callset"] for o in _stored(_observation_dir)) == [
        "exome",
        "genome",
        "joint",
    ]


def test_a_genomes_only_dataset_gets_no_exome_miss_receipt(
    monkeypatch, _observation_dir
):
    """v3 has no exome component: `exome` is null for every variant in it,
    which is 'not present in this callset', not 'not observed'."""
    _prime_control("gnomad_r3")
    tool, calls = _scripted([_Response(MISS)], monkeypatch)

    result = tool.run(
        {
            "variant_id": "1-100-A-G",
            "dataset": "gnomad_r3",
            "include_frequency_evidence": True,
        }
    )

    assert calls[0]["variables"]["dataset"] == "gnomad_r3"
    assert result["lookup_status"] == "not_found"
    assert [o["callset"] for o in result["frequency_evidence"]] == ["joint", "genome"]
    # Not pinned to a release, and never claiming one.
    assert {o["dataset_release"] for o in result["frequency_evidence"]} == {None}


def test_an_indel_miss_receipt_says_its_absence_is_uncertain(monkeypatch):
    """The receipt carries the same detectability as the `absence` block, so
    a consumer refuses it without re-deriving anything."""
    _prime_control()
    tool, _calls = _scripted([_Response(MISS)], monkeypatch)

    result = tool.run({"variant_id": "1-100-A-AG", "include_frequency_evidence": True})

    assert result["absence"]["status"] == "uncertain"
    for observation in result["frequency_evidence"]:
        assert observation["detectability"] == result["absence"]["detectability"]
        assert observation["detectability"]["allele_specific"] is False


def test_without_observations_asked_for_a_miss_writes_nothing(
    monkeypatch, _observation_dir
):
    """The legacy response shape is kept: no `frequency_evidence`, no file."""
    _prime_control()
    tool, _calls = _scripted([_Response(MISS)], monkeypatch)

    result = tool.run({"variant_id": "1-100-A-G"})

    assert result["lookup_status"] == "not_found"
    assert "frequency_evidence" not in result
    assert "absence" in result
    assert _stored(_observation_dir) == []


# --- only the one outcome that earns a receipt ---------------------------------


def test_no_miss_receipt_is_written_when_the_control_fails(
    monkeypatch, _observation_dir
):
    """A miss is verified only by a passed control. Whichever way the control
    fails, the miss stays a service error and nothing is stored."""
    for control in (
        _Response(MISS),
        _Response(BACKEND, 500),
        _Response(_control("rs9")),
    ):
        GNOMAD_SELF_TEST_CACHE.clear()
        tool, _calls = _scripted([control, _Response(MISS)], monkeypatch)

        result = tool.run(
            {"variant_id": "1-100-A-G", "include_frequency_evidence": True}
        )

        assert result["lookup_status"] == "service_error", control.payload
        assert result["error_code"] != "not_found"
        assert "frequency_evidence" not in result
        assert "absence" not in result
    assert _stored(_observation_dir) == []


def test_no_miss_receipt_is_written_on_a_rate_limit(monkeypatch, _observation_dir):
    """A 429 is a fact about the connection, not about the allele."""
    _prime_control()
    tool, _calls = _scripted([_Response({}, 429)], monkeypatch)

    result = tool.run({"variant_id": "1-100-A-G", "include_frequency_evidence": True})

    assert result["lookup_status"] == "rate_limited"
    assert result["error_code"] == "rate_limited"
    assert "frequency_evidence" not in result
    assert _stored(_observation_dir) == []


def test_no_miss_receipt_is_written_on_a_transport_or_service_failure(
    monkeypatch, _observation_dir
):
    """A dropped connection and a 5xx establish nothing about the allele."""
    for condition in (
        requests.exceptions.ConnectionError("connection reset"),
        requests.exceptions.Timeout("timed out"),
        _Response(BACKEND, 500),
        _Response(BACKEND, 503),
    ):
        tool, _calls = _scripted([condition], monkeypatch)

        result = tool.run(
            {"variant_id": "1-100-A-G", "include_frequency_evidence": True}
        )

        assert result["status"] == "error"
        assert result["lookup_status"] in {"rate_limited", "service_error"}
        assert "frequency_evidence" not in result
    assert _stored(_observation_dir) == []


@pytest.mark.parametrize(
    "body",
    [
        {"data": {"variant": None}},
        {"data": {}},
        {
            "errors": [MISS["errors"][0], BACKEND["errors"][0]],
            "data": {"variant": None},
        },
        {"errors": [{"message": "Invalid variant ID"}]},
    ],
)
def test_no_miss_receipt_is_written_for_an_answer_that_is_not_an_explicit_miss(
    monkeypatch, _observation_dir, body
):
    """Only gnomAD's single, unaccompanied 'Variant not found' is a miss. An
    empty answer, mixed errors or a refused id are not, and are not stored."""
    _prime_control()
    tool, _calls = _scripted([_Response(body)], monkeypatch)

    result = tool.run({"variant_id": "1-100-A-G", "include_frequency_evidence": True})

    assert result["lookup_status"] != "not_found"
    assert "frequency_evidence" not in result
    assert "absence" not in result
    assert _stored(_observation_dir) == []


@pytest.mark.parametrize(
    "option, code",
    [
        ({"callset": "exomes"}, "invalid_callset"),
        ({"refresh": "yes"}, "invalid_refresh"),
        ({"variant_id": " "}, "invalid_variant_id"),
        ({"dataset": ""}, "invalid_dataset"),
    ],
)
def test_a_refused_request_writes_no_miss_receipt(
    monkeypatch, _observation_dir, option, code
):
    """Nothing is sent, so nothing can be a miss."""
    tool, calls = _scripted([_Response(MISS)], monkeypatch)

    result = tool.run(
        {"variant_id": "1-100-A-G", "include_frequency_evidence": True, **option}
    )

    assert calls == []
    assert result["error_code"] == code
    assert result["lookup_status"] == "invalid_query"
    assert "frequency_evidence" not in result
    assert _stored(_observation_dir) == []


# --- reuse and refresh ---------------------------------------------------------


def test_a_stored_miss_is_never_served_back_and_gnomad_is_asked_again(
    monkeypatch, _observation_dir
):
    """A miss is a fact about one lookup. Handing its id back does not quote
    it: the request is refused by name and answered from gnomAD again."""
    _prime_control()
    tool, _calls = _scripted([_Response(MISS)], monkeypatch)
    first = tool.run({"variant_id": "1-100-A-G", "include_frequency_evidence": True})
    stored = first["frequency_evidence"][0]["observation_id"]

    tool, calls = _scripted([_Response(MISS)], monkeypatch)
    again = tool.run({"variant_id": "1-100-A-G", "observation_id": stored})

    assert len(calls) == 1  # gnomAD was asked, not the store
    reuse = again["observation_reuse"]
    assert reuse["reused"] is False
    assert reuse["reason"] == "observation_not_found"
    assert "stored lookup miss" in reuse["detail"]
    assert again["status"] == "error"
    assert again["lookup_status"] == "not_found"
    # The fresh miss is receipted again, under the same id.
    assert again["frequency_evidence"][0]["observation_id"] == stored
    assert "retained_observation" not in again


def test_a_stored_miss_handed_back_with_refresh_is_refused_by_name(
    monkeypatch, _observation_dir
):
    """With `refresh` the record keeps the reason the prior was refused and
    says what the fresh lookup found."""
    _prime_control()
    tool, _calls = _scripted([_Response(MISS)], monkeypatch)
    first = tool.run({"variant_id": "1-100-A-G", "include_frequency_evidence": True})
    stored = first["frequency_evidence"][0]["observation_id"]

    tool, _calls = _scripted([_Response(MISS)], monkeypatch)
    again = tool.run(
        {"variant_id": "1-100-A-G", "observation_id": stored, "refresh": True}
    )

    assert again["observation_reuse"]["reused"] is False
    assert again["observation_reuse"]["reason"] == "observation_not_found"
    assert again["observation_reuse"]["fresh_lookup"] == "not_found"
    assert "retained_observation" not in again


def test_a_stored_miss_that_gnomAD_now_holds_is_answered_as_found(
    monkeypatch, _observation_dir
):
    """The allele can appear at the next lookup; the stored miss does not
    outrank what gnomAD says now."""
    _prime_control()
    tool, _calls = _scripted([_Response(MISS)], monkeypatch)
    first = tool.run({"variant_id": "1-100-A-G", "include_frequency_evidence": True})
    stored = first["frequency_evidence"][0]["observation_id"]

    tool, calls = _scripted([_Response(_found())], monkeypatch)
    again = tool.run({"variant_id": "1-100-A-G", "observation_id": stored})

    assert len(calls) == 1
    assert again["status"] == "success"
    assert again["lookup_status"] == "found"
    assert again["observation_reuse"]["reason"] == "observation_not_found"
    assert {o["callset"] for o in again["data"]["frequency_evidence"]} == {
        "joint",
        "genome",
        "exome",
    }
    assert all(
        o.get("lookup_status", "found") == "found"
        for o in again["data"]["frequency_evidence"]
    )


def test_a_verified_miss_on_refresh_writes_the_prior_callset_and_keeps_the_prior(
    monkeypatch, _observation_dir
):
    """A refresh that misses is still a verified miss of the callset the
    caller asked about; the prior observation is returned unchanged."""
    _prime_control()
    tool, _calls = _scripted([_Response(_found(joint_only=True))], monkeypatch)
    prior = tool.run(
        {
            "variant_id": "1-100-A-G",
            "include_frequency_evidence": True,
            "callset": "joint",
        }
    )["data"]["frequency_evidence"][0]

    tool, _calls = _scripted([_Response(MISS)], monkeypatch)
    result = tool.run(
        {
            "variant_id": "1-100-A-G",
            "observation_id": prior["observation_id"],
            "refresh": True,
        }
    )

    assert result["error_code"] == "not_found"
    assert result["observation_reuse"]["fresh_lookup"] == "not_found"
    assert result["observation_reuse"]["reused"] is True
    assert result["retained_observation"] == prior
    receipts = result["frequency_evidence"]
    assert [o["callset"] for o in receipts] == ["joint"]
    assert receipts[0]["lookup_status"] == "not_found"
    assert receipts[0]["ac"] is None and receipts[0]["af"] is None
    # The prior is still in the store, unchanged, beside the new receipt.
    assert load_frequency_observation(prior["observation_id"]) == prior


def test_a_failed_refresh_writes_no_miss_receipt_and_keeps_the_prior(
    monkeypatch, _observation_dir
):
    """A 429 on refresh is `unassessed`: neither a miss nor a finding, so no
    receipt is written and the prior is returned unchanged."""
    _prime_control()
    tool, _calls = _scripted([_Response(_found(joint_only=True))], monkeypatch)
    prior = tool.run(
        {
            "variant_id": "1-100-A-G",
            "include_frequency_evidence": True,
            "callset": "joint",
        }
    )["data"]["frequency_evidence"][0]
    before = _stored(_observation_dir)
    assert len(before) == 1

    tool, _calls = _scripted([_Response({}, 429)], monkeypatch)
    result = tool.run(
        {
            "variant_id": "1-100-A-G",
            "observation_id": prior["observation_id"],
            "refresh": True,
        }
    )

    assert result["lookup_status"] == "rate_limited"
    assert result["observation_reuse"]["fresh_lookup"] == "unassessed"
    assert result["retained_observation"] == prior
    assert "frequency_evidence" not in result
    assert "absence" not in result
    assert _stored(_observation_dir) == before


def test_a_429_on_the_control_during_refresh_writes_nothing(
    monkeypatch, _observation_dir
):
    """The control itself being rate limited leaves the prior in place."""
    tool, _calls = _scripted(
        [_Response(_control()), _Response(_found(joint_only=True))], monkeypatch
    )
    prior = tool.run(
        {
            "variant_id": "1-100-A-G",
            "include_frequency_evidence": True,
            "callset": "joint",
        }
    )["data"]["frequency_evidence"][0]
    GNOMAD_SELF_TEST_CACHE.clear()  # the next call must run the control again
    before = _stored(_observation_dir)

    tool, _calls = _scripted([_Response({}, 429)], monkeypatch)
    result = tool.run(
        {
            "variant_id": "1-100-A-G",
            "observation_id": prior["observation_id"],
            "refresh": True,
        }
    )

    assert result["lookup_status"] == "rate_limited"
    assert result["observation_reuse"]["fresh_lookup"] == "unassessed"
    assert result["retained_observation"] == prior
    assert "frequency_evidence" not in result
    assert _stored(_observation_dir) == before


# --- the store, and what a miss receipt is not ---------------------------------


def test_an_unwritable_store_does_not_fail_a_verified_miss(
    tmp_path, monkeypatch, _observation_dir
):
    """A read-only store must not turn a verified miss into a crash: the
    the reason is returned without an unusable observation id."""
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("", encoding="utf-8")
    monkeypatch.setenv(
        "TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(blocker / "observations")
    )
    _prime_control()
    tool, _calls = _scripted([_Response(MISS)], monkeypatch)

    result = tool.run({"variant_id": "1-100-A-G", "include_frequency_evidence": True})

    assert result["status"] == "error"
    assert result["lookup_status"] == "not_found"
    assert result["absence"]["status"] == "not_verified"
    for observation in result["frequency_evidence"]:
        assert "observation_id" not in observation
        assert "observation_error" in observation
        assert observation["lookup_status"] == "not_found"


def test_unwritable_store_does_not_issue_found_ids(
    monkeypatch, tmp_path, _observation_dir
):
    _prime_control()
    tool, _ = _scripted([_Response(_found())], monkeypatch)
    request = {"variant_id": "1-100-A-G", "callset": "exome"}
    (prior,) = tool.run(request)["data"]["frequency_evidence"]

    def fail(_):
        raise OSError("read only")

    monkeypatch.setattr("tooluniverse.gnomad_tool.store_frequency_observation", fail)
    result = tool.run(
        dict(request, observation_id=prior["observation_id"], refresh=True)
    )
    (fresh,) = result["data"]["frequency_evidence"]
    assert "observation_id" not in fresh and fresh["observation_error"] == "read only"
    assert result["retained_observation"] == prior


def test_a_miss_receipt_is_never_a_frequency(monkeypatch):
    """The shared gates read a stored miss as what it is: not a frequency."""
    _prime_control()
    tool, _calls = _scripted([_Response(MISS)], monkeypatch)
    receipts = tool.run(
        {"variant_id": "1-100-A-G", "include_frequency_evidence": True}
    )["frequency_evidence"]
    rule = parse_frequency_rule(
        "PM2",
        "Supporting",
        "gnomAD v4.1 joint AF <= 0.00001",
        "synthetic:rule",
    )
    assert rule["resolution_status"] == "resolved"

    for observation in receipts:
        assert generic_observation_problem(observation) == (
            "unsuccessful lookup cannot establish a frequency"
        )
        outcome = evaluate_frequency_rule(rule, observation)
        assert outcome["status"] == "evidence_missing"
        # The joint receipt reaches the measure and finds none; a receipt of
        # another callset is not even the callset the rule asks for.
        assert outcome["reason"] == (
            "measure_missing"
            if observation["callset"] == "joint"
            else "required_callset_missing"
        )
        assert "observed_value" not in outcome
