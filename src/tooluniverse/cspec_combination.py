"""Gene-independent execution of official CSpec combination tables."""

import hashlib
import re
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup

from .cspec_rules import apply_criterion_rules, build_criterion_rules

__all__ = [
    "COMBINATION_SOURCES",
    "build_combination_material",
    "build_criterion_rules",
    "combination_source",
    "official_combination_panel",
    "execute_combination_rules",
    "page_visible_text",
    "verified_combination_rows",
]


# Page links used by the frequency-rule code when it has no snapshot page to
# cite. Unversioned on purpose: they name a document, not a release.
COMBINATION_SOURCES = {
    "GN094": "https://cspec.clinicalgenome.org/cspec/ui/svi/doc/GN094",
    "GN003": "https://cspec.clinicalgenome.org/cspec/ui/svi/doc/GN003",
}

_CLASSIFICATIONS = {"Pathogenic", "Likely Pathogenic", "Benign", "Likely Benign"}
_STRENGTHS = {
    "Very Strong": "VeryStrong",
    "Strong": "Strong",
    "Moderate": "Moderate",
    "Supporting": "Supporting",
    "Stand Alone": "StandAlone",
}


class _TextExtractor(HTMLParser):
    _BLOCKS = {
        "br",
        "div",
        "h1",
        "h2",
        "h3",
        "h4",
        "li",
        "p",
        "section",
        "table",
        "td",
        "th",
        "tr",
    }

    def __init__(self):
        super().__init__()
        self.parts = []

    def _newline(self):
        self.parts.append("\n")

    def handle_starttag(self, _tag, _attrs):
        if _tag in self._BLOCKS:
            self._newline()

    def handle_endtag(self, _tag):
        if _tag in self._BLOCKS:
            self._newline()

    def handle_data(self, data):
        self.parts.append(data)


def _page_lines(page_text: str) -> List[str]:
    if "<" in page_text and ">" in page_text:
        parser = _TextExtractor()
        parser.feed(page_text)
        page_text = "".join(parser.parts)
    return [line.strip() for line in page_text.splitlines() if line.strip()]


def page_visible_text(page_text: str) -> str:
    if "<" in page_text and ">" in page_text:
        return BeautifulSoup(page_text, "html.parser").get_text(" ", strip=True)
    return " ".join(page_text.split())


def _parse_combination_row(
    line: str, classification: str, page_url: str, row_number: int
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    terms = []
    for term_text in re.split(r"\s+AND\s+", line):
        match = re.fullmatch(
            r"(≥\s*\d+|\d+)\s+(Very Strong|Strong|Moderate|Supporting|Stand Alone)\s*\((.*)\)",
            term_text.strip(),
        )
        if not match:
            return None, f"combination row {row_number} is not machine readable"
        count_text, strength_text, criteria_text = match.groups()
        minimum = int(count_text.lstrip("≥ ").strip())
        criteria = [item.strip() for item in criteria_text.split(",") if item.strip()]
        if not criteria:
            return None, f"combination row {row_number} has no criteria"
        terms.append(
            {
                "minimum": minimum,
                "strength": _STRENGTHS[strength_text],
                "criteria": criteria,
            }
        )
    return (
        {
            "classification": classification,
            "terms": terms,
            "text": line,
            "source_url": page_url,
            "source_location": f"{page_url}#combination-rules/row-{row_number}",
        },
        None,
    )


def _dom_combination_chapter(
    panel, spec_id: str, version: str, rule_set_id: str, page_url: str
):
    rows = []
    chapter_lines = ["Rules for Combining Criteria"]
    classifications = set()
    for inference in panel.select(".row.inference"):
        titles = inference.select(".assertion-title")
        if len(titles) != 1:
            return None, "each inference group must have one assertion-title"
        classification = titles[0].get_text(" ", strip=True)
        if (
            classification not in _CLASSIFICATIONS
            or inference.get("data-cspec-inference") != classification
        ):
            return None, "inference classification title does not match its container"
        classifications.add(classification)
        chapter_lines.append(classification)
        rules = inference.select(".rule")
        if not rules:
            return None, f"combination section {classification} has no rule containers"
        for rule in rules:
            subrules = rule.find_all("span", class_="subrule", recursive=False)
            operators = rule.find_all("span", class_="match-operator", recursive=False)
            if len(subrules) != len(operators) + 1 or any(
                operator.get_text(" ", strip=True) != "AND" for operator in operators
            ):
                return None, "DOM rule does not contain a complete AND/subrule sequence"
            term_lines = []
            for subrule in subrules:
                values = {}
                for name in ("operator", "count", "strength", "ccs"):
                    node = subrule.find("span", class_=name)
                    if node is None:
                        return (
                            None,
                            "DOM subrule is missing operator/count/strength/criteria",
                        )
                    values[name] = node.get_text(" ", strip=True)
                if (
                    not values["count"].isdigit()
                    or values["strength"] not in _STRENGTHS
                ):
                    return None, "DOM subrule has an invalid count or strength"
                if values["operator"] not in {"", "≥"}:
                    return None, "DOM subrule has an unsupported comparison operator"
                prefix = f"{values['operator']} " if values["operator"] else ""
                term_lines.append(
                    f"{prefix}{values['count']} {values['strength']} {values['ccs']}"
                )
            line = " AND ".join(term_lines)
            row_number = len(rows) + 1
            row, error = _parse_combination_row(
                line, classification, page_url, row_number
            )
            if error:
                return None, error
            dom_id = rule.get("id") or f"row-{row_number}"
            row["source_location"] = (
                f"{page_url}#rules-combinations-panel-{rule_set_id}/{dom_id}"
            )
            for identity_key, identity_value in (
                ("spec_id", spec_id),
                ("version", version),
                ("rule_set_id", rule_set_id),
            ):
                row[identity_key] = identity_value
            rows.append(row)
            chapter_lines.append(line)
    if classifications != _CLASSIFICATIONS:
        return None, "DOM combination panel does not contain all four classifications"
    return rows, "\n".join(chapter_lines)


def official_combination_panel(page_text: str, rule_set_id: str) -> Optional[str]:
    """Which official combination panel a rule set's page carries.

    ``"points"`` for a point table (``point-rules-panel-<id>``), ``"table"``
    for a combination table (``rules-combinations-panel-<id>``), ``"both"``
    when a page carries the two and no method can be chosen, ``None`` when it
    carries neither or has no markup. Read from the panel ids of this rule
    set only; the name of the specification plays no part.
    """
    if "<" not in page_text or ">" not in page_text:
        return None
    soup = BeautifulSoup(page_text, "html.parser")
    points = soup.find_all(id=f"point-rules-panel-{rule_set_id}")
    tables = soup.find_all(id=f"rules-combinations-panel-{rule_set_id}")
    if points and tables:
        return "both"
    if len(points) == 1:
        return "points"
    if len(tables) == 1:
        return "table"
    return None


def build_combination_material(
    spec_id: str,
    version: str,
    rule_set_id: str,
    page_url: str,
    page_text: str,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Extract executable rows from the exact official page and rule-set identity."""
    if not page_text or not page_text.strip():
        return (
            None,
            "official material text is missing; a source link alone is insufficient",
        )
    parsed_url = urlparse(page_url)
    if not parsed_url.path.rstrip("/").endswith(f"/{spec_id}"):
        return None, "official page URL does not match the specification id"
    if parse_qs(parsed_url.query).get("version") != [version]:
        return None, "official page URL version does not match the Released index"
    soup = None
    rows = None
    chapter_text = None
    combination_anchor = f"{page_url}#combination-rules"
    if "<" in page_text and ">" in page_text:
        soup = BeautifulSoup(page_text, "html.parser")
        version_containers = soup.select("span.prop-value.version")
        if version_containers:
            if len(version_containers) != 1:
                return None, "official page must have one version container"
            container = version_containers[0]
            label = container.select_one(".prop")
            value = container.select_one(".value")
            if (
                label is None
                or label.get_text(" ", strip=True) != "Version"
                or value is None
                or value.get_text(" ", strip=True) != version
            ):
                return (
                    None,
                    "official page version does not exactly match the Released index",
                )
        else:
            version_tokens = re.findall(
                r"\bVersion\s*:\s*([0-9]+(?:\.[0-9]+)*)",
                page_visible_text(page_text),
                re.IGNORECASE,
            )
            if version_tokens != [version]:
                return (
                    None,
                    "official page version does not exactly match the Released index",
                )
        panels = soup.find_all(id=f"rules-combinations-panel-{rule_set_id}")
        if len(panels) > 1:
            return None, "official page has duplicate rule-set combination panels"
        if panels:
            rows, chapter_text = _dom_combination_chapter(
                panels[0], spec_id, version, rule_set_id, page_url
            )
            if rows is None:
                return None, chapter_text
            combination_anchor = f"{page_url}#rules-combinations-panel-{rule_set_id}"
    else:
        version_tokens = re.findall(
            r"\bVersion\s*:\s*([0-9]+(?:\.[0-9]+)*)", page_text, re.IGNORECASE
        )
        if version_tokens != [version]:
            return (
                None,
                "official page version does not exactly match the Released index",
            )
    criterion_rules = build_criterion_rules(
        page_text, spec_id, version, rule_set_id, page_url
    )
    if rows is not None:
        return (
            {
                "spec_id": spec_id,
                "version": version,
                "rule_set_id": rule_set_id,
                "method": "cspec_combination_v1",
                "source_url": page_url,
                "source_location": combination_anchor,
                "text": chapter_text,
                "sha256": hashlib.sha256(chapter_text.encode("utf-8")).hexdigest(),
                "rows": rows,
                "criterion_rules": criterion_rules,
            },
            None,
        )
    lines = _page_lines(page_text)
    headings = [
        index
        for index, line in enumerate(lines)
        if line.casefold() == "rules for combining criteria"
    ]
    if len(headings) != 1:
        return (
            None,
            "official page must contain one Rules for Combining Criteria chapter",
        )
    start = headings[0]
    end = next(
        (
            index
            for index in range(start + 1, len(lines))
            if lines[index].casefold() in {"files & images", "references"}
        ),
        None,
    )
    if end is None:
        return None, "combination chapter has no verifiable ending boundary"
    classification = None
    seen_classifications = set()
    rows = []
    for line in lines[start + 1 : end]:
        if line in _CLASSIFICATIONS:
            classification = line
            seen_classifications.add(line)
            continue
        if classification is None:
            return None, "combination row appears before a classification heading"
        row, error = _parse_combination_row(
            line, classification, page_url, len(rows) + 1
        )
        if error:
            return None, error
        for identity_key, identity_value in (
            ("spec_id", spec_id),
            ("version", version),
            ("rule_set_id", rule_set_id),
        ):
            row[identity_key] = identity_value
        rows.append(row)
    if seen_classifications != _CLASSIFICATIONS or not rows:
        return (
            None,
            "combination chapter does not contain all four classification sections",
        )
    chapter_text = "\n".join(lines[start:end])
    return (
        {
            "spec_id": spec_id,
            "version": version,
            "rule_set_id": rule_set_id,
            "method": "cspec_combination_v1",
            "source_url": page_url,
            "source_location": f"{page_url}#combination-rules",
            "text": chapter_text,
            "sha256": hashlib.sha256(chapter_text.encode("utf-8")).hexdigest(),
            "rows": rows,
            "criterion_rules": build_criterion_rules(
                page_text, spec_id, version, rule_set_id, page_url
            ),
        },
        None,
    )


def verified_combination_rows(
    snapshot: Dict[str, Any],
) -> Tuple[Optional[List[Dict[str, Any]]], Optional[str]]:
    response = snapshot.get("response") or {}
    material = snapshot.get("public_material") or {}
    combination = material.get("combination")
    page = material.get("official_page") or {}
    if not isinstance(combination, dict) or not page.get("text"):
        return None, "verified official page and combination material are missing"
    if combination.get("method") != "cspec_combination_v1":
        return None, "combination method is missing or unsupported"
    if combination.get("source_url") != page.get("url"):
        return None, "combination source does not match the official page"
    rebuilt, error = build_combination_material(
        response.get("spec_id"),
        response.get("version"),
        response.get("rule_set_id"),
        page.get("url") or "",
        page["text"],
    )
    if error:
        return None, f"official chapter re-extraction failed: {error}"
    for key in ("spec_id", "version", "rule_set_id", "text", "sha256", "rows"):
        if combination.get(key) != rebuilt.get(key):
            return None, f"re-extracted combination rows or identity mismatch: {key}"
    return rebuilt["rows"], None


def _criterion_base(value: str) -> str:
    return re.sub(
        r"_(?:Very Strong|Strong|Moderate|Supporting|Stand Alone)$", "", value
    )


def _matching_rows(evidence: Dict[str, Dict[str, Any]], rows):
    matched = []
    for row in rows:
        if all(
            len(
                {
                    code
                    for code in map(_criterion_base, term["criteria"])
                    if evidence.get(code, {}).get("status") == "met"
                    and evidence[code].get("strength") == term["strength"]
                }
            )
            >= term["minimum"]
            for term in row["terms"]
        ):
            matched.append(row)
    return matched


def _review(reason: str, detail: Any, source_url: str, source_location: str = None):
    reason_data = {"reason": reason, "detail": detail, "source_url": source_url}
    if source_location:
        reason_data["source_location"] = source_location
    return {
        "classification_status": "needs_review",
        "classification": None,
        "review_reasons": [reason_data],
    }


def verified_criterion_rules(
    snapshot: Dict[str, Any],
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Rule material re-read from the stored page and checked against the copy
    the snapshot froze.

    A snapshot written before rule material was frozen carries no copy; the
    page it stores is enough to read the rules again, so such a snapshot keeps
    the verification it never had instead of silently skipping a rule. A copy
    that differs from what the page yields is damage and pauses.
    """
    response = snapshot.get("response") or {}
    material = snapshot.get("public_material") or {}
    page = material.get("official_page") or {}
    combination = material.get("combination") or {}
    rebuilt = build_criterion_rules(
        page.get("text") or "",
        response.get("spec_id"),
        response.get("version"),
        response.get("rule_set_id"),
        page.get("url") or "",
    )
    frozen = combination.get("criterion_rules")
    if frozen is not None and frozen != rebuilt:
        return None, {
            "reason": "criterion_rules_mismatch",
            "detail": "the frozen rule material does not match the stored page",
            "source_url": page.get("url"),
        }
    return rebuilt, None


def execute_combination_rules(
    evidence: Dict[str, Dict[str, Any]], snapshot: Dict[str, Any]
) -> Dict[str, Any]:
    """Execute only rows and rules read from this exact verified snapshot."""
    rows, error = verified_combination_rows(snapshot)
    if error:
        return _review(
            "combination_material_unresolved",
            error,
            (snapshot.get("response") or {}).get("sources", {}).get("official_page"),
        )
    page = snapshot["public_material"]["official_page"]
    page_url = page["url"]
    rule_material, error = verified_criterion_rules(snapshot)
    if error:
        return _review(error["reason"], error["detail"], page_url)
    effective, overrides = dict(evidence), []
    if rule_material["coverage"] != "criterion_dom":
        # A page without the rule set's criterion text cannot show whether
        # it regulates how criteria combine. With fewer than two met criteria
        # no such rule can bite; otherwise the snapshot is re-resolved.
        met = sorted(
            code for code, record in evidence.items() if record.get("status") == "met"
        )
        if len(met) >= 2:
            return _review(
                "criterion_rules_unverified",
                {
                    "met_criteria": met,
                    "explanation": "the stored page does not carry the rule set's "
                    "criterion text, so cross-criterion rules cannot be checked",
                    "action": "re-resolve the scene with ClinGen_resolve_cspec",
                },
                page_url,
            )
    else:
        effective, overrides, pause = apply_criterion_rules(evidence, rule_material)
        if pause:
            return _review(
                pause["reason"], pause["detail"], page_url, pause["source_location"]
            )

    matched = _matching_rows(effective, rows)
    directions = {row["classification"] for row in matched}
    if any(
        direction in {"Pathogenic", "Likely Pathogenic"} for direction in directions
    ) and any(direction in {"Benign", "Likely Benign"} for direction in directions):
        return _review(
            "conflicting_combination_rules",
            "both pathogenic and benign official rows matched",
            combination_source(rows),
        )
    if not matched:
        return _review(
            "no_combination_rule_matched",
            "no official CSpec combination row is fully satisfied",
            combination_source(rows),
        )
    return {
        "classification_status": "computed",
        "classification": matched[0]["classification"],
        "combination_matches": matched,
        "strength_overrides": overrides,
    }


def combination_source(rows):
    return rows[0]["source_url"] if rows else None
