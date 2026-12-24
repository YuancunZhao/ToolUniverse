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
