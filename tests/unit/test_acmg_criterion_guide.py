"""The worksheet exposes only the selected rule set, outside the scoring request."""

import hashlib

from tooluniverse import clinical_calculators_tool
from tooluniverse.acmg_workflow import prepare_evidence


def test_scene_guide_is_separate_and_does_not_attest_use(monkeypatch):
    html = """
    <div id="ruleSet-10">Other rule set</div>
    <div id="ruleSet-20"><table>
    <tr class="criteria-code child" data-cspec-cc-label="PS3"><td>
    <div class="cc-item acmg-summary">Base summary</div>
    <div class="cc-item strength-spec" data-cspec-strength="Moderate">Functional assay ≥2</div>
    <div class="cc-item strength-spec" data-cspec-strength="Supporting">Assay 1</div>
    <div class="cc-item strength-spec hide" data-cspec-strength="Strong">Hidden</div>
    </td></tr>
    <tr class="criteria-code child" data-cspec-cc-label="PP4"><td>
    <div class="cc-item not-app">Not Applicable</div></td></tr>
    </table></div>
    """.encode().decode("latin1")
    url = "https://cspec.genome.network/cspec/ui/svi/doc/GN900?version=1.0"
    page = dict(text=html, sha256=hashlib.sha256(html.encode()).hexdigest(), url=url)
    snapshot = dict(
        response=dict(
            resolution_status="resolved",
            resolution_id="test",
            spec_id="GN900",
            version="1.0",
            rule_set_id="20",
            vcep="Test VCEP",
            sources=dict(official_page=url),
            combination_method="cspec_combination_v1",
            scene=dict(
                gene="TEST", mondo_id="MONDO:0000001", inheritance_id="HP:0000006"
            ),
        ),
        public_material=dict(official_page=page),
    )
    monkeypatch.setattr(
        clinical_calculators_tool,
        "_load_acmg_resolution_snapshot",
        lambda *_: (snapshot, None),
    )
    args = dict(resolution_id="test", variant="NM_999999.1:c.1A>T")
    data = prepare_evidence(args)["data"]
    guide = data["cspec_criteria"]
    assert len(guide) == 28
    assert guide["PS3"] == dict(
        status="available",
        strengths=["Moderate", "Supporting"],
        instructions="Functional assay ≥2 Assay 1",
        rule_ref=url + "#ruleSet-20-PS3",
    )
    assert guide["PP4"]["status"] == "not_applicable"
    assert guide["PM1"]["status"] == "unresolved"
    assert guide["PP5"]["status"] == "deprecated"
    assert "cspec_criteria" not in data["request"]
    assert all(not row["rule_refs"] for row in data["request"]["evidence"])
    page["text"] += "changed"
    assert (
        prepare_evidence(args)["data"]["cspec_criteria"]["PS3"]["status"]
        == "unresolved"
    )


def test_very_strong_cross_criterion_conditions_use_calculator_spelling():
    from tooluniverse.cspec_rules import apply_criterion_rules

    evidence = {
        "PVS1": dict(status="met", strength="VeryStrong"),
        "PS3": dict(status="met", strength="Strong"),
    }
    rule = dict(
        criterion="PS3",
        other="PVS1",
        type="conditional_exclusion",
        strength="Very Strong",
        official_text="Synthetic exclusion",
        source_location="test",
    )
    material = dict(
        rules=[rule], unparsed=[], visible_strengths={"PS3": ["Very Strong"]}
    )
    _, _, review = apply_criterion_rules(evidence, material)
    assert review["reason"] == "mutually_exclusive_criteria"
    rule["type"] = "strength_override"
    effective, overrides, review = apply_criterion_rules(evidence, material)
    assert review is None
    assert (
        effective["PS3"]["strength"] == overrides[0]["applied_strength"] == "VeryStrong"
    )
    assert material["rules"][0]["strength"] == "Very Strong"
