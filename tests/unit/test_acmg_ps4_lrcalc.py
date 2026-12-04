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

import builtins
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
