"""CSpec-aware gnomAD frequency observations and rule evaluation."""

import pytest
import requests

from tooluniverse.frequency_evidence import (
    evaluate_frequency_rule,
    parse_frequency_rule,
)
from tooluniverse.gnomad_tool import gnomADGetVariantPopulations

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


class _Response:
    def __init__(self, payload, status_code=200, retry_after=None):
        self.payload = payload
        self.status_code = status_code
        self.url = "https://gnomad.broadinstitute.org/api"
        self.text = "rate limited" if status_code == 429 else ""
        self.headers = {}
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


def _tool(response):
    tool = gnomADGetVariantPopulations(TOOL_CONFIG)
    tool.session.post = lambda *_args, **_kwargs: response
    tool.session.request = lambda *_args, **_kwargs: response
    return tool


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
    assert observation["reference_genome"] == "GRCh38"
    assert observation["af"] is None  # AN=0 is unknown, not zero
    assert observation["faf95"]["popmax"] == 0.0  # a real zero stays zero
    assert observation["faf99"]["popmax"] == 0.0
    assert observation["fafmax"]["faf95_max_gen_anc"] == "nfe"
    assert observation["populations"][0]["homozygote_count"] == 0
    assert observation["filters"] == []


def test_429_retry_after_is_honoured(monkeypatch):
    payload = _payload(_joint(), {"popmax": 0.0, "popmax_population": "nfe"})
    responses = [_Response({}, 429, "0.01"), _Response(payload)]
    tool = gnomADGetVariantPopulations(TOOL_CONFIG)
    calls = []

    def request(*_args, **_kwargs):
        calls.append(1)
        return responses[len(calls) - 1]

    tool.session.request = request
    sleeps = []
    monkeypatch.setattr("tooluniverse.http_utils.time.sleep", sleeps.append)

    result = tool.run({"variant_id": "1-100-A-G", "include_frequency_evidence": True})

    assert result["status"] == "success"
    assert len(calls) == 2
    assert sleeps and sleeps[0] >= 0.01


def test_429_exhaustion_is_an_error(monkeypatch):
    tool = gnomADGetVariantPopulations(TOOL_CONFIG)
    calls = []

    def request(*_args, **_kwargs):
        calls.append(1)
        return _Response({}, 429, "0")

    tool.session.request = request
    monkeypatch.setattr("tooluniverse.http_utils.time.sleep", lambda _seconds: None)

    result = tool.run({"variant_id": "1-100-A-G", "include_frequency_evidence": True})

    assert result["status"] == "error"
    assert len(calls) == 3


def test_joint_grpmax_faf95_does_not_accept_single_layer_substitute():
    rule = parse_frequency_rule(
        "PM2",
        "Supporting",
        "Joint Grpmax FAF95 <= 0.0001 in gnomAD v4.1",
        "synthetic:GN094",
    )
    observation = {
        "dataset": "gnomad_r4",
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
        "callset": "joint",
        "faf95": {"popmax": 0.00005},
    }
    not_met_observation = {
        "dataset": "gnomad_r4",
        "callset": "joint",
        "faf95": {"popmax": 0.0002},
    }

    assert evaluate_frequency_rule(rule, met_observation)["status"] == "met"
    assert evaluate_frequency_rule(rule, not_met_observation)["status"] == "not_met"


def test_founder_exception_is_explicit_not_a_whitelist():
    rule = parse_frequency_rule(
        "PM2",
        "Supporting",
        "Joint Grpmax FAF95 <= 0.0001 in gnomAD v4.1, except documented founder variants",
        "synthetic:GN115",
    )
    observation = {
        "dataset": "gnomad_r4",
        "callset": "joint",
        "faf95": {"popmax": 0.01},
        "founder": True,
    }

    outcome = evaluate_frequency_rule(rule, observation)
    assert outcome["status"] == "met"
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
