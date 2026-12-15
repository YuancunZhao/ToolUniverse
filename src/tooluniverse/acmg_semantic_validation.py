"""Semantic checks on scored ACMG/AMP evidence.

The calculator owns the arithmetic. This module owns what may be counted:
structured ``source_facts`` and their criterion-independent identity, the use of
RNA splicing assay evidence (Walker et al. 2023), functional-only PVS1 checks,
the two severities of ``blocking_issues``, aggregated strength-rule violations,
and the binding of frequency observations on the generic path.

Pure compute. Nothing here assigns or alters a criterion strength.
"""

import hashlib
import json
import unicodedata
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

from .frequency_evidence import ALLELE_NUMBER_KIND, load_frequency_observation

SOURCE_FACT_KEYS = ("source_id", "subject_id", "observation_type", "observation_id")

# The assay types a met PS3/BS3 record may declare.
ASSAY_TYPES = frozenset(
    {"rna_splicing", "protein_function", "expression", "functional_assay"}
)
FUNCTIONAL_ASSAY_TYPES = ASSAY_TYPES - {"rna_splicing"}
# RNA splicing assay evidence is scored through PVS1/BP7, never PS3/BS3
# (ClinGen SVI PVS1 splicing framework, Walker et al. 2023, PMC10357475).
ASSAY_REQUIRED_CRITERIA = frozenset({"PS3", "BS3"})
RNA_REDIRECT = {"PS3": "PVS1", "BS3": "BP7"}
WALKER_2023 = "Walker et al. 2023 (PMC10357475)"
# Source-fact observation types marking experimental RNA splicing evidence.
RNA_OBSERVATION_TYPES = frozenset({"rna_splicing", "intron_retention"})
RNA_CRITERIA = ("BP7", "PVS1")
PREDICTOR_CRITERIA = ("BP4", "PP3")

# Observation types that explicitly declare an independent non-splicing
# computational prediction (exempt from RNA-confirmed splice overlap blocking).
NON_SPLICING_PREDICTION_TYPES = frozenset(
    {
        "missense_prediction",
        "in_silico_missense",
        "protein_prediction",
        "in_silico_protein",
        "non_splicing_prediction",
        "conservation",
    }
)

# Observation types establishing LoF/null variant evidence for PVS1.
LOF_OBSERVATION_TYPES = frozenset(
    {
        "lof",
        "lof_variant",
        "loss_of_function",
        "null_variant",
        "predicted_lof",
        "frameshift",
        "nonsense",
        "stop_gain",
        "start_loss",
        "canonical_splice",
        "exon_deletion",
        "truncating",
    }
)

BLOCKING_SEVERITIES = frozenset({"material", "informational"})
_BLOCKING_REQUIRED_KEYS = ("code", "severity", "message")
_BLOCKING_OPTIONAL_KEYS = ("affected_criteria",)

FREQUENCY_CRITERIA = frozenset({"BA1", "BS1", "PM2"})
_VERIFIED_ABSENCES = frozenset({"ac_zero", "absent_from_callset", "not_found"})


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _text(value: str) -> str:
    """One canonical spacing/case form for a vocabulary-like identifier."""
    return " ".join(unicodedata.normalize("NFKC", value).split()).casefold()


def _identifier(value: str) -> str:
    """Trim an identifier without changing its case (HGVS is case-sensitive)."""
    return unicodedata.normalize("NFKC", value).strip()


# --------------------------------------------------------------------------- #
# source_facts: structure and criterion-independent identity
# --------------------------------------------------------------------------- #
def normalize_source_fact(fact: Dict[str, str]) -> Dict[str, str]:
    """The identity of one source fact, independent of how it was worded."""
    return {
        "source_id": _text(fact["source_id"]),
        "subject_id": _identifier(fact["subject_id"]),
        "observation_type": _text(fact["observation_type"])
        .replace("-", "_")
        .replace(" ", "_"),
        "observation_id": _identifier(fact["observation_id"]),
    }


def source_fact_id(normalized: Dict[str, str]) -> str:
    """SHA-256 fact identity: source + subject + observation identity only.

    Criterion, rationale, strength and evidence_ids are deliberately not part
    of it, so the same fact filed under two codes with two evidence ids is
    still one fact.
    """
    digest = hashlib.sha256(_canonical(normalized).encode("utf-8")).hexdigest()
    return f"fact_{digest}"


def validate_source_facts_structure(
    criterion: str, item: Dict[str, Any]
) -> List[Dict[str, str]]:
    """Validate the structure of ``source_facts`` when supplied.

    Malformed values or fact objects raise ``ValueError`` (structural error).
    Missing or empty ``source_facts`` on a legacy ``met`` record pauses with
    ``needs_review`` (``classification: null``), so RNA PS3/BS3 diagnostics
    still fire even when ``source_facts`` is absent.
    """
    if "source_facts" not in item or item["source_facts"] is None:
        return []
    facts = item["source_facts"]
    if not isinstance(facts, list):
        raise ValueError(
            f"{criterion}: source_facts must be a list of objects with "
            f"{', '.join(SOURCE_FACT_KEYS)}"
        )
    for index, fact in enumerate(facts):
        where = f"{criterion}: source_facts[{index}]"
        if not isinstance(fact, dict):
            raise ValueError(
                f"{where} must be an object with {', '.join(SOURCE_FACT_KEYS)}, "
                f"got {fact!r}"
            )
        absent = [key for key in SOURCE_FACT_KEYS if key not in fact]
        if absent:
            raise ValueError(f"{where} is missing field(s): {', '.join(absent)}")
        extra = sorted(set(fact) - set(SOURCE_FACT_KEYS))
        if extra:
            raise ValueError(f"{where} has unexpected field(s): {', '.join(extra)}")
        for key in SOURCE_FACT_KEYS:
            if not isinstance(fact[key], str) or not fact[key].strip():
                raise ValueError(
                    f"{where}.{key} must be a non-blank string, got {fact[key]!r}"
                )
    return facts


def missing_source_facts_criteria(met_records: List[Dict[str, Any]]) -> List[str]:
    """Met criteria missing non-empty ``source_facts``, in ascending order."""
    return [
        record["criterion"]
        for record in sorted(met_records, key=lambda item: item["criterion"])
        if not (record.get("source_facts") or [])
    ]


def shared_source_facts(
    met_records: List[Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """Source facts filed under more than one met criterion.

    A fact repeated inside one record is not double counting and is collapsed;
    only reuse across met criteria is reported, in ascending criterion order.
    """
    owners: Dict[str, Dict[str, Any]] = {}
    for record in sorted(met_records, key=lambda item: item["criterion"]):
        seen_in_record = set()
        for fact in record.get("source_facts") or []:
            normalized = normalize_source_fact(fact)
            fact_id = source_fact_id(normalized)
            if fact_id in seen_in_record:
                continue
            seen_in_record.add(fact_id)
            entry = owners.setdefault(
                fact_id, {"source_fact": normalized, "criteria": []}
            )
            entry["criteria"].append(record["criterion"])
    return {
        fact_id: entry
        for fact_id, entry in owners.items()
        if len(entry["criteria"]) > 1
    }


# --------------------------------------------------------------------------- #
# assay_type, RNA splicing evidence, and functional-only PVS1
# --------------------------------------------------------------------------- #
def validate_assay_type(
    criterion: str, status: str, item: Dict[str, Any]
) -> Optional[str]:
    """``assay_type`` must be a known type; every met PS3/BS3 must declare one."""
    assay_type = item.get("assay_type")
    if assay_type is not None and assay_type not in ASSAY_TYPES:
        raise ValueError(
            f"{criterion}: assay_type must be one of {sorted(ASSAY_TYPES)}, "
            f"got {assay_type!r}"
        )
    if criterion in ASSAY_REQUIRED_CRITERIA and status == "met" and assay_type is None:
        raise ValueError(
            f"{criterion}: 'met' requires assay_type, one of {sorted(ASSAY_TYPES)}"
        )
    return assay_type


def is_rna_confirmed(record: Dict[str, Any]) -> bool:
    """A record backed by an RNA splicing assay, by declaration or by its facts."""
    if record.get("assay_type") == "rna_splicing":
        return True
    return any(
        normalize_source_fact(fact)["observation_type"] in RNA_OBSERVATION_TYPES
        for fact in record.get("source_facts") or []
    )


def _is_non_splicing_prediction(record: Dict[str, Any]) -> bool:
    """True only when every source_fact names an independent non-splicing prediction."""
    facts = record.get("source_facts") or []
    if not facts:
        return False
    obs_types = [normalize_source_fact(fact)["observation_type"] for fact in facts]
    return all(obs_type in NON_SPLICING_PREDICTION_TYPES for obs_type in obs_types)


def _has_lof_or_rna(record: Dict[str, Any]) -> bool:
    if is_rna_confirmed(record):
        return True
    return any(
        normalize_source_fact(fact)["observation_type"] in LOF_OBSERVATION_TYPES
        for fact in record.get("source_facts") or []
    )


def _is_functional_only_pvs1(record: Dict[str, Any]) -> bool:
    if _has_lof_or_rna(record):
        return False
    if record.get("assay_type") in FUNCTIONAL_ASSAY_TYPES:
        return True
    facts = record.get("source_facts") or []
    return bool(facts) and all(
        normalize_source_fact(fact)["observation_type"] in FUNCTIONAL_ASSAY_TYPES
        for fact in facts
    )


def assay_review(
    met_records: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """RNA splicing misuse, RNA+predictor overlap, and functional-only PVS1.

    Returns ``(review_reasons, warnings)``. Strengths are never touched.
    """
    met = {record["criterion"]: record for record in met_records}
    reasons: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []

    for criterion in sorted(ASSAY_REQUIRED_CRITERIA):
        record = met.get(criterion)
        if record is None or not is_rna_confirmed(record):
            continue
        reasons.append(
            {
                "reason": "invalid_assay_criterion",
                "criterion": criterion,
                "assay_type": record.get("assay_type"),
                "rna_observation_types": [
                    fact["observation_type"]
                    for fact in record.get("source_facts") or []
                    if normalize_source_fact(fact)["observation_type"]
                    in RNA_OBSERVATION_TYPES
                ],
                "detail": (
                    f"{criterion} is met on RNA splicing assay evidence. RNA "
                    "splicing results are evaluated through "
                    f"{RNA_REDIRECT[criterion]} under the ClinGen SVI PVS1 "
                    f"splicing framework ({WALKER_2023}); record them there and "
                    f"reassess {criterion} on functional evidence of its own."
                ),
                "recommended_criteria": [RNA_REDIRECT[criterion]],
                "alternative_criteria": ["PVS1", "BP7"],
                "reference": WALKER_2023,
            }
        )

    # RNA-confirmed PVS1/BP7 + splice PP3 OR BP4 blocks irrespective of
    # direction unless observation_type explicitly exempts an independent
    # non-splicing prediction.
    for rna_criterion in RNA_CRITERIA:
        record = met.get(rna_criterion)
        if record is None or not is_rna_confirmed(record):
            continue
        for predictor in PREDICTOR_CRITERIA:
            pred_record = met.get(predictor)
            if pred_record is None or _is_non_splicing_prediction(pred_record):
                continue
            reasons.append(
                {
                    "reason": "rna_splice_predictor_overlap",
                    "affected_criteria": [rna_criterion, predictor],
                    "detail": (
                        f"{rna_criterion} is met on a confirmed RNA splicing "
                        f"result, which replaces computational splice "
                        f"prediction scored as {predictor} ({WALKER_2023}); "
                        "counting both scores one splicing effect twice unless "
                        "the prediction is an independent non-splicing model."
                    ),
                    "reference": WALKER_2023,
                }
            )

    pvs1 = met.get("PVS1")
    if pvs1 is not None and _is_functional_only_pvs1(pvs1):
        assay_note = (
            f" ({pvs1['assay_type']})" if pvs1.get("assay_type") is not None else ""
        )
        message = (
            f"PVS1 is declared on functional/expression evidence{assay_note} "
            "without LoF/null or RNA-splicing evidence. PVS1 requires "
            "loss-of-function evidence; functional evidence belongs to PS3. "
            "No strength was changed."
        )
        reasons.append(
            {
                "reason": "functional_only_pvs1_requires_lof_evidence",
                "criterion": "PVS1",
                "affected_criteria": ["PVS1"],
                "assay_type": pvs1.get("assay_type"),
                "detail": message,
            }
        )
        warnings.append(
            {
                "code": "functional_only_pvs1_requires_lof_evidence",
                "severity": "informational",
                "affected_criteria": ["PVS1"],
                "message": message,
            }
        )
    return reasons, warnings


# --------------------------------------------------------------------------- #
# blocking_issues: two severities
# --------------------------------------------------------------------------- #
def split_blocking_issues(
    blocking_issues: Any, criteria: FrozenSet[str]
) -> Tuple[List[Any], List[Dict[str, Any]]]:
    """Split ``blocking_issues`` into (material, informational).

    A string is material. An object states its severity; informational entries
    are warnings and never stop a classification.
    """
    if not isinstance(blocking_issues, list):
        raise ValueError(
            "blocking_issues must be a list of non-blank strings or "
            "{code, severity, message, affected_criteria?} objects"
        )
    material: List[Any] = []
    informational: List[Dict[str, Any]] = []
    for index, issue in enumerate(blocking_issues):
        if isinstance(issue, str):
            if not issue.strip():
                raise ValueError(
                    f"blocking_issues entries must be non-blank strings, got {issue!r}"
                )
            material.append(issue)
            continue
        where = f"blocking_issues[{index}]"
        if not isinstance(issue, dict):
            raise ValueError(
                f"{where} must be a non-blank string or an object with code, "
                f"severity and message, got {issue!r}"
            )
        absent = [key for key in _BLOCKING_REQUIRED_KEYS if key not in issue]
        if absent:
            raise ValueError(f"{where} is missing field(s): {', '.join(absent)}")
        extra = sorted(
            set(issue) - set(_BLOCKING_REQUIRED_KEYS) - set(_BLOCKING_OPTIONAL_KEYS)
        )
        if extra:
            raise ValueError(f"{where} has unexpected field(s): {', '.join(extra)}")
        code, severity, message = (
            issue["code"],
            issue["severity"],
            issue["message"],
        )
        if not isinstance(code, str) or not code.strip():
            raise ValueError(f"{where}.code must be a non-blank string, got {code!r}")
        if severity not in BLOCKING_SEVERITIES:
            raise ValueError(
                f"{where}.severity must be one of {sorted(BLOCKING_SEVERITIES)}, "
                f"got {severity!r}"
            )
        if not isinstance(message, str) or not message.strip():
            raise ValueError(
                f"{where}.message must be a non-blank string, got {message!r}"
            )
        entry: Dict[str, Any] = {"code": code, "severity": severity, "message": message}
        if "affected_criteria" in issue:
            affected = issue["affected_criteria"]
            if not isinstance(affected, list) or any(
                item not in criteria for item in affected
            ):
                raise ValueError(
                    f"{where}.affected_criteria must be a list of ACMG/AMP "
                    f"criterion codes, got {affected!r}"
                )
            entry["affected_criteria"] = list(affected)
        if severity == "material":
            material.append(entry)
        else:
            informational.append(entry)
    return material, informational


# --------------------------------------------------------------------------- #
# strength rule: every offending field at once
# --------------------------------------------------------------------------- #
def strength_violations(
    evidence: List[Any],
    ladder: FrozenSet[str],
    retired: FrozenSet[str],
    criteria: FrozenSet[str],
    statuses: FrozenSet[str],
) -> List[Dict[str, Any]]:
    """Every evidence record that breaks the strength rule, with its field path.

    ``met`` needs a legal strength (BA1: ``StandAlone`` or null); every other
    status needs null. Records whose criterion or status is itself invalid are
    skipped here: those are reported as their own errors.
    """
    violations: List[Dict[str, Any]] = []
    for index, item in enumerate(evidence):
        if not isinstance(item, dict):
            continue
        criterion, status, strength = (
            item.get("criterion"),
            item.get("status"),
            item.get("strength"),
        )
        if criterion not in criteria or status not in statuses:
            continue
        path = f"evidence[{index}].strength"
        violation: Optional[str] = None
        if status != "met":
            if strength is not None:
                violation = "strength must be null unless status is 'met'"
        elif criterion in retired:
            violation = None  # a retired code cannot be met; reported separately
        elif criterion == "BA1":
            if strength is not None and strength != "StandAlone":
                violation = (
                    "BA1 applies only at stand-alone strength; it does not "
                    "convert to points"
                )
        elif strength not in ladder:
            violation = (
                f"'met' requires one of {sorted(ladder)} (or 'StandAlone' for "
                f"BA1 only), got {strength!r}"
            )
        if violation is not None:
            violations.append(
                {
                    "field": path,
                    "index": index,
                    "criterion": criterion,
                    "status": status,
                    "strength": strength,
                    "message": f"{criterion}: {violation}",
                }
            )
    return violations


# --------------------------------------------------------------------------- #
# frequency observations on the generic path
# --------------------------------------------------------------------------- #
def _site_an_issue(
    criterion: str, observation_id: str, observation: Dict[str, Any]
) -> Optional[Dict[str, Any]]:
    """Apply site-AN tool semantics: only ``covered_no_alternate`` proves absence."""
    an_status = observation.get("an_status")
    alt_status = observation.get("alternate_status")
    detectability = observation.get("detectability") or {}
    allele_specific = detectability.get("allele_specific") is True
    receipt_status = observation.get("status")
    if an_status != "positive" or alt_status not in _VERIFIED_ABSENCES:
        return {
            "reason": "frequency_observation_mismatch",
            "detail": (
                f"{criterion}: allele_number observation {observation_id} does "
                f"not establish positive AN with verified absence "
                f"(an_status={an_status!r}, alternate_status={alt_status!r})"
            ),
            "affected_criteria": [criterion],
        }
    if not allele_specific or receipt_status != "covered_no_alternate":
        return {
            "reason": "frequency_observation_uncertain_detectability",
            "detail": (
                f"{criterion}: allele_number observation {observation_id} "
                f"(status={receipt_status!r}) has uncertain allele-specific/"
                "indel detectability; only covered_no_alternate verifies absence"
            ),
            "affected_criteria": [criterion],
        }
    return None


def generic_frequency_reasons(
    met_records: List[Dict[str, Any]], variant_context: Dict[str, Any]
) -> List[Dict[str, Any]]:
    """Bind every met BA1/BS1/PM2 to stored observations of this variant.

    Does not require newer fields on otherwise valid existing gnomAD
    observations. Enforces variant and assembly matching and rejects:
    - bare ``not_found`` for PM2 without verified site-AN coverage,
    - any ``allele_number`` observation alone,
    - uncertain indel/allele detectability (keeping site-AN tool semantics).
    """
    reasons: List[Dict[str, Any]] = []
    genomic_id = variant_context.get("genomic_id")
    reference_genome = variant_context.get("reference_genome")
    for record in sorted(met_records, key=lambda item: item["criterion"]):
        criterion = record["criterion"]
        if criterion not in FREQUENCY_CRITERIA:
            continue
        if not genomic_id or not reference_genome:
            reasons.append(
                {
                    "reason": "frequency_variant_binding_missing",
                    "detail": (
                        f"{criterion}: frequency evidence requires "
                        "variant_context.genomic_id and reference_genome"
                    ),
                    "affected_criteria": [criterion],
                }
            )
            continue
        observation_ids = record.get("frequency_observation_ids") or []
        if not observation_ids:
            reasons.append(
                {
                    "reason": "frequency_observation_missing",
                    "detail": (
                        f"{criterion} is met without frequency_observation_ids; a "
                        "met frequency criterion requires observation ids bound "
                        "to this variant"
                    ),
                    "affected_criteria": [criterion],
                }
            )
            continue

        loaded: List[Tuple[str, Dict[str, Any]]] = []
        had_error = False
        for observation_id in dict.fromkeys(observation_ids):
            try:
                observation = load_frequency_observation(observation_id)
            except (OSError, ValueError, TypeError) as exc:
                reasons.append(
                    {
                        "reason": "frequency_observation_missing",
                        "detail": str(exc),
                        "affected_criteria": [criterion],
                    }
                )
                had_error = True
                continue
            lookup_status = observation.get("lookup_status")
            if lookup_status is not None and lookup_status not in {
                "found",
                "not_found",
            }:
                reasons.append(
                    {
                        "reason": "frequency_observation_mismatch",
                        "detail": (
                            f"{criterion}: observation {observation_id} reports "
                            f"non-verified lookup_status {lookup_status!r}"
                        ),
                        "affected_criteria": [criterion],
                    }
                )
                had_error = True
                continue
            if observation.get("variant_id") != genomic_id:
                reasons.append(
                    {
                        "reason": "frequency_observation_variant_mismatch",
                        "detail": {
                            "criterion": criterion,
                            "observation_id": observation_id,
                            "expected": genomic_id,
                            "received": observation.get("variant_id"),
                        },
                        "affected_criteria": [criterion],
                    }
                )
                had_error = True
                continue
            if observation.get("reference_genome") != reference_genome:
                reasons.append(
                    {
                        "reason": "frequency_observation_assembly_mismatch",
                        "detail": {
                            "criterion": criterion,
                            "observation_id": observation_id,
                            "expected": reference_genome,
                            "received": observation.get("reference_genome"),
                        },
                        "affected_criteria": [criterion],
                    }
                )
                had_error = True
                continue
            if (
                observation.get("observation_kind") in (None, "frequency")
                and lookup_status != "not_found"
            ):
                from .frequency_evidence import generic_observation_problem

                problem = generic_observation_problem(observation)
                if problem:
                    reasons.append(
                        {
                            "reason": "frequency_observation_invalid_source",
                            "detail": problem,
                            "affected_criteria": [criterion],
                        }
                    )
                    had_error = True
                    continue
            loaded.append((observation_id, observation))

        if had_error or not loaded:
            continue

        freq_obs = [
            (oid, obs)
            for oid, obs in loaded
            if obs.get("observation_kind") in {None, "frequency"}
        ]
        an_obs = [
            (oid, obs)
            for oid, obs in loaded
            if obs.get("observation_kind") == ALLELE_NUMBER_KIND
        ]
        other_obs = [
            (oid, obs)
            for oid, obs in loaded
            if obs.get("observation_kind")
            not in {None, "frequency", ALLELE_NUMBER_KIND}
        ]
        for oid, obs in other_obs:
            reasons.append(
                {
                    "reason": "frequency_observation_mismatch",
                    "detail": (
                        f"{criterion}: observation {oid} has unsupported "
                        f"observation_kind {obs.get('observation_kind')!r}"
                    ),
                    "affected_criteria": [criterion],
                }
            )
        if other_obs:
            continue

        # Any allele_number receipt alone is rejected on every frequency criterion.
        if an_obs and not freq_obs:
            reasons.append(
                {
                    "reason": "frequency_observation_mismatch",
                    "detail": (
                        f"{criterion}: allele_number observation(s) alone cannot "
                        "support a frequency criterion"
                    ),
                    "affected_criteria": [criterion],
                }
            )
            continue

        if criterion in {"BA1", "BS1"}:
            if an_obs:
                reasons.append(
                    {
                        "reason": "frequency_observation_mismatch",
                        "detail": (
                            f"{criterion}: allele_number observation cannot "
                            f"support {criterion}"
                        ),
                        "affected_criteria": [criterion],
                    }
                )
                continue
            for oid, obs in freq_obs:
                if obs.get("lookup_status") == "not_found":
                    reasons.append(
                        {
                            "reason": "frequency_observation_mismatch",
                            "detail": (
                                f"{criterion}: not_found observation {oid} cannot "
                                f"support {criterion}"
                            ),
                            "affected_criteria": [criterion],
                        }
                    )
            continue

        # PM2: check site-AN tool semantics on any paired allele_number receipts.
        has_verified_coverage = False
        an_failed = False
        for oid, obs in an_obs:
            issue = _site_an_issue(criterion, oid, obs)
            if issue is not None:
                reasons.append(issue)
                an_failed = True
            else:
                has_verified_coverage = True
        if an_failed:
            continue

        for oid, obs in freq_obs:
            detectability = obs.get("detectability")
            if (
                isinstance(detectability, dict)
                and detectability.get("allele_specific") is False
            ):
                reasons.append(
                    {
                        "reason": "frequency_observation_uncertain_detectability",
                        "detail": (
                            f"PM2: observation {oid} has uncertain indel/"
                            "allele-specific detectability"
                        ),
                        "affected_criteria": [criterion],
                    }
                )
                continue
            if obs.get("lookup_status") == "not_found" and not has_verified_coverage:
                reasons.append(
                    {
                        "reason": "frequency_observation_unverified_absence",
                        "detail": (
                            f"PM2: bare not_found observation {oid} without "
                            "verified site-AN coverage (covered_no_alternate) "
                            "cannot prove variant absence"
                        ),
                        "affected_criteria": [criterion],
                    }
                )
    return reasons
