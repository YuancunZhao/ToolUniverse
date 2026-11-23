"""Verified-CSpec combination execution and runtime receipt validation."""

import json

import pytest

from tooluniverse.clinical_calculators_tool import ClinicalCalculatorTool
from tooluniverse.frequency_evidence import store_frequency_observation

pytestmark = pytest.mark.unit

PATHOGENIC = [
    "PVS1",
    "PS1",
    "PS2",
    "PS3",
    "PS4",
    "PM1",
    "PM2",
    "PM3",
    "PM4",
    "PM5",
    "PM6",
    "PP1",
    "PP2",
    "PP3",
    "PP4",
    "PP5",
]
BENIGN = [
    "BA1",
    "BS1",
    "BS2",
    "BS3",
    "BS4",
    "BP1",
    "BP2",
    "BP3",
    "BP4",
    "BP5",
    "BP6",
    "BP7",
]
CRITERIA = PATHOGENIC + BENIGN


def _ev(criterion, status="not_assessed", strength=None, **extra):
    record = {
        "criterion": criterion,
        "status": status,
        "strength": strength,
        "rationale": "synthetic public rule fact" if status == "met" else "",
        "source_refs": ["synthetic:public"] if status == "met" else [],
        "rule_refs": ["synthetic:rule"] if status == "met" else [],
        "evidence_ids": [f"fact-{criterion}"] if status == "met" else [],
    }
    record.update(extra)
    return record


def _arguments(
    spec_id=None,
    combination_method=None,
    evidence=None,
    resolution_id=None,
    response_mode="full",
):
    resolved = spec_id is not None
    rule_context = {
        "cspec_lookup_status": "released_spec_found"
        if resolved
        else "no_released_spec",
        "specification": {
            "id": spec_id,
            "version": "1.0",
            "source_url": f"https://cspec.example/{spec_id}",
            "vcep": "Synthetic public VCEP",
        }
        if resolved
        else None,
        "applicable_rules_complete": True,
        "combination_method": combination_method
        or ("cspec_combination_v1" if resolved else "tavtigian2020"),
        "response_mode": response_mode,
    }
    if resolution_id:
        rule_context["resolution_id"] = resolution_id
    return {
        "variant_context": {
            "variant": "NM_999999.1:c.1000C>T",
            "gene": "TESTGENE",
            "disease": "Synthetic public disease",
            "inheritance_mode": "Autosomal dominant inheritance",
        },
        "rule_context": rule_context,
        "evidence": evidence or [_ev(code) for code in CRITERIA],
        "blocking_issues": [],
    }


def _tool():
    return ClinicalCalculatorTool(
        {
            "name": "ACMG_calculate_classification",
            "fields": {"calculator": "acmg_classification"},
        }
    )


def _snapshot(tmp_path, spec_id, status="resolved", rule_set_id="official-rules"):
    resolution_id = f"cspec_{spec_id.lower()}_test"
    response = {
        "resolution_status": status,
        "resolution_id": resolution_id,
        "spec_id": spec_id,
        "version": "1.0",
        "rule_set_id": rule_set_id,
        "historical": False,
        "scene": {"gene": "TESTGENE"},
        "sources": {"official_page": f"https://cspec.example/{spec_id}"},
    }
    snapshot = {"resolution_id": resolution_id, "response": response}
    path = tmp_path / f"{resolution_id}.json"
    path.write_text(json.dumps(snapshot))
    return resolution_id


def _run_with_snapshot(tmp_path, monkeypatch, spec_id, **kwargs):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    snapshot_id = _snapshot(tmp_path, spec_id)
    if spec_id in {"GN094", "GN003"}:
        kwargs["resolution_id"] = snapshot_id
    return _tool().run(_arguments(spec_id=spec_id, **kwargs))


def test_gn094_single_supporting_benign_does_not_overclassify(tmp_path, monkeypatch):
    evidence = [_ev(code) for code in CRITERIA]
    evidence[CRITERIA.index("BP4")] = _ev("BP4", "met", "Supporting")

    result = _run_with_snapshot(tmp_path, monkeypatch, "GN094", evidence=evidence)

    assert result["data"]["classification_status"] == "needs_review"
    assert result["data"]["classification"] is None
    assert "total_score" not in result["data"]


def test_gn094_two_supporting_benign_rows_hit_official_rule(tmp_path, monkeypatch):
    evidence = [_ev(code) for code in CRITERIA]
    for code in ("BP4", "BP7"):
        evidence[CRITERIA.index(code)] = _ev(code, "met", "Supporting")

    result = _run_with_snapshot(tmp_path, monkeypatch, "GN094", evidence=evidence)

    data = result["data"]
    assert data["classification_status"] == "computed"
    assert data["classification"] == "Likely Benign"
    assert data["combination_matches"][0]["classification"] == "Likely Benign"
    assert data["combination_matches"][0]["source_url"].endswith("GN094")
    assert "total_score" not in data


def test_opposite_combination_results_require_review(tmp_path, monkeypatch):
    evidence = [_ev(code) for code in CRITERIA]
    for code in ("PS1", "PS3", "PS4", "BP4", "BP7"):
        evidence[CRITERIA.index(code)] = _ev(
            code, "met", "Strong" if code == "PS1" else "Supporting"
        )

    result = _run_with_snapshot(tmp_path, monkeypatch, "GN094", evidence=evidence)

    assert result["data"]["classification_status"] == "needs_review"
    assert result["data"]["classification"] is None


def test_pten_standalone_ba1_and_supporting_combination(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))
    observation_id = store_frequency_observation(
        {
            "dataset": "gnomad_r4",
            "callset": "joint",
            "faf95": {"popmax": 0.00057},
        }
    )
    ba1_evidence = [_ev(code) for code in CRITERIA]
    ba1_evidence[CRITERIA.index("BA1")] = _ev(
        "BA1", "met", "StandAlone", frequency_observation_ids=[observation_id]
    )
    ba1 = _run_with_snapshot(tmp_path, monkeypatch, "GN003", evidence=ba1_evidence)
    assert ba1["data"]["classification"] == "Benign"

    supporting = [_ev(code) for code in CRITERIA]
    bs1_observation = store_frequency_observation(
        {
            "dataset": "gnomad_r4",
            "callset": "joint",
            "faf95": {"popmax": 0.0001},
        }
    )
    supporting[CRITERIA.index("BS1")] = _ev(
        "BS1", "met", "Supporting", frequency_observation_ids=[bs1_observation]
    )
    supporting[CRITERIA.index("BS2")] = _ev("BS2", "met", "Supporting")
    likely = _run_with_snapshot(tmp_path, monkeypatch, "GN003", evidence=supporting)
    assert likely["data"]["classification"] == "Likely Benign"


def test_missing_resolution_receipt_pauses_instead_of_generic_fallback(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))

    result = _tool().run(_arguments(spec_id="GN094", resolution_id="cspec_missing"))

    assert result["data"]["classification_status"] == "needs_review"
    assert result["data"]["classification"] is None


def test_no_applicable_receipt_protects_generic_points(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    snapshot_id = _snapshot(tmp_path, "GENERIC", status="no_applicable_spec")
    evidence = [_ev(code) for code in CRITERIA]
    evidence[CRITERIA.index("PVS1")] = _ev("PVS1", "met", "VeryStrong")
    evidence[CRITERIA.index("PM2")] = _ev("PM2", "met", "Supporting")

    result = _tool().run(_arguments(resolution_id=snapshot_id, evidence=evidence))

    assert result["data"]["classification"] == "Likely Pathogenic"
    assert result["data"]["total_score"] == 9


def test_legacy_case3_and_fractional_boundary_are_unchanged():
    evidence = [_ev(code) for code in CRITERIA]
    evidence[CRITERIA.index("PVS1")] = _ev("PVS1", "met", "VeryStrong")
    evidence[CRITERIA.index("PM2")] = _ev("PM2", "met", "Supporting")
    result = _tool().run(_arguments(evidence=evidence))
    assert result["data"]["total_score"] == 9

    fractional = [_ev(code) for code in CRITERIA]
    fractional[CRITERIA.index("PM2")] = _ev("PM2", "met", "Supporting")
    fractional[CRITERIA.index("PP3")] = _ev("PP3", "met", "Moderate")
    fractional[CRITERIA.index("PP4")] = _ev("PP4", "met", "Moderate", svi_points=2.99)
    bounded = _tool().run(_arguments(evidence=fractional))
    assert bounded["data"]["classification"] == "VUS"
    assert bounded["data"]["total_score"] == 5.99


def test_summary_omits_evidence_and_leads_with_outcome(tmp_path, monkeypatch):
    evidence = [_ev(code) for code in CRITERIA]
    for code in ("BP4", "BP7"):
        evidence[CRITERIA.index(code)] = _ev(code, "met", "Supporting")

    result = _run_with_snapshot(
        tmp_path, monkeypatch, "GN094", evidence=evidence, response_mode="summary"
    )

    data = result["data"]
    assert "evidence" not in data
    assert "combination_matches" in data
    assert list(data)[:4] == [
        "classification_status",
        "classification",
        "method",
        "resolution",
    ]


def test_met_frequency_item_requires_matching_observation(tmp_path, monkeypatch):
    evidence = [_ev(code) for code in CRITERIA]
    evidence[CRITERIA.index("PM2")] = _ev("PM2", "met", "Supporting")

    result = _run_with_snapshot(tmp_path, monkeypatch, "GN003", evidence=evidence)

    assert result["data"]["classification_status"] == "needs_review"
    assert any(
        reason["reason"] == "frequency_observation_missing"
        for reason in result["data"]["review_reasons"]
    )


def test_valid_frequency_observation_supports_verified_rule(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))
    observation = {
        "dataset": "gnomad_r4",
        "callset": "joint",
        "faf95": {"popmax": 0.0},
    }
    observation_id = store_frequency_observation(observation)
    evidence = [_ev(code) for code in CRITERIA]
    evidence[CRITERIA.index("PM2")] = _ev(
        "PM2", "met", "Supporting", frequency_observation_ids=[observation_id]
    )
    evidence[CRITERIA.index("PS1")] = _ev("PS1", "met", "Strong")
    evidence[CRITERIA.index("PP3")] = _ev("PP3", "met", "Supporting")

    result = _run_with_snapshot(tmp_path, monkeypatch, "GN003", evidence=evidence)

    assert result["data"]["classification"] == "Likely Pathogenic"
    assert (
        result["data"]["frequency_validations"][0]["observation_id"] == observation_id
    )


def test_frequency_observation_wrong_layer_pauses(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))
    observation = {
        "dataset": "gnomad_r4",
        "callset": "exome",
        "faf95": {"popmax": 0.0},
    }
    observation_id = store_frequency_observation(observation)
    evidence = [_ev(code) for code in CRITERIA]
    evidence[CRITERIA.index("PM2")] = _ev(
        "PM2", "met", "Supporting", frequency_observation_ids=[observation_id]
    )

    result = _run_with_snapshot(tmp_path, monkeypatch, "GN003", evidence=evidence)

    assert result["data"]["classification_status"] == "needs_review"
    assert any(
        reason["reason"] == "frequency_observation_mismatch"
        for reason in result["data"]["review_reasons"]
    )


def test_self_declared_tavtigian_does_not_replace_official_combination(
    tmp_path, monkeypatch
):
    result = _run_with_snapshot(
        tmp_path, monkeypatch, "GN094", combination_method="tavtigian2020"
    )

    assert result["data"]["classification_status"] == "needs_review"
    assert any(
        reason["reason"] == "unsupported_combination_method"
        for reason in result["data"]["review_reasons"]
    )


def test_historical_snapshot_is_explicitly_labelled(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    snapshot_id = _snapshot(tmp_path, "GN094")
    evidence = [_ev(code) for code in CRITERIA]
    for code in ("BP4", "BP7"):
        evidence[CRITERIA.index(code)] = _ev(code, "met", "Supporting")

    result = _tool().run(
        _arguments(spec_id="GN094", resolution_id=snapshot_id, evidence=evidence)
    )

    assert result["data"]["resolution"]["historical"] is True
