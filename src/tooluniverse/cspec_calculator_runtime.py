"""Binding between public CSpec/frequency snapshots and the ACMG calculator."""

import hashlib
from typing import Any, Dict, List, Optional

from .cspec_combination import COMBINATION_SOURCES, execute_combination_rules
from .cspec_material import attachment_material_status, discover_attachments
from .cspec_points import GN019_METHOD, execute_gn019_points
from .cspec_runtime import _inheritance, _mondo, load_cspec_snapshot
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


def _snapshot_review(
    snapshot: Dict[str, Any], reason: str, detail: Any
) -> Dict[str, Any]:
    """A review pause that cites the snapshot's own version-bound page.

    The page the snapshot was frozen from is the proof reference a reviewer
    can open; a generic, unversioned catalogue link is not.
    """
    response = snapshot.get("response") or {}
    source_url = (response.get("sources") or {}).get("official_page") or (
        (snapshot.get("public_material") or {}).get("official_page") or {}
    ).get("url")
    data = _review(reason, detail, response.get("spec_id"))
    if source_url:
        data["review_reasons"][0]["source_url"] = source_url
    return data


def _resolution_block(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    response = snapshot["response"]
    resolution = {
        "resolution_id": response["resolution_id"],
        "resolution_status": response["resolution_status"],
        "combination_method": response.get("combination_method"),
        "spec_id": response.get("spec_id"),
        "version": response.get("version"),
        "rule_set_id": response.get("rule_set_id"),
        "historical": bool(response.get("historical", False)),
        "current_index_reconfirmed": bool(
            response.get("current_index_reconfirmed", False)
        ),
        "sources": response.get("sources", {}),
    }
    if "replayed_from" in response:
        resolution["replayed_from"] = response["replayed_from"]
    return resolution


def validate_resolution_scene(
    snapshot: Dict[str, Any], variant_context: Dict[str, Any]
) -> Optional[str]:
    response = snapshot["response"]
    scene = response.get("scene") or {}
    if scene.get("gene") != str(variant_context["gene"]).strip().upper():
        return "gene does not match the verified resolution scene"
    comparisons = (
        ("mondo_id", _mondo(variant_context["disease"])),
        ("inheritance_id", _inheritance(variant_context["inheritance_mode"])),
    )
    for key, actual in comparisons:
        expected = scene.get(key)
        if expected is None:
            return f"{key} is missing from the verified resolution scene"
        if expected != actual:
            return f"{key} does not match the verified resolution scene"
    return None


def _frequency_rule(snapshot: Dict[str, Any], criterion: str, strength: str):
    response = snapshot["response"]
    spec_id = response.get("spec_id")
    material = (snapshot.get("public_material") or {}).get("frequency_rules") or {}
    source = material.get(criterion)
    if not isinstance(source, dict):
        return parse_frequency_rule(
            criterion,
            strength,
            "frequency rule unavailable in the verified public material",
            COMBINATION_SOURCES.get(spec_id, "unresolved"),
        )
    for key in ("spec_id", "version", "rule_set_id"):
        if source.get(key) != response.get(key):
            return parse_frequency_rule(
                criterion, strength, "frequency rule identity mismatch", "unresolved"
            )
    text = source.get("text")
    location = source.get("source_location")
    if (
        not isinstance(text, str)
        or not isinstance(location, str)
        or not location
        or hashlib.sha256(text.encode("utf-8")).hexdigest() != source.get("sha256")
    ):
        return parse_frequency_rule(
            criterion, strength, "frequency rule material is incomplete", "unresolved"
        )
    return parse_frequency_rule(criterion, strength, text, location)


def validate_frequency_evidence(
    snapshot: Dict[str, Any],
    evidence: List[Dict[str, Any]],
    variant_context: Dict[str, Any],
) -> Dict[str, Any]:
    validations = []
    for record in evidence:
        criterion = record["criterion"]
        if criterion not in {"BA1", "BS1", "PM2"} or record["status"] != "met":
            continue
        spec_id = snapshot["response"].get("spec_id")
        genomic_id = variant_context.get("genomic_id")
        reference_genome = variant_context.get("reference_genome")
        if not genomic_id or not reference_genome:
            return _review(
                "frequency_variant_binding_missing",
                "frequency evidence requires variant_context.genomic_id and reference_genome",
                spec_id,
            )
        rule = _frequency_rule(snapshot, criterion, record["strength"])
        if rule["resolution_status"] != "resolved":
            return _review("frequency_rule_unresolved", criterion, spec_id)
        observation_ids = record.get("frequency_observation_ids") or []
        if not observation_ids:
            return _review("frequency_observation_missing", criterion, spec_id)
        outcomes = []
        for observation_id in observation_ids:
            try:
                observation = load_frequency_observation(observation_id)
            except (FileNotFoundError, ValueError) as exc:
                return _review("frequency_observation_missing", str(exc), spec_id)
            if observation.get("variant_id") != genomic_id:
                return _review(
                    "frequency_observation_variant_mismatch",
                    observation_id,
                    spec_id,
                )
            if observation.get("reference_genome") != reference_genome:
                return _review(
                    "frequency_observation_assembly_mismatch",
                    observation_id,
                    spec_id,
                )
            outcome = evaluate_frequency_rule(rule, observation)
            outcome["observation_id"] = observation_id
            outcomes.append(outcome)
        if any(outcome["status"] != "met" for outcome in outcomes):
            return _review("frequency_observation_mismatch", outcomes, spec_id)
        validations.extend(outcomes)
    return {"frequency_validations": validations}


def verify_attachment_material(snapshot: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Pause unless every document the rule set references is verified.

    A snapshot written before attachments were verified cannot say whether its
    rule set referenced a decision tree or a scoring table, so its stored page
    is read again here: any referenced document, or a page without markup,
    pauses and asks for a re-resolution instead of silently executing without
    the material. A page that provably references nothing stays executable.
    """
    response = snapshot["response"]
    material = snapshot.get("public_material") or {}
    status, detail = attachment_material_status(material)
    if status == "verified":
        return None
    if status == "unverified":
        return _snapshot_review(snapshot, "rule_material_unverified", detail)
    page = material.get("official_page") or {}
    items, error = discover_attachments(
        page.get("text") or "",
        response.get("rule_set_id"),
        page.get("url") or "",
        response.get("version"),
    )
    referenced = [item["label"] for item in items or [] if item.get("required")]
    if error or referenced:
        return _snapshot_review(
            snapshot,
            "attachments_unverified",
            {
                "snapshot": "predates attachment verification",
                "page_version": response.get("version"),
                "referenced_documents": referenced or None,
                "discovery": error,
                "action": "re-resolve the scene with ClinGen_resolve_cspec",
            },
        )
    return None


def execute_resolution_snapshot(
    snapshot: Dict[str, Any],
    evidence: List[Dict[str, Any]],
    combination_method: str,
    variant_context: Dict[str, Any],
) -> Dict[str, Any]:
    response = snapshot["response"]
    spec_id = response.get("spec_id")
    if response["resolution_status"] != "resolved":
        return _review(
            "cspec_applicability_unresolved", response["resolution_status"], spec_id
        )
    verified_method = response.get("combination_method") or (
        snapshot.get("public_material", {}).get("combination", {}).get("method")
    )
    if combination_method != verified_method:
        return _review("unsupported_combination_method", combination_method, spec_id)
    if verified_method == GN019_METHOD and any(
        "svi_points" in record for record in evidence
    ):
        return _review(
            "svi_points_not_supported",
            "GN019 official point values cannot be overridden by generic SVI points",
            spec_id,
        )
    scene_error = validate_resolution_scene(snapshot, variant_context)
    if scene_error:
        return _review("cspec_scene_binding_mismatch", scene_error, spec_id)
    material_gap = verify_attachment_material(snapshot)
    if material_gap is not None:
        if verified_method == GN019_METHOD:
            material_gap["method"] = {"name": verified_method}
        material_gap["resolution"] = _resolution_block(snapshot)
        return material_gap
    frequency = validate_frequency_evidence(snapshot, evidence, variant_context)
    if "classification_status" in frequency:
        if verified_method == GN019_METHOD:
            frequency["method"] = {"name": verified_method}
            frequency["resolution"] = _resolution_block(snapshot)
        return frequency
    by_criterion = {record["criterion"]: record for record in evidence}
    if verified_method == GN019_METHOD:
        result = execute_gn019_points(by_criterion, snapshot)
    elif verified_method == "cspec_combination_v1":
        result = execute_combination_rules(by_criterion, snapshot)
    else:
        return _review("unsupported_combination_method", verified_method, spec_id)
    result.update(frequency)
    if "method" not in result:
        result["method"] = {"name": verified_method}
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
