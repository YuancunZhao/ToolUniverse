"""Binding between public CSpec/frequency snapshots and the ACMG calculator."""

import hashlib
import re
from typing import Any, Dict, List, Optional

from .cspec_criterion_enforcement import enforce_released_criteria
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


# An exact identifier, in any of the forms the resolver itself normalizes. A
# value outside these forms cannot be compared with a receipt at all.
_MONDO_EXACT = re.compile(r"MONDO:[0-9]{7}", re.IGNORECASE)
_HP_EXACT = re.compile(r"HP:[0-9]{7}", re.IGNORECASE)
_PLAIN_SYMBOL = re.compile(r"[A-Z0-9][A-Z0-9-]*")
_SCENE_FIELDS = (
    ("gene", "gene", "HGNC gene symbol"),
    ("mondo_id", "disease", "MONDO identifier"),
    ("inheritance_id", "inheritance_mode", "inheritance identifier"),
)
# The spellings cspec_runtime._inheritance reads as each of its two aliased ids.
_INHERITANCE_ALIASES = {
    "HP:0000006": "'AD' or 'Autosomal dominant inheritance'",
    "HP:0000007": "'AR' or 'Autosomal recessive inheritance'",
}


def _exact_scene_value(key: str, value: str | None) -> bool:
    if key == "gene":
        return value is not None and _PLAIN_SYMBOL.fullmatch(value) is not None
    pattern = _MONDO_EXACT if key == "mondo_id" else _HP_EXACT
    return value is not None and pattern.fullmatch(value) is not None


def _accepted_forms(key: str, expected: Any) -> str:
    """The calculator's accepted spellings of the receipt's own scene value."""
    if not isinstance(expected, str):
        return f"copy data.scene.{key} verbatim"
    if key == "mondo_id" and _MONDO_EXACT.fullmatch(expected):
        number = expected.split(":", 1)[1]
        return (
            f"'{expected}', '{expected.replace(':', '_')}', '{number}' or the "
            f"purl.obolibrary.org/obo/MONDO_{number} URI"
        )
    if key == "inheritance_id" and expected in _INHERITANCE_ALIASES:
        return f"'{expected}', {_INHERITANCE_ALIASES[expected]}"
    return f"copy data.scene.{key} verbatim"


def _scene_copy_guide(scene: dict[str, Any]) -> str:
    """The resolver's three scene fields and the calculator fields they feed."""
    return "; ".join(
        f"variant_context.{calculator_field} = data.scene.{key} ({scene.get(key)!r})"
        for key, calculator_field, _label in _SCENE_FIELDS
    )


# The receipt and method fields the skill's copy table binds beside the scene:
# calculator field, resolver field, and where the resolver keeps the value.
_RECEIPT_FIELDS = (
    ("rule_context.resolution_id", "resolution_id", ("resolution_id",)),
    (
        "rule_context.combination_method",
        "combination_method",
        ("combination_method",),
    ),
    ("rule_context.specification.id", "spec_id", ("spec_id",)),
    ("rule_context.specification.version", "version", ("version",)),
    (
        "rule_context.specification.source_url",
        "sources.official_page",
        ("sources", "official_page"),
    ),
)


def _receipt_copy_guide(response: dict[str, Any]) -> str:
    """The receipt and method fields this receipt actually carries, as its own.

    A generic receipt has no specification, so its ``specification`` fields are
    simply not listed rather than shown as empty.
    """
    lines = []
    for calculator_field, resolver_field, path in _RECEIPT_FIELDS:
        value: Any = response
        for name in path:
            value = (value or {}).get(name) if isinstance(value, dict) else None
        if value is not None:
            lines.append(f"{calculator_field} = data.{resolver_field} ({value!r})")
    return "; ".join(lines)


def scene_binding_diagnostic(
    snapshot: dict[str, Any], variant_context: dict[str, Any]
) -> dict[str, Any] | None:
    """Why ``variant_context`` does not bind to the snapshot's verified scene.

    Returns None when the scene matches. Otherwise a dict whose ``kind`` is:

    ``format``
        The calculator field is not an exact identifier, so nothing can be
        compared: a composite display string, a disease name, an abbreviation.
        The message names the resolver's scene fields to copy, and beside them
        the receipt and method fields the calculator binds. Nothing is extracted
        from surrounding text -- an identifier pulled out of a label may belong
        to a different scene than the one the caller meant.
    ``mismatch``
        Exact identifiers that differ from the receipt. The receipt binds one
        scene; the caller must re-resolve, or copy the receipt's scene if that
        is the intended one.
    ``missing``
        The receipt itself has no such scene field (a gene-only receipt).

    ``validate_resolution_scene`` keeps the terse one-line form for callers that
    only report that a pause happened.
    """
    response = snapshot["response"]
    scene = response.get("scene") or {}
    for key, calculator_field, label in _SCENE_FIELDS:
        expected = scene.get(key)
        received = variant_context[calculator_field]
        if key == "gene":
            actual = str(received).strip().upper()
        elif key == "mondo_id":
            actual = _mondo(received)
        else:
            actual = _inheritance(received)
        if actual == expected:
            continue
        binding: dict[str, Any] = {
            "field": key,
            "received": received,
            "expected": expected,
            "scene": {
                name: scene.get(name) for name in ("gene", "mondo_id", "inheritance_id")
            },
        }
        if expected is None:
            binding["kind"] = "missing"
            binding["message"] = (
                f"the verified resolution scene has no {key}: the receipt was "
                "resolved without it. Re-run ClinGen_resolve_cspec with gene, "
                "mondo_id and inheritance_id so the receipt carries the complete "
                f"scene; a receipt without {key} cannot bind this calculation."
            )
            return binding
        # Show what the calculator read when a URI or a raw id was normalized.
        shown = repr(received)
        if actual is not None and actual != received:
            shown += f" (read as {actual!r})"
        if not _exact_scene_value(key, actual):
            binding["kind"] = "format"
            receipt_guide = _receipt_copy_guide(response)
            binding["message"] = (
                f"variant_context.{calculator_field} = {shown} is a composite or "
                f"unrecognized value, not the exact {label} of the verified "
                "resolution scene. Identifiers are compared exactly and none is "
                "extracted from surrounding text. Copy the scene fields of the "
                "ClinGen_resolve_cspec receipt (data.scene) verbatim: "
                f"{_scene_copy_guide(scene)}."
                + (
                    " The receipt and method fields are copied from that same "
                    f"receipt: {receipt_guide}."
                    if receipt_guide
                    else ""
                )
                + f" Accepted exact forms for {key}: "
                f"{_accepted_forms(key, expected)}. If {scene.get('gene')} / "
                f"{scene.get('mondo_id')} / "
                f"{scene.get('inheritance_id')} is not the intended scene, re-run "
                "ClinGen_resolve_cspec with the intended identifiers instead of "
                "copying these."
            )
            return binding
        binding["kind"] = "mismatch"
        binding["message"] = (
            f"variant_context.{calculator_field} = {shown} does not match the "
            "verified resolution scene: receipt "
            f"{response.get('resolution_id')} ({response.get('resolution_status')}, "
            f"{response.get('spec_id')} version {response.get('version')}) binds gene "
            f"{scene.get('gene')!r}, mondo_id {scene.get('mondo_id')!r}, "
            f"inheritance_id {scene.get('inheritance_id')!r}. A receipt binds "
            "exactly one scene. If that is the intended scene, copy data.scene "
            f"verbatim: {_scene_copy_guide(scene)}; otherwise re-run "
            "ClinGen_resolve_cspec with the intended identifiers and use the new "
            "receipt."
        )
        return binding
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
    *,
    validated_frequency: Optional[Dict[str, Any]] = None,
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
    result = _execute_verified_rules(
        snapshot, evidence, verified_method, variant_context, validated_frequency
    )
    return _veto_unsupported(snapshot, result, evidence)


def _execute_verified_rules(
    snapshot: Dict[str, Any],
    evidence: List[Dict[str, Any]],
    verified_method: str,
    variant_context: Dict[str, Any],
    validated_frequency: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Frequency evidence against the verified rules, then the rule executor."""
    spec_id = snapshot["response"].get("spec_id")
    if (
        validated_frequency
        and validated_frequency["authority"]["type"] == "released_cspec"
    ):
        frequency = {"frequency_validations": validated_frequency["validations"]}
    else:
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


def _veto_unsupported(
    snapshot: Dict[str, Any],
    result: Dict[str, Any],
    evidence: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """A formal result rests only on met records the verified page supports.

    The executors read a rule set's rows, points and cross-criterion rules;
    whether the page keeps each criterion, which strengths it shows for it and
    what it says about applying the criterion itself are checked here, against
    the same stored page. Enforcement is a veto: it replaces a computed
    classification, and leaves a pause as its executor wrote it, because a
    pause already issues no classification. A condition the runtime cannot
    evaluate that does not withhold the criterion rides along as a warning.
    """
    reasons, warnings = enforce_released_criteria(snapshot, evidence)
    if warnings:
        result["warnings"] = warnings
    if not reasons or result.get("classification_status") != "computed":
        return result
    vetoed: Dict[str, Any] = {
        "classification_status": "needs_review",
        "classification": None,
        "review_reasons": reasons,
        "method": result.get("method"),
        "resolution": result.get("resolution"),
    }
    if warnings:
        vetoed["warnings"] = warnings
    return vetoed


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
        "population_frequency",
        "ba1_standalone",
        "note",
    ):
        if key in data:
            summary[key] = data[key]
    if (
        data.get("classification_status") == "computed"
        and "point_contributions" in data
    ):
        summary["point_contributions"] = [
            {
                key: item[key]
                for key in ("criterion", "strength", "points")
                if key in item
            }
            for item in data["point_contributions"]
        ]
    return summary
