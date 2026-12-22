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
    for marker in (
        "`rule_context.cspec_lookup_status` to `released_spec_found`",
        "`rule_context.cspec_lookup_status` to `no_released_spec`",
        "`scene.gene` | `variant_context.gene`",
        "`scene.mondo_id` | `variant_context.disease`",
        "`scene.inheritance_id` | `variant_context.inheritance_mode`",
        "`resolution_id` | `rule_context.resolution_id`",
        "`combination_method` | `rule_context.combination_method`",
        "`spec_id` | `rule_context.specification.id`",
        "`version` | `rule_context.specification.version`",
        "`sources.official_page` | `rule_context.specification.source_url`",
        "Glaucoma VCEP",
        "`affiliation.label`",
        "`resolution.rule_set_id` if that block is returned",
    ):
        assert marker in text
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


@pytest.mark.parametrize("skill", [SPECIALIST, GENERAL], ids=["specialist", "general"])
def test_report_template_leads_with_receipt_and_has_exact_external_heading(skill):
    """Check the displayed template as well as the surrounding instructions."""
    text = (skill / "SKILL.md").read_text()
    template = text.split("```markdown\n", 1)[1].split("\n```", 1)[0]
    heading, first_paragraph, sections = template.split("\n\n", 2)
    assert heading.startswith("# Calculator outcome:")
    assert "needs_review, classification: null" in heading
    assert "total_score" in heading
    assert "no calculator result this run" in heading
    assert "no total score was returned" in first_paragraph
    assert sections.splitlines().count("## 外部专家组结论（引用）") == 1
    assert "source as the subject" in " ".join(text.split())
    assert "临床报告可采用" in text
    assert "最终建议分类" in text
    assert "including the external section" in " ".join(text.split())
    if skill == GENERAL:
        assert "Class-based recommendations require a `computed` receipt" in text
        assert "override the output examples in `EXAMPLES.md`" in text
    else:
        assert "only when the tool returns them" in text


def test_unavailable_calculator_uses_a_dedicated_report_without_a_verdict():
    """Keep the unavailability paragraph and external verdict in separate blocks."""
    specialist = (SPECIALIST / "SKILL.md").read_text()
    general = (GENERAL / "SKILL.md").read_text()
    _, unavailable = specialist.split("### Calculator unavailable report", 1)
    report = unavailable.split("```markdown\n", 1)[1].split("\n```", 1)[0]
    heading, paragraph, sections = report.split("\n\n", 2)
    assert heading == "# Calculator outcome: no calculator result this run"
    assert paragraph == "本次未取得计算器结果，因此没有本次评估的分类或总分。"
    assert [line for line in sections.splitlines() if line.startswith("## ")] == [
        "## 已核实的证据与缺口",
        "## 已报道文献",
        "## 外部专家组结论（引用）",
    ]
    assert "Calculator unavailable report" in general
    evals = json.loads((SPECIALIST / "evals/evals.json").read_text())["evals"]
    case5 = next(item for item in evals if item["id"] == 5)
    assert any(
        "directional or provisional workflow verdict" in item
        for item in case5["assertions"]
    )


def test_automatic_and_explicit_evals_require_the_same_tool_receipts():
    evals = json.loads((SPECIALIST / "evals/evals.json").read_text())["evals"]
    case1 = next(item for item in evals if item["id"] == 1)
    case2 = next(item for item in evals if item["id"] == 2)
    assert "ClinGen_resolve_cspec" in case1["expected_output"]
    assert "ClinGen_search_cspec" not in case1["expected_output"]
    assert "without pre-injected Skill text" in case2["assertions"][0]
    assert "full candidate Codex skill distribution" in case2["assertions"][0]
    for case in (case1, case2):
        assertions = " ".join(case["assertions"])
        for marker in (
            "real ClinGen_resolve_cspec call",
            "MONDO:0005338",
            "HP:0000006",
            "released_spec_found",
            "specification.source_url",
            "specification.vcep",
            "28 distinct evidence records",
            "no self-generated total_score",
            "anywhere in the final report, including the external section",
            "外部专家组结论（引用）",
        ):
            assert marker in assertions, (case["id"], marker)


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


def test_source_handoffs_keep_final_mapping_and_query_provenance():
    text = (SPECIALIST / "SKILL.md").read_text()
    for marker in (
        "`gnomad_get_regional_missense_constraint`",
        "`data.oe` and `data.oe_source`",
        "`data.query.chrom`",
        "`data.query.position`",
        "`data.query.reference_genome`",
        "`mapping.historical`",
        "`mapping.current_model`",
        "`query.variant_id`",
        "`query.dataset`",
        "`query.reference_genome`",
        "`query.dataset_release`",
    ):
        assert marker in text


def test_regional_assessor_sits_between_the_resolver_and_the_calculator():
    """The regional OE guidance is wired into the CSpec-aware pipeline order."""
    text = (SPECIALIST / "SKILL.md").read_text()
    # Prose is compared with runs of whitespace collapsed: re-wrapping a
    # paragraph is not a contract change.
    flat = " ".join(text.split())
    assessor = "ACMG_assess_regional_missense_constraint"
    assert assessor in text
    guidance = text.index("For a missense variant with a published missense")
    assert text.index("**2. Resolve the current rule scene.**") < guidance
    assert guidance < text.index("**4. Evaluate all 28 criteria")
    assert (
        "after the resolver call in step 2 and before the single "
        "`ACMG_calculate_classification` call in step 6"
    ) in flat
    # The assessor is never handed the resolver receipt unprocessed, and an
    # unresolved Released CSpec is not replaced by a research calibration.
    assert "Build the assessor's `cspec` object from the step-2 receipt" in flat
    assert "never pass the resolver receipt through unchanged" in flat
    assert (
        "a research calibration never stands in for an unresolved Released CSpec"
        in flat
    )
    assert (
        "| Regional missense evidence | `ACMG_assess_regional_missense_constraint`"
        in text
    )
    assert "## Regional missense constraint (when considered)" in text


def test_resolver_receipt_is_translated_for_the_regional_assessor():
    """All four resolver statuses have one stated assessor status and a source."""
    text = (SPECIALIST / "SKILL.md").read_text()
    table = text.split("Step-2 `resolution_status`", 1)[1].split("\n\n", 1)[0]
    for row in (
        "`resolved` | `status` `released_spec_found`; `source` is the resolver's "
        "`sources.official_page`",
        "`pm1_defined` is whether that Released CSpec defines PM1",
        "`calibration_allowed` is whether it permits a research calibration",
        "`no_applicable_spec` | `status` `no_released_spec`; `pm1_defined` `false`",
        "`unresolved` | `status` `unresolved`",
        "`lookup_failed` | `status` `failed`",
    ):
        assert row in table, row
    assert text.count("| `unresolved` | `status` `unresolved`") == 1
    # The calculator contract the assessor feeds is unchanged.
    for marker in (
        'response_mode="summary"',
        "`resolution_id` | `rule_context.resolution_id`",
        "`combination_method` | `rule_context.combination_method`",
    ):
        assert marker in text


def test_regional_mechanism_context_is_per_code_in_the_skill():
    """PP2/BP1 carry their own ACGS mechanism; legacy PM1/BP4 carry none."""
    text = (SPECIALIST / "SKILL.md").read_text()
    flat = " ".join(text.split())
    assert "PP2 needs `common`; BP1 needs `truncating`" in flat
    assert "the legacy PM1 and BP4 routes carry no mechanism requirement" in flat
    assert (
        "Only legacy BP4 is limited to transcripts with multiple published MCRs" in flat
    )
    # No blanket gates: every mechanism statement is tied to a code.
    for banned in ("non-missense gene", "never hard-called"):
        assert banned not in flat
    assert "An applicable Released CSpec takes precedence." in flat
    assert "Use the assessor's reported points for display only." in flat


def test_svi_reference_carries_both_regional_calibrations_and_provenance():
    text = (SPECIALIST / "SVI_REFERENCE.md").read_text()
    anchor = "#### Regional missense OE research calibrations"
    assert anchor in text
    assert (
        "SVI_REFERENCE.md#regional-missense-oe-research-calibrations"
        in (SPECIALIST / "SKILL.md").read_text()
    )
    section = text.split(anchor, 1)[1].split("### PP3", 1)[0]
    # Wang/Chao 2026 v3: PP2 <= 0.36 / <= 0.59, BP1 > 1.23 / > 0.97.
    assert "| PP2 | OE ≤ 0.59 | OE ≤ 0.36 |" in section
    assert "| BP1 | OE > 0.97 | OE > 1.23 |" in section
    # Chao/Wang 2024 legacy: PM1 <= 0.21 / <= 0.37, BP4 >= 1.56 / >= 0.97.
    assert "| PM1 | OE ≤ 0.37 | OE ≤ 0.21 |" in section
    assert "| BP4 | OE ≥ 0.97 | OE ≥ 1.56 |" in section
    # Provenance is stated, not implied.
    assert "**Wang/Chao 2026 v3**, default research calibration" in section
    assert "explicit legacy calibration `2024_pm1`" in section
    assert "superseded_by_v3" in section
    assert "preprint" in section
    assert "ACGS 2026" in section
    # Local depletion alone is not standalone PM1.
    assert "PM1 should typically not be applied\n  above Supporting" in text
    assert "requires independent evidence for PM1" in " ".join(
        (SPECIALIST / "SKILL.md").read_text().split()
    )


def test_skill_has_no_default_gene_or_specification_logic():
    """PTEN/GN003 is acceptance material only; nothing in the skill defaults to it."""
    text = (SPECIALIST / "SKILL.md").read_text() + (
        SPECIALIST / "SVI_REFERENCE.md"
    ).read_text()
    flat = text.casefold()
    for forbidden in ("PTEN", "GN003", "mondo:0017623", "135640513"):
        assert forbidden.casefold() not in flat, forbidden
    assert "the specification the resolver selected" in " ".join(text.split())
    assert "Never carry a specification over from an example" in " ".join(text.split())


def test_truncated_tool_results_are_read_from_the_full_result_file():
    """Compact mode delivers oversized receipts as a preview plus a file handle."""
    text = " ".join((SPECIALIST / "SKILL.md").read_text().split())
    for marker in (
        "`_truncated: true`",
        "`_full_result_file`",
        "`_preview`",
        "is a preview, not the receipt",
    ):
        assert marker in text, marker
    traps = text.split("## Traps", 1)[1].split("## Fixed Pipeline", 1)[0]
    assert "_full_result_file" in traps  # front-loaded, not buried


def test_generic_receipt_needs_the_complete_scene_at_resolve_time():
    """A gene-only no_applicable_spec receipt cannot bind the calculator."""
    text = " ".join((SPECIALIST / "SKILL.md").read_text().split())
    assert "generic ACMG/AMP 2015 + ClinGen SVI" in text
    assert "even when no specification is expected" in text
    assert "`cspec_scene_binding_mismatch`" in text
    assert "`unresolved` and `lookup_failed` are stops" in text


def test_clinvar_submissions_are_typed_and_never_acmg_evidence():
    text = " ".join((SPECIALIST / "SKILL.md").read_text().split())
    for marker in (
        "`ClinVar_get_submitted_records`",
        "`classification_type`",
        "`contributes_to_aggregate_classification`",
        "`somatic_clinical_impact`",
        "`oncogenicity`",
        "`vcv_version`",
        "never by sample origin",
        "someone else's assertion",
    ):
        assert marker in text, marker
    wiring = text.split("## Tool Wiring", 1)[1].split("## Standing Rules", 1)[0]
    assert "`ClinVar_get_submitted_records`" in wiring


def test_gnomad_failures_and_allele_number_are_not_absence_evidence():
    text = " ".join((SPECIALIST / "SKILL.md").read_text().split())
    for marker in (
        "`error_code`",
        "is an unknown, never an absence",
        "lookup miss is not a zero",
        "`dataset_release`",
        "whether the locus was callable",
        "site interpretability",
        "Never mark a frequency criterion `met` on a failed or rate-limited lookup",
    ):
        assert marker in text, marker


def test_skill_names_structured_gnomad_outcomes_and_the_site_allele_number_tool():
    """The gnomAD series reports error_code/retry; the agent must read them."""
    text = " ".join((SPECIALIST / "SKILL.md").read_text().split())
    for marker in (
        "`error_code`",
        "`rate_limited`",
        "`transport_error`",
        "retry later, never absence",
        "`not_found`",
        "`gnomad_get_site_allele_number`",
        "`zero_denominator`",
        "`no_row`",
        "`pm2_note`",
        "never PM2 evidence by itself",
    ):
        assert marker in text, marker
    wiring = text.split("## Tool Wiring", 1)[1].split("## Standing Rules", 1)[0]
    assert "`gnomad_get_site_allele_number`" in wiring


def test_skill_reads_resolver_scope_exclusions_bound_scenes_and_attachments():
    text = " ".join((SPECIALIST / "SKILL.md").read_text().split())
    for marker in (
        "`scope_exclusions`",
        "`bound_scenes`",
        "`attachments`",
        "`attachment_material`",
        "`attachments_unverified`",
        "`ClinGen_search_cspec` can embed a whole specification detail",
        "`frequency_rule_unresolved`",
    ):
        assert marker in text, marker
    # A wrong-scene pause is review, never a licence for the generic path.
    assert "review, not the generic path" in text


# --------------------------------------------------------------------------- #
# Scene preflight (2026-12-07): the skill runs ACMG_check_gene_disease_scene
# ahead of the generic route and translates only an explicit conflict into a
# calculator blocker.
# --------------------------------------------------------------------------- #
def _flat_skill():
    return " ".join((SPECIALIST / "SKILL.md").read_text().split())


def _pipeline_body(marker, next_marker):
    """One pipeline passage, from `marker` up to `next_marker`, whitespace-joined."""
    text = (SPECIALIST / "SKILL.md").read_text()
    return " ".join(text.split(marker, 1)[1].split(next_marker, 1)[0].split())


def _rows(heading):
    """The rows of one skill table, keyed by the first cell."""
    text = (SPECIALIST / "SKILL.md").read_text()
    table = text.split(heading, 1)[1].split("\n\n", 1)[0]
    return {
        line.split("|")[1].strip(): line
        for line in table.splitlines()
        if line.startswith("| `")
    }


def test_scene_preflight_runs_after_the_resolver_and_before_the_generic_route():
    text = (SPECIALIST / "SKILL.md").read_text()
    step = "**2b. Check the gene–disease–inheritance scene before any generic route.**"
    assert step in text
    resolver = text.index("**2. Resolve the current rule scene.**")
    assert (
        resolver
        < text.index(step)
        < text.index("**3. Collect and validate raw facts.**")
    )
    for marker in (
        "`ACMG_check_gene_disease_scene(gene=..., mondo_id=..., inheritance_id=...)`",
        "copied verbatim from the resolver's `data.scene`",
        "It changes no resolver status and no calculator input",
        "a `resolved` scene is never downgraded by it",
    ):
        assert marker in _flat_skill(), marker
    wiring = (
        _flat_skill().split("## Tool Wiring", 1)[1].split("## Standing Rules", 1)[0]
    )
    assert "`ACMG_check_gene_disease_scene` after the step-2 resolution" in wiring


def test_only_an_explicit_scene_conflict_becomes_a_blocking_issue():
    """Each preflight status has one stated action, and only conflict blocks."""
    rows = _rows("| Preflight `status` | Action |")
    assert sorted(rows) == ["`conflict`", "`consistent`", "`error`", "`unverified`"]
    conflict = rows["`conflict`"]
    assert "Append the receipt's `message` verbatim to `blocking_issues`" in conflict
    assert "add nothing else" in conflict
    assert "The calculator then pauses with `blocking_issues_present`" in conflict
    for status, marker in (
        (
            "`unverified`",
            "A disclosure, never a block: add nothing to `blocking_issues`",
        ),
        ("`consistent`", "It is not a classification and adds no evidence code"),
        ("`error`", "never report an `error` as `needs_review`"),
    ):
        assert marker in rows[status], (status, marker)
        assert "Append" not in rows[status]
    # The two adopted rules, and the states that never become a conflict.
    for marker in (
        (
            "`scene_refuted`, a record for the exact gene, exact MONDO disease and "
            "requested inheritance carrying an explicit Refuted verdict"
        ),
        "`curated_subtype_gene_mismatch`, the exact MONDO disease",
        "A `No Known Disease Relationship` record, a Limited or Disputed classification",
        (
            "similar name, an unknown inheritance and an unreadable source each "
            "leave the scene `unverified`"
        ),
        "never generalize a `conflict` to the family",
        "`pending_conflicts` are labelled not applied and are never carried",
    ):
        assert marker in _flat_skill(), marker
    # Front-loaded as a trap, not buried in the pipeline.
    traps = _flat_skill().split("## Traps", 1)[1].split("## Fixed Pipeline", 1)[0]
    assert "Only its `conflict` status blocks" in traps


def test_skill_distinguishes_tool_names_from_tool_name():
    rows = _rows("| Name | Where it belongs |")
    for cell, marker in (
        (
            "`tool_name`",
            (
                '`execute_tool(tool_name="ACMG_check_gene_disease_scene", '
                "arguments={...})`"
            ),
        ),
        (
            "`tool_names`",
            '`get_tool_info(tool_names="ACMG_calculate_classification")`',
        ),
        (
            "`gene`, `mondo_id`, `inheritance_id`, `criterion`, `snapshot_id`",
            "`ClinGen_resolve_cspec` arguments",
        ),
        (
            (
                "`variant_context.gene`, `variant_context.disease`, "
                "`variant_context.inheritance_mode`"
            ),
            (
                "copy `data.scene.gene`, `data.scene.mondo_id` and "
                "`data.scene.inheritance_id` into them"
            ),
        ),
        (
            "`spec_id`, `version`, `sources.official_page`",
            (
                "`rule_context.specification.id`, `rule_context.specification.version` "
                "and `rule_context.specification.source_url`"
            ),
        ),
    ):
        assert marker in rows[cell], cell
    for marker in (
        "the compact MCP `execute_tool` argument, singular",
        "the compact MCP `get_tool_info` argument, plural",
        "they are never fields of a tool's own `arguments`",
        "is refused before any lookup",
        "correct the request instead of retrying with more names",
    ):
        assert marker in _flat_skill(), marker


def test_skill_separates_a_calculator_request_error_from_the_scene_pause():
    for marker in (
        "A `status: error` whose message names `variant_context.<field>` means the",
        "`Hypogonadotropic hypogonadism 15 (MONDO:0013946; OMIM:614880)`",
        "none is extracted from surrounding text",
        "the three scene fields first and then the receipt and method fields",
        "this is not `needs_review` and is never reported as a pause",
        "A different exact identifier stays the `cspec_scene_binding_mismatch` pause",
        "One receipt binds exactly one scene",
    ):
        assert marker in _flat_skill(), marker
    traps = _flat_skill().split("## Traps", 1)[1].split("## Fixed Pipeline", 1)[0]
    assert "never pull an identifier out of a display string" in traps


def test_recalculation_is_documented_as_complete_replacement_with_both_receipts():
    body = _pipeline_body("**3d. Recalculate", "**4. Evaluate all 28 criteria")
    for marker in (
        "It is a revision by complete criterion replacement",
        "each entry of `replacements` replaces the whole record of one known criterion",
        (
            "New evidence or a correction is a revision; sending the same complete "
            "record again is an exact retry"
        ),
        "A revision has `changed: true` and a revised `after` receipt",
        (
            "An exact retry has `changed: false` and identical `before` and `after` "
            "receipts"
        ),
        "it is a disclosed no-op and proves nothing new",
        "The tool mints no identifier of its own",
        (
            "Keep the original receipt (`before`), the revised receipt (`after`) and "
            "the reason for the replacement"
        ),
        "A replacement cannot carry the variant, the rule context or `blocking_issues`",
        "Send an assessor's record exactly as the assessor returned it",
        "an original `needs_review` stays visible in `before`",
    ):
        assert marker in body, marker
    for marker in (
        "A changed scene or a changed blocker set is not a recalculation",
        "go through complete reassessment",
        "label an exact retry as unchanged",
    ):
        assert marker in _flat_skill(), marker


def test_skill_keeps_population_absence_and_unavailability_states_apart():
    for marker in (
        (
            "`ac_zero` (an explicit AC=0 record), `absent_from_callset` and "
            "`not_found` are verified absences from that callset"
        ),
        (
            "each yields `covered_no_alternate` only at a locus with a verified "
            "positive AN and only for a single-nucleotide allele"
        ),
        (
            "`unavailable` (a present record with no usable count), `mismatch`, "
            "`transport_error` and `not_requested` are unknown states"
        ),
        "never become PM2 or an `AC=0`",
        "An absence is bound to the exact dataset, release, assembly and callset",
    ):
        assert marker in _flat_skill(), marker


def test_skill_binds_the_regional_oe_record_to_its_release_and_assembly():
    for marker in (
        "The OE record is bound to one release and one assembly",
        "the default `2026_v3` calibration reads gnomAD v4.1.1 on GRCh38",
        "the legacy `2024_pm1` calibration reads gnomAD v2.1.1 on GRCh37",
        "returns `needs_review` with `source_release_mismatch`",
        "never strip a transcript version or substitute a transcript to make a row fit",
    ):
        assert marker in _flat_skill(), marker
    text = (SPECIALIST / "SKILL.md").read_text()
    guidance = text.index("For a missense variant with a published missense")
    binding = text.index("The OE record is bound to one release and one assembly")
    assert guidance < binding < text.index("**4. Evaluate all 28 criteria")


def test_report_template_and_reporting_carry_the_scene_check():
    text = (SPECIALIST / "SKILL.md").read_text()
    template = text.split("```markdown\n", 1)[1].split("\n```", 1)[0]
    assert [line for line in template.splitlines() if line.startswith("## ")] == [
        "## Variant identity and applicable specification",
        "## Gene–disease–inheritance scene check",
        "## Review reasons and provisional points returned by the calculator",
        "## Met pathogenic and benign criteria",
        "## Regional missense constraint (when considered)",
        "## Other criteria and reasons they were not counted",
        "## 已报道文献",
        "## 外部专家组结论（引用）",
        "## Gaps and unresolved items",
    ]
    for marker in (
        "Report the scene check by its own status",
        (
            "An `unverified` scene is disclosed under `Gaps and unresolved items` "
            "with every reason"
        ),
        "never appears as a blocker or as a confirmation",
    ):
        assert marker in _flat_skill(), marker


# --------------------------------------------------------------------------- #
# DSH3 fields and failure handling: the assessor's outcomes, the calculator's
# refusals and the reuse record are all read by name, so the skill names the
# codes the runtime issues and none that it does not.
# --------------------------------------------------------------------------- #
def _flat_svi():
    return " ".join((SPECIALIST / "SVI_REFERENCE.md").read_text().split())


# Every reason the skill hands to a reader, each explained where it is named.
DOCUMENTED_REVIEW_REASONS = (
    "cspec_scene_binding_mismatch",
    "cspec_applicability_unresolved",
    "frequency_evidence_incomplete",
    "frequency_criteria_conflict",
    "frequency_policy_unavailable",
    "frequency_policy_invalid",
    "frequency_policy_scope_mismatch",
    "frequency_assessment_unavailable",
    "frequency_receipt_invalid",
    "frequency_receipt_evidence_mismatch",
)


def test_every_reason_the_skill_names_is_one_the_runtime_issues():
    """A reason no tool emits would send a reader after a failure that cannot
    happen, and past the one that did."""
    from tooluniverse.acmg_population_frequency import REVIEW_REASONS

    text, svi = _flat_skill(), _flat_svi()
    for code in DOCUMENTED_REVIEW_REASONS:
        assert code in REVIEW_REASONS, code
        assert code in text, code
    # The calculator's own pause for a Released rule that cannot be executed.
    assert "pauses with `frequency_rule_unresolved`" in text
    assert "`frequency_rule_unresolved`" in svi


def test_skill_reads_the_three_assessment_outcomes():
    """`assessed`, `needs_review` and `manual` each have one stated action."""
    from tooluniverse.acmg_population_frequency import ASSESSMENT_STATUSES

    text = _flat_skill()
    for status in ASSESSMENT_STATUSES:
        assert f"**`{status}`**" in text, status
    for marker in (
        # assessed: the row a met record is copied from, and the receipt.
        "(`status`, `strength`, `frequency_observation_ids`, `measurements`, "
        "`rule`) and `data.receipt` is issued",
        # needs_review: nothing scored, no receipt, the reasons to read.
        "**`needs_review`**: nothing is scored and no receipt exists; read "
        "`data.review_reasons`",
        # manual: scored on the generic path instead.
        "**`manual`**: no Released CSpec applies and no policy was named, so "
        "the criteria are not scored here",
        "the `frequency_observation_ids` and `strength` of their `evaluation` rows",
        "A simulation receipt or an altered one is `frequency_receipt_invalid`",
        "the generic observation and source-fact gates still run with a receipt",
        "Only an `assessed` formal result carries a receipt.",
    ):
        assert marker in text, marker


def test_skill_states_when_a_policy_is_consulted_and_how_a_draft_is_refused():
    """An approved policy acts only where no specification applies, and the
    bundled drafts never act; the skill names the answer that says so."""
    from tooluniverse.acmg_population_frequency import (
        DRAFT_POLICIES,
        POLICY_DIR_ENV,
    )

    text = _flat_skill()
    for marker in (
        "a `policy_ref` sent there is not applied (the result says so in `note`)",
        (
            "a laboratory policy given in `policy_ref` is consulted only when "
            "the resolver found `no_applicable_spec`"
        ),
        f"(`{POLICY_DIR_ENV}`; none is configured by default)",
        "a recorded clinical review and approval",
        "the result is marked `simulation: true` with a `disclosure`",
        "written for autosomal dominant scenes only",
        (
            "Naming one in `formal` mode, at another version or for another "
            "inheritance mode returns `frequency_policy_scope_mismatch`"
        ),
        "Name only codes the applicable rule defines",
        "(when both are passed they must name the same resolution)",
    ):
        assert marker in text, marker
    for draft in DRAFT_POLICIES:
        assert f"`{draft}`" in text, draft


def test_skill_reads_the_reuse_record_and_the_pinned_release():
    """`observation_reuse` is read by its fields, and the one reusable dataset
    is the one the runtime pins."""
    from tooluniverse.gnomad_tool import PINNED_DATASET_RELEASES

    text = _flat_skill()
    ((dataset, release),) = PINNED_DATASET_RELEASES.items()
    assert f"(today {dataset}, release {release})" in text
    for marker in (
        "`outcome` is `unchanged`, `changed` (the new observation is under "
        "`superseded_by`) or `not_returned` (the prior is kept) after a refresh",
        (
            "`observed_at` is when the observation was stored (`null` when the "
            "store cannot say — it is reported, never estimated) and "
            "`checked_at` is when it was checked"
        ),
        "reused by `observation_id` and fetched again only with `refresh=true`",
        "reported with its reuse age (`observed_at`, `checked_at`), including a "
        "failed refresh",
    ):
        assert marker in text, marker


def test_skill_says_which_fields_a_pinned_clinvar_snapshot_leaves_blank():
    """The blank legacy fields are the ones the tool's own `snapshot_note` names."""
    from tooluniverse.clinvar_tool import _PINNED_VIEW_NOTE

    text = _flat_skill()
    assert (
        "blank on purpose (`snapshot_note`), so read those from the current "
        "record, never from the snapshot"
    ) in text
    for field in ("genes", "obj_type", "chromosome", "location", "condition_xrefs"):
        assert f"`{field}`" in text, field
        assert field in _PINNED_VIEW_NOTE, field


def test_tool_info_is_shown_as_the_single_tool_string_call():
    """One name per `get_tool_info` call, as a string: the form the acceptance
    verifier exercises against the live compact MCP server."""
    text = _flat_skill()
    assert '`get_tool_info(tool_names="ACMG_get_workflow_info")`' in text
    assert 'get_tool_info(tool_names="ACMG_calculate_classification")' in text
    assert "one tool name per `get_tool_info` call" in text
    assert "tool_names=[" not in text


def test_svi_reference_agrees_with_the_skill_on_receipts_and_refusals():
    """The reference and the skill say the same thing about when a receipt
    exists and which answer refuses it."""
    for marker in (
        "consulted only when no specification applies",
        "returns a receipt only when the assessment is `assessed`",
        "the calculator refuses (`frequency_receipt_invalid`)",
        (
            "naming one in `formal` mode or for another inheritance mode "
            "returns `frequency_policy_scope_mismatch`"
        ),
        (
            "a bound the released wording does not make machine-readable leaves "
            "the criterion at `needs_review`, and it is not scored by hand"
        ),
        "the receipt of an `assessed` formal `ACMG_assess_population_frequency` call",
        (
            "(`frequency_receipt_invalid`, `frequency_receipt_evidence_mismatch`, "
            "`frequency_criteria_conflict`)"
        ),
    ):
        assert marker in _flat_svi(), marker


@pytest.mark.parametrize("skill", [GENERAL, SPECIALIST])
@pytest.mark.parametrize("prefix", ["", "plugin", "plugins/tooluniverse"])
def test_reported_literature_is_visible_in_every_final_answer(skill, prefix):
    text = (ROOT / prefix / "skills" / skill.name / "SKILL.md").read_text()
    assert "ACMG_search_variant_literature" in text
    assert "reported_literature" in text
    template = text.split("# Calculator outcome: [computed", 1)[1].split("```", 1)[0]
    assert "## 已报道文献" in template
    assert "患者数" in template and "是否计分" in template
    if skill == SPECIALIST:
        for term in ("Q197X", "BIRC4", "scan-literature", "not_assessed", "not_met"):
            assert term in text
