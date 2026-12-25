"""Met criteria on a Released scene, checked against the verified page itself.

The combination executor matches official rows on the strength a caller
declares, and reads a criterion's text only for sentences that tie it to
another criterion. Whether the specification keeps the criterion at all, which
strengths it shows for it, and what it says about applying the criterion
itself were read nowhere, so a criterion the page marks "Not Applicable", or
one at a strength the page never shows, could be counted toward a formal
classification as long as a row listed it.

This module reads what the executor already trusts -- the version-bound page a
snapshot stores -- with the registry selectors and the application-regulating
grammar the runtime uses elsewhere, and reports every ``met`` record the page
does not support. Three things are checked mechanically: the criterion is kept
on the page, the declared strength is one the page shows, and the record
carries a trace where the specification withholds the criterion in a scenario
the runtime cannot evaluate. Nothing here verifies a clinical fact: such a
condition is quoted verbatim with its location, and the trace it asks for is
the reviewer's citation of that rule in the record's ``rule_refs``.
"""

import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, urlparse

from bs4 import BeautifulSoup

from .cspec_combination import _STRENGTHS
from .cspec_material import TRUSTED_FILE_HOSTS
from .cspec_scope import has_markup
from .cspec_rules import (
    _CODE_REF,
    _SENTENCE_END,
    _SIGNAL,
    _SUPPORTED,
    _criterion_dom,
    _vcep_part,
)

__all__ = [
    "AVAILABLE",
    "NOT_APPLICABLE",
    "UNVERIFIED",
    "enforce_released_criteria",
    "released_criterion_states",
]


READING_VERSION = 1
AVAILABLE = "available"
NOT_APPLICABLE = "not_applicable"
UNVERIFIED = "unverified"

# The calculator's spellings of the registry's strength labels, in the order
# the registry lists them, read through the combination executor's own mapping
# so a row and this reading spell one strength the same way.
_STRENGTH_ORDER = tuple(
    _STRENGTHS[label]
    for label in ("Very Strong", "Strong", "Moderate", "Supporting", "Stand Alone")
)
_STRENGTH_NAMES = frozenset(_STRENGTH_ORDER)
# The registry serves the same pages from two names.
_OFFICIAL_PAGE_HOSTS = TRUSTED_FILE_HOSTS

# What a regulating sentence says about the criterion. Two forms tell a
# sentence that withholds the criterion from one that restricts what may be
# counted toward it: a negated modal over an application verb ("should not be
# applied") and a restrictive "only" ("can be applied ... only", "only ... may
# be applied"). Which of the two it is depends on what the sentence is about.
#
# Which sentences are regulating at all is decided by the runtime's own signal
# (``cspec_rules._SIGNAL``), not here: the rule executor and this reading must
# see the same sentences, so a form that grammar does not know ("should only be
# applied", "is not applied") is not read by either.
_NEGATED = re.compile(
    r"\b(?:may\s+not|must\s+not|should\s+not|shall\s+not|cannot|can\s+not|will\s+not|"
    r"is\s+not|are\s+not|not\s+to\s+be|do\s+not|does\s+not|never)\s+(?:be\s+)?"
    r"(?:applied|used|counted|count|utilized|assigned|scored)\b",
    re.IGNORECASE,
)
_ONLY = re.compile(
    r"\b(?:can|may|should|will)\s+only\s+be\s+(?:applied|used|counted)\b"
    r"|\bonly\s+(?:can|may)\s+be\s+(?:applied|used|counted)\b"
    r"|\bonly\s+to\s+be\s+(?:applied|used|counted)\b"
    r"|\b(?:applied|used|counted)\b[^,.;]{0,60}\bonly\b",
    re.IGNORECASE,
)
# How a specification names the criterion it is talking about.
_RULE_WORD = re.compile(r"\b(?:rule|criterion|criteria|code)s?\b", re.IGNORECASE)


def _strength_name(label: Any) -> Optional[str]:
    """The calculator's spelling of a registry strength label, or None."""
    name = "".join(str(label).split())
    return name if name in _STRENGTH_NAMES else None


def _regulation(sentence: str, criterion: str) -> Optional[str]:
    """``"withholds"``, ``"restricts"`` or None for one sentence of a criterion.

    A sentence the rule executor already handles is not a condition here: one
    its grammar executes, or one that names another criterion. A sentence the
    signal matches that neither withholds nor restricts ("applied at the
    supporting level") is not a condition either. Of the rest,
    ``"withholds"`` is a sentence about the criterion itself -- "PP3 should not
    be used to evaluate variants at canonical splice sites" -- and
    ``"restricts"`` one about what may be counted toward it -- "each algorithm
    should not be counted as an independent criterion". The subject is read
    from the clause the regulating phrase sits in.
    """
    if not _SIGNAL.search(sentence):
        return None
    if any(pattern.search(sentence) for _, pattern in _SUPPORTED):
        return None
    if [code for code in _CODE_REF.findall(sentence) if code != criterion]:
        return None
    own_code = re.compile(rf"\b{criterion}(?![0-9A-Z])", re.IGNORECASE)
    kinds = set()
    for pattern in (_NEGATED, _ONLY):
        for match in pattern.finditer(sentence):
            clause = sentence[: match.start()]
            cut = max(clause.rfind(","), clause.rfind(";"), clause.rfind(":")) + 1
            subject = clause[cut:].strip()
            if not subject or own_code.search(subject) or _RULE_WORD.search(subject):
                kinds.add("withholds")
            else:
                kinds.add("restricts")
    if "withholds" in kinds:
        return "withholds"
    return "restricts" if kinds else None


def _conditions(text: str, criterion: str) -> Tuple[List[str], List[str]]:
    """The conditions on one criterion: those that withhold it, those that
    restrict what counts toward it."""
    withholds: List[str] = []
    restricts: List[str] = []
    for sentence in _SENTENCE_END.split(_vcep_part(text)):
        sentence = sentence.strip()
        if not sentence:
            continue
        regulation = _regulation(sentence, criterion)
        if regulation == "withholds":
            withholds.append(sentence)
        elif regulation == "restricts":
            restricts.append(sentence)
    return withholds, restricts


def _page_criteria(
    container, page_url: str, rule_set_id: str
) -> Optional[Dict[str, Dict[str, Any]]]:
    """Each criterion row of one rule set: what the page shows for it."""
    dom = _criterion_dom(container)
    if dom is None:
        return None
    texts, _visible = dom
    criteria: Dict[str, Dict[str, Any]] = {}
    for child in container.select("tr.criteria-code.child[data-cspec-cc-label]"):
        code = child["data-cspec-cc-label"]
        strengths = set()
        unreadable = False
        for node in child.select(".strength-spec:not(.hide)"):
            label = node.get("data-cspec-strength")
            if not label:
                continue
            name = _strength_name(label)
            if name is None:
                unreadable = True
            else:
                strengths.add(name)
        # The registry shows "Not Applicable" in place of every strength.
        not_applicable = any(
            "not-app" in (node.get("class") or [])
            for node in child.select(".cc-item:not(.hide)")
        )
        if unreadable or (not_applicable and strengths):
            # A label the calculator cannot name, or a page that says both:
            # nothing here may be read as allowed or as withheld.
            state, strengths = UNVERIFIED, set()
        elif not_applicable:
            state = NOT_APPLICABLE
        elif strengths:
            state = AVAILABLE
        else:
            state = UNVERIFIED
        # Read exactly as the rule executor reads a criterion: the same text,
        # registry labels and all, from the specification's own words on.
        withholds, restricts = _conditions(texts.get(code, ""), code)
        criteria[code] = {
            "state": state,
            "strengths": [name for name in _STRENGTH_ORDER if name in strengths],
            "rule_ref": f"{page_url}#ruleSet-{rule_set_id}-{code}",
            "withholds": withholds,
            "restricts": restricts,
        }
    return criteria


def released_criterion_states(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """What the snapshot's verified page shows for each criterion.

    ``coverage`` is ``"criterion_dom"`` when the stored page carries the rule
    set's criteria and ``"unavailable"`` when it does not (a text rendering, no
    single rule-set container, a duplicated criterion row). An unavailable
    reading has no ``criteria``: it says nothing about any criterion, which is
    not the same as finding none applicable.

    Each entry under ``criteria`` gives the criterion's ``state``
    (``"available"``, ``"not_applicable"`` or ``"unverified"``), the strengths
    the page shows for it in the calculator's spelling, ``rule_ref`` (the
    criterion's location on the version-bound page, as a reviewer cites it in
    ``rule_refs``), and the conditions read from its visible instructions.
    A criterion the page has no row for is absent from ``criteria``.
    """
    response = snapshot.get("response") or {}
    page = (snapshot.get("public_material") or {}).get("official_page") or {}
    page_text = page.get("text") or ""
    page_url = page.get("url") or ""
    rule_set_id = response.get("rule_set_id")
    reading: Dict[str, Any] = {
        "reading_version": READING_VERSION,
        "spec_id": response.get("spec_id"),
        "specification_version": response.get("version"),
        "rule_set_id": rule_set_id,
        "source_url": page_url,
        "coverage": "unavailable",
        "criteria": {},
    }
    if not has_markup(page_text):
        return reading
    soup = BeautifulSoup(page_text, "html.parser")
    containers = soup.find_all(id=f"ruleSet-{rule_set_id}")
    if len(containers) != 1:
        return reading
    criteria = _page_criteria(containers[0], page_url, rule_set_id)
    if criteria is None:
        return reading
    reading["coverage"] = "criterion_dom"
    reading["criteria"] = {code: criteria[code] for code in sorted(criteria)}
    return reading


def _cites_rule(
    rule_refs: Any, page_url: Any, rule_set_id: Any, criterion: str
) -> bool:
    """Whether ``rule_refs`` cites this criterion on the verified page.

    The reference is compared exactly: the page's path and version, the rule
    set, the criterion. Only the registry's two host names are interchangeable.
    """
    if not isinstance(rule_refs, list) or not isinstance(page_url, str):
        return False
    expected = urlparse(page_url)
    fragment = f"ruleSet-{rule_set_id}-{criterion}"
    for ref in rule_refs:
        if not isinstance(ref, str):
            continue
        target, _, anchor = ref.strip().partition("#")
        parsed = urlparse(target)
        if (
            anchor == fragment
            and parsed.scheme == "https"
            and parsed.hostname in _OFFICIAL_PAGE_HOSTS
            and parsed.path == expected.path
            and parse_qsl(parsed.query) == parse_qsl(expected.query)
        ):
            return True
    return False


def _detail(explanation: str) -> Dict[str, str]:
    return {
        "explanation": explanation,
        "action": "re-resolve the scene with ClinGen_resolve_cspec",
    }


def enforce_released_criteria(
    snapshot: Dict[str, Any], evidence: List[Dict[str, Any]]
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Every ``met`` record the snapshot's verified page does not support.

    Returns ``(reasons, warnings)``, each in ascending criterion order. A
    reason means the record cannot be counted on this Released scene:

    ``criterion_rule_unverified``
        The page says nothing usable about the criterion: it carries no
        criterion text, the criterion has no row, or it shows neither "Not
        Applicable" nor a strength the calculator can name. Unknown is not
        read as applicable.
    ``criterion_not_applicable``
        The page keeps the criterion "Not Applicable".
    ``criterion_strength_not_allowed``
        The declared strength is not one the page shows for the criterion.
    ``criterion_manual_check_untraced``
        The specification withholds the criterion in a scenario this runtime
        cannot evaluate. The official sentences are quoted with the rule's
        location, and the record must cite that location in ``rule_refs``.

    A condition on what may be counted toward a criterion cannot be evaluated
    here either, but it does not withhold the criterion: it is reported as an
    informational warning unless the record cites the rule. Records that are
    not ``met`` are not touched.
    """
    response = snapshot.get("response") or {}
    reading = released_criterion_states(snapshot)
    page_url = reading["source_url"]
    rule_set_id = reading["rule_set_id"]
    spec = f"{response.get('spec_id')} version {response.get('version')}"
    reasons: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    met = sorted(
        (
            record
            for record in evidence
            if isinstance(record, dict) and record.get("status") == "met"
        ),
        key=lambda record: str(record.get("criterion")),
    )
    for record in met:
        criterion = record.get("criterion")
        if not isinstance(criterion, str):
            continue
        entry = reading["criteria"].get(criterion)
        common = {"criterion": criterion, "source_url": page_url}
        if reading["coverage"] != "criterion_dom":
            reasons.append(
                {
                    "reason": "criterion_rule_unverified",
                    **common,
                    "source_location": page_url,
                    "detail": _detail(
                        "the stored page does not carry the rule set's criterion "
                        "text, so the specification's use of this criterion "
                        "cannot be read"
                    ),
                }
            )
            continue
        location = f"{page_url}#ruleSet-{rule_set_id}-{criterion}"
        common["source_location"] = location
        if entry is None:
            reasons.append(
                {
                    "reason": "criterion_rule_unverified",
                    **common,
                    "detail": _detail(
                        "the criterion has no row on the verified rule-set page"
                    ),
                }
            )
            continue
        if entry["state"] == UNVERIFIED:
            reasons.append(
                {
                    "reason": "criterion_rule_unverified",
                    **common,
                    "detail": _detail(
                        "the page shows the criterion neither 'Not Applicable' "
                        "nor a strength the calculator can name"
                    ),
                }
            )
            continue
        if entry["state"] == NOT_APPLICABLE:
            reasons.append(
                {
                    "reason": "criterion_not_applicable",
                    **common,
                    "detail": (
                        f"{criterion} is 'Not Applicable' in the Released "
                        f"specification {spec}; it cannot be met on this scene"
                    ),
                }
            )
            continue
        strength = record.get("strength")
        if strength not in entry["strengths"]:
            reasons.append(
                {
                    "reason": "criterion_strength_not_allowed",
                    **common,
                    "strength": strength,
                    "allowed_strengths": list(entry["strengths"]),
                    "detail": (
                        f"{spec} shows {criterion} at "
                        f"{', '.join(entry['strengths'])} only, not "
                        f"{strength!r}; a strength the page does not show "
                        "cannot be counted"
                    ),
                }
            )
            continue
        if not (entry["withholds"] or entry["restricts"]):
            continue
        if _cites_rule(record.get("rule_refs"), page_url, rule_set_id, criterion):
            continue
        if entry["withholds"]:
            reasons.append(
                {
                    "reason": "criterion_manual_check_untraced",
                    **common,
                    "strength": strength,
                    "official_text": list(entry["withholds"]),
                    "required_rule_ref": location,
                    "detail": (
                        f"{spec} withholds {criterion} in a scenario this "
                        "calculator cannot evaluate. Check the quoted rule for "
                        "this variant; to record that manual check, cite the "
                        "criterion's location on the verified page in this "
                        f"record's rule_refs: {location}"
                    ),
                }
            )
        else:
            warnings.append(
                {
                    "code": "spec_instruction_manual_check",
                    "severity": "informational",
                    "affected_criteria": [criterion],
                    "official_text": list(entry["restricts"]),
                    "required_rule_ref": location,
                    "source_location": location,
                    "message": (
                        f"{spec} restricts what may be counted toward "
                        f"{criterion}. This calculator cannot evaluate that; "
                        "check the quoted rule against the original report. "
                        "Citing the rule's location in rule_refs records the "
                        f"check: {location}"
                    ),
                }
            )
    return reasons, warnings
