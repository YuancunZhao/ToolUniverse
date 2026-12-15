"""Registration contract for the integrated PS4 and recalculation tools."""

import json
from pathlib import Path

import jsonschema
import pytest

from tooluniverse.clinical_calculators_tool import ClinicalCalculatorTool

pytestmark = pytest.mark.unit

CATALOG = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "tooluniverse"
    / "data"
    / "clinical_calculators_tools.json"
)

PS4_EXAMPLE = {
    "variant_context": {
        "variant": "NM_999999.1:c.1000C>T",
        "gene": "TESTGENE",
        "disease": "MONDO:0000001",
        "inheritance_mode": "Autosomal dominant inheritance",
        "zygosity": "heterozygous",
    },
    "target_or_association": 5.0,
    "target_or_association_rationale": "Prespecified before reading carrier counts",
    "cohorts": [
        {
            "cohort_id": "study_1",
            "case_carriers": 5,
            "case_total": 10000,
            "control_carriers": 1,
            "control_total": 10000,
            "case_source_id": "synthetic:study_1/cases",
            "control_source_id": "synthetic:study_1/controls",
            "phenotype": {
                "case_definition": "Synthetic dominant phenotype",
                "matches_variant_context_disease": True,
            },
            "provenance": {
                "source_refs": ["synthetic:study_1/table-2"],
                "fact_ids": ["synthetic:study_1/fact-carrier-counts"],
            },
            "comparability": {
                "status": "confirmed",
                "justification": "Same synthetic platform and QC",
                "denominators_verified": True,
            },
            "ascertainment": {
                "status": "independent",
                "justification": "Unselected synthetic case-control series",
            },
        }
    ],
}

CRITERIA = [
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


def evidence(criterion, met=False, strength=None):
    """Build a complete synthetic calculator record."""
    return {
        "criterion": criterion,
        "status": "met" if met else "not_assessed",
        "strength": strength,
        "rationale": "Synthetic PS2 assessment" if met else "",
        "source_refs": ["synthetic:ps2"] if met else [],
        "rule_refs": ["synthetic:rule"] if met else [],
        "evidence_ids": ["synthetic:ps2-fact"] if met else [],
    }


def recalculation_example():
    """Build a valid summary-mode original request and one PS2 upgrade."""
    records = [evidence(code) for code in CRITERIA]
    records[CRITERIA.index("PS2")] = evidence("PS2", True, "Supporting")
    replacement = dict(records[CRITERIA.index("PS2")], strength="Moderate")
    return {
        "original_request": {
            "variant_context": {
                "variant": "NM_999999.1:c.1000C>T",
                "gene": "TESTGENE",
                "disease": "MONDO:0000001",
                "inheritance_mode": "Autosomal dominant inheritance",
            },
            "rule_context": {
                "cspec_lookup_status": "no_released_spec",
                "combination_method": "tavtigian2020",
                "specification": None,
                "applicable_rules_complete": True,
                "response_mode": "summary",
            },
            "evidence": records,
            "blocking_issues": [],
        },
        "replacements": [replacement],
    }


def configs():
    """Read the shipped catalog rather than a test-side copy."""
    return {item["name"]: item for item in json.loads(CATALOG.read_text())}


def assert_closed_objects(schema):
    """Reject open nested objects where the worker input contract is closed."""
    if isinstance(schema, dict):
        if schema.get("type") == "object":
            assert schema.get("additionalProperties") is False
        for value in schema.values():
            assert_closed_objects(value)
    elif isinstance(schema, list):
        for value in schema:
            assert_closed_objects(value)


@pytest.mark.parametrize(
    "name, example",
    [
        ("ACMG_assess_ps4_lrcalc", PS4_EXAMPLE),
        ("ACMG_recalculate_classification", recalculation_example()),
    ],
)
def test_new_tools_have_closed_schemas_and_valid_examples(name, example):
    """Catalog examples validate against the same closed schema exposed to callers."""
    config = configs()[name]
    assert_closed_objects(config["parameter"])
    jsonschema.validate(example, config["parameter"])
    assert config["test_examples"] == [example]


def test_ps4_dispatch_preserves_model_only_result():
    """The dispatcher exposes the worker's research-only model result unchanged."""
    result = ClinicalCalculatorTool(configs()["ACMG_assess_ps4_lrcalc"]).run(
        PS4_EXAMPLE
    )
    assert result["status"] == "model_only"
    assert result["reason"] == "no_selected_rule"
    assert result["cohort_ledger"][0]["provenance"]["fact_ids"] == [
        "synthetic:study_1/fact-carrier-counts"
    ]
    assert result["aggregation"]["model_strength"] == "Moderate"


def test_recalculation_dispatch_injects_the_real_p0_calculator(tmp_path, monkeypatch):
    """The public tool returns real before/after P0 totals and changed evidence."""
    from helpers.acmg_sources import bind_test_request, source_record

    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    req = recalculation_example()
    bind_test_request(req["original_request"])
    source_record(req["replacements"][0])
    result = ClinicalCalculatorTool(configs()["ACMG_recalculate_classification"]).run(
        req
    )
    assert result["status"] == "success"
    assert result["data"]["before"]["total_score"] == 1
    assert result["data"]["after"]["total_score"] == 2
    assert result["data"]["point_delta"] == 1
    assert result["data"]["changes"][0]["before_contribution"]["points"] == 1
    assert result["data"]["changes"][0]["after_contribution"]["points"] == 2
