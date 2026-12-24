"""Cross-criterion rules, read from each criterion's own specification text.

Some specifications regulate how one criterion may be used together with
another: "this criterion may not be applied in combination with PP4", "if BS1
is also applied, this criteria will be applied at the supporting evidence
level". The executor applies such rules only when it can read them from the
versioned rule-set page of the snapshot it is executing, and it reads them by
grammar, not by the name of a specification or a gene. The same sentences
under any identity are handled the same way.

The supported grammar is deliberately small (four sentence forms). Conditional
prose the runtime cannot execute is reported verbatim with the code it
regulates, and the executor pauses when that code is met, because an
unexecuted constraint between two met criteria could change the outcome. A
criterion's own tier definitions ("BS2_Supporting: ... or meets criteria for
BS2 but BS1 is also applied") restate a supported rule for the same pair and
are not treated as unknown syntax.
"""

import hashlib
import re
from urllib.parse import parse_qs, urlsplit
from typing import Any, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup

from .cspec_scope import has_markup


RULE_MATERIAL_VERSION = 1

_CODE = r"(?:PVS1|PS[1-4]|PM[1-6]|PP[1-5]|BA1|BS[1-4]|BP[1-7])"
# A code followed by "_" (a tier label such as PM5_Strong) still names it.
_CODE_REF = re.compile(rf"\b({_CODE})(?![0-9A-Z])")
_STRENGTH = r"(?:Very Strong|Strong|Moderate|Supporting)"
_STRENGTH_WORDS = {
    "very strong": "Very Strong",
    "strong": "Strong",
    "moderate": "Moderate",
    "supporting": "Supporting",
}


def _grammar(body: str):
    return re.compile(
        body.replace("{CODE}", _CODE).replace("{STRENGTH}", _STRENGTH), re.IGNORECASE
    )


# Order matters only for readability: the forms are mutually exclusive.
_SUPPORTED = (
    (
        "mutual_exclusion",
        _grammar(
            r"this criterion may not be applied in combination with (?P<other>{CODE})"
        ),
    ),
    (
        "conditional_exclusion",
        _grammar(r"this criterion may not be applied if (?P<other>{CODE}) applies"),
    ),
    (
        "strength_override",
        _grammar(
            r"if (?P<other>{CODE}) is also applied, this criteri(?:on|a) will be "
            r"applied at the (?P<strength>{STRENGTH}) evidence level"
        ),
    ),
    (
        "conditional_exclusion",
        _grammar(
            r"(?P<subject>{CODE}) may not be applied if (?P<other>{CODE})"
            r"(?:_(?P<strength>{STRENGTH}))? is applied"
        ),
    ),
)

# Prose that regulates the application of a criterion. A sentence matching it
# is either consumed by a supported rule above or reported as unparsed.
_SIGNAL = re.compile(
    r"\b(?:may not|must not|should not|cannot|can not|will not)\s+(?:be\s+)?"
    r"(?:applied|used|counted|count)\b"
    r"|\bis also applied\b"
    r"|\bin combination with\b"
    r"|\bonly\b[^.;]*\b(?:can|may)\s+be\s+applied\b"
    r"|\bcan(?:not)?\s+be\s+applied\b[^.;]*\bonly\b"
    r"|\bapplied at the\b",
    re.IGNORECASE,
)
_SENTENCE_END = re.compile(r"(?<=[.;])\s+")
_VCEP_MARKERS = ("VCEP Specifications:", "VCEP Specification:", "Comments:")


def _canonical_strength(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    return _STRENGTH_WORDS.get(value.casefold())


def _vcep_part(text: str) -> str:
    for marker in _VCEP_MARKERS:
        index = text.find(marker)
        if index >= 0:
            return text[index:]
    return text


def _referenced(sentence: str, criterion: str) -> List[str]:
    seen = []
    for code in _CODE_REF.findall(sentence):
        if code != criterion and code not in seen:
            seen.append(code)
    return seen


def _sentence_rules(
    criterion: str,
    text: str,
    spec_id: str,
    version: str,
    rule_set_id: str,
    page_url: str,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Supported rules in one criterion's specification text, and the
    application-regulating sentences they did not consume."""
    location = f"{page_url}#ruleSet-{rule_set_id}-{criterion}"
    rules: List[Dict[str, Any]] = []
    consumed = []
    for sentence in _SENTENCE_END.split(text):
        sentence = sentence.strip()
        if not sentence or not _SIGNAL.search(sentence):
            continue
        matched = False
        for rule_type, pattern in _SUPPORTED:
            for match in pattern.finditer(sentence):
                matched = True
                rule = {
                    "type": rule_type,
                    "criterion": match.groupdict().get("subject") or criterion,
                    "other": match.group("other"),
                    "strength": _canonical_strength(match.groupdict().get("strength")),
                    "official_text": sentence,
                    "source_location": location,
                    "spec_id": spec_id,
                    "version": version,
                    "rule_set_id": rule_set_id,
                }
                rules.append(rule)
                consumed.append(
                    (rule["criterion"], rule["other"], rule.get("strength"))
                )
        if not matched and _referenced(sentence, criterion):
            consumed.append(("?", sentence, None))
    signals = [entry[1] for entry in consumed if entry[0] == "?"]
    return rules, signals


PAGE_HOSTS = frozenset({"cspec.genome.network", "cspec.clinicalgenome.org"})


def verified_rule_container(snapshot):
    """Return the single selected rule set after checking the stored page."""
    material = snapshot.get("public_material") or {}
    response = snapshot["response"]
    page = material.get("official_page") or {}
    text, url = page.get("text"), page.get("url")
    if not isinstance(text, str) or not text.strip() or not isinstance(url, str):
        return None
    location = urlsplit(url)
    if (
        location.scheme != "https"
        or location.netloc not in PAGE_HOSTS
        or location.path.rstrip("/").split("/")[-1] != response.get("spec_id")
        or parse_qs(location.query).get("version") != [response.get("version")]
        or hashlib.sha256(text.encode("utf-8")).hexdigest() != page.get("sha256")
    ):
        return None
    # Historical receipts hash the Latin-1 rendering. Verify it above,
    # then recover the original UTF-8 only in this transient parsing view.
    if re.search(r"â[\x80-\x9f]", text):
        try:
            text = text.encode("latin1").decode("utf-8")
        except UnicodeError:
            return None
    containers = BeautifulSoup(text, "html.parser").find_all(
        id=f"ruleSet-{response.get('rule_set_id')}"
    )
    if len(containers) != 1:
        return None
    return containers[0]


def criterion_guide(snapshot, criteria, retired):
    """Project the verified page for a reviewer without pre-claiming evidence."""
    response = snapshot["response"]
    container = verified_rule_container(snapshot)
    dom = _criterion_dom(container) if container is not None else None
    texts = dom[0] if dom else {}
    rows = (
        {
            row["data-cspec-cc-label"]: row
            for row in container.select("tr.criteria-code.child[data-cspec-cc-label]")
        }
        if dom
        else {}
    )
    page = (snapshot.get("public_material") or {}).get("official_page") or {}
    guide = {}
    for code in sorted(criteria):
        row = rows.get(code)
        entry = guide[code] = {
            "status": "deprecated" if code in retired else "unresolved"
        }
        if row is None or code in retired:
            continue
        levels = [
            node.get("data-cspec-strength")
            for node in row.select(".strength-spec:not(.hide)")
        ]
        disabled = row.select_one(".not-app:not(.hide)") is not None
        if disabled and not levels:
            entry["status"] = "not_applicable"
        elif (
            not disabled
            and levels
            and all(
                level
                in ("Stand Alone", "Very Strong", "Strong", "Moderate", "Supporting")
                for level in levels
            )
            and len(set(levels)) == len(levels)
        ):
            entry.update(
                status="available",
                strengths=[level.replace(" ", "") for level in levels],
            )
        entry.update(
            instructions=texts[code],
            rule_ref=f"{page['url']}#ruleSet-{response['rule_set_id']}-{code}",
        )
    return guide


def _visible_blocks(child):
    """A criterion row's visible instruction and strength blocks."""
    return [
        node
        for node in child.select(".cc-item:not(.hide)")
        if "acmg-summary" not in (node.get("class") or [])
    ]


def _criterion_dom(container):
    """Specification text and visible strengths of each criterion.

    The text is the criterion's own VCEP instructions and tier definitions:
    the visible ``cc-item`` blocks of its row. The registry also renders a
    hidden copy of the instructions for the "Not Applicable" state and the
    generic ACMG summary; neither is read.
    """
    texts, visible = {}, {}
    for child in container.select("tr.criteria-code.child[data-cspec-cc-label]"):
        code = child["data-cspec-cc-label"]
        if code in texts:
            return None
        # A criterion kept "Not Applicable" on this page has no visible
        # instructions: nothing to read, which is not damage.
        texts[code] = " ".join(
            " ".join(node.get_text(" ", strip=True).split())
            for node in _visible_blocks(child)
        )
        visible[code] = [
            _canonical_strength(node.get("data-cspec-strength")) or "?"
            for node in child.select(".strength-spec:not(.hide)")
            if node.get("data-cspec-strength")
        ]
    return texts, visible


# Labels the registry template sets beside a criterion's own words: the
# property caption of a block ("VCEP Specifications:", "Modification Type:")
# and the heading that names a strength.
_LABELS = ".prop, .strength-label"


def _criterion_text_without_labels(container, criterion):
    """One criterion's text as ``_criterion_dom`` renders it, without the
    registry's own labels.

    Only the label elements go, and by their markup. Everything the
    specification wrote stays, and so does anything else the template shows
    in a block, such as the value under "Modification Type:": a reader with a
    closed grammar still refuses what it cannot account for. The container is
    not modified, so the complete text remains for reporting.

    None when the criterion has no single row on the page.
    """
    rows = container.select(
        f'tr.criteria-code.child[data-cspec-cc-label="{criterion}"]'
    )
    if len(rows) != 1:
        return None
    parts = []
    for node in _visible_blocks(rows[0]):
        block = BeautifulSoup(str(node), "html.parser")
        for label in block.select(_LABELS):
            # A specification may reuse these classes inside its own content.
            if label.find_parent(class_=("value", "strength-text", "html")) is None:
                label.decompose()
        parts.append(" ".join(block.get_text(" ", strip=True).split()))
    return " ".join(parts)


def _rule_key(rule: Dict[str, Any]) -> tuple:
    return (
        rule["type"],
        rule["criterion"],
        rule["other"],
        rule.get("strength"),
        rule["official_text"],
    )


def build_criterion_rules(
    page_text: str, spec_id: str, version: str, rule_set_id: str, page_url: str
) -> Dict[str, Any]:
    """Read every criterion's specification text on the version-bound page."""
    empty: Dict[str, Any] = {
        "version": RULE_MATERIAL_VERSION,
        "coverage": "unavailable",
        "spec_id": spec_id,
        "version_label": version,
        "rule_set_id": rule_set_id,
        "rules": [],
        "unparsed": [],
        "visible_strengths": {},
    }
    if not has_markup(page_text):
        return empty
    soup = BeautifulSoup(page_text, "html.parser")
    containers = soup.find_all(id=f"ruleSet-{rule_set_id}")
    if len(containers) != 1:
        return empty
    dom = _criterion_dom(containers[0])
    if dom is None:
        return empty
    texts, visible = dom
    rules: List[Dict[str, Any]] = []
    unparsed: List[Dict[str, Any]] = []
    for criterion, text in texts.items():
        found, signals = _sentence_rules(
            criterion, _vcep_part(text), spec_id, version, rule_set_id, page_url
        )
        known = {_rule_key(item) for item in rules}
        for rule in found:
            if _rule_key(rule) not in known:
                known.add(_rule_key(rule))
                rules.append(rule)
        covered = {(rule["other"], rule.get("strength")) for rule in found}
        for sentence in signals:
            referenced = _referenced(sentence, criterion)
            if not referenced:
                continue
            if all(any(other == code for other, _ in covered) for code in referenced):
                # A restatement of a rule this criterion already carries.
                continue
            unparsed.append(
                {
                    "criterion": criterion,
                    "official_text": sentence,
                    "referenced": referenced,
                    "source_location": f"{page_url}#ruleSet-{rule_set_id}-{criterion}",
                    "spec_id": spec_id,
                    "version": version,
                    "rule_set_id": rule_set_id,
                }
            )
    return {
        "version": RULE_MATERIAL_VERSION,
        "coverage": "criterion_dom",
        "spec_id": spec_id,
        "version_label": version,
        "rule_set_id": rule_set_id,
        "rules": rules,
        "unparsed": unparsed,
        "visible_strengths": visible,
    }


def apply_criterion_rules(
    evidence: Dict[str, Dict[str, Any]], rule_material: Dict[str, Any]
) -> Tuple[
    Optional[Dict[str, Dict[str, Any]]],
    Optional[List[Dict[str, Any]]],
    Optional[Dict[str, Any]],
]:
    """Apply the rule material to the caller's evidence.

    Returns ``(effective_evidence, overrides, None)`` or ``(None, None, review)``
    when an unparsed constraint or an exclusion stands between met criteria.
    """
    met = {code for code, record in evidence.items() if record.get("status") == "met"}
    effective = dict(evidence)
    overrides: List[Dict[str, Any]] = []
    for note in rule_material["unparsed"]:
        if note["criterion"] in met and any(code in met for code in note["referenced"]):
            return (
                None,
                None,
                {
                    "reason": "criterion_rule_unresolved",
                    "detail": {
                        "criterion": note["criterion"],
                        "official_text": note["official_text"],
                        "regulates": note["referenced"],
                        "explanation": "the specification conditions these met criteria on "
                        "each other in a form the runtime does not execute",
                    },
                    "source_location": note["source_location"],
                },
            )
    for rule in rule_material["rules"]:
        criterion = rule["criterion"]
        other = rule["other"]
        if criterion not in met:
            continue
        if rule["type"] == "strength_override":
            if other not in met:
                continue
            if rule["strength"] not in rule_material["visible_strengths"].get(
                criterion, []
            ):
                return (
                    None,
                    None,
                    {
                        "reason": "strength_override_unresolved",
                        "detail": {
                            "criterion": criterion,
                            "strength": rule["strength"],
                            "official_text": rule["official_text"],
                            "explanation": "the override strength is not one the page "
                            "shows for this criterion",
                        },
                        "source_location": rule["source_location"],
                    },
                )
            # Keep registry spelling in the receipt, calculator spelling in evidence.
            applied = rule["strength"].replace(" ", "")
            effective[criterion] = dict(evidence[criterion], strength=applied)
            overrides.append(
                {
                    "criterion": criterion,
                    "applied_strength": applied,
                    "when": {"criterion": other, "status": "met"},
                    "official_text": rule["official_text"],
                    "source_location": rule["source_location"],
                    "source_url": rule["source_location"].split("#")[0],
                }
            )
            continue
        strength = rule.get("strength")
        if other in met and (
            strength is None
            or evidence[other].get("strength") == strength.replace(" ", "")
        ):
            return (
                None,
                None,
                {
                    "reason": "mutually_exclusive_criteria",
                    "detail": {
                        "criterion": criterion,
                        "other": other,
                        "other_strength": strength,
                        "rule_type": rule["type"],
                        "official_text": rule["official_text"],
                    },
                    "source_location": rule["source_location"],
                },
            )
    return effective, overrides, None
