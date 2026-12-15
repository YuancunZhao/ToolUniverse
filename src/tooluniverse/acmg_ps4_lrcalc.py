"""Standalone PS4-LRCalc numerical model and VCEP rule-eligibility assessor.

Implements the published standard model of Rowlands et al. (2024), "The
PS4-likelihood ratio calculator: flexible allocation of evidence weighting for
case-control data in variant classification", J Med Genet 2024;61:983-991
(doi:10.1136/jmg-2024-110034; PMC11503184), and its online Supplementary
Methods. Every row of the paper's Tables 2-4 is reproduced by its tests.

The model:

- The background odds of being a case among non-carriers are
  ``n_case_noncarriers / n_control_noncarriers``. Scaling them by an odds
  ratio ``theta`` gives the probability ``p(theta) = theta * n_case_noncarriers
  / (theta * n_case_noncarriers + n_control_noncarriers)``.
- With ``k`` case carriers and ``m`` control carriers the binomial likelihood
  of ``p`` is ``p^k * (1 - p)^m``.
- The likelihood of association is the area under that curve over
  ``[p(OR_assoc), 1]``; of non-association, over ``[0, p(OR_nonassoc)]``. The
  likelihood ratio is the ratio of the two areas, and neither area is divided
  by the width of its interval. The binomial coefficient cancels.
- Everything is evaluated in log space. ``scipy.special`` (the optional
  ``acmg-ps4`` extra, imported lazily) supplies the incomplete beta function
  for the areas, and a continued fraction evaluates a tail directly when that
  function would underflow.
- Exponent points are ``log_2.08(LR)``. The model strength is read from the
  unrounded exponent points at the 1 / 2 / 4 / 8 cutoffs in both directions.

A pathogenic-direction result becomes a PS4 evidence record for the ACMG
calculator only when an authenticated, complete CSpec resolution matches the
variant's gene, disease and inheritance and its exact
``(spec_id, version, rule_set_id)`` has a checked-in entry in
``VERIFIED_VCEP_PS4_LRCALC_AUTHORIZATIONS``. Nothing in the input, and nothing
a cached snapshot declares about itself, can authorize a record.
Benign-direction output is never coded as an ACMG criterion.
"""

import math
import sys
from typing import Any

from .cspec_calculator_runtime import (
    validate_resolution_scene,
    verify_attachment_material,
)
from .cspec_runtime import _inheritance, load_cspec_snapshot

MODEL_NAME = "ps4_lrcalc_standard_v1"
OPTIONAL_EXTRA_NAME = "acmg-ps4"
EP_LOG_BASE = 2.08
_LN_208 = math.log(EP_LOG_BASE)
_LN_10 = math.log(10.0)
_MAX_LOG_FLOAT = math.log(sys.float_info.max)
_MIN_LOG_FLOAT = math.log(sys.float_info.min)
# Rowlands et al. flag two situations for caution: a comparison whose two
# hypotheses together occupy a minuscule share of the likelihood space, and
# zero case observations in a case series far smaller than its control series.
_LOW_OCCUPANCY_LOG = math.log(0.05)
_UNBALANCED_RATIO = 10
# Larger counts and odds ratios are not held exactly as float64.
_EXACT_INTEGER = 2**53
_AD_INHERITANCE_ID = "HP:0000006"
_HETEROZYGOUS = "heterozygous"

_ROWLANDS_REF = (
    "Rowlands et al., J Med Genet 2024;61:983-991 "
    "(doi:10.1136/jmg-2024-110034; PMC11503184)"
)
_TAVTIGIAN_REF = (
    "Tavtigian et al., Hum Mutat 2020;41:1734-1737 (doi:10.1002/humu.24088)"
)

# Strength as the calculator spells it: its rank and its evidence points.
_STRENGTH_RANK = {"Supporting": 0, "Moderate": 1, "Strong": 2, "VeryStrong": 3}
_STRENGTH_POINTS = {"Supporting": 1, "Moderate": 2, "Strong": 4, "VeryStrong": 8}
# (exponent-point cutoff, strength, points), checked from the top down.
_EP_LADDER = (
    (8.0, "VeryStrong", 8),
    (4.0, "Strong", 4),
    (2.0, "Moderate", 2),
    (1.0, "Supporting", 1),
)

# The only way a pathogenic model result becomes a scorable PS4 record.
#
# Each key is the exact (spec_id, version, rule_set_id) of a Released ClinGen
# VCEP specification whose own text for that version explicitly authorizes
# this method, and each value states what it authorizes:
#   method                     MODEL_NAME
#   target_or_association      the association target odds ratio it prescribes
#   target_or_non_association  its non-association target odds ratio (normally 1)
#   permitted_strengths        the PS4 strengths it allows under this method
#   max_strength               the cap it places on PS4
#   citation                   where, in that exact version, it says so
#   source_location            the version-bound address of that text
# An entry may be added only after that text has been read and confirmed. A
# caller assertion, a method string, or a field inside a cached snapshot is
# not evidence of authorization. The registry ships empty: no real panel
# guidance is invented here.
VERIFIED_VCEP_PS4_LRCALC_AUTHORIZATIONS: dict[tuple[str, str, str], dict[str, Any]] = {}

_LIMITATIONS = (
    (
        "Only the published standard model is implemented: no confidence-interval "
        "adjustment of the target odds ratios and no adjustment for family-history "
        "enrichment of the case series."
    ),
    "Configured only for heterozygous variants in autosomal dominant disease.",
    "Summary counts do not model variable age-related penetrance.",
    (
        "Benign-direction output is model evidence only; it is never coded as an "
        "ACMG benign criterion."
    ),
    (
        "A scorable PS4 record needs a checked-in verified authorization for the "
        "exact specification version; its continuous exponent points are then "
        "mapped onto the calculator's discrete strength ladder."
    ),
    (
        "The verified authorization registry is empty, so every pathogenic result "
        "is model-only until a Released VCEP version is confirmed to authorize "
        "this method."
    ),
)


# --------------------------------------------------------------------------- #
# Numerical kernel
# --------------------------------------------------------------------------- #


class _MissingSciPyError(RuntimeError):
    """SciPy is not installed; the optional ``acmg-ps4`` extra provides it."""


def _load_scipy_special():
    """Import ``scipy.special`` lazily, so the module loads without SciPy."""
    try:
        from scipy.special import betainc, betaln
    except Exception as exc:
        message = (
            "SciPy is required for the PS4-LRCalc evaluation. Install the optional "
            f"'{OPTIONAL_EXTRA_NAME}' extra, for example: "
            f"pip install 'tooluniverse[{OPTIONAL_EXTRA_NAME}]'."
        )
        raise _MissingSciPyError(message) from exc
    return betainc, betaln


def _log_beta_tail(a, b, x, log_x, log_1_minus_x, betaln) -> float:
    """``log(I_x(a, b))`` for ``x < (a + 1) / (a + b + 2)``, however small.

    The modified Lentz evaluation of the continued fraction for the incomplete
    beta function, with its front factor assembled in log space.
    """
    front = a * log_x + b * log_1_minus_x - math.log(a) - float(betaln(a, b))
    if x <= 0.0:
        # x underflowed float64 while its log is finite; the fraction is 1.
        return front
    tiny = 1e-300
    c = 1.0
    d = 1.0 - (a + b) * x / (a + 1.0)
    if abs(d) < tiny:
        d = tiny
    d = 1.0 / d
    h = d
    for m in range(1, 10000):
        m2 = 2 * m
        for numerator, denominator in (
            (m * (b - m) * x, (a - 1.0 + m2) * (a + m2)),
            (-(a + m) * (a + b + m) * x, (a + m2) * (a + 1.0 + m2)),
        ):
            term = numerator / denominator
            d = 1.0 + term * d
            if abs(d) < tiny:
                d = tiny
            d = 1.0 / d
            c = 1.0 + term / c
            if abs(c) < tiny:
                c = tiny
            delta = d * c
            h *= delta
        if abs(delta - 1.0) < 1e-15:
            break
    return front + math.log(h)


def _log_incomplete_beta(a, b, x, one_minus_x, log_x, log_1_minus_x, betainc, betaln):
    """``log(I_x(a, b))``, accurate from the far left tail up to ``x`` = 1.

    ``x``, ``1 - x`` and both of their logs come from the caller, so a
    probability that rounds to 1.0 or 0.0 in float64 still enters exactly.
    """
    if log_x == -math.inf:
        return -math.inf
    if log_1_minus_x == -math.inf:
        return 0.0
    if x < (a + 1.0) / (a + b + 2.0):
        value = float(betainc(a, b, x))
        if value > 1e-250:
            return math.log(value)
        return _log_beta_tail(a, b, x, log_x, log_1_minus_x, betaln)
    # I_x(a, b) = 1 - I_{1-x}(b, a): evaluate the small side, the complement.
    log_complement = _log_beta_tail(b, a, one_minus_x, log_1_minus_x, log_x, betaln)
    if log_complement < -40.0:
        return -math.exp(log_complement)  # log(1 - eps) is -eps to full precision
    return math.log1p(-math.exp(log_complement))


def _probability(log_odds: float) -> tuple[float, float, float, float]:
    """``(p, 1 - p, log p, log 1-p)`` of a probability given by its log odds."""
    if log_odds >= 0.0:
        log_p = -math.log1p(math.exp(-log_odds))
        log_q = log_p - log_odds
    else:
        log_q = -math.log1p(math.exp(log_odds))
        log_p = log_q + log_odds
    return math.exp(log_p), math.exp(log_q), log_p, log_q


def _log_sum(log_a: float, log_b: float) -> float:
    """``log(exp(log_a) + exp(log_b))``."""
    if log_a == -math.inf:
        return log_b
    if log_b == -math.inf:
        return log_a
    if log_a < log_b:
        log_a, log_b = log_b, log_a
    return log_a + math.log1p(math.exp(log_b - log_a))


def _likelihood_model(or_assoc: float, or_null: float, betainc, betaln):
    """A function from one cohort's counts to its two log likelihood areas.

    With ``a = case_carriers + 1`` and ``b = control_carriers + 1`` the beta
    shape parameters, the area over ``[p_assoc, 1]`` is ``B(a, b) *
    I_{1-p_assoc}(b, a)`` and the area over ``[0, p_null]`` is ``B(a, b) *
    I_{p_null}(a, b)``. Their ratio is the likelihood ratio; the common factor
    ``B(a, b)``, like the binomial coefficient, cancels.
    """

    def areas(case_carriers, control_carriers, case_noncarriers, control_noncarriers):
        background = math.log(case_noncarriers) - math.log(control_noncarriers)
        p_assoc, q_assoc, log_p, log_q = _probability(math.log(or_assoc) + background)
        p_null, q_null, log_p_null, log_q_null = _probability(
            math.log(or_null) + background
        )
        a, b = case_carriers + 1.0, control_carriers + 1.0
        log_assoc = _log_incomplete_beta(
            b, a, q_assoc, p_assoc, log_q, log_p, betainc, betaln
        )
        log_null = _log_incomplete_beta(
            a, b, p_null, q_null, log_p_null, log_q_null, betainc, betaln
        )
        return {
            # The probabilities a carrier is a case at each target odds ratio:
            # the bounds of the two intervals the areas are taken over.
            "p_association": p_assoc,
            "p_non_association": p_null,
            "log_likelihood_association": log_assoc,
            "log_likelihood_non_association": log_null,
            # The share of the likelihood space the two hypotheses occupy.
            "log_likelihood_occupancy": min(0.0, _log_sum(log_assoc, log_null)),
            "log_lr": log_assoc - log_null,
        }

    return areas


def _represent_lr(log_lr: float) -> dict[str, Any]:
    """The likelihood ratio with its float64 representability stated.

    ``lr_status`` is ``representable`` when ``lr`` holds a normal float64;
    otherwise it is ``overflow`` or ``underflow`` and ``lr`` is null.
    ``lr_display`` and ``log10_lr`` carry the value in every case.
    """
    log10_lr = log_lr / _LN_10
    if _MIN_LOG_FLOAT <= log_lr <= _MAX_LOG_FLOAT:
        lr = math.exp(log_lr)
        return {
            "lr": lr,
            "lr_status": "representable",
            "lr_display": f"{lr:.6g}",
            "log10_lr": log10_lr,
        }
    exponent = math.floor(log10_lr)
    status = "overflow" if log_lr > 0 else "underflow"
    display = f"{10.0 ** (log10_lr - exponent):.3f} x 10^{exponent}"
    return {
        "lr": None,
        "lr_status": status,
        "lr_display": display,
        "log10_lr": log10_lr,
    }


def _model_strength(ep: float) -> tuple[str, str | None, int]:
    """Direction, strength and calculator points of unrounded exponent points."""
    for cutoff, strength, points in _EP_LADDER:
        if ep >= cutoff:
            return "pathogenic", strength, points
        if ep <= -cutoff:
            return "benign", strength, -points
    return "indeterminate", None, 0


def _outcome(log_lr: float) -> dict[str, Any]:
    """Everything the model derives from one log likelihood ratio."""
    ep = log_lr / _LN_208
    direction, strength, tier_points = _model_strength(ep)
    return {
        **_represent_lr(log_lr),
        "log_lr": log_lr,
        "evidence_points": ep,
        "model_direction": direction,
        "model_strength": strength,
        "model_tier_points": tier_points,
    }


# --------------------------------------------------------------------------- #
# Input contract
# --------------------------------------------------------------------------- #


class _InvalidInput(ValueError):
    """A structural input error; ``reason`` names the rejected part of the input."""

    def __init__(self, reason: str, detail: str):
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _text_or_null(value: Any) -> bool:
    return value is None or isinstance(value, str)


def _text_list(value: Any) -> bool:
    return (
        isinstance(value, list) and bool(value) and all(_text(item) for item in value)
    )


def _integer(value: Any, minimum: int = 0) -> bool:
    """A JSON integer of at least ``minimum``. ``True`` is an ``int``, not a count."""
    return type(value) is int and minimum <= value <= _EXACT_INTEGER


def _integer_or_null(value: Any) -> bool:
    return value is None or _integer(value, 1)


def _number(value: Any) -> bool:
    """A finite JSON number. Booleans, NaN and infinities are not numbers."""
    if type(value) is int:
        return abs(value) <= _EXACT_INTEGER
    return type(value) is float and math.isfinite(value)


def _checks(reason: str, where: str):
    """A ``check(condition, requirement, *keys)`` raising ``_InvalidInput``.

    The message reads ``<where>.<keys> must be <requirement>.``
    """

    def check(condition: bool, requirement: str, *keys: str) -> None:
        if not condition:
            field = ".".join((where, *keys))
            raise _InvalidInput(reason, f"{field} must be {requirement}.")

    return check


def _object(
    value: Any, allowed: frozenset[str], reason: str, where: str
) -> dict[str, Any]:
    """The object at ``where``, with no key outside ``allowed``."""
    _checks(reason, where)(isinstance(value, dict), "an object")
    unexpected = ", ".join(sorted(map(str, set(value) - allowed)))
    if unexpected:
        raise _InvalidInput(reason, f"{where} has unexpected field(s): {unexpected}.")
    return value


def _clean_list(items: list) -> list:
    return list(dict.fromkeys(item.strip() for item in items))


_ARGUMENT_KEYS = frozenset(
    {
        "variant_context",
        "target_or_association",
        "target_or_association_rationale",
        "target_or_non_association",
        "cohorts",
        "cohort_overlap",
        "rule_context",
    }
)
_VARIANT_KEYS = frozenset(
    {
        "variant",
        "gene",
        "disease",
        "inheritance_mode",
        "zygosity",
        "genomic_id",
        "reference_genome",
    }
)
_COHORT_KEYS = frozenset(
    {
        "cohort_id",
        "case_carriers",
        "case_total",
        "control_carriers",
        "control_total",
        "case_source_id",
        "control_source_id",
        "phenotype",
        "provenance",
        "comparability",
        "ascertainment",
    }
)
_PROVENANCE_KEYS = frozenset({"source_refs", "fact_ids"})
_PHENOTYPE_KEYS = frozenset({"case_definition", "matches_variant_context_disease"})
_RULE_CONTEXT_KEYS = frozenset(
    {
        "resolution_id",
        "specification",
        "applicable_rules_complete",
        "cspec_lookup_status",
    }
)
_COUNT_KEYS = ("case_carriers", "case_total", "control_carriers", "control_total")
_CARRIER_AND_TOTAL = (
    ("case_carriers", "case_total"),
    ("control_carriers", "control_total"),
)
# An applicability statement: the status that lets a cohort be used, and the
# gate raised by every other status.
_STATEMENTS = {
    "comparability": (
        "confirmed",
        {
            "incompatible": "cohort_comparability_incompatible",
            "unknown": "cohort_comparability_unknown",
        },
    ),
    "ascertainment": (
        "independent",
        {
            "enriched": "ascertainment_enriched_unadjusted",
            "unknown": "ascertainment_unknown",
        },
    ),
}
_OVERLAP_STATUSES = frozenset({"independent", "overlapping", "unknown"})
_CSPEC_LOOKUP_STATUSES = frozenset(
    {"released_spec_found", "no_released_spec", "unresolved", "failed"}
)


def _validate_variant_context(value: Any) -> dict[str, Any]:
    """The calculator's variant context, plus the zygosity the model is set up for."""
    check = _checks("invalid_variant_context", "variant_context")
    context = _object(
        value, _VARIANT_KEYS, "invalid_variant_context", "variant_context"
    )
    for key in ("variant", "gene"):
        check(_text(context.get(key)), "a non-empty string", key)
    for key in ("disease", "inheritance_mode", "zygosity"):
        check(_text_or_null(context.get(key)), "a string or null", key)
    for key in ("genomic_id", "reference_genome"):
        check(key not in context or _text(context[key]), "non-empty when supplied", key)
    normalized = {
        key: part.strip() if isinstance(part, str) else None
        for key, part in context.items()
    }
    normalized["gene"] = normalized["gene"].upper()
    normalized["zygosity"] = (normalized["zygosity"] or "").casefold() or None
    return normalized


def _validate_thresholds(arguments: dict[str, Any]) -> dict[str, Any]:
    """The two prespecified hypotheses. The association target needs a rationale."""
    assoc = _checks("invalid_target_or_association", "target_or_association")
    null = _checks("invalid_target_or_non_association", "target_or_non_association")
    why = _checks("invalid_target_or_rationale", "target_or_association_rationale")
    or_assoc = arguments.get("target_or_association")
    or_null = arguments.get("target_or_non_association", 1.0)
    stated = arguments.get("target_or_association_rationale")
    assoc(_number(or_assoc) and or_assoc > 1.0, "a finite number greater than 1")
    null(
        _number(or_null) and 0.0 < or_null <= or_assoc,
        "above 0 and at most target_or_association",
    )
    why(_text(stated), "a non-empty string stating why this target was prespecified")
    return {
        "target_or_association": float(or_assoc),
        "target_or_association_rationale": stated.strip(),
        "target_or_non_association": float(or_null),
    }


def _validate_statement(
    cohort: dict[str, Any], name: str, where: str, extra: set
) -> dict[str, Any]:
    """A cohort's comparability or ascertainment statement, shape-checked."""
    at = f"{where}.{name}"
    check = _checks(f"invalid_{name}", at)
    allowed_keys = {"status", "justification"} | extra
    statement = _object(cohort.get(name), allowed_keys, f"invalid_{name}", at)
    passing, blocked = _STATEMENTS[name]
    allowed = sorted({passing, *blocked})
    check(statement.get("status") in allowed, f"one of {allowed}", "status")
    check(
        _text_or_null(statement.get("justification")),
        "a string or null",
        "justification",
    )
    return statement


def _validate_cohort(value: Any, where: str, used_ids: set) -> dict[str, Any]:
    """One case-control series with its provenance and applicability statements."""
    check = _checks("invalid_cohorts", where)
    cohort = _object(value, _COHORT_KEYS, "invalid_cohorts", where)
    for key in ("cohort_id", "case_source_id", "control_source_id"):
        check(_text(cohort.get(key)), "a non-empty string", key)
    cohort_id = cohort["cohort_id"].strip()
    check(cohort_id not in used_ids, f"unique; {cohort_id!r} repeats", "cohort_id")
    used_ids.add(cohort_id)
    for carriers, total in _CARRIER_AND_TOTAL:
        check(_integer(cohort.get(carriers)), "a non-negative integer", carriers)
        check(_integer_or_null(cohort[total]), "a positive integer or null", total)
        if cohort[total] is not None:
            check(cohort[carriers] <= cohort[total], f"at most {total}", carriers)
    at = f"{where}.provenance"
    provenance = _object(
        cohort.get("provenance"), _PROVENANCE_KEYS, "invalid_provenance", at
    )
    check_provenance = _checks("invalid_provenance", at)
    for key in ("source_refs", "fact_ids"):
        check_provenance(
            _text_list(provenance.get(key)),
            "a non-empty list of non-blank strings",
            key,
        )
    at = f"{where}.phenotype"
    phenotype = _object(
        cohort.get("phenotype"), _PHENOTYPE_KEYS, "invalid_phenotype", at
    )
    check_phenotype = _checks("invalid_phenotype", at)
    case_definition = phenotype.get("case_definition")
    matching = phenotype.get("matches_variant_context_disease")
    check_phenotype(_text(case_definition), "a non-empty string", "case_definition")
    check_phenotype(
        type(matching) is bool, "a boolean", "matches_variant_context_disease"
    )
    comparability = _validate_statement(
        cohort, "comparability", where, {"denominators_verified"}
    )
    ascertainment = _validate_statement(cohort, "ascertainment", where, set())
    check_comparability = _checks("invalid_comparability", f"{where}.comparability")
    verified = comparability.get("denominators_verified")
    check_comparability(type(verified) is bool, "a boolean", "denominators_verified")
    return {
        "cohort_id": cohort_id,
        **{key: cohort[key] for key in _COUNT_KEYS},
        "case_source_id": cohort["case_source_id"].strip(),
        "control_source_id": cohort["control_source_id"].strip(),
        "phenotype": {
            "case_definition": case_definition.strip(),
            "matches_variant_context_disease": matching,
        },
        "provenance": {
            key: _clean_list(provenance[key]) for key in ("source_refs", "fact_ids")
        },
        "comparability": dict(comparability),
        "ascertainment": dict(ascertainment),
    }


def _validate_cohorts(value: Any) -> list[dict[str, Any]]:
    check = _checks("invalid_cohorts", "cohorts")
    check(isinstance(value, list) and bool(value), "a non-empty list of cohort objects")
    used_ids: set = set()
    return [
        _validate_cohort(item, f"cohorts[{index}]", used_ids)
        for index, item in enumerate(value)
    ]


def _validate_overlap(value: Any) -> dict[str, Any] | None:
    """The caller's statement of whether the cohorts share individuals."""
    if value is None:
        return None
    check = _checks("invalid_cohort_overlap", "cohort_overlap")
    overlap = _object(
        value, {"status", "justification"}, "invalid_cohort_overlap", "cohort_overlap"
    )
    check(
        overlap.get("status") in _OVERLAP_STATUSES,
        f"one of {sorted(_OVERLAP_STATUSES)}",
        "status",
    )
    check(
        _text_or_null(overlap.get("justification")), "a string or null", "justification"
    )
    return overlap


def _validate_rule_context(value: Any) -> dict[str, Any] | None:
    """The calculator's ``rule_context``. None of its fields can assert authorization."""
    if value is None:
        return None
    check = _checks("invalid_rule_context", "rule_context")
    context = _object(value, _RULE_CONTEXT_KEYS, "invalid_rule_context", "rule_context")
    complete = context.get("applicable_rules_complete", True)
    check(type(complete) is bool, "a boolean", "applicable_rules_complete")
    lookups = _CSPEC_LOOKUP_STATUSES | {None}
    check(
        context.get("cspec_lookup_status") in lookups,
        f"one of {sorted(_CSPEC_LOOKUP_STATUSES)}, or absent",
        "cspec_lookup_status",
    )
    check(
        _text_or_null(context.get("resolution_id")), "a string or null", "resolution_id"
    )
    specification = context.get("specification")
    check(
        specification is None or isinstance(specification, dict),
        "an object or null",
        "specification",
    )
    return context


def _validate(arguments: Any) -> dict[str, Any]:
    """The whole input contract, normalized. Raises :class:`_InvalidInput`."""
    _checks("invalid_arguments", "arguments")(isinstance(arguments, dict), "an object")
    _object(arguments, _ARGUMENT_KEYS, "unexpected_fields", "arguments")
    return {
        "variant_context": _validate_variant_context(arguments.get("variant_context")),
        "thresholds": _validate_thresholds(arguments),
        "cohorts": _validate_cohorts(arguments.get("cohorts")),
        "cohort_overlap": _validate_overlap(arguments.get("cohort_overlap")),
        "rule_context": _validate_rule_context(arguments.get("rule_context")),
    }


def _statement_gate(name: str, statement: dict[str, Any]) -> str | None:
    """The gate a comparability or ascertainment statement raises, if any."""
    _passing, blocked = _STATEMENTS[name]
    code = blocked.get(statement["status"])
    if code is None and not _text(statement.get("justification")):
        code = f"missing_{name}_justification"
    return code


# --------------------------------------------------------------------------- #
# Eligibility gates and the per-cohort ledger
# --------------------------------------------------------------------------- #

_CONTEXT_CODES = frozenset(
    {
        "incomplete_variant_context",
        "unsupported_inheritance_mode",
        "unvalidated_zygosity",
        "unsupported_zygosity",
    }
)
# Gates under which the standard model does not apply to a cohort at all, so
# no likelihood is computed for it: the variant's context is unsupported, the
# cohort was ascertained for another phenotype, or its 2x2 table has no
# denominator or no non-carriers to derive background odds from.
_INAPPLICABLE_CODES = _CONTEXT_CODES | {
    "phenotype_mismatch",
    "missing_denominator",
    "degenerate_cohort_counts",
}
_OVERLAP_CODES = frozenset(
    {
        "shared_case_source",
        "shared_control_source",
        "cohort_overlap_present",
        "unverified_cohort_overlap",
        "missing_overlap_justification",
    }
)
# Receipt check -> the gates that fail it. The phenotype gate sits with the
# variant's scene, which it has to match.
_CHECK_CODES = {
    "context_valid": _CONTEXT_CODES | {"phenotype_mismatch"},
    "denominators_valid": frozenset({"missing_denominator"}),
    "non_degenerate": frozenset({"degenerate_cohort_counts"}),
    "comparability_valid": frozenset(_STATEMENTS["comparability"][1].values())
    | {"missing_comparability_justification"},
    "ascertainment_valid": frozenset(_STATEMENTS["ascertainment"][1].values())
    | {"missing_ascertainment_justification"},
    "overlap_valid": _OVERLAP_CODES,
}
# How the gates with fixed wording read in the receipt.
_COHORT_PROBLEMS = {
    "phenotype_mismatch": "was ascertained for a phenotype that is not the variant's disease",
    "missing_denominator": "has no verified case and control denominators, and case-control analysis should not be undertaken on an uncertain denominator",
    "degenerate_cohort_counts": "has a 2x2 table the model cannot read: no non-carriers in one series, or no carriers at all",
}
_OVERLAP_PROBLEMS = {
    "unverified_cohort_overlap": "Aggregating several cohorts needs cohort_overlap with status 'independent' and a justification",
    "cohort_overlap_present": "cohort_overlap reports that the cohorts share individuals",
    "missing_overlap_justification": "cohort_overlap.status='independent' needs a justification of why the cohorts share no individuals",
}


def _gate(code: str, detail: str) -> dict[str, Any]:
    return {"code": code, "detail": detail}


def _context_gates(variant_context: dict[str, Any]) -> list[dict[str, Any]]:
    """The variant must be a heterozygote in a fully specified dominant scene."""
    mode, zygosity = variant_context["inheritance_mode"], variant_context["zygosity"]
    if not variant_context["disease"] or not mode:
        detail = "PS4-LRCalc needs the variant's disease and inheritance mode; both also bind a result to a VCEP rule."
        return [_gate("incomplete_variant_context", detail)]
    gates = []
    if _inheritance(mode) != _AD_INHERITANCE_ID:
        detail = f"PS4-LRCalc is configured only for autosomal dominant inheritance, and this variant is {mode!r}."
        gates.append(_gate("unsupported_inheritance_mode", detail))
    if zygosity in (None, "", "unknown"):
        detail = "A validated heterozygous genotype is required, and zygosity is absent or unknown."
        gates.append(_gate("unvalidated_zygosity", detail))
    elif zygosity != _HETEROZYGOUS:
        detail = f"PS4-LRCalc is configured only for heterozygous variants, and this variant is {zygosity!r}."
        gates.append(_gate("unsupported_zygosity", detail))
    return gates


def _cohort_gates(cohort: dict[str, Any]) -> list[str]:
    """Codes of the gates that stop this cohort's likelihood ratio from being used."""
    case_carriers, case_total, control_carriers, control_total = (
        cohort[key] for key in _COUNT_KEYS
    )
    found = []
    if cohort["phenotype"]["matches_variant_context_disease"] is False:
        found.append("phenotype_mismatch")
    verified = cohort["comparability"]["denominators_verified"]
    if None in (case_total, control_total) or verified is False:
        found.append("missing_denominator")
    elif (
        case_total == case_carriers
        or control_total == control_carriers
        or case_carriers + control_carriers == 0
    ):
        found.append("degenerate_cohort_counts")
    for name in _STATEMENTS:
        code = _statement_gate(name, cohort[name])
        if code:
            found.append(code)
    return found


def _cohort_gate(cohort: dict[str, Any], code: str) -> dict[str, Any]:
    """A raised gate of one cohort, worded for the receipt."""
    problem = _COHORT_PROBLEMS.get(code)
    if problem is None:  # a comparability or ascertainment statement
        name = next(name for name in _STATEMENTS if name in code)
        statement = cohort[name]
        problem = f"records its {name} as {statement['status']!r}"
        if code.startswith("missing_"):
            problem += " without a justification"
        elif _text(statement.get("justification")):
            problem += f": {statement['justification'].strip()}"
    detail = f"Cohort {cohort['cohort_id']!r} {problem}."
    return {"code": code, "cohort_id": cohort["cohort_id"], "detail": detail}


def _overlap_gates(
    cohorts: list[dict[str, Any]], overlap: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """Independence of the series from one another, as far as the input shows it."""
    if len(cohorts) < 2:
        return []
    gates = []
    for side in ("case", "control"):
        users: dict[str, list[str]] = {}
        for cohort in cohorts:
            users.setdefault(cohort[f"{side}_source_id"].casefold(), []).append(
                cohort["cohort_id"]
            )
        for source, cohort_ids in users.items():
            if len(cohort_ids) > 1:
                detail = f"The same {side} source ({source!r}) is used by cohorts {', '.join(cohort_ids)}, so their likelihood ratios are not independent."
                gates.append(_gate(f"shared_{side}_source", detail))
    if overlap is None or overlap["status"] == "unknown":
        code = "unverified_cohort_overlap"
    elif overlap["status"] == "overlapping":
        code = "cohort_overlap_present"
    elif not _text(overlap.get("justification")):
        code = "missing_overlap_justification"
    else:
        return gates
    return [*gates, _gate(code, _OVERLAP_PROBLEMS[code])]


def _ledger_entry(
    cohort: dict[str, Any], gate_codes: list[str], model_applies: bool, areas
) -> dict[str, Any]:
    """One cohort: what was supplied, whether the model applies, and its result.

    The likelihood ratio is computed only when the model applies to the
    cohort. A table without a denominator or without non-carriers has no
    meaningful ratio, so the ledger says so instead of carrying a number.
    """
    entry: dict[str, Any] = {
        "cohort_id": cohort["cohort_id"],
        "gate_reasons": list(gate_codes),
        "counts": {key: cohort[key] for key in _COUNT_KEYS},
        "case_source_id": cohort["case_source_id"],
        "control_source_id": cohort["control_source_id"],
        "phenotype": cohort["phenotype"]["case_definition"],
        "provenance": cohort["provenance"],
        "evaluated": model_applies,
        "diagnostics": None,
        "warnings": [],
    }
    if not model_applies:
        return entry
    case_carriers, case_total, control_carriers, control_total = (
        cohort[key] for key in _COUNT_KEYS
    )
    case_noncarriers, control_noncarriers = (
        case_total - case_carriers,
        control_total - control_carriers,
    )
    likelihood = areas(
        case_carriers, control_carriers, case_noncarriers, control_noncarriers
    )
    if control_carriers:
        observed_or = (case_carriers * control_noncarriers) / (
            control_carriers * case_noncarriers
        )
        observed_or_status = "finite"
    else:
        observed_or, observed_or_status = None, "undefined_zero_control_carriers"
    entry["diagnostics"] = {
        "case_noncarriers": case_noncarriers,
        "control_noncarriers": control_noncarriers,
        "observed_or": observed_or,
        "observed_or_status": observed_or_status,
        **_outcome(likelihood["log_lr"]),
        "p_association": likelihood["p_association"],
        "p_non_association": likelihood["p_non_association"],
        "log_likelihood_association": likelihood["log_likelihood_association"],
        "log_likelihood_non_association": likelihood["log_likelihood_non_association"],
        "likelihood_occupancy": math.exp(likelihood["log_likelihood_occupancy"]),
    }
    warnings = entry["warnings"]
    if control_carriers == 0:
        warnings.append("zero_control_carriers")
    if case_carriers == 0:
        warnings.append("zero_case_carriers")
        if control_total > _UNBALANCED_RATIO * case_total:
            warnings.append("unbalanced_zero_case_carriers")
    if case_carriers == 1:
        warnings.append("single_case_carrier")
    if likelihood["log_likelihood_occupancy"] < _LOW_OCCUPANCY_LOG:
        warnings.append("low_likelihood_space_occupancy")
    return entry


# --------------------------------------------------------------------------- #
# Rule binding
# --------------------------------------------------------------------------- #


def _verified_authorization(entry: Any) -> bool:
    """Whether a registry entry carries everything a scorable record depends on."""
    if not isinstance(entry, dict) or entry.get("method") != MODEL_NAME:
        return False
    strengths = entry.get("permitted_strengths")
    if not isinstance(strengths, list) or not strengths:
        return False
    if (
        any(name not in _STRENGTH_RANK for name in strengths)
        or entry.get("max_strength") not in _STRENGTH_RANK
    ):
        return False
    or_assoc, or_null = (
        entry.get("target_or_association"),
        entry.get("target_or_non_association"),
    )
    if not (
        _number(or_assoc)
        and or_assoc > 1.0
        and _number(or_null)
        and 0.0 < or_null <= or_assoc
    ):
        return False
    return _text(entry.get("citation")) and _text(entry.get("source_location"))


def _bind_rule(
    rule_context: dict[str, Any] | None, variant_context: dict[str, Any]
) -> tuple[str, str, dict[str, Any]]:
    """Bind the result to the selected VCEP rule and look up its authorization.

    Returns ``(status, reason, binding)``. ``status`` is ``"bound"`` only when
    an authenticated, complete resolution matches the variant's gene, disease
    and inheritance and its exact specification version has a verified registry
    entry. Otherwise it is the status the assessment ends with, and ``reason``
    names what stopped it.
    """
    binding: dict[str, Any] = {
        "authorized": False,
        "resolution_id": None,
        "spec_id": None,
        "version": None,
        "rule_set_id": None,
        "permitted_strengths": [],
        "max_strength": None,
        "capped": False,
        "strength_adjusted": False,
        "detail": "",
        "rule_refs": [],
    }

    def stop(status: str, reason: str, detail: str) -> tuple[str, str, dict[str, Any]]:
        binding["detail"] = detail
        return status, reason, binding

    context = rule_context or {}
    lookup, resolution_id = (
        context.get("cspec_lookup_status"),
        context.get("resolution_id"),
    )
    if lookup in ("unresolved", "failed"):
        detail = f"cspec_lookup_status is {lookup!r}: whether a Released specification applies is not settled"
        return stop("needs_review", "cspec_applicability_unresolved", detail)
    if lookup == "released_spec_found" and not _text(resolution_id):
        detail = "A Released specification is reported without the resolution_id that binds it to this scene"
        return stop("needs_review", "cspec_resolution_missing", detail)
    if not _text(resolution_id):
        detail = "No CSpec resolution was selected, so there is no VCEP rule to authorize a PS4 record"
        return stop("model_only", "no_selected_rule", detail)
    binding["resolution_id"] = resolution_id = resolution_id.strip()
    try:
        snapshot = load_cspec_snapshot(resolution_id)
    except (OSError, ValueError) as exc:
        detail = f"The CSpec resolution could not be loaded and authenticated: {exc}"
        return stop("needs_review", "cspec_resolution_unavailable", detail)
    response = snapshot["response"]
    identity = {key: response.get(key) for key in ("spec_id", "version", "rule_set_id")}
    binding.update(identity)
    page_url = (response.get("sources") or {}).get("official_page")
    binding["rule_refs"] = [page_url] if page_url else []

    problem = validate_resolution_scene(snapshot, variant_context)
    criterion = (response.get("scene") or {}).get("criterion")
    if (
        problem is None
        and criterion is not None
        and str(criterion).strip().upper() != "PS4"
    ):
        problem = f"the resolution was made for criterion {criterion!r}, not PS4"
    specification = context.get("specification")
    if isinstance(specification, dict):
        named = (specification.get("id"), specification.get("version"))
        if problem is None and named != (identity["spec_id"], identity["version"]):
            problem = "rule_context.specification names another specification or version than the resolution"
    if problem is not None:
        return stop("needs_review", "cspec_scene_binding_mismatch", problem)
    if response["resolution_status"] == "no_applicable_spec":
        detail = "The authenticated resolution confirms that no Released VCEP specification applies to this scene"
        return stop("model_only", "no_applicable_vcep_rule", detail)
    where = f"{identity['spec_id']} v{identity['version']} (rule set {identity['rule_set_id']})"
    if context.get("applicable_rules_complete") is False:
        detail = "rule_context.applicable_rules_complete is false: the material the rule depends on has not been fully verified"
        return stop("needs_review", "incomplete_rule_material", detail)
    material_gap = verify_attachment_material(snapshot)
    if material_gap is not None:
        return stop(
            "needs_review",
            "incomplete_rule_material",
            str(material_gap["review_reasons"][0]["detail"]),
        )
    key = (identity["spec_id"], identity["version"], identity["rule_set_id"])
    authorization = VERIFIED_VCEP_PS4_LRCALC_AUTHORIZATIONS.get(key)
    if authorization is None:
        detail = f"Released specification {where} has no checked-in verified authorization for {MODEL_NAME}; a Released specification alone does not authorize this method"
        return stop("model_only", "vcep_method_not_authorized", detail)
    if not _verified_authorization(authorization):
        detail = f"The checked-in authorization for {where} is malformed, so no record can be emitted from it"
        return stop("needs_review", "vcep_authorization_invalid", detail)
    binding.update(
        authorized=True,
        permitted_strengths=list(authorization["permitted_strengths"]),
        max_strength=authorization["max_strength"],
        rule_refs=[*binding["rule_refs"], authorization["source_location"]],
    )
    detail = f"Authorized by {where}: {authorization['citation']}"
    return stop("bound", "authorized", detail)


def _apply_authorization(
    binding: dict[str, Any], model_strength: str, or_assoc: float, or_null: float
) -> tuple[str | None, str, str]:
    """``(strength to record, reason, note)`` for a pathogenic model strength.

    The recorded strength is the model's own when the specification allows it,
    and otherwise the nearest permitted one at or below it. The strength is
    ``None`` when the specification allows no record at all. ``reason`` is the
    outcome of the record and ``note`` explains a change of strength.
    """
    key = (binding["spec_id"], binding["version"], binding["rule_set_id"])
    authorization = VERIFIED_VCEP_PS4_LRCALC_AUTHORIZATIONS[key]
    targets = (
        authorization["target_or_association"],
        authorization["target_or_non_association"],
    )
    if (or_assoc, or_null) != targets:
        note = (
            f"The specification authorizes {MODEL_NAME} for a target odds ratio of "
            f"association {targets[0]:g} against non-association {targets[1]:g}, not "
            f"for the prespecified {or_assoc:g} against {or_null:g}"
        )
        return None, "target_or_mismatch", note
    ceiling = min(
        _STRENGTH_RANK[model_strength], _STRENGTH_RANK[binding["max_strength"]]
    )
    allowed = [
        name
        for name in binding["permitted_strengths"]
        if _STRENGTH_RANK[name] <= ceiling
    ]
    if not allowed:
        permitted = ", ".join(binding["permitted_strengths"])
        note = f"Model strength {model_strength} is below the strengths this specification permits for PS4 ({permitted})"
        return None, "below_vcep_minimum_strength", note
    applied = max(allowed, key=_STRENGTH_RANK.get)
    if applied == model_strength:
        return applied, "ps4_authorized", ""
    binding["capped"] = capped = (
        _STRENGTH_RANK[model_strength] > _STRENGTH_RANK[binding["max_strength"]]
    )
    binding["strength_adjusted"] = not capped
    if capped:
        note = f"capped from model {model_strength} at the specification's {binding['max_strength']} maximum"
        return applied, "ps4_authorized_capped", note
    note = f"lowered from model {model_strength} to {applied}, the nearest strength the specification permits"
    return applied, "ps4_authorized_adjusted", note


# --------------------------------------------------------------------------- #
# The assessor
# --------------------------------------------------------------------------- #


def _response() -> dict[str, Any]:
    """An empty receipt; each path fills in the parts it reaches."""
    return {
        "status": "error",
        "reason": None,
        "rationale": "",
        "error": None,
        "reasons": [],
        "missing_dependency": None,
        "model": {
            "name": MODEL_NAME,
            "reference": _ROWLANDS_REF,
            "ep_log_base": EP_LOG_BASE,
            "averaged_over_interval": False,
            "ci_adjustment": False,
            "enrichment_adjustment": False,
            "target_or_association": None,
            "target_or_association_rationale": None,
            "target_or_non_association": None,
        },
        "variant_context": None,
        "cohort_ledger": [],
        "aggregation": {
            "status": "not_computed",
            "cohort_count": 0,
            "evaluated_cohort_count": 0,
            "total_case_carriers": None,
            "total_control_carriers": None,
            "lr": None,
            "lr_status": None,
            "lr_display": None,
            "log10_lr": None,
            "log_lr": None,
            "evidence_points": None,
            "model_direction": None,
            "model_strength": None,
            "model_tier_points": None,
            "blocked_reasons": [],
        },
        "checks": {
            "context_valid": False,
            "denominators_valid": False,
            "non_degenerate": False,
            "comparability_valid": False,
            "ascertainment_valid": False,
            "overlap_valid": False,
            "single_case_carrier": "not_evaluated",
            "likelihood_occupancy_ok": None,
            "zero_case_series_balanced": None,
        },
        "rule_authorization": None,
        "recommendation": {
            "criterion": None,
            "scorable": False,
            "strength": None,
            "points": None,
            "model_strength": None,
        },
        "evidence_record": None,
        "source_refs": [],
        "fact_ids": [],
        "rule_refs": [_ROWLANDS_REF, _TAVTIGIAN_REF],
        "warnings": [],
        "limitations": list(_LIMITATIONS),
    }


def _finish(result, status, reason, detail, reasons=None) -> dict[str, Any]:
    """Write one terminal outcome into the receipt."""
    if reasons is None:
        reasons = [{"code": reason, "detail": detail}]
    result.update(
        status=status,
        reason=reason,
        rationale=detail,
        error=detail if status == "error" else None,
        reasons=reasons,
    )
    return result


def assess_ps4_lrcalc(arguments: dict[str, Any]) -> dict[str, Any]:
    """Assess case-control evidence with the Rowlands et al. (2024) PS4-LRCalc model.

    The ``status`` of the receipt:

    - ``met``: a PS4 evidence record was emitted under a verified authorization
    - ``model_only``: the model result stands, but no ACMG record is emitted
    - ``not_met``: no evidence tier is reached, or the specification permits none
    - ``needs_review``: a gate stops the result from being used
    - ``error``: SciPy is missing, or the input breaks the input contract

    ``cohort_ledger`` holds one entry per cohort. ``aggregation`` holds the
    summed log likelihood ratio across cohorts confirmed to be independent,
    and is blocked whenever the variant's context or any cohort fails a gate.
    """
    result = _response()
    try:
        betainc, betaln = _load_scipy_special()
    except _MissingSciPyError as exc:
        result["missing_dependency"] = {
            "package": "scipy",
            "extra": OPTIONAL_EXTRA_NAME,
            "install_hint": f"pip install 'tooluniverse[{OPTIONAL_EXTRA_NAME}]'",
        }
        return _finish(result, "error", "missing_dependency", str(exc))
    try:
        parsed = _validate(arguments)
    except _InvalidInput as exc:
        return _finish(result, "error", exc.reason, exc.detail)
    variant_context, cohorts = parsed["variant_context"], parsed["cohorts"]
    thresholds = parsed["thresholds"]
    or_assoc, or_null = (
        thresholds["target_or_association"],
        thresholds["target_or_non_association"],
    )
    areas = _likelihood_model(or_assoc, or_null, betainc, betaln)
    result["variant_context"] = variant_context
    result["model"].update(thresholds)

    # 1. Which gates the variant, each cohort and the set of cohorts raise.
    per_cohort = [(cohort, _cohort_gates(cohort)) for cohort in cohorts]
    own = [_cohort_gate(cohort, code) for cohort, found in per_cohort for code in found]
    between = _overlap_gates(cohorts, parsed["cohort_overlap"])
    gates = [*_context_gates(variant_context), *own, *between]
    codes = {gate["code"] for gate in gates}
    scene_unsupported = bool(codes & _CONTEXT_CODES)
    # Each cohort keeps its own diagnostics; a sibling's missing denominator
    # or mismatched phenotype blocks the aggregate below, not this cohort.
    result["cohort_ledger"] = [
        _ledger_entry(
            cohort,
            found,
            not scene_unsupported and not set(found) & _INAPPLICABLE_CODES,
            areas,
        )
        for cohort, found in per_cohort
    ]
    ledger = result["cohort_ledger"]
    result["source_refs"] = _clean_list(
        ref for cohort in cohorts for ref in cohort["provenance"]["source_refs"]
    )
    result["fact_ids"] = _clean_list(
        fact for cohort in cohorts for fact in cohort["provenance"]["fact_ids"]
    )
    result["warnings"] = list(
        dict.fromkeys(warning for entry in ledger for warning in entry["warnings"])
    )
    evaluated = [entry for entry in ledger if entry["evaluated"]]

    def flagged_with(warning: str) -> bool | None:
        return (
            (not any(warning in entry["warnings"] for entry in evaluated))
            if evaluated
            else None
        )

    result["checks"].update(
        {check: not codes & blocked for check, blocked in _CHECK_CODES.items()},
        likelihood_occupancy_ok=flagged_with("low_likelihood_space_occupancy"),
        zero_case_series_balanced=flagged_with("unbalanced_zero_case_carriers"),
    )

    # 2. Add the log likelihood ratios of cohorts confirmed independent, or stop.
    total_cases = sum(cohort["case_carriers"] for cohort in cohorts)
    total_controls = sum(cohort["control_carriers"] for cohort in cohorts)
    result["aggregation"].update(
        cohort_count=len(cohorts),
        evaluated_cohort_count=len(evaluated),
        total_case_carriers=total_cases,
        total_control_carriers=total_controls,
    )
    if gates:
        result["aggregation"].update(status="blocked", blocked_reasons=sorted(codes))
        return _finish(
            result, "needs_review", gates[0]["code"], gates[0]["detail"], reasons=gates
        )
    outcome = _outcome(math.fsum(entry["diagnostics"]["log_lr"] for entry in ledger))
    direction, strength = outcome["model_direction"], outcome["model_strength"]
    result["aggregation"].update(
        outcome, status="single_cohort" if len(ledger) == 1 else "aggregated"
    )
    result["recommendation"]["model_strength"] = strength
    if total_cases != 1:
        result["checks"]["single_case_carrier"] = "pass"
    elif direction != "pathogenic":
        result["checks"]["single_case_carrier"] = "caution"
    else:
        # Rowlands et al.: one case observation cannot drive PS4. It is the
        # limit of their sensitivity analysis, a case count reduced to zero.
        result["checks"]["single_case_carrier"] = "disallowed"
        detail = "One case carrier cannot drive PS4 (Rowlands et al. 2024); the cohort diagnostics are kept for review"
        return _finish(result, "needs_review", "single_case_carrier_disallowed", detail)

    # 3. Read the model outcome, then bind a pathogenic one to a rule.
    ep = outcome["evidence_points"]
    if direction == "indeterminate":
        detail = f"The unrounded exponent points ({ep:.4f}) lie between -1 and 1, so no evidence tier is reached"
        return _finish(result, "not_met", "indeterminate_model_evidence", detail)
    if direction == "benign":
        result["warnings"].append("benign_evidence_not_coded")
        detail = f"The model gives benign-direction evidence (EP {ep:.4f}, {strength}), which is not coded as an ACMG criterion"
        return _finish(result, "model_only", "benign_model_evidence_not_coded", detail)
    status, reason, binding = _bind_rule(parsed["rule_context"], variant_context)
    result["rule_authorization"] = binding
    result["rule_refs"].extend(binding["rule_refs"])
    if status != "bound":
        return _finish(result, status, reason, binding["detail"])
    applied_strength, reason, note = _apply_authorization(
        binding, strength, or_assoc, or_null
    )
    if applied_strength is None:
        status = "needs_review" if reason == "target_or_mismatch" else "not_met"
        return _finish(result, status, reason, note)
    rule = f"{binding['spec_id']} v{binding['version']} (rule set {binding['rule_set_id']})"
    change = f"; {note}" if note else ""
    rationale = (
        f"PS4-LRCalc over {len(ledger)} independent case-control cohort(s) with "
        f"{total_cases} case and {total_controls} control carriers: a target odds "
        f"ratio of association >={or_assoc:g} against non-association <={or_null:g} "
        f"gives LR {outcome['lr_display']}, logLR {outcome['log_lr']:.4f} and EP "
        f"{ep:.4f}, a model strength of {strength}{change}. Authorized by {rule}"
    )
    result["recommendation"].update(
        criterion="PS4",
        scorable=True,
        strength=applied_strength,
        points=_STRENGTH_POINTS[applied_strength],
    )
    result["evidence_record"] = {
        "criterion": "PS4",
        "status": "met",
        "strength": applied_strength,
        "rationale": rationale,
        "source_refs": list(result["source_refs"]),
        "rule_refs": list(result["rule_refs"]),
        "evidence_ids": list(result["fact_ids"]),
        "source_facts": [
            {
                "source_id": cohort["case_source_id"],
                "subject_id": cohort["cohort_id"],
                "observation_type": "case_control",
                "observation_id": fact,
            }
            for cohort in cohorts
            for fact in cohort["provenance"]["fact_ids"]
        ],
    }
    return _finish(result, "met", reason, rationale, reasons=[])
