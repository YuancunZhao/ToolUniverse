"""CSpec-aware gnomAD frequency observations and rule evaluation."""

from helpers.lookup_health import healthy_catalog as healthy_catalog
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import pytest
import requests

from tooluniverse.frequency_evidence import (
    evaluate_frequency_rule,
    parse_frequency_rule,
)
from tooluniverse.gnomad_tool import gnomADGetVariantPopulations, gnomADGraphQLQueryTool

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _public_observation_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))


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
FIXED_NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)


class _Response:
    def __init__(self, payload, status_code=200, retry_after=None, text=""):
        self.payload = payload
        self.status_code = status_code
        self.url = "https://gnomad.broadinstitute.org/api"
        self.text = text
        self.headers = {}
        if status_code == 429:
            self.headers["Content-Type"] = "text/html; charset=UTF-8"
        if retry_after is not None:
            self.headers["Retry-After"] = retry_after

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(str(self.status_code), response=self)

    def json(self):
        return self.payload


def _payload(joint=None, faf95=None, faf99=None):
    joint = dict(joint or {})
    if faf95 is not None:
        joint["faf95"] = faf95
    if faf99 is not None:
        joint["faf99"] = faf99
    return {
        "data": {
            "variant": {
                "variant_id": "1-100-A-G",
                "reference_genome": "GRCh38",
                "chrom": "1",
                "pos": 100,
                "ref": "A",
                "alt": "G",
                "rsid": "rs1",
                "genome": None,
                "exome": None,
                "joint": joint,
            }
        }
    }


def _joint(ac=0, an=0):
    return {
        "ac": ac,
        "an": an,
        "homozygote_count": 0,
        "filters": [],
        "populations": [{"id": "nfe", "ac": ac, "an": an, "homozygote_count": 0}],
        "fafmax": {
            "faf95_max": 0.0,
            "faf95_max_gen_anc": "nfe",
            "faf99_max": 0.0,
            "faf99_max_gen_anc": "nfe",
        },
    }


def _good_response():
    return _Response(_payload(_joint(), {"popmax": 0.0, "popmax_population": "nfe"}))


def _tool(response):
    tool = gnomADGetVariantPopulations(TOOL_CONFIG)
    tool.session.post = lambda *_args, **_kwargs: response
    tool.session.request = lambda *_args, **_kwargs: response  # never the network
    return tool


def _scripted(scripts, monkeypatch, sleeps=None, config=TOOL_CONFIG):
    """A tool whose transport replays ``scripts``; exceptions are raised.

    The last item repeats, so a one-item list is a persistent condition.
    ``sleeps`` collects every backoff instead of sleeping.
    """
    tool = gnomADGetVariantPopulations(config)
    calls = []

    def post(*_args, **_kwargs):
        item = scripts[min(len(calls), len(scripts) - 1)]
        calls.append(item)
        if isinstance(item, BaseException):
            raise item
        return item

    tool.session.post = post
    tool.session.request = post  # never the network
    monkeypatch.setattr(
        "tooluniverse.gnomad_tool.time.sleep",
        sleeps.append if sleeps is not None else (lambda _seconds: None),
    )
    return tool, calls


def _http_date(seconds_from_now):
    return format_datetime(FIXED_NOW + timedelta(seconds=seconds_from_now), usegmt=True)


def test_legacy_response_has_no_frequency_evidence():
    response = _Response(
        _payload(_joint(), {"popmax": 0.0, "popmax_population": "nfe"})
    )
    result = _tool(response).run({"variant_id": "1-100-A-G"})

    assert result["status"] == "success"
    assert "frequency_evidence" not in result["data"]


def test_opt_in_observation_binds_official_fields_and_real_zero():
    response = _Response(
        _payload(
            _joint(),
            {"popmax": 0.0, "popmax_population": "nfe"},
            {"popmax": 0.0, "popmax_population": "nfe"},
        )
    )
    result = _tool(response).run(
        {"variant_id": "1-100-A-G", "include_frequency_evidence": True}
    )

    observation = result["data"]["frequency_evidence"][0]
    assert observation["observation_id"].startswith("gnomad_")
    assert observation["callset"] == "joint"
    assert observation["dataset"] == "gnomad_r4"
    assert observation["dataset_release"] == "4.1"
    assert observation["reference_genome"] == "GRCh38"
    assert observation["af"] is None  # AN=0 is unknown, not zero
    assert observation["faf95"]["popmax"] == 0.0  # a real zero stays zero
    assert observation["faf99"]["popmax"] == 0.0
    assert observation["fafmax"]["faf95_max_gen_anc"] == "nfe"
    assert observation["populations"][0]["homozygote_count"] == 0
    assert observation["filters"] == []


def test_429_retry_after_seconds_is_honoured(monkeypatch):
    sleeps = []
    tool, calls = _scripted(
        [_Response({}, 429, "5"), _good_response()], monkeypatch, sleeps
    )

    result = tool.run({"variant_id": "1-100-A-G", "include_frequency_evidence": True})

    assert result["status"] == "success"
    assert result["lookup_status"] == "found"
    assert len(calls) == 2
    assert 5.0 <= sleeps[0] <= 6.0  # Retry-After (5 s) + bounded non-negative jitter
    assert result["retry"]["attempts"] == 2
    assert result["retry"]["status_codes"] == [429, 200]
    assert result["retry"]["retry_after_seconds"] == 5.0
    assert result["retry"]["retry_after_format"] == "seconds"
    assert result["retry"]["exhausted"] is False
    assert "retry" not in result["data"]  # the payload is unchanged by the retry


def test_429_retry_after_http_date_over_budget_stops_with_next_allowed_time(
    monkeypatch,
):
    monkeypatch.setattr("tooluniverse.gnomad_tool._utcnow", lambda: FIXED_NOW)
    sleeps = []
    tool, calls = _scripted(
        [_Response({}, 429, _http_date(120)), _good_response()], monkeypatch, sleeps
    )

    result = tool.run({"variant_id": "1-100-A-G", "include_frequency_evidence": True})

    assert result["status"] == "error"
    assert result["lookup_status"] == "rate_limited"
    assert result["error_code"] == "rate_limited"
    assert len(calls) == 1
    assert sleeps == []  # 120 s exceeds 90 s budget; stops without oversleeping
    retry = result["retry"]
    assert retry["retry_after_seconds"] == 120.0
    assert retry["retry_after_format"] == "http_date"
    assert retry["budget_exceeded"] is True
    assert retry["exhausted"] is True
    assert retry["next_allowed_time"] is not None


def test_429_http_date_within_budget_waits_at_least_the_advertised_time(monkeypatch):
    monkeypatch.setattr("tooluniverse.gnomad_tool._utcnow", lambda: FIXED_NOW)
    sleeps = []
    tool, _calls = _scripted(
        [_Response({}, 429, _http_date(5)), _good_response()], monkeypatch, sleeps
    )

    result = tool.run({"variant_id": "1-100-A-G", "include_frequency_evidence": True})

    assert result["status"] == "success"
    assert 5.0 <= sleeps[0] <= 6.0
    assert result["retry"]["budget_exceeded"] is False
    assert result["retry"]["retry_after_seconds"] == 5.0


def test_429_without_retry_after_uses_bounded_backoff(monkeypatch):
    sleeps = []
    tool, calls = _scripted(
        [_Response({}, 429, text=GNOMAD_429_BODY), _good_response()],
        monkeypatch,
        sleeps,
    )

    result = tool.run({"variant_id": "1-100-A-G", "include_frequency_evidence": True})

    assert result["status"] == "success"
    assert len(calls) == 2
    assert 2.0 <= sleeps[0] <= 2.5
    assert result["retry"]["retry_after_format"] is None
    assert result["retry"]["retry_after_seconds"] is None
    assert result["retry"]["budget_exceeded"] is False


def test_persistent_429_is_a_structured_rate_limit_never_not_found(monkeypatch):
    # The legacy default path (no include_frequency_evidence) retries too.
    sleeps = []
    tool, calls = _scripted(
        [_Response({}, 429, text=GNOMAD_429_BODY)], monkeypatch, sleeps
    )

    result = tool.run({"variant_id": "1-100-A-G"})

    assert result["status"] == "error"
    assert result["lookup_status"] == "rate_limited"
    assert len(calls) == 5
    assert len(sleeps) == 4
    assert sum(sleeps) >= 30.0
    # Existing fields are kept verbatim ...
    assert result["error"] == "gnomAD API returned HTTP 429"
    assert result["status_code"] == 429
    assert result["url"] == "https://gnomad.broadinstitute.org/api"
    assert result["detail"] == GNOMAD_429_BODY
    assert result["data"] is None
    # ... and the structured outcome is added.
    assert result["error_code"] == "rate_limited"
    assert result["retryable"] is True
    assert result["retry"]["attempts"] == 5
    assert result["retry"]["max_attempts"] == 5
    assert result["retry"]["exhausted"] is True
    assert result["retry"]["status_codes"] == [429, 429, 429, 429, 429]
    assert result["retry"]["waited_seconds"] >= 30.0
    assert len(result["retry"]["wait_history"]) == 4
    assert "No variant found" not in result["error"]
    assert "No data returned" not in result["error"]


def test_429_exhaustion_with_retry_after_keeps_the_last_header(monkeypatch):
    sleeps = []
    tool, calls = _scripted([_Response({}, 429, "0")], monkeypatch, sleeps)

    result = tool.run({"variant_id": "1-100-A-G", "include_frequency_evidence": True})

    assert result["status"] == "error"
    assert result["lookup_status"] == "rate_limited"
    assert len(calls) == 5
    assert len(sleeps) == 4
    assert result["retry"]["exhausted"] is True
    assert result["retry"]["retry_after_seconds"] == 0.0
    assert result["retry"]["retry_after_format"] == "seconds"


def test_unparseable_or_past_retry_after_never_blocks(monkeypatch):
    monkeypatch.setattr("tooluniverse.gnomad_tool._utcnow", lambda: FIXED_NOW)
    for header, fmt in (
        ("soon", None),
        (format_datetime(FIXED_NOW - timedelta(days=1), usegmt=True), "http_date"),
    ):
        sleeps = []
        tool, _calls = _scripted(
            [_Response({}, 429, header), _good_response()], monkeypatch, sleeps
        )

        result = tool.run(
            {"variant_id": "1-100-A-G", "include_frequency_evidence": True}
        )

        assert result["status"] == "success"
        assert 2.0 <= sleeps[0] <= 2.5  # backoff floor (2s) + jitter
        assert result["retry"]["retry_after_format"] is fmt
        if fmt == "http_date":
            assert result["retry"]["retry_after_seconds"] == 0.0  # clamped at now


@pytest.mark.parametrize(
    "exc",
    [
        requests.exceptions.ConnectionError("connection refused"),
        requests.exceptions.ConnectTimeout("connect timed out"),
        requests.exceptions.ReadTimeout("read timed out"),
    ],
)
def test_network_failure_is_retried_then_reported_as_transport(exc, monkeypatch):
    tool, calls = _scripted([exc], monkeypatch)

    result = tool.run({"variant_id": "1-100-A-G", "include_frequency_evidence": True})

    assert result["status"] == "error"
    assert result["lookup_status"] == "service_error"
    assert len(calls) == 5
    assert result["error_code"] == "transport_error"
    assert result["status_code"] is None
    assert result["data"] is None
    assert result["retryable"] is True
    assert result["retry"]["attempts"] == 5
    assert result["retry"]["max_attempts"] == 5
    assert result["retry"]["exhausted"] is True
    assert result["retry"]["status_codes"] == [None, None, None, None, None]
    assert "No variant found" not in result["error"]
    assert "No data returned" not in result["error"]


def test_network_failure_then_success_discloses_the_retry(monkeypatch):
    tool, calls = _scripted(
        [requests.exceptions.ConnectionError("reset"), _good_response()], monkeypatch
    )

    result = tool.run({"variant_id": "1-100-A-G", "include_frequency_evidence": True})

    assert result["status"] == "success"
    assert result["lookup_status"] == "found"
    assert len(calls) == 2
    assert result["retry"]["attempts"] == 2
    assert result["retry"]["status_codes"] == [None, 200]
    assert result["retry"]["exhausted"] is False


def test_unretried_success_carries_lookup_status_and_query():
    result = _tool(_good_response()).run({"variant_id": "1-100-A-G"})

    assert result["status"] == "success"
    assert result["lookup_status"] == "found"
    assert result["url"] == "https://gnomad.broadinstitute.org/api"
    assert result["query"]["variant_id"] == "1-100-A-G"
    assert result["query"]["dataset"] == "gnomad_r4"
    assert "retry" not in result


def test_graphql_not_found_is_not_a_rate_limit(monkeypatch):
    from tooluniverse.gnomad_tool import GNOMAD_SELF_TEST_CACHE

    GNOMAD_SELF_TEST_CACHE.clear()
    miss = {"errors": [{"message": "Variant not found"}], "data": {"variant": None}}
    control = {
        "data": {
            "variant": {
                "variant_id": "1-169549811-C-T",
                "reference_genome": "GRCh38",
                "chrom": "1",
                "pos": 169549811,
                "ref": "C",
                "alt": "T",
                "rsid": "rs6025",
            }
        }
    }
    tool, calls = _scripted([_Response(control), _Response(miss)], monkeypatch)

    result = tool.run({"variant_id": "1-55039910-A-G"})

    assert result["status"] == "error"
    assert result["lookup_status"] == "not_found"
    assert len(calls) == 2  # 1 miss + 1 positive control self-test
    assert result["error"] == "Variant not found"
    assert result["status_code"] == 200
    assert result["data"] is None
    assert result["error_code"] == "not_found"
    assert result["retryable"] is False
    assert result["self_test"]["passed"] is True
    assert "retry" not in result


def test_other_graphql_errors_are_labelled(monkeypatch):
    payload = {"errors": [{"message": "bad query"}], "data": None}
    tool, _calls = _scripted([_Response(payload)], monkeypatch)

    result = tool.run({"variant_id": "1-100-A-G"})

    assert result["error_code"] == "graphql_error"
    assert result["lookup_status"] == "service_error"
    assert result["retryable"] is False


@pytest.mark.parametrize(
    "status,expected_code,retried",
    [
        (404, "http_error", False),
        (400, "http_error", False),
        (503, "upstream_unavailable", True),
    ],
)
def test_http_statuses_are_classified(status, expected_code, retried, monkeypatch):
    tool, calls = _scripted([_Response({}, status, text="x")], monkeypatch)

    result = tool.run({"variant_id": "1-100-A-G"})

    assert result["status"] == "error"
    assert result["lookup_status"] == "service_error"
    assert len(calls) == (5 if retried else 1)
    assert result["error_code"] == expected_code
    assert result["retryable"] is retried
    assert ("retry" in result) is retried


def test_default_gnomad_tools_share_the_bounded_retry(monkeypatch):
    config = {
        "name": "gnomad_get_variant",
        "fields": {
            "query_schema": "query($variantId: String!, $dataset: DatasetId!) { variant(variantId: $variantId, dataset: $dataset) { variant_id } }",
            "variable_map": {"variant_id": "variantId", "dataset": "dataset"},
            "default_variables": {"dataset": "gnomad_r3"},
        },
    }
    calls = []

    def post(_self, url, json=None, timeout=None):  # noqa: ARG001
        calls.append(json["query"])
        return (
            _Response({}, 429, text=GNOMAD_429_BODY)
            if len(calls) == 1
            else _Response({"data": {"variant": {"variant_id": "1-100-A-G"}}})
        )

    monkeypatch.setattr(requests.Session, "post", post)
    monkeypatch.setattr("tooluniverse.gnomad_tool.time.sleep", lambda _seconds: None)

    result = gnomADGraphQLQueryTool(config).run({"variant_id": "1-100-A-G"})

    assert result["status"] == "success"
    assert len(calls) == 2
    assert result["retry"]["status_codes"] == [429, 200]
    assert result["data"]["dataset"] == "gnomad_r3"


def test_joint_grpmax_faf95_does_not_accept_single_layer_substitute():
    rule = parse_frequency_rule(
        "PM2",
        "Supporting",
        "Joint Grpmax FAF95 <= 0.0001 in gnomAD v4.1",
        "synthetic:GN094",
    )
    observation = {
        "dataset": "gnomad_r4",
        "dataset_release": "4.1",
        "reference_genome": "GRCh38",
        "callset": "exome",
        "faf95": {"popmax": 0.00005},
    }

    assert evaluate_frequency_rule(rule, observation)["status"] == "evidence_missing"


def test_joint_grpmax_faf95_met_and_not_met():
    rule = parse_frequency_rule(
        "PM2",
        "Supporting",
        "Joint Grpmax FAF95 <= 0.0001 in gnomAD v4.1",
        "synthetic:GN094",
    )
    met_observation = {
        "dataset": "gnomad_r4",
        "dataset_release": "4.1",
        "reference_genome": "GRCh38",
        "callset": "joint",
        "faf95": {"popmax": 0.00005},
    }
    not_met_observation = {
        "dataset": "gnomad_r4",
        "dataset_release": "4.1",
        "reference_genome": "GRCh38",
        "callset": "joint",
        "faf95": {"popmax": 0.0002},
    }

    assert evaluate_frequency_rule(rule, met_observation)["status"] == "met"
    assert evaluate_frequency_rule(rule, not_met_observation)["status"] == "not_met"


def test_founder_exception_is_an_exclusion_not_a_whitelist():
    rule = parse_frequency_rule(
        "PM2",
        "Supporting",
        "Joint Grpmax FAF95 <= 0.0001 in gnomAD v4.1, except documented founder variants",
        "synthetic:GN115",
    )
    observation = {
        "dataset": "gnomad_r4",
        "dataset_release": "4.1",
        "reference_genome": "GRCh38",
        "callset": "joint",
        "faf95": {"popmax": 0.01},
        "founder": True,
    }

    outcome = evaluate_frequency_rule(rule, observation)
    assert outcome["status"] == "not_met"
    assert outcome["reason"] == "founder_variant_excluded"
    assert outcome["exception"] == "documented founder variants"


def test_unknown_dataset_version_is_unresolved():
    rule = parse_frequency_rule(
        "PM2",
        "Supporting",
        "AF <= 0.0001 in the approved population resource",
        "synthetic:GN120",
    )

    assert rule["resolution_status"] == "unresolved"
    assert (
        evaluate_frequency_rule(rule, {"callset": "joint", "af": 0.0})["status"]
        == "unresolved"
    )


def test_pten_ba1_strict_threshold_and_pm3_not_applicable():
    rule = parse_frequency_rule(
        "BA1",
        "StandAlone",
        "Joint Grpmax FAF95 > 0.00056 in gnomAD v4.1",
        "synthetic:GN003",
    )
    observation = {
        "dataset": "gnomad_r4",
        "dataset_release": "4.1",
        "reference_genome": "GRCh38",
        "callset": "joint",
        "faf95": {"popmax": 0.00056},
    }
    assert evaluate_frequency_rule(rule, observation)["status"] == "not_met"
    observation["faf95"]["popmax"] = 0.00057
    assert evaluate_frequency_rule(rule, observation)["status"] == "met"

    pm3 = parse_frequency_rule("PM3", "Strong", "not applicable", "synthetic:GN003")
    assert pm3["resolution_status"] == "not_applicable"


def test_percentage_is_normalized_to_fraction():
    rule = parse_frequency_rule(
        "BS1",
        "Strong",
        "FAF99 < 0.05% in gnomAD v2.1 genomes",
        "synthetic:percentage",
    )

    assert rule["threshold"] == 0.0005
    assert rule["measure"] == "faf99"
    assert rule["callset"] == "genome"
    assert rule["allowed_datasets"] == ["gnomad_r2_1"]


def _frequency_observation(**extra):
    observation = {
        "variant_id": "1-100-A-G",
        "reference_genome": "GRCh38",
        "dataset": "gnomad_r4",
        "dataset_release": "4.1",
        "callset": "joint",
        "faf95": {"popmax": 0.00005, "popmax_population": "nfe"},
    }
    observation.update(extra)
    return observation


def test_filtering_allele_frequency_without_confidence_is_unresolved():
    for text in (
        "Filtering allele frequency < 0.0001 in gnomAD v4.1 joint",
        "FAF < 0.0001 in gnomAD v4.1 joint",
    ):
        rule = parse_frequency_rule("PM2", "Supporting", text, "synthetic:FAF")
        assert rule["resolution_status"] == "unresolved"
        assert rule["measure"] is None
        assert evaluate_frequency_rule(rule, _frequency_observation())["status"] == (
            "unresolved"
        )


def test_grpmax_does_not_imply_joint_callset():
    rule = parse_frequency_rule(
        "PM2",
        "Supporting",
        "Grpmax FAF95 < 0.0001 in gnomAD v4.1",
        "synthetic:scope",
    )

    assert rule["resolution_status"] == "unresolved"
    assert rule["metric_scope"] == "grpmax"
    assert rule["callset"] is None


def test_dataset_release_must_match_exactly_not_dataset_prefix():
    rule = parse_frequency_rule(
        "PM2",
        "Supporting",
        "Joint Grpmax FAF95 < 0.0001 in gnomAD v4.1",
        "synthetic:release",
    )

    outcome = evaluate_frequency_rule(
        rule, _frequency_observation(dataset_release="4.0")
    )
    assert outcome["status"] == "unresolved"
    assert outcome["reason"] == "dataset_release_mismatch"


def test_grpmax_ancestry_must_match_rule():
    rule = parse_frequency_rule(
        "PM2",
        "Supporting",
        "Joint Grpmax FAF95 < 0.0001 in gnomAD v4.1 ancestry nfe",
        "synthetic:ancestry",
    )

    assert rule["ancestry"] == "nfe"
    outcome = evaluate_frequency_rule(
        rule,
        _frequency_observation(faf95={"popmax": 0.00005, "popmax_population": "afr"}),
    )
    assert outcome["status"] == "evidence_missing"
    assert outcome["reason"] == "required_ancestry_missing"


def test_founder_exclusion_is_not_met_and_unknown_founder_is_unresolved():
    rule = parse_frequency_rule(
        "PM2",
        "Supporting",
        "Joint Grpmax FAF95 <= 0.0001 in gnomAD v4.1, except documented founder variants",
        "synthetic:GN115",
    )

    excluded = evaluate_frequency_rule(rule, _frequency_observation(founder=True))
    unknown = evaluate_frequency_rule(rule, _frequency_observation(founder=None))
    ordinary = evaluate_frequency_rule(rule, _frequency_observation(founder=False))

    assert excluded["status"] == "not_met"
    assert excluded["reason"] == "founder_variant_excluded"
    assert unknown["status"] == "unresolved"
    assert unknown["reason"] == "founder_status_unknown"
    assert ordinary["status"] == "met"


def test_frequency_opt_in_is_request_local_on_shared_tool_instance():
    response = _good_response()
    tool = gnomADGetVariantPopulations(TOOL_CONFIG)
    calls = []

    def post(*_args, **kwargs):
        calls.append(kwargs["json"]["query"])
        return response

    tool.session.post = post
    original_query = tool.query_schema

    enhanced = tool.run({"variant_id": "1-100-A-G", "include_frequency_evidence": True})
    legacy = tool.run({"variant_id": "1-100-A-G"})

    assert enhanced["status"] == legacy["status"] == "success"
    assert "frequency_evidence" in enhanced["data"]
    assert "frequency_evidence" not in legacy["data"]
    assert " joint {" in calls[0]
    assert calls[1] == original_query
    assert tool.query_schema == original_query
    assert not hasattr(tool, "_include_frequency_evidence")
