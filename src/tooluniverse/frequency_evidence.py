"""Structured CSpec frequency rules and their gnomAD observation binding."""

import re
from typing import Any, Dict, List


def parse_frequency_rule(
    criterion: str, strength: str, text: str, source_location: str
) -> Dict[str, Any]:
    """Parse the machine-checkable part of a public frequency rule."""
    rule: Dict[str, Any] = {
        "criterion": criterion,
        "strength": strength,
        "source_location": source_location,
        "text": text,
    }
    if criterion not in {"BA1", "BS1", "PM2"}:
        rule["resolution_status"] = "not_applicable"
        return rule

    lowered = text.casefold()
    threshold_match = re.search(r"(<=|>=|<|>)\s*(\d+(?:\.\d+)?)\s*(%?)", text)
    threshold = None
    comparator = None
    if threshold_match:
        comparator = threshold_match.group(1)
        threshold = float(threshold_match.group(2))
        if threshold_match.group(3):
            threshold /= 100.0

    if "faf95" in lowered:
        measure = "faf95"
    elif "faf99" in lowered:
        measure = "faf99"
    else:
        measure = "af"
    if "joint" in lowered or "grpmax" in lowered:
        callset = "joint"
    elif "exome" in lowered:
        callset = "exome"
    elif "genome" in lowered:
        callset = "genome"
    else:
        callset = None

    allowed_datasets: List[str] = []
    if "gnomad v4" in lowered or "gnomad_r4" in lowered:
        allowed_datasets = ["gnomad_r4"]
    elif "gnomad v3" in lowered or "gnomad_r3" in lowered:
        allowed_datasets = ["gnomad_r3"]
    elif "gnomad v2.1" in lowered or "gnomad_r2_1" in lowered:
        allowed_datasets = ["gnomad_r2_1"]
    elif "exac" in lowered:
        allowed_datasets = ["exac"]

    exception = None
    exception_match = re.search(r"\bexcept\s+(.+)$", text, re.IGNORECASE)
    if exception_match:
        exception = exception_match.group(1).strip()

    rule.update(
        threshold=threshold,
        comparator=comparator,
        measure=measure,
        callset=callset,
        allowed_datasets=allowed_datasets,
        exception=exception,
    )
    complete = all(
        (
            threshold is not None,
            comparator is not None,
            bool(allowed_datasets),
            callset is not None,
        )
    )
    rule["resolution_status"] = "resolved" if complete else "unresolved"
    return rule


def evaluate_frequency_rule(
    rule: Dict[str, Any], observation: Dict[str, Any]
) -> Dict[str, Any]:
    """Evaluate one observation without substituting another measure or callset."""
    if rule.get("resolution_status") != "resolved":
        return {"status": "unresolved", "rule": rule}
    dataset = observation.get("dataset")
    if not any(str(dataset).startswith(prefix) for prefix in rule["allowed_datasets"]):
        return {
            "status": "unresolved",
            "reason": "dataset_version_mismatch",
            "rule": rule,
        }
    if observation.get("callset") != rule["callset"]:
        return {
            "status": "evidence_missing",
            "reason": "required_callset_missing",
            "rule": rule,
        }

    if rule.get("exception") and observation.get("founder") is True:
        return {
            "status": "met",
            "exception": rule["exception"],
            "rule": rule,
        }

    if rule["measure"] in {"faf95", "faf99"}:
        value = (observation.get(rule["measure"]) or {}).get("popmax")
    else:
        value = observation.get("af")
    if value is None:
        return {"status": "evidence_missing", "reason": "measure_missing", "rule": rule}

    threshold = rule["threshold"]
    comparator = rule["comparator"]
    if comparator == "<=":
        passed = value <= threshold
    elif comparator == "<":
        passed = value < threshold
    elif comparator == ">=":
        passed = value >= threshold
    else:
        passed = value > threshold
    return {
        "status": "met" if passed else "not_met",
        "observed_value": value,
        "threshold": threshold,
        "comparator": comparator,
        "measure": rule["measure"],
        "callset": rule["callset"],
        "rule": rule,
    }
