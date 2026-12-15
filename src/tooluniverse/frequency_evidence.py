"""Structured CSpec frequency rules and their gnomAD observation binding."""

import hashlib
import math
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional


def _observation_dir() -> Path:
    configured = os.environ.get("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR")
    if configured:
        return Path(configured).expanduser()
    cache = os.environ.get("TOOLUNIVERSE_CACHE_DIR")
    if cache:
        return Path(cache).expanduser() / "frequency_observations"
    xdg = os.environ.get("XDG_CACHE_HOME")
    if xdg:
        return Path(xdg).expanduser() / "tooluniverse" / "frequency_observations"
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


def generic_observation_problem(observation: Dict[str, Any]) -> Optional[str]:
    """Check provenance and counts, without selecting any clinical threshold."""
    from .gnomad_tool import request_bound_assembly

    source = observation.get("source")
    if not isinstance(source, dict) or not source.get("api_url"):
        return "missing frequency source"
    if any(
        block.get("degraded")
        or block.get("error")
        or block.get("error_code")
        or block.get("lookup_status", "found") != "found"
        or block.get("status", "success") not in ("success", "found")
        for block in (source, observation)
    ):
        return "unsuccessful lookup cannot establish a frequency"
    dataset = observation.get("dataset")
    if not isinstance(dataset, str) or request_bound_assembly(
        dataset
    ) != observation.get("reference_genome"):
        return "frequency dataset and assembly do not agree"
    if not observation.get("dataset_release") or observation.get("callset") not in (
        "joint",
        "exome",
        "genome",
    ):
        return "frequency release or callset missing"
    ac, an = observation.get("ac"), observation.get("an")
    if type(ac) is not int or type(an) is not int or an <= 0 or ac < 0 or ac > an:
        return "a verified AC and positive AN are required"
    af = observation.get("af")
    if af is not None and (
        type(af) not in (float, int)
        or not 0 <= af <= 1
        or not math.isclose(af, ac / an, rel_tol=1e-6)
    ):
        return "allele frequency and counts do not agree"
    return None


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
    if observation.get("observation_kind") not in {None, "frequency"}:
        # An allele-number receipt shares this store and id scheme but carries
        # no frequency; even one that claims an `af` is never scored.
        return {
            "status": "unresolved",
            "reason": "observation_kind_mismatch",
            "rule": rule,
        }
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


# --- All-sites allele numbers -------------------------------------------------
#
# A site allele number (AN) is a different kind of fact from a frequency: it
# says how many alleles were callable at a locus in one callset, not how often
# an allele occurs. It lives in the same content-addressed store as the
# frequency observations and uses the same binding keys -- dataset, release,
# assembly, callset, variant -- so a consumer can bind it with the same
# exactness, and it is tagged `observation_kind="allele_number"` so it can never
# be mistaken for a frequency measure.

ALLELE_NUMBER_KIND = "allele_number"

AN_STATUSES = (
    "positive",
    "zero",
    "no_row",
    "unavailable",
    "mismatch",
    "transport_error",
    "source_error",
)

ALTERNATE_STATUSES = (
    "observed",
    "ac_zero",
    "absent_from_callset",
    "not_found",
    "not_requested",
    "unavailable",
    "mismatch",
    "transport_error",
)

_VERIFIED_ABSENCES = frozenset({"ac_zero", "absent_from_callset", "not_found"})


def classify_allele_number(
    an_status: str, alternate_status: str, allele_specific: bool = True
) -> str:
    """One word for a callset's site AN plus, when known, the allele's presence.

    ``covered_no_alternate`` is reserved for the case that earns it: a
    single-nucleotide allele at a locus with a verified positive AN where the
    allele is verified absent from that callset. A rate limit, a mismatch, an
    unknown source or an indel (whose detectability the per-base AN cannot
    show) all stop at ``verified_positive_an``, so none can be read as a
    verified absence.
    """
    if an_status != "positive":
        return {"zero": "zero_denominator"}.get(an_status, an_status)
    if alternate_status == "observed":
        return "alternate_observed"
    if allele_specific and alternate_status in _VERIFIED_ABSENCES:
        return "covered_no_alternate"
    return "verified_positive_an"


def build_allele_number_observation(
    *,
    locus: str,
    chrom: str,
    pos: int,
    dataset: str,
    dataset_release: str,
    reference_genome: str,
    callset: str,
    an: Optional[int],
    an_status: str,
    alternate_status: str,
    alternate_ac: Optional[int] = None,
    alternate_an: Optional[int] = None,
    variant_id: Optional[str] = None,
    detectability: Optional[Dict[str, Any]] = None,
    source: Optional[Dict[str, Any]] = None,
    row: Optional[Dict[str, Any]] = None,
    semantic_note: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the receipt for one callset's site allele number.

    Only deterministic facts go in: the lookup time is reported on the response,
    never here, because the id is the content hash and the same observation must
    resolve to the same id on every lookup. ``observation_id`` is assigned by
    :func:`store_frequency_observation`.
    """
    if an_status not in AN_STATUSES or alternate_status not in ALTERNATE_STATUSES:
        raise ValueError("unknown allele-number status")
    allele_specific = bool((detectability or {}).get("allele_specific"))
    return {
        "observation_kind": ALLELE_NUMBER_KIND,
        "variant_id": variant_id,
        "locus": locus,
        "chrom": chrom,
        "pos": pos,
        "dataset": dataset,
        "dataset_release": dataset_release,
        "reference_genome": reference_genome,
        "callset": callset,
        "an": an,
        "an_status": an_status,
        "alternate_status": alternate_status,
        "alternate_ac": alternate_ac,
        "alternate_an": alternate_an,
        "status": classify_allele_number(an_status, alternate_status, allele_specific),
        "detectability": detectability,
        "source": source,
        "row": row,
        "semantic_note": semantic_note,
    }


def evaluate_allele_number_observation(
    expectation: Dict[str, Any], observation: Dict[str, Any]
) -> Dict[str, Any]:
    """Bind a stored allele-number receipt to what the caller expects, exactly.

    Dataset, release, assembly and callset must equal the expectation; a
    variant id or locus, when expected, must equal it too. Nothing is filled
    from another callset or release, and a receipt of another kind is refused.
    """
    observation_id = observation.get("observation_id")
    if observation.get("observation_kind") != ALLELE_NUMBER_KIND:
        return {
            "status": "mismatch",
            "reason": "observation_kind_mismatch",
            "observation_id": observation_id,
        }
    exact = (
        ("dataset", "dataset_version_mismatch"),
        ("dataset_release", "dataset_release_mismatch"),
        ("reference_genome", "assembly_mismatch"),
        ("callset", "callset_mismatch"),
    )
    for key, reason in exact:
        if expectation.get(key) != observation.get(key):
            return {
                "status": "mismatch",
                "reason": reason,
                "expected": expectation.get(key),
                "found": observation.get(key),
                "observation_id": observation_id,
            }
    for key, reason in (
        ("variant_id", "variant_mismatch"),
        ("locus", "locus_mismatch"),
    ):
        if expectation.get(key) is not None and expectation.get(key) != observation.get(
            key
        ):
            return {
                "status": "mismatch",
                "reason": reason,
                "expected": expectation.get(key),
                "found": observation.get(key),
                "observation_id": observation_id,
            }
    return {
        "status": "verified",
        "observation_id": observation_id,
        "callset": observation.get("callset"),
        "an": observation.get("an"),
        "an_status": observation.get("an_status"),
        "alternate_status": observation.get("alternate_status"),
        "allele_number_status": observation.get("status"),
        "detectability": observation.get("detectability"),
    }
