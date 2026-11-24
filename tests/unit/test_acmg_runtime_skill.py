"""Canonical skill contract for verified CSpec runtime classification."""

import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
SPECIALIST = ROOT / "skills/tooluniverse-acmg-variant-classification"
GENERAL = ROOT / "skills/tooluniverse-variant-interpretation"


def test_specialist_runs_resolve_evidence_validate_then_summary():
    text = (SPECIALIST / "SKILL.md").read_text()
    for marker in (
        "ClinGen_resolve_cspec",
        "gnomad_get_variant_populations",
        "include_frequency_evidence",
        "resolution_id",
        "frequency_observation_ids",
        'response_mode="summary"',
    ):
        assert marker in text
    assert text.index("**2. Resolve the current rule scene.**") < text.index(
        "**6. Call the calculator once with summary output.**"
    )


def test_resolver_method_and_scene_are_copied_not_guessed():
    text = (SPECIALIST / "SKILL.md").read_text()
    assert "combination_method` verbatim in `rule_context`" in text
    assert "variant_context.disease`/`inheritance_mode`" in text
    assert "not inserted into `rule_context`" in text
    assert "do not guess inheritance or method values" in text
    assert "gn019_point_v1" in text
    assert "PS4\nwithout PM2" in text
    assert "BA1/BS1/PM2 or variant exemptions" in text


def test_frequency_skill_requires_explicit_genomic_id_and_assembly_binding():
    text = (SPECIALIST / "SKILL.md").read_text()
    assert "genomic_id" in text
    assert "reference_genome" in text
    assert "chrom-pos-ref-alt" in text
    assert "other assembly" in text
    assert "Both are then mandatory" in text


def test_generic_path_requires_verified_empty_resolution():
    text = (SPECIALIST / "SKILL.md").read_text()
    assert "no_applicable_spec" in text
    assert "resolution_id" in text
    assert "self-declared" in text
    assert "historical `no_applicable_spec`" in text
    assert "both full and summary" in text
    assert "without a\nreceipt remains supported" in text


def test_historical_and_pm2_p_are_explicitly_source_bound():
    text = (SPECIALIST / "SKILL.md").read_text() + (
        SPECIALIST / "SVI_REFERENCE.md"
    ).read_text()
    assert "historical" in text
    assert "replayed_from" in text
    assert "returned historical ID" in text
    assert "PM2_P" in text
    assert "official" in text


def test_general_skill_keeps_collection_and_delegates_formal_runtime():
    text = (GENERAL / "SKILL.md").read_text()
    assert "tooluniverse-acmg-variant-classification" in text
    assert "ClinGen_resolve_cspec" in text
    assert "identity" in text.casefold()


def test_report_first_screen_and_eval_one_two_use_calculator_receipts():
    specialist_text = (SPECIALIST / "SKILL.md").read_text()
    general_text = (GENERAL / "SKILL.md").read_text()
    assert (
        "first heading and first paragraph must lead with the calculator outcome"
        in specialist_text
    )
    assert "外部专家组结论（引用）" in specialist_text
    assert "source as the subject" in specialist_text
    assert "no paragraph or recommendation" in specialist_text
    assert "外部专家组结论（引用）" in general_text
    assert "no paragraph or recommendation anywhere may issue another" in general_text
    assert (
        "ClinGen_resolve_cspec(gene=..., mondo_id=..., inheritance_id=...)"
        in general_text
    )

    evals = json.loads((SPECIALIST / "evals/evals.json").read_text())["evals"]
    case1 = next(item for item in evals if item["id"] == 1)
    case2 = next(item for item in evals if item["id"] == 2)
    assert "ClinGen_resolve_cspec" in case1["expected_output"]
    assert "ClinGen_search_cspec" not in case1["expected_output"]
    assert any("28 distinct evidence records" in item for item in case1["assertions"])
    assert any(
        "not as an extra rule_context key" in item for item in case1["assertions"]
    )
    assert "without pre-injected Skill text" in case2["assertions"][0]
    assert "外部专家组结论（引用）" in case2["assertions"][-1]
    assert "no paragraph or recommendation issues another classification" in case2["assertions"][-1]


def test_versioned_rule_eval_is_registered():
    evals = json.loads((SPECIALIST / "evals/evals.json").read_text())
    case = next(item for item in evals["evals"] if item["id"] == 18)
    assert "GN094" in case["prompt"]
    assert "snapshot_id" in case["prompt"]
    assert "historical" in case["expected_output"]


def test_published_copies_match_canonical_runtime_skills():
    for skill in (
        "tooluniverse-acmg-variant-classification",
        "tooluniverse-variant-interpretation",
    ):
        for name in ("SKILL.md", "SVI_REFERENCE.md"):
            source = ROOT / "skills" / skill / name
            if not source.exists():
                continue
            for destination in ("plugin/skills", "plugins/tooluniverse/skills"):
                target = ROOT / destination / skill / name
                assert target.exists(), target
                expected = source.read_text()
                actual = target.read_text()
                if destination.startswith("plugins/") and name == "SKILL.md":
                    expected = expected.split("---", 2)[2]
                    actual = actual.split("---", 2)[2]
                assert actual == expected, target
