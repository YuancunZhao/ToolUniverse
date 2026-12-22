"""
Validated clinical risk calculators for ToolUniverse.

Pure-compute, deterministic implementations of standard validated clinical
scores (no network, no API key). Each calculator is selected by
``fields.calculator`` and returns the score, a risk interpretation, and the
component breakdown so the result is auditable.

These encode published, widely-used formulas (citations in each handler). They
are decision-support calculators for research/education, not a substitute for
clinical judgement.
"""

import math
import re
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

from .acmg_ps4_lrcalc import assess_ps4_lrcalc
from .acmg_recalculate import recalculate_classification
from .acmg_regional_missense_constraint import assess_regional_missense_constraint
from .acmg_scene_preflight import check_gene_disease_scene
from .acmg_semantic_validation import (
    assay_review,
    generic_frequency_reasons,
    missing_source_facts_criteria,
    shared_source_facts,
    split_blocking_issues,
    strength_violations,
    validate_assay_type,
    validate_source_facts_structure,
)
from .acmg_workflow import prepare_evidence, validate_evidence, workflow_info
from .base_tool import BaseTool
from .cspec_calculator_runtime import (
    _resolution_block,
    execute_resolution_snapshot,
    scene_binding_diagnostic,
    summarize_result,
)
from .cspec_runtime import load_cspec_snapshot
from .tool_registry import register_tool


def _truthy(v: Any) -> bool:
    """Interpret a boolean-ish argument (True/'yes'/1) as a clinical 'present'."""
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    return str(v).strip().lower() in ("true", "yes", "y", "1", "present", "positive")


# Fix-R49: Fix-R48 (below) closed the bottom of the range and left the top
# open, so the same class survived at the other end -- MELD-Na with sodium
# 134000 mmol/L answered "moderate 90-day mortality risk", and Child-Pugh with
# albumin 1000 g/dL answered "Class A (score 5): well-compensated disease".
# Both are roughly two hundred times a living value, both were reported with
# status success and no qualification.
#
# The bound belongs to the quantity rather than to the call site: `bilirubin`
# means the same thing in Child-Pugh and in MELD-Na, and four of the nine
# entries here are read by more than one calculator, so a per-call argument
# would have to be repeated identically and would drift. Looking the bound up
# by parameter name also means a calculator added later inherits it by naming
# its input, which is how Fix-R48's own reasoning about the shared helper runs.
#
# Each maximum is set an order of magnitude beyond the most extreme value
# reported in a living patient, so it refuses arithmetic nonsense without
# refusing a real crisis: the highest recorded total bilirubin is around
# 80 mg/dL against a 1000 mg/dL bound here, and the oldest verified human age
# is 122 years against 200. The cost of the choice is the mirror of Fix-R48's:
# a value beyond the bound now hard-errors instead of being scored, so a
# genuine unit mix-up (albumin in g/L rather than g/dL, say) is refused rather
# than silently mis-scored -- which is the intent -- but so is any future
# quantity whose real range exceeds these numbers, and that would show up as a
# refusal rather than as a wrong answer.
#
# `minimum` is None wherever Fix-R48's "must be greater than zero" is already
# the tightest honest floor. Sodium is the exception: it is a concentration
# with a narrow window either side of which the patient is not alive, so zero
# is not a floor at all, and sodium 5 mmol/L was being clamped into the MELD-Na
# formula and reported as a confident risk band.
#
# Its floor is the one bound not an order of magnitude clear of reality --
# survivable hyponatremia is reported into the high 70s mmol/L, so an 80 floor
# sat on top of real values and would have refused a patient who exists. 50 is
# below any case report while still refusing the arithmetic nonsense this is
# for. Sodium is also the one quantity whose clamp MELD-Na now discloses, so
# unlike albumin it had a second line of defence; the floor is kept because
# disclosure of a clamp is not the same as refusing an impossible input, and a
# sodium of 5 clamped to 125 is a fabricated score either way.
#
# `creatinine` is deliberately absent. Refusal is the right protection only
# where the calculator has no way to disclose, and both calculators that take
# a creatinine already disclose an implausible one: Fix-R46 gave CKD-EPI a
# caveat naming units (creatinine 1000 mg/dL is what a value handed over in
# umol/L looks like, and the caveat says so, which is more use to the caller
# than a refusal), and MELD-Na bounds creatinine to [1, 4] per UNOS and reports
# the bounded value in `creatinine_used`. Adding a maximum here would have
# silently reversed a shipped, tested decision from another round -- its test
# is what caught this -- for no gain.
_PHYSIOLOGIC_BOUNDS: Dict[str, "tuple[Optional[float], float]"] = {
    "age": (None, 200),  # years
    "albumin": (None, 30.0),  # g/dL
    "bilirubin": (None, 1000.0),  # mg/dL
    "hdl_cholesterol": (None, 500.0),  # mg/dL
    "inr": (None, 100.0),
    "sodium": (50.0, 250.0),  # mmol/L
    "systolic_bp": (None, 400.0),  # mmHg
    "total_cholesterol": (None, 3000.0),  # mg/dL
}


# Shared by all three out-of-range branches of `_req_number`.
_IMPOSSIBLE = (
    "This is not a physiologically possible value, so no score is "
    "reported for it -- check the value and its units."
)


def _req_number(
    args: Dict[str, Any], key: str, *, must_exceed: Optional[float] = None
) -> float:
    """A required numeric argument, optionally constrained to exceed a bound.

    Fix-R48: `must_exceed` exists because a physiologically impossible value
    was never rejected here, and each calculator then failed in its own way --
    all of them badly, and none of them naming the parameter at fault:

      * ClinicalCalc_ASCVD_risk with total_cholesterol=0 took math.log(0) and
        answered the raw text "math domain error";
      * ClinicalCalc_Child_Pugh with albumin=-1 scored the albumin component 3
        (its worst band, since -1 < 2.8) and returned status success with
        "Class B (score 7): significant functional compromise" -- an impossible
        input presented as a confident severity class;
      * ClinicalCalc_MELD_Na floors creatinine, bilirubin and INR at 1.0 per
        the UNOS specification, so a negative value is absorbed into the floor
        and contributes as though it were normal;
      * ClinicalCalc_CHA2DS2_VASc with a negative age scores both age buckets 0
        and reports a confident low-risk total.

    This is the same class Fix-R46 closed for CKD-EPI, whose non-positive
    creatinine produced a complex number and answered with "type complex
    doesn't define __round__ method". That fix guarded one equation from
    inside itself; the constraint belongs on the shared input helper instead,
    so a calculator added later gets it by declaring the bound rather than by
    remembering to re-derive it.

    Bound is exclusive: these are quantities for which zero is as impossible as
    a negative, so `must_exceed=0` is the common case rather than a minimum.

    Fix-R49: the plausible range for `key` is additionally enforced from
    `_PHYSIOLOGIC_BOUNDS`, so no call site has to remember to ask for it.
    """
    val = args.get(key)
    if val is None or val == "":
        raise ValueError(f"'{key}' is required")
    try:
        value = float(val)
    except (TypeError, ValueError):
        raise ValueError(f"'{key}' must be a number, got {val!r}")

    # The bound is formatted with %g because it is a round number written here;
    # the offending value is not, and %g rounds it to 6 significant digits. A
    # sodium of 79.999999999 formatted that way produced "'sodium' must be at
    # least 80, got 80." -- a refusal that reads as a contradiction, and the
    # opposite of the actionable message these bounds exist to give.
    if must_exceed is not None and value <= must_exceed:
        raise ValueError(
            f"'{key}' must be greater than {must_exceed:g}, got {value}. " + _IMPOSSIBLE
        )

    minimum, maximum = _PHYSIOLOGIC_BOUNDS.get(key, (None, None))
    if minimum is not None and value < minimum:
        raise ValueError(
            f"'{key}' must be at least {minimum:g}, got {value}. " + _IMPOSSIBLE
        )
    if maximum is not None and value > maximum:
        raise ValueError(
            f"'{key}' must be at most {maximum:g}, got {value}. " + _IMPOSSIBLE
        )
    return value


# Accepted string values for the `sex` parameter (case-insensitive).
_SEX_STRING_MAP = {"female": True, "f": True, "male": False, "m": False}


def _resolve_sex(a: Dict[str, Any]) -> "tuple[bool, Any]":
    """Resolve biological sex from the `female` boolean and/or `sex` string args.

    Both are accepted for backward compatibility: `female` is the original
    parameter, `sex` is the natural-language clinical term this tool's own
    output already speaks in terms of ("components": {"sex": ...}). Accepting
    it as input too makes the interface symmetric.

    Returns (is_female, assumption_note). `assumption_note` is None unless
    neither `female` nor `sex` was supplied, in which case the *existing*
    default (male) is still used, but a note is returned so the caller can
    disclose that the default was silently assumed.

    Raises ValueError if:
      - `sex` is supplied but is not a recognised value (female/f/male/m,
        case-insensitive), or
      - both `female` and `sex` are supplied and they disagree.
    """
    has_female = "female" in a and a.get("female") is not None
    has_sex = "sex" in a and a.get("sex") is not None

    sex_is_female = None
    if has_sex:
        raw = str(a["sex"]).strip().lower()
        if raw not in _SEX_STRING_MAP:
            raise ValueError(
                "'sex' must be one of "
                f"{sorted(_SEX_STRING_MAP)} (case-insensitive), got {a['sex']!r}"
            )
        sex_is_female = _SEX_STRING_MAP[raw]

    female_is_female = _truthy(a["female"]) if has_female else None

    if has_sex and has_female:
        if sex_is_female != female_is_female:
            raise ValueError(
                "conflicting sex inputs: "
                f"'female'={a['female']!r} implies "
                f"{'female' if female_is_female else 'male'}, but "
                f"'sex'={a['sex']!r} implies "
                f"{'female' if sex_is_female else 'male'}. "
                "Provide consistent values (or only one of the two)."
            )
        return female_is_female, None

    if has_sex:
        return sex_is_female, None
    if has_female:
        return female_is_female, None

    return False, (
        "Neither 'female' nor 'sex' was supplied; male coefficients/points "
        "were assumed by default. This choice materially changes the "
        "result — supply 'sex' (or 'female') explicitly for an accurate "
        "calculation."
    )


def _ok(score, interpretation, components, **extra) -> Dict[str, Any]:
    data = {"score": score, "interpretation": interpretation, "components": components}
    data.update(extra)
    return {
        "status": "success",
        "data": data,
        "metadata": {"calculator_type": "clinical_risk_score"},
    }


# --------------------------------------------------------------------------- #
# Point-based scores
# --------------------------------------------------------------------------- #
def _cha2ds2_vasc(a: Dict[str, Any]) -> Dict[str, Any]:
    """CHA2DS2-VASc stroke risk in atrial fibrillation (Lip 2010)."""
    age = _req_number(a, "age", must_exceed=0)
    female, sex_note = _resolve_sex(a)
    comp = {
        "CHF": int(_truthy(a.get("chf"))),
        "Hypertension": int(_truthy(a.get("hypertension"))),
        # Age contributes either the >=75 (2) or 65-74 (1) bucket, never both.
        "Age>=75": 2 if age >= 75 else 0,
        "Diabetes": int(_truthy(a.get("diabetes"))),
        "Stroke/TIA/thromboembolism": 2 if _truthy(a.get("stroke_history")) else 0,
        "Vascular_disease": int(_truthy(a.get("vascular_disease"))),
        "Age_65-74": 1 if 65 <= age < 75 else 0,
        "Female": int(female),
    }
    score = sum(comp.values())
    if score == 0:
        interp = "Low risk (0) — no anticoagulation generally needed"
    elif score == 1:
        interp = "Low-moderate risk (1) — consider anticoagulation"
    else:
        interp = f"Elevated risk ({score}) — oral anticoagulation recommended"
    extra = {"max_score": 9}
    if sex_note:
        extra["assumptions"] = [sex_note]
    return _ok(score, interp, comp, **extra)


def _has_bled(a: Dict[str, Any]) -> Dict[str, Any]:
    """HAS-BLED major bleeding risk on anticoagulation (Pisters 2010)."""
    comp = {
        "Hypertension_uncontrolled": int(_truthy(a.get("hypertension"))),
        "Abnormal_renal": int(_truthy(a.get("renal_disease"))),
        "Abnormal_liver": int(_truthy(a.get("liver_disease"))),
        "Stroke": int(_truthy(a.get("stroke_history"))),
        "Bleeding_history": int(_truthy(a.get("bleeding_history"))),
        "Labile_INR": int(_truthy(a.get("labile_inr"))),
        "Elderly_>65": 1 if _req_number(a, "age", must_exceed=0) > 65 else 0,
        "Drugs_antiplatelet_NSAID": int(_truthy(a.get("drugs"))),
        "Alcohol": int(_truthy(a.get("alcohol"))),
    }
    score = sum(comp.values())
    interp = (
        f"High bleeding risk ({score}) — caution, review reversible factors"
        if score >= 3
        else f"Lower bleeding risk ({score})"
    )
    return _ok(score, interp, comp, max_score=9)


def _curb_65(a: Dict[str, Any]) -> Dict[str, Any]:
    """CURB-65 community-acquired pneumonia severity (Lim 2003)."""
    comp = {
        "Confusion": int(_truthy(a.get("confusion"))),
        "Urea>7mmol/L": int(_truthy(a.get("elevated_urea"))),
        "RR>=30": int(_truthy(a.get("high_resp_rate"))),
        "Low_BP(SBP<90 or DBP<=60)": int(_truthy(a.get("low_bp"))),
        "Age>=65": 1 if _req_number(a, "age", must_exceed=0) >= 65 else 0,
    }
    score = sum(comp.values())
    if score <= 1:
        interp = f"Low severity ({score}) — consider outpatient treatment"
    elif score == 2:
        interp = "Moderate severity (2) — consider short inpatient/supervised treatment"
    else:
        interp = f"High severity ({score}) — hospitalize; assess for ICU if 4-5"
    return _ok(score, interp, comp, max_score=5)


def _qsofa(a: Dict[str, Any]) -> Dict[str, Any]:
    """qSOFA bedside sepsis risk (Singer 2016)."""
    comp = {
        "RR>=22": int(_truthy(a.get("high_resp_rate"))),
        "Altered_mentation": int(_truthy(a.get("altered_mentation"))),
        "SBP<=100": int(_truthy(a.get("low_sbp"))),
    }
    score = sum(comp.values())
    interp = (
        f"High risk ({score}>=2) — greater risk of poor outcome; assess for sepsis"
        if score >= 2
        else f"Lower risk ({score})"
    )
    return _ok(score, interp, comp, max_score=3)


def _child_pugh(a: Dict[str, Any]) -> Dict[str, Any]:
    """Child-Pugh cirrhosis severity (Pugh 1973)."""
    bili = _req_number(a, "bilirubin", must_exceed=0)  # mg/dL
    alb = _req_number(a, "albumin", must_exceed=0)  # g/dL
    inr = _req_number(a, "inr", must_exceed=0)
    ascites = str(a.get("ascites", "none")).strip().lower()
    enceph = str(a.get("encephalopathy", "none")).strip().lower()

    def _grade3(x, lo, hi):
        if x < lo:
            return 1
        if x <= hi:
            return 2
        return 3

    def _albumin_pts(alb):
        if alb > 3.5:
            return 1
        if alb >= 2.8:
            return 2
        return 3

    bili_pts = _grade3(bili, 2.0, 3.0)
    alb_pts = _albumin_pts(alb)
    inr_pts = _grade3(inr, 1.7, 2.3)
    ascites_map = {
        "none": 1,
        "absent": 1,
        "mild": 2,
        "slight": 2,
        "moderate": 3,
        "severe": 3,
    }
    enceph_map = {
        "none": 1,
        "absent": 1,
        "grade1-2": 2,
        "grade1": 2,
        "grade2": 2,
        "grade3-4": 3,
        "grade3": 3,
        "grade4": 3,
    }
    if ascites not in ascites_map:
        raise ValueError(
            f"'ascites' must be one of {sorted(ascites_map)}, got {ascites!r}"
        )
    if enceph not in enceph_map:
        raise ValueError(
            f"'encephalopathy' must be one of {sorted(enceph_map)}, got {enceph!r}"
        )
    ascites_pts = ascites_map[ascites]
    enceph_pts = enceph_map[enceph]

    comp = {
        "Bilirubin": bili_pts,
        "Albumin": alb_pts,
        "INR": inr_pts,
        "Ascites": ascites_pts,
        "Encephalopathy": enceph_pts,
    }
    score = sum(comp.values())
    if score <= 6:
        cls, cls_desc = "A", "well-compensated disease"
    elif score <= 9:
        cls, cls_desc = "B", "significant functional compromise"
    else:
        cls, cls_desc = "C", "decompensated disease"
    interp = f"Class {cls} (score {score}): {cls_desc}"
    return _ok(score, interp, comp, child_pugh_class=cls, max_score=15)


def _wells_dvt(a: Dict[str, Any]) -> Dict[str, Any]:
    """Wells score for DVT pretest probability (Wells 2003)."""
    comp = {
        "Active_cancer": int(_truthy(a.get("active_cancer"))),
        "Paralysis/immobilization": int(_truthy(a.get("immobilization"))),
        "Recently_bedridden/surgery": int(_truthy(a.get("recent_surgery"))),
        "Localized_tenderness": int(_truthy(a.get("localized_tenderness"))),
        "Entire_leg_swollen": int(_truthy(a.get("leg_swollen"))),
        "Calf_swelling>3cm": int(_truthy(a.get("calf_swelling"))),
        "Pitting_edema": int(_truthy(a.get("pitting_edema"))),
        "Collateral_superficial_veins": int(_truthy(a.get("collateral_veins"))),
        "Previous_DVT": int(_truthy(a.get("previous_dvt"))),
        "Alternative_dx_as_likely": -2
        if _truthy(a.get("alternative_diagnosis"))
        else 0,
    }
    score = sum(comp.values())
    interp = (
        f"DVT likely (score {score}>=2)"
        if score >= 2
        else f"DVT unlikely (score {score})"
    )
    return _ok(score, interp, comp)


def _wells_pe(a: Dict[str, Any]) -> Dict[str, Any]:
    """Wells score for PE pretest probability (Wells 2000)."""
    comp = {
        "Clinical_signs_DVT": 3.0 if _truthy(a.get("clinical_dvt")) else 0,
        "PE_most_likely_dx": 3.0 if _truthy(a.get("pe_most_likely")) else 0,
        "HR>100": 1.5 if _truthy(a.get("tachycardia")) else 0,
        "Immobilization/surgery": 1.5 if _truthy(a.get("immobilization")) else 0,
        "Previous_DVT/PE": 1.5 if _truthy(a.get("previous_vte")) else 0,
        "Hemoptysis": 1.0 if _truthy(a.get("hemoptysis")) else 0,
        "Malignancy": 1.0 if _truthy(a.get("malignancy")) else 0,
    }
    score = sum(comp.values())
    if score < 2:
        three_tier = "low"
    elif score <= 6:
        three_tier = "moderate"
    else:
        three_tier = "high"
    two_tier = "PE unlikely" if score <= 4 else "PE likely"
    interp = (
        f"{three_tier.capitalize()} probability (score {score}); two-tier: {two_tier}"
    )
    return _ok(score, interp, comp, three_tier=three_tier, two_tier=two_tier)


# --------------------------------------------------------------------------- #
# Continuous-formula scores
# --------------------------------------------------------------------------- #
def _meld_na(a: Dict[str, Any]) -> Dict[str, Any]:
    """MELD-Na for liver disease severity (UNOS/OPTN 2016)."""
    # The UNOS floors below (max(x, 1.0)) would otherwise absorb a negative
    # value and let it contribute as though it were normal.
    creat = _req_number(a, "creatinine", must_exceed=0)  # mg/dL
    bili = _req_number(a, "bilirubin", must_exceed=0)  # mg/dL
    inr = _req_number(a, "inr", must_exceed=0)
    na = _req_number(a, "sodium", must_exceed=0)  # mmol/L
    dialysis = _truthy(a.get("dialysis"))

    # Lower bounds of 1.0; creatinine capped at 4.0 (and set to 4.0 if dialysis).
    c = min(max(creat, 1.0), 4.0)
    if dialysis:
        c = 4.0
    b = max(bili, 1.0)
    i = max(inr, 1.0)

    meld = 0.957 * math.log(c) + 0.378 * math.log(b) + 1.120 * math.log(i) + 0.643
    meld = round(meld * 10)
    # Fix-R49: the sodium term applies only above 11, and the value it applies
    # is bounded to [125, 137]. `sodium_used` reported the raw argument in both
    # cases, so a patient with sodium 118 was told the score used 118 when the
    # formula used 125 -- and a patient below the 11 threshold was told a
    # sodium was used when none was. Its three siblings already report the
    # bounded value they used, and the component breakdown exists to make the
    # score auditable, which this one entry defeated.
    na_used = None
    if meld > 11:
        na_used = min(max(na, 125.0), 137.0)
        meld = meld + 1.32 * (137 - na_used) - (0.033 * meld * (137 - na_used))
    score = int(min(round(meld), 40))
    if score <= 9:
        band = "low (~1.9% 90-day mortality)"
    elif score <= 19:
        band = "moderate"
    elif score <= 29:
        band = "high"
    else:
        band = "very high (>50% 90-day mortality at >=40)"
    # Every clamped input is disclosed the same way, not just sodium. Reporting
    # only the post-clamp value is what let creatinine 900 mg/dL return
    # creatinine_used 4.0 with status success and nothing anywhere saying 900
    # had been clamped -- the same defect this round called unacceptable for
    # sodium. Two disclosure conventions in one breakdown is worse than either.
    comp = {
        "creatinine_used": c,
        "creatinine_reported": creat,
        "bilirubin_used": b,
        "bilirubin_reported": bili,
        "inr_used": i,
        "inr_reported": inr,
        "sodium_used": na_used,
        "sodium_reported": na,
        "dialysis": dialysis,
    }

    clamped = [
        f"{name} {reported:g} entered the formula as {used:g}"
        for name, reported, used in (
            ("creatinine", creat, c),
            ("bilirubin", bili, b),
            ("inr", inr, i),
            # Only when the sodium term ran at all; the None case has its own
            # note below, since "not applied" is not the same as "bounded".
            ("sodium", na, na if na_used is None else na_used),
        )
        if reported != used
    ]
    if clamped:
        comp["bounded_inputs_note"] = (
            "MELD-Na bounds its inputs per the UNOS specification before use "
            "(creatinine to [1, 4] or 4 on dialysis, bilirubin and INR to a "
            "floor of 1, sodium to [125, 137]), so these differ from what you "
            "supplied: " + "; ".join(clamped) + "."
        )
    if na_used is None:
        comp["sodium_note"] = (
            "MELD-Na applies its sodium term only when the MELD component "
            "exceeds 11, which it does not here, so sodium did not affect this "
            "score."
        )
    return _ok(
        score, f"MELD-Na {score}: {band} 90-day mortality risk", comp, max_score=40
    )


def _ckd_epi(a: Dict[str, Any]) -> Dict[str, Any]:
    """eGFR by CKD-EPI 2021 creatinine equation, race-free (Inker 2021)."""
    # Fix-R48: these two bounds were hand-written here by Fix-R46 (the equation
    # raises scr/kappa to a fractional power, so a non-positive creatinine gave
    # a complex number and the tool answered "type complex doesn't define
    # __round__ method"; a negative age returned a confident "CKD stage G1
    # (normal)"). They now come from the shared helper that enforces the same
    # constraint for every other calculator, so the wording cannot drift
    # between equations.
    scr = _req_number(a, "creatinine", must_exceed=0)  # mg/dL
    age = _req_number(a, "age", must_exceed=0)
    female, sex_note = _resolve_sex(a)
    kappa = 0.7 if female else 0.9
    alpha = -0.241 if female else -0.302
    egfr = (
        142
        * (min(scr / kappa, 1.0) ** alpha)
        * (max(scr / kappa, 1.0) ** -1.200)
        * (0.9938**age)
        * (1.012 if female else 1.0)
    )
    egfr = round(egfr, 1)
    # A GFR above ~150 is not a human physiological value; it means the inputs
    # are wrong, not that the kidneys are normal. Reporting "CKD stage G1
    # (normal)" for an eGFR of 240 -- which creatinine 0.01 mg/dL produces --
    # is affirmatively wrong rather than merely unqualified, so the band is
    # named for what it is instead of being folded into G1.
    if egfr > 150:
        stage = (
            "not stageable (above the physiological range; "
            "check the creatinine value and units)"
        )
    elif egfr >= 90:
        stage = "G1 (normal, >=90)"
    elif egfr >= 60:
        stage = "G2 (mild, 60-89)"
    elif egfr >= 45:
        stage = "G3a (mild-moderate, 45-59)"
    elif egfr >= 30:
        stage = "G3b (moderate-severe, 30-44)"
    elif egfr >= 15:
        stage = "G4 (severe, 15-29)"
    else:
        stage = "G5 (kidney failure, <15)"
    comp = {"creatinine_mg_dL": scr, "age": age, "sex": "female" if female else "male"}
    extra = {"unit": "mL/min/1.73m^2"}
    if sex_note:
        extra["assumptions"] = [sex_note]
    # Conditions under which the number is computable but should not be read as
    # a measurement of this patient's kidney function. Each is silent today, and
    # each pushes eGFR in the direction that causes renally-cleared drugs to be
    # overdosed.
    caveats = []
    if age < 18:
        caveats.append(
            f"Age {age:g} is outside CKD-EPI's adult derivation population; the "
            "equation is not valid in paediatrics -- use a paediatric estimate "
            "(e.g. the CKiD/Schwartz bedside equation) instead."
        )
    elif age > 100:
        caveats.append(
            f"Age {age:g} is beyond the ages CKD-EPI 2021 was derived in; the "
            "age term extrapolates and the result is not validated."
        )
    if scr < 0.2:
        caveats.append(
            f"Serum creatinine {scr:g} mg/dL is below the lower limit of "
            "quantitation of routine assays; the result is driven by a value "
            "no laboratory reports."
        )
    elif scr > 20:
        # The low end was disclosed and the high end was not, so an impossible
        # creatinine came back as a confident "kidney failure" stage with
        # nothing said -- the same silence, in the other direction.
        caveats.append(
            f"Serum creatinine {scr:g} mg/dL is far above the range seen even "
            "in dialysis-dependent kidney failure; check the value and its "
            "units (umol/L is ~88x mg/dL)."
        )
    elif scr < 0.6 and age >= 65:
        caveats.append(
            "Creatinine-based eGFR overestimates true GFR when muscle mass is "
            "low, which is common in the elderly, so this value is likely an "
            "overestimate -- consider cystatin C before dosing renally-cleared "
            "drugs."
        )
    if caveats:
        extra["caveats"] = caveats
    return _ok(
        egfr,
        f"eGFR {egfr} mL/min/1.73m^2 — CKD stage {stage}",
        comp,
        **extra,
    )


# ASCVD 2013 Pooled Cohort Equations (Goff 2013). Coefficients per race/sex group;
# baseline survival S0 and group mean of the linear predictor.
_ASCVD_COEFF = {
    "white_female": {
        "ln_age": -29.799,
        "ln_age_sq": 4.884,
        "ln_tc": 13.540,
        "ln_age_tc": -3.114,
        "ln_hdl": -13.578,
        "ln_age_hdl": 3.149,
        "ln_sbp_treated": 2.019,
        "ln_sbp_untreated": 1.957,
        "smoker": 7.574,
        "ln_age_smoker": -1.665,
        "diabetes": 0.661,
        "s0": 0.9665,
        "mean": -29.18,
    },
    "white_male": {
        "ln_age": 12.344,
        "ln_tc": 11.853,
        "ln_age_tc": -2.664,
        "ln_hdl": -7.990,
        "ln_age_hdl": 1.769,
        "ln_sbp_treated": 1.797,
        "ln_sbp_untreated": 1.764,
        "smoker": 7.837,
        "ln_age_smoker": -1.795,
        "diabetes": 0.658,
        "s0": 0.9144,
        "mean": 61.18,
    },
    "black_female": {
        "ln_age": 17.114,
        "ln_tc": 0.940,
        "ln_hdl": -18.920,
        "ln_age_hdl": 4.475,
        "ln_sbp_treated": 29.291,
        "ln_age_sbp_treated": -6.432,
        "ln_sbp_untreated": 27.820,
        "ln_age_sbp_untreated": -6.087,
        "smoker": 0.691,
        "diabetes": 0.874,
        "s0": 0.9533,
        "mean": 86.61,
    },
    "black_male": {
        "ln_age": 2.469,
        "ln_tc": 0.302,
        "ln_hdl": -0.307,
        "ln_sbp_treated": 1.916,
        "ln_sbp_untreated": 1.809,
        "smoker": 0.549,
        "diabetes": 0.645,
        "s0": 0.8954,
        "mean": 19.54,
    },
}


def _ascvd(a: Dict[str, Any]) -> Dict[str, Any]:
    """10-year ASCVD risk by the 2013 ACC/AHA Pooled Cohort Equations (Goff 2013).

    Valid for age 40-79, non-Hispanic White or African American. Other
    race/ethnicities use the White coefficients (per the guideline)."""
    age = _req_number(a, "age")
    if not 40 <= age <= 79:
        return {
            "status": "error",
            "error": "ASCVD PCE is validated only for ages 40-79",
        }
    # All three enter the equation through math.log, so a non-positive value is
    # a domain error rather than an extreme reading.
    tc = _req_number(a, "total_cholesterol", must_exceed=0)  # mg/dL
    hdl = _req_number(a, "hdl_cholesterol", must_exceed=0)  # mg/dL
    sbp = _req_number(a, "systolic_bp", must_exceed=0)  # mmHg
    treated = _truthy(a.get("bp_treated"))
    smoker = _truthy(a.get("smoker"))
    diabetes = _truthy(a.get("diabetes"))
    female, sex_note = _resolve_sex(a)
    race_raw = a.get("race")
    black = str(race_raw or "").strip().lower() in (
        "black",
        "african american",
        "aa",
    )
    assumptions = []
    if sex_note:
        assumptions.append(sex_note)
    if race_raw is None or str(race_raw).strip() == "":
        assumptions.append(
            "'race' was not supplied; White/other coefficients were assumed "
            "by default (per the Pooled Cohort Equations guideline, which "
            "uses White coefficients for race/ethnicities other than "
            "non-Hispanic Black). This choice materially changes the result "
            "for Black patients — supply 'race' explicitly for an accurate "
            "calculation."
        )

    key = f"{'black' if black else 'white'}_{'female' if female else 'male'}"
    c = _ASCVD_COEFF[key]
    ln_age, ln_tc, ln_hdl, ln_sbp = (
        math.log(age),
        math.log(tc),
        math.log(hdl),
        math.log(sbp),
    )

    s = 0.0
    s += c["ln_age"] * ln_age
    s += c.get("ln_age_sq", 0) * ln_age * ln_age
    s += c["ln_tc"] * ln_tc + c.get("ln_age_tc", 0) * ln_age * ln_tc
    s += c["ln_hdl"] * ln_hdl + c.get("ln_age_hdl", 0) * ln_age * ln_hdl
    if treated:
        s += (
            c["ln_sbp_treated"] * ln_sbp
            + c.get("ln_age_sbp_treated", 0) * ln_age * ln_sbp
        )
    else:
        s += (
            c["ln_sbp_untreated"] * ln_sbp
            + c.get("ln_age_sbp_untreated", 0) * ln_age * ln_sbp
        )
    s += c["smoker"] * (1 if smoker else 0) + c.get("ln_age_smoker", 0) * ln_age * (
        1 if smoker else 0
    )
    s += c["diabetes"] * (1 if diabetes else 0)

    risk = (1 - c["s0"] ** math.exp(s - c["mean"])) * 100
    risk = round(risk, 1)
    if risk < 5:
        band = "low (<5%)"
    elif risk < 7.5:
        band = "borderline (5-7.4%)"
    elif risk < 20:
        band = "intermediate (7.5-19.9%)"
    else:
        band = "high (>=20%)"
    comp = {
        "group": key,
        "age": age,
        "total_cholesterol": tc,
        "hdl": hdl,
        "systolic_bp": sbp,
        "bp_treated": treated,
        "smoker": smoker,
        "diabetes": diabetes,
    }
    extra = {"unit": "percent"}
    if assumptions:
        extra["assumptions"] = assumptions
    return _ok(risk, f"10-year ASCVD risk {risk}% — {band} risk", comp, **extra)


# --------------------------------------------------------------------------- #
# ACMG/AMP germline variant classification (Tavtigian 2020 point system)
# --------------------------------------------------------------------------- #
# The classification workflow splits responsibilities: an outer LLM evaluates
# each of the 28 ACMG/AMP criteria against collected facts and the applicable
# ClinGen specification; this handler only checks that input contract and
# computes the deterministic result. It accepts no caller-supplied score,
# classification, point override, or threshold -- the four input keys below
# are the whole surface.
_ACMG_PATHOGENIC = frozenset(
    {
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
    }
)
_ACMG_BENIGN = frozenset(
    {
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
    }
)
_ACMG_CRITERIA = _ACMG_PATHOGENIC | _ACMG_BENIGN  # exactly 28 codes

# PP5/BP6 are retired per ClinGen SVI guidance; they may be recorded, never
# scored.
_ACMG_RETIRED = frozenset({"PP5", "BP6"})

_ACMG_STATUSES = frozenset(
    {
        "met",
        "not_met",
        "not_assessed",
        "not_applicable",
        "needs_review",
        "deprecated",
    }
)

# Tavtigian 2020 points by applied strength. BA1 is deliberately absent: it
# runs the stand-alone path and never converts to points.
_ACMG_STRENGTH_POINTS = {
    "Supporting": 1,
    "Moderate": 2,
    "Strong": 4,
    "VeryStrong": 8,
}

_ACMG_TOP_KEYS = ("variant_context", "rule_context", "evidence", "blocking_issues")
_ACMG_EVIDENCE_KEYS = (
    "criterion",
    "status",
    "strength",
    "rationale",
    "source_refs",
    "rule_refs",
    "evidence_ids",
)
# Optional fields on an evidence record: raw Biesecker 2024 svi_points on met
# PP1/PP4, gnomAD frequency_observation_ids on met frequency criteria,
# structured source_facts (mandatory on every met record), and assay_type
# (mandatory on every met PS3/BS3 record).
_ACMG_EVIDENCE_OPTIONAL_KEYS = (
    "svi_points",
    "frequency_observation_ids",
    "source_facts",
    "assay_type",
)
_ACMG_CSPEC_STATUSES = frozenset(
    {"released_spec_found", "no_released_spec", "unresolved", "failed"}
)
_ACMG_METHOD = "tavtigian2020"

# Names that belong to another tool of this workflow. They are refused where
# they are misfiled with a pointer to the right field, instead of being accepted
# as aliases everywhere: an alias would let one name mean different things in
# the resolver, the calculator and the compact MCP entry points.
_ACMG_MISFILED_FIELDS = {
    "mondo_id": "a ClinGen_resolve_cspec argument; here it is "
    "variant_context.disease (copy data.scene.mondo_id)",
    "inheritance_id": "a ClinGen_resolve_cspec argument; here it is "
    "variant_context.inheritance_mode (copy data.scene.inheritance_id)",
    "gene": "part of variant_context: {variant, gene, disease, inheritance_mode}",
    "disease": "part of variant_context: {variant, gene, disease, inheritance_mode}",
    "inheritance_mode": "part of variant_context: "
    "{variant, gene, disease, inheritance_mode}",
    "spec_id": "a ClinGen_resolve_cspec field; here it is "
    "rule_context.specification.id",
    "rule_set_id": "read from the resolution snapshot; do not pass it",
    "resolution": "read from rule_context.resolution_id; do not pass a "
    "resolution object",
    "tool_name": "the compact-mode execute_tool argument, not a calculator field",
    "tool_names": "the compact-mode get_tool_info argument, not a calculator field",
}


def _acmg_misfiled(names) -> str:
    """Point at the right field for every misfiled name among ``names``."""
    hints = [
        f"'{name}' is {_ACMG_MISFILED_FIELDS[name]}"
        for name in sorted(names)
        if name in _ACMG_MISFILED_FIELDS
    ]
    return " Field names in this workflow: " + "; ".join(hints) + "." if hints else ""


class _AcmgValidationError(ValueError):
    """Structurally illegal ACMG input, optionally carrying structured details."""

    def __init__(
        self,
        message: str,
        *,
        error_code: Optional[str] = None,
        error_details: Optional[Dict[str, Any]] = None,
    ):
        super().__init__(message)
        self.error_code = error_code
        self.error_details = error_details


def _acmg_error(
    message: str,
    *,
    error_code: Optional[str] = None,
    error_details: Optional[Dict[str, Any]] = None,
) -> _AcmgValidationError:
    return _AcmgValidationError(
        f"ACMG_calculate_classification: {message}",
        error_code=error_code,
        error_details=error_details,
    )


def _acmg_num(value: float):
    """Normalize a point sum for output: integral sums stay int, every
    other value keeps its full computed precision. Display rounding is
    deliberately absent -- at ec350710 the one-decimal rounding of a
    1+2+2.99=5.99 total produced a self-contradictory receipt
    (classification "VUS" computed on the unrounded value beside a
    total_score of 6.0, inside the Likely Pathogenic band; a synthetic
    contract counterexample, not a real clinical case, and not an
    actual Likely Pathogenic return). Classification and total_score
    now both use this same unrounded value (2026-11-09 acceptance
    finding; provenance corrected in the 2026-11-09 closeout)."""
    if float(value).is_integer():
        return int(value)
    return value


def _acmg_fsum(values, what: str) -> float:
    """math.fsum with explicit failure: a sum that overflows the float
    range (or collapses to inf/nan) must surface as status:"error", never
    as a zeroed score or a non-JSON-serializable receipt."""
    try:
        total = math.fsum(values)
    except OverflowError as exc:
        raise _acmg_error(f"{what} overflows the float range") from exc
    if not math.isfinite(total):
        raise _acmg_error(f"{what} is not a finite number")
    return total


def _acmg_classify(total: float) -> str:
    """Map a Tavtigian 2020 point total to its five-tier classification.

    Boundary comparisons are continuous: Pathogenic >= 10, Likely
    Pathogenic >= 6, VUS >= 0, Likely Benign > -7, Benign <= -7. Integer
    totals keep their classic classes (-6 -> Likely Benign, -7 -> Benign);
    the -7 < total < 0 band extends Likely Benign to fractional totals
    (e.g. PP1 0.4 + benign -7 = -6.6), a project decision for svi_points
    input, not a new SVI recommendation.
    """
    if total >= 10:
        return "Pathogenic"
    if total >= 6:
        return "Likely Pathogenic"
    if total >= 0:
        return "VUS"
    if total > -7:
        return "Likely Benign"
    return "Benign"


def _acmg_envelope(data: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "status": "success",
        "data": data,
        "metadata": {"calculator_type": "variant_classification"},
    }


def _acmg_finish(data: Dict[str, Any], response_mode: str) -> Dict[str, Any]:
    if response_mode == "summary":
        summary = summarize_result(data)
        for key in ("warnings", "historical", "degraded"):
            if key in data:
                summary[key] = data[key]
        data = summary
    return _acmg_envelope(data)


def _load_acmg_resolution_snapshot(
    resolution_id: Optional[str], resolution_receipt: Any
):
    """Load or import a verified CSpec snapshot, or return a review reason."""
    if resolution_receipt is not None:
        try:
            from .cspec_runtime import import_cspec_receipt
        except ImportError as exc:
            return None, {
                "reason": "cspec_receipt_import_unavailable",
                "detail": f"cspec_runtime.import_cspec_receipt is unavailable: {exc}",
            }
        try:
            snapshot = import_cspec_receipt(resolution_receipt)
        except (ValueError, OSError) as exc:
            return None, {
                "reason": "cspec_receipt_invalid",
                "detail": str(exc),
                "error_code": getattr(exc, "code", "receipt_invalid"),
                "retryable": getattr(exc, "retryable", False),
            }
        if not isinstance(snapshot, dict) or not isinstance(
            snapshot.get("response"), dict
        ):
            return None, {
                "reason": "cspec_receipt_invalid",
                "detail": "imported CSpec receipt did not return a valid snapshot",
            }
        snapshot_id = snapshot.get("resolution_id") or snapshot["response"].get(
            "resolution_id"
        )
        if not isinstance(snapshot_id, str) or not snapshot_id.strip():
            return None, {
                "reason": "cspec_receipt_invalid",
                "detail": "imported CSpec receipt snapshot is missing resolution_id",
            }
        if resolution_id is not None and resolution_id != snapshot_id:
            return None, {
                "reason": "cspec_receipt_resolution_mismatch",
                "detail": (
                    f"rule_context.resolution_id ({resolution_id!r}) does not "
                    f"match imported resolution_receipt ({snapshot_id!r})"
                ),
                "expected": snapshot_id,
                "received": resolution_id,
            }
        return snapshot, None

    if not isinstance(resolution_id, str) or not resolution_id.strip():
        return None, {
            "reason": "cspec_resolution_missing",
            "detail": (
                "All ACMG classifications require a verified "
                "ClinGen_resolve_cspec resolution_id or resolution_receipt"
            ),
        }
    try:
        snapshot = load_cspec_snapshot(resolution_id)
    except (FileNotFoundError, ValueError, OSError) as exc:
        return None, {
            "reason": "cspec_resolution_unavailable",
            "detail": str(exc),
        }
    return snapshot, None


def _acmg_common_review_reasons(
    incomplete_context,
    cspec_status,
    specification,
    rules_complete,
    combination_method,
    has_receipt,
    material_blocking_issues,
    met_records,
    assay_reasons,
):
    reasons = []
    if material_blocking_issues:
        reasons.append(
            {
                "reason": "blocking_issues_present",
                "detail": list(material_blocking_issues),
            }
        )
    if incomplete_context:
        reasons.append(
            {
                "reason": "incomplete_variant_context",
                "detail": {"blank_or_null_fields": incomplete_context},
            }
        )
    if cspec_status == "released_spec_found" and specification is None:
        reasons.append(
            {
                "reason": "missing_specification_identity",
                "detail": "released_spec_found requires a specification identity",
            }
        )
    if cspec_status in ("unresolved", "failed"):
        reasons.append(
            {
                "reason": "cspec_applicability_unresolved",
                "detail": f"cspec_lookup_status is '{cspec_status}'",
            }
        )
    if rules_complete is False:
        reasons.append(
            {
                "reason": "incomplete_specification_material",
                "detail": "applicable_rules_complete is false",
            }
        )
    if not has_receipt:
        reasons.append(
            {
                "reason": "cspec_resolution_missing",
                "detail": (
                    "All ACMG classifications require a verified "
                    "ClinGen_resolve_cspec resolution_id or resolution_receipt"
                ),
            }
        )
        if cspec_status == "released_spec_found" and combination_method not in {
            _ACMG_METHOD,
            "cspec_combination_v1",
        }:
            reasons.append(
                {
                    "reason": "unsupported_combination_method",
                    "detail": combination_method,
                }
            )
    ba1 = next((item for item in met_records if item["criterion"] == "BA1"), None)
    pathogenic = [
        item["criterion"]
        for item in met_records
        if item["criterion"] in _ACMG_PATHOGENIC
    ]
    if ba1 and pathogenic:
        reasons.append(
            {
                "reason": "ba1_pathogenic_conflict",
                "detail": f"BA1 conflicts with pathogenic evidence: {', '.join(pathogenic)}",
            }
        )
    missing_facts = missing_source_facts_criteria(met_records)
    if missing_facts:
        reasons.append(
            {
                "reason": "missing_source_facts",
                "affected_criteria": missing_facts,
                "detail": (
                    "every met criterion requires non-empty structured "
                    "source_facts ({source_id, subject_id, observation_type, "
                    "observation_id}); "
                    f"missing on: {', '.join(missing_facts)}"
                ),
            }
        )
    shared_facts = shared_source_facts(met_records)
    fact_owners: Dict[str, List[str]] = {}
    for record in met_records:
        for fact in dict.fromkeys(record["evidence_ids"]):
            fact_owners.setdefault(str(fact), []).append(record["criterion"])
    duplicates = {fact: codes for fact, codes in fact_owners.items() if len(codes) > 1}
    if shared_facts or duplicates:
        detail: Dict[str, Any] = {}
        if shared_facts:
            detail["shared_fact_ids"] = {
                fact_id: entry["criteria"] for fact_id, entry in shared_facts.items()
            }
            detail["shared_source_facts"] = shared_facts
        if duplicates:
            detail["shared_evidence_ids"] = duplicates
        reasons.append(
            {
                "reason": "duplicate_scoring_facts",
                "detail": detail,
            }
        )
    reasons.extend(assay_reasons)
    return reasons


# --------------------------------------------------------------------------- #
# Reported literature (reported_literature)
# --------------------------------------------------------------------------- #
# The 28 evidence records say which criteria are met; they do not say which
# reported papers the reviewer counted, which papers report the same
# patients, or which cited papers were set aside and why. reported_literature
# is an optional, closed per-paper registry for exactly that. It sits beside
# the evidence and never enters the arithmetic.
#
# Three rules shape everything below.
#
# 1. A paper is counted only through an explicit link: its record names the
#    criteria it supports and the evidence_ids it contributes, and the link
#    counts only where a met evidence record lists one of those ids. A
#    criterion being met never makes a paper counted by itself -- the
#    reviewer may have met PS4 on other papers entirely.
# 2. The registry describes the evidence, and the evidence can change:
#    ACMG_recalculate_classification replaces records while carrying the
#    original request. A declared "scored" link that no longer resolves is
#    therefore resolved, not refused: the record is reported as not counted,
#    with the reason the current evidence supports and the declaration kept
#    beside it. Only structural lies are errors.
# 3. Missing metadata stays missing. A legacy request supplies no registry,
#    so its list holds the identifiers the evidence cites and nothing else:
#    no patient counts, phenotypes or scoring status are invented, and
#    `scored` is null rather than false. No patient count is ever summed --
#    papers in one case_group overlap by definition.
_ACMG_LITERATURE_KEYS = (
    "citation",
    "pmid",
    "doi",
    "patient_count",
    "phenotype",
    "outcome",
    "locator",
    "verification",
    "case_group",
    "duplicate_of",
    "criteria",
    "evidence_ids",
    "scoring_reason",
)
_ACMG_LITERATURE_REQUIRED = ("citation", "verification", "scoring_reason")
_ACMG_LITERATURE_VERIFICATION = frozenset({"full_text", "abstract_only", "unverified"})
_ACMG_LITERATURE_SCORED = "scored_evidence_link"
# Reasons only the calculator issues: a link the current evidence does not
# support, and an identifier-only record derived from the evidence itself.
_ACMG_LITERATURE_DERIVED_REASONS = frozenset(
    {"not_counted_not_linked", "undetermined"}
)
_ACMG_LITERATURE_REASONS = _ACMG_LITERATURE_DERIVED_REASONS | frozenset(
    {
        _ACMG_LITERATURE_SCORED,
        "not_counted_duplicate",
        "not_counted_criterion_not_met",
        "not_counted_background",
        "not_counted_unverified",
        "not_counted_other",
    }
)
_LITERATURE_PMID = re.compile(r"[1-9][0-9]{0,8}")
_LITERATURE_DOI = re.compile(r"10\.[0-9]{4,9}/\S+")
# Identifier forms recognised inside an evidence record's source_refs. Bare
# digits are deliberately not a PMID and a bare suffix is not a DOI: neither
# can be told from the other identifiers these lists carry.
_CITED_PMID = re.compile(r"(?i)(?<![0-9a-z])pmid\s*[:=#]?\s*([1-9][0-9]{0,8})(?![0-9])")
_CITED_PUBMED_URL = re.compile(
    r"pubmed\.ncbi\.nlm\.nih\.gov/([1-9][0-9]{0,8})(?![0-9])"
)
_CITED_DOI = re.compile(r"(?i)(?<![0-9a-z])doi\s*[:=]\s*(10\.[0-9]{4,9}/[^\s\"]+)")
_CITED_DOI_URL = re.compile(r"(?i)(?:dx\.)?doi\.org/(10\.[0-9]{4,9}/[^\s\"]+)")
_CITED_DOI_BARE = re.compile(r"^\s*(10\.[0-9]{4,9}/[^\s\"]+)")


def _literature_error(
    message: str, index: Optional[int] = None, key: Optional[str] = None
) -> _AcmgValidationError:
    field = "reported_literature" if index is None else f"reported_literature[{index}]"
    if key is not None:
        field += f".{key}"
    return _acmg_error(
        f"{field}: {message}",
        error_code="invalid_reported_literature",
        error_details={"field": field, "index": index},
    )


def _literature_trim_doi(value: str) -> str:
    """Drop what the reference around a DOI left on its tail.

    A closing bracket or angle bracket goes only when more of them close than
    opened: SICI-style DOIs such as
    10.1002/(SICI)1097-4636(1997)39:2<237::AID-JBM10>3.0.CO;2-B carry balanced
    pairs that are part of the name, while "(doi:10.1000/x)" and a markdown
    autolink "<https://doi.org/10.1000/x>" each leave one unbalanced closer.
    """
    value = value.rstrip("\"'.,;:")
    for closer, opener in ((")", "("), (">", "<")):
        while value.endswith(closer) and value.count(closer) > value.count(opener):
            value = value[:-1]
    return value


def _cited_identifiers(reference: str) -> Set[Tuple[str, str]]:
    """The (kind, value) identifiers one source_refs entry names.

    `value` is the PMID digits or the lower-cased DOI, the forms identifiers
    are compared by.
    """
    found: Set[Tuple[str, str]] = set()
    for pattern in (_CITED_PMID, _CITED_PUBMED_URL):
        for match in pattern.finditer(reference):
            found.add(("pmid", match.group(1)))
    for pattern in (_CITED_DOI, _CITED_DOI_URL, _CITED_DOI_BARE):
        for match in pattern.finditer(reference):
            doi = _literature_trim_doi(match.group(1))
            if _LITERATURE_DOI.fullmatch(doi):
                found.add(("doi", doi.lower()))
    return found


def _literature_identifier_keys(record: Dict[str, Any]) -> Set[Tuple[str, str]]:
    keys: Set[Tuple[str, str]] = set()
    if record["pmid"] is not None:
        keys.add(("pmid", record["pmid"]))
    if record["doi"] is not None:
        keys.add(("doi", record["doi"].lower()))
    return keys


def _acmg_validate_reported_literature(
    reported: Any, supplied: bool
) -> Optional[List[Dict[str, Any]]]:
    """Validate the supplied registry and return it normalized; None if absent.

    Every record comes back with all of `_ACMG_LITERATURE_KEYS` present, in
    that order, with absent optionals filled as null or []. Raises on any
    structural fault: this is the input contract, not a review finding. An
    explicit null is not an omission -- the field is either an array or
    absent.
    """
    if not supplied:
        return None
    if not isinstance(reported, list):
        raise _literature_error(
            "must be an array of per-paper records when supplied; omit the "
            "field for a legacy request"
        )
    records: List[Dict[str, Any]] = []
    for index, item in enumerate(reported):
        if not isinstance(item, dict):
            raise _literature_error(
                "each record must be an object describing one paper", index
            )
        extra = set(item) - set(_ACMG_LITERATURE_KEYS)
        if extra:
            raise _literature_error(
                f"unexpected key(s): {', '.join(sorted(extra))}; a per-paper "
                f"record has exactly {', '.join(_ACMG_LITERATURE_KEYS)}",
                index,
            )
        missing = [k for k in _ACMG_LITERATURE_REQUIRED if k not in item]
        if missing:
            raise _literature_error(
                f"missing required key(s): {', '.join(missing)}", index
            )
        record: Dict[str, Any] = {}
        if not isinstance(item["citation"], str) or not item["citation"].strip():
            raise _literature_error(
                f"citation must be a non-blank string, got {item['citation']!r}",
                index,
                "citation",
            )
        record["citation"] = item["citation"]
        for key, pattern, form in (
            ("pmid", _LITERATURE_PMID, "a PubMed id as bare digits"),
            ("doi", _LITERATURE_DOI, "a DOI such as 10.1016/j.ajhg.2023.01.001"),
        ):
            value = item.get(key)
            if value is not None and (
                not isinstance(value, str) or pattern.fullmatch(value) is None
            ):
                raise _literature_error(f"must be {form}, got {value!r}", index, key)
            record[key] = value
        if record["pmid"] is None and record["doi"] is None:
            raise _literature_error("at least one of pmid or doi is required", index)
        count = item.get("patient_count")
        if count is not None and (
            isinstance(count, bool) or not isinstance(count, int) or count < 0
        ):
            raise _literature_error(
                f"patient_count must be a non-negative integer or null "
                f"(unknown), got {count!r}",
                index,
                "patient_count",
            )
        record["patient_count"] = count
        for key in ("phenotype", "outcome", "locator", "case_group", "duplicate_of"):
            value = item.get(key)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise _literature_error(
                    f"{key} must be a non-blank string or null, got {value!r}",
                    index,
                    key,
                )
            record[key] = value
        verification = item["verification"]
        if (
            not isinstance(verification, str)
            or verification not in _ACMG_LITERATURE_VERIFICATION
        ):
            raise _literature_error(
                f"verification must be one of "
                f"{sorted(_ACMG_LITERATURE_VERIFICATION)}, got {verification!r}",
                index,
                "verification",
            )
        record["verification"] = verification
        for key in ("criteria", "evidence_ids"):
            values = item.get(key)
            if values is None:
                values = []
            if not isinstance(values, list):
                raise _literature_error(
                    f"{key} must be a list of non-blank strings", index, key
                )
            cleaned: List[str] = []
            for entry in values:
                if not isinstance(entry, str) or not entry.strip():
                    raise _literature_error(
                        f"every {key} entry must be a non-blank string, got {entry!r}",
                        index,
                        key,
                    )
                if entry in cleaned:
                    raise _literature_error(f"{key} repeats {entry!r}", index, key)
                if key == "criteria" and entry not in _ACMG_CRITERIA:
                    raise _literature_error(
                        f"unknown criterion code in criteria: {entry!r}", index, key
                    )
                cleaned.append(entry)
            record[key] = cleaned
        reason = item["scoring_reason"]
        if not isinstance(reason, str) or reason not in _ACMG_LITERATURE_REASONS:
            raise _literature_error(
                f"scoring_reason must be one of "
                f"{sorted(_ACMG_LITERATURE_REASONS)}, got {reason!r}",
                index,
                "scoring_reason",
            )
        if reason in _ACMG_LITERATURE_DERIVED_REASONS:
            raise _literature_error(
                f"scoring_reason {reason!r} is set only by the calculator "
                "(a link the evidence does not support, or an identifier "
                "cited by the evidence); state an explicit reason",
                index,
                "scoring_reason",
            )
        if reason == _ACMG_LITERATURE_SCORED:
            for key in ("criteria", "evidence_ids"):
                if not record[key]:
                    raise _literature_error(
                        f"scoring_reason 'scored_evidence_link' requires a "
                        f"non-empty {key}: a paper is counted only through the "
                        "criteria it supports and the evidence_ids it shares",
                        index,
                        key,
                    )
        elif record["evidence_ids"]:
            raise _literature_error(
                "evidence_ids is accepted only with scoring_reason "
                "'scored_evidence_link'",
                index,
                "evidence_ids",
            )
        if reason == "not_counted_criterion_not_met" and not record["criteria"]:
            raise _literature_error(
                "scoring_reason 'not_counted_criterion_not_met' requires the "
                "criteria considered",
                index,
                "criteria",
            )
        if (
            reason == "not_counted_duplicate"
            and record["case_group"] is None
            and record["duplicate_of"] is None
        ):
            raise _literature_error(
                "scoring_reason 'not_counted_duplicate' requires case_group or "
                "duplicate_of naming where the same patients are counted",
                index,
                "scoring_reason",
            )
        if reason == "not_counted_unverified" and verification == "full_text":
            raise _literature_error(
                "scoring_reason 'not_counted_unverified' contradicts "
                "verification 'full_text'",
                index,
                "scoring_reason",
            )
        record["scoring_reason"] = reason
        if record["case_group"] is not None and record["duplicate_of"] is not None:
            raise _literature_error(
                "give either case_group or duplicate_of, not both", index
            )
        records.append(record)

    # Cross-record: one record per paper, and every duplicate_of resolving.
    owners: Dict[Tuple[str, str], int] = {}
    for index, record in enumerate(records):
        for key in _literature_identifier_keys(record):
            if key in owners:
                raise _literature_error(
                    f"{key[0]} {record[key[0]]!r} is also used by record "
                    f"{owners[key]}; enter each paper once",
                    index,
                    key[0],
                )
            owners[key] = index
    duplicate_of: List[Optional[int]] = [None] * len(records)
    for index, record in enumerate(records):
        target = record["duplicate_of"]
        if target is None:
            continue
        wanted = (
            {("pmid", target)}
            if _LITERATURE_PMID.fullmatch(target)
            else {("doi", target.lower())}
        )
        matches = [
            other
            for other, candidate in enumerate(records)
            if other != index and _literature_identifier_keys(candidate) & wanted
        ]
        if len(matches) != 1:
            raise _literature_error(
                f"duplicate_of {target!r} must be the pmid or doi of exactly "
                f"one other record; found {len(matches)}",
                index,
                "duplicate_of",
            )
        duplicate_of[index] = matches[0]
    for start in range(len(records)):
        walked: Set[int] = set()
        current = start
        while current is not None:
            if current in walked:
                raise _literature_error(
                    f"duplicate_of forms a cycle at "
                    f"{records[current]['citation']!r}; a cycle leaves no "
                    "record that carries the counted patients",
                    start,
                    "duplicate_of",
                )
            walked.add(current)
            current = duplicate_of[current]
    return records


def _literature_shares(
    criterion: str, ids: Set[str], evidence_by_criterion: Dict[str, Dict[str, Any]]
) -> bool:
    record = evidence_by_criterion.get(criterion)
    return (
        record is not None
        and record["status"] == "met"
        and bool(ids.intersection(record["evidence_ids"]))
    )


def _acmg_literature_score(
    record: Dict[str, Any], evidence_by_criterion: Dict[str, Dict[str, Any]]
) -> Tuple[Optional[bool], List[str], str]:
    """(scored, scored_criteria, scoring_reason) for one record as the evidence
    stands."""
    declared = record["scoring_reason"]
    met_any = any(
        evidence_by_criterion.get(criterion, {}).get("status") == "met"
        for criterion in record["criteria"]
    )
    if declared != _ACMG_LITERATURE_SCORED:
        if declared == "not_counted_criterion_not_met" and met_any:
            return False, [], "not_counted_not_linked"
        return False, [], declared
    ids = set(record["evidence_ids"])
    resolved = [
        criterion
        for criterion in record["criteria"]
        if _literature_shares(criterion, ids, evidence_by_criterion)
    ]
    if resolved:
        return True, resolved, declared
    return (
        False,
        [],
        "not_counted_not_linked" if met_any else "not_counted_criterion_not_met",
    )


def _acmg_literature_citations(
    evidence: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """One component per cited paper, grouped by shared identifier.

    Two identifiers named by the same reference entry are the same paper, and
    so are two entries sharing an identifier; no PMID-to-DOI crosswalk is
    attempted. `cited_by` keeps the status of each citing record, because a
    paper cited for a criterion that was not met was still considered.
    """
    components: List[Dict[str, Any]] = []
    for record in evidence:
        citation = {"criterion": record["criterion"], "status": record["status"]}
        for reference in record["source_refs"]:
            identifiers = _cited_identifiers(reference)
            if not identifiers:
                continue
            hits = [
                component
                for component in components
                if component["identifiers"] & identifiers
            ]
            component = (
                hits[0]
                if hits
                else {"identifiers": set(), "references": [], "cited_by": []}
            )
            for merged in hits[1:]:
                component["identifiers"] |= merged["identifiers"]
                component["references"] += merged["references"]
                component["cited_by"] += merged["cited_by"]
                components.remove(merged)
            if not hits:
                components.append(component)
            component["identifiers"] |= identifiers
            if reference not in component["references"]:
                component["references"].append(reference)
            if citation not in component["cited_by"]:
                component["cited_by"].append(citation)
    return components


def _literature_record_output(
    record: Dict[str, Any],
    reason: str,
    scored: Optional[bool],
    scored_criteria: List[str],
    cited_by: List[Dict[str, Any]],
) -> Dict[str, Any]:
    output: Dict[str, Any] = {}
    for key in _ACMG_LITERATURE_KEYS:
        output[key] = reason if key == "scoring_reason" else record[key]
    if reason != record["scoring_reason"]:
        output["declared_scoring_reason"] = record["scoring_reason"]
    output["scored"] = scored
    output["scored_criteria"] = scored_criteria
    output["cited_by"] = sorted(cited_by, key=lambda citation: citation["criterion"])
    return output


def _acmg_reported_literature(
    records: Optional[List[Dict[str, Any]]], evidence: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """The registry as returned: every supplied record, then every cited
    paper no supplied record covers as an identifier-only `undetermined`
    entry, so nothing the evidence cites is hidden."""
    evidence_by_criterion = {record["criterion"]: record for record in evidence}
    components = _acmg_literature_citations(evidence)
    output: List[Dict[str, Any]] = []
    covered: Set[int] = set()
    for record in records or []:
        keys = _literature_identifier_keys(record)
        hits = [
            index
            for index, component in enumerate(components)
            if component["identifiers"] & keys
        ]
        covered.update(hits)
        scored, scored_criteria, reason = _acmg_literature_score(
            record, evidence_by_criterion
        )
        cited_by: List[Dict[str, Any]] = []
        for index in hits:
            for citation in components[index]["cited_by"]:
                if citation not in cited_by:
                    cited_by.append(citation)
        output.append(
            _literature_record_output(record, reason, scored, scored_criteria, cited_by)
        )
    for index, component in enumerate(components):
        if index in covered:
            continue
        pmids = sorted(
            value for kind, value in component["identifiers"] if kind == "pmid"
        )
        dois = sorted(
            value for kind, value in component["identifiers"] if kind == "doi"
        )
        output.append(
            _literature_record_output(
                {
                    "citation": " | ".join(component["references"]),
                    "pmid": pmids[0] if pmids else None,
                    "doi": dois[0] if dois else None,
                    "patient_count": None,
                    "phenotype": None,
                    "outcome": None,
                    "locator": None,
                    "verification": "unverified",
                    "case_group": None,
                    "duplicate_of": None,
                    "criteria": [],
                    "evidence_ids": [],
                    "scoring_reason": "undetermined",
                },
                "undetermined",
                None,
                [],
                component["cited_by"],
            )
        )
    return output


def _acmg_classification(
    a: Dict[str, Any], *, validation_only: bool = False
) -> Dict[str, Any]:
    """The classification core plus the reported-literature layer.

    ``reported_literature`` is an optional top-level array of closed
    per-paper records (see ``_ACMG_LITERATURE_KEYS``). It is validated here
    and resolved against the evidence; it never reaches the scoring code, so
    points, classification, ``review_reasons`` and ``warnings`` are exactly
    what the core produces without it. Every success envelope, full or
    summary, computed or needs_review, then carries
    ``data.reported_literature`` (always a list) and
    ``data.reported_literature_status``. A request that supplies no array is
    a legacy request: nothing is known about its literature beyond the
    identifiers its evidence records cite, and that uncertainty is kept
    rather than filled in.

    The core validates first, so an invalid request reports the same error
    it reported before this layer existed; a structurally illegal
    literature record is refused the same way (``status: error``,
    ``error_code: invalid_reported_literature``).
    """
    if not isinstance(a, dict):
        return _acmg_classification_core(a, validation_only=validation_only)
    supplied = "reported_literature" in a
    core_args = {key: value for key, value in a.items() if key != "reported_literature"}
    response = _acmg_classification_core(core_args, validation_only=validation_only)
    records = _acmg_validate_reported_literature(
        a.get("reported_literature") if supplied else None, supplied
    )
    literature = _acmg_reported_literature(records, core_args["evidence"])
    response["data"]["reported_literature_status"] = (
        "provided" if supplied else "derived_from_evidence"
    )
    response["data"]["reported_literature"] = literature
    return response


def _acmg_classification_core(
    a: Dict[str, Any], *, validation_only: bool = False
) -> Dict[str, Any]:
    """Deterministic Tavtigian 2020 classification from a full 28-code review.

    Input contract (exact keys, nothing else is accepted):
      * ``variant_context`` -- one normalized variant, gene, disease,
        inheritance mode. Identity/scenario ambiguity belongs in
        ``blocking_issues``, not in extra keys.
      * ``rule_context`` -- CSpec lookup status, specification id/version/
        source, whether the applicable rules were read completely, and the
        combination method (only ``tavtigian2020`` is supported here).
      * ``evidence`` -- exactly 28 records, one per ACMG/AMP code.
      * ``blocking_issues`` -- explicit list; empty when nothing blocks.

    Outcomes: ``computed`` (classification + points + contributions),
    ``needs_review`` (classification null, reasons listed, records kept), or
    ``status: error`` for structurally illegal input.
    """
    unexpected = set(a) - set(_ACMG_TOP_KEYS)
    missing = [k for k in _ACMG_TOP_KEYS if k not in a]
    if missing:
        raise _acmg_error(f"missing required field(s): {', '.join(missing)}")
    if unexpected:
        # Also the guard for callers trying to pre-supply a score or
        # classification: the calculator derives those itself.
        raise _acmg_error(
            f"unexpected field(s): {', '.join(sorted(unexpected))}. Only "
            f"{', '.join(_ACMG_TOP_KEYS)} and the optional "
            "reported_literature are accepted; scores, expected "
            "classifications, point overrides, and thresholds are derived "
            f"here, not supplied.{_acmg_misfiled(unexpected)}"
        )

    variant_context = a["variant_context"]
    if not isinstance(variant_context, dict):
        raise _acmg_error("variant_context must be an object")
    _ACMG_VC_KEYS = ("variant", "gene", "disease", "inheritance_mode")
    _ACMG_VC_OPTIONAL_KEYS = ("genomic_id", "reference_genome")
    missing_vc = [k for k in _ACMG_VC_KEYS if k not in variant_context]
    if missing_vc:
        raise _acmg_error(
            "variant_context is missing field(s): "
            f"{', '.join(missing_vc)} (all four are required; pass null for "
            "unknown disease/inheritance_mode)"
        )
    extra_vc = set(variant_context) - set(_ACMG_VC_KEYS) - set(_ACMG_VC_OPTIONAL_KEYS)
    if extra_vc:
        raise _acmg_error(
            f"unexpected variant_context field(s): {', '.join(sorted(extra_vc))}"
            f"{_acmg_misfiled(extra_vc)}"
        )
    for key in _ACMG_VC_OPTIONAL_KEYS:
        if key in variant_context and (
            not isinstance(variant_context[key], str)
            or not variant_context[key].strip()
        ):
            raise _acmg_error(f"variant_context.{key} must be a non-empty string")
    if variant_context.get("reference_genome") not in {None, "GRCh37", "GRCh38"}:
        raise _acmg_error("variant_context.reference_genome must be GRCh37 or GRCh38")
    for key in ("variant", "gene"):
        value = variant_context[key]
        if not isinstance(value, str) or not value.strip():
            raise _acmg_error(
                f"variant_context.{key} must be a non-empty string, got "
                f"{value!r} (a single normalized variant and its gene); "
                "resolve ambiguity before classifying"
            )
    # disease/inheritance_mode stay open questions as null or blank: the
    # review is kept, but no formal classification is issued from them.
    incomplete_context: List[str] = []
    for key in ("disease", "inheritance_mode"):
        value = variant_context[key]
        if value is None:
            incomplete_context.append(key)
        elif not isinstance(value, str):
            raise _acmg_error(
                f"variant_context.{key} must be a string or null, got {value!r}"
            )
        elif not value.strip():
            incomplete_context.append(key)

    rule_context = a["rule_context"]
    if not isinstance(rule_context, dict):
        raise _acmg_error("rule_context must be an object")
    _ACMG_RC_KEYS = (
        "cspec_lookup_status",
        "specification",
        "applicable_rules_complete",
        "combination_method",
        "resolution_id",
        "resolution_receipt",
        "population_frequency_receipt",
        "response_mode",
    )
    missing_rc = [k for k in _ACMG_RC_KEYS[:4] if k not in rule_context]
    if missing_rc:
        raise _acmg_error("rule_context is missing field(s): " + ", ".join(missing_rc))
    extra_rc = set(rule_context) - set(_ACMG_RC_KEYS)
    if extra_rc:
        raise _acmg_error(
            f"unexpected rule_context field(s): {', '.join(sorted(extra_rc))}"
            f"{_acmg_misfiled(extra_rc)}"
        )
    resolution_id = rule_context.get("resolution_id")
    resolution_receipt = rule_context.get("resolution_receipt")
    cspec_status = rule_context["cspec_lookup_status"]
    if not isinstance(cspec_status, str) or cspec_status not in (_ACMG_CSPEC_STATUSES):
        raise _acmg_error(
            "rule_context.cspec_lookup_status must be one of "
            f"{sorted(_ACMG_CSPEC_STATUSES)}, got {cspec_status!r}"
        )
    combination_method = rule_context["combination_method"]
    if not isinstance(combination_method, str) or not combination_method.strip():
        raise _acmg_error("rule_context.combination_method is required")
    response_mode = rule_context.get("response_mode", "full")
    if response_mode not in ("full", "summary"):
        raise _acmg_error("rule_context.response_mode must be 'full' or 'summary'")
    rules_complete = rule_context["applicable_rules_complete"]
    if not isinstance(rules_complete, bool):
        raise _acmg_error(
            "rule_context.applicable_rules_complete must be a boolean "
            f"(true/false), got {rules_complete!r}"
        )
    specification = rule_context["specification"]
    if specification is not None:
        if not isinstance(specification, dict):
            raise _acmg_error(
                "rule_context.specification must be null or an object, got "
                f"{type(specification).__name__}"
            )
        _ACMG_SPEC_KEYS = ("id", "version", "source_url", "vcep")
        missing_spec = [k for k in _ACMG_SPEC_KEYS if k not in specification]
        if missing_spec:
            raise _acmg_error(
                "specification is missing field(s): " + ", ".join(missing_spec)
            )
        extra_spec = set(specification) - set(_ACMG_SPEC_KEYS)
        if extra_spec:
            raise _acmg_error(
                "unexpected specification field(s): " + ", ".join(sorted(extra_spec))
            )
        for key in _ACMG_SPEC_KEYS:
            value = specification[key]
            if not isinstance(value, str) or not value.strip():
                raise _acmg_error(
                    f"specification.{key} must be a non-empty string, got {value!r}"
                )
        parsed_url = urlparse(specification["source_url"])
        if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
            raise _acmg_error(
                "specification.source_url must be an http(s) URL with a "
                f"host, got {specification['source_url']!r}"
            )
    if cspec_status == "no_released_spec" and specification is not None:
        raise _acmg_error(
            "contradictory rule_context: cspec_lookup_status="
            "'no_released_spec' requires specification=null"
        )

    try:
        material_blocking, info_warnings = split_blocking_issues(
            a["blocking_issues"], _ACMG_CRITERIA
        )
    except ValueError as exc:
        raise _acmg_error(str(exc)) from exc

    evidence = a["evidence"]
    if not isinstance(evidence, list):
        raise _acmg_error(
            f"evidence must be a list of {len(_ACMG_CRITERIA)} records "
            f"(one per ACMG/AMP code), got {type(evidence).__name__}"
        )

    seen: Dict[str, Dict[str, Any]] = {}
    for item in evidence:
        if not isinstance(item, dict):
            raise _acmg_error("each evidence record must be an object")
        extra_keys = (
            set(item) - set(_ACMG_EVIDENCE_KEYS) - set(_ACMG_EVIDENCE_OPTIONAL_KEYS)
        )
        absent = [k for k in _ACMG_EVIDENCE_KEYS if k not in item]
        if absent:
            raise _acmg_error(f"evidence record missing key(s): {', '.join(absent)}")
        if extra_keys:
            # Still catches point overrides smuggled into a record: the
            # only sanctioned numeric field is svi_points, validated below
            # to PP1/PP4 'met' records carrying raw SVI table values.
            raise _acmg_error(
                f"evidence record for {item.get('criterion')!r} has "
                f"unexpected key(s): {', '.join(sorted(extra_keys))}"
            )
        criterion = item["criterion"]
        if not isinstance(criterion, str) or criterion not in _ACMG_CRITERIA:
            raise _acmg_error(f"unknown criterion code: {criterion!r}")
        if criterion in seen:
            raise _acmg_error(f"criterion {criterion} appears more than once")
        status = item["status"]
        if not isinstance(status, str) or status not in _ACMG_STATUSES:
            raise _acmg_error(
                f"{criterion}: status must be one of "
                f"{sorted(_ACMG_STATUSES)}, got {status!r}"
            )
        rationale = item["rationale"]
        if not isinstance(rationale, str):
            raise _acmg_error(
                f"{criterion}: rationale must be a string, got {rationale!r}"
            )
        for ref_key in ("source_refs", "rule_refs", "evidence_ids"):
            refs = item[ref_key]
            if not isinstance(refs, list):
                raise _acmg_error(
                    f"{criterion}: {ref_key} must be a list of identifier strings"
                )
            for ref in refs:
                if not isinstance(ref, str) or not ref.strip():
                    raise _acmg_error(
                        f"{criterion}: every {ref_key} entry must be a "
                        f"non-blank string, got {ref!r}"
                    )
        if "frequency_observation_ids" in item:
            observation_ids = item["frequency_observation_ids"]
            if not isinstance(observation_ids, list) or any(
                not isinstance(observation_id, str) or not observation_id.strip()
                for observation_id in observation_ids
            ):
                raise _acmg_error(
                    f"{criterion}: frequency_observation_ids must be a list of non-blank strings"
                )
        seen[criterion] = item
    absent_codes = sorted(_ACMG_CRITERIA - set(seen))
    if absent_codes:
        raise _acmg_error(f"missing evidence record(s): {', '.join(absent_codes)}")

    for item in evidence:
        criterion = item["criterion"]
        if item["status"] == "met" and criterion in _ACMG_RETIRED:
            raise _acmg_error(
                f"{criterion} is retired (ClinGen SVI PP5/BP6 retirement) "
                "and cannot be met or scored; record it as 'deprecated' "
                "or 'not_applicable'"
            )

    # Aggregate every invalid strength across all 28 records in one error so a
    # caller does not have to fix non-met strengths one round-trip at a time.
    bad_strengths = strength_violations(
        evidence,
        frozenset(_ACMG_STRENGTH_POINTS),
        _ACMG_RETIRED,
        _ACMG_CRITERIA,
        _ACMG_STATUSES,
    )
    if bad_strengths:
        summary = "; ".join(f"{v['field']} ({v['message']})" for v in bad_strengths)
        raise _acmg_error(
            f"invalid strength on {len(bad_strengths)} record(s): {summary}",
            error_code="invalid_evidence_strength",
            error_details={"violations": bad_strengths},
        )

    for item in evidence:
        criterion = item["criterion"]
        status = item["status"]
        if status == "met":
            if not item["rationale"].strip():
                raise _acmg_error(f"{criterion}: 'met' requires a non-empty rationale")
            for ref_key in ("source_refs", "rule_refs", "evidence_ids"):
                if not item[ref_key]:
                    raise _acmg_error(
                        f"{criterion}: 'met' requires non-empty {ref_key}"
                    )
        try:
            validate_source_facts_structure(criterion, item)
            validate_assay_type(criterion, status, item)
        except ValueError as exc:
            raise _acmg_error(str(exc)) from exc
        # 2026-11-03: met PP1/PP4 records may carry their raw SVI
        # point-table value (Biesecker et al., AJHG 2024;111:24-38,
        # Tables 2/3) in svi_points -- fractional values the strength
        # ladder cannot encode (Table 4's 3-3.9 and >=5 tiers have no
        # single-code label). Validated to a positive finite number here;
        # the scoring loop lets it take over that record's arithmetic.
        if "svi_points" in item:
            svi_value = item["svi_points"]
            if criterion not in ("PP1", "PP4"):
                raise _acmg_error(
                    f"{criterion}: svi_points is accepted only on PP1/PP4 "
                    "(raw Biesecker 2024 Table 2/3 values); every other "
                    "criterion scores through the strength ladder"
                )
            if status != "met":
                raise _acmg_error(
                    f"{criterion}: svi_points is only meaningful on a 'met' "
                    "record; drop the field or set the status to 'met'"
                )
            if (
                isinstance(svi_value, bool)
                or not isinstance(svi_value, (int, float))
                or not math.isfinite(svi_value)
                or svi_value <= 0
            ):
                raise _acmg_error(
                    f"{criterion}: svi_points must be a positive finite "
                    f"number (raw SVI table value), got {svi_value!r}"
                )

    # ---- Everything below sees structurally valid input ------------------ #
    met_records = [
        seen[c] for c in sorted(_ACMG_CRITERIA) if seen[c]["status"] == "met"
    ]
    assay_reasons, assay_warnings = assay_review(met_records)
    warnings = info_warnings + assay_warnings
    met_criteria = {item["criterion"] for item in met_records}
    high_frequency = sorted(met_criteria & {"BA1", "BS1"})
    if "PM2" in met_criteria and high_frequency:
        warnings.append(
            {
                "code": "frequency_criteria_conflict",
                "severity": "informational",
                "message": (
                    "PM2 was marked met alongside "
                    + " and ".join(high_frequency)
                    + ". Review the competing frequency evidence and rule applicability."
                ),
                "affected_criteria": ["PM2", *high_frequency],
            }
        )

    def _with_warnings(payload: Dict[str, Any]) -> Dict[str, Any]:
        if warnings:
            payload["warnings"] = list(warnings)
        return payload

    has_receipt = resolution_receipt is not None or (
        resolution_id is not None
        and (not isinstance(resolution_id, str) or bool(resolution_id.strip()))
    )
    common_reasons = _acmg_common_review_reasons(
        incomplete_context,
        cspec_status,
        specification,
        rules_complete,
        combination_method,
        has_receipt,
        material_blocking,
        met_records,
        assay_reasons,
    )
    if common_reasons:
        paused: Dict[str, Any] = {
            "variant_context": variant_context,
            "rule_context": rule_context,
            "evidence": evidence,
            "classification_status": "needs_review",
            "classification": None,
            "review_reasons": common_reasons,
        }
        if cspec_status == "failed":
            paused["degraded"] = True
        return _acmg_finish(_with_warnings(paused), response_mode)

    snapshot, receipt_reason = _load_acmg_resolution_snapshot(
        resolution_id, resolution_receipt
    )
    if receipt_reason is not None:
        return _acmg_finish(
            _with_warnings(
                {
                    "classification_status": "needs_review",
                    "classification": None,
                    "review_reasons": [receipt_reason],
                    "degraded": True,
                    "variant_context": variant_context,
                    "rule_context": rule_context,
                    "evidence": evidence,
                }
            ),
            response_mode,
        )

    resolution_response = snapshot["response"]
    # A field that is not an exact identifier cannot be compared with the
    # receipt at all: that is a malformed request, not a classification
    # pause, and it is reported as an error naming the fields to copy,
    # carrying the structured scene binding details alongside the text. An
    # exact identifier that differs is a genuine mismatch and stays a
    # review reason.
    binding = scene_binding_diagnostic(snapshot, variant_context)
    if binding and binding["kind"] == "format":
        raise _acmg_error(
            binding["message"],
            error_code="cspec_scene_binding_mismatch",
            error_details={
                "reason": "cspec_scene_binding_mismatch",
                "kind": "format",
                "field": binding["field"],
                "expected": binding["expected"],
                "received": binding["received"],
                "resolution_scene": binding["scene"],
            },
        )
    if binding:
        return _acmg_finish(
            _with_warnings(
                {
                    "classification_status": "needs_review",
                    "classification": None,
                    "review_reasons": [
                        {
                            "reason": "cspec_scene_binding_mismatch",
                            "detail": binding["message"],
                            "field": binding["field"],
                            "received": binding["received"],
                            "expected": binding["expected"],
                            "resolution_scene": binding["scene"],
                        }
                    ],
                    "variant_context": variant_context,
                    "rule_context": rule_context,
                    "evidence": evidence,
                }
            ),
            response_mode,
        )

    if resolution_response.get("historical") is True:
        return _acmg_finish(
            _with_warnings(
                {
                    "classification_status": "needs_review",
                    "classification": None,
                    "historical": True,
                    "degraded": True,
                    "resolution": _resolution_block(snapshot),
                    "review_reasons": [
                        {
                            "reason": "historical_snapshot",
                            "detail": (
                                "historical CSpec replay snapshots cannot be "
                                "used for formal classification because current "
                                "index applicability is not reconfirmed; re-run "
                                "ClinGen_resolve_cspec without snapshot_id"
                            ),
                            "resolution_id": resolution_response.get("resolution_id"),
                            "replayed_from": resolution_response.get("replayed_from"),
                        }
                    ],
                    "variant_context": variant_context,
                    "rule_context": rule_context,
                    "evidence": evidence,
                }
            ),
            response_mode,
        )

    population_receipt = rule_context.get("population_frequency_receipt")
    validated_frequency = None
    if population_receipt is not None:
        from .acmg_population_frequency import review_population_frequency_receipt

        review = review_population_frequency_receipt(
            population_receipt, snapshot, variant_context, evidence
        )
        reasons = review["review_reasons"]
        if (
            resolution_response.get("resolution_status") == "resolved"
            and cspec_status != "released_spec_found"
        ):
            reasons.append(
                {
                    "reason": "cspec_resolution_binding_mismatch",
                    "detail": "A Released CSpec receipt requires cspec_lookup_status=released_spec_found.",
                }
            )
        if reasons:
            return _acmg_finish(
                _with_warnings(
                    {
                        "classification_status": "needs_review",
                        "classification": None,
                        "resolution": _resolution_block(snapshot),
                        "review_reasons": reasons,
                        "variant_context": variant_context,
                        "rule_context": rule_context,
                        "evidence": evidence,
                    }
                ),
                response_mode,
            )
        replayed_receipt = review["assessment"]["receipt"]
        validated_frequency = {
            key: replayed_receipt[key]
            for key in (
                "sha256",
                "authority",
                "evaluation",
                "frequency_observation_ids",
            )
        }
        validated_frequency["validations"] = review["frequency_validations"]

    resolution_status = resolution_response.get("resolution_status")
    if resolution_status == "no_applicable_spec":
        if cspec_status != "no_released_spec":
            return _acmg_finish(
                _with_warnings(
                    {
                        "classification_status": "needs_review",
                        "classification": None,
                        "review_reasons": [
                            {
                                "reason": "cspec_resolution_binding_mismatch",
                                "detail": "a no_applicable_spec receipt requires cspec_lookup_status=no_released_spec",
                            }
                        ],
                        "variant_context": variant_context,
                        "rule_context": rule_context,
                        "evidence": evidence,
                    }
                ),
                response_mode,
            )
        generic_resolution = _resolution_block(snapshot)
    elif resolution_status == "resolved":
        if specification is not None:
            if specification["id"] != resolution_response.get(
                "spec_id"
            ) or specification["version"] != resolution_response.get("version"):
                return _acmg_finish(
                    _with_warnings(
                        {
                            "classification_status": "needs_review",
                            "classification": None,
                            "review_reasons": [
                                {
                                    "reason": "cspec_resolution_binding_mismatch",
                                    "detail": "specification id/version does not match the resolution snapshot",
                                }
                            ],
                            "variant_context": variant_context,
                            "rule_context": rule_context,
                            "evidence": evidence,
                        }
                    ),
                    response_mode,
                )
        frequency_option = (
            {"validated_frequency": validated_frequency}
            if validated_frequency is not None
            else {}
        )
        runtime_result = execute_resolution_snapshot(
            snapshot, evidence, combination_method, variant_context, **frequency_option
        )
        if validated_frequency is not None:
            runtime_result["population_frequency"] = validated_frequency
        runtime_result.update(
            {
                "variant_context": variant_context,
                "rule_context": rule_context,
                "evidence": evidence,
            }
        )
        return _acmg_finish(_with_warnings(runtime_result), response_mode)
    else:
        non_exec: Dict[str, Any] = {
            "classification_status": "needs_review",
            "classification": None,
            "review_reasons": [
                {
                    "reason": "cspec_applicability_unresolved",
                    "detail": (
                        "resolution snapshot has non-executable "
                        f"resolution_status {resolution_status!r}"
                    ),
                }
            ],
            "variant_context": variant_context,
            "rule_context": rule_context,
            "evidence": evidence,
        }
        if resolution_status == "lookup_failed":
            non_exec["degraded"] = True
        return _acmg_finish(_with_warnings(non_exec), response_mode)

    ba1 = next((m for m in met_records if m["criterion"] == "BA1"), None)
    scored = [
        m for m in met_records if m["criterion"] != "BA1"
    ]  # BA1 never converts to points

    def _raw_points(record: Dict[str, Any]):
        # A met PP1/PP4 record may carry svi_points (validated above);
        # when present it takes over that record's arithmetic and the
        # strength label stays descriptive. Values are returned as-is:
        # integer ladder points keep their int type (old receipts never
        # carried floats), svi_points keep their computed precision.
        if "svi_points" in record:
            return record["svi_points"]
        return _ACMG_STRENGTH_POINTS[record["strength"]]

    uses_svi_points = any("svi_points" in m for m in scored)

    contributions = []
    for record in scored:
        direction = (
            "pathogenic" if record["criterion"] in _ACMG_PATHOGENIC else "benign"
        )
        points = _raw_points(record)
        entry = {
            "criterion": record["criterion"],
            "strength": record["strength"],
            "points": points if direction == "pathogenic" else -points,
            "direction": direction,
        }
        if "svi_points" in record:
            entry["svi_points"] = record["svi_points"]
        contributions.append(entry)

    # 2026-11-03: with svi_points present the PP1+PP4 locus cap follows the
    # source semantics -- Biesecker 2024 CLAMPS locus evidence at +5.0
    # ("evidence is capped at +5.0 points for all locus evidence"), it does
    # not pause. The integer-only path keeps its fail-closed pause below
    # (Table 4's legal integer combinations never exceed +5, so an integer
    # breach signals a mis-encoded strength).
    # 2026-11-09: the cap is now applied as a POSITIVE budget allocation
    # (budget 5.0; per code, PP1 first then PP4: applied = min(raw,
    # budget); budget -= applied) instead of subtracting the excess back
    # out of the raw total -- at 1e20 the subtraction was absorbed by the
    # float and the entry was zeroed rather than capped. The allocation
    # order (keep PP1, then PP4) matches the previous accounting; the raw
    # values stay visible in svi_points and in the disclosure block.
    locus_evidence = None
    if uses_svi_points:
        locus_records = {
            m["criterion"]: m for m in scored if m["criterion"] in ("PP1", "PP4")
        }
        raw_total = _acmg_fsum(
            (_raw_points(m) for m in locus_records.values()),
            "the PP1+PP4 raw svi_points sum",
        )
        applied_total = min(raw_total, 5.0)
        capped = raw_total > 5.0
        if capped:
            budget = 5.0
            for code in ("PP1", "PP4"):
                entry = next(
                    (c for c in contributions if c["criterion"] == code),
                    None,
                )
                if entry is None:
                    continue
                applied = min(_raw_points(locus_records[code]), budget)
                budget -= applied
                entry["points"] = applied
        locus_evidence = {
            "pp1_points": _acmg_num(_raw_points(locus_records["PP1"]))
            if "PP1" in locus_records
            else 0,
            "pp4_points": _acmg_num(_raw_points(locus_records["PP4"]))
            if "PP4" in locus_records
            else 0,
            "raw_total": _acmg_num(raw_total),
            "cap": 5.0,
            "applied_total": _acmg_num(applied_total),
            "capped": capped,
        }

    pathogenic_points = _acmg_fsum(
        (c["points"] for c in contributions if c["direction"] == "pathogenic"),
        "the pathogenic point sum",
    )
    benign_points = _acmg_fsum(
        (c["points"] for c in contributions if c["direction"] == "benign"),
        "the benign point sum",
    )
    total = _acmg_fsum([pathogenic_points, benign_points], "the total point score")

    uncounted = [
        {
            "criterion": code,
            "status": seen[code]["status"],
            "reason": (
                "retired criterion, never scored"
                if code in _ACMG_RETIRED
                else f"status '{seen[code]['status']}' does not score"
            ),
        }
        for code in sorted(_ACMG_CRITERIA)
        if seen[code]["status"] != "met"
    ]
    if ba1 is not None:
        uncounted.append(
            {
                "criterion": "BA1",
                "status": "met",
                "reason": "stand-alone benign path; not converted to points",
            }
        )

    base: Dict[str, Any] = {
        "variant_context": variant_context,
        "rule_context": rule_context,
        "evidence": evidence,
        "method": {
            "name": _ACMG_METHOD,
            "strength_points": dict(_ACMG_STRENGTH_POINTS),
            "thresholds": {
                "pathogenic": ">= 10",
                "likely_pathogenic": "6 to 9",
                "vus": "0 to 5",
                "likely_benign": "-6 to -1",
                "benign": "<= -7",
            },
        },
        "point_contributions": contributions,
        "pathogenic_points": _acmg_num(pathogenic_points),
        "benign_points": _acmg_num(benign_points),
        "uncounted_records": uncounted,
    }
    if generic_resolution is not None:
        base["resolution"] = generic_resolution
    # Conditional additions only: receipts without svi_points keep their
    # exact pre-existing shape.
    if uses_svi_points:
        base["method"]["svi_points"] = {
            "accepted_on": ["PP1", "PP4"],
            "semantics": (
                "raw Biesecker 2024 Table 2/3 value; overrides the "
                "strength ladder for that record's arithmetic (Table 4's "
                "3-3.9 and >=5 tiers have no single-code label)"
            ),
            "locus_cap": (
                "+5.0 on the PP1+PP4 sum, clamped with disclosure (the "
                "budget is allocated to PP1 first, then PP4); the "
                "integer-only path keeps its fail-closed pause"
            ),
        }
        # Fractional totals classify on the continuous extension of the
        # calibrated cut points (integer receipts keep the classic table).
        base["method"]["thresholds"] = {
            "pathogenic": "total >= 10",
            "likely_pathogenic": "6 <= total < 10",
            "vus": "0 <= total < 6",
            "likely_benign": "-7 < total < 0",
            "benign": "total <= -7",
        }
        base["locus_evidence"] = locus_evidence

    review_reasons: List[Dict[str, Any]] = []
    review_reasons.extend(generic_frequency_reasons(met_records, variant_context))
    if validated_frequency is not None:
        base["population_frequency"] = validated_frequency
    else:
        manual = [
            {
                "criterion": record["criterion"],
                "frequency_observation_ids": record.get(
                    "frequency_observation_ids", []
                ),
            }
            for record in met_records
            if record["criterion"] in ("BA1", "BS1", "PM2")
        ]
        if manual:
            base["population_frequency"] = {
                "authority": {"type": "manual"},
                "evaluation": manual,
            }
    if combination_method != _ACMG_METHOD:
        review_reasons.append(
            {
                "reason": "unsupported_combination_method",
                "detail": (
                    f"combination_method '{combination_method}' is not "
                    f"supported by this fixed {_ACMG_METHOD} point "
                    "integrator (e.g. specification-specific combination "
                    "caps or alternative thresholds); the evidence is kept "
                    "for expert review"
                ),
            }
        )
    # SVI combination caps the fixed integrator can enforce by code identity.
    # Biesecker et al. 2024: locus evidence (PP1 + PP4) is capped at +5.0.
    # Integer-only encoding: a breach pauses (Table 4's legal integer
    # combinations never exceed +5, so this signals a mis-encoded
    # strength). With svi_points the cap was already CLAMPED above per the
    # paper's own wording, and the disclosure block carries the math.
    locus_points = _acmg_fsum(
        (c["points"] for c in contributions if c["criterion"] in ("PP1", "PP4")),
        "the PP1+PP4 point sum",
    )
    if not uses_svi_points and locus_points > 5:
        review_reasons.append(
            {
                "reason": "locus_evidence_cap_exceeded",
                "detail": (
                    f"PP1 + PP4 contribute {locus_points} points, but ClinGen "
                    "SVI caps combined locus evidence at +5 (Biesecker et al. "
                    "2024); supply the raw table values via svi_points -- the "
                    "paper clamps locus evidence at +5.0 -- or reduce the "
                    "applied strengths accordingly"
                ),
            }
        )
    # 2026-11-09 (Batch B): the unconditional PP4+PS4 both-met pause is
    # REMOVED. Biesecker et al. 2024 still say a proband counts for PP4
    # or PS4, never both -- but whether the two proband sets are
    # independent is a case-level fact only the Skill workflow can
    # verify, not something the calculator can see. The workflow now
    # owns it: confirmed independent -> both met score normally;
    # independence unknown -> carry it in blocking_issues (which pauses
    # via blocking_issues_present); confirmed overlap -> assign the
    # shared cases to one code and re-evaluate the other from its
    # remaining independent support (no independent support -> not_met
    # with a rationale). Shared evidence_ids still flag here through
    # duplicate_scoring_facts -- that dedup behavior is unchanged.
    # Pejaver et al. 2022: the summed strength of PP3 and PM1 must not
    # exceed Strong (= 4 points in the Tavtigian 2020 system).
    pp3_pm1_points = _acmg_fsum(
        (c["points"] for c in contributions if c["criterion"] in ("PP3", "PM1")),
        "the PP3+PM1 point sum",
    )
    if pp3_pm1_points > 4:
        review_reasons.append(
            {
                "reason": "pp3_pm1_strength_cap_exceeded",
                "detail": (
                    f"PP3 + PM1 contribute {pp3_pm1_points} points, but "
                    "ClinGen SVI caps their summed strength at Strong = 4 "
                    "points (Pejaver et al. 2022)"
                ),
            }
        )
    if not met_records:
        review_reasons.append(
            {
                "reason": "no_scoring_evidence",
                "detail": (
                    "no criterion is met, so there is nothing to score; a "
                    "classification of VUS requires at least one scored "
                    "criterion (or a positive/negative balance), not the "
                    "absence of evidence"
                ),
            }
        )

    if review_reasons:
        base.update(
            classification_status="needs_review",
            classification=None,
            review_reasons=review_reasons,
        )
        base["note"] = (
            "Provisional point breakdown is retained for the reviewer but "
            "is not a classification."
        )
        return _acmg_finish(_with_warnings(base), response_mode)

    if validation_only:
        return _acmg_envelope(_with_warnings({"classification_status": "validated"}))

    if ba1 is not None:
        base.update(
            classification_status="computed",
            classification="Benign",
            total_score=None,
            ba1_standalone=True,
        )
        return _acmg_finish(_with_warnings(base), response_mode)

    base.update(
        classification_status="computed",
        classification=_acmg_classify(total),
        total_score=_acmg_num(total),
        ba1_standalone=False,
    )
    return _acmg_finish(_with_warnings(base), response_mode)


def _population_frequency_assessment(arguments):
    from .acmg_population_frequency import assess_population_frequency

    return assess_population_frequency(arguments)


_DISPATCH: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
    "cha2ds2_vasc": _cha2ds2_vasc,
    "has_bled": _has_bled,
    "curb_65": _curb_65,
    "qsofa": _qsofa,
    "child_pugh": _child_pugh,
    "wells_dvt": _wells_dvt,
    "wells_pe": _wells_pe,
    "meld_na": _meld_na,
    "ckd_epi": _ckd_epi,
    "ascvd": _ascvd,
    "acmg_classification": _acmg_classification,
    "acmg_prepare_evidence": prepare_evidence,
    "acmg_validate_evidence": validate_evidence,
    "acmg_workflow_info": workflow_info,
    "acmg_assess_population_frequency": _population_frequency_assessment,
    "acmg_ps4_lrcalc": assess_ps4_lrcalc,
    "acmg_recalculate_classification": lambda arguments: recalculate_classification(
        arguments, _acmg_classification
    ),
    "acmg_regional_missense_constraint": assess_regional_missense_constraint,
    "acmg_check_gene_disease_scene": check_gene_disease_scene,
}


@register_tool("ClinicalCalculatorTool")
class ClinicalCalculatorTool(BaseTool):
    """Compute a validated clinical risk score selected by ``fields.calculator``."""

    def __init__(self, tool_config: Dict[str, Any]):
        super().__init__(tool_config)
        self.calculator = tool_config.get("fields", {}).get("calculator")

    def run(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        handler = _DISPATCH.get(self.calculator)
        if handler is None:
            return {
                "status": "error",
                "error": f"Unknown calculator '{self.calculator}'. Available: {', '.join(sorted(_DISPATCH))}",
            }
        try:
            return handler(arguments or {})
        except _AcmgValidationError as e:
            response: Dict[str, Any] = {"status": "error", "error": str(e)}
            if e.error_code is not None:
                response["error_code"] = e.error_code
            if e.error_details is not None:
                response["error_details"] = e.error_details
            return response
        except ValueError as e:
            return {"status": "error", "error": str(e)}
        except Exception as e:  # noqa: BLE001 - tools must never raise
            return {
                "status": "error",
                "error": f"{self.calculator} calculation error: {str(e)}",
            }
