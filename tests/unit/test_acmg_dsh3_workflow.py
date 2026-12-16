"""Offline integration of the ACMG preparation and assessment contract."""

import copy
import hashlib
import json

import pytest

from tooluniverse import cspec_runtime
from tooluniverse.clinical_calculators_tool import ClinicalCalculatorTool
from tooluniverse.frequency_evidence import store_frequency_observation


def _run(name, **arguments):
    return ClinicalCalculatorTool({"name": name, "fields": {"calculator": name}}).run(
        arguments
    )


@pytest.fixture
def worksheet(tmp_path, monkeypatch):
    cache = tmp_path / "cspec"
    cache.mkdir()
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(cache))
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path / "obs"))
    scene = {
        "gene": "RELA",
        "mondo_id": "MONDO:0032659",
        "inheritance_id": "HP:0000006",
        "criterion": None,
    }
    status = "no_applicable_spec"
    identity = {"spec_id": None, "version": None, "rule_set_id": None}
    material = {
        "identity": identity,
        "resolution_status": status,
        "scene": scene,
    }
    digest = hashlib.sha256(cspec_runtime._canonical(material).encode()).hexdigest()
    snapshot_id = "cspec_" + digest
    response = dict(
        identity,
        scene=scene,
        resolution_id=snapshot_id,
        resolution_status=status,
        material_sha256=digest,
        combination_method="tavtigian2020",
        historical=False,
        current_index_reconfirmed=True,
    )
    snapshot = {
        "resolution_id": snapshot_id,
        "material_sha256": digest,
        "response": response,
        "scene": scene,
        "public_material": material,
    }
    (cache / f"{snapshot_id}.json").write_text(json.dumps(snapshot))
    result = _run(
        "acmg_prepare_evidence",
        resolution_id=snapshot_id,
        variant="NM_021975.4:c.1515_1516del",
        genomic_id="11-65431321-TCG-T",
        reference_genome="GRCh38",
    )
    assert result["status"] == "success", result
    return result["data"]["request"]


def _met(request, code, strength, observation_id=None):
    row = next(r for r in request["evidence"] if r["criterion"] == code)
    row.update(
        status="met",
        strength=strength,
        rationale=f"Synthetic evidence for {code}",
        source_refs=["synthetic:fixture"],
        rule_refs=["synthetic:rule"],
        evidence_ids=[f"obs:{code}"],
        source_facts=[
            {
                "source_id": "synthetic:fixture",
                "subject_id": "synthetic:subject",
                "observation_type": "fixture",
                "observation_id": f"observation:{code}",
            }
        ],
    )
    if observation_id:
        row["frequency_observation_ids"] = [observation_id]


def _observation(request):
    return store_frequency_observation(
        {
            "source": {"api_url": "https://gnomad.broadinstitute.org/api"},
            "variant_id": request["variant_context"]["genomic_id"],
            "reference_genome": "GRCh38",
            "dataset": "gnomad_r4",
            "dataset_release": "4.1",
            "callset": "joint",
            "ac": 10,
            "an": 1605300,
            "af": 10 / 1605300,
            "filters": [],
            "faf95": {"popmax": 4.3e-6},
            "homozygote_count": 0,
        }
    )


def test_template_and_preflight(worksheet):
    """Copy the exact scene and report an incomplete review with no score."""
    vc = worksheet["variant_context"]
    assert vc["disease"] == "MONDO:0032659"
    assert vc["inheritance_mode"] == "HP:0000006"
    assert len(worksheet["evidence"]) == 28
    assert {
        r["criterion"] for r in worksheet["evidence"] if r["status"] == "deprecated"
    } == {"PP5", "BP6"}
    data = _run("acmg_validate_evidence", request=worksheet)["data"]
    assert data["ready"] is False and data["classification"] is None
    assert data["review_reasons"] and "point_contributions" not in data

    worksheet["rule_context"]["applicable_rules_complete"] = True
    _met(worksheet, "PVS1", "Strong")
    _met(worksheet, "PS2", "Supporting")
    data = _run("acmg_validate_evidence", request=worksheet)["data"]
    assert data["ready"] and data["classification"] is None
    assert any(w["code"] == "de_novo_support_needs_review" for w in data["warnings"])
    vc["disease"] = "AIFBL3"
    data = _run("acmg_validate_evidence", request=worksheet)["data"]
    assert not data["ready"]
    reason = data["errors"][0]
    assert (
        reason["path"] == "variant_context.disease"
        and reason["expected"] == "MONDO:0032659"
    )


def test_summary_point_contributions_match_full(worksheet):
    """Show compact contributions and preserve summary and full scores."""
    worksheet["rule_context"]["applicable_rules_complete"] = True
    _met(worksheet, "PVS1", "Strong")
    _met(worksheet, "PS2", "Supporting")
    _met(worksheet, "PM2", "Supporting", _observation(worksheet))
    summary = _run("acmg_classification", **worksheet)["data"]
    worksheet["rule_context"]["response_mode"] = "full"
    full = _run("acmg_classification", **worksheet)["data"]
    assert summary["total_score"] == full["total_score"] == 6
    assert summary["classification"] == full["classification"] == "Likely Pathogenic"
    assert summary["population_frequency"]["authority"]["type"] == "manual"
    assert summary["point_contributions"] == [
        {k: row[k] for k in ("criterion", "strength", "points") if k in row}
        for row in full["point_contributions"]
    ]


def test_formal_receipt_and_simulation_nonuse(worksheet, tmp_path, monkeypatch):
    """The scoring entrypoint rejects altered, superseded and simulation receipts."""
    worksheet["rule_context"]["applicable_rules_complete"] = True
    oid = _observation(worksheet)
    _met(worksheet, "PVS1", "Strong")
    _met(worksheet, "PS2", "Supporting")
    _met(worksheet, "PM2", "Supporting", oid)
    policy_dir = tmp_path / "policies"
    target = policy_dir / "synthetic.pm2" / "1.0.json"
    target.parent.mkdir(parents=True)
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_POLICY_DIR", str(policy_dir))
    policy = {
        "schema": "tooluniverse.acmg.frequency_policy/v1",
        "policy_id": "synthetic.pm2",
        "version": "1.0",
        "authority": "lab_policy",
        "status": "approved",
        "source": "synthetic fixture only",
        "clinical_review": {
            "reviewed_by": "fixture",
            "reviewed_at": "2026-01-01",
            "outcome": "approved",
        },
        "approval": {
            "approved_by": "fixture",
            "reference": "fixture",
            "approved_at": "2026-01-01",
        },
        "scenes": [
            {
                k: worksheet["variant_context"][k]
                for k in ("gene", "disease", "inheritance_mode")
            }
        ],
        "rules": {
            "PM2": {
                "strength": "Supporting",
                "quantifier": "all",
                "clauses": [
                    {
                        "dataset": "gnomad_r4",
                        "dataset_release": "4.1",
                        "callset": "joint",
                        "measure": "af",
                        "comparator": "<",
                        "threshold": "0.00001",
                    }
                ],
            },
        },
    }
    target.write_text(json.dumps(policy))
    arguments = {
        "variant_context": worksheet["variant_context"],
        "resolution_id": worksheet["rule_context"]["resolution_id"],
        "frequency_observation_ids": [oid],
    }
    measured = _run(
        "acmg_assess_population_frequency",
        **arguments,
        policy_ref={"policy_id": "synthetic.pm2", "version": "1.0"},
    )
    assert measured["data"]["assessment_status"] == "assessed", measured
    receipt = measured["data"]["receipt"]
    worksheet["rule_context"]["population_frequency_receipt"] = receipt
    data = _run("acmg_classification", **worksheet)["data"]
    assert data["classification_status"] == "computed", data
    assert data["total_score"] == 6
    assert data["population_frequency"]["sha256"] == receipt["sha256"]

    changed = copy.deepcopy(receipt)
    changed["evaluation"][0]["strength"] = "Strong"
    worksheet["rule_context"]["population_frequency_receipt"] = changed
    data = _run("acmg_classification", **worksheet)["data"]
    assert (
        data["classification_status"] == "needs_review"
        and data["classification"] is None
    )
    _met(worksheet, "BS1", "Strong", "gnomad_" + "a" * 64)
    worksheet["rule_context"]["population_frequency_receipt"] = receipt
    data = _run("acmg_classification", **worksheet)["data"]
    assert data["classification_status"] == "needs_review"
    assert "frequency_criteria_conflict" in {
        r["reason"] for r in data["review_reasons"]
    }

    draft = _run(
        "acmg_assess_population_frequency",
        **arguments,
        mode="simulation",
        policy_ref={"policy_id": "lab.ad.strict", "version": "1.0"},
    )["data"]
    assert draft["evaluation"][0]["status"] == "not_met"
    worksheet["rule_context"]["population_frequency_receipt"] = draft["receipt"]
    data = _run("acmg_classification", **worksheet)["data"]
    assert (
        data["classification_status"] == "needs_review"
        and data["classification"] is None
    )


def test_preflight_collects_separate_schema_errors(worksheet):
    """Nested errors survive tool runtime validation."""
    worksheet["variant_context"]["reference_genome"] = "wrong"
    worksheet["rule_context"]["combination_method"] = 4
    data = _run("acmg_validate_evidence", request=worksheet)["data"]
    assert {"variant_context.reference_genome", "rule_context.combination_method"} <= {
        v["path"] for v in data["errors"]
    }
