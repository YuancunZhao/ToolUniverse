"""Boundary, eligibility and SDK tests for regional missense constraint."""

from math import inf, nextafter

import pytest

from tooluniverse.acmg_regional_missense_constraint import (
    assess_regional_missense_constraint,
)


pytestmark = pytest.mark.unit

V3 = "2026_v3"
LEGACY = "2024_pm1"
SUPPORTING = "Supporting"
MODERATE = "Moderate"
V3_SOURCE = (
    "https://storage.googleapis.com/gcp-public-data--gnomad/papers/2026-rmc/"
    "gnomad_v4.1.1_non_outlier_mcrs.tsv"
)
LEGACY_SOURCE = (
    "https://gnomad.broadinstitute.org/gene/ENSG00000123456?dataset=gnomad_r2_1"
)
EVIDENCE_FIELDS = {
    "criterion",
    "status",
    "strength",
    "rationale",
    "source_refs",
    "rule_refs",
    "evidence_ids",
    "source_facts",
}


def _arguments(oe=0.18, calibration=V3, mechanism="common", region_count=2):
    legacy = calibration == LEGACY
    source_url = LEGACY_SOURCE if legacy else V3_SOURCE
    return {
        "gene": "TESTGENE",
        "transcript": "ENST00000123456.2",
        "consequence": "missense_variant",
        "variant_position": {"chrom": "chr3", "position": 150},
        "oe": oe,
        "oe_source": {
            "dataset": "gnomad_mcr",
            "version": "2.1.1" if legacy else "4.1.1",
            "metric": "regional_missense_oe",
            "region_id": "synthetic-mcr",
            "url": source_url,
            "transcript": "ENST00000123456",
            "assembly": "GRCh37" if legacy else "GRCh38",
            "chrom": "chr3",
            "start": 100,
            "end": 200,
            "region_count": region_count,
        },
        "calibration": calibration,
        "missense_mechanism": mechanism,
        "depletion_evidence": {"supported": True, "source": source_url},
        "hotspot_or_critical_domain_evidence": {
            "fact_id": "synthetic-hotspot",
            "source": "synthetic independent structural evidence",
            "max_strength": MODERATE,
        },
        "cspec": {
            "status": "no_released_spec",
            "pm1_defined": False,
            "calibration_allowed": True,
        },
    }


@pytest.mark.parametrize(
    "calibration, cutoff, criterion, strengths, mechanism",
    [
        (V3, 0.36, "PP2", (MODERATE, MODERATE, SUPPORTING), "common"),
        (V3, 0.59, "PP2", (SUPPORTING, SUPPORTING, None), "common"),
        (V3, 0.97, "BP1", (None, None, SUPPORTING), "truncating"),
        (V3, 1.23, "BP1", (SUPPORTING, SUPPORTING, MODERATE), "truncating"),
        (LEGACY, 0.21, "PM1", (MODERATE, MODERATE, SUPPORTING), "common"),
        (LEGACY, 0.37, "PM1", (SUPPORTING, SUPPORTING, None), "common"),
        (LEGACY, 0.97, "BP4", (None, SUPPORTING, SUPPORTING), "common"),
        (LEGACY, 1.56, "BP4", (SUPPORTING, MODERATE, MODERATE), "common"),
    ],
)
def test_exact_boundaries(calibration, cutoff, criterion, strengths, mechanism):
    """Check each exact cutoff and both nearest representable values without rounding."""
    for oe, strength in zip(
        (nextafter(cutoff, -inf), cutoff, nextafter(cutoff, inf)), strengths
    ):
        result = assess_regional_missense_constraint(
            _arguments(oe, calibration, mechanism=mechanism)
        )
        assert (result["status"], result["criterion"], result["strength"]) == (
            "met" if strength else "not_met",
            criterion if strength else None,
            strength,
        ), (calibration, oe, result)
        record = result["evidence_record"]
        if strength:
            assert record["strength"] == strength
            assert set(record) == EVIDENCE_FIELDS
            assert result["fact_id"] in record["evidence_ids"]
            magnitude = 2 if strength == MODERATE else 1
            assert result["points"] == (
                -magnitude if criterion.startswith("B") else magnitude
            )
        else:
            assert record is None
            assert result["points"] == 0


@pytest.mark.parametrize("oe", [-0.01, None, True, "0.18", float("nan"), inf, -inf])
def test_invalid_oe_never_builds_evidence(oe):
    """Missing, coerced and non-finite OE values produce structured errors."""
    result = assess_regional_missense_constraint(_arguments(oe, LEGACY))
    assert result["status"] == "error"
    assert result["reason"] == "invalid_oe"
    assert result["evidence_record"] is None
    assert "superseded_by_v3" in result["warnings"]


@pytest.mark.parametrize(
    "changes, status, reason",
    [
        ({"version": "2.1.1"}, "needs_review", "source_release_mismatch"),
        ({"assembly": "GRCh37"}, "needs_review", "source_release_mismatch"),
        ({"metric": "mpc"}, "error", "invalid_oe_source"),
        ({"metric": "gene_missense_oe"}, "error", "invalid_oe_source"),
        ({"dataset": "custom_window"}, "error", "invalid_oe_source"),
        (
            {"url": "https://example.org/custom-window.tsv"},
            "error",
            "invalid_oe_source",
        ),
        ({"url": LEGACY_SOURCE}, "error", "invalid_oe_source"),
        (
            {"url": V3_SOURCE.replace("gnomad_v4.1.1_non_outlier", "fake")},
            "error",
            "invalid_oe_source",
        ),
        ({"region_id": ""}, "error", "invalid_oe_source"),
        ({"transcript": "ENST00000123456.3"}, "needs_review", "transcript_mismatch"),
        ({"start": 151}, "needs_review", "variant_outside_region"),
        ({"end": 99}, "error", "invalid_region_coordinates"),
    ],
)
def test_invalid_or_inapplicable_mcr_source(changes, status, reason):
    """Only an official, version-matched MCR row can support the call."""
    arguments = _arguments()
    arguments["oe_source"].update(changes)
    result = assess_regional_missense_constraint(arguments)
    assert (result["status"], result["reason"]) == (status, reason)
    assert result["evidence_record"] is None


@pytest.mark.parametrize(
    "calibration, url",
    [
        (V3, V3_SOURCE.replace("non_outlier", "all")),
        (V3, LEGACY_SOURCE.replace("gnomad_r2_1", "gnomad_r4")),
        (
            LEGACY,
            "https://datasetgnomad.blob.core.windows.net/dataset/release/2.1.1/"
            "regional_missense_constraint/gnomAD_v2.1.1_transcripts_with_rmc.tsv",
        ),
    ],
)
def test_release_sources_match_their_calibration(calibration, url):
    """Official regional release files and matching browser datasets qualify."""
    arguments = _arguments(calibration=calibration)
    arguments["oe_source"]["url"] = url
    assert assess_regional_missense_constraint(arguments)["status"] == "met"


@pytest.mark.parametrize(
    "changes, reason",
    [
        ({"consequence": "synonymous_variant"}, "non_missense_consequence"),
        ({"missense_mechanism": "absent"}, "pp2_mechanism_unconfirmed"),
        ({"missense_mechanism": "truncating"}, "pp2_mechanism_unconfirmed"),
        ({"missense_mechanism": "unknown"}, "pp2_mechanism_unconfirmed"),
        ({"depletion_evidence": None}, "local_depletion_unconfirmed"),
        (
            {"depletion_evidence": {"supported": True, "source": " "}},
            "local_depletion_unconfirmed",
        ),
    ],
)
def test_pathogenic_evidence_stays_unscored_when_eligibility_is_unconfirmed(
    changes, reason
):
    """A pathogenic-range OE cannot establish the variant or disease prerequisites."""
    result = assess_regional_missense_constraint(dict(_arguments(), **changes))
    assert (result["status"], result["reason"]) == ("needs_review", reason)
    assert result["strength"] is None
    assert result["evidence_record"] is None


@pytest.mark.parametrize("calibration, criterion", [(V3, "BP1"), (LEGACY, "BP4")])
def test_benign_threshold_has_no_depletion_prerequisite(calibration, criterion):
    """A high-OE MCR can match a benign threshold without local depletion."""
    arguments = _arguments(
        1.75, calibration, mechanism="truncating" if criterion == "BP1" else "common"
    )
    del arguments["depletion_evidence"]
    result = assess_regional_missense_constraint(arguments)
    assert (result["status"], result["criterion"], result["points"]) == (
        "met",
        criterion,
        -2,
    )


@pytest.mark.parametrize(
    "criterion, oe, mechanism, status, reason",
    [
        ("PP2", 0.18, "common", "met", "calibrated_threshold_met"),
        ("PP2", 0.18, "truncating", "needs_review", "pp2_mechanism_unconfirmed"),
        ("PP2", 0.18, "absent", "needs_review", "pp2_mechanism_unconfirmed"),
        ("PP2", 0.18, "unknown", "needs_review", "pp2_mechanism_unconfirmed"),
        ("BP1", 1.24, "common", "needs_review", "bp1_mechanism_unconfirmed"),
        ("BP1", 1.24, "truncating", "met", "calibrated_threshold_met"),
        ("BP1", 1.24, "absent", "needs_review", "bp1_mechanism_unconfirmed"),
        ("BP1", 1.24, "unknown", "needs_review", "bp1_mechanism_unconfirmed"),
    ],
)
def test_mechanism_context_is_required_per_code(
    criterion, oe, mechanism, status, reason
):
    """PP2 needs a common missense mechanism and BP1 a primarily truncating one."""
    arguments = _arguments(oe, mechanism=mechanism)
    if criterion == "BP1":
        del arguments["depletion_evidence"]
    result = assess_regional_missense_constraint(arguments)
    assert (result["criterion"], result["status"], result["reason"]) == (
        criterion,
        status,
        reason,
    ), result
    if status == "needs_review":
        assert result["candidate_strength"] == MODERATE
        assert result["strength"] is None
        assert result["evidence_record"] is None


@pytest.mark.parametrize("mechanism", ["common", "truncating", "absent", "unknown"])
def test_legacy_codes_do_not_depend_on_the_mechanism(mechanism):
    """The legacy PM1 and BP4 routes keep their own guards for every mechanism."""
    pathogenic = assess_regional_missense_constraint(
        _arguments(0.18, LEGACY, mechanism=mechanism)
    )
    assert (
        pathogenic["criterion"],
        pathogenic["status"],
        pathogenic["reason"],
        pathogenic["strength"],
        pathogenic["points"],
    ) == ("PM1", "met", "calibrated_threshold_met", MODERATE, 2)
    benign = assess_regional_missense_constraint(
        _arguments(1.75, LEGACY, mechanism=mechanism)
    )
    assert (
        benign["criterion"],
        benign["status"],
        benign["reason"],
        benign["strength"],
        benign["points"],
    ) == ("BP4", "met", "calibrated_threshold_met", MODERATE, -2)


def test_single_mcr_transcript_is_rejected_only_for_legacy_bp4():
    """One published MCR supports every calibration except the 2024 BP4 one."""
    benign = _arguments(1.24, mechanism="truncating", region_count=1)
    del benign["depletion_evidence"]
    for arguments, criterion in (
        (_arguments(0.18, region_count=1), "PP2"),
        (benign, "BP1"),
        (_arguments(0.18, LEGACY, region_count=1), "PM1"),
    ):
        result = assess_regional_missense_constraint(arguments)
        assert (
            result["criterion"],
            result["status"],
            result["reason"],
            result["strength"],
        ) == (
            criterion,
            "met",
            "calibrated_threshold_met",
            MODERATE,
        ), result
    rejected = assess_regional_missense_constraint(
        _arguments(1.75, LEGACY, region_count=1)
    )
    assert (
        rejected["criterion"],
        rejected["status"],
        rejected["reason"],
        rejected["candidate_strength"],
    ) == ("BP4", "needs_review", "single_region_transcript", MODERATE)
    assert rejected["evidence_record"] is None


def test_invalid_missense_mechanism_is_a_structured_error():
    """A mechanism outside the four documented values is never assessed."""
    result = assess_regional_missense_constraint(_arguments(mechanism="lof"))
    assert (result["status"], result["reason"]) == (
        "error",
        "invalid_missense_mechanism",
    )
    assert result["evidence_record"] is None
    assert result["error"] == result["rationale"]


def test_met_bp1_states_the_acgs_mechanism_context():
    """A met BP1 record names the context that its OE value cannot establish."""
    arguments = _arguments(1.24, mechanism="truncating")
    del arguments["depletion_evidence"]
    result = assess_regional_missense_constraint(arguments)
    assert result["status"] == "met"
    assert result["rationale"] == (
        "Published regional missense OE 1.24 meets BP1 Moderate under 2026_v3."
        " The gene is one in which primarily truncating variants are known to"
        " cause disease (ACGS BP1)."
    )
    assert result["evidence_record"]["rationale"] == result["rationale"]


def test_released_cspec_override_precedes_oe_validation():
    """A sourced override survives an unavailable OE and retains the legacy warning."""
    arguments = _arguments(None, LEGACY)
    arguments["cspec"] = {
        "status": "released_spec_found",
        "pm1_defined": True,
        "calibration_allowed": False,
        "source": "https://cspec.genome.network/cspec/ui/svi/doc/GN001",
    }
    result = assess_regional_missense_constraint(arguments)
    assert (result["status"], result["reason"], result["cspec_override"]) == (
        "needs_review",
        "cspec_override",
        True,
    )
    assert "superseded_by_v3" in result["warnings"]
    assert result["evidence_record"] is None


def test_policy_can_report_candidate_without_creating_scoring_record():
    """Show the v3 match even when the applicable rules disallow research calibration."""
    arguments = _arguments()
    arguments["cspec"]["calibration_allowed"] = False
    result = assess_regional_missense_constraint(arguments)
    assert (result["status"], result["reason"]) == (
        "needs_review",
        "calibration_not_allowed",
    )
    assert (result["criterion"], result["candidate_strength"]) == ("PP2", MODERATE)
    assert result["strength"] is None
    assert result["evidence_record"] is None
    assert "preprint_research_calibration" in result["warnings"]


def test_legacy_pm1_independent_evidence_limits_strength():
    """Cap a Moderate threshold at the strength supported by the separate fact."""
    arguments = _arguments(0.18, LEGACY)
    hotspot = arguments["hotspot_or_critical_domain_evidence"]
    hotspot["max_strength"] = SUPPORTING
    result = assess_regional_missense_constraint(arguments)
    assert (result["criterion"], result["strength"], result["points"]) == (
        "PM1",
        SUPPORTING,
        1,
    )
    assert set(result["evidence_record"]["evidence_ids"]) == {
        result["fact_id"],
        "gnomad_mcr_observation:ENST00000123456",
        hotspot["fact_id"],
    }
    hotspot["fact_id"] = result["fact_id"]
    repeated = assess_regional_missense_constraint(arguments)
    assert repeated["status"] == "needs_review"
    assert repeated["reason"] == "pm1_independent_evidence_unconfirmed"
    assert repeated["evidence_record"] is None


def test_legacy_pm1_without_independent_evidence_stays_unscored():
    """Local depletion alone never establishes the legacy PM1 route."""
    arguments = _arguments(0.18, LEGACY)
    del arguments["hotspot_or_critical_domain_evidence"]
    result = assess_regional_missense_constraint(arguments)
    assert (result["status"], result["reason"]) == (
        "needs_review",
        "pm1_independent_evidence_unconfirmed",
    )
    assert result["evidence_record"] is None


def test_unsupported_depletion_claim_cannot_score():
    """A citation that does not assert depletion leaves the pathogenic claim unscored."""
    arguments = _arguments()
    arguments["depletion_evidence"]["supported"] = False
    result = assess_regional_missense_constraint(arguments)
    assert (result["status"], result["reason"]) == (
        "needs_review",
        "local_depletion_unconfirmed",
    )
    assert result["evidence_record"] is None


@pytest.mark.parametrize(
    "source", [None, "http://cspec.genome.network/svi/GN001", "cspec.genome.network"]
)
def test_released_cspec_override_needs_an_https_source(source):
    """An override that cannot be cited is referred to review, not applied."""
    arguments = _arguments()
    arguments["cspec"] = {
        "status": "released_spec_found",
        "pm1_defined": True,
        "calibration_allowed": True,
    }
    if source is not None:
        arguments["cspec"]["source"] = source
    result = assess_regional_missense_constraint(arguments)
    assert (result["status"], result["reason"], result["cspec_override"]) == (
        "needs_review",
        "missing_cspec_source",
        False,
    )
    assert result["evidence_record"] is None


def test_one_observation_id_ties_both_releases_of_a_transcript():
    """Releases of one transcript's regional OE share an id, so two codes collide."""
    current = assess_regional_missense_constraint(_arguments())
    legacy = assess_regional_missense_constraint(_arguments(calibration=LEGACY))
    assert current["fact_id"] != legacy["fact_id"]
    for result in (current, legacy):
        assert (
            "gnomad_mcr_observation:ENST00000123456"
            in result["evidence_record"]["evidence_ids"]
        )


def test_observation_identity_is_stable_across_positions_and_source_links():
    """Both inclusive region endpoints and either official link identify one MCR."""
    arguments = _arguments()
    arguments["variant_position"]["position"] = 100
    first = assess_regional_missense_constraint(arguments)
    assert first == assess_regional_missense_constraint(arguments)
    arguments["variant_position"]["position"] = 200
    arguments["oe_source"]["url"] = LEGACY_SOURCE.replace("gnomad_r2_1", "gnomad_r4")
    arguments["oe_source"]["transcript"] = arguments["transcript"]
    second = assess_regional_missense_constraint(arguments)
    assert first["status"] == second["status"] == "met"
    assert first["fact_id"] == second["fact_id"]


@pytest.mark.parametrize(
    "calibration, changes, expected, received",
    [
        (V3, {"version": "2.1.1"}, "4.1.1 on GRCh38", "2.1.1 on GRCh38"),
        (V3, {"assembly": "GRCh37"}, "4.1.1 on GRCh38", "4.1.1 on GRCh37"),
        (LEGACY, {"version": "4.1.1"}, "2.1.1 on GRCh37", "4.1.1 on GRCh37"),
        (LEGACY, {"assembly": "GRCh38"}, "2.1.1 on GRCh37", "2.1.1 on GRCh38"),
    ],
)
def test_source_release_mismatch_names_both_sides_and_where_they_came_from(
    calibration, changes, expected, received
):
    """A reviewer is told which release the calibration needs and which arrived."""
    arguments = _arguments(calibration=calibration)
    arguments["oe_source"].update(changes)
    result = assess_regional_missense_constraint(arguments)
    assert (result["status"], result["reason"]) == (
        "needs_review",
        "source_release_mismatch",
    )
    rationale = result["rationale"]
    assert expected in rationale and received in rationale
    assert calibration in rationale
    assert "oe_source.version and oe_source.assembly" in rationale
    assert arguments["oe_source"]["url"] in rationale


@pytest.mark.parametrize(
    "source_transcript, note",
    [
        ("ENST00000123456.3", "another version of the same stable ID"),
        ("ENST00000999999.1", None),
    ],
)
def test_transcript_mismatch_names_both_transcripts_and_where_they_came_from(
    source_transcript, note
):
    """A reviewer is told which transcript the variant and the region use."""
    arguments = _arguments()
    arguments["oe_source"]["transcript"] = source_transcript
    result = assess_regional_missense_constraint(arguments)
    assert (result["status"], result["reason"]) == (
        "needs_review",
        "transcript_mismatch",
    )
    rationale = result["rationale"]
    assert "ENST00000123456.2" in rationale and source_transcript in rationale
    assert "oe_source.transcript" in rationale
    assert arguments["oe_source"]["url"] in rationale
    assert (note in rationale) if note else ("another version" not in rationale)
    assert result["evidence_record"] is None


def test_unversioned_source_transcript_still_matches_its_stable_id():
    """The published tables carry the stable ID alone; that is not a mismatch."""
    arguments = _arguments()
    arguments["oe_source"]["transcript"] = "ENST00000123456"
    result = assess_regional_missense_constraint(arguments)
    assert (result["status"], result["reason"]) == ("met", "calibrated_threshold_met")


@pytest.mark.parametrize(
    "calibration, variant_assembly, expected",
    [(V3, "GRCh37", "GRCh38"), (LEGACY, "GRCh38", "GRCh37")],
)
def test_variant_position_assembly_must_match_the_source_assembly(
    calibration, variant_assembly, expected
):
    """A position in another assembly is not comparable; nothing is lifted over."""
    arguments = _arguments(calibration=calibration)
    arguments["variant_position"]["reference_genome"] = variant_assembly
    result = assess_regional_missense_constraint(arguments)
    assert (result["status"], result["reason"]) == (
        "needs_review",
        "variant_assembly_mismatch",
    )
    rationale = result["rationale"]
    assert expected in rationale and variant_assembly in rationale
    assert "oe_source.assembly" in rationale
    assert "variant_position.reference_genome" in rationale
    assert arguments["oe_source"]["url"] in rationale
    assert result["strength"] is None and result["evidence_record"] is None


def test_variant_assembly_mismatch_is_reported_before_region_containment():
    """The assembly disagreement explains the case; an interval check could not."""
    arguments = _arguments()
    arguments["variant_position"].update(reference_genome="GRCh37", position=999)
    result = assess_regional_missense_constraint(arguments)
    assert result["reason"] == "variant_assembly_mismatch"


@pytest.mark.parametrize("calibration", [V3, LEGACY])
@pytest.mark.parametrize("declared", [None, "same"])
def test_variant_position_assembly_is_optional_and_a_matching_one_changes_nothing(
    calibration, declared
):
    """Callers that omit the assembly, or declare the right one, are unaffected."""
    arguments = _arguments(calibration=calibration)
    legacy = assess_regional_missense_constraint(arguments)
    if declared == "same":
        arguments["variant_position"]["reference_genome"] = arguments["oe_source"][
            "assembly"
        ]
    updated = assess_regional_missense_constraint(arguments)
    assert updated == legacy
    assert (updated["status"], updated["reason"]) == ("met", "calibrated_threshold_met")


@pytest.mark.parametrize("declared", ["hg19", "GRCH38", "", 38])
def test_unrecognised_variant_position_assembly_is_a_structured_error(declared):
    """An assembly label that names nothing is refused, not read as a match."""
    arguments = _arguments()
    arguments["variant_position"]["reference_genome"] = declared
    result = assess_regional_missense_constraint(arguments)
    assert (result["status"], result["reason"]) == ("error", "invalid_variant_position")
    assert "GRCh37 or GRCh38" in result["rationale"]
    assert repr(declared) in result["rationale"]
    assert result["error"] == result["rationale"]
    assert result["evidence_record"] is None


def test_sdk_discovers_default_regional_assessor():
    """Run the generated Python wrapper with the public default calibration."""
    from tooluniverse.tools import ACMG_assess_regional_missense_constraint

    arguments = _arguments()
    del arguments["calibration"]
    del arguments["hotspot_or_critical_domain_evidence"]
    result = ACMG_assess_regional_missense_constraint(**arguments)
    assert (
        result["status"],
        result["calibration"],
        result["criterion"],
        result["strength"],
    ) == (
        "met",
        V3,
        "PP2",
        MODERATE,
    )
