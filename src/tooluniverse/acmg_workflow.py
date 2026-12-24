"""Verified ACMG worksheet preparation and calculation preflight."""

import json
import re
from collections import defaultdict
from functools import lru_cache
from importlib import resources
from importlib.metadata import PackageNotFoundError, version

from jsonschema import Draft202012Validator


def prepare_evidence(arguments):
    from .clinical_calculators_tool import (
        _ACMG_CRITERIA,
        _ACMG_RETIRED,
        _load_acmg_resolution_snapshot,
    )

    snapshot, reason = _load_acmg_resolution_snapshot(
        arguments.get("resolution_id"), arguments.get("resolution_receipt")
    )
    data = {"classification": None}
    if reason:
        return {"status": "success", "data": dict(data, review_reasons=[reason])}
    response = snapshot["response"]
    scene = response.get("scene") or {}
    resolved = response.get("resolution_status")
    spec = None
    if resolved == "resolved":
        material = snapshot.get("public_material") or {}
        spec = {
            "id": response.get("spec_id"),
            "version": response.get("version"),
            "source_url": (response.get("sources") or {}).get("official_page"),
            "vcep": response.get("vcep")
            or (material.get("specification") or {}).get("vcep")
            or ((material.get("specification") or {}).get("affiliation") or {}).get(
                "label"
            ),
        }
        if not spec["vcep"]:
            candidates = (material.get("search") or {}).get("data", [])
            if isinstance(candidates, list):
                for item in candidates:
                    if isinstance(item, dict) and (
                        item.get("specification_id") == spec["id"]
                        and item.get("version") == spec["version"]
                    ):
                        spec["vcep"] = item.get("vcep")
                        break
        if not all(isinstance(v, str) and v for v in spec.values()):
            data["review_reasons"] = [
                {
                    "reason": "specification_identity_incomplete",
                    "detail": "Confirm the missing specification identity against the released index.",
                    "missing_fields": [k for k, v in spec.items() if not v],
                }
            ]
            return {"status": "success", "data": data}

    if (
        response.get("historical") is True
        or resolved not in {"no_applicable_spec", "resolved"}
        or not response.get("combination_method")
        or not all(scene.get(key) for key in ("gene", "mondo_id", "inheritance_id"))
    ):
        data["review_reasons"] = [
            {
                "reason": "cspec_scene_unusable",
                "detail": "Use a current resolution for the exact gene, disease and inheritance mode.",
            }
        ]
        return {"status": "success", "data": data}
    context = {
        "variant": arguments["variant"],
        "gene": scene["gene"],
        "disease": scene["mondo_id"],
        "inheritance_mode": scene["inheritance_id"],
    }
    for field in ("genomic_id", "reference_genome"):
        if field in arguments:
            context[field] = arguments[field]
    rule = {
        "cspec_lookup_status": "released_spec_found" if spec else "no_released_spec",
        "specification": spec,
        "applicable_rules_complete": False,
        "combination_method": response["combination_method"],
        "resolution_id": response["resolution_id"],
        "response_mode": "summary",
    }
    if arguments.get("resolution_receipt") is not None:
        rule["resolution_receipt"] = arguments["resolution_receipt"]
    if spec:
        from .cspec_rules import criterion_guide

        data["cspec_criteria"] = criterion_guide(snapshot, _ACMG_CRITERIA, _ACMG_RETIRED)
    data["request"] = {
        "variant_context": context,
        "rule_context": rule,
        "evidence": [
            {
                "criterion": code,
                "status": "deprecated" if code in _ACMG_RETIRED else "not_assessed",
                "strength": None,
                "rationale": "",
                "source_refs": [],
                "rule_refs": [],
                "evidence_ids": [],
            }
            for code in sorted(_ACMG_CRITERIA)
        ],
        "blocking_issues": [],
    }
    return {"status": "success", "data": data}


@lru_cache(maxsize=1)
def _calculator_schema():
    path = resources.files("tooluniverse").joinpath(
        "data/clinical_calculators_tools.json"
    )
    return next(
        entry["parameter"]
        for entry in json.loads(path.read_text(encoding="utf-8"))
        if entry["name"] == "ACMG_calculate_classification"
    )


def _field_path(parts):
    return "".join(
        f"[{value}]" if isinstance(value, int) else f".{value}" for value in parts
    ).lstrip(".")


def _evidence_warnings(evidence):
    """Prompt human review when facts lack a parental audit or look duplicated."""
    warnings = []
    by_observation = defaultdict(list)
    for record in evidence:
        if not isinstance(record, dict) or record.get("status") != "met":
            continue
        criterion = record.get("criterion")
        facts = record.get("source_facts") or []
        if not isinstance(facts, list) or not isinstance(criterion, str):
            continue
        facts = [
            f
            for f in facts
            if isinstance(f, dict)
            and all(
                isinstance(f.get(k), str) and f[k].strip()
                for k in ("subject_id", "observation_type", "observation_id")
            )
        ]
        types = {
            f["observation_type"].casefold().replace("-", "_").replace(" ", "_")
            for f in facts
        }
        if criterion in {"PS2", "PM6"}:
            missing = []
            if not types.intersection({"parental_testing", "trio_testing"}):
                missing.append("parental_testing")
            if not types.intersection(
                {"parentage_confirmation", "parental_relationship"}
            ):
                missing.append("parentage_status")
            if not types.intersection(
                {"phenotype", "phenotype_match", "phenotype_specificity"}
            ):
                missing.append("phenotype_specificity")
            if missing:
                warnings.append(
                    {
                        "code": "de_novo_support_needs_review",
                        "severity": "informational",
                        "affected_criteria": [criterion],
                        "missing_fields": missing,
                        "message": "Verify the original report for parental testing, relationship status and phenotype specificity.",
                    }
                )
        for fact in facts:
            identifier = re.sub(r"[^\w]", "", fact["observation_id"].casefold())
            if identifier:
                key = (
                    fact["subject_id"],
                    fact["observation_type"].casefold(),
                    identifier,
                )
                by_observation[key].append(criterion)
    overlaps = sorted(
        {
            tuple(sorted(set(items)))
            for items in by_observation.values()
            if len(set(items)) > 1
        }
    )
    for criteria in overlaps:
        warnings.append(
            {
                "code": "possible_duplicate_observation",
                "severity": "informational",
                "affected_criteria": list(criteria),
                "message": "Similar observation identifiers appear for the same subject and observation type. Compare original records.",
            }
        )
    return warnings


# The four fields ACMG_calculate_classification takes at its top level.
_CALCULATOR_KEYS = ("variant_context", "rule_context", "evidence", "blocking_issues")
# The optional fifth: supplied in either shape, and bound by the same
# agree-or-refuse rule, since two different registries cannot both be right.
_CALCULATOR_OPTIONAL_KEYS = ("reported_literature",)
# Marks a field the wrapped request does not carry at all; None is a legal value.
_ABSENT = object()

_FORMS = (
    '{"request": {...}}',
    "the calculator's four top-level fields variant_context, rule_context, "
    "evidence and blocking_issues",
)


def _refuse(message, code, details):
    return {
        "status": "error",
        "error": f"ACMG_validate_evidence: {message}",
        "error_code": code,
        "error_details": details,
    }


def _calculator_request(arguments):
    """The calculator request inside *arguments*, or a refusal in its place.

    `ACMG_calculate_classification` takes its four fields at the top level;
    the preflight used to take only the same request wrapped as
    ``{"request": {...}}``, so the calculator's own shape reached it as a
    KeyError and both shapes together were answered from ``request`` alone,
    with the top-level fields silently dropped. Either shape is accepted now.
    Supplied together they must agree: a field that differs, or that one
    shape has and the other lacks, is rejected by name, and neither shape is
    preflighted. Anything else at the top level is carried into the request so
    the calculator's schema reports it; nothing is dropped for being unknown.
    A request supplied alone is preflighted as it is, as it always was.
    """
    request = arguments.get("request")
    top_level = {key: value for key, value in arguments.items() if key != "request"}
    if request is None:
        if not top_level:
            return None, _refuse(
                f"pass the request either as {_FORMS[0]} or as {_FORMS[1]}.",
                "invalid_request",
                {
                    "accepted_forms": list(_FORMS),
                    "next_steps": [
                        'Pass the whole request as {"request": {...}}, exactly '
                        "as ACMG_calculate_classification would take it.",
                        "Or pass variant_context, rule_context, evidence and "
                        "blocking_issues at the top level.",
                    ],
                },
            )
        return top_level, None
    if not isinstance(request, dict):
        # A non-object cannot agree with anything it sits beside; alone, the
        # schema check below reports it, as it always did.
        fields = sorted(top_level)
        return (None, _conflicting(fields)) if fields else (request, None)
    fields = sorted(
        key
        for key, value in top_level.items()
        if key in _CALCULATOR_KEYS + _CALCULATOR_OPTIONAL_KEYS
        and request.get(key, _ABSENT) != value
    )
    if fields:
        return None, _conflicting(fields)
    if not top_level:
        return request, None
    # A new object: the caller's request is not written into.
    merged = dict(top_level)
    merged.update(request)
    return merged, None


def _conflicting(fields):
    listed = ", ".join(fields)
    return _refuse(
        "'request' and the top-level fields disagree on "
        f"{listed}; pass the request in one shape.",
        "conflicting_request_forms",
        {
            "fields": fields,
            "next_steps": [
                f"Pass the request once: either as {_FORMS[0]} or as {_FORMS[1]}.",
                "Or make both copies of the field(s) identical.",
            ],
        },
    )


def validate_evidence(arguments):
    from .clinical_calculators_tool import _AcmgValidationError, _acmg_classification

    request, refusal = _calculator_request(arguments)
    if refusal is not None:
        return refusal
    errors = [
        {
            "path": _field_path(error.absolute_path),
            "reason": "schema_validation",
            "detail": error.message,
            "expected": error.validator_value,
        }
        for error in sorted(
            Draft202012Validator(_calculator_schema()).iter_errors(request),
            key=lambda item: (_field_path(item.absolute_path), item.message),
        )
    ]
    evidence = request.get("evidence", []) if isinstance(request, dict) else []
    warnings = _evidence_warnings(evidence) if isinstance(evidence, list) else []
    reasons = []
    literature = {}
    if not errors:
        try:
            result = _acmg_classification(request, validation_only=True)["data"]
        except _AcmgValidationError as exc:
            detail = exc.error_details or {}
            field = {
                "mondo_id": "disease",
                "inheritance_id": "inheritance_mode",
                "gene": "gene",
            }.get(detail.get("field"))
            errors.append(
                {
                    **detail,
                    "path": f"variant_context.{field}"
                    if field
                    else detail.get("field", ""),
                    "reason": exc.error_code or "invalid_request",
                    "detail": str(exc),
                }
            )
        else:
            warnings.extend(result.get("warnings") or [])
            reasons.extend(result.get("review_reasons") or [])
            # The registry as the calculator resolves it against this
            # evidence, so the reviewer sees what will be counted before
            # calculating. Absent when the request did not pass validation.
            literature.update(
                {
                    key: result[key]
                    for key in ("reported_literature", "reported_literature_status")
                    if key in result
                }
            )
    return {
        "status": "success",
        "data": {
            "ready": not errors and not reasons,
            "classification": None,
            "errors": errors,
            "review_reasons": reasons,
            "warnings": warnings,
            **literature,
        },
    }


def workflow_info(_arguments):
    """Read identity from the serving interpreter and installed tool catalog."""
    try:
        installed = version("tooluniverse")
    except PackageNotFoundError:
        from . import __version__ as installed
    return {
        "status": "success",
        "data": {
            "tooluniverse_version": installed,
            "workflow_contract": 3,
            "capabilities": [
                "population_frequency_receipt_v1",
                "evidence_prepare_v1",
                "evidence_preflight_v1",
                "summary_point_contributions",
                "reported_literature_v1",
            ],
        },
    }
