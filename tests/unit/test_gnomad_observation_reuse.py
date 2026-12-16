"""Reuse and explicit refresh of a stored gnomAD frequency observation.

`gnomad_get_variant_populations` stores content-addressed observations. These
tests cover the three options that act on them -- `callset`, `observation_id`
and `refresh` -- with HTTP mocked, so nothing here reaches gnomAD:

* a valid prior observation is served again without a network call, and the
  reuse says when it was observed and that gnomAD was not asked;
* a prior that is not exactly this (variant, dataset, release, assembly,
  callset) tuple is refused by name and never substituted;
* an explicit refresh really calls gnomAD, and a refresh that fails on 429
  reports the fresh lookup as unassessed and returns the prior observation
  unchanged -- a rate limit never replaces or invalidates existing evidence;
* a verified miss is never reported as absence, least of all for an indel;
* the control allele's identity is reported under `diagnostics`, not beside the
  answer for the requested allele;
* the engine's result cache cannot replay an old answer in place of a refresh,
  and never stores a failed one.
"""

import inspect
import json
from datetime import datetime
from pathlib import Path

import pytest
import requests

from tooluniverse.frequency_evidence import (
    build_allele_number_observation,
    store_frequency_observation,
)
from tooluniverse.gnomad_tool import (
    GNOMAD_SELF_TEST_CACHE,
    gnomADGetVariantPopulations,
)

pytestmark = pytest.mark.unit

ENDPOINT = "https://gnomad.broadinstitute.org/api"
CATALOG = (
    Path(__file__).resolve().parents[2] / "src/tooluniverse/data/gnomad_tools.json"
)
ENTRY = next(
    e
    for e in json.loads(CATALOG.read_text(encoding="utf-8"))
    if e["name"] == "gnomad_get_variant_populations"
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

# Exact body observed live on 2026-11-30: HTTP 429, text/html, no Retry-After.
GNOMAD_429_BODY = (
    '<!doctype html><meta charset="utf-8"><meta name=viewport '
    'content="width=device-width, initial-scale=1"><title>429</title>'
    "429 Too Many Requests"
)
CONTROL_ID = "1-169549811-C-T"
CONTROL_RSID = "rs6025"
LEGACY_DATA_KEYS = {
    "variant_id",
    "chrom",
    "pos",
    "ref",
    "alt",
    "rsid",
    "genome",
    "exome",
    "dataset",
    "reference_genome",
}
# What only the control block may say about the control allele. At the top
# level, `returned_variant_id` and `returned_rsid` read as the answer.
CONTROL_IDENTITY_KEYS = {
    "dataset",
    "reference_genome",
    "control_variant_id",
    "control_rsid",
    "returned_variant_id",
    "returned_rsid",
}


@pytest.fixture(autouse=True)
def _observation_dir(tmp_path, monkeypatch):
    monkeypatch.setenv(
        "TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path / "observations")
    )
    return tmp_path / "observations"


@pytest.fixture(autouse=True)
def _control_cache():
    """The control cache is module level; keep its state out of other tests."""
    GNOMAD_SELF_TEST_CACHE.clear()
    yield
    GNOMAD_SELF_TEST_CACHE.clear()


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


def _block(ac, an):
    return {
        "ac": ac,
        "an": an,
        "homozygote_count": 0,
        "filters": [],
        "faf95": {"popmax": 0.0, "popmax_population": "nfe"},
        "faf99": {"popmax": 0.0, "popmax_population": "nfe"},
        "populations": [{"id": "nfe", "ac": ac, "an": an, "homozygote_count": 0}],
    }


def _variant(variant_id="1-100-A-G", ac=0, an=5000):
    chrom, pos, ref, alt = variant_id.split("-")
    block = _block(ac, an)
    return {
        "variant_id": variant_id,
        "reference_genome": "GRCh38",
        "chrom": chrom,
        "pos": int(pos),
        "ref": ref,
        "alt": alt,
        "rsid": None,
        "genome": block,
        "exome": dict(block),
        "joint": dict(block),
    }


def _found(variant):
    return {"data": {"variant": variant}}


MISS = {"errors": [{"message": "Variant not found"}], "data": {"variant": None}}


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


def _stored_prior(monkeypatch, variant_id="1-100-A-G", callset="joint", **changes):
    """An observation as the tool itself stores it, optionally altered.

    With ``changes`` the content no longer hashes to the stored id, so it is
    re-stored under its own new id -- exactly what a hand-written or damaged
    record looks like to :func:`load_frequency_observation`.
    """
    ac = changes.pop("ac", 0)
    an = changes.pop("an", 5000)
    tool, _calls = _scripted(
        [_Response(_found(_variant(variant_id, ac, an)))], monkeypatch
    )
    _prime_control()
    result = tool.run({"variant_id": variant_id, "include_frequency_evidence": True})
    assert result["status"] == "success", result
    observation = next(
        o for o in result["data"]["frequency_evidence"] if o["callset"] == callset
    )
    if changes:
        observation = {k: v for k, v in observation.items() if k != "observation_id"}
        observation.update(changes)
        observation["observation_id"] = store_frequency_observation(observation)
    return observation


def _allele_number_receipt(variant_id="1-100-A-G"):
    receipt = build_allele_number_observation(
        locus="chr1:100",
        chrom="1",
        pos=100,
        dataset="gnomad_r4",
        dataset_release="4.1",
        reference_genome="GRCh38",
        callset="genome",
        an=5000,
        an_status="positive",
        alternate_status="observed",
        alternate_ac=1,
        alternate_an=5000,
        variant_id=variant_id,
    )
    receipt["observation_id"] = store_frequency_observation(receipt)
    return receipt


# --- the requested allele and the control allele ------------------------------


@pytest.mark.parametrize(
    "written",
    [
        "chr1:100:A:G",
        "1 100 A G",
        "chr1\t100\t.\tA\tG\t.\t.\t.",
        "  CHR1_100_a_g  ",
    ],
)
def test_the_answer_keeps_the_id_the_caller_wrote(monkeypatch, written):
    _prime_control()
    tool, _calls = _scripted([_Response(_found(_variant()))], monkeypatch)

    result = tool.run({"variant_id": written})

    assert result["status"] == "success"
    assert result["variant_id_as_requested"] == written.strip()
    assert result["query"]["variant_id"] == "1-100-A-G"  # normalised, as sent
    assert result["data"]["variant_id"] == "1-100-A-G"
    # The `query` block keeps its four documented keys.
    assert set(result["query"]) == {
        "variant_id",
        "dataset",
        "reference_genome",
        "dataset_release",
    }


def test_the_id_the_caller_wrote_is_kept_on_every_kind_of_answer(monkeypatch):
    """A miss and a served reuse carry it too, and a non-string ID is not
    invented into one."""
    prior = _stored_prior(monkeypatch)
    _prime_control()
    tool, _calls = _scripted([_Response(MISS)], monkeypatch)

    assert tool.run({"variant_id": "chr1:100:A:G"})["variant_id_as_requested"] == (
        "chr1:100:A:G"
    )
    tool, _calls = _scripted([_Response(_found(_variant()))], monkeypatch)
    reused = tool.run(
        {"variant_id": "1 100 A G", "observation_id": prior["observation_id"]}
    )
    assert reused["variant_id_as_requested"] == "1 100 A G"
    tool, _calls = _scripted([_Response(MISS)], monkeypatch)
    invalid = tool.run({"variant_id": ""})
    assert invalid["status"] == "error"
    assert invalid["variant_id_as_requested"] == ""


def test_the_control_identity_is_reported_under_diagnostics(monkeypatch):
    """The first lookup on a cold control cache runs the real control probe."""
    tool, _calls = _scripted(
        [_Response(_control()), _Response(_found(_variant()))], monkeypatch
    )

    result = tool.run({"variant_id": "1-100-A-G"})

    assert result["status"] == "success"
    # The answer is about the requested allele, and says nothing of rs6025.
    assert result["data"]["variant_id"] == "1-100-A-G"
    assert result["data"]["rsid"] is None
    assert CONTROL_RSID not in json.dumps(result["data"])
    # The legacy key keeps what a gate reads: did the control pass.
    legacy = result["self_test"]
    assert legacy["passed"] is True
    assert legacy["cached"] is False
    assert not CONTROL_IDENTITY_KEYS & set(legacy)
    # Which allele was the control is a diagnostic, not an answer.
    control = result["diagnostics"]["positive_control"]
    assert control["control_variant_id"] == CONTROL_ID
    assert control["control_rsid"] == CONTROL_RSID
    assert control["returned_variant_id"] == CONTROL_ID
    assert control["returned_rsid"] == CONTROL_RSID
    assert control["passed"] is True


def test_a_failed_control_also_keeps_its_identity_under_diagnostics(monkeypatch):
    tool, _calls = _scripted([_Response(_control(rsid="rs999999"))], monkeypatch)

    result = tool.run({"variant_id": "1-100-A-G"})

    assert result["status"] == "error"
    assert result["error_code"] == "self_test_mismatch"
    assert result["lookup_status"] == "service_error"
    assert result["self_test"]["passed"] is False
    assert result["self_test"]["error_code"] == "self_test_mismatch"
    assert not CONTROL_IDENTITY_KEYS & set(result["self_test"])
    control = result["diagnostics"]["positive_control"]
    assert control["control_rsid"] == CONTROL_RSID
    assert control["returned_rsid"] == "rs999999"


def test_a_plain_lookup_keeps_its_legacy_data_block(monkeypatch):
    """Control: none of this changes a call that uses none of the options."""
    _prime_control()
    tool, _calls = _scripted([_Response(_found(_variant()))], monkeypatch)

    result = tool.run({"variant_id": "1-100-A-G"})

    assert result["status"] == "success"
    assert set(result["data"]) == LEGACY_DATA_KEYS
    for absent in ("observation_reuse", "retained_observation", "absence"):
        assert absent not in result


# --- reusing a prior observation ----------------------------------------------


def test_a_valid_prior_observation_is_served_without_calling_gnomad(monkeypatch):
    prior = _stored_prior(monkeypatch)
    tool, calls = _scripted([_Response({}, 500, text="must not be sent")], monkeypatch)

    result = tool.run(
        {"variant_id": "1-100-A-G", "observation_id": prior["observation_id"]}
    )

    assert calls == []
    assert result["status"] == "success"
    assert result["lookup_status"] == "found"
    assert result["data"]["frequency_evidence"] == [prior]
    assert result["data"]["variant_id"] == "1-100-A-G"
    assert result["data"]["dataset"] == "gnomad_r4"
    assert result["data"]["reference_genome"] == "GRCh38"
    reuse = result["observation_reuse"]
    assert reuse["observation_id"] == prior["observation_id"]
    assert reuse["reused"] is True
    assert reuse["refresh"] is False
    assert reuse["fresh_lookup"] == "not_requested"
    assert reuse["reason"] is None
    assert datetime.fromisoformat(reuse["observed_at"]).tzinfo is not None
    assert datetime.fromisoformat(reuse["checked_at"]) >= datetime.fromisoformat(
        reuse["observed_at"]
    )
    # gnomAD was not asked, so no control ran and nothing says one did.
    assert "self_test" not in result
    assert result["diagnostics"]["positive_control"] is None


def test_a_reused_answer_says_which_summaries_were_not_fetched(monkeypatch):
    """A joint observation carries no genome/exome split. The null blocks are
    a property of the reuse, not of the variant, and the answer says so."""
    prior = _stored_prior(monkeypatch, callset="joint")
    tool, _calls = _scripted([_Response(_found(_variant()))], monkeypatch)

    result = tool.run(
        {"variant_id": "1-100-A-G", "observation_id": prior["observation_id"]}
    )

    assert result["data"]["genome"] is None
    assert result["data"]["exome"] is None
    note = result["data"]["reuse_note"]
    assert "gnomAD was not called" in note
    assert "not a statement about the variant" in note


def test_a_reused_callset_observation_rebuilds_that_summary(monkeypatch):
    prior = _stored_prior(monkeypatch, callset="genome")
    tool, calls = _scripted([_Response(_found(_variant()))], monkeypatch)

    result = tool.run(
        {
            "variant_id": "1-100-A-G",
            "observation_id": prior["observation_id"],
            "callset": "genome",
        }
    )

    assert calls == []
    assert result["observation_reuse"]["reused"] is True
    assert result["data"]["frequency_evidence"] == [prior]
    assert result["data"]["genome"] == {
        "ac": 0,
        "an": 5000,
        "af": 0.0,
        "populations": [{"id": "nfe", "ac": 0, "an": 5000, "af": 0.0}],
    }
    assert result["data"]["exome"] is None


def test_reuse_timestamps_are_reported_as_unknown_rather_than_invented(monkeypatch):
    prior = _stored_prior(monkeypatch)
    monkeypatch.setattr(
        "tooluniverse.gnomad_tool._stored_observation_time", lambda _oid: None
    )
    tool, _calls = _scripted([_Response(_found(_variant()))], monkeypatch)

    result = tool.run(
        {"variant_id": "1-100-A-G", "observation_id": prior["observation_id"]}
    )

    reuse = result["observation_reuse"]
    assert reuse["observed_at"] is None
    assert datetime.fromisoformat(reuse["checked_at"]).tzinfo is not None


def _prior_for(case, monkeypatch):
    """A prior observation and the arguments that ask for it, per case."""
    if case == "another variant":
        return _stored_prior(monkeypatch), {"variant_id": "1-100-A-T"}
    if case == "allele-number receipt":
        return _allele_number_receipt(), {"variant_id": "1-100-A-G"}
    if case == "unknown id":
        return (
            {"observation_id": "gnomad_" + "0" * 64},
            {"variant_id": "1-100-A-G"},
        )
    changes = {
        "another dataset": {"dataset": "gnomad_r3", "dataset_release": None},
        "another assembly": {"reference_genome": "GRCh37"},
        "another release": {"dataset_release": "4.0"},
        "rate-limited record": {"lookup_status": "rate_limited"},
    }[case]
    return _stored_prior(monkeypatch, **changes), {"variant_id": "1-100-A-G"}


@pytest.mark.parametrize(
    "case,reason",
    [
        ("another variant", "variant_mismatch"),
        ("another dataset", "dataset_mismatch"),
        ("another assembly", "assembly_mismatch"),
        ("another release", "release_mismatch"),
        ("allele-number receipt", "observation_kind_mismatch"),
        ("rate-limited record", "observation_unusable"),
        ("unknown id", "observation_unknown"),
    ],
)
def test_a_prior_that_is_not_this_exact_tuple_is_refused_by_name(
    monkeypatch, case, reason
):
    prior, arguments = _prior_for(case, monkeypatch)
    _prime_control()
    fresh = _variant(arguments["variant_id"])
    tool, calls = _scripted([_Response(_found(fresh))], monkeypatch)

    result = tool.run(dict(arguments, observation_id=prior["observation_id"]))

    # Refused, so gnomAD was asked, and the answer is the fresh one.
    assert len(calls) == 1
    assert result["status"] == "success"
    assert [o["observation_id"] for o in result["data"]["frequency_evidence"]] != [
        prior["observation_id"]
    ]
    assert (
        result["data"]["frequency_evidence"][0]["variant_id"] == arguments["variant_id"]
    )
    reuse = result["observation_reuse"]
    assert reuse["observation_id"] == prior["observation_id"]
    assert reuse["reused"] is False
    assert reuse["reason"] == reason
    assert reuse["fresh_lookup"] == "found"
    assert reuse["expected"]["variant_id"] == arguments["variant_id"]
    assert reuse["expected"]["dataset"] == "gnomad_r4"
    assert reuse["expected"]["dataset_release"] == "4.1"
    assert reuse["expected"]["reference_genome"] == "GRCh38"


@pytest.mark.parametrize(
    "case,reason,expected_key",
    [
        ("another variant", "variant_mismatch", "variant_id"),
        ("another dataset", "dataset_mismatch", "dataset"),
        ("another assembly", "assembly_mismatch", "reference_genome"),
        ("another release", "release_mismatch", "dataset_release"),
    ],
)
def test_a_refusal_shows_both_sides_of_the_mismatch(
    monkeypatch, case, reason, expected_key
):
    prior, arguments = _prior_for(case, monkeypatch)
    _prime_control()
    tool, _calls = _scripted(
        [_Response(_found(_variant(arguments["variant_id"])))], monkeypatch
    )

    result = tool.run(dict(arguments, observation_id=prior["observation_id"]))

    reuse = result["observation_reuse"]
    assert reuse["reason"] == reason
    assert reuse["found"][expected_key] == prior[expected_key]
    assert reuse["expected"][expected_key] != prior[expected_key]


def test_a_malformed_observation_id_is_refused_and_a_fresh_lookup_answers(monkeypatch):
    _prime_control()
    tool, calls = _scripted([_Response(_found(_variant()))], monkeypatch)

    result = tool.run({"variant_id": "1-100-A-G", "observation_id": "gnomad_short"})

    assert len(calls) == 1
    assert result["status"] == "success"
    assert result["observation_reuse"]["reused"] is False
    assert result["observation_reuse"]["reason"] == "observation_invalid"


def test_a_record_whose_content_no_longer_matches_its_id_is_refused(
    monkeypatch, tmp_path
):
    prior = _stored_prior(monkeypatch)
    path = tmp_path / "observations" / f"{prior['observation_id']}.json"
    path.write_text(json.dumps(dict(prior, ac=99)), encoding="utf-8")
    _prime_control()
    tool, _calls = _scripted([_Response(_found(_variant()))], monkeypatch)

    result = tool.run(
        {"variant_id": "1-100-A-G", "observation_id": prior["observation_id"]}
    )

    assert result["observation_reuse"]["reused"] is False
    assert result["observation_reuse"]["reason"] == "observation_invalid"
    assert result["data"]["frequency_evidence"][0]["ac"] == 0


def test_an_observation_without_a_usable_count_is_not_evidence(monkeypatch):
    """AN=0 gives af=null. It was stored, but it establishes no frequency."""
    prior = _stored_prior(monkeypatch, an=0)
    assert prior["af"] is None
    _prime_control()
    tool, _calls = _scripted([_Response(_found(_variant()))], monkeypatch)

    result = tool.run(
        {"variant_id": "1-100-A-G", "observation_id": prior["observation_id"]}
    )

    assert result["observation_reuse"]["reused"] is False
    assert result["observation_reuse"]["reason"] == "observation_unusable"


def test_an_unpinned_release_is_not_reused(monkeypatch):
    """Only gnomad_r4 is pinned to a release. For any other dataset there is
    no release to validate freshness against, so the prior is not reused."""
    prior = _stored_prior(monkeypatch, dataset="gnomad_r3", dataset_release=None)
    _prime_control("gnomad_r3")
    tool, calls = _scripted([_Response(_found(_variant()))], monkeypatch)

    result = tool.run(
        {
            "variant_id": "1-100-A-G",
            "dataset": "gnomad_r3",
            "observation_id": prior["observation_id"],
        }
    )

    assert result["status"] == "success"
    assert len(calls) == 1
    assert result["observation_reuse"]["reason"] == "release_not_pinned"
    assert result["observation_reuse"]["expected"]["dataset_release"] is None


def test_the_callset_selector_must_match_the_prior_callset(monkeypatch):
    prior = _stored_prior(monkeypatch, callset="joint")
    _prime_control()
    tool, _calls = _scripted([_Response(_found(_variant()))], monkeypatch)

    result = tool.run(
        {
            "variant_id": "1-100-A-G",
            "callset": "exome",
            "observation_id": prior["observation_id"],
        }
    )

    reuse = result["observation_reuse"]
    assert reuse["reused"] is False
    assert reuse["reason"] == "callset_mismatch"
    assert reuse["expected"]["callset"] == "exome"
    assert reuse["found"]["callset"] == "joint"
    assert [o["callset"] for o in result["data"]["frequency_evidence"]] == ["exome"]


def test_an_invalid_request_names_the_prior_it_did_not_use(monkeypatch):
    tool, calls = _scripted([_Response(_found(_variant()))], monkeypatch)

    result = tool.run({"variant_id": "", "observation_id": "gnomad_" + "1" * 64})

    assert calls == []
    assert result["status"] == "error"
    assert result["lookup_status"] == "invalid_query"
    assert result["observation_reuse"]["reused"] is False
    assert result["observation_reuse"]["fresh_lookup"] == "invalid_query"


# --- the callset selector on a fresh lookup -----------------------------------


def test_the_callset_selector_returns_only_that_observation(monkeypatch):
    _prime_control()
    tool, _calls = _scripted([_Response(_found(_variant()))], monkeypatch)

    result = tool.run({"variant_id": "1-100-A-G", "callset": "exome"})

    assert result["status"] == "success"
    evidence = result["data"]["frequency_evidence"]
    assert [o["callset"] for o in evidence] == ["exome"]
    assert evidence[0]["observation_id"].startswith("gnomad_")
    # The legacy summaries are not filtered by the selector.
    assert result["data"]["genome"]["an"] == 5000
    assert result["data"]["exome"]["an"] == 5000


@pytest.mark.parametrize("callset", ["chrm", "JOINT", "", "genome ", 1])
def test_an_unknown_callset_is_an_invalid_query_and_is_not_sent(monkeypatch, callset):
    tool, calls = _scripted([_Response(_found(_variant()))], monkeypatch)

    result = tool.run({"variant_id": "1-100-A-G", "callset": callset})

    assert calls == []
    assert result["status"] == "error"
    assert result["error_code"] == "invalid_callset"
    assert result["lookup_status"] == "invalid_query"


# --- explicit refresh ----------------------------------------------------------


def test_a_refresh_calls_gnomad_once_and_reports_unchanged(monkeypatch):
    prior = _stored_prior(monkeypatch)
    _prime_control()
    tool, calls = _scripted([_Response(_found(_variant()))], monkeypatch)

    result = tool.run(
        {
            "variant_id": "1-100-A-G",
            "observation_id": prior["observation_id"],
            "refresh": True,
        }
    )

    assert len(calls) == 1  # the variant; the passed control is not re-probed
    assert result["status"] == "success"
    assert (
        result["data"]["frequency_evidence"][0]["observation_id"]
        == prior["observation_id"]
    )
    reuse = result["observation_reuse"]
    assert reuse["refresh"] is True
    assert reuse["fresh_lookup"] == "found"
    assert reuse["outcome"] == "unchanged"
    assert reuse["reused"] is True
    assert "superseded_by" not in reuse
    assert "retained_observation" not in result


def test_a_refresh_that_answers_differently_names_the_successor(monkeypatch, tmp_path):
    prior = _stored_prior(monkeypatch, ac=0, an=5000)
    _prime_control()
    tool, _calls = _scripted([_Response(_found(_variant(ac=1, an=5001)))], monkeypatch)

    result = tool.run(
        {
            "variant_id": "1-100-A-G",
            "observation_id": prior["observation_id"],
            "refresh": True,
        }
    )

    fresh = result["data"]["frequency_evidence"][0]
    assert fresh["observation_id"] != prior["observation_id"]
    assert fresh["ac"] == 1
    reuse = result["observation_reuse"]
    assert reuse["outcome"] == "changed"
    assert reuse["superseded_by"] == fresh["observation_id"]
    assert reuse["observation_id"] == prior["observation_id"]
    # The prior stays in the store exactly as it was; content is never replaced.
    stored = tmp_path / "observations" / f"{prior['observation_id']}.json"
    assert json.loads(stored.read_text(encoding="utf-8"))["ac"] == 0


def _persistent_failure(kind):
    if kind == "429":
        return _Response({}, 429, text=GNOMAD_429_BODY)
    if kind == "503":
        return _Response({}, 503, text="upstream down")
    return requests.exceptions.ConnectionError("connection refused")


@pytest.mark.parametrize(
    "kind,lookup_status",
    [("429", "rate_limited"), ("503", "service_error"), ("reset", "service_error")],
)
def test_a_failed_refresh_leaves_the_prior_observation_in_place(
    monkeypatch, tmp_path, kind, lookup_status
):
    """The fresh lookup is unassessed. The prior is returned unchanged, its
    store entry is byte-identical, and nothing else was written."""
    prior = _stored_prior(monkeypatch)
    _prime_control()
    stored = tmp_path / "observations" / f"{prior['observation_id']}.json"
    before = stored.read_bytes()
    listing = sorted(p.name for p in stored.parent.iterdir())
    tool, _calls = _scripted([_persistent_failure(kind)], monkeypatch)

    result = tool.run(
        {
            "variant_id": "1-100-A-G",
            "observation_id": prior["observation_id"],
            "refresh": True,
        }
    )

    assert result["status"] == "error"
    assert result["lookup_status"] == lookup_status
    assert result["data"] is None
    assert "absence" not in result  # nothing was learned about the variant
    reuse = result["observation_reuse"]
    assert reuse["reused"] is True
    assert reuse["refresh"] is True
    assert reuse["fresh_lookup"] == "unassessed"
    assert reuse["outcome"] is None
    assert reuse["reason"] == lookup_status
    assert result["retained_observation"] == prior
    assert stored.read_bytes() == before
    assert sorted(p.name for p in stored.parent.iterdir()) == listing


@pytest.mark.parametrize(
    "kind,lookup_status",
    [("429", "rate_limited"), ("503", "service_error")],
)
def test_a_failed_refresh_with_a_refused_prior_retains_nothing(
    monkeypatch, kind, lookup_status
):
    """A prior that failed validation is not evidence, so a failed refresh
    of it has nothing to retain: the answer is the bare failure."""
    prior = _stored_prior(monkeypatch, dataset_release="4.0")
    _prime_control()
    tool, _calls = _scripted([_persistent_failure(kind)], monkeypatch)

    result = tool.run(
        {
            "variant_id": "1-100-A-G",
            "observation_id": prior["observation_id"],
            "refresh": True,
        }
    )

    assert result["status"] == "error"
    reuse = result["observation_reuse"]
    assert reuse["reused"] is False
    assert reuse["reason"] == "release_mismatch"
    assert reuse["fresh_lookup"] == "unassessed"
    assert "retained_observation" not in result


def test_a_refresh_whose_answer_lacks_the_callset_keeps_the_prior(monkeypatch):
    """gnomAD's fresh answer has a null block for the prior's callset. A null
    callset is 'not present in this callset', not a statement about the
    allele, so nothing was established and the prior is kept."""
    prior = _stored_prior(monkeypatch, callset="exome")
    _prime_control()
    fresh = _variant()
    fresh["exome"] = None
    tool, _calls = _scripted([_Response(_found(fresh))], monkeypatch)

    result = tool.run(
        {
            "variant_id": "1-100-A-G",
            "observation_id": prior["observation_id"],
            "refresh": True,
        }
    )

    assert result["status"] == "success"
    reuse = result["observation_reuse"]
    assert reuse["reused"] is True
    assert reuse["fresh_lookup"] == "found"
    assert reuse["outcome"] == "not_returned"
    assert reuse["reason"] == "callset_not_returned"
    assert "superseded_by" not in reuse
    assert result["retained_observation"] == prior
    assert result["data"]["frequency_evidence"] == []


def test_diagnostics_says_whether_gnomad_was_asked_because_of_a_refresh(monkeypatch):
    """The result cache reads this marker to give a refresh result its short TTL."""
    _prime_control()
    tool, _calls = _scripted([_Response(_found(_variant()))], monkeypatch)

    plain = tool.run({"variant_id": "1-100-A-G", "include_frequency_evidence": True})
    refreshed = tool.run(
        {"variant_id": "1-100-A-G", "include_frequency_evidence": True, "refresh": True}
    )

    assert plain["diagnostics"]["refresh"] is False
    assert refreshed["diagnostics"]["refresh"] is True


@pytest.mark.parametrize(
    "option,code",
    [({"callset": "chrm"}, "invalid_callset"), ({"refresh": "yes"}, "invalid_refresh")],
)
def test_an_invalid_option_names_a_prior_it_did_not_use(monkeypatch, option, code):
    tool, calls = _scripted([_Response(_found(_variant()))], monkeypatch)

    result = tool.run(
        dict(
            {"variant_id": "1-100-A-G", "observation_id": "gnomad_" + "2" * 64},
            **option,
        )
    )

    assert calls == []
    reuse = result["observation_reuse"]
    assert reuse["reused"] is False
    assert reuse["reason"] == code
    assert reuse["fresh_lookup"] == "invalid_query"
    assert result["lookup_status"] == "invalid_query"


def test_a_prior_from_a_dataset_with_no_known_assembly_is_refused(monkeypatch):
    prior = _stored_prior(monkeypatch, dataset="gnomad_r9_future", dataset_release=None)
    tool, _calls = _scripted([_Response(_found(_variant()))], monkeypatch)

    result = tool.run(
        {
            "variant_id": "1-100-A-G",
            "dataset": "gnomad_r9_future",
            "observation_id": prior["observation_id"],
        }
    )

    assert result["status"] == "success"  # a plain lookup answers
    assert result["observation_reuse"]["reused"] is False
    assert result["observation_reuse"]["reason"] == "assembly_unknown"
    assert result["observation_reuse"]["expected"]["reference_genome"] is None


def test_a_refresh_whose_control_fails_is_unassessed_and_keeps_the_prior(monkeypatch):
    prior = _stored_prior(monkeypatch)
    GNOMAD_SELF_TEST_CACHE.clear()  # the control must be probed, and must fail
    tool, _calls = _scripted([_Response(_control(rsid="rs999999"))], monkeypatch)

    result = tool.run(
        {
            "variant_id": "1-100-A-G",
            "observation_id": prior["observation_id"],
            "refresh": True,
        }
    )

    assert result["status"] == "error"
    assert result["error_code"] == "self_test_mismatch"
    assert result["observation_reuse"]["fresh_lookup"] == "unassessed"
    assert result["retained_observation"] == prior


def test_refresh_must_be_a_boolean(monkeypatch):
    tool, calls = _scripted([_Response(_found(_variant()))], monkeypatch)

    result = tool.run({"variant_id": "1-100-A-G", "refresh": "yes"})

    assert calls == []
    assert result["status"] == "error"
    assert result["error_code"] == "invalid_refresh"
    assert result["lookup_status"] == "invalid_query"


# --- a miss is never an absence ------------------------------------------------


def test_a_verified_miss_for_an_indel_claims_no_absence(monkeypatch):
    """Control: a miss is still a miss. New: it says what the miss is not."""
    _prime_control()
    tool, _calls = _scripted([_Response(MISS)], monkeypatch)

    result = tool.run({"variant_id": "1-100-A-AG"})

    assert result["status"] == "error"
    assert result["error_code"] == "not_found"
    assert result["lookup_status"] == "not_found"
    absence = result["absence"]
    assert absence["status"] == "uncertain"
    assert absence["detectability"]["status"] == "uncertain"
    assert absence["detectability"]["allele_specific"] is False
    assert "covered" not in json.dumps(absence)  # not even as a word
    assert "not AC=0" in absence["note"]


def test_a_verified_miss_for_an_snv_is_not_a_verified_absence_either(monkeypatch):
    _prime_control()
    tool, _calls = _scripted([_Response(MISS)], monkeypatch)

    result = tool.run({"variant_id": "1-100-A-G"})

    absence = result["absence"]
    assert absence["status"] == "not_verified"
    assert absence["detectability"]["status"] == "snv_site"
    assert absence["detectability"]["allele_specific"] is True
    assert "gnomad_get_site_allele_number" in absence["note"]


def test_an_unverified_miss_carries_no_absence_block(monkeypatch):
    """Without a passed control a miss is a service error, so there is nothing
    to qualify."""
    tool, _calls = _scripted([_Response(MISS)], monkeypatch)

    result = tool.run({"variant_id": "1-100-A-G"})

    assert result["error_code"] == "self_test_failed"
    assert result["lookup_status"] == "service_error"
    assert "absence" not in result


def test_a_verified_miss_on_refresh_keeps_the_prior_and_claims_no_absence(monkeypatch):
    prior = _stored_prior(monkeypatch, variant_id="1-100-A-AG")
    _prime_control()
    tool, _calls = _scripted([_Response(MISS)], monkeypatch)

    result = tool.run(
        {
            "variant_id": "1-100-A-AG",
            "observation_id": prior["observation_id"],
            "refresh": True,
        }
    )

    assert result["error_code"] == "not_found"
    assert result["observation_reuse"]["fresh_lookup"] == "not_found"
    assert result["observation_reuse"]["reused"] is True
    assert result["retained_observation"] == prior
    assert result["absence"]["status"] == "uncertain"


def test_an_answer_about_another_variant_on_refresh_keeps_the_prior(monkeypatch):
    prior = _stored_prior(monkeypatch)
    _prime_control()
    tool, _calls = _scripted([_Response(_found(_variant("1-100-A-T")))], monkeypatch)

    result = tool.run(
        {
            "variant_id": "1-100-A-G",
            "observation_id": prior["observation_id"],
            "refresh": True,
        }
    )

    assert result["status"] == "error"
    assert result["error_code"] == "variant_mismatch"
    assert result["observation_reuse"]["fresh_lookup"] == "unassessed"
    assert result["retained_observation"] == prior


# --- the engine's result cache -------------------------------------------------


def test_refresh_cache_keys_are_unique_per_call_and_short_lived():
    tool = gnomADGetVariantPopulations(TOOL_CONFIG)

    plain = {"variant_id": "1-100-A-G"}
    assert tool.get_cache_key(plain) == tool.get_cache_key(dict(plain))
    refresh = dict(plain, refresh=True)
    first = tool.get_cache_key(refresh)
    second = tool.get_cache_key(refresh)
    assert first != second  # a second refresh is never a replay of the first
    assert first != tool.get_cache_key(plain)

    # A refresh result is stored under a key nothing will read again; a short
    # TTL lets the store purge it.
    assert tool.get_cache_ttl({"status": "success", "data": {}}) is None
    ttl = tool.get_cache_ttl(
        {"status": "success", "data": {}, "diagnostics": {"refresh": True}}
    )
    assert ttl is not None and ttl <= 300


def _engine(monkeypatch):
    from tooluniverse import ToolUniverse

    tu = ToolUniverse(tool_files={}, keep_default_tools=False)
    tu.register_custom_tool(
        gnomADGetVariantPopulations,
        tool_name="gnomad_get_variant_populations",
        tool_config=ENTRY,
    )
    posts = []

    def post(self, url, json=None, timeout=None):  # noqa: ARG001
        posts.append(json)
        return _Response(_found(_variant()))

    monkeypatch.setattr(requests.Session, "post", post)
    return tu, posts


def _call(tu, arguments):
    return tu.run_one_function(
        {"name": "gnomad_get_variant_populations", "arguments": arguments},
        use_cache=True,
    )


def test_a_refresh_is_never_served_from_the_result_cache(cache_env, monkeypatch):
    tu, posts = _engine(monkeypatch)
    try:
        _prime_control()
        arguments = {"variant_id": "1-100-A-G"}

        assert _call(tu, arguments)["status"] == "success"
        assert _call(tu, dict(arguments))["status"] == "success"
        assert len(posts) == 1  # the second plain call was a cache hit

        refresh = dict(arguments, refresh=True)
        assert _call(tu, refresh)["status"] == "success"
        assert _call(tu, dict(refresh))["status"] == "success"
        assert len(posts) == 3  # each refresh reached gnomAD

        assert _call(tu, dict(arguments))["status"] == "success"
        assert len(posts) == 3  # the plain answer is still cached
    finally:
        tu.close()


def test_a_failed_refresh_that_retains_a_prior_is_not_replayed_over_the_next_answer(
    cache_env, monkeypatch
):
    """A 429 on refresh carries valid evidence (the retained prior), so it is
    exactly the answer a cache would love to keep. It must stay an error
    envelope: stored as a success, it would be replayed with no expiry and the
    genuine fresh answer of a later call would never be seen."""
    prior = _stored_prior(monkeypatch)
    tu, posts = _engine(monkeypatch)
    try:
        _prime_control()
        good = _Response(_found(_variant()))
        outcomes = [_Response({}, 429, text=GNOMAD_429_BODY)] * 5 + [good]

        def post(self, url, json=None, timeout=None):  # noqa: ARG001
            posts.append(json)
            return outcomes[min(len(posts) - 1, len(outcomes) - 1)]

        monkeypatch.setattr(requests.Session, "post", post)
        arguments = {
            "variant_id": "1-100-A-G",
            "observation_id": prior["observation_id"],
            "refresh": True,
        }

        first = _call(tu, dict(arguments))

        assert first["status"] == "error"  # despite the evidence it carries
        assert first["error_code"] == "rate_limited"
        assert first["retained_observation"] == prior
        second = _call(tu, dict(arguments))
        assert second["status"] == "success"
        assert second["observation_reuse"]["outcome"] == "unchanged"
        assert len(posts) == 6  # the failure was not stored in place of a retry
    finally:
        tu.close()


# --- the published contract ----------------------------------------------------


def test_the_catalog_declares_the_reuse_options():
    properties = ENTRY["parameter"]["properties"]

    assert properties["callset"]["enum"] == ["joint", "genome", "exome"]
    assert properties["observation_id"]["type"] == "string"
    assert properties["refresh"]["type"] == "boolean"
    assert properties["refresh"]["default"] is False
    assert ENTRY["parameter"]["required"] == ["variant_id"]
    # Only gnomad_r4 is pinned; the catalog must not promise a reusable
    # release for any other dataset.
    assert "gnomad_r4" in properties["observation_id"]["description"]
    for name in ("callset", "observation_id", "refresh"):
        assert properties[name]["description"]
    assert "diagnostics" in ENTRY["description"]


def test_the_sdk_wrapper_exposes_the_reuse_options():
    from tooluniverse import tools as sdk

    parameters = inspect.signature(sdk.gnomad_get_variant_populations).parameters
    positional = [
        name
        for name, p in parameters.items()
        if p.default is inspect.Parameter.empty
        and p.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    ]

    assert positional == ["variant_id"]
    for name in ("callset", "observation_id", "refresh"):
        assert name in parameters
        assert parameters[name].default is None or name == "refresh"
