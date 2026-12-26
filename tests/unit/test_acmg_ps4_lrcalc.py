"""Unit tests for the standalone Rowlands et al. (2024) PS4-LRCalc module.

Where the fixtures come from:

- The scenarios of Tables 2-4 and the worked example are taken from Rowlands
  CF et al., "The PS4-likelihood ratio calculator: flexible allocation of
  evidence weighting for case-control data in variant classification", J Med
  Genet 2024;61:983-991 (doi:10.1136/jmg-2024-110034; PMC11503184), and its
  online Supplementary Methods. Each published likelihood ratio is checked at
  the precision the paper prints it (two decimals, one decimal, or three
  significant figures) and each published exponent point at its one decimal.
- The real CSpec page GN003 v3.2 (``tests/fixtures/cspec/GN003-3.2.html``) is
  loaded to show that a real Released specification with no checked-in
  authorization yields no record.
- Everything else is synthetic: the variant, every cohort, the synthetic CSpec
  page and snapshot, and every registry entry. No real VCEP panel guidance is
  invented, and the shipped registry is asserted to be empty.

The numbers the module computes are checked against two references that share
none of its code:

- an exact binomial identity for the regularized incomplete beta function,
  ``I_x(a, b) = P(Binomial(a + b - 1, x) >= a)`` for integer ``a`` and ``b``,
  summed in log space; and
- direct numerical quadrature of the two areas under the likelihood curve that
  the paper defines.
"""

import hashlib
import importlib.util
import json
import math
import sys
from pathlib import Path

import pytest
from helpers.cspec_fixtures import FIXTURE_DIR, attachment_block

from tooluniverse.acmg_ps4_lrcalc import (
    MODEL_NAME,
    VERIFIED_VCEP_PS4_LRCALC_AUTHORIZATIONS,
    _model_strength,
    _verified_authorization,
    assess_ps4_lrcalc,
)
from tooluniverse.clinical_calculators_tool import ClinicalCalculatorTool
from tooluniverse.cspec_combination import build_combination_material
from tooluniverse.cspec_runtime import load_cspec_snapshot

pytestmark = pytest.mark.unit

# SciPy is an optional dependency of the package, not of this test module.
logsumexp = pytest.importorskip("scipy.special").logsumexp
quad = pytest.importorskip("scipy.integrate").quad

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
ALL_CRITERIA = [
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
SYNTHETIC_SPEC = ("GN999", "1.0", "999000111")
SYNTHETIC_OFFICIAL_PAGE = (
    "https://cspec.clinicalgenome.org/cspec/ui/svi/doc/GN999?version=1.0"
)
SYNTHETIC_SPEC_PAGE = SYNTHETIC_OFFICIAL_PAGE + "#ruleSet-999000111-PS4"


# --------------------------------------------------------------------------- #
# Builders for synthetic input
# --------------------------------------------------------------------------- #

_COMPARABLE = {
    "status": "confirmed",
    "justification": "Matched ancestry, genotyping and QC; denominators read from the source",
    "denominators_verified": True,
}
_INDEPENDENT = {
    "status": "independent",
    "justification": "Unselected diagnostic case-control series",
}
_PHENOTYPE = {
    "case_definition": "Synthetic dominant phenotype",
    "matches_variant_context_disease": True,
}


def _comparability(**changes):
    return {**_COMPARABLE, **changes}


def _ascertainment(**changes):
    return {**_INDEPENDENT, **changes}


def _variant_context(**overrides):
    context = {
        "variant": "NM_999999.1:c.1000C>T",
        "gene": "TESTGENE",
        "disease": "MONDO:0000001",
        "inheritance_mode": "Autosomal dominant inheritance",
        "zygosity": "heterozygous",
    }
    context.update(overrides)
    return context


def _cohort(
    cohort_id="series_1",
    case_carriers=10,
    case_total=10000,
    control_carriers=2,
    control_total=10000,
    case_source_id="synthetic:cases_1",
    control_source_id="synthetic:controls_1",
    phenotype=None,
    source_refs=None,
    fact_ids=None,
    comparability=None,
    ascertainment=None,
    **extra,
):
    entry = {
        "cohort_id": cohort_id,
        "case_carriers": case_carriers,
        "case_total": case_total,
        "control_carriers": control_carriers,
        "control_total": control_total,
        "case_source_id": case_source_id,
        "control_source_id": control_source_id,
        "phenotype": dict(_PHENOTYPE) if phenotype is None else phenotype,
        "provenance": {
            "source_refs": [f"synthetic:series-{cohort_id}"]
            if source_refs is None
            else source_refs,
            "fact_ids": [f"synthetic:fact-{cohort_id}"]
            if fact_ids is None
            else fact_ids,
        },
        "comparability": _comparability() if comparability is None else comparability,
        "ascertainment": _ascertainment() if ascertainment is None else ascertainment,
    }
    entry.update(extra)
    return entry


def _arguments(
    cohorts=None,
    target_or_association=5.0,
    target_or_association_rationale="Synthetic prespecified association target",
    target_or_non_association=1.0,
    variant_context=None,
    cohort_overlap=None,
    rule_context=None,
    **extra,
):
    payload = {
        "variant_context": _variant_context()
        if variant_context is None
        else variant_context,
        "target_or_association": target_or_association,
        "target_or_association_rationale": target_or_association_rationale,
        "cohorts": [_cohort()] if cohorts is None else cohorts,
    }
    if target_or_non_association is not None:
        payload["target_or_non_association"] = target_or_non_association
    if cohort_overlap is not None:
        payload["cohort_overlap"] = cohort_overlap
    if rule_context is not None:
        payload["rule_context"] = rule_context
    payload.update(extra)
    return payload


def _single(or_assoc=5.0, **cohort):
    """Assess one cohort and return its ledger entry."""
    result = assess_ps4_lrcalc(
        _arguments(cohorts=[_cohort(**cohort)], target_or_association=or_assoc)
    )
    return result["cohort_ledger"][0]


# --------------------------------------------------------------------------- #
# Two references that share no code with the module
# --------------------------------------------------------------------------- #


def _binomial_identity_log_lr(kc, nc, kt, nt, or_assoc, or_null=1.0):
    """The log likelihood ratio from ``I_x(a, b) = P(Bin(a + b - 1, x) >= a)``.

    An exact binomial sum in log space, with no incomplete beta function and
    no continued fraction. The association area is ``I_{1-p_assoc}(b, a)`` and
    the non-association area ``I_{p_null}(a, b)``, for ``a = kc + 1``, ``b = kt + 1``.
    """
    case_noncarriers, control_noncarriers = nc - kc, nt - kt
    trials = kc + kt + 1

    def log_tail(at_least, log_p, log_1_minus_p):
        """``log P(Bin(trials, p) >= at_least)``."""
        return float(
            logsumexp(
                [
                    math.lgamma(trials + 1)
                    - math.lgamma(j + 1)
                    - math.lgamma(trials - j + 1)
                    + j * log_p
                    + (trials - j) * log_1_minus_p
                    for j in range(at_least, trials + 1)
                ]
            )
        )

    log_p_assoc, log_q_assoc = _log_p_of(
        or_assoc, case_noncarriers, control_noncarriers
    )
    log_p_null, log_q_null = _log_p_of(or_null, case_noncarriers, control_noncarriers)
    return log_tail(kt + 1, log_q_assoc, log_p_assoc) - log_tail(
        kc + 1, log_p_null, log_q_null
    )


def _log_p_of(theta, case_noncarriers, control_noncarriers):
    """``(log p, log 1-p)`` of ``theta*n_case / (theta*n_case + n_control)``."""
    log_case = math.log(theta) + math.log(case_noncarriers)
    log_control = math.log(control_noncarriers)
    log_total = float(logsumexp([log_case, log_control]))
    return log_case - log_total, log_control - log_total


def _quadrature_log_lr(kc, nc, kt, nt, or_assoc, or_null=1.0):
    """The log ratio of the two areas under ``p^kc * (1-p)^kt`` that the paper defines."""
    case_noncarriers, control_noncarriers = nc - kc, nt - kt
    p_assoc = (
        or_assoc
        * case_noncarriers
        / (or_assoc * case_noncarriers + control_noncarriers)
    )
    p_null = (
        or_null * case_noncarriers / (or_null * case_noncarriers + control_noncarriers)
    )

    def area(low, high):
        return quad(
            lambda p: p**kc * (1 - p) ** kt, low, high, epsabs=0.0, epsrel=1e-12
        )[0]

    return math.log(area(p_assoc, 1.0)) - math.log(area(0.0, p_null))


# --------------------------------------------------------------------------- #
# 1. Rowlands et al. (2024) Tables 2, 3 and 4
# --------------------------------------------------------------------------- #

# (scenario, case carriers, case total, control carriers, control total,
#  association target OR, published LR, decimals the paper prints it with
#  (None: three significant figures), published EP, direction, strength, points)
TABLE_2 = [
    (1, 10, 10000, 2, 10000, 5.0, 33.28, 2, 4.8, "pathogenic", "Strong", 4),
    (2, 100, 10000, 20, 10000, 5.0, 3.97e13, None, 42.8, "pathogenic", "VeryStrong", 8),
    (3, 20, 10000, 2, 10000, 5.0, 2.35e4, None, 13.7, "pathogenic", "VeryStrong", 8),
    (4, 5, 10000, 1, 10000, 5.0, 5.29, 2, 2.3, "pathogenic", "Moderate", 2),
    (5, 4, 10000, 1, 10000, 5.0, 2.41, 2, 1.2, "pathogenic", "Supporting", 1),
    (6, 9, 10000, 2, 10000, 5.0, 16.79, 2, 3.9, "pathogenic", "Moderate", 2),
]
TABLE_3 = [
    (7, 1, 10000, 1, 10000, 5.0, 0.15, 2, -2.6, "benign", "Moderate", -2),
    (8, 2, 10000, 2, 10000, 5.0, 7.10e-2, None, -3.6, "benign", "Moderate", -2),
    (9, 10, 10000, 10, 10000, 5.0, 3.75e-4, None, -10.8, "benign", "VeryStrong", -8),
    (10, 2, 10000, 4, 10000, 5.0, 2.59e-3, None, -8.1, "benign", "VeryStrong", -8),
    (11, 2, 10000, 10, 10000, 5.0, 1.55e-7, None, -21.4, "benign", "VeryStrong", -8),
]
TABLE_4 = [
    (12, 2, 30, 2, 300000, 10.0, 1.23e11, None, 34.9, "pathogenic", "VeryStrong", 8),
    (12, 2, 30, 2, 300000, 1000.0, 1.22e11, None, 34.9, "pathogenic", "VeryStrong", 8),
    (13, 5, 30, 20, 300000, 10.0, 1.30e19, None, 60.1, "pathogenic", "VeryStrong", 8),
    (13, 5, 30, 20, 300000, 1000.0, 1.28e19, None, 60.1, "pathogenic", "VeryStrong", 8),
    (14, 2, 300, 20, 300000, 10.0, 5.86e5, None, 18.1, "pathogenic", "VeryStrong", 8),
    (14, 2, 300, 20, 300000, 1000.0, 20.63, 2, 4.1, "pathogenic", "Strong", 4),
    (15, 5, 300, 20, 300000, 10.0, 4.91e12, None, 39.9, "pathogenic", "VeryStrong", 8),
    (15, 5, 300, 20, 300000, 1000.0, 7.03e9, None, 31.0, "pathogenic", "VeryStrong", 8),
    (16, 5, 300, 50, 300000, 10.0, 3.57e10, None, 33.2, "pathogenic", "VeryStrong", 8),
    (16, 5, 300, 50, 300000, 1000.0, 3.1, 1, 1.5, "pathogenic", "Supporting", 1),
    (17, 3, 30, 15, 15000, 10.0, 2.52e7, None, 23.3, "pathogenic", "VeryStrong", 8),
    (17, 3, 30, 15, 15000, 1000.0, 497.1, 1, 8.5, "pathogenic", "VeryStrong", 8),
    (18, 3, 30, 30, 15000, 10.0, 2.14e6, None, 19.9, "pathogenic", "VeryStrong", 8),
    (18, 3, 30, 30, 15000, 1000.0, 4.75e-5, None, -13.6, "benign", "VeryStrong", -8),
]


def _published(row, table):
    """Run one published scenario and check it against the paper and a reference."""
    (
        scenario,
        kc,
        nc,
        kt,
        nt,
        or_assoc,
        published_lr,
        decimals,
        published_ep,
        direction,
        strength,
        points,
    ) = row
    source = f"doi:10.1136/jmg-2024-110034#table{table}-scenario-{scenario}"
    result = assess_ps4_lrcalc(
        _arguments(
            cohorts=[
                _cohort(
                    cohort_id=f"rowlands_2024_table{table}_scenario{scenario}_or{or_assoc:g}",
                    case_carriers=kc,
                    case_total=nc,
                    control_carriers=kt,
                    control_total=nt,
                    source_refs=[source],
                )
            ],
            target_or_association=or_assoc,
        )
    )
    agg = result["aggregation"]
    lr, ep = agg["lr"], agg["evidence_points"]
    if decimals is None:  # printed to three significant figures
        assert lr == pytest.approx(published_lr, rel=5e-3)
    else:
        assert round(lr, decimals) == published_lr
    assert round(ep, 1) == published_ep
    assert (
        agg["model_direction"],
        agg["model_strength"],
        agg["model_tier_points"],
    ) == (
        direction,
        strength,
        points,
    )
    assert agg["lr_status"] == "representable"
    assert agg["log_lr"] == pytest.approx(math.log(lr), rel=1e-12)
    assert ep == pytest.approx(agg["log_lr"] / math.log(2.08), rel=1e-12)
    assert agg["log_lr"] == pytest.approx(
        _binomial_identity_log_lr(kc, nc, kt, nt, or_assoc), abs=1e-9
    )
    assert result["source_refs"] == [source]
    json.dumps(result, allow_nan=False)
    return result


@pytest.mark.parametrize(
    "row", TABLE_2, ids=[f"T2-scenario-{row[0]}" for row in TABLE_2]
)
def test_table2_pathogenic_scenarios(row):
    """Table 2: 10,000 cases against 10,000 controls, association OR >= 5."""
    result = _published(row, table=2)
    assert (result["status"], result["reason"]) == ("model_only", "no_selected_rule")
    assert result["evidence_record"] is None


@pytest.mark.parametrize(
    "row", TABLE_3, ids=[f"T3-scenario-{row[0]}" for row in TABLE_3]
)
def test_table3_benign_scenarios_are_reported_and_never_coded(row):
    """Table 3: benign-direction evidence is model output, never an ACMG benign criterion."""
    result = _published(row, table=3)
    assert (result["status"], result["reason"]) == (
        "model_only",
        "benign_model_evidence_not_coded",
    )
    assert result["rule_authorization"] is None
    assert result["recommendation"] == {
        "criterion": None,
        "scorable": False,
        "strength": None,
        "points": None,
        "model_strength": row[10],
    }
    assert "benign_evidence_not_coded" in result["warnings"]
    # Scenario 7 has one case carrier: flagged for caution, not disallowed, since
    # it does not push towards pathogenicity.
    assert result["checks"]["single_case_carrier"] == (
        "caution" if row[1] == 1 else "pass"
    )


@pytest.mark.parametrize(
    "row", TABLE_4, ids=[f"T4-scenario-{row[0]}-OR{row[5]:g}" for row in TABLE_4]
)
def test_table4_unbalanced_rare_disease_scenarios(row):
    """Table 4: small case series against population-scale controls, OR >= 10 and OR >= 1000."""
    result = _published(row, table=4)
    assert result["status"] == "model_only"
    assert result["aggregation"]["status"] == "single_cohort"
    assert result["evidence_record"] is None


def test_supplementary_methods_worked_example():
    """The Supplementary Methods' exemplar: p(OR>=5) = 0.833, p(OR<=1) ~ 0.5, LR 5.29, EP 2.27."""
    result = _published(TABLE_2[3], table=2)
    diagnostics = result["cohort_ledger"][0]["diagnostics"]
    assert diagnostics["p_association"] == pytest.approx(0.833, abs=5e-4)
    assert diagnostics["p_non_association"] == pytest.approx(0.5, abs=1e-3)
    assert diagnostics["observed_or"] == pytest.approx(5.0, abs=5e-3)
    assert round(result["aggregation"]["lr"], 2) == 5.29
    assert round(result["aggregation"]["evidence_points"], 2) == 2.27


def test_penetrance_worked_example_from_the_main_text():
    """Main text: 12/10000 against 6/10000 is nothing at OR >= 4 and moderate (LR 5.5) at OR >= 2."""
    cohort = _cohort(case_carriers=12, control_carriers=6)
    high = assess_ps4_lrcalc(_arguments(cohorts=[cohort], target_or_association=4.0))
    assert (high["status"], high["reason"]) == (
        "not_met",
        "indeterminate_model_evidence",
    )
    assert high["aggregation"]["model_strength"] is None
    assert high["evidence_record"] is None
    reduced = assess_ps4_lrcalc(_arguments(cohorts=[cohort], target_or_association=2.0))
    assert round(reduced["aggregation"]["lr"], 1) == 5.5
    assert round(reduced["aggregation"]["evidence_points"], 1) == 2.3
    assert reduced["aggregation"]["model_strength"] == "Moderate"


# --------------------------------------------------------------------------- #
# 2. Evidence-point cutoffs: unrounded, and in both directions
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "cutoff, toward_zero, at_cutoff",
    [
        (1.0, ("indeterminate", None, 0), ("pathogenic", "Supporting", 1)),
        (2.0, ("pathogenic", "Supporting", 1), ("pathogenic", "Moderate", 2)),
        (4.0, ("pathogenic", "Moderate", 2), ("pathogenic", "Strong", 4)),
        (8.0, ("pathogenic", "Strong", 4), ("pathogenic", "VeryStrong", 8)),
        (-1.0, ("indeterminate", None, 0), ("benign", "Supporting", -1)),
        (-2.0, ("benign", "Supporting", -1), ("benign", "Moderate", -2)),
        (-4.0, ("benign", "Moderate", -2), ("benign", "Strong", -4)),
        (-8.0, ("benign", "Strong", -4), ("benign", "VeryStrong", -8)),
    ],
)
def test_ep_cutoffs_are_inclusive_on_the_unrounded_value(
    cutoff, toward_zero, at_cutoff
):
    """Each 1/2/4/8 cutoff includes its own value and excludes the float nearer zero."""
    away_from_zero = math.copysign(math.inf, cutoff)
    assert _model_strength(math.nextafter(cutoff, 0.0)) == toward_zero
    assert _model_strength(cutoff) == at_cutoff
    assert _model_strength(math.nextafter(cutoff, away_from_zero)) == at_cutoff


@pytest.mark.parametrize(
    "or_assoc, ep_window, strength",
    [(4.70, (3.95, 4.0), "Moderate"), (4.64, (4.0, 4.05), "Strong")],
)
def test_display_rounding_cannot_change_the_strength(or_assoc, ep_window, strength):
    """An EP of 3.978 displays as 4.0 but stays Moderate; 4.0037 is Strong.

    The two target odds ratios were searched with the module, so the binomial
    identity confirms each exponent point independently of it.
    """
    diagnostics = _single(or_assoc, case_carriers=9, control_carriers=2)["diagnostics"]
    ep = diagnostics["evidence_points"]
    assert ep_window[0] <= ep < ep_window[1]
    assert round(ep, 1) == 4.0
    assert diagnostics["model_strength"] == strength
    reference = _binomial_identity_log_lr(9, 10000, 2, 10000, or_assoc) / math.log(2.08)
    assert ep == pytest.approx(reference, abs=1e-9)


def test_display_rounding_cannot_change_a_benign_strength():
    """A benign EP of -3.996 displays as -4.0 but stays Moderate; -4.08 is Strong."""
    almost = _single(5.65, case_carriers=2, control_carriers=2)["diagnostics"]
    assert -4.0 < almost["evidence_points"] < -3.95
    assert round(almost["evidence_points"], 1) == -4.0
    assert (almost["model_direction"], almost["model_strength"]) == (
        "benign",
        "Moderate",
    )
    reached = _single(5.8, case_carriers=2, control_carriers=2)["diagnostics"]
    assert reached["evidence_points"] <= -4.0
    assert reached["model_strength"] == "Strong"


# --------------------------------------------------------------------------- #
# 3. Zero control carriers, one case carrier, zero case carriers
# --------------------------------------------------------------------------- #


def test_zero_control_carriers_give_a_finite_result():
    """The model takes zero counts as they are, with no Haldane-Anscombe correction."""
    entry = _single(
        case_carriers=5, case_total=1000, control_carriers=0, control_total=10000
    )
    diagnostics = entry["diagnostics"]
    assert (diagnostics["observed_or"], diagnostics["observed_or_status"]) == (
        None,
        "undefined_zero_control_carriers",
    )
    assert diagnostics["lr_status"] == "representable"
    assert diagnostics["evidence_points"] > 10.0
    reference = _binomial_identity_log_lr(5, 1000, 0, 10000, 5.0)
    assert diagnostics["log_lr"] == pytest.approx(reference, abs=1e-9)
    assert entry["warnings"] == ["zero_control_carriers"]


def test_one_case_carrier_cannot_drive_ps4():
    """Rowlands 2024: one case carrier may not drive PS4, however large its raw evidence."""
    result = assess_ps4_lrcalc(
        _arguments(
            cohorts=[
                _cohort(
                    case_carriers=1,
                    case_total=30,
                    control_carriers=0,
                    control_total=300000,
                )
            ],
            target_or_association=10.0,
        )
    )
    assert (result["status"], result["reason"]) == (
        "needs_review",
        "single_case_carrier_disallowed",
    )
    assert result["checks"]["single_case_carrier"] == "disallowed"
    assert result["aggregation"]["model_strength"] == "VeryStrong"
    assert result["rule_authorization"] is None
    assert result["recommendation"]["scorable"] is False
    assert result["evidence_record"] is None


def test_zero_case_carriers_in_a_dwarfed_case_series_are_flagged():
    """Rowlands 2024 second edge case: no case carriers where controls dwarf the cases."""
    result = assess_ps4_lrcalc(
        _arguments(
            cohorts=[
                _cohort(
                    case_carriers=0,
                    case_total=30,
                    control_carriers=3,
                    control_total=300000,
                )
            ],
            target_or_association=10.0,
        )
    )
    assert {"zero_case_carriers", "unbalanced_zero_case_carriers"} <= set(
        result["warnings"]
    )
    assert result["checks"]["zero_case_series_balanced"] is False
    reference = _binomial_identity_log_lr(0, 30, 3, 300000, 10.0)
    assert result["aggregation"]["log_lr"] == pytest.approx(reference, abs=1e-9)
    assert result["evidence_record"] is None


def test_zero_case_carriers_in_balanced_series_are_not_called_unbalanced():
    """The same absence in series of equal size is an ordinary zero count."""
    result = assess_ps4_lrcalc(
        _arguments(cohorts=[_cohort(case_carriers=0, control_carriers=3)])
    )
    assert "zero_case_carriers" in result["warnings"]
    assert "unbalanced_zero_case_carriers" not in result["warnings"]
    assert result["checks"]["zero_case_series_balanced"] is True


# --------------------------------------------------------------------------- #
# 4. Several cohorts: aggregation, shared sources, overlap
# --------------------------------------------------------------------------- #

INDEPENDENT = {
    "status": "independent",
    "justification": "Disjoint recruitment centres and separate control collections",
}


def _pair(**second):
    """Two cohorts that would be independent, the second changed by ``second``."""
    return [
        _cohort(
            cohort_id="series_a",
            case_carriers=5,
            control_carriers=1,
            case_source_id="synthetic:cases_a",
            control_source_id="synthetic:controls_a",
            source_refs=["synthetic:study_a"],
            fact_ids=["synthetic:fact_a"],
        ),
        _cohort(
            **{
                "cohort_id": "series_b",
                "case_carriers": 4,
                "control_carriers": 1,
                "case_source_id": "synthetic:cases_b",
                "control_source_id": "synthetic:controls_b",
                "source_refs": ["synthetic:study_b"],
                "fact_ids": ["synthetic:fact_b"],
                **second,
            }
        ),
    ]


def test_independent_cohorts_are_aggregated_by_adding_log_lr():
    """One ledger entry per cohort; the aggregate adds the log likelihood ratios."""
    first, second = _pair()
    alone = [
        assess_ps4_lrcalc(_arguments(cohorts=[cohort]))["aggregation"]["log_lr"]
        for cohort in (first, second)
    ]
    result = assess_ps4_lrcalc(
        _arguments(cohorts=[first, second], cohort_overlap=INDEPENDENT)
    )
    aggregate = result["aggregation"]
    assert [entry["cohort_id"] for entry in result["cohort_ledger"]] == [
        "series_a",
        "series_b",
    ]
    assert (
        aggregate["status"],
        aggregate["cohort_count"],
        aggregate["evaluated_cohort_count"],
    ) == (
        "aggregated",
        2,
        2,
    )
    assert aggregate["log_lr"] == pytest.approx(math.fsum(alone), rel=1e-12)
    assert aggregate["lr"] == pytest.approx(math.exp(math.fsum(alone)), rel=1e-12)
    assert aggregate["evidence_points"] == pytest.approx(
        math.fsum(alone) / math.log(2.08), rel=1e-12
    )
    assert result["source_refs"] == ["synthetic:study_a", "synthetic:study_b"]
    assert result["fact_ids"] == ["synthetic:fact_a", "synthetic:fact_b"]


@pytest.mark.parametrize(
    "second, overlap, reason",
    [
        # A source used twice is caught whatever the caller declares about overlap.
        (
            {"control_source_id": "SYNTHETIC:CONTROLS_A"},
            INDEPENDENT,
            "shared_control_source",
        ),
        ({"case_source_id": "synthetic:cases_a"}, INDEPENDENT, "shared_case_source"),
        ({"case_source_id": "synthetic:cases_b"}, None, "unverified_cohort_overlap"),
        (
            {"case_source_id": "synthetic:cases_b"},
            {"status": "unknown"},
            "unverified_cohort_overlap",
        ),
        (
            {"case_source_id": "synthetic:cases_b"},
            {"status": "overlapping", "justification": "Shared probands"},
            "cohort_overlap_present",
        ),
        (
            {"case_source_id": "synthetic:cases_b"},
            {"status": "independent"},
            "missing_overlap_justification",
        ),
    ],
    ids=[
        "shared controls",
        "shared cases",
        "no statement",
        "unknown",
        "overlapping",
        "no justification",
    ],
)
def test_shared_or_unverified_sources_block_the_aggregate(second, overlap, reason):
    """A shared source, or overlap not shown to be absent, stops the aggregate."""
    result = assess_ps4_lrcalc(
        _arguments(cohorts=_pair(**second), cohort_overlap=overlap)
    )
    assert (result["status"], result["reason"]) == ("needs_review", reason)
    assert result["aggregation"]["status"] == "blocked"
    assert result["aggregation"]["log_lr"] is None
    assert result["checks"]["overlap_valid"] is False
    assert result["evidence_record"] is None


@pytest.mark.parametrize(
    "second, reason, check",
    [
        (
            {
                "comparability": _comparability(
                    status="incompatible", justification="Ancestry mismatch"
                )
            },
            "cohort_comparability_incompatible",
            "comparability_valid",
        ),
        (
            {"comparability": _comparability(status="unknown", justification=None)},
            "cohort_comparability_unknown",
            "comparability_valid",
        ),
        (
            {"comparability": _comparability(justification="  ")},
            "missing_comparability_justification",
            "comparability_valid",
        ),
        (
            {
                "ascertainment": _ascertainment(
                    status="enriched", justification="Selected on family history"
                )
            },
            "ascertainment_enriched_unadjusted",
            "ascertainment_valid",
        ),
        (
            {"ascertainment": _ascertainment(status="unknown", justification=None)},
            "ascertainment_unknown",
            "ascertainment_valid",
        ),
        (
            {"ascertainment": _ascertainment(justification="  ")},
            "missing_ascertainment_justification",
            "ascertainment_valid",
        ),
        (
            {
                "phenotype": {
                    "case_definition": "A different disease",
                    "matches_variant_context_disease": False,
                }
            },
            "phenotype_mismatch",
            "context_valid",
        ),
    ],
)
def test_an_unusable_cohort_blocks_the_whole_set(second, reason, check):
    """One cohort not shown to be comparable and independently ascertained stops the set."""
    result = assess_ps4_lrcalc(
        _arguments(cohorts=_pair(**second), cohort_overlap=INDEPENDENT)
    )
    assert (result["status"], result["reason"]) == ("needs_review", reason)
    assert result["aggregation"]["status"] == "blocked"
    assert result["aggregation"]["model_strength"] is None
    assert result["checks"][check] is False
    assert result["evidence_record"] is None


# --------------------------------------------------------------------------- #
# 5. Missing denominators, degenerate tables, unsupported context, bad input
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "cohort",
    [
        {"case_total": None},
        {"control_total": None},
        {"comparability": _comparability(denominators_verified=False)},
    ],
    ids=["no case total", "no control total", "denominators unverified"],
)
def test_an_uncertain_denominator_gives_no_likelihood(cohort):
    """Without a verified denominator no ratio is computed (Rowlands 2024, Discussion)."""
    result = assess_ps4_lrcalc(_arguments(cohorts=[_cohort(**cohort)]))
    assert (result["status"], result["reason"]) == (
        "needs_review",
        "missing_denominator",
    )
    assert result["checks"]["denominators_valid"] is False
    entry = result["cohort_ledger"][0]
    assert (entry["evaluated"], entry["diagnostics"]) == (False, None)
    assert result["aggregation"]["log_lr"] is None


@pytest.mark.parametrize(
    "counts",
    [(10, 10, 2, 1000), (2, 1000, 10, 10), (0, 1000, 0, 1000)],
    ids=["no case non-carriers", "no control non-carriers", "no carriers at all"],
)
def test_a_degenerate_table_gives_no_likelihood(counts):
    """Without non-carriers there are no background odds; without carriers, no comparison."""
    case_carriers, case_total, control_carriers, control_total = counts
    result = assess_ps4_lrcalc(
        _arguments(
            cohorts=[
                _cohort(
                    case_carriers=case_carriers,
                    case_total=case_total,
                    control_carriers=control_carriers,
                    control_total=control_total,
                )
            ]
        )
    )
    assert (result["status"], result["reason"]) == (
        "needs_review",
        "degenerate_cohort_counts",
    )
    assert result["checks"]["non_degenerate"] is False
    assert result["cohort_ledger"][0]["diagnostics"] is None


@pytest.mark.parametrize(
    "overrides, reason",
    [
        (
            {"inheritance_mode": "Autosomal recessive inheritance"},
            "unsupported_inheritance_mode",
        ),
        ({"inheritance_mode": "HP:0000007"}, "unsupported_inheritance_mode"),
        ({"inheritance_mode": "X-linked recessive"}, "unsupported_inheritance_mode"),
        ({"zygosity": "homozygous"}, "unsupported_zygosity"),
        ({"zygosity": "hemizygous"}, "unsupported_zygosity"),
        ({"zygosity": "unknown"}, "unvalidated_zygosity"),
        ({"zygosity": None}, "unvalidated_zygosity"),
        ({"disease": None}, "incomplete_variant_context"),
        ({"inheritance_mode": "  "}, "incomplete_variant_context"),
    ],
    ids=[
        "recessive",
        "recessive HP term",
        "X-linked",
        "homozygous",
        "hemizygous",
        "zygosity unknown",
        "zygosity absent",
        "no disease",
        "no inheritance mode",
    ],
)
def test_a_context_the_model_is_not_configured_for_is_gated(overrides, reason):
    """The model covers heterozygous variants in autosomal dominant disease only."""
    result = assess_ps4_lrcalc(
        _arguments(variant_context=_variant_context(**overrides))
    )
    assert (result["status"], result["reason"]) == ("needs_review", reason)
    assert result["checks"]["context_valid"] is False
    # The model does not apply, so no likelihood is computed for the cohort.
    assert result["cohort_ledger"][0]["diagnostics"] is None
    assert result["aggregation"]["status"] == "blocked"
    assert result["evidence_record"] is None


def test_scene_aliases_of_autosomal_dominant_inheritance_are_accepted():
    """The calculator's spellings of autosomal dominant inheritance all pass the gate."""
    for mode in ("AD", "ad", "HP:0000006", "Autosomal dominant inheritance"):
        result = assess_ps4_lrcalc(
            _arguments(variant_context=_variant_context(inheritance_mode=mode))
        )
        assert result["checks"]["context_valid"] is True, mode
    zygous = assess_ps4_lrcalc(
        _arguments(variant_context=_variant_context(zygosity="Heterozygous "))
    )
    assert zygous["checks"]["context_valid"] is True
    assert zygous["variant_context"]["zygosity"] == "heterozygous"


_MALFORMED = [
    _arguments(cohorts=[_cohort(case_carriers=True)]),
    _arguments(cohorts=[_cohort(case_total=False)]),
    _arguments(cohorts=[_cohort(control_carriers=1.5)]),
    _arguments(cohorts=[_cohort(case_carriers=-1)]),
    _arguments(cohorts=[_cohort(control_carriers=-2)]),
    _arguments(cohorts=[_cohort(case_carriers=11, case_total=10)]),
    _arguments(cohorts=[_cohort(control_carriers=11, control_total=10)]),
    _arguments(cohorts=[_cohort(case_total=0)]),
    _arguments(cohorts=[_cohort(control_total=-10)]),
    _arguments(cohorts=[_cohort(case_total=2**54)]),
    _arguments(cohorts=[_cohort(source_refs=[])]),
    _arguments(cohorts=[_cohort(source_refs=["   "])]),
    _arguments(cohorts=[_cohort(fact_ids=[])]),
    _arguments(cohorts=[_cohort(fact_ids=[""])]),
    _arguments(cohorts=[_cohort(cohort_id="  ")]),
    _arguments(cohorts=[_cohort(cohort_id="dup"), _cohort(cohort_id="dup")]),
    _arguments(cohorts=[]),
    _arguments(target_or_association=True),
    _arguments(target_or_association=1.0),
    _arguments(target_or_association=0.5),
    _arguments(target_or_association=float("nan")),
    _arguments(target_or_association=float("inf")),
    _arguments(target_or_association=10**400),
    _arguments(target_or_non_association=False),
    _arguments(target_or_non_association=0.0),
    _arguments(target_or_non_association=-1.0),
    _arguments(target_or_non_association=float("inf")),
    _arguments(target_or_association=5.0, target_or_non_association=6.0),
    _arguments(target_or_association_rationale="   "),
    _arguments(target_or_association_rationale=None),
]


@pytest.mark.parametrize("arguments", _MALFORMED)
def test_malformed_input_is_a_structural_error(arguments):
    """Booleans, floats, negatives, non-finite or oversized thresholds and empty provenance are rejected."""
    result = assess_ps4_lrcalc(arguments)
    assert result["status"] == "error"
    assert result["error"] and result["error"].strip()
    assert result["reasons"] == [{"code": result["reason"], "detail": result["error"]}]
    assert (result["cohort_ledger"], result["evidence_record"]) == ([], None)
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize(
    "arguments, reason, message",
    [
        (
            _arguments(cohorts=[_cohort(case_carriers=True)]),
            "invalid_cohorts",
            "cohorts[0].case_carriers must be a non-negative integer.",
        ),
        (
            _arguments(cohorts=[_cohort(case_carriers=11, case_total=10)]),
            "invalid_cohorts",
            "cohorts[0].case_carriers must be at most case_total.",
        ),
        (
            _arguments(target_or_association_rationale="   "),
            "invalid_target_or_rationale",
            "target_or_association_rationale must be a non-empty string stating why this target was prespecified.",
        ),
        (
            _arguments(rule_context={"ps4_lrcalc_allowed": True}),
            "invalid_rule_context",
            "rule_context has unexpected field(s): ps4_lrcalc_allowed.",
        ),
        (
            _arguments(score=4),
            "unexpected_fields",
            "arguments has unexpected field(s): score.",
        ),
    ],
)
def test_structural_errors_name_the_field(arguments, reason, message):
    """An error says which field broke the contract, so the caller can repair the input."""
    result = assess_ps4_lrcalc(arguments)
    assert (result["status"], result["reason"], result["error"]) == (
        "error",
        reason,
        message,
    )


def test_the_non_association_target_may_rise_up_to_the_association_target():
    """The paper's attenuation option raises the non-association odds ratio above 1."""
    attenuated = assess_ps4_lrcalc(
        _arguments(target_or_association=5.0, target_or_non_association=4.0)
    )
    reference = _binomial_identity_log_lr(10, 10000, 2, 10000, 5.0, 4.0)
    assert attenuated["aggregation"]["log_lr"] == pytest.approx(reference, abs=1e-9)
    default = assess_ps4_lrcalc(_arguments(target_or_association=5.0))
    assert attenuated["aggregation"]["lr"] < default["aggregation"]["lr"]


def test_the_numerator_and_denominator_are_areas_on_either_side_of_a_boundary():
    """The numerator is the area above one boundary; the denominator, below another.

    With as many case as control non-carriers the likelihood is symmetric, so
    boundaries at 2/3 and 1/3 (target odds ratios 2 and 1/2) enclose equal
    areas. Equal boundaries do not: one boundary splits the likelihood evenly
    only at its median, and the case-enriched default table has more area
    below p = 0.833 than above it.
    """
    balanced = _cohort(case_carriers=10, control_carriers=10)
    mirrored = assess_ps4_lrcalc(
        _arguments(
            cohorts=[balanced], target_or_association=2.0, target_or_non_association=0.5
        )
    )
    assert mirrored["aggregation"]["lr"] == pytest.approx(1.0, abs=1e-12)
    assert (mirrored["status"], mirrored["reason"]) == (
        "not_met",
        "indeterminate_model_evidence",
    )
    equal = assess_ps4_lrcalc(
        _arguments(target_or_association=5.0, target_or_non_association=5.0)
    )
    assert equal["aggregation"]["lr"] == pytest.approx(0.5932466603, rel=1e-9)
    assert equal["aggregation"]["log_lr"] == pytest.approx(
        _binomial_identity_log_lr(10, 10000, 2, 10000, 5.0, 5.0), abs=1e-9
    )
    assert equal["aggregation"]["model_direction"] == "indeterminate"


def test_a_usable_cohort_keeps_its_diagnostics_beside_an_inapplicable_one():
    """One cohort without a denominator blocks the set, not its sibling's own result."""
    result = assess_ps4_lrcalc(
        _arguments(
            cohorts=_pair(case_total=None, control_total=None),
            cohort_overlap=INDEPENDENT,
        )
    )
    usable, blocked = result["cohort_ledger"]
    assert (blocked["evaluated"], blocked["diagnostics"]) == (False, None)
    assert blocked["gate_reasons"] == ["missing_denominator"]
    assert usable["gate_reasons"] == []
    assert usable["evaluated"] is True
    alone = _single(case_carriers=5, control_carriers=1)["diagnostics"]
    assert usable["diagnostics"] == alone
    assert (result["status"], result["reason"]) == (
        "needs_review",
        "missing_denominator",
    )
    assert result["aggregation"]["status"] == "blocked"
    assert result["aggregation"]["log_lr"] is None
    assert result["checks"]["likelihood_occupancy_ok"] is True


# --------------------------------------------------------------------------- #
# 6. Rule eligibility: a CSpec resolution bound to the same scene
# --------------------------------------------------------------------------- #

# A registry entry standing for a panel whose exact Released version has been
# read and found to authorize the method for PS4 at Moderate or Strong, and to
# cap PS4 at Strong. It is synthetic: nothing like it is checked in.
SYNTHETIC_AUTHORIZATION = {
    "method": MODEL_NAME,
    "target_or_association": 5.0,
    "target_or_non_association": 1.0,
    "permitted_strengths": ["Moderate", "Strong"],
    "max_strength": "Strong",
    "citation": "Synthetic EP Specification, PS4 section (synthetic text)",
    "source_location": SYNTHETIC_SPEC_PAGE,
}
GN003 = ("GN003", "3.2", "135640513")
GN003_PAGE = "https://cspec.clinicalgenome.org/cspec/ui/svi/doc/GN003?version=3.2"
GN003_TREE_URL = (
    "https://cspec.genome.network/cspec/File/id/"
    "def954a2-8224-4670-a67a-270b191af1d5/data"
)

SYNTHETIC_PS4_TEXT = (
    "Synthetic EP Specification: PS4_Moderate: case-control evidence weighted "
    "with the panel's own case-control method. PS4_Strong: the same evidence at "
    "a greater weight."
)
# (criterion, the specification text the page shows for it, its visible strengths)
_CRITERIA_ROWS = [
    (
        "PVS1",
        "Synthetic EP Specification: null variant in a gene with loss of function as a disease mechanism.",
        ["Very Strong"],
    ),
    (
        "PS1",
        "Synthetic EP Specification: the same amino acid change as an established pathogenic variant.",
        ["Strong"],
    ),
    ("PS4", SYNTHETIC_PS4_TEXT, ["Moderate", "Strong"]),
    (
        "PM1",
        "Synthetic EP Specification: variant in a mutational hotspot without another explanation.",
        ["Moderate", "Supporting"],
    ),
    (
        "BA1",
        "Synthetic EP Specification: variant more frequent than the disease.",
        ["Stand Alone"],
    ),
    (
        "BS1",
        "Synthetic EP Specification: variant more frequent than expected for the disorder.",
        ["Strong", "Supporting"],
    ),
    (
        "BP4",
        "Synthetic EP Specification: computational evidence suggests no impact on the gene or gene product.",
        ["Supporting"],
    ),
]
# (classification, rows); each row is a list of (count, strength, criteria) terms joined by AND.
_COMBINATION_TABLE = [
    (
        "Pathogenic",
        [
            [
                ("≥1", "Very Strong", "PVS1, PS4_Very Strong"),
                ("≥1", "Strong", "PS1, PS4"),
            ],
            [("≥2", "Strong", "PS1, PS4")],
        ],
    ),
    (
        "Likely Pathogenic",
        [[("1", "Strong", "PS1, PS4"), ("≥1", "Moderate", "PM1, PS4_Moderate")]],
    ),
    ("Benign", [[("1", "Stand Alone", "BA1")]]),
    ("Likely Benign", [[("1", "Strong", "BS1"), ("≥1", "Supporting", "BP4")]]),
]


def _criterion_row(code, specification, strengths):
    tiers = "".join(
        f'<div class="strength-spec cc-item" data-cspec-strength="{strength}"></div>'
        for strength in strengths
    )
    return (
        f'<tr class="criteria-code child" data-cspec-cc-label="{code}">'
        '<td class="strength-specs" colspan="5">'
        '<div class="cc-item instructions-to-use">'
        '<span class="prop">VCEP Specifications:</span>'
        f'<span class="value">{specification}</span></div>{tiers}</td></tr>'
    )


def _combination_panel():
    """The registry's combination markup: inference groups of AND-ed subrules."""
    number = 0
    groups = []
    for classification, rules in _COMBINATION_TABLE:
        rendered = []
        for terms in rules:
            number += 1
            subrules = []
            for count, strength, criteria in terms:
                operator, count_text = (
                    ("≥ ", count[1:]) if count.startswith("≥") else ("", count)
                )
                subrules.append(
                    '<span class="subrule">'
                    f'<span class="operator">{operator}</span>'
                    f'<span class="count">{count_text} </span>'
                    f'<span class="strength">{strength}</span>'
                    f'<span class="ccs">({criteria})</span></span>'
                )
            joined = '<span class="match-operator">AND</span>'.join(subrules)
            rendered.append(f'<div class="rule" id="Rule{number}">{joined}</div>')
        groups.append(
            f'<div class="row inference" data-cspec-inference="{classification}">'
            f'<div class="assertion-title">{classification}</div>'
            + "".join(rendered)
            + "</div>"
        )
    return f'<div id="rules-combinations-panel-{SYNTHETIC_SPEC[2]}">{"".join(groups)}</div>'


def _synthetic_page():
    """A synthetic specification page in the registry's own markup.

    It carries the version container, one rule-set container with the
    criterion text, and the combination panel. It links no document.
    """
    _spec_id, version, rule_set_id = SYNTHETIC_SPEC
    criteria = "".join(_criterion_row(*row) for row in _CRITERIA_ROWS)
    return (
        "<html><body>"
        '<span class="prop-value version"><span class="prop">Version</span> : '
        f'<span class="value">{version}</span></span>'
        f'<div id="ruleSet-{rule_set_id}"><table class="criteria-codes">{criteria}</table>'
        f"{_combination_panel()}</div></body></html>"
    )


def _scene(**overrides):
    """The verified resolution scene of the default variant."""
    return {
        "gene": "TESTGENE",
        "mondo_id": "MONDO:0000001",
        "inheritance_id": "HP:0000006",
        "criterion": None,
        **overrides,
    }


def _seal(directory, material, scene, status, page_url):
    """Write a snapshot whose content address, response and file name agree."""
    canonical = json.dumps(
        material, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    resolution_id = f"cspec_{digest}"
    snapshot = {
        "resolution_id": resolution_id,
        "material_sha256": digest,
        "scene": scene,
        "public_material": material,
        "response": {
            "resolution_status": status,
            "resolution_id": resolution_id,
            **material["identity"],
            "historical": False,
            "current_index_reconfirmed": True,
            "scene": scene,
            "sources": {"official_page": page_url},
            "material_sha256": digest,
        },
    }
    (directory / f"{resolution_id}.json").write_text(json.dumps(snapshot))
    return resolution_id


def _freeze_page(
    directory,
    page,
    scene=None,
    spec=SYNTHETIC_SPEC,
    page_url=SYNTHETIC_OFFICIAL_PAGE,
    real=None,
):
    """Freeze ``page`` as ``ClinGen_resolve_cspec`` does; return the resolution id."""
    spec_id, version, rule_set_id = spec
    scene = _scene() if scene is None else scene
    combination, error = build_combination_material(
        spec_id, version, rule_set_id, page_url, page
    )
    assert error is None, error
    material = {
        "identity": {
            "spec_id": spec_id,
            "version": version,
            "rule_set_id": rule_set_id,
        },
        "scene": scene,
        "resolution_status": "resolved",
        "official_page": {
            "url": page_url,
            "text": page,
            "sha256": hashlib.sha256(page.encode()).hexdigest(),
        },
        "assertion_method": {
            "url": "https://cspec.example/assertion",
            "text": "synthetic public assertion method",
        },
        "attachments": [],
        "combination": combination,
        **attachment_block(page, rule_set_id, page_url, version, real),
    }
    return _seal(directory, material, scene, "resolved", page_url)


def _freeze_no_spec(directory):
    """Freeze an authenticated resolution that found no Released specification."""
    scene = _scene()
    material = {
        "identity": {"spec_id": None, "version": None, "rule_set_id": None},
        "scene": scene,
        "resolution_status": "no_applicable_spec",
    }
    return _seal(directory, material, scene, "no_applicable_spec", None)


def _refreeze(directory, resolution_id, mutate):
    """Re-seal a frozen snapshot after ``mutate(public_material)``; return the new id."""
    snapshot = json.loads((directory / f"{resolution_id}.json").read_text())
    response = snapshot["response"]
    mutate(snapshot["public_material"])
    return _seal(
        directory,
        snapshot["public_material"],
        snapshot["scene"],
        response["resolution_status"],
        response["sources"]["official_page"],
    )


def _claim_method(material):
    material["ps4_method_authorization"] = dict(SYNTHETIC_AUTHORIZATION)


def _link_unverified_document(material):
    material["attachments"] = [
        {"label": "Synthetic decision tree", "required": True, "status": "linked"}
    ]


def _rule_context(resolution_id=None, **overrides):
    """The calculator's ``rule_context`` for the synthetic specification."""
    context = {
        "cspec_lookup_status": "released_spec_found",
        "specification": {
            "id": SYNTHETIC_SPEC[0],
            "version": SYNTHETIC_SPEC[1],
            "source_url": SYNTHETIC_OFFICIAL_PAGE,
            "vcep": "Synthetic public VCEP",
        },
        "applicable_rules_complete": True,
    }
    if resolution_id is not None:
        context["resolution_id"] = resolution_id
    context.update(overrides)
    return context


def _bound(resolution_id, **context):
    """Assess the default cohort (pathogenic, Moderate) against a resolution."""
    return assess_ps4_lrcalc(
        _arguments(rule_context=_rule_context(resolution_id, **context))
    )


@pytest.fixture
def snapshot(tmp_path, monkeypatch):
    """A frozen resolution of the synthetic specification for the default variant."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    return _freeze_page(tmp_path, _synthetic_page())


@pytest.fixture
def synthetic_registry():
    """Lend the checked-in registry one synthetic entry for a test, then restore it."""
    registry = VERIFIED_VCEP_PS4_LRCALC_AUTHORIZATIONS
    saved = dict(registry)
    registry.clear()
    registry[SYNTHETIC_SPEC] = dict(SYNTHETIC_AUTHORIZATION)
    yield registry
    registry.clear()
    registry.update(saved)


def test_the_shipped_registry_authorizes_no_panel():
    """No real panel guidance is invented: the registry ships empty.

    Adding a real entry is a deliberate act that needs the exact Released
    version's own text to have been read; it should replace the first assertion
    below with the source it rests on.
    """
    registry = VERIFIED_VCEP_PS4_LRCALC_AUTHORIZATIONS
    assert registry == {}
    for key, entry in registry.items():
        assert len(key) == 3 and all(isinstance(part, str) and part for part in key)
        assert _verified_authorization(entry), key


def test_a_real_released_specification_without_an_authorization_stays_model_only(
    tmp_path, monkeypatch
):
    """GN003 v3.2 is Released and binds its scene, yet by itself authorizes no record."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    page = (FIXTURE_DIR / "GN003-3.2.html").read_text()
    tree = (FIXTURE_DIR / "PVS1_DecisionTree_PTEN.pdf").read_bytes()
    resolution_id = _freeze_page(
        tmp_path,
        page,
        scene={
            "gene": "PTEN",
            "mondo_id": "MONDO:0017623",
            "inheritance_id": "HP:0000006",
            "criterion": None,
        },
        spec=GN003,
        page_url=GN003_PAGE,
        real={GN003_TREE_URL: tree},
    )
    variant = _variant_context(gene="PTEN", disease="MONDO:0017623")
    specification = {
        "id": GN003[0],
        "version": GN003[1],
        "source_url": GN003_PAGE,
        "vcep": "PTEN",
    }
    result = assess_ps4_lrcalc(
        _arguments(
            variant_context=variant,
            rule_context=_rule_context(resolution_id, specification=specification),
        )
    )
    assert (result["status"], result["reason"]) == (
        "model_only",
        "vcep_method_not_authorized",
    )
    binding = result["rule_authorization"]
    assert (binding["authorized"], binding["spec_id"], binding["version"]) == (
        False,
        "GN003",
        "3.2",
    )
    assert result["aggregation"]["model_strength"] == "Strong"
    assert result["evidence_record"] is None


@pytest.mark.parametrize(
    "arguments, reason",
    [
        (_arguments(authorize_ps4=True), "unexpected_fields"),
        (
            _arguments(variant_context=_variant_context(ps4_authorized=True)),
            "invalid_variant_context",
        ),
        (_arguments(cohorts=[_cohort(ps4_authorized=True)]), "invalid_cohorts"),
        (
            _arguments(
                rule_context=_rule_context(
                    ps4_method_authorization=SYNTHETIC_AUTHORIZATION
                )
            ),
            "invalid_rule_context",
        ),
    ],
    ids=["arguments", "variant_context", "cohort", "rule_context"],
)
def test_no_input_field_can_assert_authorization(arguments, reason):
    """Authorization is not a caller flag: no object of the input has a field for it."""
    result = assess_ps4_lrcalc(arguments)
    assert (result["status"], result["reason"]) == ("error", reason)


def test_a_self_declared_claim_inside_a_valid_snapshot_stays_model_only(
    tmp_path, monkeypatch
):
    """A digest proves a cached object is intact, not that a panel authorized anything."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    resolution_id = _freeze_page(tmp_path, _synthetic_page())
    claimed = _refreeze(tmp_path, resolution_id, _claim_method)
    # The snapshot is exactly as valid as the runtime requires.
    claimed_entry = load_cspec_snapshot(claimed)["public_material"][
        "ps4_method_authorization"
    ]
    assert claimed_entry == SYNTHETIC_AUTHORIZATION
    result = _bound(claimed)
    assert (result["status"], result["reason"]) == (
        "model_only",
        "vcep_method_not_authorized",
    )
    assert result["rule_authorization"]["authorized"] is False
    assert result["evidence_record"] is None


@pytest.mark.parametrize(
    "options, status, reason",
    [
        # What the caller reports about the lookup.
        (
            {
                "context": {
                    "cspec_lookup_status": "no_released_spec",
                    "resolution_id": None,
                }
            },
            "model_only",
            "no_selected_rule",
        ),
        (
            {"context": {"cspec_lookup_status": "unresolved"}},
            "needs_review",
            "cspec_applicability_unresolved",
        ),
        (
            {"context": {"cspec_lookup_status": "failed"}},
            "needs_review",
            "cspec_applicability_unresolved",
        ),
        (
            {"context": {"resolution_id": None}},
            "needs_review",
            "cspec_resolution_missing",
        ),
        (
            {"context": {"resolution_id": "cspec_" + "0" * 64}},
            "needs_review",
            "cspec_resolution_unavailable",
        ),
        (
            {"context": {"resolution_id": "not-a-snapshot"}},
            "needs_review",
            "cspec_resolution_unavailable",
        ),
        # The resolution is bound to a scene other than this variant's.
        (
            {"scene": {"gene": "OTHERGENE"}},
            "needs_review",
            "cspec_scene_binding_mismatch",
        ),
        (
            {"scene": {"mondo_id": "MONDO:0000002"}},
            "needs_review",
            "cspec_scene_binding_mismatch",
        ),
        (
            {"scene": {"inheritance_id": "HP:0000007"}},
            "needs_review",
            "cspec_scene_binding_mismatch",
        ),
        (
            {"scene": {"criterion": "PS1"}},
            "needs_review",
            "cspec_scene_binding_mismatch",
        ),
        # The caller names another specification or version than the resolution.
        (
            {"context": {"specification": {"id": "GN999", "version": "2.0"}}},
            "needs_review",
            "cspec_scene_binding_mismatch",
        ),
        (
            {"context": {"specification": {"id": "GN998", "version": "1.0"}}},
            "needs_review",
            "cspec_scene_binding_mismatch",
        ),
        # The rule's own material is not fully verified.
        (
            {"context": {"applicable_rules_complete": False}},
            "needs_review",
            "incomplete_rule_material",
        ),
        ({"attachments": True}, "needs_review", "incomplete_rule_material"),
        # The resolution is for this scene and complete, but authorizes nothing.
        ({}, "model_only", "vcep_method_not_authorized"),
        (
            {
                "no_spec": True,
                "context": {
                    "cspec_lookup_status": "no_released_spec",
                    "specification": None,
                },
            },
            "model_only",
            "no_applicable_vcep_rule",
        ),
    ],
    ids=[
        "no released spec",
        "lookup unresolved",
        "lookup failed",
        "no resolution id",
        "unknown snapshot",
        "malformed snapshot id",
        "other gene",
        "other disease",
        "other inheritance",
        "other criterion",
        "other version",
        "other specification",
        "incomplete rules",
        "unverified document",
        "not authorized",
        "no applicable spec",
    ],
)
def test_a_rule_that_does_not_authorize_this_scene_leaves_the_model_result(
    tmp_path, monkeypatch, options, status, reason
):
    """Only a complete resolution for this exact scene can go on to authorize."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    if options.get("no_spec"):
        resolution_id = _freeze_no_spec(tmp_path)
    else:
        resolution_id = _freeze_page(
            tmp_path, _synthetic_page(), scene=_scene(**options.get("scene", {}))
        )
        if options.get("attachments"):
            resolution_id = _refreeze(
                tmp_path, resolution_id, _link_unverified_document
            )
    context = dict(options.get("context", {}))
    result = _bound(context.pop("resolution_id", resolution_id), **context)
    assert (result["status"], result["reason"]) == (status, reason)
    assert result["rule_authorization"]["authorized"] is False
    assert (result["evidence_record"], result["recommendation"]["scorable"]) == (
        None,
        False,
    )
    # The model result itself stands in every case.
    assert result["aggregation"]["model_strength"] == "Strong"
    if reason == "no_applicable_vcep_rule":
        assert "None" not in result["rationale"]


# The Supplementary Methods worked example: LR 5.29, EP 2.27.
MODERATE_COHORT = {"case_carriers": 5, "control_carriers": 1}


def _assess(snapshot, **cohort):
    """Assess one cohort under a resolution; ``cohort`` are ``_cohort`` arguments."""
    return assess_ps4_lrcalc(
        _arguments(cohorts=[_cohort(**cohort)], rule_context=_rule_context(snapshot))
    )


def test_a_verified_authorization_for_the_exact_version_yields_a_record(
    snapshot, synthetic_registry
):
    """The record has the calculator's seven keys and cites both of its sources."""
    result = _assess(snapshot)
    assert (result["status"], result["reason"], result["reasons"]) == (
        "met",
        "ps4_authorized",
        [],
    )
    record = result["evidence_record"]
    assert set(record) == EVIDENCE_FIELDS
    assert (record["criterion"], record["status"], record["strength"]) == (
        "PS4",
        "met",
        "Strong",
    )
    assert (
        record["source_refs"] == result["source_refs"] == ["synthetic:series-series_1"]
    )
    assert record["evidence_ids"] == result["fact_ids"] == ["synthetic:fact-series_1"]
    assert record["rule_refs"] == result["rule_refs"]
    assert "Rowlands" in record["rule_refs"][0]
    assert record["rule_refs"][2:] == [SYNTHETIC_OFFICIAL_PAGE, SYNTHETIC_SPEC_PAGE]
    assert "Authorized by GN999 v1.0 (rule set 999000111)" in record["rationale"]
    assert result["rule_authorization"] == {
        "authorized": True,
        "resolution_id": snapshot,
        "spec_id": "GN999",
        "version": "1.0",
        "rule_set_id": "999000111",
        "permitted_strengths": ["Moderate", "Strong"],
        "max_strength": "Strong",
        "capped": False,
        "strength_adjusted": False,
        "detail": "Authorized by GN999 v1.0 (rule set 999000111): "
        + SYNTHETIC_AUTHORIZATION["citation"],
        "rule_refs": [SYNTHETIC_OFFICIAL_PAGE, SYNTHETIC_SPEC_PAGE],
    }
    assert result["recommendation"] == {
        "criterion": "PS4",
        "scorable": True,
        "strength": "Strong",
        "points": 4,
        "model_strength": "Strong",
    }
    json.dumps(result, allow_nan=False)


def test_the_record_is_capped_at_the_authorized_maximum(
    tmp_path, snapshot, synthetic_registry
):
    """A VeryStrong model result is recorded at the registry entry's Strong maximum.

    The cached snapshot here declares a wider authorization. Its digest is
    valid, and it changes nothing: only the checked-in entry is read.
    """
    wider = dict(
        SYNTHETIC_AUTHORIZATION,
        permitted_strengths=["Moderate", "Strong", "VeryStrong"],
        max_strength="VeryStrong",
    )

    def claim_wider(material):
        material["ps4_method_authorization"] = wider

    resolution_id = _refreeze(tmp_path, snapshot, claim_wider)
    result = _assess(
        resolution_id,
        case_carriers=5,
        case_total=1000,
        control_carriers=0,
        control_total=10000,
    )
    assert result["aggregation"]["model_strength"] == "VeryStrong"
    assert (result["status"], result["reason"]) == ("met", "ps4_authorized_capped")
    assert (
        result["evidence_record"]["strength"],
        result["recommendation"]["points"],
    ) == ("Strong", 4)
    binding = result["rule_authorization"]
    assert (
        binding["max_strength"],
        binding["capped"],
        binding["strength_adjusted"],
    ) == ("Strong", True, False)
    assert (
        "capped from model VeryStrong at the specification's Strong maximum"
        in result["evidence_record"]["rationale"]
    )


def test_a_strength_the_specification_does_not_list_steps_down(
    snapshot, synthetic_registry
):
    """Moderate is not offered, so the record takes the nearest permitted strength below it."""
    synthetic_registry[SYNTHETIC_SPEC]["permitted_strengths"] = ["Supporting", "Strong"]
    result = _assess(snapshot, **MODERATE_COHORT)
    assert result["aggregation"]["model_strength"] == "Moderate"
    assert (result["status"], result["reason"]) == ("met", "ps4_authorized_adjusted")
    assert (
        result["evidence_record"]["strength"],
        result["recommendation"]["points"],
    ) == ("Supporting", 1)
    binding = result["rule_authorization"]
    assert (binding["capped"], binding["strength_adjusted"]) == (False, True)
    assert (
        "lowered from model Moderate to Supporting"
        in result["evidence_record"]["rationale"]
    )


def test_a_strength_below_the_authorized_minimum_yields_no_record(
    snapshot, synthetic_registry
):
    """Moderate evidence where only Strong is authorized is no record at all."""
    synthetic_registry[SYNTHETIC_SPEC]["permitted_strengths"] = ["Strong"]
    result = _assess(snapshot, **MODERATE_COHORT)
    assert (result["status"], result["reason"]) == (
        "not_met",
        "below_vcep_minimum_strength",
    )
    assert result["aggregation"]["model_strength"] == "Moderate"
    assert (result["evidence_record"], result["recommendation"]["scorable"]) == (
        None,
        False,
    )


def test_another_target_odds_ratio_than_the_authorized_one_needs_review(
    snapshot, synthetic_registry
):
    """The entry authorizes one prespecified target; another one is not covered by it."""
    synthetic_registry[SYNTHETIC_SPEC]["target_or_association"] = 4.0
    result = _assess(snapshot)
    assert (result["status"], result["reason"]) == (
        "needs_review",
        "target_or_mismatch",
    )
    assert result["rule_authorization"]["authorized"] is True
    assert (result["evidence_record"], result["recommendation"]["scorable"]) == (
        None,
        False,
    )
    assert (
        "4 against non-association 1, not for the prespecified 5 against 1"
        in result["rationale"]
    )


@pytest.mark.parametrize(
    "field, value",
    [
        ("method", "another_method"),
        ("permitted_strengths", []),
        ("permitted_strengths", ["Moderate", "very strong"]),
        ("max_strength", "Strongish"),
        ("max_strength", None),
        ("target_or_association", 1.0),
        ("target_or_non_association", 6.0),
        ("target_or_non_association", 0.0),
        ("citation", "  "),
        ("source_location", None),
    ],
    ids=[
        "other method",
        "no strengths",
        "unknown strength",
        "unknown maximum",
        "no maximum",
        "association target of one",
        "non-association target above association",
        "non-association target of zero",
        "blank citation",
        "no source location",
    ],
)
def test_a_malformed_registry_entry_authorizes_nothing(
    snapshot, synthetic_registry, field, value
):
    """An entry that does not state a complete authorization is not used."""
    synthetic_registry[SYNTHETIC_SPEC][field] = value
    result = _assess(snapshot)
    assert (result["status"], result["reason"]) == (
        "needs_review",
        "vcep_authorization_invalid",
    )
    assert result["rule_authorization"]["authorized"] is False
    assert result["evidence_record"] is None


@pytest.mark.parametrize(
    "key",
    [
        ("GN999", "2.0", "999000111"),
        ("GN999", "1.0", "999000112"),
        ("GN998", "1.0", "999000111"),
    ],
    ids=["other version", "other rule set", "other specification"],
)
def test_an_authorization_for_another_version_does_not_carry_over(
    snapshot, synthetic_registry, key
):
    """An entry belongs to one exact specification, version and rule set, and to no other."""
    synthetic_registry[key] = synthetic_registry.pop(SYNTHETIC_SPEC)
    result = _assess(snapshot)
    assert (result["status"], result["reason"]) == (
        "model_only",
        "vcep_method_not_authorized",
    )
    assert result["evidence_record"] is None


def test_benign_evidence_is_never_coded_even_where_the_method_is_authorized(
    snapshot, synthetic_registry
):
    """The method is authorized for PS4, a pathogenic criterion; benign output stays model-only."""
    result = _assess(snapshot, case_carriers=2, control_carriers=2)
    assert result["aggregation"]["model_strength"] == "Moderate"
    assert result["aggregation"]["model_direction"] == "benign"
    assert (result["status"], result["reason"]) == (
        "model_only",
        "benign_model_evidence_not_coded",
    )
    assert (result["rule_authorization"], result["evidence_record"]) == (None, None)


@pytest.mark.parametrize(
    "arguments, reason",
    [
        (
            {
                "cohorts": [
                    _cohort(
                        case_carriers=1,
                        case_total=30,
                        control_carriers=0,
                        control_total=300000,
                    )
                ],
                "target_or_association": 10.0,
            },
            "single_case_carrier_disallowed",
        ),
        (
            {
                "cohorts": _pair(control_source_id="SYNTHETIC:CONTROLS_A"),
                "cohort_overlap": INDEPENDENT,
            },
            "shared_control_source",
        ),
        (
            {"cohorts": [_cohort(comparability=_comparability(status="unknown"))]},
            "cohort_comparability_unknown",
        ),
    ],
    ids=["one case carrier", "shared controls", "comparability unknown"],
)
def test_a_gate_still_stops_a_record_where_the_method_is_authorized(
    snapshot, synthetic_registry, arguments, reason
):
    """The gates are read before any rule, so an authorization cannot carry a gated result."""
    result = assess_ps4_lrcalc(
        _arguments(rule_context=_rule_context(snapshot), **arguments)
    )
    assert (result["status"], result["reason"]) == ("needs_review", reason)
    assert (result["rule_authorization"], result["evidence_record"]) == (None, None)


# --------------------------------------------------------------------------- #
# 7. The record inside the ACMG calculator
# --------------------------------------------------------------------------- #


def _ev(criterion, status="not_assessed", strength=None, **extra):
    """One record of the calculator's 28-code review."""
    met = status == "met"
    record = {
        "criterion": criterion,
        "status": status,
        "strength": strength,
        "rationale": "synthetic public rule fact" if met else "",
        "source_refs": ["synthetic:public"] if met else [],
        "rule_refs": [f"{SYNTHETIC_OFFICIAL_PAGE}#ruleSet-{SYNTHETIC_SPEC[2]}-{criterion}"] if met else [],
        "evidence_ids": [f"fact-{criterion}"] if met else [],
    }
    from helpers.acmg_sources import source_record

    record.update(extra)
    return source_record(record)


def _classify(snapshot, *records, generic=False):
    """Run the ACMG calculator over a full 28-code review that holds ``records``."""
    evidence = [_ev(code) for code in ALL_CRITERIA]
    for record in records:
        evidence[ALL_CRITERIA.index(record["criterion"])] = record
    rule_context = {"applicable_rules_complete": True, "response_mode": "full"}
    if generic:
        rule_context.update(
            cspec_lookup_status="no_released_spec",
            specification=None,
            combination_method="tavtigian2020",
        )
    else:
        rule_context.update(
            _rule_context(snapshot), combination_method="cspec_combination_v1"
        )
    tool = ClinicalCalculatorTool(
        {
            "name": "ACMG_calculate_classification",
            "fields": {"calculator": "acmg_classification"},
        }
    )
    return tool.run(
        {
            "variant_context": {
                key: value
                for key, value in _variant_context().items()
                if key != "zygosity"
            },
            "rule_context": rule_context,
            "evidence": evidence,
            "blocking_issues": [],
        }
    )["data"]


def test_the_record_scores_in_the_calculator_as_two_strong_criteria(
    snapshot, synthetic_registry
):
    """PS4 Strong with PS1 Strong satisfies the page's '>= 2 Strong (PS1, PS4)' row."""
    ps4 = _assess(snapshot)
    assert ps4["evidence_record"]["strength"] == "Strong"
    data = _classify(snapshot, ps4["evidence_record"], _ev("PS1", "met", "Strong"))
    assert (data["classification_status"], data["classification"]) == (
        "computed",
        "Pathogenic",
    )
    assert [row["terms"] for row in data["combination_matches"]] == [
        [{"minimum": 2, "strength": "Strong", "criteria": ["PS1", "PS4"]}]
    ]


def test_a_capped_record_scores_at_its_capped_strength(snapshot, synthetic_registry):
    """The calculator sees Strong, the strength the authorization capped the record to."""
    ps4 = _assess(
        snapshot,
        case_carriers=5,
        case_total=1000,
        control_carriers=0,
        control_total=10000,
    )
    assert (ps4["reason"], ps4["evidence_record"]["strength"]) == (
        "ps4_authorized_capped",
        "Strong",
    )
    data = _classify(snapshot, ps4["evidence_record"], _ev("PS1", "met", "Strong"))
    assert (data["classification_status"], data["classification"]) == (
        "computed",
        "Pathogenic",
    )
    assert [row["terms"] for row in data["combination_matches"]] == [
        [{"minimum": 2, "strength": "Strong", "criteria": ["PS1", "PS4"]}]
    ]


def test_a_moderate_record_with_ps1_is_likely_pathogenic(snapshot, synthetic_registry):
    """PS4 Moderate with PS1 Strong satisfies the Likely Pathogenic row that names both."""
    ps4 = _assess(snapshot, **MODERATE_COHORT)
    assert ps4["evidence_record"]["strength"] == "Moderate"
    data = _classify(snapshot, ps4["evidence_record"], _ev("PS1", "met", "Strong"))
    assert (data["classification_status"], data["classification"]) == (
        "computed",
        "Likely Pathogenic",
    )
    assert [row["terms"] for row in data["combination_matches"]] == [
        [
            {"minimum": 1, "strength": "Strong", "criteria": ["PS1", "PS4"]},
            {"minimum": 1, "strength": "Moderate", "criteria": ["PM1", "PS4_Moderate"]},
        ]
    ]


@pytest.mark.parametrize("generic", [False, True], ids=["cspec path", "generic path"])
def test_a_fact_shared_with_pp4_is_flagged_as_scored_twice(
    snapshot, synthetic_registry, generic
):
    """The record carries the cohort fact ids, so the calculator can see one fact under two codes."""
    ps4 = _assess(snapshot)
    assert ps4["evidence_record"]["evidence_ids"] == ["synthetic:fact-series_1"]
    pp4 = _ev("PP4", "met", "Supporting", evidence_ids=["synthetic:fact-series_1"])
    data = _classify(snapshot, ps4["evidence_record"], pp4, generic=generic)
    assert (data["classification_status"], data["classification"]) == (
        "needs_review",
        None,
    )
    shared = [
        reason
        for reason in data["review_reasons"]
        if reason["reason"] == "duplicate_scoring_facts"
    ]
    assert len(shared) == 1
    owners = shared[0]["detail"]["shared_evidence_ids"]
    assert {fact: sorted(codes) for fact, codes in owners.items()} == {
        "synthetic:fact-series_1": ["PP4", "PS4"]
    }


def test_a_model_only_result_gives_the_calculator_nothing_to_score(snapshot):
    """Without an authorization there is no record, so PS4 is simply not met."""
    ps4 = _assess(snapshot)
    assert (ps4["status"], ps4["evidence_record"]) == ("model_only", None)
    data = _classify(snapshot, _ev("PS1", "met", "Strong"))
    assert (data["classification_status"], data["classification"]) == (
        "needs_review",
        None,
    )
    assert data["review_reasons"][0]["reason"] == "no_combination_rule_matched"


# --------------------------------------------------------------------------- #
# 8. Numeric stability
# --------------------------------------------------------------------------- #


def _assess_counts(
    case_carriers, case_total, control_carriers, control_total, or_assoc
):
    return assess_ps4_lrcalc(
        _arguments(
            cohorts=[
                _cohort(
                    case_carriers=case_carriers,
                    case_total=case_total,
                    control_carriers=control_carriers,
                    control_total=control_total,
                )
            ],
            target_or_association=or_assoc,
        )
    )


@pytest.mark.parametrize(
    "counts, or_assoc, status",
    [
        ((500, 10000, 1, 10**6), 10.0, "overflow"),
        ((1, 10**5, 500, 10**5), 10.0, "underflow"),
    ],
    ids=["overflow", "underflow"],
)
def test_a_likelihood_ratio_beyond_float64_is_reported_not_lost(
    counts, or_assoc, status
):
    """When the LR itself cannot be held, the receipt carries logLR and says so."""
    case_carriers, case_total, control_carriers, control_total = counts
    result = _assess_counts(
        case_carriers, case_total, control_carriers, control_total, or_assoc
    )
    aggregate = result["aggregation"]
    assert (aggregate["lr_status"], aggregate["lr"]) == (status, None)
    reference = _binomial_identity_log_lr(
        case_carriers, case_total, control_carriers, control_total, or_assoc
    )
    assert aggregate["log_lr"] == pytest.approx(reference, rel=1e-12)
    assert math.isfinite(aggregate["log_lr"])
    assert math.isfinite(aggregate["evidence_points"])
    mantissa, exponent = aggregate["lr_display"].split(" x 10^")
    assert round(10 ** (aggregate["log10_lr"] - int(exponent)), 3) == float(mantissa)
    assert math.copysign(1, int(exponent)) == math.copysign(1, aggregate["log_lr"])
    assert aggregate["model_strength"] == "VeryStrong"
    assert result["cohort_ledger"][0]["diagnostics"]["lr_status"] == status
    json.dumps(result, allow_nan=False)


def test_the_aggregate_is_added_in_log_space():
    """Two representable likelihood ratios whose product is beyond float64."""
    counts = {
        "case_carriers": 100,
        "case_total": 10000,
        "control_carriers": 1,
        "control_total": 10**6,
    }
    cohorts = [
        _cohort(
            cohort_id="large_a",
            case_source_id="synthetic:cases_a",
            control_source_id="synthetic:controls_a",
            **counts,
        ),
        _cohort(
            cohort_id="large_b",
            case_source_id="synthetic:cases_b",
            control_source_id="synthetic:controls_b",
            **counts,
        ),
    ]
    result = assess_ps4_lrcalc(
        _arguments(
            cohorts=cohorts, cohort_overlap=INDEPENDENT, target_or_association=10.0
        )
    )
    ledger = [entry["diagnostics"] for entry in result["cohort_ledger"]]
    assert [entry["lr_status"] for entry in ledger] == [
        "representable",
        "representable",
    ]
    aggregate = result["aggregation"]
    assert (aggregate["status"], aggregate["lr_status"]) == ("aggregated", "overflow")
    assert aggregate["log_lr"] == pytest.approx(
        math.fsum(entry["log_lr"] for entry in ledger), rel=1e-12
    )
    assert aggregate["log_lr"] > math.log(sys.float_info.max)
    assert aggregate["evidence_points"] == pytest.approx(
        aggregate["log_lr"] / math.log(2.08), rel=1e-12
    )
    json.dumps(result, allow_nan=False)


def test_a_boundary_that_rounds_to_one_is_still_integrated_exactly():
    """p(OR = 1e8) over 10**12 cases rounds to 1.0; the area above it is not zero.

    Quadrature over that interval has nothing to measure (its width is zero as
    a float), which is why the module integrates in log space.
    """
    counts, or_assoc = (5, 10**12, 1, 10), 10.0**8
    result = _assess_counts(*counts, or_assoc)
    aggregate = result["aggregation"]
    assert result["cohort_ledger"][0]["diagnostics"]["p_association"] == 1.0
    assert (aggregate["lr_status"], aggregate["model_direction"]) == (
        "representable",
        "benign",
    )
    assert aggregate["log_lr"] == pytest.approx(-84.66443212735597, abs=1e-9)
    assert aggregate["log_lr"] == pytest.approx(
        _binomial_identity_log_lr(*counts, or_assoc), abs=1e-9
    )
    with pytest.raises(ValueError):
        _quadrature_log_lr(*counts, or_assoc)


def test_a_comparison_outside_the_likelihood_space_is_flagged():
    """Rowlands 2024: both hypotheses can sit where the data leave almost no likelihood."""
    result = _assess_counts(250, 10000, 100, 10000, 5.0)
    diagnostics = result["cohort_ledger"][0]["diagnostics"]
    assert diagnostics["likelihood_occupancy"] == pytest.approx(2.18e-08, rel=1e-2)
    assert result["warnings"] == ["low_likelihood_space_occupancy"]
    assert result["checks"]["likelihood_occupancy_ok"] is False
    # A caution, not a gate: the ratio is still computed and still exact.
    assert (result["status"], result["aggregation"]["lr_status"]) == (
        "model_only",
        "representable",
    )
    assert result["aggregation"]["log_lr"] == pytest.approx(
        _binomial_identity_log_lr(250, 10000, 100, 10000, 5.0), rel=1e-12
    )
    assert assess_ps4_lrcalc(_arguments())["checks"]["likelihood_occupancy_ok"] is True


@pytest.mark.parametrize(
    "row",
    [
        (10, 10000, 2, 10000, 5.0),
        (5, 10000, 1, 10000, 5.0),
        (2, 300, 20, 300000, 10.0),
        (250, 10000, 100, 10000, 5.0),
        (2, 10000, 10, 10000, 5.0),
    ],
    ids=[
        "table 2 row 1",
        "supplementary worked example",
        "table 4 row 14",
        "low occupancy",
        "table 3 row 11",
    ],
)
def test_the_two_areas_agree_with_direct_quadrature(row):
    """Where the areas are large enough to integrate directly, they match."""
    case_carriers, case_total, control_carriers, control_total, or_assoc = row
    result = _assess_counts(
        case_carriers, case_total, control_carriers, control_total, or_assoc
    )
    assert result["aggregation"]["log_lr"] == pytest.approx(
        _quadrature_log_lr(
            case_carriers, case_total, control_carriers, control_total, or_assoc
        ),
        rel=1e-11,
    )


# --------------------------------------------------------------------------- #
# 9. The optional dependency
# --------------------------------------------------------------------------- #


def test_without_scipy_the_module_loads_and_names_the_extra_to_install(monkeypatch):
    """SciPy is imported only when an assessment runs, and its absence is a clear error.

    SciPy is installed here; its absence is simulated with the standard marker
    for a module whose import failed, and the module is loaded afresh.
    """
    path = Path(assess_ps4_lrcalc.__code__.co_filename)
    for name in ("scipy", "scipy.special"):
        monkeypatch.setitem(sys.modules, name, None)
    spec = importlib.util.spec_from_file_location(
        "tooluniverse._ps4_without_scipy", path
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # importing the module needs no SciPy
    for arguments in (_arguments(), _arguments(score=4)):
        result = module.assess_ps4_lrcalc(arguments)
        assert (result["status"], result["reason"]) == ("error", "missing_dependency")
        assert result["missing_dependency"] == {
            "package": "scipy",
            "extra": "acmg-ps4",
            "install_hint": "pip install 'tooluniverse[acmg-ps4]'",
        }
        assert "SciPy is required" in result["error"]
        assert "[acmg-ps4]" in result["error"]
        assert (result["cohort_ledger"], result["evidence_record"]) == ([], None)
        json.dumps(result, allow_nan=False)
