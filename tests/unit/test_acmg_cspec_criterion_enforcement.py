"""Met criteria on a Released scene must be supported by the verified page.

The combination executor matches rows on the strength a caller declares and
reads a criterion's text only for sentences that tie it to another criterion.
These tests pin the gate that closes the two gaps that left open -- a criterion
the page marks "Not Applicable" and a strength the page does not show -- and the
manual-check trace required where the specification withholds the criterion in
a scenario the runtime cannot evaluate.
"""

import hashlib
import json
from html import escape
from pathlib import Path

import pytest
from helpers.acmg_sources import (
    bind_test_request,
    isolated_receipts as isolated_receipts,
    source_record,
)
from helpers.cspec_fixtures import attachment_block

from tooluniverse.clinical_calculators_tool import ClinicalCalculatorTool
from tooluniverse.cspec_combination import build_combination_material
from tooluniverse.cspec_points import build_gn019_point_material

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("isolated_receipts")]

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

SPEC, VERSION, RULE_SET = "GN900", "1.0", "900001"
PAGE = f"https://cspec.genome.network/cspec/ui/svi/doc/{SPEC}?version={VERSION}"
CONTEXT = {
    "variant": "NM_900000.1:c.100A>G",
    "gene": "SYNTHGENE",
    "disease": "MONDO:0000001",
    "inheritance_mode": "Autosomal dominant inheritance",
}
SCENE = {
    "gene": "SYNTHGENE",
    "mondo_id": "MONDO:0000001",
    "inheritance_id": "HP:0000006",
    "criterion": None,
}

WITHHELD = (
    "PS1 should not be applied for a missense variant if any comparison variant "
    "causing the same amino acid change has previously reached a benign classification."
)
COUNTED = (
    "As many in silico algorithms use the same input for their predictions, each "
    "algorithm should not be counted as an independent criterion."
)
# The runtime's rule reader quotes a sentence behind the registry's own label:
# the caption of the instructions block, the name of a strength.
QUOTED_WITHHELD = f"VCEP Specifications: {WITHHELD}"
QUOTED_COUNTED = f"Supporting {COUNTED}"
# The generic table as a registry page carries it: BP1 and PS3 appear in rows
# whatever the criteria panel above says about them.
CHAPTER = (
    "Rules for Combining Criteria",
    "Pathogenic",
    "1 Very Strong (PVS1) AND ≥ 1 Strong (PS1, PS3)",
    "≥ 2 Strong (PS1, PS3)",
    "Likely Pathogenic",
    "1 Strong (PS1, PS3) AND ≥ 2 Supporting (PS3, BP7)",
    "Benign",
    "1 Stand Alone (BA1)",
    "Likely Benign",
    "≥ 2 Supporting (BP1, BP4, BP7)",
    "Files & Images",
)
# One entry per criterion row the page renders; PS2 has no row at all.
PAGE_ROWS = {
    "PVS1": {"strengths": ["Very Strong", "Strong"]},
    "PS1": {"strengths": ["Strong"], "instructions": WITHHELD},
    # shown at Supporting only, while the combination rows cite PS3 Strong
    "PS3": {"strengths": ["Supporting"], "words": COUNTED},
    "PP3": {
        "strengths": ["Strong", "Supporting"],
        "instructions": "this criterion may not be applied in combination with PP4.",
    },
    # neither "Not Applicable" nor any strength: the page says nothing usable
    "PM4": {"strengths": []},
    "BA1": {"strengths": ["Stand Alone"]},
    # "Not Applicable" on the page, yet cited by a Likely Benign row
    "BP1": {"strengths": [], "not_applicable": True},
    "BP4": {"strengths": ["Supporting"]},
    "BP7": {"strengths": ["Supporting"]},
}


def _strength_block(label, shown, words):
    hide = "" if shown else " hide"
    return (
        f'<div class="col strength-spec cc-item {label.replace(" ", "")} app{hide}" '
        f'data-cspec-strength="{label}"><div class="row strength{hide}">'
        f'<div class="col strength-label"> {label}</div>'
        '<div class="strength-text-cmpts col strength-text"><div class="row">'
        f'<div class="col html">{escape(words) if shown else ""}</div>'
        "</div></div></div></div>"
    )


def _criterion_row(
    code,
    cc_id,
    strengths,
    words="",
    instructions=None,
    not_applicable=False,
    preamble="",
):
    blocks = [
        '<div class="col acmg-summary cc-item global"><div class="html">'
        "Synthetic ACMG summary.</div></div>"
    ]
    if preamble:
        blocks.append(
            '<div class="col cc-item global"><div class="html">'
            f"{escape(preamble)}</div></div>"
        )
    if instructions is not None:
        blocks.append(
            '<div class="col cc-item instructions-to-use app global"><div class="row">'
            '<span class="col prop"> VCEP Specifications:</span>'
            f'<span class="col value"><p>{escape(instructions)}</p></span></div></div>'
        )
    for label in ("Stand Alone", "Very Strong", "Strong", "Moderate", "Supporting"):
        blocks.append(_strength_block(label, label in strengths, words))
    blocks.append(
        f'<div class="col cc-item not-app{"" if not_applicable else " hide"}">'
        '<div class="row summary custom-code"><div class="col na"> Not Applicable</div>'
        "</div></div>"
    )
    return (
        f'<tr class="criteria-code child" data-cspec-cc-label="{code}" '
        f'data-cspec-cc-id="{cc_id}"><td class="strength-specs" colspan="5">'
        + "".join(blocks)
        + "</td></tr>"
    )


def _page(rows=None, chapter=CHAPTER):
    rows = PAGE_ROWS if rows is None else rows
    body = "".join(
        _criterion_row(code, index, **options)
        for index, (code, options) in enumerate(rows.items(), 1)
    )
    lines = "".join(f"<p>{escape(line)}</p>" for line in chapter)
    return (
        "<html><body>"
        '<span class="prop-value version"><span class="prop">Version</span>'
        f'<span class="value">{VERSION}</span></span>'
        f'<div id="ruleSet-{RULE_SET}"><table><tbody>{body}</tbody></table></div>'
        f"<div>{lines}</div></body></html>"
    )


def _rule_ref(criterion, url=PAGE, rule_set_id=RULE_SET):
    return f"{url}#ruleSet-{rule_set_id}-{criterion}"


def _met(criterion, strength, rule_refs=None):
    return {
        "criterion": criterion,
        "status": "met",
        "strength": strength,
        "rationale": "synthetic rule fact",
        "source_refs": ["synthetic:public"],
        "rule_refs": list(rule_refs)
        if rule_refs is not None
        else [_rule_ref(criterion)],
        "evidence_ids": [f"fact-{criterion}"],
    }


def _evidence(*met, **records):
    evidence = [
        {
            "criterion": code,
            "status": "not_assessed",
            "strength": None,
            "rationale": "",
            "source_refs": [],
            "rule_refs": [],
            "evidence_ids": [],
        }
        for code in CRITERIA
    ]
    by_code = {record["criterion"]: record for record in met}
    for criterion, record in records.items():
        by_code[criterion] = record
    for code, record in by_code.items():
        evidence[CRITERIA.index(code)] = source_record(record)
    return evidence


def _reasons(result):
    return [reason["reason"] for reason in result["data"]["review_reasons"]]


def _by_criterion(result):
    return {reason["criterion"]: reason for reason in result["data"]["review_reasons"]}


# --------------------------------------------------------------------------- #
def _tool(calculator="acmg_classification"):
    return ClinicalCalculatorTool(
        {"name": "ACMG_calculate_classification", "fields": {"calculator": calculator}}
    )


def _seal(directory, material, scene, method):
    canonical = json.dumps(
        material, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    resolution_id = f"cspec_{digest}"
    identity = material["identity"]
    response = {
        "resolution_status": "resolved",
        "resolution_id": resolution_id,
        "spec_id": identity["spec_id"],
        "version": identity["version"],
        "rule_set_id": identity["rule_set_id"],
        "historical": False,
        "current_index_reconfirmed": True,
        "scene": scene,
        "sources": {"official_page": material["official_page"]["url"]},
        "material_sha256": digest,
        "combination_method": method,
    }
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{resolution_id}.json").write_text(
        json.dumps(
            {
                "resolution_id": resolution_id,
                "material_sha256": digest,
                "scene": scene,
                "response": response,
                "public_material": material,
            }
        )
    )
    return resolution_id


def _released(tmp_path, page=None, rows=None):
    """A sealed Released combination snapshot over a synthetic registry page."""
    page = page or _page(rows)
    combination, error = build_combination_material(SPEC, VERSION, RULE_SET, PAGE, page)
    assert error is None, error
    material = {
        "identity": {"spec_id": SPEC, "version": VERSION, "rule_set_id": RULE_SET},
        "scene": SCENE,
        "resolution_status": "resolved",
        "official_page": {
            "url": PAGE,
            "text": page,
            "sha256": hashlib.sha256(page.encode("utf-8")).hexdigest(),
        },
        "assertion_method": {
            "url": "https://cspec.example/assertion",
            "text": "synthetic",
        },
        "combination": combination,
    }
    material.update(attachment_block(page, RULE_SET, PAGE, VERSION))
    return _seal(tmp_path / "cspec", material, SCENE, "cspec_combination_v1")


def _request(resolution_id, evidence):
    return {
        "variant_context": dict(CONTEXT),
        "rule_context": {
            "cspec_lookup_status": "released_spec_found",
            "specification": {
                "id": SPEC,
                "version": VERSION,
                "source_url": PAGE,
                "vcep": "Synthetic public VCEP",
            },
            "applicable_rules_complete": True,
            "combination_method": "cspec_combination_v1",
            "resolution_id": resolution_id,
        },
        "evidence": evidence,
        "blocking_issues": [],
    }


def _calculate(tmp_path, *met, calculator="acmg_classification", **options):
    resolution_id = _released(tmp_path, **options)
    request = _request(resolution_id, _evidence(*met))
    return _tool(calculator).run(request)


def test_a_criterion_the_page_marks_not_applicable_is_not_counted(tmp_path):
    # The row "≥ 2 Supporting (BP1, BP4, BP7)" is satisfied on paper; the page
    # keeps BP1 "Not Applicable", so no formal classification rests on it.
    result = _calculate(tmp_path, _met("BP1", "Supporting"), _met("BP4", "Supporting"))

    assert result["status"] == "success"
    assert result["data"]["classification_status"] == "needs_review"
    assert result["data"]["classification"] is None
    assert "combination_matches" not in result["data"]
    assert result["data"]["resolution"]["resolution_status"] == "resolved"
    assert _by_criterion(result)["BP1"]["reason"] == "criterion_not_applicable"
    assert result["data"]["review_reasons"][0]["source_location"] == _rule_ref("BP1")


def test_supported_evidence_still_combines(tmp_path):
    result = _calculate(tmp_path, _met("BP4", "Supporting"), _met("BP7", "Supporting"))

    assert result["data"]["classification_status"] == "computed"
    assert result["data"]["classification"] == "Likely Benign"
    assert result["data"]["combination_matches"][0]["classification"] == "Likely Benign"
    assert "review_reasons" not in result["data"]
    assert "warnings" not in result["data"]


def test_a_strength_the_page_does_not_show_is_not_counted(tmp_path):
    # PS1 Strong with PS3 Strong satisfies "≥ 2 Strong"; the page shows PS3 at
    # Supporting only, where the same evidence reaches no Pathogenic row.
    result = _calculate(
        tmp_path,
        _met("PS1", "Strong", rule_refs=(_rule_ref("PS1"),)),
        _met("PS3", "Strong"),
    )

    assert result["data"]["classification_status"] == "needs_review"
    assert result["data"]["classification"] is None
    assert _by_criterion(result)["PS3"]["reason"] == "criterion_strength_not_allowed"
    assert _by_criterion(result)["PS3"]["allowed_strengths"] == ["Supporting"]

    honest = _calculate(
        tmp_path,
        _met("PS1", "Strong", rule_refs=(_rule_ref("PS1"),)),
        _met("PS3", "Supporting"),
        _met("BP7", "Supporting"),
    )
    assert honest["data"]["classification_status"] == "computed"
    assert honest["data"]["classification"] == "Likely Pathogenic"


def test_an_unreadable_criterion_never_counts_as_applicable(tmp_path):
    result = _calculate(
        tmp_path,
        _met("PM4", "Moderate"),
        _met("BP4", "Supporting"),
        _met("BP7", "Supporting"),
    )

    # BP4 + BP7 alone is a Likely Benign row; PM4 met on a page that shows
    # neither "Not Applicable" nor a strength is unknown, and is not waved through.
    assert result["data"]["classification_status"] == "needs_review"
    assert _by_criterion(result)["PM4"]["reason"] == "criterion_rule_unverified"


def test_a_withheld_criterion_blocks_until_its_rule_is_cited(tmp_path):
    resolution_id = _released(tmp_path)

    untraced = _tool().run(
        _request(
            resolution_id,
            _evidence(_met("PVS1", "VeryStrong"), _met("PS1", "Strong", ("SVI",))),
        )
    )
    assert untraced["data"]["classification_status"] == "needs_review"
    assert untraced["data"]["classification"] is None
    reason = _by_criterion(untraced)["PS1"]
    assert reason["reason"] == "criterion_manual_check_untraced"
    assert WITHHELD in reason["official_text"][0]
    assert reason["required_rule_ref"] == _rule_ref("PS1")

    traced = _tool().run(
        _request(
            resolution_id,
            _evidence(
                _met("PVS1", "VeryStrong"),
                _met("PS1", "Strong", rule_refs=(_rule_ref("PS1"),)),
            ),
        )
    )
    assert traced["data"]["classification_status"] == "computed"
    assert traced["data"]["classification"] == "Pathogenic"


@pytest.mark.parametrize(
    "wrong",
    [
        "SVI",
        _rule_ref("BP4"),
        _rule_ref("PS3", rule_set_id="2"),
        _rule_ref("PS3").replace("1.0", "1.1"),
    ],
)
def test_must_cite_the_actual_criterion_even_without_a_prohibition(tmp_path, wrong):
    result = _calculate(
        tmp_path,
        _met("PS1", "Strong"),
        _met("PS3", "Supporting", (wrong,)),
        _met("BP7", "Supporting"),
    )
    assert result["data"]["classification"] is None
    assert _by_criterion(result)["PS3"]["required_rule_ref"] == _rule_ref("PS3")


def test_the_generic_workflow_gains_no_requirement(tmp_path):
    # No Released specification applies: the same evidence, cited the same
    # synthetic way, is scored by the generic integrator exactly as before.
    evidence = _evidence(_met("BP1", "Supporting"), _met("BP4", "Supporting"))
    request = {
        "variant_context": dict(CONTEXT),
        "rule_context": {
            "cspec_lookup_status": "no_released_spec",
            "specification": None,
            "applicable_rules_complete": True,
            "combination_method": "tavtigian2020",
        },
        "evidence": evidence,
        "blocking_issues": [],
    }

    result = _tool().run(bind_test_request(request))

    assert result["data"]["classification_status"] == "computed"
    assert result["data"]["classification"] == "Likely Benign"
    assert result["data"]["total_score"] == -2
    assert "review_reasons" not in result["data"]
    assert "warnings" not in result["data"]


def test_validate_evidence_reports_the_unsupported_record(tmp_path):
    result = _calculate(
        tmp_path,
        _met("BP1", "Supporting"),
        _met("BP4", "Supporting"),
        calculator="acmg_validate_evidence",
    )

    assert result["data"]["ready"] is False
    assert _by_criterion(result)["BP1"]["reason"] == "criterion_not_applicable"
    assert result["data"]["classification"] is None


def test_recalculate_carries_the_gate_into_the_edited_outcome(tmp_path):
    resolution_id = _released(tmp_path)
    request = _request(
        resolution_id, _evidence(_met("BP4", "Supporting"), _met("BP7", "Supporting"))
    )
    edited = source_record(_met("BP1", "Supporting"))

    result = _tool("acmg_recalculate_classification").run(
        {"original_request": request, "replacements": [edited]}
    )

    assert result["status"] == "success"
    before, after = result["data"]["before"], result["data"]["after"]
    assert (before["classification_status"], before["classification"]) == (
        "computed",
        "Likely Benign",
    )
    assert (after["classification_status"], after["classification"]) == (
        "needs_review",
        None,
    )
    reason = next(
        item for item in after["review_reasons"] if item["criterion"] == "BP1"
    )
    assert reason["reason"] == "criterion_not_applicable"


# --------------------------------------------------------------------------- #
# The registry's own pages (the repository's fixtures, not a live fetch)
# --------------------------------------------------------------------------- #

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "cspec"


def _gn094(tmp_path):
    page = (FIXTURES / "GN094-1.3.html").read_text()
    url = "https://cspec.clinicalgenome.org/cspec/ui/svi/doc/GN094?version=1.3"
    combination, error = build_combination_material(
        "GN094", "1.3", "1532496151", url, page
    )
    assert error is None
    material = {
        "identity": {"spec_id": "GN094", "version": "1.3", "rule_set_id": "1532496151"},
        "scene": {
            "gene": "LZTR1",
            "mondo_id": "MONDO:0021060",
            "inheritance_id": "HP:0000007",
            "criterion": None,
        },
        "resolution_status": "resolved",
        "official_page": {
            "url": url,
            "text": page,
            "sha256": hashlib.sha256(page.encode()).hexdigest(),
        },
        "assertion_method": {
            "url": "https://cspec.example/assertion",
            "text": "synthetic",
        },
        "combination": combination,
    }
    material.update(attachment_block(page, "1532496151", url, "1.3"))
    resolution_id = _seal(
        tmp_path / "cspec", material, material["scene"], "cspec_combination_v1"
    )

    def request(*met):
        return {
            "variant_context": {
                "variant": "NM_006767.4:c.1000C>T",
                "gene": "LZTR1",
                "disease": "MONDO:0021060",
                "inheritance_mode": "Autosomal recessive inheritance",
            },
            "rule_context": {
                "cspec_lookup_status": "released_spec_found",
                "specification": {
                    "id": "GN094",
                    "version": "1.3",
                    "source_url": url,
                    "vcep": "Synthetic",
                },
                "applicable_rules_complete": True,
                "combination_method": "cspec_combination_v1",
                "resolution_id": resolution_id,
            },
            "evidence": _evidence(*met),
            "blocking_issues": [],
        }

    return url, request


def test_gn094_does_not_count_its_not_applicable_bp1(tmp_path):
    # The LZTR1 specification keeps BP1 "Not Applicable"; the generic Likely
    # Benign row still lists BP1. Two Supporting criteria that reach that row
    # on paper are not a classification while one of them is BP1.
    url, request = _gn094(tmp_path)

    result = _tool().run(
        request(
            _met("BP1", "Supporting"),
            _met("BP4", "Supporting", (_rule_ref("BP4", url, "1532496151"),)),
        )
    )

    assert result["data"]["classification_status"] == "needs_review"
    assert result["data"]["classification"] is None
    reason = _by_criterion(result)["BP1"]
    assert reason["reason"] == "criterion_not_applicable"
    assert reason["source_location"] == f"{url}#ruleSet-1532496151-BP1"

    control = _tool().run(
        request(
            _met("BP4", "Supporting", (_rule_ref("BP4", url, "1532496151"),)),
            _met("BP7", "Supporting", (_rule_ref("BP7", url, "1532496151"),)),
        )
    )
    assert control["data"]["classification_status"] == "computed"
    assert control["data"]["classification"] == "Likely Benign"


def test_gn094_withholds_pvs1_outside_its_stated_scope(tmp_path):
    # "This rule can be applied when curating for AR disease only." is a
    # condition the runtime cannot evaluate; it asks for the reviewer's trace.
    url, request = _gn094(tmp_path)

    untraced = _tool().run(
        request(
            _met("PVS1", "VeryStrong"),
            _met("PS1", "Strong", (_rule_ref("PS1", url, "1532496151"),)),
        )
    )
    assert untraced["data"]["classification_status"] == "needs_review"
    reason = _by_criterion(untraced)["PVS1"]
    assert reason["reason"] == "criterion_manual_check_untraced"
    assert "AR disease only" in reason["official_text"][0]
    assert reason["required_rule_ref"] == f"{url}#ruleSet-1532496151-PVS1"

    traced = _tool().run(
        request(
            _met("PVS1", "VeryStrong", rule_refs=(reason["required_rule_ref"],)),
            _met("PS1", "Strong", (_rule_ref("PS1", url, "1532496151"),)),
        )
    )
    assert traced["data"]["classification_status"] == "computed"
    assert traced["data"]["classification"] == "Pathogenic"


def _gn019(tmp_path):
    page = (FIXTURES / "GN019-2.1.html").read_text()
    url = "https://cspec.clinicalgenome.org/cspec/ui/svi/doc/GN019?version=2.1"
    points, error = build_gn019_point_material("GN019", "2.1", "635003681", url, page)
    assert error is None
    material = {
        "identity": {"spec_id": "GN019", "version": "2.1", "rule_set_id": "635003681"},
        "scene": {
            "gene": "MYOC",
            "mondo_id": "MONDO:0005338",
            "inheritance_id": "HP:0000006",
            "criterion": None,
        },
        "resolution_status": "resolved",
        "official_page": {
            "url": url,
            "text": page,
            "sha256": hashlib.sha256(page.encode()).hexdigest(),
        },
        "assertion_method": {
            "url": "https://cspec.example/assertion",
            "text": "synthetic",
        },
        "combination": points,
    }
    material.update(attachment_block(page, "635003681", url, "2.1"))
    resolution_id = _seal(
        tmp_path / "cspec", material, material["scene"], "gn019_point_v1"
    )

    def request(*met):
        return {
            "variant_context": {
                "variant": "NM_000261.2:c.1000C>T",
                "gene": "MYOC",
                "disease": "MONDO:0005338",
                "inheritance_mode": "Autosomal dominant inheritance",
            },
            "rule_context": {
                "cspec_lookup_status": "released_spec_found",
                "specification": {
                    "id": "GN019",
                    "version": "2.1",
                    "source_url": url,
                    "vcep": "Synthetic",
                },
                "applicable_rules_complete": True,
                "combination_method": "gn019_point_v1",
                "resolution_id": resolution_id,
            },
            "evidence": _evidence(*met),
            "blocking_issues": [],
        }

    return url, request


def test_the_point_executor_keeps_its_own_reason_for_a_hidden_strength(tmp_path):
    # GN019 already refuses a strength it hides; the gate does not duplicate it.
    _url, request = _gn019(tmp_path)

    result = _tool().run(request(_met("PS3", "VeryStrong")))

    assert result["data"]["classification_status"] == "needs_review"
    assert _reasons(result) == ["unsupported_criterion_strength"]


def test_the_point_executor_already_refuses_a_criterion_it_does_not_show(tmp_path):
    # PP4 is "Not Applicable" on the GN019 page, so it has no official point
    # value: the executor's own refusal already fails closed and is kept as is.
    _url, request = _gn019(tmp_path)

    result = _tool().run(
        request(
            _met("PS3", "Strong"), _met("PM4", "Moderate"), _met("PP4", "Supporting")
        )
    )

    assert result["data"]["classification_status"] == "needs_review"
    assert result["data"]["classification"] is None
    assert _reasons(result) == ["unsupported_criterion_strength"]


def test_a_counting_rule_on_the_point_path_requires_citation(tmp_path):
    url, request = _gn019(tmp_path)
    # GN019 lets PP1 stand only when BA1 and BS1 are assessed and not met.
    assessed = (
        _met("PS3", "Strong", (_rule_ref("PS3", url, "635003681"),)),
        _met("PP1", "Strong", rule_refs=(_rule_ref("PP1", url, "635003681"),)),
        _met("PM4", "Moderate", (_rule_ref("PM4", url, "635003681"),)),
        {
            "criterion": "BA1",
            "status": "not_met",
            "strength": None,
            "rationale": "absent",
            "source_refs": [],
            "rule_refs": [],
            "evidence_ids": [],
        },
        {
            "criterion": "BS1",
            "status": "not_met",
            "strength": None,
            "rationale": "absent",
            "source_refs": [],
            "rule_refs": [],
            "evidence_ids": [],
        },
    )

    result = _tool().run(request(*assessed))

    assert result["data"]["classification_status"] == "computed"
    assert result["data"]["classification"] == "Pathogenic"
    assert "warnings" not in result["data"]

    untraced = _tool().run(request(*assessed[:1], _met("PP1", "Strong"), *assessed[2:]))
    assert untraced["data"]["classification_status"] == "needs_review"
    assert _by_criterion(untraced)["PP1"]["reason"] == "criterion_manual_check_untraced"


def test_explicit_inheritance_condition_cannot_be_bypassed_with_a_citation():
    from tooluniverse.cspec_criterion_enforcement import enforce_released_criteria

    page = _page().replace(
        WITHHELD, "This rule can be applied when curating for AR disease only."
    )
    assert "AR disease only" in page
    snapshot = dict(
        response=dict(
            spec_id=SPEC, version=VERSION, rule_set_id=RULE_SET, scene=dict(SCENE)
        ),
        public_material=dict(
            official_page=dict(
                url=PAGE, text=page, sha256=hashlib.sha256(page.encode()).hexdigest()
            )
        ),
    )
    evidence = [_met("PS1", "Strong")]
    reasons = enforce_released_criteria(snapshot, evidence)
    assert reasons[0]["reason"] == "criterion_inheritance_mismatch"
    snapshot["response"]["scene"]["inheritance_id"] = "HP:0000007"
    assert not enforce_released_criteria(snapshot, evidence)
