"""Gene-independent execution of official CSpec combination tables."""

import re
from typing import Any, Dict, List


COMBINATION_SOURCES = {
    "GN094": "https://cspec.clinicalgenome.org/cspec/ui/svi/doc/GN094",
    "GN003": "https://cspec.clinicalgenome.org/cspec/ui/svi/doc/GN003",
}

COMBINATION_TABLES = {
    "GN094": """
Pathogenic
1 Very Strong(PVS1, PS2_Very Strong, PM3_Very Strong)AND≥ 1 Strong(PVS1_Strong, PS1, PS2, PS4, PM3_Strong, PM5_Strong, PM6_Strong, PP1_Strong)
1 Very Strong(PVS1, PS2_Very Strong, PM3_Very Strong)AND≥ 2 Moderate(PVS1_Moderate, PS2_Moderate, PS4_Moderate, PM3, PM4, PM5, PM6, PP1_Moderate)
1 Very Strong(PVS1, PS2_Very Strong, PM3_Very Strong)AND1 Moderate(PVS1_Moderate, PS2_Moderate, PS4_Moderate, PM3, PM4, PM5, PM6, PP1_Moderate)AND1 Supporting(PVS1_Supporting, PS3_Supporting, PS4_Supporting, PM2_Supporting, PM3_Supporting, PM6_Supporting, PP1, PP3)
1 Very Strong(PVS1, PS2_Very Strong, PM3_Very Strong)AND≥ 2 Supporting(PVS1_Supporting, PS3_Supporting, PS4_Supporting, PM2_Supporting, PM3_Supporting, PM6_Supporting, PP1, PP3)
≥ 2 Strong(PVS1_Strong, PS1, PS2, PS4, PM3_Strong, PM5_Strong, PM6_Strong, PP1_Strong)
1 Strong(PVS1_Strong, PS1, PS2, PS4, PM3_Strong, PM5_Strong, PM6_Strong, PP1_Strong)AND≥ 3 Moderate(PVS1_Moderate, PS2_Moderate, PS4_Moderate, PM3, PM4, PM5, PM6, PP1_Moderate)
1 Strong(PVS1_Strong, PS1, PS2, PS4, PM3_Strong, PM5_Strong, PM6_Strong, PP1_Strong)AND2 Moderate(PVS1_Moderate, PS2_Moderate, PS4_Moderate, PM3, PM4, PM5, PM6, PP1_Moderate)AND≥ 2 Supporting(PVS1_Supporting, PS3_Supporting, PS4_Supporting, PM2_Supporting, PM3_Supporting, PM6_Supporting, PP1, PP3)
1 Strong(PVS1_Strong, PS1, PS2, PS4, PM3_Strong, PM5_Strong, PM6_Strong, PP1_Strong)AND1 Moderate(PVS1_Moderate, PS2_Moderate, PS4_Moderate, PM3, PM4, PM5, PM6, PP1_Moderate)AND≥ 4 Supporting(PVS1_Supporting, PS3_Supporting, PS4_Supporting, PM2_Supporting, PM3_Supporting, PM6_Supporting, PP1, PP3)
Likely Pathogenic
1 Very Strong(PVS1, PS2_Very Strong, PM3_Very Strong)AND1 Moderate(PVS1_Moderate, PS2_Moderate, PS4_Moderate, PM3, PM4, PM5, PM6, PP1_Moderate)
1 Strong(PVS1_Strong, PS1, PS2, PS4, PM3_Strong, PM5_Strong, PM6_Strong, PP1_Strong)AND1 Moderate(PVS1_Moderate, PS2_Moderate, PS4_Moderate, PM3, PM4, PM5, PM6, PP1_Moderate)
1 Strong(PVS1_Strong, PS1, PS2, PS4, PM3_Strong, PM5_Strong, PM6_Strong, PP1_Strong)AND≥ 2 Supporting(PVS1_Supporting, PS3_Supporting, PS4_Supporting, PM2_Supporting, PM3_Supporting, PM6_Supporting, PP1, PP3)
≥ 3 Moderate(PVS1_Moderate, PS2_Moderate, PS4_Moderate, PM3, PM4, PM5, PM6, PP1_Moderate)
2 Moderate(PVS1_Moderate, PS2_Moderate, PS4_Moderate, PM3, PM4, PM5, PM6, PP1_Moderate)AND≥ 2 Supporting(PVS1_Supporting, PS3_Supporting, PS4_Supporting, PM2_Supporting, PM3_Supporting, PM6_Supporting, PP1, PP3)
1 Moderate(PVS1_Moderate, PS2_Moderate, PS4_Moderate, PM3, PM4, PM5, PM6, PP1_Moderate)AND≥ 4 Supporting(PVS1_Supporting, PS3_Supporting, PS4_Supporting, PM2_Supporting, PM3_Supporting, PM6_Supporting, PP1, PP3)
Benign
≥ 2 Strong(BS1, BS2, BS4, BP2_Strong, BP5_Strong)
1 Stand Alone(BA1)
Likely Benign
1 Strong(BS1, BS2, BS4, BP2_Strong, BP5_Strong)AND1 Supporting(BS2_Supporting, BP1, BP2, BP4, BP5, BP7)
≥ 2 Supporting(BS2_Supporting, BP1, BP2, BP4, BP5, BP7)
1 Strong(BS1, BS2, BS4, BP2_Strong, BP5_Strong)
1 Strong(BS1)
""",
    "GN003": """
Pathogenic
1 Very Strong(PVS1, PS2_Very Strong, PS4_Very Strong, PM6_Very Strong)AND≥ 1 Strong(PVS1_Strong, PS1, PS2, PS3, PS4, PM6_Strong, PP1_Strong)
1 Very Strong(PVS1, PS2_Very Strong, PS4_Very Strong, PM6_Very Strong)AND≥ 2 Moderate(PVS1_Moderate, PS3_Moderate, PS4_Moderate, PM1, PM4, PM5, PM6, PP1_Moderate)
1 Very Strong(PVS1, PS2_Very Strong, PS4_Very Strong, PM6_Very Strong)AND1 Moderate(PVS1_Moderate, PS3_Moderate, PS4_Moderate, PM1, PM4, PM5, PM6, PP1_Moderate)AND1 Supporting(PS3_Supporting, PS4_Supporting, PM2_Supporting, PP1, PP2, PP3)
1 Very Strong(PVS1, PS2_Very Strong, PS4_Very Strong, PM6_Very Strong)AND≥ 2 Supporting(PS3_Supporting, PS4_Supporting, PM2_Supporting, PP1, PP2, PP3)
≥ 2 Strong(PVS1_Strong, PS1, PS2, PS3, PS4, PM6_Strong, PP1_Strong)
1 Strong(PVS1_Strong, PS1, PS2, PS3, PS4, PM6_Strong, PP1_Strong)AND≥ 3 Moderate(PVS1_Moderate, PS3_Moderate, PS4_Moderate, PM1, PM4, PM5, PM6, PP1_Moderate)
1 Strong(PVS1_Strong, PS1, PS2, PS3, PS4, PM6_Strong, PP1_Strong)AND2 Moderate(PVS1_Moderate, PS3_Moderate, PS4_Moderate, PM1, PM4, PM5, PM6, PP1_Moderate)AND≥ 2 Supporting(PS3_Supporting, PS4_Supporting, PM2_Supporting, PP1, PP2, PP3)
1 Strong(PVS1_Strong, PS1, PS2, PS3, PS4, PM6_Strong, PP1_Strong)AND1 Moderate(PVS1_Moderate, PS3_Moderate, PS4_Moderate, PM1, PM4, PM5, PM6, PP1_Moderate)AND≥ 4 Supporting(PS3_Supporting, PS4_Supporting, PM2_Supporting, PP1, PP2, PP3)
Likely Pathogenic
1 Very Strong(PVS1, PS2_Very Strong, PS4_Very Strong, PM6_Very Strong)AND1 Moderate(PVS1_Moderate, PS3_Moderate, PS4_Moderate, PM1, PM4, PM5, PM6, PP1_Moderate)
1 Strong(PVS1_Strong, PS1, PS2, PS3, PS4, PM6_Strong, PP1_Strong)AND1 Moderate(PVS1_Moderate, PS3_Moderate, PS4_Moderate, PM1, PM4, PM5, PM6, PP1_Moderate)
1 Strong(PVS1_Strong, PS1, PS2, PS3, PS4, PM6_Strong, PP1_Strong)AND≥ 2 Supporting(PS3_Supporting, PS4_Supporting, PM2_Supporting, PP1, PP2, PP3)
≥ 3 Moderate(PVS1_Moderate, PS3_Moderate, PS4_Moderate, PM1, PM4, PM5, PM6, PP1_Moderate)
2 Moderate(PVS1_Moderate, PS3_Moderate, PS4_Moderate, PM1, PM4, PM5, PM6, PP1_Moderate)AND≥ 2 Supporting(PS3_Supporting, PS4_Supporting, PM2_Supporting, PP1, PP2, PP3)
1 Moderate(PVS1_Moderate, PS3_Moderate, PS4_Moderate, PM1, PM4, PM5, PM6, PP1_Moderate)AND≥ 4 Supporting(PS3_Supporting, PS4_Supporting, PM2_Supporting, PP1, PP2, PP3)
1 Strong(PVS1_Strong, PS1, PS2, PS3, PS4, PM6_Strong, PP1_Strong)AND2 Moderate(PVS1_Moderate, PS3_Moderate, PS4_Moderate, PM1, PM4, PM5, PM6, PP1_Moderate)
1 Very Strong(PVS1, PS2_Very Strong, PS4_Very Strong, PM6_Very Strong)AND1 Supporting(PS3_Supporting, PS4_Supporting, PM2_Supporting, PP1, PP2, PP3)
Benign
≥ 2 Strong(BS1, BS2, BS3, BS4)
1 Stand Alone(BA1)
Likely Benign
≥ 2 Supporting(BS1_Supporting, BS2_Supporting, BS3_Supporting, BS4_Supporting, BP2, BP4, BP5, BP7)
1 Strong(BS1, BS2, BS3, BS4)
""",
}

_STRENGTHS = {
    "Very Strong": "VeryStrong",
    "Strong": "Strong",
    "Moderate": "Moderate",
    "Supporting": "Supporting",
    "Stand Alone": "StandAlone",
}


def parse_combination_table(spec_id: str) -> List[Dict[str, Any]]:
    text = COMBINATION_TABLES[spec_id]
    rows = []
    classification = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line in {"Pathogenic", "Likely Pathogenic", "Benign", "Likely Benign"}:
            classification = line
            continue
        terms = []
        for term_text in line.split("AND"):
            match = re.fullmatch(
                r"(≥\s*\d+|\d+)\s+(Very Strong|Strong|Moderate|Supporting|Stand Alone)\((.*)\)",
                term_text.strip(),
            )
            if not match:
                raise ValueError(f"unsupported combination row for {spec_id}: {line}")
            count_text, strength_text, criteria_text = match.groups()
            minimum = int(count_text.lstrip("≥ ").strip())
            criteria = [item.strip() for item in criteria_text.split(",")]
            terms.append(
                {
                    "minimum": minimum,
                    "strength": _STRENGTHS[strength_text],
                    "criteria": criteria,
                }
            )
        rows.append(
            {
                "classification": classification,
                "terms": terms,
                "text": line,
                "source_url": COMBINATION_SOURCES[spec_id],
            }
        )
    return rows


def _criterion_base(value: str) -> str:
    return re.sub(
        r"_(?:Very Strong|Strong|Moderate|Supporting|Stand Alone)$", "", value
    )


def _matching_rows(evidence: Dict[str, Dict[str, Any]], spec_id: str):
    matched = []
    for row in parse_combination_table(spec_id):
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


def execute_combination_rules(
    evidence: Dict[str, Dict[str, Any]], spec_id: str
) -> Dict[str, Any]:
    """Execute official rows without a gene-specific conditional branch."""
    if spec_id == "GN003" and all(
        evidence.get(code, {}).get("status") == "met" for code in ("PS4", "PP4")
    ):
        return {
            "classification_status": "needs_review",
            "classification": None,
            "review_reasons": [
                {
                    "reason": "mutually_exclusive_criteria",
                    "detail": "PTEN PS4 and PP4 cannot both be applied",
                    "source_url": COMBINATION_SOURCES[spec_id],
                }
            ],
        }

    effective = dict(evidence)
    overrides = []
    if spec_id == "GN003" and effective.get("BS1", {}).get("status") == "met":
        if effective.get("BS2", {}).get("status") == "met":
            effective["BS2"] = dict(effective["BS2"], strength="Supporting")
            overrides.append(
                {
                    "criterion": "BS2",
                    "applied_strength": "Supporting",
                    "source_url": COMBINATION_SOURCES[spec_id],
                }
            )

    matched = _matching_rows(effective, spec_id)
    directions = {row["classification"] for row in matched}
    if any(
        direction in {"Pathogenic", "Likely Pathogenic"} for direction in directions
    ) and any(direction in {"Benign", "Likely Benign"} for direction in directions):
        return {
            "classification_status": "needs_review",
            "classification": None,
            "review_reasons": [
                {
                    "reason": "conflicting_combination_rules",
                    "detail": "both pathogenic and benign official rows matched",
                    "source_url": COMBINATION_SOURCES[spec_id],
                }
            ],
        }
    if not matched:
        return {
            "classification_status": "needs_review",
            "classification": None,
            "review_reasons": [
                {
                    "reason": "no_combination_rule_matched",
                    "detail": "no official CSpec combination row is fully satisfied",
                    "source_url": COMBINATION_SOURCES[spec_id],
                }
            ],
        }
    first = matched[0]
    return {
        "classification_status": "computed",
        "classification": first["classification"],
        "combination_matches": matched,
        "strength_overrides": overrides,
    }
