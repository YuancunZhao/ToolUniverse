"""Batch 1 numeric CSpec frequency rules and the legacy frequency conflict warning.

Everything here is synthetic. The rule texts imitate the shape of public CSpec
frequency rules, the observations imitate stored gnomAD receipts, and the
calculator requests use a placeholder gene and variant. No case data.
"""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import stat

import pytest
from helpers.acmg_sources import (
    bind_test_request,
    source_record,
    isolated_receipts as isolated_receipts,
)

from tooluniverse import clinical_calculators_tool as clinical
from tooluniverse.clinical_calculators_tool import ClinicalCalculatorTool
from tooluniverse.frequency_evidence import (
    describe_frequency_rule,
    evaluate_frequency_rule,
    load_frequency_observation,
    parse_frequency_rule,
    store_frequency_observation,
)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("isolated_receipts")]

ALL_CRITERIA = [
    "PVS1", "PS1", "PS2", "PS3", "PS4", "PM1", "PM2", "PM3", "PM4", "PM5", "PM6",
    "PP1", "PP2", "PP3", "PP4", "PP5", "BA1", "BS1", "BS2", "BS3", "BS4", "BP1",
    "BP2", "BP3", "BP4", "BP5", "BP6", "BP7",
]  # fmt: skip


def rule(expression):
    """Build a synthetic, fully bound threshold rule."""
    return parse_frequency_rule("PM2", "Supporting", expression, "synthetic:frequency")


def observation(**changes):
    """A synthetic gnomAD v4.1 joint observation at exactly 1/100,000."""
    result = {
        "dataset": "gnomad_r4",
        "dataset_release": "4.1",
        "reference_genome": "GRCh38",
        "callset": "joint",
        "ac": 1,
        "an": 100_000,
        "af": 0.00001,
    }
    result.update(changes)
    return result


def faf_observation(popmax, **changes):
    """A synthetic gnomAD v4.1 joint observation carrying a population-max FAF95."""
    result = observation(
        faf95={"popmax": popmax, "popmax_population": "nfe"},
        faf99={"popmax": popmax, "popmax_population": "nfe"},
    )
    result.update(changes)
    return result


# --------------------------------------------------------------------------- #
# Exact spellings and exact boundaries
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "literal", ["1e-5", "0.00001", ".00001", "0.001%", "1/100,000", "1 out of 100,000"]
)
def test_equivalent_frequency_spellings_at_exact_boundary(literal):
    """All supported spellings preserve both the bound and its strictness."""
    for sign, expected in [
        ("<", "not_met"),
        ("≤", "met"),
        (">", "not_met"),
        ("≥", "met"),
    ]:
        result = rule(f"gnomAD v4.1 joint AF {sign} {literal}")
        assert result["resolution_status"] == "resolved"
        assert result["threshold"] == 0.00001
        assert result["threshold_exact"] == "1/100000"
        assert evaluate_frequency_rule(result, observation())["status"] == expected


@pytest.mark.parametrize(
    "literal", ["1 in 100,000", "0.0000100", "1.0e-5", "10e-6", "1e-5 (0.001%)"]
)
def test_further_equivalent_spellings_agree_with_the_exact_ratio(literal):
    """`1 in N`, padded, exponent-shifted and annotated displays read the same."""
    result = rule(f"gnomAD v4.1 joint AF <= {literal}")
    assert result["resolution_status"] == "resolved"
    assert result["threshold_exact"] == "1/100000"
    assert evaluate_frequency_rule(result, observation())["status"] == "met"
    assert evaluate_frequency_rule(result, observation(ac=2, af=2e-5))["status"] == (
        "not_met"
    )


def test_exact_fraction_comparison_survives_receipt_serialization():
    """One third is neither rounded down before comparison nor serialized as a Fraction."""
    result = json.loads(json.dumps(rule("gnomAD v4.1 joint AF < 1/3")))
    assert (
        evaluate_frequency_rule(result, observation(ac=1, an=3, af=1 / 3))["status"]
        == "not_met"
    )
    result["comparator"] = "<="
    assert (
        evaluate_frequency_rule(result, observation(ac=1, an=3, af=1 / 3))["status"]
        == "met"
    )


def test_counts_are_compared_as_the_exact_ratio_not_the_reported_float():
    """A ratio the double cannot hold is still judged on its true value at the bound."""
    # The nearest double to 1/3 is smaller than 1/3, so the reported AF would
    # pass a float comparison against this printed bound. The true ratio does not.
    third = observation(ac=1, an=3, af=1 / 3)
    assert third["af"] == 0.3333333333333333
    result = rule("gnomAD v4.1 joint AF <= 0.3333333333333333")
    assert evaluate_frequency_rule(result, third)["status"] == "not_met"


def test_closed_range_and_equivalent_percentage_annotation():
    """Two ordered AND bounds and redundant equal displays are recognized."""
    result = rule("joint AF ≥ 1e-6 and ≤ 1 out of 100,000 (0.001%) in gnomAD v4.1")
    assert result["resolution_status"] == "resolved"
    assert result["upper_threshold_exact"] == "1/100000"
    assert evaluate_frequency_rule(result, observation())["status"] == "met"
    assert (
        evaluate_frequency_rule(result, observation(ac=0, af=0))["status"] == "not_met"
    )


@pytest.mark.parametrize(
    "ac, an, expected",
    [
        (0, 100_000, "not_met"),
        (1, 1_000_000, "met"),
        (9, 1_000_000, "met"),
        (1, 100_000, "not_met"),
    ],
)
def test_range_bounds_are_inclusive_only_where_the_comparator_says(ac, an, expected):
    """Each end of [1e-6, 1e-5) follows its own comparator at the exact bound."""
    result = rule("gnomAD v4.1 joint AF >= 1e-6 and < 1e-5")
    assert (
        evaluate_frequency_rule(result, observation(ac=ac, an=an, af=ac / an))["status"]
        == expected
    )


# --------------------------------------------------------------------------- #
# Legitimate wording that carries no qualification
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "expression",
    [
        "AF < 0.00001, gnomAD v4.1 joint",
        "AF < 0.00001; gnomAD v4.1 joint",
        "gnomAD v4.1 joint: AF < 0.00001",
        "AF < 0.00001 (gnomAD v4.1 joint)",
        "[gnomAD v4.1 joint] AF < 0.00001",
        "AF < 0.00001 in gnomAD v4.1 joint.",
        "AF < 0.00001 in gnomAD v4.1 joint exomes and genomes",
        "AF < 0.00001 in gnomAD v4.1 joint exomes/genomes",
        "AF < 0.00001 in gnomAD v4.1 exomes/genomes (joint)",
        "AF < 0.00001 in gnomAD v4.1 exomes and genomes joint.",
    ],
)
def test_separators_and_joint_wording_do_not_hide_a_simple_rule(expression):
    """Punctuation and the joint exome/genome wording name the same joint rule."""
    result = rule(expression)
    assert result["resolution_status"] == "resolved"
    assert result["callset"] == "joint"
    assert result["allowed_datasets"] == ["gnomad_r4"]
    assert result["allowed_releases"] == ["4.1"]
    assert evaluate_frequency_rule(result, observation(ac=0, af=0.0))["status"] == "met"


@pytest.mark.parametrize(
    "expression, callset",
    [
        ("Joint Grpmax FAF95 <= 0.0001 in gnomAD v4.1 joint", "joint"),
        ("AF < 0.00001 in gnomAD v4.1 exome (exomes)", "exome"),
    ],
)
def test_repeating_the_same_binding_word_is_only_repetition(expression, callset):
    """Naming one callset twice does not make the rule ambiguous."""
    result = rule(expression)
    assert result["resolution_status"] == "resolved"
    assert result["callset"] == callset


@pytest.mark.parametrize(
    "expression",
    [
        "Minor allele frequency < 0.001 in gnomAD v4.1 joint",
        "Minor allele frequency (MAF) < 0.001 in gnomAD v4.1 joint",
        "Allele frequency (AF) < 0.001 in gnomAD v4.1 joint",
        "gnomAD v4.1 joint global AF < 0.001",
        "gnomAD v4.1 joint AF (global) < 0.001",
    ],
)
def test_pooled_frequency_names_the_base_parser_accepted_still_resolve(expression):
    """Pooled allele frequency keeps its names; none of them widens to popmax."""
    result = rule(expression)
    assert result["resolution_status"] == "resolved"
    assert result["measure"] == "af" and result["metric_scope"] == "overall"
    assert evaluate_frequency_rule(result, observation())["status"] == "met"


def test_full_width_comparators_and_percent_read_like_ascii():
    """＜, ＞ and ％ are the same symbols as <, > and %."""
    tight = rule("gnomAD v4.1 joint AF＜1e-5％")
    wide = rule("gnomAD v4.1 joint AF ＞ 0.00001 ％")
    assert tight["comparator"] == "<" and tight["threshold"] == 1e-7
    assert wide["comparator"] == ">" and wide["threshold_exact"] == "1/10000000"
    assert evaluate_frequency_rule(tight, observation(ac=0, af=0.0))["status"] == "met"
    assert (
        evaluate_frequency_rule(wide, observation(ac=0, af=0.0))["status"] == "not_met"
    )


# --------------------------------------------------------------------------- #
# Refusals: a partial match can never run an unsupported public rule
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "expression",
    [
        "gnomAD v4.1 joint AF < 1e",
        "gnomAD v4.1 joint AF < 1e-5junk",
        "gnomAD v4.1 joint AF < 1e-999999",
        "gnomAD v4.1 joint AF < 1/0",
        "gnomAD v4.1 joint AF < 1/100,00",
        "gnomAD v4.1 joint AF < 1.2",
        "gnomAD v4.1 joint AF < 1.0.1",
        "gnomAD v4.1 joint AF < -0.001",
        "gnomAD v4.1 joint AF < 0.00001 (0.01%)",
        "gnomAD v4.1 joint AF < 1e-5 and coverage ≥ 30x",
        "gnomAD v4.1 joint AF < 1e-5 only if site AN is above 2,000",
        "gnomAD v4.1 joint AF < 1e-5, except specified variants",
        "gnomAD v4.1 joint AF < 1e-5, except documented founder variants in cohort X",
        "gnomAD v4.1 joint AF ≥ 1e-6 or ≤ 1e-5",
        "gnomAD v4.1 joint AF ≥ 1e-5 and < 1e-5",
        "gnomAD v4.1 joint AF < 1e-3 and <= 1e-2",
        "gnomAD v4.1 joint AF ≥ 1e-5 and ≤ 1e-4 and < 1e-3",
        "gnomAD v4.1 exome joint AF < 1e-5",
        "gnomAD v4.1 joint overall FAF95 < 1e-5",
        "gnomAD v4.1 joint grpmax AF < 1e-5",
        "gnomAD v4.1 joint AF < 1e-5 ancestry nfe",
        "gnomAD v4.1 joint AF in gnomAD v4.1",
        "AF < 1e-5 in gnomAD v4.1 joint and gnomAD v3 genomes",
        "AF < 1e-5 in gnomAD v4.1 joint exomes",
        "FAF95 < 1e-5 grpmax popmax in gnomAD v4.1 joint",
        "FAF95 < 1e-5 in gnomAD v4.1 joint ancestry nfe ancestry afr",
        "FAF95 < 1e-5 and AF < 1e-4 in gnomAD v4.1 joint",
        "0.001 ≤ AF ≤ 0.01 in gnomAD v4.1 joint",
        "gnomAD v4.1 exomes and genomes AF < 1e-5",
        "gnomAD v4.1 exome/genome AF < 1e-5",
        "gnomAD v4.1 jointly exomes and genomes AF < 1e-5",
        "AF < 1e-5 (non-founder) in gnomAD v4.1 joint",
        "AF < 1e-5 (FAF95) in gnomAD v4.1 joint",
        "AF < 2 in gnomAD v4.1 joint",
        "AF < 1 in 10,000 and 100,000 in gnomAD v4.1 joint",
        "AF < 1 in 1000 Genomes",
        "MAF < 0.001 in gnomAD v4.1 joint",
        "Minor allele frequency < 0.001 in gnomAD v4.1 joint ancestry nfe",
        "gnomAD v4.1 joint global popmax AF < 0.001",
        "gnomAD v4.1 joint global FAF95 < 0.001",
        "gnomAD v4.1 joint maximum AF < 0.001",
        "AF < 0.00001 ≦ 0.001 in gnomAD v4.1 joint",
        "AF < 0.00001 in gnomAD v4.1 joint‑",
        "AF < 0.00001 in gnomAD v4.1 joint; For other populations, review",
    ],
)
def test_unsupported_or_malformed_rules_remain_unresolved(expression):
    """A partial match can never run an unsupported public rule."""
    result = rule(expression)
    assert result["resolution_status"] == "unresolved"
    assert evaluate_frequency_rule(result, observation())["status"] == "unresolved"


@pytest.mark.parametrize(
    "expression",
    [
        "gnomAD v4.1 joint AF",
        "gnomAD v4.1 joint AF < 1e-5 and coverage",
        "AF < 1e-5 in gnomAD v4.1 joint " + "and coverage " * 200,
    ],
)
def test_unresolved_rule_keeps_every_field_a_parsed_rule_has(expression):
    """A consumer reads the same keys whether or not the grammar resolved."""
    parsed = rule("gnomAD v4.1 joint AF <= 1e-5")
    result = rule(expression)
    assert result["resolution_status"] == "unresolved"
    assert set(result) == set(parsed)
    assert result["threshold"] is None and result["comparator"] is None
    assert result["measure"] is None and result["callset"] is None
    assert result["allowed_datasets"] == [] and result["allowed_releases"] == []
    assert json.loads(json.dumps(result)) == result


def test_invalid_observed_frequency_cannot_pass():
    """Malformed metrics and conflicting AF versus counts supply no evidence."""
    result = rule("gnomAD v4.1 joint AF < 1e-5")
    for invalid in (observation(af=False), observation(af=1e-10), observation(ac=-1)):
        assert evaluate_frequency_rule(result, invalid)["status"] != "met"


def test_previously_parsed_numeric_rules_can_still_be_evaluated():
    """Older stored number-only rules keep their comparison behavior."""
    original = rule("gnomAD v4.1 joint AF <= 0.00001")
    old = deepcopy(original)
    del old["threshold_exact"]
    assert evaluate_frequency_rule(old, observation())["status"] == "met"


def test_outward_numeric_fields_keep_their_legacy_type_and_value():
    """threshold and upper_threshold stay floats; only exact twins are added."""
    result = rule("Joint Grpmax FAF95 >= 0.000043 and <= 0.00056 in gnomAD v4.1")
    assert type(result["threshold"]) is float and result["threshold"] == 0.000043
    assert (
        type(result["upper_threshold"]) is float
        and result["upper_threshold"] == 0.00056
    )
    assert result["comparator"] == ">=" and result["upper_comparator"] == "<="
    single = rule("Joint Grpmax FAF95 > 0.00056 in gnomAD v4.1")
    assert single["upper_threshold"] is None and single["upper_comparator"] is None


# --------------------------------------------------------------------------- #
# Historical fixtures: founder, ranged and strict checks must not move
# --------------------------------------------------------------------------- #
HISTORICAL = [
    # (criterion, strength, text, popmax, expected)
    ("BA1", "StandAlone", "Joint Grpmax FAF95 > 0.00056 in gnomAD v4.1", 0.00056, "not_met"),
    ("BA1", "StandAlone", "Joint Grpmax FAF95 > 0.00056 in gnomAD v4.1", 0.00057, "met"),
    (
        "BS1",
        "Strong",
        "Joint Grpmax FAF95 >= 0.000043 and <= 0.00056 in gnomAD v4.1",
        0.000043,
        "met",
    ),
    (
        "BS1",
        "Strong",
        "Joint Grpmax FAF95 >= 0.000043 and <= 0.00056 in gnomAD v4.1",
        0.00056,
        "met",
    ),
    (
        "BS1",
        "Strong",
        "Joint Grpmax FAF95 >= 0.000043 and <= 0.00056 in gnomAD v4.1",
        0.000042,
        "not_met",
    ),
    (
        "BS1",
        "Strong",
        "Joint Grpmax FAF95 >= 0.000043 and <= 0.00056 in gnomAD v4.1",
        0.00057,
        "not_met",
    ),
    ("PM2", "Supporting", "Joint Grpmax FAF95 < 0.00001 in gnomAD v4.1", 0.00001, "not_met"),
    ("PM2", "Supporting", "Joint Grpmax FAF95 <= 0.0001 in gnomAD v4.1", 0.00005, "met"),
    ("PM2", "Supporting", "Joint Grpmax FAF95 <= 0.0001 in gnomAD v4.1", 0.0002, "not_met"),
]  # fmt: skip


@pytest.mark.parametrize("criterion, strength, text, popmax, expected", HISTORICAL)
def test_historical_strict_and_ranged_rules_evaluate_as_before(
    criterion, strength, text, popmax, expected
):
    """The PTEN-style BA1/BS1 bounds and the joint Grpmax PM2 rule keep their verdicts."""
    parsed = parse_frequency_rule(criterion, strength, text, "synthetic:historical")
    assert parsed["resolution_status"] == "resolved"
    assert parsed["measure"] == "faf95" and parsed["callset"] == "joint"
    outcome = evaluate_frequency_rule(parsed, faf_observation(popmax))
    assert outcome["status"] == expected
    assert (
        outcome["observed_value"] == popmax
        and outcome["threshold"] == parsed["threshold"]
    )


def test_historical_range_stays_inclusive_at_both_exact_bounds():
    """Equal bounds on a closed range admit exactly one value."""
    parsed = parse_frequency_rule(
        "BS1",
        "Strong",
        "Joint Grpmax FAF95 >= 0.0001 and <= 0.0001 in gnomAD v4.1",
        "s",
    )
    assert evaluate_frequency_rule(parsed, faf_observation(0.0001))["status"] == "met"
    for popmax in (0.00009999, 0.00010001):
        assert evaluate_frequency_rule(parsed, faf_observation(popmax))["status"] == (
            "not_met"
        )


def test_historical_percentage_ancestry_and_single_layer_fixtures():
    """Percent normalization, ancestry binding and the exome-only refusal hold."""
    percent = parse_frequency_rule(
        "BS1", "Strong", "FAF99 < 0.05% in gnomAD v2.1 genomes", "synthetic:percentage"
    )
    assert percent["threshold"] == 0.0005 and percent["threshold_exact"] == "1/2000"
    assert percent["measure"] == "faf99" and percent["callset"] == "genome"
    assert percent["allowed_datasets"] == ["gnomad_r2_1"]
    assert percent["reference_genome"] == "GRCh37"

    ancestry = parse_frequency_rule(
        "PM2",
        "Supporting",
        "Joint Grpmax FAF95 < 0.0001 in gnomAD v4.1 ancestry nfe",
        "synthetic:ancestry",
    )
    assert ancestry["ancestry"] == "nfe"
    assert (
        evaluate_frequency_rule(ancestry, faf_observation(0.00005))["status"] == "met"
    )
    other = faf_observation(
        0.00005, faf95={"popmax": 0.00005, "popmax_population": "afr"}
    )
    assert (
        evaluate_frequency_rule(ancestry, other)["reason"]
        == "required_ancestry_missing"
    )

    single_layer = parse_frequency_rule(
        "PM2", "Supporting", "Joint Grpmax FAF95 <= 0.0001 in gnomAD v4.1", "synthetic"
    )
    exome_only = faf_observation(0.00005, callset="exome")
    assert evaluate_frequency_rule(single_layer, exome_only)["reason"] == (
        "required_callset_missing"
    )


FOUNDER_TEXT = (
    "Joint Grpmax FAF95 <= 0.0001 in gnomAD v4.1, except documented founder variants"
)


@pytest.mark.parametrize(
    "founder, status, reason",
    [
        (True, "not_met", "founder_variant_excluded"),
        (None, "unresolved", "founder_status_unknown"),
    ],
)
def test_founder_fixture_excludes_or_pauses_on_the_explicit_flag(
    founder, status, reason
):
    """The stored founder flag alone decides; an unknown founder status pauses."""
    parsed = parse_frequency_rule("PM2", "Supporting", FOUNDER_TEXT, "synthetic:GN115")
    assert parsed["resolution_status"] == "resolved"
    assert parsed["exception"] == "documented founder variants"
    outcome = evaluate_frequency_rule(parsed, faf_observation(0.01, founder=founder))
    assert outcome["status"] == status
    assert outcome["reason"] == reason and outcome["exception"] == parsed["exception"]


def test_founder_fixture_evaluates_ordinarily_once_founder_is_denied():
    """founder=False hands the rule back to its numeric comparison."""
    parsed = parse_frequency_rule("PM2", "Supporting", FOUNDER_TEXT, "synthetic:GN115")
    assert (
        evaluate_frequency_rule(parsed, faf_observation(0.00005, founder=False))[
            "status"
        ]
        == "met"
    )
    assert (
        evaluate_frequency_rule(parsed, faf_observation(0.0002, founder=False))[
            "status"
        ]
        == "not_met"
    )


@pytest.mark.parametrize(
    "expression, exception",
    [
        (
            "AF < 0.00001 in gnomAD v4.1 joint, except founder variants",
            "founder variants",
        ),
        (
            "AF < 0.00001 in gnomAD v4.1 joint; except for founder variant",
            "founder variant",
        ),
        (
            "AF < 0.00001 in gnomAD v4.1 joint except documented founder variants.",
            "documented founder variants",
        ),
        (
            "AF < 0.00001 in gnomAD v4.1 joint except FOUNDER VARIANTS",
            "founder variants",
        ),
    ],
)
def test_explicit_founder_wording_variants_bind_the_same_condition(
    expression, exception
):
    """Only wording that names founder variants is read as the founder exception."""
    parsed = rule(expression)
    assert (
        parsed["resolution_status"] == "resolved" and parsed["exception"] == exception
    )
    assert (
        evaluate_frequency_rule(parsed, observation(founder=True))["status"]
        == "not_met"
    )
    assert evaluate_frequency_rule(parsed, observation())["status"] == "unresolved"


@pytest.mark.parametrize(
    "expression",
    [
        "AF < 0.00001 in gnomAD v4.1 joint, except the founder variants",
        "AF < 0.00001 in gnomAD v4.1 joint, except founder variants in Finland",
        "AF < 0.00001 in gnomAD v4.1 joint (except founder variants)",
        "AF < 0.00001 in gnomAD v4.1 joint and except founder variants",
        "AF < 0.00001 in gnomAD v4.1 joint excepting founder variants",
        "except founder variants AF < 0.00001 in gnomAD v4.1 joint",
        "AF < 0.00001 in gnomAD v4.1 joint, except for population specificity",
        "AF < 0.00001 in gnomAD v4.1 joint non-founder",
        "AF < 0.00001 in gnomAD v4.1 joint for European populations",
    ],
)
def test_other_exceptions_and_population_wording_are_refused(expression):
    """A condition the evaluator cannot decide leaves the rule unresolved."""
    parsed = rule(expression)
    assert parsed["resolution_status"] == "unresolved"
    assert evaluate_frequency_rule(parsed, observation(founder=False))["status"] == (
        "unresolved"
    )


def test_published_rule_text_is_returned_untouched():
    """The published string is reported verbatim, Unicode and all."""
    text = "Joint Grpmax FAF95 ≤ 0.0001 (0.01%) in gnomAD v4.1 joint, except documented founder variants"
    material = {
        "text": text,
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }
    before = deepcopy(material)
    parsed = parse_frequency_rule(
        "PM2", "Supporting", material["text"], "synthetic:page"
    )
    assert material == before
    assert parsed["text"] == text
    assert parsed["source_location"] == "synthetic:page"
    assert parsed["resolution_status"] == "resolved"


# --------------------------------------------------------------------------- #
# Observation store: whole files, stable ids, historical files untouched
# --------------------------------------------------------------------------- #
def use_store(tmp_path, monkeypatch):
    """Point the observation store at an empty directory."""
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))


def test_stored_observation_lands_whole_with_no_temporary_file(tmp_path, monkeypatch):
    """Only the final file exists, in the bytes and mode the old writer produced."""
    use_store(tmp_path, monkeypatch)
    reference = tmp_path / "reference.json"
    reference.write_text("{}", encoding="utf-8")

    observation_id = store_frequency_observation(observation())

    path = tmp_path / f"{observation_id}.json"
    assert [item.name for item in sorted(tmp_path.iterdir())] == [
        path.name,
        "reference.json",
    ]
    expected = dict(observation(), observation_id=observation_id)
    assert path.read_text(encoding="utf-8") == json.dumps(expected, sort_keys=True)
    assert stat.S_IMODE(path.stat().st_mode) == stat.S_IMODE(reference.stat().st_mode)
    assert load_frequency_observation(observation_id) == expected


def test_restoring_neither_rewrites_nor_rehashes_a_stored_observation(
    tmp_path, monkeypatch
):
    """An observation already on disk keeps its id, bytes and modification time."""
    use_store(tmp_path, monkeypatch)
    observation_id = store_frequency_observation(observation())
    path = tmp_path / f"{observation_id}.json"
    os.utime(path, (1_000_000_000, 1_000_000_000))

    assert store_frequency_observation(observation()) == observation_id

    assert path.stat().st_mtime == 1_000_000_000
    assert [item.name for item in tmp_path.iterdir()] == [path.name]


def test_observation_written_before_the_atomic_writer_still_loads(
    tmp_path, monkeypatch
):
    """A file the previous non-atomic writer produced keeps its id and validates."""
    use_store(tmp_path, monkeypatch)
    payload = observation()
    # Reproduce the historical id and bytes independently of the module.
    content = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    legacy_id = "gnomad_" + hashlib.sha256(content.encode("utf-8")).hexdigest()
    path = tmp_path / f"{legacy_id}.json"
    path.write_text(json.dumps(dict(payload, observation_id=legacy_id), sort_keys=True))
    os.utime(path, (1_000_000_000, 1_000_000_000))

    assert load_frequency_observation(legacy_id) == dict(
        payload, observation_id=legacy_id
    )
    assert store_frequency_observation(payload) == legacy_id
    assert path.stat().st_mtime == 1_000_000_000


def test_observation_becomes_visible_only_through_the_final_rename(
    tmp_path, monkeypatch
):
    """The final name is created by one rename of a complete sibling file."""
    use_store(tmp_path, monkeypatch)
    renames = []
    real_replace = os.replace

    def replace(source, destination):
        renames.append(
            (
                Path(source).read_text(encoding="utf-8"),
                Path(destination).name,
                Path(destination).exists(),
            )
        )
        return real_replace(source, destination)

    monkeypatch.setattr("tooluniverse.frequency_evidence.os.replace", replace)

    observation_id = store_frequency_observation(observation())

    assert len(renames) == 1
    text, name, existed_before = renames[0]
    assert name == f"{observation_id}.json" and existed_before is False
    assert json.loads(text) == dict(observation(), observation_id=observation_id)
    assert load_frequency_observation(observation_id)["af"] == 0.00001


def test_failed_store_leaves_no_partial_or_temporary_file(tmp_path, monkeypatch):
    """An interrupted write cannot be read as an observation later."""

    def fail(_handle):
        raise OSError("synthetic disk failure")

    use_store(tmp_path, monkeypatch)
    monkeypatch.setattr("tooluniverse.frequency_evidence.os.fsync", fail)

    with pytest.raises(OSError, match="synthetic disk failure"):
        store_frequency_observation(observation())
    assert list(tmp_path.iterdir()) == []


def test_concurrent_stores_of_one_observation_leave_one_whole_file(
    tmp_path, monkeypatch
):
    """Racing writers of the same content land one valid file and no leftovers."""
    use_store(tmp_path, monkeypatch)
    payload = observation()

    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(lambda _: store_frequency_observation(payload), range(16)))

    assert set(ids) == {ids[0]}
    assert [item.name for item in tmp_path.iterdir()] == [f"{ids[0]}.json"]
    assert load_frequency_observation(ids[0]) == dict(payload, observation_id=ids[0])


# --------------------------------------------------------------------------- #
# Legacy frequency-criteria conflict warning (generic, CSpec, summary, recalc)
# --------------------------------------------------------------------------- #
def ev(criterion, status="not_assessed", **changes):
    """Build one synthetic evidence record."""
    record = {
        "criterion": criterion,
        "status": status,
        "strength": None,
        "rationale": "",
        "source_refs": [],
        "rule_refs": [],
        "evidence_ids": [],
    }
    record.update(changes)
    return record


def met(criterion, strength):
    """Build one synthetic met evidence record."""
    return ev(
        criterion,
        "met",
        strength=strength,
        rationale=f"{criterion} is met at {strength} strength",
        source_refs=["PMID:1"],
        rule_refs=["SVI-PM2-v1"],
        evidence_ids=[f"fact-{criterion}"],
    )


def build_evidence(*met_items):
    """Build one record per criterion, with the given ones met."""
    records = {criterion: ev(criterion) for criterion in ALL_CRITERIA}
    for item in met_items:
        records[item["criterion"]] = item
    return list(records.values())


def args(evidence, **rule_context):
    """Build a bound synthetic generic request."""
    payload = {
        # Placeholder identity: these tests prove the interface contract only.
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
            **rule_context,
        },
        "evidence": evidence,
        "blocking_issues": [],
    }
    bind_test_request(payload)
    return payload


def calculate(payload, calculator="acmg_classification"):
    """Run a payload through the clinical calculator dispatch."""
    return ClinicalCalculatorTool(
        {"name": f"ACMG_{calculator}", "fields": {"calculator": calculator}}
    ).run(payload)


def conflicts(result):
    """Return the affected criteria of every conflict warning in a result."""
    return [
        warning["affected_criteria"]
        for warning in (result.get("warnings") or [])
        if warning["code"] == "frequency_criteria_conflict"
    ]


@pytest.mark.parametrize("response_mode", ["full", "summary"])
@pytest.mark.parametrize(
    "benign_code, strength, expected_status",
    [
        ("BS1", "Strong", "computed"),
        ("BA1", "StandAlone", "needs_review"),
    ],
)
def test_legacy_frequency_conflict_is_reported_without_changing_classification(
    response_mode, benign_code, strength, expected_status
):
    """Classifications keep legacy arithmetic and pre-existing BA1 blocks."""
    payload = args(build_evidence(met("PM2", "Supporting"), met(benign_code, strength)))
    payload["rule_context"]["response_mode"] = response_mode
    result = calculate(payload)["data"]
    assert result["classification_status"] == expected_status
    assert conflicts(result) == [["PM2", benign_code]]
    if benign_code == "BS1":
        assert result["total_score"] == -3
    else:
        assert result["classification"] is None
        assert any(
            reason["reason"] == "ba1_pathogenic_conflict"
            for reason in result["review_reasons"]
        )


def test_conflict_warning_is_structured_and_leaves_the_request_unmodified():
    """The warning follows the documented {code, severity, message, affected_criteria} shape."""
    payload = args(
        build_evidence(
            met("PM2", "Supporting"), met("BS1", "Strong"), met("BA1", "StandAlone")
        )
    )
    before = deepcopy(payload)

    result = calculate(payload)["data"]

    (warning,) = result["warnings"]
    assert set(warning) == {"code", "severity", "message", "affected_criteria"}
    assert warning["code"] == "frequency_criteria_conflict"
    assert warning["severity"] == "informational"
    assert warning["affected_criteria"] == ["PM2", "BA1", "BS1"]
    assert "PM2" in warning["message"] and "BS1" in warning["message"]
    assert payload == before


@pytest.mark.parametrize(
    "met_items",
    [
        [met("PM2", "Supporting")],
        [met("BS1", "Strong")],
        [met("BA1", "StandAlone")],
        [met("BS1", "Strong"), met("BA1", "StandAlone")],
    ],
)
def test_no_conflict_warning_without_both_a_rare_and_a_common_criterion(met_items):
    """PM2 alone, a high-frequency code alone, or neither raises no warning."""
    result = calculate(args(build_evidence(*met_items)))["data"]
    assert "warnings" not in result


@pytest.mark.parametrize("response_mode", ["full", "summary"])
@pytest.mark.parametrize(
    "executed",
    [
        {
            "classification_status": "computed",
            "classification": "Benign",
            "combination_matches": [{"classification": "Benign"}],
        },
        {
            "classification_status": "needs_review",
            "classification": None,
            "review_reasons": [{"reason": "frequency_observation_mismatch"}],
        },
    ],
)
def test_cspec_result_is_returned_unchanged_apart_from_the_conflict_warning(
    monkeypatch, response_mode, executed
):
    """The CSpec combination path keeps its own verdict and gains only the warning."""
    receipt = {
        "response": {
            "resolution_status": "resolved",
            "spec_id": "GN003",
            "version": "3.2",
        }
    }
    monkeypatch.setattr(
        clinical,
        "_load_acmg_resolution_snapshot",
        lambda resolution_id, receipt_in: (receipt, None),
    )
    monkeypatch.setattr(
        clinical, "scene_binding_diagnostic", lambda snapshot, context: None
    )
    monkeypatch.setattr(
        clinical, "execute_resolution_snapshot", lambda *items: dict(executed)
    )
    evidence = build_evidence(met("PM2", "Supporting"), met("BS1", "Strong"))
    for record in evidence:
        source_record(record)
    payload = args(
        evidence,
        cspec_lookup_status="released_spec_found",
        specification={
            "id": "GN003",
            "version": "3.2",
            "source_url": "https://cspec.example/GN003",
            "vcep": "Synthetic public VCEP",
        },
        combination_method="cspec_combination_v1",
        resolution_id="cspec_synthetic",
        response_mode=response_mode,
    )

    result = calculate(payload)["data"]

    assert conflicts(result) == [["PM2", "BS1"]]
    assert result["classification_status"] == executed["classification_status"]
    assert result["classification"] == executed["classification"]
    assert "total_score" not in result
    if response_mode == "full":
        expected = dict(
            executed,
            variant_context=payload["variant_context"],
            rule_context=payload["rule_context"],
            evidence=payload["evidence"],
        )
        # reported_literature(_status) ride along on every path; they never
        # enter this comparison because they never enter the verdict.
        literature_keys = {"reported_literature", "reported_literature_status"}
        assert {
            key: value
            for key, value in result.items()
            if key not in literature_keys | {"warnings"}
        } == expected
        assert set(result) - set(expected) == literature_keys | {"warnings"}
        assert result["reported_literature_status"] == "derived_from_evidence"


@pytest.mark.parametrize("response_mode", ["full", "summary"])
def test_recalculation_reports_the_conflict_on_before_and_after(response_mode):
    """The recalculation diff carries the warning on each of its two outcomes."""
    payload = args(
        build_evidence(met("PM2", "Supporting"), met("BS1", "Strong")),
        response_mode=response_mode,
    )
    downgraded = deepcopy(
        next(record for record in payload["evidence"] if record["criterion"] == "BS1")
    )
    downgraded["strength"] = "Moderate"

    result = calculate(
        {"original_request": payload, "replacements": [downgraded]},
        calculator="acmg_recalculate_classification",
    )

    assert result["status"] == "success"
    data = result["data"]
    assert set(data) == {
        "before",
        "after",
        "point_delta",
        "changes",
        "affected_contributions",
    }
    for outcome, score in ((data["before"], -3), (data["after"], -1)):
        assert outcome["total_score"] == score
        assert outcome["classification"] == "Likely Benign"
        assert conflicts(outcome) == [["PM2", "BS1"]]
    assert data["point_delta"] == 2


def test_recalculation_without_a_conflict_adds_no_warnings_key():
    """An ordinary revision keeps the before/after outcome shape exactly as before."""
    payload = args(build_evidence(met("PM2", "Supporting"), met("PS2", "Supporting")))
    result = calculate(
        {"original_request": payload, "replacements": []},
        calculator="acmg_recalculate_classification",
    )
    assert result["data"]["before"] == {
        "classification_status": "computed",
        "classification": "VUS",
        "total_score": 2,
    }
    assert result["data"]["after"] == result["data"]["before"]


def test_recalculation_does_not_add_a_top_level_warnings_key():
    """Warnings belong to the outcome they were computed with, not the diff."""
    payload = args(build_evidence(met("PM2", "Supporting"), met("BA1", "StandAlone")))
    result = calculate(
        {"original_request": payload, "replacements": []},
        calculator="acmg_recalculate_classification",
    )
    for outcome in ("before", "after"):
        assert result["data"][outcome]["classification_status"] == "needs_review"
        assert conflicts(result["data"][outcome]) == [["PM2", "BA1"]]
    assert "warnings" not in result["data"]


@pytest.mark.parametrize(
    "prefix",
    [
        "based on the filtering allele frequency (FAF95)",
        "using FAF95",
        "as measured by FAF95",
    ],
)
def test_prose_measure_definition_is_one_binding(prefix):
    text = f"Allele frequency is **≥1e-4** {prefix} in gnomAD v4.1 joint popmax."
    parsed = parse_frequency_rule("BS1", "Strong", " ".join([text] * 20), "test")
    assert parsed["resolution_status"] == "resolved"
    assert parsed["measure"] == "faf95"
    assert parsed["threshold_exact"] == "1/10000"
    assert (
        evaluate_frequency_rule(parsed, faf_observation(popmax=0.0001))["status"]
        == "met"
    )
    for suffix in (
        " Unless otherwise specified.",
        " AF ≥0.003.",
        " Only for controls.",
    ):
        assert rule(text + suffix)["resolution_status"] == "unresolved"


@pytest.mark.parametrize(
    "suffix",
    [
        " Only if coverage ≥30x.",
        " If the FAF is ≥0.0002, this rule can be applied.",
        " Set confidence to 0.95 (95%).",
        " Except founder variants.",
        " Consider exomes and genomes separately.",
    ],
)
def test_long_narrative_cannot_hide_qualifiers(suffix):
    text = (
        "gnomAD is the preferred database for this calculation. "
        * 30
        + "Allele frequency is ≥0.001 based on filtering allele frequency (FAF99) "
        "in gnomAD in the subpopulation with the highest frequency."
    )

    def parse(t):
        return parse_frequency_rule("BA1", "StandAlone", t, "test")

    assert parse(text)["measure"] == "faf99"
    assert parse(text + suffix)["resolution_status"] == "unresolved"


# --------------------------------------------------------------------------- #
# Exact literal spellings the public rules share
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "literal, exact",
    [
        ("1:10,000", "1/10000"),
        ("3x10 -4", "3/10000"),
        ("5.0E-6", "1/200000"),
        ("1.11 x 10 -6", "111/100000000"),
        ("3×10⁻⁴", "3/10000"),
        ("8x10 -3", "1/125"),
    ],
)
def test_ratio_and_power_spellings_read_as_exact_values(literal, exact):
    """A colon ratio and a power of ten are exact values, not rounded ones."""
    result = rule(f"gnomAD v4.1 joint AF <= {literal}")
    assert result["resolution_status"] == "resolved"
    assert result["threshold_exact"] == exact
    assert evaluate_frequency_rule(result, observation(ac=0, af=0))["status"] == "met"


@pytest.mark.parametrize(
    "display", ["(>= 0.01% or 0.0001)", "(or 0.0001)", "(= 0.0001)", "(0.01%, 0.0001)"]
)
def test_every_display_beside_a_bound_must_say_the_same_value(display):
    """Several displays of one bound are read; each is checked against the others."""
    result = rule(f"gnomAD v4.1 joint FAF95 grpmax >= 1:10,000 {display}")
    assert result["resolution_status"] == "resolved"
    assert result["threshold_exact"] == "1/10000"


@pytest.mark.parametrize(
    "expression",
    [
        "gnomAD v4.1 joint AF >= 1:30,000 (>=0.0033%)",
        "gnomAD v4.1 joint AF < 3x10 -999999999",
        "gnomAD v4.1 joint AF < 3x10 -4junk",
        "gnomAD v4.1 joint AF >= 1:0",
        "gnomAD v4.1 joint AF >= 1: 10",
    ],
)
def test_disagreeing_or_unbounded_new_spellings_are_refused(expression):
    """A rounded second display, an absurd exponent or a broken ratio stays unresolved."""
    assert rule(expression)["resolution_status"] == "unresolved"


def test_a_label_colon_is_not_a_ratio():
    """The punctuation of "gnomAD v4.1 joint: AF" never opens a ratio."""
    result = rule("gnomAD v4.1 joint: AF < 1e-5")
    assert result["threshold_exact"] == "1/100000"


# --------------------------------------------------------------------------- #
# Descriptive grammar: what an unsupported rule states, and why it cannot run
# --------------------------------------------------------------------------- #
def describe(text, criterion="BA1"):
    return describe_frequency_rule(criterion, text)


def only(described):
    """The one threshold statement a description read."""
    (item,) = described["thresholds"]
    return item


def kinds(described):
    return sorted(item["kind"] for item in described["conditions"])


def codes(described):
    return set(described["reasons"])


DESCRIPTION_KEYS = {
    "descriptor_version",
    "criterion",
    "form",
    "blocker",
    "reasons",
    "thresholds",
    "absence",
    "conditions",
    "guidance",
    "named_for",
    "other_criterion_comparisons",
    "unparsed",
    "unread_comparisons",
    "text_fully_read",
    "binding_complete",
}


def test_description_always_has_the_same_keys_and_round_trips():
    """Every caller reads the same keys, whatever the rule says."""
    for text in (
        "gnomAD Grpmax FAF >= 1:10,000",
        "Frequent in population databases.",
        "",
        "The quick brown fox.",
    ):
        described = describe(text)
        assert set(described) == DESCRIPTION_KEYS
        assert json.loads(json.dumps(described)) == described
    assert describe("gnomAD Grpmax FAF >= 0.0001", "PM3") == dict(
        describe("gnomAD Grpmax FAF >= 0.0001", "PM3"),
        form="not_applicable",
        blocker="not_applicable",
        text_fully_read=True,
    )
    assert describe("gnomAD Grpmax FAF >= 0.0001", "PM3")["thresholds"] == []
    with pytest.raises(TypeError):
        describe(1234)


def test_a_description_is_deterministic_and_leaves_its_text_alone():
    """Nothing is random, stored or mutated."""
    text = "gnomAD popmax filtering allele frequency >0.0002 Use large population databases."
    before = dict(text=text)
    first = describe(text)
    assert describe(text) == first
    assert text == before["text"]


def test_a_single_threshold_is_reported_with_only_what_it_says():
    """A threshold without its confidence, release or callset is described, not bound."""
    described = describe(
        "gnomAD Grpmax FAF ≥ 1:20,000 (≥ 0.005% or 0.00005) Gene-specific"
    )
    assert described["form"] == "single_threshold"
    assert described["blocker"] == "binding_incomplete"
    assert described["text_fully_read"] is True
    item = only(described)
    assert (item["comparator"], item["threshold_exact"], item["threshold"]) == (
        ">=",
        "1/20000",
        5e-5,
    )
    assert (
        item["displays"] == ["0.005%", "0.00005"] and item["displays_disagree"] is False
    )
    assert item["measure"] == "faf" and item["confidence"] is None
    assert item["scope"] == "grpmax"
    assert item["datasets"] == [
        {"dataset": "gnomad", "releases": [], "unbounded": False, "example": False}
    ]
    assert item["callsets"] == []
    assert described["conditions"] == []
    assert codes(described) == {
        "measure_confidence_unspecified",
        "dataset_release_unspecified",
        "callset_unspecified",
    }
    assert described["binding_complete"] is False
    assert "resolution_status" not in described


def test_bindings_are_reported_as_written_never_filled_in():
    """Release, callset and confidence come from the page or stay empty."""
    stated = only(
        describe("Applicable to variants with a GrpMax FAF >= 0.003 in gnomAD v4.1.0.")
    )
    assert stated["datasets"][0]["releases"] == ["4.1.0"]
    assert stated["confidence"] is None and stated["callsets"] == []

    floating = only(
        describe("Any variant with Grpmax >0.006 in the most recent version of gnomAD.")
    )
    assert floating["datasets"] == [
        {"dataset": "gnomad", "releases": [], "unbounded": True, "example": False}
    ]
    assert "dataset_release_unbounded" in codes(
        describe("Any variant with Grpmax >0.006 in the most recent version of gnomAD.")
    )

    example = describe(
        "Use the current version of gnomAD (e.g. v.4.1.1 on GRCh38). AF < 0.0004 in gnomAD."
    )
    # The example version is guidance, not a release of the threshold's sentence.
    assert only(example)["datasets"][0]["releases"] == []
    assert "dataset_release_unspecified" in codes(example)
    assert example["guidance"]["datasets"] == [
        "gnomad (version unbounded; e.g. v4.1.1)"
    ]

    either = describe(
        "The minor allele frequency using the FAF of either exomes or genomes in gnomAD is >= 0.00002."
    )
    assert only(either)["callsets"] == ["exome", "genome"]
    assert "callset_alternatives" in codes(either)

    alternatives = describe(
        "Allele frequency is above 0.04% in gnomAD or other large population database."
    )
    assert [d["dataset"] for d in only(alternatives)["datasets"]] == [
        "gnomad",
        "population_database",
    ]
    assert {"dataset_alternatives", "dataset_unsupported"} <= codes(alternatives)

    moving = describe(
        "Met by Grpmax FAF >= 0.0006 in gnomAD v4.1.1 or the most up-to-date version of gnomAD."
    )
    assert [d["releases"] for d in only(moving)["datasets"]] == [["4.1.1"], []]
    assert "dataset_alternatives" in codes(moving)

    release_in_brackets = only(
        describe(
            "Use a FAF cutoff of >= 0.00016 GroupMax Filtering Allele Frequency in gnomAD (based on gnomAD v4 release)."
        )
    )
    assert release_in_brackets["datasets"][0]["releases"] == ["4"]
    assert release_in_brackets["scope"] == "grpmax"


def test_scope_and_measure_are_named_or_flagged_not_assumed():
    """A FAF at a population maximum and a pooled AF are what the evaluator binds;
    anything else is reported as stated and marked unsupported."""
    # The parser binds a scope-less FAF at its population maximum and a
    # scope-less AF as pooled; the description says the same and marks it implied.
    pooled = describe("Allele frequency >= 0.002 (0.2%)")
    assert (
        only(pooled)["measure"],
        only(pooled)["scope"],
        only(pooled)["scope_implied"],
    ) == ("af", "overall", True)
    assert "scope_unspecified" not in codes(pooled)

    written = describe("Allele frequency >= 0.002 (0.2%) overall.")
    assert (only(written)["scope"], only(written)["scope_implied"]) == (
        "overall",
        False,
    )

    highest = describe("Highest minor allele frequency >0.01 (>1%) in gnomAD.")
    assert only(highest)["measure"] == "af" and only(highest)["scopes"] == ["max"]
    assert "scope_unsupported" in codes(highest)

    continental = describe(
        "Minor allele frequency < 0.001 in any continental population in gnomAD."
    )
    assert only(continental)["scopes"] == ["continental_population"]
    assert "scope_unsupported" in codes(continental)

    bare = describe("GrpMax >0.0006 (0.06%) in gnomAD.")
    assert only(bare)["measure"] == "grpmax"
    assert {"measure_ambiguous", "measure_confidence_unspecified"} <= codes(bare)

    abbreviation = describe("gnomAD Popmax Filtering Allele Frequency (AF) >= 0.001.")
    assert only(abbreviation)["measure"] == "faf"
    assert "measure_alternatives" not in codes(abbreviation)

    both = describe(
        "The minor allele frequency using the filtering allele frequency of either exomes or genomes in gnomAD is >= 0.0002."
    )
    assert sorted(only(both)["measures"]) == ["af", "faf"]
    assert "measure_alternatives" in codes(both)

    plain_number = describe("Allele frequency >= 0.002 in gnomAD v4.1 joint.")
    assert only(plain_number)["measure"] == "af"


def test_no_threshold_is_chosen_for_the_caller():
    """Two bounds that are not one closed range are both reported."""
    conditioned = describe(
        "MAF of >=0.005 (0.5%) for autosomal recessive; MAF of >=0.001 (0.1%) for autosomal dominant."
    )
    assert conditioned["form"] == "multiple_thresholds"
    assert conditioned["blocker"] == "multiple_thresholds"
    assert [t["threshold_exact"] for t in conditioned["thresholds"]] == [
        "1/200",
        "1/1000",
    ]
    assert kinds(conditioned) == ["inheritance_condition", "inheritance_condition"]

    conflicting = describe(
        "Allele frequency is above 0.04% in gnomAD. Allele frequency is above 0.03% in gnomAD."
    )
    assert conflicting["form"] == "multiple_thresholds"
    assert "multiple_thresholds" in conflicting["reasons"]

    restated = describe("GnomAD FAF >= 0.05%. GnomAD FAF >= 0.05%.")
    assert len(restated["thresholds"]) == 1
    assert only(restated)["sentences"] == ["GnomAD FAF >= 0.05%"]
    echo = describe("GnomAD FAF >= 0.05%. In gnomAD: gnomAD FAF >= 0.05%.")
    assert len(echo["thresholds"]) == 1 and len(only(echo)["sentences"]) == 2

    closed = describe("gnomAD MAF >= 0.0005 but less than 0.001.")
    assert closed["form"] == "threshold_range"
    item = only(closed)
    assert (item["comparator"], item["upper_comparator"]) == (">=", "<")
    assert (item["threshold_exact"], item["upper_threshold_exact"]) == (
        "1/2000",
        "1/1000",
    )

    for wording in ("between 0.0274 and 0.00274", "of 0.00057 - 0.00569"):
        ranged = describe(f"Allele frequency {wording}")
        assert ranged["form"] == "threshold_range"
        assert (only(ranged)["comparator"], only(ranged)["upper_comparator"]) == (
            None,
            None,
        )
        assert "comparator_unspecified" in ranged["reasons"]
        assert only(ranged)["threshold"] < only(ranged)["upper_threshold"]

    bare = describe("0.001 (>0.1%)")
    assert bare["form"] == "single_threshold"
    assert only(bare)["comparator"] is None
    assert only(bare)["annotated_comparators"] == [">"]
    assert {
        "comparator_unspecified",
        "measure_unspecified",
        "dataset_unspecified",
    } <= codes(bare)

    cutoff = describe("MAF cutoff of 0.2%.")
    assert only(cutoff)["comparator"] is None


def test_displays_that_disagree_stop_the_rule():
    """A ratio and a rounded decimal are two values; neither is chosen."""
    disagreement = describe("gnomAD Grpmax FAF >= 1:30,000 (>=0.0033% or 0.000033)")
    assert disagreement["blocker"] == "threshold_ambiguous"
    assert only(disagreement)["displays_disagree"] is True
    assert "threshold_displays_disagree" in disagreement["reasons"]
    agreeing = describe("gnomAD Grpmax FAF >= 1:25,000 (0.004% or 0.00004)")
    assert only(agreeing)["displays_disagree"] is False


def test_another_criterion_s_threshold_is_not_this_rule_s():
    """A comparison under another criterion's name is reported beside."""
    text = (
        "The BA1 value was derived by raising the BS1 lower cutoff (> 0.0018) "
        "by one order of magnitude. Use gnomAD Grpmax FAF if available, cutoff of >0.018"
    )
    described = describe(text, "BA1")
    assert [t["threshold_exact"] for t in described["thresholds"]] == ["9/500"]
    assert described["other_criterion_comparisons"] == [
        {
            "comparator": ">",
            "threshold_exact": "9/5000",
            "upper_threshold_exact": None,
            "sentence": "The BA1 value was derived by raising the BS1 lower cutoff (> 0.0018) by one order of magnitude",
            "read": False,
        }
    ]
    assert "> 0.0018" in described["unread_comparisons"]

    labelled = describe("BS1: Minor allele frequency >= 0.0015 (0.15%).", "BS1")
    assert only(labelled)["threshold_exact"] == "3/2000"
    foreign_label = describe("BS1: Minor allele frequency >= 0.0015 (0.15%).", "PM2")
    assert foreign_label["form"] == "unrecognised"
    assert foreign_label["other_criterion_comparisons"] == [
        {
            "comparator": ">=",
            "threshold_exact": "3/2000",
            "upper_threshold_exact": None,
            "sentence": "BS1: Minor allele frequency >= 0.0015 (0.15%)",
            "read": True,
        }
    ]
    own_turn = describe("Use BS1 cut off of >= 0.0000156 FAF in gnomAD.", "BS1")
    assert only(own_turn)["threshold_exact"] == "39/2500000"


def test_conditions_are_named_and_keep_the_rule_unresolved():
    """What a threshold arrives with is reported with it."""
    described = describe(
        "Highest minor allele frequency >0.01 (>1%) in any continental population "
        "in gnomAD with >2000 alleles and variant present in >= 5 alleles. "
        "Do not apply if read depth <30."
    )
    assert described["form"] == "single_threshold"
    assert described["blocker"] == "unsupported_conditions"
    assert described["text_fully_read"] is True
    assert kinds(described) == [
        "allele_count_unmarked",
        "alternate_count",
        "coverage_depth",
    ]
    by_kind = {item["kind"]: item for item in described["conditions"]}
    assert (
        by_kind["allele_count_unmarked"]["comparator"],
        by_kind["allele_count_unmarked"]["value"],
    ) == (">", 2000)
    assert (
        by_kind["alternate_count"]["comparator"],
        by_kind["alternate_count"]["value"],
    ) == (">=", 5)
    assert (
        by_kind["coverage_depth"]["comparator"],
        by_kind["coverage_depth"]["value"],
    ) == ("<", 30)
    assert {
        "condition_allele_count_unmarked",
        "condition_alternate_count",
        "condition_coverage_depth",
    } <= codes(described)

    tested = describe(
        "Variant must be present in >= 5 alleles in any continental population dataset of at least 2,000 observed alleles."
    )
    assert kinds(tested) == ["alternate_count", "site_allele_number"]
    assert tested["form"] == "unrecognised"

    attached = describe(
        "GnomAD v4 Grpmax FAF >= 0.001 (0.1%) and variant is excluded as founder variant. "
        "Read depth must be at least 25x. Consider exceptions for well-established founder variants."
    )
    # A kind is reported once per statement that carries it; each keeps its text.
    assert set(kinds(attached)) == {
        "coverage_depth",
        "founder_exclusion",
        "variant_exception_list",
    }
    assert len(attached["conditions"]) == 5
    assert attached["blocker"] == "unsupported_conditions"

    zygotes = describe(
        "Allele frequency >0.01 (1.0%) in gnomAD with no homozygotes observed."
    )
    assert "zygote_condition" in kinds(zygotes)

    quality = describe(
        "Apply if the Grpmax FAF is >0.003. This value is given directly in gnomAD, "
        "but do not use data for which the variant does not pass quality control filters."
    )
    assert kinds(quality) == ["quality_filters"]
    assert only(quality)["datasets"] == []

    strength = describe(
        "Apply as PM2_Supporting (not moderate). gnomAD Grpmax FAF <= 0.000003 in gnomAD v4.1 joint.",
        "PM2",
    )
    # The strength to use and the strength not to use are each kept.
    assert sorted(item["tier"] for item in strength["conditions"]) == [
        "moderate",
        "supporting",
    ]

    populations = describe(
        "FAF >= 0.001 in gnomAD. Do not use Finnish, Ashkenazi Jewish, or Other populations in gnomAD."
    )
    assert "population_restriction" in kinds(populations)

    inheritance = describe("MAF of >=0.005 (0.5%) for autosomal recessive.")
    assert kinds(inheritance) == ["inheritance_condition"]


def test_unread_text_is_returned_and_its_numbers_are_not_read():
    """A sentence outside the vocabulary is reported, never interpreted."""
    described = describe(
        "gnomAD popmax FAF >0.00195. Threshold was calculated with a tool by the "
        "panel using prevalence 1 in 50,000 and penetrance of 100%. "
        "If the FAF is missing use the maximum AF among five populations with caution."
    )
    assert only(described)["threshold_exact"] == "39/20000"
    roles = {item["role"] for item in described["unparsed"]}
    assert roles == {"rationale", "regulatory"}
    assert described["blocker"] == "unread_text"
    assert "text_unparsed" in described["reasons"]

    nothing = describe(
        "Rare in controls, defined by an AF of 0.0003% if the AC is > 1."
    )
    assert nothing["form"] == "unrecognised" and nothing["thresholds"] == []
    assert nothing["unread_comparisons"] == ["> 1"]
    assert "comparison_in_unread_text" in nothing["reasons"]

    # A rationale number glued to the next sentence is never a second threshold.
    glued = describe("Penetrance: 50% gnomAD popmax FAF >0.0072.")
    assert [t["threshold_exact"] for t in glued["thresholds"]] == ["9/1250"]
    assert [item["role"] for item in glued["unparsed"]] == ["number"]
    assert "50%" in glued["unread_comparisons"]

    weight = describe(
        "Absent/rare from controls in an ethnically-matched cohort population sample ( >=1).",
        "PM2",
    )
    assert weight["form"] == "absence"
    assert kinds(weight) == ["count_unspecified"]


def test_absence_rules_and_alternatives():
    """Absence is reported as absence; "absent or below" is an alternative."""
    absent = describe("Variant should be absent from controls (gnomAD).", "PM2")
    assert absent["form"] == "absence" and absent["blocker"] == "absence_rule"
    assert absent["thresholds"] == []
    assert absent["absence"][0]["max_alleles"] == 0
    assert "absence_rule" in absent["reasons"]

    allowed = describe(
        "The MAF in population databases of at least 2000 alleles is absent (1 allele allowed).",
        "PM2",
    )
    assert allowed["form"] == "absence"
    assert allowed["absence"][0]["max_alleles"] == 1

    alternative = describe(
        "PM2_Supporting can be applied for variants either absent from gnomAD or with <= 0.00000156 (0.000156%) FAF in gnomAD.",
        "PM2",
    )
    assert alternative["form"] == "single_threshold"
    assert "alternative_statements" in alternative["reasons"]
    assert alternative["blocker"] == "threshold_ambiguous"


def test_registry_values_are_not_part_of_the_rule():
    """The template's modification types, points and footnote digits are not words."""
    described = describe(
        "Frequency >0.0003 (0.03%) in gnomAD subpopulations.1 2 "
        "Subpopulations must have >2,000 alleles tested. -4 Not Applicable Disease-specific,Gene-specific"
    )
    assert described["form"] == "single_threshold"
    assert described["text_fully_read"] is True
    # The allele count is the specification's own condition; the digits and
    # labels around it are the template's.
    assert kinds(described) == ["site_allele_number"]
    assert only(described)["threshold_exact"] == "3/10000"

    leading = describe(
        "None Variant must be absent in females in population databases, such as gnomAD. 1",
        "PM2",
    )
    assert leading["form"] == "absence"
    assert kinds(leading) == ["sex_restriction"]

    joined = describe(
        "Allele frequency is greater than expected for disorder Met for GrpMax FAF >= 1.11 x 10 -6 (0.00000111) in gnomAD."
    )
    item = only(joined)
    assert (item["measure"], item["threshold_exact"]) == ("faf", "111/100000000")
    assert item["scope"] == "grpmax"


def test_a_fully_bound_statement_agrees_with_the_parser():
    """When every binding is stated, the description says so and the parser resolves it."""
    for text in (
        "gnomAD v4.1 joint FAF95 >= 1:10,000",
        "gnomAD v4.1 joint minor allele frequency <= 0.00001",
    ):
        described = describe(text)
        assert described["blocker"] == "none" and described["reasons"] == []
        assert (
            described["binding_complete"] is True
            and described["text_fully_read"] is True
        )
        assert (
            parse_frequency_rule("BA1", "StandAlone", text, "test")["resolution_status"]
            == "resolved"
        )


def test_describing_never_resolves_or_evaluates():
    """The description is beside the rule, not part of it."""
    text = "gnomAD Grpmax FAF >= 1:10,000 (>= 0.01% or 0.0001) with >2000 alleles"
    described = describe(text)
    assert described["form"] == "single_threshold"
    parsed = parse_frequency_rule("BA1", "StandAlone", text, "test")
    assert parsed["resolution_status"] == "unresolved"
    assert parsed["threshold"] is None and parsed["comparator"] is None
    assert "thresholds" not in parsed
    assert (
        evaluate_frequency_rule(parsed, faf_observation(0.5))["status"] == "unresolved"
    )


def test_a_huge_text_is_reported_not_parsed():
    """Length is bounded before anything is read."""
    described = describe("gnomAD FAF >= 0.001. " + "and coverage " * 2000)
    assert described["form"] == "unrecognised"
    assert [item["role"] for item in described["unparsed"]] == ["oversized"]


# --- Shapes the second corpus survey found, kept synthetic ---------------------


def test_a_database_that_begins_with_a_number_is_not_a_number():
    """Whole numbers on their own are counts; "1000 Genomes" is a dataset."""
    legacy = describe(
        "Allele frequency in males is above 0.3% in Exome Sequencing Project, 1000 Genomes "
        "or Exome Aggregation Consortium in the subpopulation with the highest frequency."
    )
    item = only(legacy)
    assert (item["comparator"], item["threshold_exact"]) == (">", "3/1000")
    assert [d["dataset"] for d in item["datasets"]] == ["esp", "1000g", "exac"]
    assert {
        "dataset_alternatives",
        "dataset_unsupported",
        "scope_unsupported",
    } <= codes(legacy)
    assert kinds(legacy) == ["sex_restriction"]

    depth = describe(
        "Minor allele frequency <= 0.00004 with at least 2,500 alleles tested and 30x coverage at the site."
    )
    assert only(depth)["threshold_exact"] == "1/25000"
    assert {(c["kind"], c.get("value")) for c in depth["conditions"]} == {
        ("site_allele_number", 2500),
        ("coverage_depth", 30),
    }

    ratio = describe(
        "Variant present in ≤ one out of 40,000 alleles in gnomAD cohort; if seen in ≥3 individuals "
        "within a subpopulation, must be present in ≤ one out of 20,000 alleles."
    )
    assert ratio["form"] == "multiple_thresholds"
    assert [t["threshold_exact"] for t in ratio["thresholds"]] == ["1/40000", "1/20000"]
    assert kinds(ratio) == ["alternate_count"]


def test_a_name_is_kept_as_written_and_never_read():
    named = describe(
        "Allele frequency is ≥0.0002 for ABCD1 based on the filtering allele frequency (FAF) "
        "in gnomAD in the subpopulation with the highest frequency (popmax)."
    )
    assert named["named_for"] == ["ABCD1"]
    item = only(named)
    assert (item["comparator"], item["threshold_exact"], item["scope"]) == (
        ">=",
        "1/5000",
        "subpopulation_max",
    )
    assert item["measures"] == ["af", "faf"] and item["measure"] is None
    assert "measure_alternatives" in codes(named)

    disease = describe(
        "Applicable for variants in XYZS with GroupMax Filtering Allele Frequency <0.000021 (0.0021%) "
        "AND ≤1 homo- or hemizygote in the most current version of gnomAD available at the time of curation."
    )
    assert disease["named_for"] == ["XYZS"]
    assert only(disease)["threshold_exact"] == "21/1000000"
    assert set(kinds(disease)) == {"count_unspecified", "zygote_condition"}
    assert only(disease)["datasets"] == [
        {"dataset": "gnomad", "releases": [], "unbounded": True, "example": False}
    ]


def test_how_a_threshold_was_derived_is_cut_away_from_it():
    derived = describe(
        "gnomAD popmax filtering allele frequency >0.0043 Maximum credible population allele frequency "
        "threshold determined using the Ware-Whiffin calculator ( https://example.org/af ) and the "
        "following parameters: Prevalence: 1:6,000 Penetrance: 40% gnomAD popmax filtering allele "
        "frequency >0.0043."
    )
    assert derived["form"] == "single_threshold"
    assert [(t["comparator"], t["threshold_exact"]) for t in derived["thresholds"]] == [
        (">", "43/10000")
    ]
    assert len(only(derived)["sentences"]) == 2
    # The calculator's own numbers are not read; the bound they sit beside is.
    assert [u["role"] for u in derived["unparsed"]] == ["regulatory", "number"]
    assert derived["conditions"] == []

    marked = describe(
        "Applicable when GrpMax Filtering Allele Frequency is ≥0.00025 (0.025%) -4 Disease-specific"
    )
    assert marked["text_fully_read"] is True
    assert only(marked)["sentences"] == [
        "Applicable when GrpMax Filtering Allele Frequency is ≥0.00025 (0.025%)"
    ]

    science = describe(
        "Used if the gnomAD total allele frequency is ≤ 2.5 x 10 -4 -4 Disease-specific,Strength"
    )
    assert only(science)["threshold_exact"] == "1/4000"
    assert only(science)["sentences"] == [
        "Used if the gnomAD total allele frequency is ≤ 2.5 x 10 -4"
    ]

    point = describe(
        "Variant is absent in the most recent version of gnomAD available at the time of curation 12 Disease-specific",
        "PM2",
    )
    assert point["form"] == "absence" and point["conditions"] == []
    assert point["absence"][0]["sentence"] == (
        "Variant is absent in the most recent version of gnomAD available at the time of curation"
    )


def test_reference_numbers_are_not_counts():
    appendix = describe(
        "Allele frequency >0.0045 (0.45%) in gnomAD v4 in any continental population with >2,300 alleles. "
        "Variants in Appendix 5 are excluded from this criterion."
    )
    assert set(kinds(appendix)) == {
        "allele_count_unmarked",
        "variant_exception_list",
        "external_reference",
    }
    prevalence = describe(
        "gnomAD popmax filtering allele frequency >0.0051. Prevalence: 1 in 90,000 "
        "(calculated at 1 in 6,000,000 based on a cohort, PMID 12345678)."
    )
    assert prevalence["conditions"] == []
    assert [u["role"] for u in prevalence["unparsed"]] == ["number"]


def test_an_allowance_in_one_sex_keeps_both_the_cap_and_the_sex():
    allowed = describe(
        "PM2_Supporting may be applied if the minor allele frequency in population databases of at least "
        "1,500 alleles is absent (1 observation allowed in females only).",
        "PM2",
    )
    assert allowed["form"] == "absence" and allowed["absence"][0]["max_alleles"] == 1
    assert set(kinds(allowed)) == {
        "site_allele_number",
        "sex_restriction",
        "strength_restriction",
    }


def test_a_dataset_named_as_an_instance_is_not_a_second_choice():
    instance = describe(
        "Variant must be absent in males in population databases, such as gnomAD.",
        "PM2",
    )
    assert instance["form"] == "absence"
    assert "dataset_alternatives" not in codes(
        instance
    ) and "dataset_unsupported" in codes(instance)
    assert [d["dataset"] for d in instance["absence"][0]["datasets"]] == [
        "population_database",
        "gnomad",
    ]
    assert instance["absence"][0]["datasets"][1]["instance_of_previous"] is True

    example = describe(
        "Allele frequency is ≥0.9% in general population databases (e.g. gnomAD) based on Popmax FAF."
    )
    assert "dataset_alternatives" not in codes(example)
    assert "dataset_unsupported" in codes(example)


def test_absence_and_a_bound_are_alternatives_only_when_or_joins_them():
    both = describe(
        "BS1 may be applied if the variant is absent in homozygotes AND has a maximum allele frequency "
        "of <0.00019% (0.0000019) in heterozygotes in the latest version of gnomAD.",
        "BS1",
    )
    assert "alternative_statements" not in codes(both)
    assert both["form"] == "single_threshold" and only(both)["scope"] == "max"
    assert both["absence"][0]["max_alleles"] == 0

    count_or_bound = describe(
        "<7 total alleles in gnomAD or <0.00005 (0.005%) in gnomAD subpopulations."
    )
    assert "alternative_statements" in codes(count_or_bound)
    assert only(count_or_bound)["threshold_exact"] == "1/20000"
    assert kinds(count_or_bound) == ["alternate_count"]

    dataset_choice = describe(
        "Allele frequency is above 0.03% in GnomAD or other large population database, "
        "must be greater than or equal to 6 alleles if a minimum of 12,000 alleles was assessed."
    )
    assert "alternative_statements" not in codes(dataset_choice)
    assert "dataset_alternatives" in codes(dataset_choice)
    assert set(kinds(dataset_choice)) == {"allele_count_unmarked"}


def test_ranges_carry_their_displays_and_never_invent_a_comparator():
    bracketed = describe(
        "Minor allele frequency between 0.00019 (0.019%) and 0.0019 (0.19%) in any general continental "
        "population dataset with ≥ 2,600 alleles tested."
    )
    item = only(bracketed)
    assert bracketed["form"] == "threshold_range"
    assert (item["comparator"], item["upper_comparator"]) == (None, None)
    assert (item["threshold_exact"], item["upper_threshold_exact"]) == (
        "19/100000",
        "19/10000",
    )
    assert (
        item["displays"] == ["0.019%", "0.19%"] and item["displays_disagree"] is False
    )
    assert "comparator_unspecified" in codes(bracketed)
    assert (kinds(bracketed), item["scope"]) == (
        ["site_allele_number"],
        "continental_population",
    )

    closed = describe(
        "GnomAD v3 GrpMax filtering allele frequency ≥ 0.0002 and < 0.002 (0.02-0.2%) "
        "and variant is excluded as a known founder variant."
    )
    item = only(closed)
    assert closed["form"] == "threshold_range"
    assert (
        item["comparator"],
        item["threshold_exact"],
        item["upper_comparator"],
        item["upper_threshold_exact"],
    ) == (
        ">=",
        "1/5000",
        "<",
        "1/500",
    )
    assert item["displays"] == ["0.02-0.2%"] and item["displays_disagree"] is False

    plain = describe("Allele frequency of 0.00071 - 0.0071.")
    item = only(plain)
    assert item["displays"] == [] and item["displays_disagree"] is False
    assert (item["threshold_exact"], item["upper_threshold_exact"]) == (
        "71/100000",
        "71/10000",
    )


def test_absence_with_inheritance_conditioned_bounds_reports_every_bound():
    split = describe(
        "Absent/rare in population databases (absent or ≤0.00006 (0.006%) for autosomal recessive, "
        "≤0.000016 (0.0016%) for autosomal dominant).",
        "PM2",
    )
    assert split["form"] == "multiple_thresholds"
    assert [t["threshold_exact"] for t in split["thresholds"]] == ["3/50000", "1/62500"]
    assert split["absence"][0]["max_alleles"] == 0
    assert set(kinds(split)) == {"inheritance_condition"}
    assert {"absence_statement", "alternative_statements"} <= codes(split)


def test_a_comparison_under_another_criterion_s_label_is_not_this_rule_s():
    labelled = describe("BS1: Minor allele frequency >= 0.0014 (0.14%).", "PM2")
    assert labelled["form"] == "unrecognised"
    assert labelled["thresholds"] == []
    assert labelled["other_criterion_comparisons"] == [
        {
            "comparator": ">=",
            "threshold_exact": "7/5000",
            "upper_threshold_exact": None,
            "sentence": "BS1: Minor allele frequency >= 0.0014 (0.14%)",
            "read": True,
        }
    ]
    assert "other_criterion_threshold_only" in codes(labelled)

    own = describe("Use BS1 cut off of >= 0.000017 FAF in gnomAD.", "BS1")
    assert only(own)["threshold_exact"] == "17/1000000"


def test_statements_joined_without_a_full_stop_are_separated():
    applicable = describe(
        "PM2 at Moderate strength level is not applicable per SVI recommendations Applicable when "
        "GrpMax Filtering Allele Frequency is ≤0.00003 (0.003%) in the most recent version of gnomAD.",
        "PM2",
    )
    assert only(applicable)["threshold_exact"] == "3/100000"
    assert only(applicable)["datasets"][0]["unbounded"] is True
    assert [u["role"] for u in applicable["unparsed"]] == ["regulatory"]

    exception = describe(
        "Frequency ≤.002% in gnomAD subpopulation with the highest frequency Exception: if >0.002% "
        "but a single observation in one subpopulation, the variant still qualifies."
    )
    assert only(exception)["threshold_exact"] == "1/50000"

    either = describe(
        "Top-level haplogroup defining variants in individuals of that haplogroup OR Allele frequency > 0.02 (2%)."
    )
    assert only(either)["threshold_exact"] == "1/50"
    assert either["blocker"] == "unread_text"

    restated = describe(
        "If inheritance is unclear use the dominant cutoff for PM2_Supporting PM2_Supporting may be "
        "applied if the minor allele frequency in population databases of at least 1,500 alleles is "
        "absent (1 allele allowed) for autosomal dominant.",
        "PM2",
    )
    assert restated["form"] == "absence" and restated["absence"][0]["max_alleles"] == 1

    uncut = describe(
        "(based on a prevalence of 1 in 5,000; rounded to 10%) FAF >0.004 in gnomAD."
    )
    assert only(uncut)["threshold_exact"] == "1/250"


def test_brackets_are_reported_not_interpreted():
    excluding = describe(
        "Filtering allele frequency (FAF) of ≥ 0.0004 but < 0.0012 in gnomAD continental subpopulations "
        "of a single genetic ancestry group (excluding genetic ancestry groups influenced by founder "
        "effects, such as Finnish, Amish, and “Remaining”)."
    )
    item = only(excluding)
    assert (
        item["comparator"],
        item["threshold_exact"],
        item["upper_threshold_exact"],
    ) == (">=", "1/2500", "3/2500")
    assert "parenthetical_not_interpreted" in codes(excluding)

    nested = describe(
        "Allele frequency >0.004 (0.4%) in gnomAD v3.1 in any continental population with >2,200 alleles "
        "(based on the estimated prevalence 1 in 125,000, PMID 11111111) in gnomAD v3.1 (max allelic "
        "contribution = 60%; max genetic contribution = 100%). Use the highest population minor allele "
        "frequency (MAF) in any given continental population with >2,200 alleles (East Asian, South "
        "Asian) (PMID 22222222)."
    )
    item = only(nested)
    assert (
        item["threshold_exact"],
        item["scope"],
        item["datasets"][0]["releases"],
    ) == (
        "1/250",
        "continental_population",
        ["3.1"],
    )
    assert nested["text_fully_read"] is True
    assert set(kinds(nested)) == {"allele_count_unmarked", "population_restriction"}


def test_a_bound_written_in_the_other_order_and_a_version_note():
    note = describe(
        "Any variant with GrpMax >0.007 in the most recent version of gnomAD (95% confidence interval, "
        "lower bound) (version # will be stated in the written summary)."
    )
    item = only(note)
    assert item["bound"] == "lower95" and item["measure"] == "grpmax"
    assert item["datasets"][0]["unbounded"] is True
    assert {
        "measure_ambiguous",
        "measure_confidence_in_bound",
        "parenthetical_not_interpreted",
    } <= codes(note)


def test_maximum_filter_allele_frequency_is_a_faf_at_its_maximum():
    described = describe(
        "Apply based on maximum filter allele frequency observed in a gnomAD outbred population, "
        "considering exome and genome data separately. Filter allele frequency (FAF) is above 0.09% "
        "(FAF > 0.0009) in gnomAD v2.1 (non-cancer, exome only subset) or gnomAD v3.1 (non-cancer), "
        "outbred population(s)."
    )
    item = only(described)
    assert (item["measure"], item["scope"], item["threshold_exact"]) == (
        "faf",
        "grpmax",
        "9/10000",
    )
    assert [d["releases"] for d in item["datasets"]] == [["2.1"], ["3.1"]]
    assert described["guidance"]["scopes"] == ["grpmax"]


def test_a_bracket_cut_short_still_annotates_and_does_not_compare():
    cut = describe("0.004 (>0.4% - AR)")
    whole = describe("0.004 (>0.4%)")
    for described in (cut, whole):
        item = only(described)
        assert item["comparator"] is None and item["threshold_exact"] == "1/250"
        assert item["annotated_comparators"] == [">"]
    assert only(cut)["sentences"] == ["0.004 (>0.4%"]
    assert [u["text"] for u in cut["unparsed"]] == ["AR)"]
    assert whole["text_fully_read"] is True


def test_aliases_must_preserve_direction_and_inclusive_boundary():
    from tooluniverse.frequency_evidence import parse_frequency_rule

    for alias in ("<", "<=", ">", ">="):
        rule = parse_frequency_rule(
            "BS1",
            "Strong",
            f"FAF95 >=0.001 ({alias}0.1%) in gnomAD v4.1 joint grpmax",
            "test",
        )
        assert rule["resolution_status"] == (
            "resolved" if alias == ">=" else "unresolved"
        )


def test_modification_label_does_not_hide_complete_rule_or_waive_conditions():
    base = "Allele frequency > 0.01 in gnomAD v2.1.1 exomes"
    for label in ("Gene-specific", "Disease-specific", "No change"):
        for condition, expected in (("", "resolved"), (" unless mosaic", "unresolved")):
            rule = parse_frequency_rule(
                "BA1", "StandAlone", f"{base}{condition} {label}", "test"
            )
            assert rule["resolution_status"] == expected
