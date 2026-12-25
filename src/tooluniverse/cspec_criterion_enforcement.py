"""Use the same verified criteria in the worksheet and formal calculation."""

import re
from .cspec_rules import criterion_guide, PAGE_HOSTS
from .cspec_runtime import _inheritance


def enforce_released_criteria(snapshot, evidence):
    """Require a trace for every used rule, including prose we cannot evaluate."""
    met = {row["criterion"]: row for row in evidence if row["status"] == "met"}
    if not met:
        return []
    guide = criterion_guide(snapshot, met, ())
    scene = snapshot["response"].get("scene") or {}
    reasons = []
    for code, entry in guide.items():
        record = met[code]
        ref = entry.get("rule_ref")
        problem = dict(criterion=code, source_location=ref)
        if entry["status"] == "not_applicable":
            problem.update(
                reason="criterion_not_applicable",
                detail=f"This rule set disables {code}.",
            )
        elif entry["status"] != "available":
            problem.update(
                reason="criterion_rule_unverified",
                detail=f"Cannot verify {code}. Resolve the scene again.",
            )
        elif record["strength"] not in entry["strengths"]:
            problem.update(
                reason="criterion_strength_not_allowed",
                strength=record["strength"],
                allowed_strengths=entry["strengths"],
                detail=f"Use a strength listed for {code} in the selected rule set.",
            )
        else:
            modes = re.findall(
                r"\bthis rule can be applied when curating for (AR|AD) disease only\b",
                entry["instructions"],
                re.I,
            )
            # Only the two official registry host names may be interchanged.
            path = ref.split("/", 3)[3]
            refs = {f"https://{host}/{path}" for host in PAGE_HOSTS}
            if any(
                _inheritance(mode) != _inheritance(scene.get("inheritance_id"))
                for mode in modes
            ):
                problem.update(
                    reason="criterion_inheritance_mismatch",
                    detail=entry["instructions"],
                )
            elif refs.isdisjoint(record.get("rule_refs") or []):
                problem.update(
                    reason="criterion_manual_check_untraced",
                    required_rule_ref=ref,
                    official_text=[entry["instructions"]],
                    detail=f"Check the {code} conditions against primary observations, explain in rationale and cite {ref} in rule_refs.",
                )
            else:
                continue
        reasons.append(problem)
    return reasons
