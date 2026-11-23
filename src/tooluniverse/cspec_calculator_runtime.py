"""Binding between public CSpec/frequency snapshots and the ACMG calculator."""

from typing import Any, Dict, List

from .cspec_combination import COMBINATION_SOURCES, execute_combination_rules
from .cspec_runtime import load_cspec_snapshot
from .frequency_evidence import (
    evaluate_frequency_rule,
    load_frequency_observation,
    parse_frequency_rule,
)


def _review(reason: str, detail: Any, spec_id: str = None) -> Dict[str, Any]:
    reason_data = {"reason": reason, "detail": detail}
    if spec_id:
        reason_data["source_url"] = COMBINATION_SOURCES.get(spec_id)
    return {
        "classification_status": "needs_review",
        "classification": None,
        "review_reasons": [reason_data],
    }


def _resolution_block(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    response = snapshot["response"]
    return {
        "resolution_id": response["resolution_id"],
        "resolution_status": response["resolution_status"],
        "spec_id": response.get("spec_id"),
        "version": response.get("version"),
        "rule_set_id": response.get("rule_set_id"),
        "historical": True,
        "sources": response.get("sources", {}),
    }


def _frequency_rule(spec_id: str, criterion: str, strength: str):
    if spec_id == "GN003" and criterion == "BA1":
        return parse_frequency_rule(
            criterion,
            strength,
            "Joint Grpmax FAF95 > 0.00056 in gnomAD v4.1",
            COMBINATION_SOURCES[spec_id],
        )
    if spec_id == "GN003" and criterion == "BS1":
        return parse_frequency_rule(
            criterion,
            strength,
            "Joint Grpmax FAF95 >= 0.000043 and <= 0.00056 in gnomAD v4.1",
            COMBINATION_SOURCES[spec_id],
        )
    if spec_id == "GN003" and criterion == "PM2":
        return parse_frequency_rule(
            criterion,
            strength,
            "Joint Grpmax FAF95 < 0.00001 in gnomAD v4.1",
            COMBINATION_SOURCES[spec_id],
        )
    return parse_frequency_rule(
        criterion,
        strength,
        "frequency rule unavailable in the verified public material",
        COMBINATION_SOURCES.get(spec_id, "unresolved"),
    )


def validate_frequency_evidence(
    snapshot: Dict[str, Any], evidence: List[Dict[str, Any]]
) -> Dict[str, Any]:
    validations = []
    for record in evidence:
        criterion = record["criterion"]
        if criterion not in {"BA1", "BS1", "PM2"} or record["status"] != "met":
            continue
        spec_id = snapshot["response"].get("spec_id")
        rule = _frequency_rule(spec_id, criterion, record["strength"])
        if rule["resolution_status"] != "resolved":
            return _review("frequency_rule_unresolved", criterion, spec_id)
        observation_ids = record.get("frequency_observation_ids") or []
        if not observation_ids:
            return _review("frequency_observation_missing", criterion, spec_id)
        outcomes = []
        for observation_id in observation_ids:
            try:
                observation = load_frequency_observation(observation_id)
            except FileNotFoundError:
                return _review("frequency_observation_missing", observation_id, spec_id)
            outcome = evaluate_frequency_rule(rule, observation)
            outcome["observation_id"] = observation_id
            outcomes.append(outcome)
        if not any(outcome["status"] == "met" for outcome in outcomes):
            return _review("frequency_observation_mismatch", criterion, spec_id)
        validations.extend(outcomes)
    return {"frequency_validations": validations}


def execute_resolution_snapshot(
    snapshot: Dict[str, Any], evidence: List[Dict[str, Any]], combination_method: str
) -> Dict[str, Any]:
    response = snapshot["response"]
    spec_id = response.get("spec_id")
    if response["resolution_status"] != "resolved":
        return _review(
            "cspec_applicability_unresolved", response["resolution_status"], spec_id
        )
    if combination_method != "cspec_combination_v1":
        return _review("unsupported_combination_method", combination_method, spec_id)
    if spec_id not in COMBINATION_SOURCES:
        return _review("unsupported_combination_method", spec_id, spec_id)

    frequency = validate_frequency_evidence(snapshot, evidence)
    if "classification_status" in frequency:
        return frequency
    by_criterion = {record["criterion"]: record for record in evidence}
    result = execute_combination_rules(by_criterion, spec_id)
    result.update(frequency)
    result["method"] = {"name": "cspec_combination_v1"}
    result["resolution"] = _resolution_block(snapshot)
    return result


def summarize_result(data: Dict[str, Any]) -> Dict[str, Any]:
    """Compact a result without changing its full auditable counterpart."""
    summary: Dict[str, Any] = {}
    for key in (
        "classification_status",
        "classification",
        "method",
        "resolution",
        "total_score",
        "pathogenic_points",
        "benign_points",
        "review_reasons",
        "combination_matches",
        "strength_overrides",
        "frequency_validations",
        "ba1_standalone",
        "note",
    ):
        if key in data:
            summary[key] = data[key]
    return summary
