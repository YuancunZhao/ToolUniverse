"""GN019 2.1 official point-method material and deterministic execution."""

import hashlib
import math
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup

from .cspec_combination import page_visible_text


GN019_METHOD = "gn019_point_v1"
GN019_VERSION = "2.1"
GN019_RULE_SET_ID = "635003681"
GN019_OFFICIAL_HOSTS = {"cspec.genome.network", "cspec.clinicalgenome.org"}
GN019_BASELINE_RANGES = {
    "Pathogenic": (10, None),
    "Likely Pathogenic": (6, 9),
    "VUS": (-1, 5),
    "Likely Benign": (-6, -2),
    "Benign": (None, -7),
}
_STRENGTHS = {
    "Very Strong": "VeryStrong",
    "Strong": "Strong",
    "Moderate": "Moderate",
    "Supporting": "Supporting",
    "Stand Alone": "StandAlone",
}


def _review(reason: str, detail: Any, source_location: str) -> Dict[str, Any]:
    return {
        "classification_status": "needs_review",
        "classification": None,
        "review_reasons": [
            {"reason": reason, "detail": detail, "source_location": source_location}
        ],
    }


def build_gn019_point_material(
    spec_id: str,
    version: str,
    rule_set_id: str,
    page_url: str,
    page_text: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if (spec_id, version, rule_set_id) != (
        "GN019",
        GN019_VERSION,
        GN019_RULE_SET_ID,
    ):
        return None, "official point method is pinned to GN019/2.1/635003681"
    if not page_text or not page_text.strip():
        return None, "official material text is missing"
    parsed_url = urlparse(page_url)
    if parsed_url.hostname not in GN019_OFFICIAL_HOSTS:
        return None, "GN019 material must come from an official ClinGen host"
    if not parsed_url.path.rstrip("/").endswith("/GN019") or parse_qs(
        parsed_url.query
    ).get("version") != [version]:
        return None, "official page identity or version does not match GN019"
    soup = BeautifulSoup(page_text, "html.parser")
    version_containers = soup.select("span.prop-value.version")
    if len(version_containers) != 1:
        return None, "official page must have one version container"
    version_value = version_containers[0].select_one(".value")
    if version_value is None or version_value.get_text(" ", strip=True) != version:
        return None, "official page version does not exactly match GN019"
    rule_sets = soup.find_all(id=f"ruleSet-{rule_set_id}")
    if len(rule_sets) != 1:
        return None, "official page must have one exact GN019 rule-set container"
    rule_set = rule_sets[0]
    panels = rule_set.find_all(id=f"point-rules-panel-{rule_set_id}")
    if len(panels) != 1:
        return None, "official rule set must have one exact point-rules panel"
    panel = panels[0]
    range_rows = panel.select("table.point-rules tr[data-cspec-inference]")
    if len(range_rows) != 5:
        return None, "official point panel must contain five classification rows"
    ranges = {}
    for row in range_rows:
        category = row.get("data-cspec-inference")
        if category == "Uncertain Significance":
            category = "VUS"
        range_values = {}
        for bound in ("single", "min", "max"):
            values = row.select(f"span.value.{bound}:not(.hide)")
            if len(values) > 1:
                return (
                    None,
                    f"classification row {category} has a duplicate {bound} value",
                )
            if values:
                range_values[bound] = values[0].get_text(strip=True)
        if set(range_values) == {"single"}:
            value = int(range_values["single"])
            if category == "Pathogenic":
                bounds = {"minimum": value, "maximum": None}
            elif category == "Benign":
                bounds = {"minimum": None, "maximum": value}
            else:
                return None, f"unexpected single-value category: {category}"
        elif set(range_values) == {"min", "max"}:
            bounds = {
                "minimum": int(range_values["min"]),
                "maximum": int(range_values["max"]),
            }
        else:
            return None, f"classification row {category} has no unambiguous range"
        bounds["source_location"] = f"{page_url}#point-rules-panel-{rule_set_id}"
        ranges[category] = bounds
    if set(ranges) != set(GN019_BASELINE_RANGES):
        return (
            None,
            "official point panel has an incomplete or duplicate classification set",
        )
    for category, (minimum, maximum) in GN019_BASELINE_RANGES.items():
        bounds = ranges[category]
        if (bounds["minimum"], bounds["maximum"]) != (minimum, maximum):
            return (
                None,
                f"GN019 point range differs from the verified 2.1 baseline: {category}",
            )

    children = {}
    for child in rule_set.select(
        "tr.criteria-code.child[data-cspec-cc-label]:not(.hide)"
    ):
        criterion = child["data-cspec-cc-label"]
        if criterion in children:
            return None, f"criterion {criterion} has duplicate visible child rows"
        children[criterion] = child

    point_values = {}
    point_sources = {}
    for parent in rule_set.select(
        "tr.criteria-code.parent[data-cspec-cc-label]:not(.hide)"
    ):
        criterion = parent["data-cspec-cc-label"]
        if criterion in point_sources:
            return None, f"criterion {criterion} has duplicate visible parent rows"
        child = children.get(criterion)
        if child is None or child is not parent.find_next_sibling("tr"):
            return None, f"criterion {criterion} has no matching child row"
        point_sources[criterion] = f"{page_url}#ruleSet-{rule_set_id}-{criterion}"
        visible_strengths = set()
        for strength_node in child.select(".strength-spec:not(.hide)"):
            strength = _STRENGTHS.get(strength_node.get("data-cspec-strength"))
            if strength is None:
                return None, f"criterion {criterion} has an unknown strength"
            if strength in visible_strengths:
                return (
                    None,
                    f"criterion {criterion} has duplicate visible {strength} strengths",
                )
            visible_strengths.add(strength)
            point_nodes = strength_node.select(
                ".default-point-value:not(.hide) .value:not(.hide)"
            )
            if len(point_nodes) > 1:
                return (
                    None,
                    f"criterion {criterion}_{strength} has duplicate visible point values",
                )
            if not point_nodes:
                continue
            raw_point = point_nodes[0].get_text(" ", strip=True)
            try:
                point = int(raw_point)
            except ValueError:
                continue
            point_values.setdefault(criterion, {})[strength] = point

    visible_text = page_visible_text(str(rule_set)).casefold()
    constraints = [
        {
            "type": "maximum",
            "criteria": ["PP3", "PS1"],
            "maximum": 6,
            "text": "The combination of PP3 and PS1 should not be higher than 6 points",
            "source_location": f"{page_url}#ruleSet-{rule_set_id}-PS1",
        },
        {
            "type": "maximum",
            "criteria": ["PP3", "PM5"],
            "maximum": 5,
            "text": "The combination of PP3 and PM5 should not be higher than 5 points",
            "source_location": f"{page_url}#ruleSet-{rule_set_id}-PM5",
        },
        {
            "type": "prerequisite",
            "criterion": "PM5",
            "requires": "PP3",
            "text": "must meet PP3",
            "source_location": f"{page_url}#ruleSet-{rule_set_id}-PM5",
        },
        {
            "type": "prerequisite",
            "criterion": "PS4",
            "requires": "PM2",
            "text": "PM2 needs to be met",
            "source_location": f"{page_url}#ruleSet-{rule_set_id}-PS4",
        },
        {
            "type": "mutually_exclusive",
            "criteria": ["PS2", "PM6"],
            "text": "PS2 and PM6 have been combined under PS2",
            "source_location": f"{page_url}#ruleSet-{rule_set_id}-PS2",
        },
        {
            "type": "excludes",
            "criterion": "PP1",
            "excludes": ["BA1", "BS1"],
            "text": "BA1 and BS1 must not be met",
            "source_location": f"{page_url}#ruleSet-{rule_set_id}-PP1",
        },
        {
            "type": "conflict",
            "criteria": ["PS3", "BS3"],
            "reason": "ps3_bs3_validation_conflict",
            "text": "If results from different assays are conflicting for a single variant, then the level of validation of each assay should be considered to decide whether the results from one assay can override the results from another.",
            "source_location": f"{page_url}#ruleSet-{rule_set_id}-BS3",
        },
        {
            "type": "conflict",
            "criteria": ["PP3", "BP4"],
            "reason": "pp3_bp4_predictor_conflict",
            "text": "The Glaucoma VCEP recommended using only one in silico predictor",
            "source_location": f"{page_url}#ruleSet-{rule_set_id}-PP3",
        },
    ]
    for constraint in constraints:
        if constraint["text"].casefold() not in visible_text:
            return None, f"official constraint is missing: {constraint['text']}"
    panel_text = panel.get_text("\n", strip=True)
    return (
        {
            "spec_id": spec_id,
            "version": version,
            "rule_set_id": rule_set_id,
            "method": GN019_METHOD,
            "source_url": page_url,
            "source_location": f"{page_url}#point-rules-panel-{rule_set_id}",
            "text": panel_text,
            "sha256": hashlib.sha256(panel_text.encode("utf-8")).hexdigest(),
            "point_ranges": ranges,
            "point_values": point_values,
            "point_sources": point_sources,
            "constraints": constraints,
        },
        None,
    )


def verified_gn019_point_material(
    snapshot: Dict[str, Any],
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    response = snapshot.get("response") or {}
    material = snapshot.get("public_material") or {}
    point_material = material.get("combination")
    page = material.get("official_page") or {}
    if not isinstance(point_material, dict) or not page.get("text"):
        return None, "verified GN019 page and point material are missing"
    rebuilt, error = build_gn019_point_material(
        response.get("spec_id"),
        response.get("version"),
        response.get("rule_set_id"),
        page.get("url") or "",
        page["text"],
    )
    if error:
        return None, error
    for key in (
        "spec_id",
        "version",
        "rule_set_id",
        "method",
        "text",
        "sha256",
        "point_ranges",
        "point_values",
        "point_sources",
        "constraints",
    ):
        if point_material.get(key) != rebuilt.get(key):
            return None, f"re-extracted GN019 point material mismatch: {key}"
    return rebuilt, None


def execute_gn019_points(
    evidence: Dict[str, Dict[str, Any]], snapshot: Dict[str, Any]
) -> Dict[str, Any]:
    material, error = verified_gn019_point_material(snapshot)
    if error:
        return _review("point_material_unresolved", error, "")
    source = material["source_location"]
    met = [record for record in evidence.values() if record.get("status") == "met"]
    if not met:
        return _review("no_scoring_evidence", "no criterion is met", source)
    if any(record["criterion"] in {"BA1", "BS1", "PM2"} for record in met):
        return _review(
            "frequency_rule_unresolved",
            "GN019 frequency conditions or variant exemptions require independent verification",
            source,
        )
    for constraint in material["constraints"]:
        if constraint["type"] == "mutually_exclusive":
            first, second = constraint["criteria"]
            if all(evidence[code].get("status") == "met" for code in (first, second)):
                return _review(
                    "ps2_pm6_combined",
                    constraint["text"],
                    constraint["source_location"],
                )
        elif constraint["type"] == "conflict":
            first, second = constraint["criteria"]
            if all(evidence[code].get("status") == "met" for code in (first, second)):
                return _review(
                    constraint["reason"],
                    constraint["text"],
                    constraint["source_location"],
                )
    for record in met:
        criterion = record["criterion"]
        strength = record["strength"]
        if material["point_values"].get(criterion, {}).get(strength) is None:
            return _review(
                "unsupported_criterion_strength",
                f"{criterion}_{strength} is hidden, not applicable, or has no official point value",
                material["point_sources"].get(criterion, source),
            )
    for constraint in material["constraints"]:
        kind = constraint["type"]
        if kind == "prerequisite":
            criterion = constraint["criterion"]
            required = constraint["requires"]
            if (
                evidence[criterion].get("status") == "met"
                and evidence[required].get("status") != "met"
            ):
                return _review(
                    f"{criterion.lower()}_{required.lower()}_prerequisite_not_met",
                    constraint["text"],
                    constraint["source_location"],
                )
        elif kind == "mutually_exclusive":
            first, second = constraint["criteria"]
            if all(evidence[code].get("status") == "met" for code in (first, second)):
                return _review(
                    "ps2_pm6_combined",
                    constraint["text"],
                    constraint["source_location"],
                )
        elif (
            kind == "excludes"
            and evidence[constraint["criterion"]].get("status") == "met"
        ):
            unresolved = {
                code: evidence[code].get("status")
                for code in constraint["excludes"]
                if evidence[code].get("status") != "not_met"
            }
            if unresolved:
                return _review(
                    "pp1_frequency_exclusion_unresolved",
                    {
                        "official_text": constraint["text"],
                        "unresolved_statuses": unresolved,
                    },
                    constraint["source_location"],
                )

    contributions = []
    for record in met:
        criterion = record["criterion"]
        strength = record["strength"]
        point = material["point_values"].get(criterion, {}).get(strength)
        if point is None:
            return _review(
                "unsupported_criterion_strength",
                f"{criterion}_{strength} is hidden, not applicable, or has no official point value",
                material["point_sources"].get(criterion, source),
            )
        contributions.append(
            {
                "criterion": criterion,
                "strength": strength,
                "points": point,
                "direction": "pathogenic" if point > 0 else "benign",
                "source_location": material["point_sources"][criterion],
            }
        )
    by_criterion = {item["criterion"]: item for item in contributions}
    for constraint in material["constraints"]:
        if constraint["type"] != "maximum":
            continue
        first, second = constraint["criteria"]
        total = sum(
            by_criterion.get(code, {}).get("points", 0) for code in (first, second)
        )
        if total > constraint["maximum"]:
            return _review(
                f"{first.lower()}_{second.lower()}_cap_exceeded",
                {
                    "points": total,
                    "maximum": constraint["maximum"],
                    "official_text": constraint["text"],
                },
                constraint["source_location"],
            )

    total = math.fsum(item["points"] for item in contributions)
    classification = None
    for category in (
        "Pathogenic",
        "Likely Pathogenic",
        "VUS",
        "Likely Benign",
        "Benign",
    ):
        bounds = material["point_ranges"][category]
        minimum = bounds["minimum"]
        maximum = bounds["maximum"]
        if minimum is not None and total < minimum:
            continue
        if maximum is not None and total > maximum:
            continue
        classification = category
        break
    if classification is None:
        return _review("point_range_unmatched", total, source)
    return {
        "classification_status": "computed",
        "classification": classification,
        "total_score": int(total) if total.is_integer() else total,
        "pathogenic_points": math.fsum(
            item["points"] for item in contributions if item["points"] > 0
        ),
        "benign_points": math.fsum(
            item["points"] for item in contributions if item["points"] < 0
        ),
        "point_contributions": contributions,
        "method": {
            "name": GN019_METHOD,
            "point_ranges": material["point_ranges"],
            "source_location": source,
        },
    }
