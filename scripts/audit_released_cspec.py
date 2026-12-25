"""Offline audit of every Released CSpec rule set against the production readers.

The audit reads a frozen public corpus -- the registry index and the
version-bound rule-set pages saved beside it -- and writes one row per
(specification, version, rule set, criterion) for all 28 ACMG/AMP criteria.
Nothing is fetched and nothing is scored.

Each row records the structural state the page shows for the criterion, read
with the production DOM reader, and for BA1, BS1 and PM2 also what the
production frequency parser and assessor make of it when no observation is
bound:

* ``not_applicable``  the page shows the criterion's "Not Applicable" block
                      and no strength;
* ``available``        one or more visible strengths, each with instructions
                      (``strength_count`` above 1 is a multi-strength variant);
* ``unresolved``       neither a strength nor a "Not Applicable" block, so the
                      page does not say whether the criterion may be used;
* ``unreadable``       the page, rule set or row exists but cannot be read as
                      the released material for this version;
* ``missing``          the page, rule-set container or criterion row is absent.

For the frequency criteria ``frequency.class`` separates what the production
parser compiled (``exclusion_only`` for a narrative cutoff that can only
disprove, ``fully_parsed`` for a complete rule) from what it could not
(``unsupported``), and from what the assessor never reached because the page
offers no single strength. ``frequency.evidence_state`` is ``evidence_missing``
when a rule the assessor can execute stopped only for lack of a bound
observation; it is a statement about this audit, never about a variant.

PYTHONPATH=src .venv/bin/python scripts/audit_released_cspec.py \\
    --index /path/index.json --pages-dir /path/pages --out /path/audit-out

Writes ``rows.jsonl`` (one row per key and criterion), ``rule_sets.jsonl``
(one record per key), ``summary.json`` (counts; byte-stable across reruns) and
``run.json`` (command, versions, digests). The output carries identifiers,
hashes and labels only: page text is the registry's material and is written
only when ``--include-text`` is given.
"""

import argparse
import hashlib
import json
import platform
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

# The registry lists the 28 criteria in this order on every rule-set page.
CRITERIA_ORDER = (
    "PVS1",
    "PS1",
    "PS2",
    "PS3",
    "PS4",
    "PM1",
    "PM2",
    "PM3",
    "PM4",
    "PM5",
    "PM6",
    "PP1",
    "PP2",
    "PP3",
    "PP4",
    "PP5",
    "BA1",
    "BS1",
    "BS2",
    "BS3",
    "BS4",
    "BP1",
    "BP2",
    "BP3",
    "BP4",
    "BP5",
    "BP6",
    "BP7",
)
FREQUENCY_CRITERIA = ("BA1", "BS1", "PM2")

STATES = ("not_applicable", "available", "unresolved", "unreadable", "missing")
# How the instructions of an available criterion reached the page.
BASES = ("specified", "inherited", "unlabelled", "mixed")
# The registry's "Modification Type" values by which it says a specification
# left the generic ACMG/AMP criterion as it stands, and the value by which it
# says nothing about the modification.
INHERITED_TYPES = frozenset({"No change"})
UNLABELLED_TYPES = frozenset({"None"})

PARSER_OUTCOMES = (
    "not_applicable",
    "multi_strength_unsupported",
    "page_rule_unreadable",
    "unsupported",
    "exclusion_only",
    "fully_parsed",
)
# Parser outcomes, a rule the generic grammar cannot read but the assessor's
# own interpreter evaluates, and the states that stop the assessor outright.
FREQUENCY_CLASSES = PARSER_OUTCOMES + (
    "specialist_interpreter",
    "unresolved",
    "unreadable",
    "missing",
)
EVIDENCE_STATES = ("evidence_missing", "not_reached")
# Assessor reasons that stop before any observation is consulted.
BEFORE_EVIDENCE = frozenset(
    {
        "frequency_rule_strength_unverified",
        "rule_unresolved",
        "population_rule_scene_mismatch",
        "referenced_ba1_unresolved",
        "cdh1_rule_material_unverified",
    }
)
RULE_FIELDS = (
    "resolution_status",
    "interpreter",
    "evaluation_scope",
    "strength",
    "measure",
    "comparator",
    "threshold_exact",
    "upper_comparator",
    "upper_threshold_exact",
    "metric_scope",
    "callset",
    "ancestry",
    "allowed_datasets",
    "allowed_releases",
    "reference_genome",
    "exception",
    "required_gene",
    "requires_ad",
    "inherits_ba1",
)
_HP_ID = re.compile(r"HP:\d{7}")
# The signature of UTF-8 read as Latin-1, as the registry's servers sometimes
# render it. Informational: it is counted, never repaired.
_MOJIBAKE = re.compile("â[\u0080-\u009f]")
_OPS = re.compile(r"[<>\u2264\u2265\uff1c\uff1e]")
# Diagnostics of the audit's own, for the wording the parser leaves unresolved:
# whether it names a dataset with a release and a callset (the simple grammar
# needs both beside the comparison), and whether the registry's modification
# type is the last thing on the line, where that grammar cannot consume it.
_DATASET = re.compile(r"\b(?:gnomad\s+v\d|exac)\b")
_CALLSET = re.compile(r"\b(?:joint|exomes?|genomes?)\b")
_MODIFICATION_TYPE_END = re.compile(
    r"\b(?:disease-specific|gene-specific|general recommendation|no change|"
    r"clarification|analogous gene|other|none)\s*\.?\s*$"
)

SCHEMA = {
    "key": "spec_id + version + rule_set_id, for every rule set the index marks Released",
    "state": {
        "not_applicable": "the page shows the criterion's Not Applicable block and no strength",
        "available": "one or more visible strengths, each with instructions",
        "unresolved": "neither a visible strength nor a Not Applicable block",
        "unreadable": "the page, rule set or row exists but cannot be read for this version",
        "missing": "the page, rule-set container or criterion row is absent",
    },
    "basis": {
        "specified": "the registry names a Disease-specific, Gene-specific, Strength, "
        "Clarification, Analogous Gene or Other modification for every visible strength",
        "inherited": 'the registry\'s only modification type is "No change": the generic '
        "ACMG/AMP criterion applies as it stands",
        "unlabelled": "the registry states no modification type for any visible strength",
        "mixed": "visible strengths differ in the above",
    },
    "frequency.class": {
        "not_applicable": "the page marks the criterion Not Applicable",
        "multi_strength_unsupported": "more than one visible strength; the assessor reads only one",
        "page_rule_unreadable": "the assessor's page reader returned no rule for a single strength",
        "unsupported": "the production parser left the rule unresolved",
        "exclusion_only": "a narrative population cutoff that can only disprove the criterion",
        "fully_parsed": "a complete rule the assessor evaluates end to end",
        "specialist_interpreter": "the generic parser is unresolved but the assessor's own "
        "interpreter evaluates the rule",
        "unresolved": "neither a strength nor a Not Applicable block",
        "unreadable": "the page could not be read",
        "missing": "the page, rule set or row is absent",
    },
    "frequency.evidence_state": {
        "evidence_missing": "an executable rule stopped only for lack of a bound observation",
        "not_reached": "the assessor stopped before any observation was consulted",
    },
}


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _text(node):
    """Text rendered the way the production DOM reader renders it."""
    return " ".join(node.get_text(" ", strip=True).split())


def _hidden(node):
    return "hide" in (node.get("class") or [])


def _squash(value):
    return " ".join(value.split()).casefold()


def _tail(value):
    """Last path segment of a registry ``@id``."""
    return str(value or "").rstrip("/").rpartition("/")[2]


def _counted(values, order):
    counts = Counter(values)
    extra = sorted(key for key in counts if key not in order)
    return {
        **{name: counts.get(name, 0) for name in order},
        **{name: counts[name] for name in extra},
    }


def _version_bound_url(spec_url, version):
    return f"{spec_url}{'&' if '?' in spec_url else '?'}version={version}"


def _key_label(record):
    return f"{record['spec_id']}:{record['version']}:{record['rule_set_id']}"


def _readers():
    """The production readers the audit runs, imported from ``PYTHONPATH``."""
    from bs4 import BeautifulSoup

    from tooluniverse import __file__ as package_root, __version__
    from tooluniverse.acmg_population_frequency import (
        AUTOSOMAL_DOMINANT,
        PAGE_HOSTS,
        STRENGTHS,
        _official_rule,
        _page_rule,
    )
    from tooluniverse.clinical_calculators_tool import _ACMG_CRITERIA, _ACMG_RETIRED
    from tooluniverse.cspec_rules import (
        _canonical_strength,
        _criterion_dom,
        build_criterion_rules,
    )
    from tooluniverse.cspec_runtime import _canonical
    from tooluniverse.cspec_scope import (
        has_markup,
        page_displayed_version,
        rule_set_title,
        version_bound_page_url,
    )
    from tooluniverse.frequency_evidence import parse_frequency_rule

    if set(_ACMG_CRITERIA) != set(CRITERIA_ORDER) or len(CRITERIA_ORDER) != 28:
        raise SystemExit(
            "production _ACMG_CRITERIA no longer matches the 28 audited codes"
        )
    return SimpleNamespace(
        BeautifulSoup=BeautifulSoup,
        package_root=package_root,
        version=__version__,
        autosomal_dominant=AUTOSOMAL_DOMINANT,
        page_hosts=PAGE_HOSTS,
        allowed_strengths=STRENGTHS,
        official_rule=_official_rule,
        page_rule=_page_rule,
        retired=_ACMG_RETIRED,
        canonical_strength=_canonical_strength,
        criterion_dom=_criterion_dom,
        build_criterion_rules=build_criterion_rules,
        canonical=_canonical,
        has_markup=has_markup,
        page_displayed_version=page_displayed_version,
        rule_set_title=rule_set_title,
        version_bound_page_url=version_bound_page_url,
        parse_frequency_rule=parse_frequency_rule,
    )


def released_keys(index):
    """A key for every rule set the index marks Released.

    A key is ``(specification id, version, rule set id, specification url,
    rule set)``. Entries that cannot be keyed are returned beside them and are
    never dropped silently.
    """
    keys, errors = [], []
    for position, entry in enumerate(index.get("data") or []):
        if not isinstance(entry, dict) or entry.get("status") != "Released":
            continue
        spec_id = _tail(entry.get("@id"))
        version = entry.get("version")
        rule_sets = entry.get("ruleSets")
        url = entry.get("url")
        problem = None
        if not spec_id:
            problem = "released entry has no specification id"
        elif not isinstance(version, str) or not version.strip():
            problem = "released entry has no exact string version"
        elif not isinstance(url, str) or not url.strip():
            problem = "released entry has no specification url"
        elif not isinstance(rule_sets, list) or not rule_sets:
            problem = "released entry lists no rule sets"
        if problem:
            errors.append(
                {
                    "index_position": position,
                    "spec_id": spec_id or None,
                    "reason": problem,
                }
            )
            continue
        for rule_set in rule_sets:
            rule_set_id = _tail(
                rule_set.get("@id") if isinstance(rule_set, dict) else None
            )
            if not rule_set_id:
                errors.append(
                    {
                        "index_position": position,
                        "spec_id": spec_id,
                        "version": version,
                        "reason": "released rule set has no id",
                    }
                )
                continue
            keys.append((spec_id, version, rule_set_id, url.strip(), rule_set))
    keys.sort(key=lambda key: key[:3])
    return keys, errors


def index_scenes(rule_set):
    """The gene and inheritance bindings the index states for one rule set.

    A disease without a stated mode leaves the mode silent rather than
    constraining it, the way the resolver reads a binding; a mode whose id
    carries no HP term (the index's X-linked entries) is recorded without one.
    """
    genes, modes, scenes = set(), Counter(), set()
    for gene in rule_set.get("genes") or []:
        label = gene.get("label") if isinstance(gene, dict) else None
        if not isinstance(label, str) or not label.strip():
            continue
        label = label.strip()
        genes.add(label)
        for disease in gene.get("diseases") or []:
            stated = []
            for mode in (
                (disease.get("modeOfInheritance") or [])
                if isinstance(disease, dict)
                else []
            ):
                hp = (
                    _HP_ID.search(str(mode.get("@id") or ""))
                    if isinstance(mode, dict)
                    else None
                )
                stated.append(hp.group(0) if hp else None)
                modes[
                    (stated[-1], mode.get("@label") if isinstance(mode, dict) else None)
                ] += 1
            for inheritance in stated or [None]:
                scenes.add((label, inheritance))
    if not genes:
        binding = "unspecified"
    elif not modes:
        binding = "mode_silent"
    else:
        binding = "stated"
    return {
        "scene_binding": binding,
        "index_genes": sorted(genes),
        "index_inheritance_modes": [
            {"inheritance_id": inheritance, "label": text, "diseases": count}
            for (inheritance, text), count in sorted(
                modes.items(), key=lambda item: (item[0][0] or "", item[0][1] or "")
            )
        ],
        "index_scene_count": len(scenes),
        "_scenes": sorted(scenes, key=lambda scene: (scene[0], scene[1] or "")),
    }


def read_page(path, version, readers):
    """The frozen page of one key, as text, and what could be established of it."""
    record = {
        "page_file": str(path),
        "page_present": False,
        "page_state": "missing",
        "page_reason": "page_file_missing",
        "page_detail": None,
    }
    if not path.is_file():
        return None, record
    raw = path.read_bytes()
    record.update(page_present=True, page_bytes=len(raw), page_file_sha256=_sha256(raw))
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        record.update(
            page_state="unreadable",
            page_reason="page_is_not_utf8",
            page_detail=str(exc),
        )
        return None, record
    record["page_text_sha256"] = _sha256(text.encode("utf-8"))
    record["page_mojibake_sequences"] = len(_MOJIBAKE.findall(text))

    def unreadable(reason, detail=None):
        record.update(page_state="unreadable", page_reason=reason, page_detail=detail)
        return None, record

    if not readers.has_markup(text):
        return unreadable("page_has_no_markup")
    shown, error = readers.page_displayed_version(text)
    if error:
        return unreadable("page_version_unreadable", error)
    if shown != version:
        return unreadable("page_displays_another_version", shown)
    record.update(page_state="readable", page_reason=None, displayed_version=shown)
    return text, record


def material_binding(page_url, spec_id, version, readers):
    """Why the assessor would not trust ``page_url`` for this key, else None."""
    error = readers.version_bound_page_url(page_url, spec_id, version)
    if error:
        return error
    if urlsplit(page_url).netloc not in readers.page_hosts:
        return "official page host is not one the assessor reads"
    return None


def make_snapshot(page_url, text, spec_id, version, rule_set_id, scene, readers):
    """The shape of a resolved snapshot, carrying the frozen page as its material.

    The assessor reads ``public_material.official_page`` (text, url, sha256) and
    ``response``; nothing else of a resolver snapshot reaches the rule.
    """
    material = {
        "official_page": {
            "url": page_url,
            "text": text,
            "sha256": _sha256(text.encode("utf-8")),
        }
    }
    response = {
        "resolution_status": "resolved",
        "spec_id": spec_id,
        "version": version,
        "rule_set_id": rule_set_id,
        "scene": scene,
    }
    material_sha = _sha256(readers.canonical(material).encode("utf-8"))
    return {
        "resolution_id": f"cspec_{material_sha}",
        "material_sha256": material_sha,
        "scene": scene,
        "response": response,
        "public_material": material,
    }


def strength_basis(types):
    """``inherited``, ``specified`` or ``unlabelled`` from modification types."""
    if types & INHERITED_TYPES and not types - INHERITED_TYPES - UNLABELLED_TYPES:
        return "inherited"
    if types - UNLABELLED_TYPES:
        return "specified"
    return "unlabelled"


def criterion_structure(row, generic_text, readers, include_text):
    """The structural state of one criterion's single child row.

    The state is read from what the page shows: visible strength blocks and
    the "Not Applicable" block. A criterion the page neither offers nor marks
    is ``unresolved``; that is never read as absence.
    """
    result = {
        "criteria_code_id": row.get("data-cspec-cc-id"),
        "registry_base_strength": row.get("data-cspec-basestrength"),
        "registry_default_strength": row.get("data-cspec-defaultstrength"),
        "not_applicable_marker": False,
        "not_applicable_comment_chars": 0,
        "visible_strengths": [],
        "strength_count": 0,
        "multi_strength": False,
        "strengths": [],
        "basis": None,
    }
    markers = [node for node in row.select(".not-app") if not _hidden(node)]
    result["not_applicable_marker"] = bool(markers)
    if markers:
        comment = " ".join(_text(node) for node in markers)
        result["not_applicable_comment_chars"] = len(comment)
        if include_text:
            result["not_applicable_comment"] = comment
    for node in row.select(".strength-spec:not(.hide)"):
        label = node.get("data-cspec-strength")
        body = node.select_one(".strength-text")
        instruction = _text(body if body is not None else node)
        # The registry joins several types in one value ("Disease-specific,
        # Gene-specific" without a space); each is one type.
        types = {
            part.strip()
            for value in node.select(".modification-type .value")
            for part in _text(value).split(",")
            if part.strip()
        }
        strength = {
            "strength": label,
            "canonical_strength": readers.canonical_strength(label),
            "modification_types": sorted(types),
            "basis": strength_basis(types),
            "matches_generic_acmg_summary": bool(generic_text)
            and _squash(instruction) == _squash(generic_text),
            "text_sha256": _sha256(instruction.encode("utf-8")),
            "text_chars": len(instruction),
        }
        if include_text:
            strength["text"] = instruction
        result["strengths"].append(strength)
    result["visible_strengths"] = [item["strength"] for item in result["strengths"]]
    result["strength_count"] = len(result["strengths"])
    result["multi_strength"] = result["strength_count"] > 1

    if markers and result["strength_count"]:
        state, reason = "unreadable", "not_applicable_marker_with_visible_strength"
    elif markers:
        state, reason, result["basis"] = (
            "not_applicable",
            "not_applicable_marker_shown",
            "not_applicable",
        )
    elif result["strength_count"]:
        bases = {item["basis"] for item in result["strengths"]}
        result["basis"] = bases.pop() if len(bases) == 1 else "mixed"
        if any(item["strength"] is None for item in result["strengths"]):
            state, reason = "unreadable", "visible_strength_without_label"
        elif any(not item["text_chars"] for item in result["strengths"]):
            state, reason = "unreadable", "visible_strength_without_instructions"
        else:
            state, reason = (
                "available",
                "multi_strength" if result["multi_strength"] else "single_strength",
            )
    else:
        state, reason, result["basis"] = (
            "unresolved",
            "no_strength_and_no_not_applicable_marker",
            "unresolved",
        )
    result.update(state=state, reason=reason)
    return result


def decision_reason(decision):
    """Why the assessor stopped, in the order its own review reasons use."""
    rule = decision.get("rule") or {}
    for item in decision.get("measurements") or []:
        if item.get("reason"):
            return item["reason"]
    if rule.get("reason"):
        return rule["reason"]
    return (
        "rule_unresolved"
        if rule.get("resolution_status") not in (None, "resolved")
        else None
    )


def scene_classes(rule, scenes, autosomal_dominant):
    """Index scenes grouped by how the assessor's applicability gates judge them.

    Only a narrative population cutoff is gated on the scene (a required gene,
    or autosomal dominant inheritance); every other rule reads the same under
    all scenes. Each group is evaluated once, with its first scene.
    """
    if not scenes:
        return [("unspecified", {}, 0)]
    if rule.get("interpreter") != "necessary_population_cutoff":
        return [
            ("all", {"gene": scenes[0][0], "inheritance_id": scenes[0][1]}, len(scenes))
        ]
    required_gene, requires_ad = (
        rule.get("required_gene"),
        bool(rule.get("requires_ad")),
    )
    groups = {}
    for gene, inheritance in scenes:
        gates = (
            required_gene in (None, gene.casefold()),
            not requires_ad or inheritance == autosomal_dominant,
        )
        groups.setdefault(gates, []).append((gene, inheritance))
    classes = []
    for (gene_ok, ad_ok), members in sorted(groups.items(), reverse=True):
        label = "gene={};ad={}".format(
            "ok" if gene_ok else "mismatch", "ok" if ad_ok else "mismatch"
        )
        classes.append(
            (
                label,
                {"gene": members[0][0], "inheritance_id": members[0][1]},
                len(members),
            )
        )
    return classes


def parser_block(rule, text, label_free, include_text):
    """What the production parser made of the criterion's own rule wording."""
    status = rule.get("resolution_status")
    wording = label_free.casefold()
    block = {field: rule.get(field) for field in RULE_FIELDS}
    block.update(
        outcome="unsupported"
        if status != "resolved"
        else "exclusion_only"
        if rule.get("interpreter")
        else "fully_parsed",
        text_sha256=_sha256(text.encode("utf-8")),
        label_free_sha256=_sha256(label_free.encode("utf-8")),
        label_free_chars=len(label_free),
        # Diagnostics of the audit, not of the parser: how many comparison
        # signs the wording carries, whether it is narrative cutoff prose, and
        # what it names that the simple grammar needs.
        comparison_signs=len(_OPS.findall(label_free)),
        population_cutoff_grammar=bool(
            re.search(r"\b(?:based on|upper bound)\b", wording)
        ),
        names_dataset_release=_DATASET.search(wording) is not None,
        names_callset=_CALLSET.search(wording) is not None,
        trailing_modification_type=_MODIFICATION_TYPE_END.search(wording) is not None,
    )
    if include_text:
        block["label_free_text"] = label_free
    return block


def unsupported_wording(code_rows):
    """Why the parser left a rule unresolved: what the wording names.

    A rule that names a dataset with a release and a callset and is still
    unresolved is a candidate for the parser; one that names neither is
    under-specified on the page and stays with manual review.
    """
    parsers = [
        (row, row["frequency"]["parser"])
        for row in code_rows
        if (row["frequency"] or {}).get("parser", {}).get("outcome") == "unsupported"
    ]
    both = [
        row
        for row, parser in parsers
        if parser.get("names_dataset_release") and parser.get("names_callset")
    ]
    return {
        "total": len(parsers),
        "names_dataset_release": sum(
            1 for _, parser in parsers if parser.get("names_dataset_release")
        ),
        "names_callset": sum(1 for _, parser in parsers if parser.get("names_callset")),
        "names_dataset_release_and_callset": len(both),
        "names_neither": sum(
            1
            for _, parser in parsers
            if not parser.get("names_dataset_release")
            and not parser.get("names_callset")
        ),
        "narrative_cutoff_grammar": sum(
            1 for _, parser in parsers if parser.get("population_cutoff_grammar")
        ),
        "with_trailing_modification_type": sum(
            1 for _, parser in parsers if parser.get("trailing_modification_type")
        ),
        "without_comparison_sign": sum(
            1 for _, parser in parsers if not parser.get("comparison_signs")
        ),
        "keys_naming_dataset_and_callset": [_key_label(row) for row in both],
    }


def frequency_audit(
    snapshot, criterion, structure, scenes, binding, readers, include_text
):
    """Run the production parser and assessor on one frequency criterion.

    The assessor is given no observation, so a rule it can execute stops for
    lack of evidence: that is ``evidence_missing``, and it says nothing about
    any variant. A rule it cannot execute stops earlier.
    """
    rule_set_id = snapshot["response"]["rule_set_id"]
    page_rule = readers.page_rule(snapshot, criterion)
    rule = {}
    if page_rule is None:
        state = structure["state"]
        if state in ("not_applicable", "unresolved", "missing", "unreadable"):
            outcome = state
        elif structure.get("multi_strength"):
            outcome = "multi_strength_unsupported"
        else:
            outcome = "page_rule_unreadable"
        parser = dict({field: None for field in RULE_FIELDS}, outcome=outcome)
        if structure.get("strength_count") == 1:
            # The one strength the page shows, named as the assessor names it.
            label = structure["visible_strengths"][0]
            shown = readers.canonical_strength(label) or (
                "StandAlone" if criterion == "BA1" and label == "Stand Alone" else None
            )
            parser["visible_strength"] = shown
            parser["strength_allowed_by_assessor"] = (
                shown in readers.allowed_strengths[criterion]
            )
    else:
        text, url, strength, label_free = page_rule
        rule = readers.parse_frequency_rule(
            criterion, strength, label_free, f"{url}#ruleSet-{rule_set_id}-{criterion}"
        )
        parser = parser_block(rule, text, label_free, include_text)

    outcomes = []
    for scene_class, scene, count in scene_classes(
        rule, scenes, readers.autosomal_dominant
    ):
        bound = dict(
            snapshot, scene=scene, response=dict(snapshot["response"], scene=scene)
        )
        try:
            decision = readers.official_rule(bound, criterion, [])
        except Exception as exc:  # recorded, so one page cannot end the audit
            outcomes.append(
                {
                    "scene_class": scene_class,
                    "scene_count": count,
                    **scene,
                    "status": "error",
                    "reason": f"{type(exc).__name__}: {exc}",
                    "rule_resolution_status": None,
                }
            )
            continue
        diagnostic = decision.get("rule_diagnostics")
        if diagnostic:
            parser["blocker"] = diagnostic["blocker"]
            parser["reasons"] = diagnostic["reasons"]
        outcomes.append(
            {
                "scene_class": scene_class,
                "scene_count": count,
                **scene,
                "status": decision["status"],
                "reason": decision_reason(decision),
                "rule_resolution_status": (decision.get("rule") or {}).get(
                    "resolution_status"
                ),
            }
        )
    primary = outcomes[0]
    if parser["outcome"] == "unsupported" and primary["reason"] not in BEFORE_EVIDENCE:
        frequency_class = "specialist_interpreter"
    else:
        frequency_class = parser["outcome"]
    executable = frequency_class in (
        "exclusion_only",
        "fully_parsed",
        "specialist_interpreter",
    )
    evidence_state = (
        "evidence_missing"
        if executable and primary["reason"] not in BEFORE_EVIDENCE
        else "not_reached"
    )
    return {
        "class": frequency_class,
        "evidence_state": evidence_state,
        "assessor_material_binding": binding,
        "parser": parser,
        "assessor": {
            "status": primary["status"],
            "reason": primary["reason"],
            "rule_resolution_status": primary["rule_resolution_status"],
            "scene_dependent": len(
                {(item["status"], item["reason"]) for item in outcomes}
            )
            > 1,
            "outcomes": outcomes,
        },
    }


def _blank_row(base, code, url, readers, state=None, reason=None, detail=None):
    frequency = None
    if code in FREQUENCY_CRITERIA and state is not None:
        frequency = {
            "class": state,
            "evidence_state": "not_reached",
            "assessor_material_binding": None,
            "parser": {"outcome": state},
            "assessor": None,
        }
    return {
        **base,
        "criterion": code,
        "url": url,
        "criteria_code_id": None,
        "state": state,
        "reason": reason,
        "detail": detail,
        "basis": None,
        "visible_strengths": [],
        "production_visible_strengths": [],
        "strength_count": 0,
        "multi_strength": False,
        "strengths": [],
        "not_applicable_marker": False,
        "not_applicable_comment_chars": 0,
        "registry_base_strength": None,
        "registry_default_strength": None,
        "instruction_sha256": None,
        "instruction_chars": None,
        "rule_material_coverage": None,
        "cross_criterion_rules": None,
        "cross_criterion_unparsed": None,
        "retired_in_calculator": code in readers.retired,
        "frequency": frequency,
    }


def _finish(record, rows):
    states = Counter(row["state"] for row in rows)
    available = [row for row in rows if row["state"] == "available"]
    record["criteria_rows"] = len(rows)
    record["counts"] = {
        **{state: states.get(state, 0) for state in STATES},
        "available_single_strength": sum(
            1 for row in available if not row["multi_strength"]
        ),
        "available_multi_strength": sum(
            1 for row in available if row["multi_strength"]
        ),
        "basis": {
            basis: sum(1 for row in available if row["basis"] == basis)
            for basis in BASES
        },
    }
    record["rows_by_reason"] = dict(
        sorted(Counter(f"{row['state']}:{row['reason']}" for row in rows).items())
    )
    record["frequency"] = {}
    for row in rows:
        block = row["frequency"]
        if block:
            record["frequency"][row["criterion"]] = {
                "class": block["class"],
                "evidence_state": block["evidence_state"],
                "parser_outcome": (block.get("parser") or {}).get("outcome"),
                "assessor_reason": (block.get("assessor") or {}).get("reason"),
                "scene_dependent": bool(
                    (block.get("assessor") or {}).get("scene_dependent")
                ),
            }
    return record, rows


def audit_key(key, pages_dir, readers, include_text):
    """Audit one Released (specification, version, rule set)."""
    spec_id, version, rule_set_id, spec_url, rule_set = key
    page_url = _version_bound_url(spec_url, version)
    text, record = read_page(pages_dir / f"{spec_id}-{version}.html", version, readers)
    scenes = index_scenes(rule_set)
    scene_list = scenes.pop("_scenes")
    record = {
        "spec_id": spec_id,
        "version": version,
        "rule_set_id": rule_set_id,
        "spec_url": spec_url,
        "page_url": page_url,
        **record,
        **scenes,
        "rule_set_title": None,
        "rule_set_title_error": None,
        "rule_material_coverage": None,
        "assessor_material_binding": None,
    }
    base = {
        "spec_id": spec_id,
        "version": version,
        "rule_set_id": rule_set_id,
        "page_sha256": record.get("page_text_sha256"),
    }

    def rows_at_page_level(state, reason, detail):
        return [
            _blank_row(
                base,
                code,
                f"{page_url}#ruleSet-{rule_set_id}-{code}",
                readers,
                state,
                reason,
                detail,
            )
            for code in CRITERIA_ORDER
        ]

    if text is None:
        return _finish(
            record,
            rows_at_page_level(
                record["page_state"], record["page_reason"], record["page_detail"]
            ),
        )

    soup = readers.BeautifulSoup(text, "html.parser")
    containers = soup.find_all(id=f"ruleSet-{rule_set_id}")
    if len(containers) != 1:
        missing = not containers
        return _finish(
            record,
            rows_at_page_level(
                "missing" if missing else "unreadable",
                "rule_set_container_missing"
                if missing
                else "rule_set_container_not_unique",
                len(containers),
            ),
        )

    container = containers[0]
    record["rule_set_title"], record["rule_set_title_error"] = readers.rule_set_title(
        text, rule_set_id
    )
    material = readers.build_criterion_rules(
        text, spec_id, version, rule_set_id, page_url
    )
    record["rule_material_coverage"] = material["coverage"]
    record["assessor_material_binding"] = material_binding(
        page_url, spec_id, version, readers
    )
    dom = readers.criterion_dom(container)
    dom_texts, dom_visible = dom if dom is not None else ({}, {})
    snapshot = make_snapshot(page_url, text, spec_id, version, rule_set_id, {}, readers)

    rows = []
    for code in CRITERIA_ORDER:
        row = _blank_row(
            base, code, f"{page_url}#ruleSet-{rule_set_id}-{code}", readers
        )
        found = container.select(
            f'tr.criteria-code.child[data-cspec-cc-label="{code}"]'
        )
        if not found:
            row.update(state="missing", reason="criterion_row_missing")
        elif len(found) > 1:
            row.update(
                state="unreadable", reason="criterion_row_not_unique", detail=len(found)
            )
        else:
            generic = found[0].select_one(".acmg-summary .strength-text")
            row.update(
                criterion_structure(
                    found[0],
                    _text(generic) if generic is not None else "",
                    readers,
                    include_text,
                )
            )
        row["production_visible_strengths"] = dom_visible.get(code) or []
        row["rule_material_coverage"] = material["coverage"]
        if code in dom_texts:
            row["instruction_sha256"] = _sha256(dom_texts[code].encode("utf-8"))
            row["instruction_chars"] = len(dom_texts[code])
        row["cross_criterion_rules"] = sum(
            1 for item in material["rules"] if item["criterion"] == code
        )
        row["cross_criterion_unparsed"] = sum(
            1 for item in material["unparsed"] if item["criterion"] == code
        )
        if code in FREQUENCY_CRITERIA:
            row["frequency"] = frequency_audit(
                snapshot,
                code,
                row,
                scene_list,
                record["assessor_material_binding"],
                readers,
                include_text,
            )
        rows.append(row)
    return _finish(record, rows)


def failed_key(key, exc, readers):
    """A key the audit itself could not process: recorded, never dropped."""
    spec_id, version, rule_set_id, spec_url, _ = key
    page_url = _version_bound_url(spec_url, version)
    detail = f"{type(exc).__name__}: {exc}"
    record = {
        "spec_id": spec_id,
        "version": version,
        "rule_set_id": rule_set_id,
        "spec_url": spec_url,
        "page_url": page_url,
        "page_state": "unreadable",
        "page_reason": "audit_exception",
        "page_detail": detail,
        "audit_error": detail,
    }
    base = {
        "spec_id": spec_id,
        "version": version,
        "rule_set_id": rule_set_id,
        "page_sha256": None,
    }
    rows = [
        _blank_row(
            base,
            code,
            f"{page_url}#ruleSet-{rule_set_id}-{code}",
            readers,
            "unreadable",
            "audit_exception",
            detail,
        )
        for code in CRITERIA_ORDER
    ]
    return _finish(record, rows)


def audit(
    index, pages_dir, readers, include_text=False, specs=frozenset(), progress=None
):
    """Audit every Released key of ``index``; returns ``(records, rows, errors)``."""
    keys, errors = released_keys(index)
    if specs:
        keys = [key for key in keys if key[0] in specs]
    records, rows = [], []
    for key in keys:
        try:
            record, key_rows = audit_key(key, pages_dir, readers, include_text)
        except Exception as exc:  # recorded, so one page cannot end the audit
            record, key_rows = failed_key(key, exc, readers)
        records.append(record)
        rows.extend(key_rows)
        if progress:
            progress(len(records), len(keys))
    return records, rows, errors


def summarize(index, records, rows, errors):
    """Counts over the audit. Byte-stable for the same corpus and readers."""
    statuses = Counter(
        str(entry.get("status"))
        for entry in index.get("data") or []
        if isinstance(entry, dict)
    )
    state_counts = _counted((row["state"] for row in rows), STATES)
    available = [row for row in rows if row["state"] == "available"]
    frequency = {}
    for code in FREQUENCY_CRITERIA:
        code_rows = [row for row in rows if row["criterion"] == code]
        blocks = [row["frequency"] or {} for row in code_rows]
        by_class_evidence = Counter(
            (block.get("class"), block.get("evidence_state")) for block in blocks
        )
        keys_by_class = {}
        for row in code_rows:
            keys_by_class.setdefault((row["frequency"] or {}).get("class"), []).append(
                _key_label(row)
            )
        frequency[code] = {
            "class_counts": _counted(
                (block.get("class") for block in blocks), FREQUENCY_CLASSES
            ),
            "evidence_state_counts": _counted(
                (block.get("evidence_state") for block in blocks), EVIDENCE_STATES
            ),
            "class_by_evidence_state": {
                frequency_class: {
                    evidence: by_class_evidence.get((frequency_class, evidence), 0)
                    for evidence in EVIDENCE_STATES
                }
                for frequency_class in FREQUENCY_CLASSES
            },
            "parser_outcome_counts": _counted(
                ((block.get("parser") or {}).get("outcome") for block in blocks),
                PARSER_OUTCOMES,
            ),
            "parsed_strength_counts": dict(
                sorted(
                    Counter(
                        (block.get("parser") or {}).get("strength")
                        for block in blocks
                        if (block.get("parser") or {}).get("outcome")
                        in ("exclusion_only", "fully_parsed")
                    ).items()
                )
            ),
            "assessor_reason_counts": dict(
                sorted(
                    Counter(
                        (block.get("assessor") or {}).get("reason") or "none"
                        for block in blocks
                    ).items()
                )
            ),
            "scene_dependent_keys": sum(
                1
                for block in blocks
                if (block.get("assessor") or {}).get("scene_dependent")
            ),
            "unsupported_wording": unsupported_wording(code_rows),
            "keys_by_class": {
                frequency_class: keys_by_class[frequency_class]
                for frequency_class in FREQUENCY_CLASSES
                if keys_by_class.get(frequency_class)
            },
        }
    return {
        "schema": SCHEMA,
        "index": {
            "entries": sum(statuses.values()),
            "status_counts": dict(sorted(statuses.items())),
            "errors": errors,
        },
        "keys": len(records),
        "released_specifications": len(
            {(record["spec_id"], record["version"]) for record in records}
        ),
        "rows": len(rows),
        "pages": _counted(
            (record.get("page_state", "unknown") for record in records),
            ("readable", "missing", "unreadable"),
        ),
        "scene_binding": _counted(
            (record.get("scene_binding") or "none" for record in records),
            ("stated", "mode_silent", "unspecified"),
        ),
        "rule_material_coverage": _counted(
            (record.get("rule_material_coverage") or "none" for record in records),
            ("criterion_dom", "unavailable"),
        ),
        "assessor_material_binding_errors": [
            _key_label(record)
            for record in records
            if record.get("assessor_material_binding")
        ],
        "audit_errors": [
            {"key": _key_label(record), "error": record["audit_error"]}
            for record in records
            if record.get("audit_error")
        ],
        "state_counts": state_counts,
        "available": {
            "single_strength": sum(1 for row in available if not row["multi_strength"]),
            "multi_strength": sum(1 for row in available if row["multi_strength"]),
            "basis_counts": _counted((row["basis"] for row in available), BASES),
            "strength_count_distribution": dict(
                sorted(Counter(str(row["strength_count"]) for row in available).items())
            ),
            "matching_generic_acmg_summary": sum(
                1
                for row in available
                if all(
                    item["matches_generic_acmg_summary"] for item in row["strengths"]
                )
            ),
        },
        "unresolved_by_criterion": dict(
            sorted(
                Counter(
                    row["criterion"] for row in rows if row["state"] == "unresolved"
                ).items()
            )
        ),
        "state_by_criterion": {
            code: _counted(
                (row["state"] for row in rows if row["criterion"] == code), STATES
            )
            for code in CRITERIA_ORDER
        },
        "criteria_with_unparsed_cross_criterion_rules": sum(
            1 for row in rows if row["cross_criterion_unparsed"]
        ),
        "frequency": frequency,
    }


def render(summary):
    pages = summary["pages"]
    lines = [
        "Released: {keys} rule sets over {specs} specification versions; pages readable {readable}, "
        "missing {missing}, unreadable {unreadable}; index errors {index_errors}; audit errors {audit_errors}".format(
            keys=summary["keys"],
            specs=summary["released_specifications"],
            readable=pages["readable"],
            missing=pages["missing"],
            unreadable=pages["unreadable"],
            index_errors=len(summary["index"]["errors"]),
            audit_errors=len(summary["audit_errors"]),
        ),
        "criteria rows: {} | {}".format(
            summary["rows"],
            " | ".join(
                f"{state} {count}" for state, count in summary["state_counts"].items()
            ),
        ),
        "  available: single strength {single}, multi strength {multi}; basis {basis}".format(
            single=summary["available"]["single_strength"],
            multi=summary["available"]["multi_strength"],
            basis=", ".join(
                f"{k} {v}" for k, v in summary["available"]["basis_counts"].items()
            ),
        ),
        "frequency criteria (production parser and assessor; no observation bound):",
    ]
    for code, block in summary["frequency"].items():
        parts = []
        for frequency_class, count in block["class_counts"].items():
            if not count:
                continue
            shown = ", ".join(
                f"{state} {n}"
                for state, n in block["class_by_evidence_state"][
                    frequency_class
                ].items()
                if n
            )
            parts.append(
                f"{frequency_class} {count}" + (f" [{shown}]" if shown else "")
            )
        lines.append(f"  {code}: " + (", ".join(parts) or "none"))
        wording = block["unsupported_wording"]
        if wording["total"]:
            lines.append(
                "      of {} unsupported: {} narrative cutoff prose; {} name a dataset "
                "and a callset, {} name neither; {} end in a modification type; "
                "{} carry no comparison sign".format(
                    wording["total"],
                    wording["narrative_cutoff_grammar"],
                    wording["names_dataset_release_and_callset"],
                    wording["names_neither"],
                    wording["with_trailing_modification_type"],
                    wording["without_comparison_sign"],
                )
            )
    return "\n".join(lines)


def run_metadata(readers, arguments, elapsed):
    """What a rerun needs to be compared with this one."""
    script = Path(__file__).resolve()

    def git(*arguments_):
        try:
            done = subprocess.run(
                ["git", *arguments_],
                cwd=script.parent.parent,
                capture_output=True,
                text=True,
                timeout=20,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return done.stdout.strip() if done.returncode == 0 else None

    return {
        "command": " ".join(["python", *sys.argv]),
        "recorded_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_seconds": round(elapsed, 3),
        "python": platform.python_version(),
        "tooluniverse": {
            "version": readers.version,
            "package_root": readers.package_root,
        },
        "script_sha256": _sha256(script.read_bytes()),
        "git_head": git("rev-parse", "HEAD"),
        "script_dirty_against_head": bool(
            git(
                "status",
                "--porcelain",
                "--",
                str(script.relative_to(script.parent.parent)),
            )
        ),
        "inputs": {
            "index": str(arguments.index),
            "pages_dir": str(arguments.pages_dir),
        },
        "flags": {
            "include_text": arguments.include_text,
            "spec": arguments.spec or [],
            "fail_on": arguments.fail_on,
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--index", required=True, type=Path, help="frozen registry index.json"
    )
    parser.add_argument(
        "--pages-dir",
        required=True,
        type=Path,
        help="directory of GNxxx-version.html pages",
    )
    parser.add_argument(
        "--out",
        required=True,
        type=Path,
        help="directory to write the audit output into",
    )
    parser.add_argument(
        "--spec", action="append", help="audit only this specification id (repeatable)"
    )
    parser.add_argument(
        "--include-text",
        action="store_true",
        help="also write the registry's text (copyrighted material) into the rows",
    )
    parser.add_argument(
        "--fail-on",
        nargs="*",
        choices=STATES,
        default=[],
        help="exit 1 when any criterion row has one of these states",
    )
    parser.add_argument("--quiet", action="store_true", help="print only errors")
    args = parser.parse_args(argv)

    readers = _readers()
    try:
        index = json.loads(args.index.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        parser.error(f"cannot read index: {exc}")
    if not isinstance(index, dict) or not isinstance(index.get("data"), list):
        parser.error("index must be an object with a data list")

    started = time.monotonic()

    def progress(done, total):
        if not args.quiet and (done % 25 == 0 or done == total):
            print(f"  audited {done}/{total} rule sets", file=sys.stderr)

    records, rows, errors = audit(
        index,
        args.pages_dir,
        readers,
        args.include_text,
        set(args.spec or ()),
        progress,
    )
    summary = summarize(index, records, rows, errors)

    def lines(items):
        return "".join(
            json.dumps(item, ensure_ascii=False) + "\n" for item in items
        ).encode("utf-8")

    rows_bytes, records_bytes = lines(rows), lines(records)
    summary["output"] = {
        "rows": "rows.jsonl",
        "rows_sha256": _sha256(rows_bytes),
        "rule_sets": "rule_sets.jsonl",
        "rule_sets_sha256": _sha256(records_bytes),
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "rows.jsonl").write_bytes(rows_bytes)
    (args.out / "rule_sets.jsonl").write_bytes(records_bytes)
    (args.out / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (args.out / "run.json").write_text(
        json.dumps(
            run_metadata(readers, args, time.monotonic() - started),
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    if not args.quiet:
        print(render(summary))
        print("  rows sha256 {}".format(summary["output"]["rows_sha256"]))
    if summary["index"]["errors"] or summary["audit_errors"]:
        print(
            "warning: {} index error(s), {} audit error(s); see summary.json".format(
                len(summary["index"]["errors"]), len(summary["audit_errors"])
            ),
            file=sys.stderr,
        )
    failing = sorted(
        state for state in args.fail_on if summary["state_counts"].get(state)
    )
    if failing:
        print("failing states: " + ", ".join(failing), file=sys.stderr)
    return 1 if failing else 0


if __name__ == "__main__":
    sys.exit(main())
