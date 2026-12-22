"""Stateless ACMG evidence replacement and calculator-backed diffs."""

import math
from collections.abc import Callable
from copy import deepcopy
from typing import Any


def _error(message: str) -> dict[str, Any]:
    return {"status": "error", "error": f"ACMG_recalculate_classification: {message}"}


def _full_request(request: dict[str, Any]) -> dict[str, Any]:
    cloned = deepcopy(request)
    rule_context = cloned.get("rule_context")
    if isinstance(rule_context, dict):
        response_mode = rule_context.get("response_mode", "full")
        if response_mode not in ("full", "summary"):
            raise ValueError(
                "original_request: rule_context.response_mode must be 'full' or 'summary'"
            )
        rule_context["response_mode"] = "full"
    return cloned


def _calculate_data(
    calculate: Callable[[dict[str, Any]], dict[str, Any]],
    request: dict[str, Any],
    phase: str,
) -> dict[str, Any]:
    try:
        response = calculate(request)
    except Exception as exc:
        raise ValueError(f"{phase}: {exc}") from exc
    if not isinstance(response, dict):
        raise TypeError(f"{phase}: calculator returned a non-object response")
    if response.get("status") == "error":
        raise ValueError(f"{phase}: {response.get('error', 'calculator failed')}")
    if response.get("status") != "success" or not isinstance(
        response.get("data"), dict
    ):
        raise ValueError(f"{phase}: calculator returned an invalid response envelope")
    return response["data"]


def _outcome(data: dict[str, Any]) -> dict[str, Any]:
    outcome = {
        "classification_status": data.get("classification_status"),
        "classification": data.get("classification"),
        "total_score": data.get("total_score"),
    }
    if "review_reasons" in data:
        outcome["review_reasons"] = deepcopy(data["review_reasons"])
    frequency_warnings = [
        warning
        for warning in (data.get("warnings") or [])
        if warning.get("code") == "frequency_criteria_conflict"
    ]
    if frequency_warnings:
        outcome["warnings"] = deepcopy(frequency_warnings)
    frequency = data.get("population_frequency")
    if isinstance(frequency, dict) and frequency.get("sha256"):
        outcome["population_frequency"] = deepcopy(frequency)
    # The literature registry as each run resolved it, so a replacement that
    # turns a linked criterion from met to not_met (or back) shows which
    # papers stopped or started being counted. Carried only when the caller
    # supplied the registry: a legacy request keeps the exact outcome shape
    # it always had, whatever its evidence cites.
    literature = data.get("reported_literature")
    if data.get("reported_literature_status") == "provided" and isinstance(
        literature, list
    ):
        outcome["reported_literature"] = deepcopy(literature)
        outcome["reported_literature_status"] = "provided"
    return outcome


def _contributions(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    contributions = data.get("point_contributions", [])
    if not isinstance(contributions, list):
        return {}
    return {
        item["criterion"]: deepcopy(item)
        for item in contributions
        if isinstance(item, dict) and isinstance(item.get("criterion"), str)
    }


def _point_delta(before: dict[str, Any], after: dict[str, Any]):
    if (
        before.get("classification_status") != "computed"
        or after.get("classification_status") != "computed"
    ):
        return None
    old_total = before.get("total_score")
    new_total = after.get("total_score")
    if any(
        isinstance(total, bool)
        or not isinstance(total, (int, float))
        or not math.isfinite(total)
        for total in (old_total, new_total)
    ):
        return None
    delta = math.fsum([new_total, -old_total])
    return int(delta) if delta.is_integer() else delta


def recalculate_classification(
    arguments: dict[str, Any],
    calculate: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Replace complete criterion records and return two real calculator outcomes."""
    if not isinstance(arguments, dict):
        return _error("arguments must be an object")
    expected_keys = {"original_request", "replacements"}
    missing = expected_keys - set(arguments)
    unexpected = set(arguments) - expected_keys
    if missing:
        return _error(f"missing required field(s): {', '.join(sorted(missing))}")
    if unexpected:
        return _error(f"unexpected field(s): {', '.join(sorted(unexpected))}")
    if not isinstance(arguments["original_request"], dict):
        return _error("original_request must be an object")
    if not isinstance(arguments["replacements"], list):
        return _error("replacements must be a list of complete evidence records")
    if not callable(calculate):
        return _error("calculate must be callable")

    try:
        original = _full_request(arguments["original_request"])
        before_data = _calculate_data(calculate, original, "original_request")
    except (TypeError, ValueError) as exc:
        return _error(str(exc))

    edited = deepcopy(original)
    evidence = edited.get("evidence")
    if not isinstance(evidence, list):
        return _error("original_request: evidence must be a list")
    positions = {
        item["criterion"]: index
        for index, item in enumerate(evidence)
        if isinstance(item, dict) and isinstance(item.get("criterion"), str)
    }
    replacements = {}
    for record in arguments["replacements"]:
        if not isinstance(record, dict):
            return _error("each replacement must be a complete evidence record object")
        criterion = record.get("criterion")
        if not isinstance(criterion, str) or criterion not in positions:
            return _error(f"unknown replacement criterion {criterion!r}")
        if criterion in replacements:
            return _error(f"duplicate replacement criterion {criterion!r}")
        replacements[criterion] = record
        evidence[positions[criterion]] = deepcopy(record)

    try:
        after_data = _calculate_data(
            calculate,
            edited,
            "original or edited evidence validation failed (edited request)",
        )
    except (TypeError, ValueError) as exc:
        return _error(str(exc))

    before_contributions = _contributions(before_data)
    after_contributions = _contributions(after_data)
    changes = []
    for criterion, record in replacements.items():
        old_record = original["evidence"][positions[criterion]]
        changes.append(
            {
                "criterion": criterion,
                "changed": record != old_record,
                "before_record": deepcopy(old_record),
                "after_record": deepcopy(record),
                "before_contribution": before_contributions.get(criterion),
                "after_contribution": after_contributions.get(criterion),
            }
        )

    affected_contributions = []
    for item in original["evidence"]:
        criterion = item.get("criterion") if isinstance(item, dict) else None
        if not isinstance(criterion, str) or criterion in replacements:
            continue
        before_contrib = before_contributions.get(criterion)
        after_contrib = after_contributions.get(criterion)
        if before_contrib != after_contrib:
            affected_contributions.append(
                {
                    "criterion": criterion,
                    "before_contribution": before_contrib,
                    "after_contribution": after_contrib,
                }
            )

    before = _outcome(before_data)
    after = _outcome(after_data)
    return {
        "status": "success",
        "data": {
            "before": before,
            "after": after,
            "point_delta": _point_delta(before_data, after_data),
            "changes": changes,
            "affected_contributions": affected_contributions,
        },
    }
