"""Structured CSpec frequency rules and their gnomAD observation binding."""

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List


def _observation_dir() -> Path:
    configured = os.environ.get("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR")
    if configured:
        return Path(configured)
    return Path.home() / ".tooluniverse" / "frequency_observations"


def store_frequency_observation(observation: Dict[str, Any]) -> str:
    """Persist one public gnomAD observation and return its content id."""
    observation_id = observation.get("observation_id")
    if not observation_id:
        canonical = json.dumps(observation, sort_keys=True, separators=(",", ":"))
        import hashlib

        observation_id = "gnomad_" + hashlib.sha256(canonical.encode()).hexdigest()
        observation = dict(observation, observation_id=observation_id)
    directory = _observation_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{observation_id}.json"
    if not path.is_file():
        path.write_text(json.dumps(observation, sort_keys=True), encoding="utf-8")
    return observation_id


def load_frequency_observation(observation_id: str) -> Dict[str, Any]:
    path = _observation_dir() / f"{observation_id}.json"
    if not path.is_file():
        raise FileNotFoundError(f"unknown frequency observation_id: {observation_id}")
    return json.loads(path.read_text(encoding="utf-8"))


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

    upper_threshold = None
    upper_comparator = None
    if threshold_match:
        upper_match = re.search(
            r"(<=|<)\s*(\d+(?:\.\d+)?)\s*(%?)",
            text[threshold_match.end() :],
        )
        if upper_match:
            upper_comparator = upper_match.group(1)
            upper_threshold = float(upper_match.group(2))
            if upper_match.group(3):
                upper_threshold /= 100.0

    exception = None
    exception_match = re.search(r"\bexcept\s+(.+)$", text, re.IGNORECASE)
    if exception_match:
        exception = exception_match.group(1).strip()

    rule.update(
        threshold=threshold,
        comparator=comparator,
        upper_threshold=upper_threshold,
        upper_comparator=upper_comparator,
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
    if rule.get("upper_threshold") is not None:
        if rule["upper_comparator"] == "<=":
            passed = passed and value <= rule["upper_threshold"]
        else:
            passed = passed and value < rule["upper_threshold"]
    return {
        "status": "met" if passed else "not_met",
        "observed_value": value,
        "threshold": threshold,
        "comparator": comparator,
        "measure": rule["measure"],
        "callset": rule["callset"],
        "rule": rule,
    }
