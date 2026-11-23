"""Structured CSpec frequency rules and their gnomAD observation binding."""

import hashlib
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


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _content_id(observation: Dict[str, Any]) -> str:
    content = {
        key: value for key, value in observation.items() if key != "observation_id"
    }
    return "gnomad_" + hashlib.sha256(_canonical(content).encode("utf-8")).hexdigest()


def store_frequency_observation(observation: Dict[str, Any]) -> str:
    """Persist one public gnomAD observation and return its content id."""
    observation_id = _content_id(observation)
    if observation.get("observation_id") not in {None, observation_id}:
        raise ValueError("frequency observation_id does not match its content")
    observation = dict(observation, observation_id=observation_id)
    directory = _observation_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{observation_id}.json"
    if path.is_symlink():
        raise ValueError("frequency observation symlinks are not allowed")
    if not path.is_file():
        path.write_text(json.dumps(observation, sort_keys=True), encoding="utf-8")
    return observation_id


def load_frequency_observation(observation_id: str) -> Dict[str, Any]:
    if not isinstance(observation_id, str) or not re.fullmatch(
        r"gnomad_[0-9a-f]{64}", observation_id
    ):
        raise ValueError(f"invalid frequency observation_id: {observation_id!r}")
    path = _observation_dir() / f"{observation_id}.json"
    if path.is_symlink():
        raise ValueError("frequency observation symlinks are not allowed")
    if not path.is_file():
        raise FileNotFoundError(f"unknown frequency observation_id: {observation_id}")
    observation = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(observation, dict):
        raise ValueError("frequency observation must be an object")
    if (
        observation.get("observation_id") != observation_id
        or _content_id(observation) != observation_id
    ):
        raise ValueError("frequency observation_id does not match its content")
    return observation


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

    explicit_faf = "filtering allele frequency" in lowered or bool(
        re.search(r"\bfaf\b", lowered)
    )
    if "faf95" in lowered:
        measure = "faf95"
    elif "faf99" in lowered:
        measure = "faf99"
    elif explicit_faf:
        measure = None
    elif "allele frequency" in lowered or re.search(r"\baf\b", lowered):
        measure = "af"
    else:
        measure = None
    if "joint" in lowered:
        callset = "joint"
    elif "exome" in lowered:
        callset = "exome"
    elif "genome" in lowered:
        callset = "genome"
    else:
        callset = None
    metric_scope = "grpmax" if "grpmax" in lowered or "popmax" in lowered else "overall"
    ancestry_match = re.search(r"\bancestry\s+([a-z0-9_-]+)", lowered)
    ancestry = ancestry_match.group(1) if ancestry_match else None

    allowed_datasets: List[str] = []
    allowed_releases: List[str] = []
    release_match = re.search(r"\bgnomad\s+v(\d+(?:\.\d+)*)", lowered)
    if release_match:
        release = release_match.group(1)
        major = release.split(".", 1)[0]
        dataset_by_major = {"2": "gnomad_r2_1", "3": "gnomad_r3", "4": "gnomad_r4"}
        if major in dataset_by_major:
            allowed_datasets = [dataset_by_major[major]]
            allowed_releases = [release]
    elif "exac" in lowered:
        allowed_datasets = ["exac"]
        allowed_releases = ["1.0"]
    reference_genome = None
    if allowed_datasets:
        reference_genome = (
            "GRCh37" if allowed_datasets[0] in {"gnomad_r2_1", "exac"} else "GRCh38"
        )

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
        metric_scope=metric_scope,
        callset=callset,
        ancestry=ancestry,
        allowed_datasets=allowed_datasets,
        allowed_releases=allowed_releases,
        reference_genome=reference_genome,
        exception=exception,
    )
    complete = all(
        (
            threshold is not None,
            comparator is not None,
            measure is not None,
            bool(allowed_datasets),
            bool(allowed_releases),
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
    if observation.get("dataset") not in rule["allowed_datasets"]:
        return {
            "status": "unresolved",
            "reason": "dataset_version_mismatch",
            "rule": rule,
        }
    if observation.get("dataset_release") not in rule["allowed_releases"]:
        return {
            "status": "unresolved",
            "reason": "dataset_release_mismatch",
            "rule": rule,
        }
    if observation.get("reference_genome") != rule["reference_genome"]:
        return {"status": "unresolved", "reason": "assembly_mismatch", "rule": rule}
    if observation.get("callset") != rule["callset"]:
        return {
            "status": "evidence_missing",
            "reason": "required_callset_missing",
            "rule": rule,
        }

    if rule.get("exception"):
        if observation.get("founder") is True:
            return {
                "status": "not_met",
                "reason": "founder_variant_excluded",
                "exception": rule["exception"],
                "rule": rule,
            }
        if observation.get("founder") is not False:
            return {
                "status": "unresolved",
                "reason": "founder_status_unknown",
                "exception": rule["exception"],
                "rule": rule,
            }

    if rule["measure"] in {"faf95", "faf99"}:
        faf = observation.get(rule["measure"]) or {}
        value = faf.get("popmax")
        if rule.get("ancestry") and faf.get("popmax_population") != rule["ancestry"]:
            return {
                "status": "evidence_missing",
                "reason": "required_ancestry_missing",
                "rule": rule,
            }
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
        "metric_scope": rule["metric_scope"],
        "callset": rule["callset"],
        "dataset_release": observation["dataset_release"],
        "reference_genome": observation["reference_genome"],
        "rule": rule,
    }
