"""The Released CSpec audit reads pages the way production does and declines to guess.

`scripts/audit_released_cspec.py` classifies every criterion of every Released
rule set. Its value depends on three things: the states come from what the page
shows, the frequency criteria are judged by the production parser and assessor
rather than by a copy of them, and a criterion the page does not settle is
reported as `unresolved` instead of being folded into "not applicable".

The pages here are built for the tests in the registry's own markup. No
registry text is used.
"""

import importlib.util
import json
import pathlib
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

_SCRIPT = (
    pathlib.Path(__file__).resolve().parents[2] / "scripts" / "audit_released_cspec.py"
)


def _module():
    spec = importlib.util.spec_from_file_location("audit_released_cspec", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


AUDIT = _module()
CRITERIA = AUDIT.CRITERIA_ORDER
SPEC_URL = "https://cspec.genome.network/cspec/ui/svi/doc/GN900"
# A simple rule the production grammar resolves: one measure, one dataset with
# a release, one callset, one comparison, nothing else on the line.
SIMPLE_RULE = "Allele frequency > 0.01 in gnomAD v2.1.1 exomes"
CUTOFF_HEAD = (
    "Allele frequency is ≥0.001 based on the filtering allele frequency (FAF) "
    "in gnomad in the subpopulation with the highest frequency (popmax)."
)
CUTOFF_RULE = CUTOFF_HEAD + " Set confidence to 0.95 (95%)."


def _readers():
    return AUDIT._readers()


def _number(code):
    return str(100 + CRITERIA.index(code))


def _row(code, blocks=(), not_applicable=True):
    """One criterion row. Without strength blocks and with the marker shown it
    is what the registry renders for "Not Applicable"."""
    marker = "" if not_applicable else " hide"
    number = _number(code)
    generic = (
        '<div class="acmg-summary cc-item global"><div class="strength-text">'
        f'<div class="html">Generic summary of {code}.</div></div></div>'
    )
    return (
        '<tr class="criteria-code child Pathogenic" data-cspec-basestrength="Pathogenic" '
        f'data-cspec-cc-id="{number}" data-cspec-cc-label="{code}" '
        f'data-cspec-defaultstrength="Supporting" id="child-{number}">'
        f'<td class="strength-specs" colspan="5">{generic}{"".join(blocks)}'
        f'<div class="cc-item not-app{marker}"><div class="na"> Not Applicable</div></div>'
        "</td></tr>"
    )


def _strength(code, label, text, modification=None):
    """One visible strength block, as the registry renders it."""
    css = label.replace(" ", "")
    number = _number(code)
    block = (
        f'<div class="strength-spec cc-item {css} app" data-cspec-strength="{label}">'
        f'<div class="row strength"><div class="strength-label"> {label}</div>'
        '<div class="strength-text"><div class="row">'
        f'<div class="html" id="{code}{css}html-{number}"><p>{text}</p></div>'
        "</div></div></div>"
    )
    if modification is not None:
        block += (
            '<div class="modification-type app"><div class="row">'
            '<span class="prop">Modification Type: </span>'
            f'<span class="value">{modification}</span></div></div>'
        )
    return block + "</div>"


def _page(version, rule_set_id, rows):
    return (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        "<title>Criteria Specification Registry</title></head><body>"
        '<span class="prop-value version"><span class="prop">Version</span>'
        f'<span class="value">{version}</span></span>'
        f'<div class="panel" id="ruleSet-{rule_set_id}"><div class="panel-title">'
        '<div class="title-text">Rules for a synthetic gene</div></div>'
        f"<table>{''.join(rows)}</table></div></body></html>"
    )


def _rows(**overrides):
    """All 28 criteria "Not Applicable", except those given as ``code=...``: a
    list of strength blocks, or ``None`` for a criterion the page never settles."""
    rows = []
    for code in CRITERIA:
        if code not in overrides:
            rows.append(_row(code))
        elif overrides[code] is None:
            rows.append(_row(code, not_applicable=False))
        else:
            rows.append(_row(code, overrides[code], not_applicable=False))
    return rows


def _entry(
    spec_id="GN900",
    version="1.0",
    rule_set_id="1",
    status="Released",
    genes=("GENE_A",),
    modes=("HP:0000006",),
):
    disease = {
        "@id": "http://purl.obolibrary.org/obo/MONDO_0000001",
        "label": "MONDO:0000001",
    }
    if modes:
        disease["modeOfInheritance"] = [
            {"@id": f"https://hpo.jax.org/app/browse/term/{mode}", "@label": mode}
            for mode in modes
        ]
    return {
        "@id": "https://cspec.genome.network/cspec/api/SequenceVariantInterpretation/id/"
        + spec_id,
        "url": f"https://cspec.genome.network/cspec/ui/svi/doc/{spec_id}",
        "version": version,
        "status": status,
        "ruleSets": [
            {
                "@id": "https://cspec.genome.network/cspec/api/RuleSet/id/"
                + rule_set_id,
                "genes": [
                    {"label": gene, "diseases": [dict(disease)]} for gene in genes
                ],
            }
        ],
    }


def _corpus(root, entries, pages):
    """Write an index and pages shaped like the frozen corpus.

    ``pages`` maps a specification id to ``(version, rule set id, rows)``; an
    entry without a page is a key whose page file is missing.
    """
    (root / "pages").mkdir(parents=True, exist_ok=True)
    (root / "index.json").write_text(
        json.dumps({"data": list(entries)}), encoding="utf-8"
    )
    for spec_id, (version, rule_set_id, rows) in pages.items():
        (root / "pages" / f"{spec_id}-{version}.html").write_text(
            _page(version, rule_set_id, rows), encoding="utf-8"
        )
    return {"data": list(entries)}, root / "pages"


def _run(root, entries, pages, **options):
    index, pages_dir = _corpus(root, entries, pages)
    return AUDIT.audit(index, pages_dir, _readers(), **options)


def _by_code(rows):
    return {row["criterion"]: row for row in rows}


# --- keys and scenes ---------------------------------------------------------


def test_every_released_rule_set_is_a_key_and_unkeyable_entries_are_reported():
    entries = [
        _entry(),
        _entry(
            spec_id="GN901",
            version="2.0",
            rule_set_id="7",
            status="Pilot Rules In Prep",
        ),
        _entry(spec_id="GN902", version="2.0", rule_set_id="8"),
        {
            "@id": "https://cspec.genome.network/cspec/api/SequenceVariantInterpretation/id/GN903",
            "status": "Released",
            "url": SPEC_URL,
        },
        dict(_entry(spec_id="GN904"), ruleSets=[]),
    ]
    keys, errors = AUDIT.released_keys({"data": entries})
    assert [key[:3] for key in keys] == [("GN900", "1.0", "1"), ("GN902", "2.0", "8")]
    assert [error["spec_id"] for error in errors] == ["GN903", "GN904"]
    assert [error["reason"] for error in errors] == [
        "released entry has no exact string version",
        "released entry lists no rule sets",
    ]


def test_index_scenes_keep_silent_modes_and_modes_without_an_hp_term():
    stated = AUDIT.index_scenes(_entry()["ruleSets"][0])
    assert stated["scene_binding"] == "stated"
    assert stated["index_genes"] == ["GENE_A"]
    assert stated["_scenes"] == [("GENE_A", "HP:0000006")]
    assert stated["index_inheritance_modes"] == [
        {"inheritance_id": "HP:0000006", "label": "HP:0000006", "diseases": 1}
    ]

    silent = AUDIT.index_scenes(_entry(modes=())["ruleSets"][0])
    assert silent["scene_binding"] == "mode_silent"
    assert silent["_scenes"] == [("GENE_A", None)]

    # The index gives X-linked entries an empty id: the mode is stated, but it
    # carries no HP term to bind a scene to.
    x_linked = _entry()
    x_linked["ruleSets"][0]["genes"][0]["diseases"][0]["modeOfInheritance"] = [
        {"@id": "", "@label": "X-linked inheritance"}
    ]
    unbound = AUDIT.index_scenes(x_linked["ruleSets"][0])
    assert unbound["scene_binding"] == "stated"
    assert unbound["index_inheritance_modes"] == [
        {"inheritance_id": None, "label": "X-linked inheritance", "diseases": 1}
    ]
    assert unbound["_scenes"] == [("GENE_A", None)]

    unspecified = AUDIT.index_scenes(
        {"@id": "https://cspec.genome.network/cspec/api/RuleSet/id/9"}
    )
    assert unspecified["scene_binding"] == "unspecified"
    assert unspecified["index_genes"] == [] and unspecified["_scenes"] == []


# --- pages -------------------------------------------------------------------


def test_a_missing_page_is_reported_for_every_criterion(tmp_path):
    records, rows, errors = _run(tmp_path, [_entry()], {})
    assert errors == []
    assert len(rows) == 28 == records[0]["criteria_rows"]
    assert {row["state"] for row in rows} == {"missing"}
    assert {row["reason"] for row in rows} == {"page_file_missing"}
    assert records[0]["page_state"] == "missing" and records[0]["page_present"] is False
    for code in AUDIT.FREQUENCY_CRITERIA:
        assert _by_code(rows)[code]["frequency"] == {
            "class": "missing",
            "evidence_state": "not_reached",
            "assessor_material_binding": None,
            "parser": {"outcome": "missing"},
            "assessor": None,
        }


@pytest.mark.parametrize(
    ("content", "state", "reason"),
    [
        (
            _page("2.0", "1", _rows()).encode("utf-8"),
            "unreadable",
            "page_displays_another_version",
        ),
        (b"Version: 1.0\n", "unreadable", "page_has_no_markup"),
        (b"<html><body>\xff\xfe</body></html>", "unreadable", "page_is_not_utf8"),
        (
            b"<html><body><h1>Server Error</h1></body></html>",
            "unreadable",
            "page_version_unreadable",
        ),
        (
            _page("1.0", "1", _rows())
            .replace('id="ruleSet-1"', 'id="ruleSet-2"')
            .encode("utf-8"),
            "missing",
            "rule_set_container_missing",
        ),
        (
            _page("1.0", "1", _rows())
            .replace("</table>", '<div id="ruleSet-1"></div></table>')
            .encode("utf-8"),
            "unreadable",
            "rule_set_container_not_unique",
        ),
    ],
)
def test_a_page_that_is_not_the_released_rule_set_is_not_read(
    tmp_path, content, state, reason
):
    _corpus(tmp_path, [_entry()], {})
    (tmp_path / "pages" / "GN900-1.0.html").write_bytes(content)
    records, rows, errors = AUDIT.audit(
        {"data": [_entry()]}, tmp_path / "pages", _readers()
    )
    assert errors == []
    assert {row["state"] for row in rows} == {state}
    assert {row["reason"] for row in rows} == {reason}
    # A page that cannot be read is so for the whole rule set; a readable page
    # can still lack the rule set's container.
    page_level = reason.startswith("page_")
    assert records[0]["page_state"] == (state if page_level else "readable")
    # Even an unreadable page is cited by its version-bound location.
    assert {row["url"] for row in rows} == {
        f"{SPEC_URL}?version=1.0#ruleSet-1-{c}" for c in CRITERIA
    }
    assert all(
        row["frequency"]["class"] in (state,)
        for row in rows
        if row["criterion"] in AUDIT.FREQUENCY_CRITERIA
    )


def test_page_hashes_bind_rows_to_the_version_bound_file(tmp_path):
    _, rows, _ = _run(tmp_path, [_entry()], {"GN900": ("1.0", "1", _rows())})
    raw = (tmp_path / "pages" / "GN900-1.0.html").read_bytes()
    records, _, _ = AUDIT.audit({"data": [_entry()]}, tmp_path / "pages", _readers())
    record = records[0]
    assert record["page_state"] == "readable" and record["displayed_version"] == "1.0"
    assert record["page_url"] == f"{SPEC_URL}?version=1.0"
    assert (
        record["page_file_sha256"] == record["page_text_sha256"] == AUDIT._sha256(raw)
    )
    assert {row["page_sha256"] for row in rows} == {record["page_text_sha256"]}
    pvs1 = _by_code(rows)["PVS1"]
    assert pvs1["url"] == f"{SPEC_URL}?version=1.0#ruleSet-1-PVS1"
    assert pvs1["criteria_code_id"] == "100" and len(pvs1["instruction_sha256"]) == 64
    assert record["rule_set_title"] == "Rules for a synthetic gene"
    assert record["rule_material_coverage"] == "criterion_dom"
    assert record["assessor_material_binding"] is None


# --- structural states -------------------------------------------------------

UNLABELED = (
    '<div class="strength-spec cc-item app"><div class="strength-text">x</div></div>'
)


def test_states_are_read_from_what_the_page_shows(tmp_path):
    rows = _rows(
        PVS1=[
            _strength(
                "PVS1", "Very Strong", "Null variant in the gene.", "Disease-specific"
            )
        ],
        PS1=[
            _strength(
                "PS1",
                "Strong",
                "No specifications. Apply the general rule.",
                "No change",
            )
        ],
        PS2=[
            _strength("PS2", "Strong", "Two observations."),
            _strength("PS2", "Moderate", "One observation.", "Strength"),
        ],
        PS3=[_strength("PS3", "Strong", "Generic summary of PS3.", "No change,None")],
        PM4=[UNLABELED],
        BP7=[_strength("BP7", "Supporting", "")],
        PP5=None,
    )
    # The marker shown beside a strength contradicts itself.
    rows[CRITERIA.index("PS4")] = _row(
        "PS4", [_strength("PS4", "Strong", "Case count.")]
    )
    del rows[CRITERIA.index("BP6")]  # the criterion row is absent from the page
    records, audited, _ = _run(tmp_path, [_entry()], {"GN900": ("1.0", "1", rows)})
    by_code = _by_code(audited)

    pvs1 = by_code["PVS1"]
    assert (pvs1["state"], pvs1["reason"], pvs1["basis"]) == (
        "available",
        "single_strength",
        "specified",
    )
    assert pvs1["visible_strengths"] == ["Very Strong"] and pvs1["strength_count"] == 1
    assert pvs1["multi_strength"] is False
    assert pvs1["production_visible_strengths"] == ["Very Strong"]
    assert (
        pvs1["criteria_code_id"] == "100"
        and pvs1["registry_base_strength"] == "Pathogenic"
    )

    # "No change" is the registry saying the generic criterion stands.
    ps1 = by_code["PS1"]
    assert (ps1["state"], ps1["basis"]) == ("available", "inherited")
    assert ps1["strengths"][0]["modification_types"] == ["No change"]
    assert ps1["strengths"][0]["matches_generic_acmg_summary"] is False
    assert by_code["PS3"]["strengths"][0]["matches_generic_acmg_summary"] is True

    # Two strengths that came by different routes are a mixed multi-strength row.
    ps2 = by_code["PS2"]
    assert (ps2["state"], ps2["reason"], ps2["basis"]) == (
        "available",
        "multi_strength",
        "mixed",
    )
    assert (
        ps2["visible_strengths"] == ["Strong", "Moderate"]
        and ps2["multi_strength"] is True
    )
    assert [item["basis"] for item in ps2["strengths"]] == ["unlabelled", "specified"]

    # Several types joined in one registry value are separate types.
    assert by_code["PS3"]["strengths"][0]["modification_types"] == ["No change", "None"]
    assert by_code["PS3"]["basis"] == "inherited"

    assert (by_code["PS4"]["state"], by_code["PS4"]["reason"]) == (
        "unreadable",
        "not_applicable_marker_with_visible_strength",
    )
    assert (by_code["PM4"]["state"], by_code["PM4"]["reason"]) == (
        "unreadable",
        "visible_strength_without_label",
    )
    assert (by_code["BP7"]["state"], by_code["BP7"]["reason"]) == (
        "unreadable",
        "visible_strength_without_instructions",
    )
    assert (by_code["BP6"]["state"], by_code["BP6"]["reason"]) == (
        "missing",
        "criterion_row_missing",
    )

    bp1 = by_code["BP1"]
    assert (bp1["state"], bp1["reason"], bp1["basis"]) == (
        "not_applicable",
        "not_applicable_marker_shown",
        "not_applicable",
    )
    assert bp1["not_applicable_marker"] is True and bp1["strength_count"] == 0
    assert bp1["visible_strengths"] == [] and bp1["production_visible_strengths"] == []

    counts = records[0]["counts"]
    assert (counts["available"], counts["available_multi_strength"]) == (4, 1)
    assert (
        counts["unreadable"] == 3
        and counts["missing"] == 1
        and counts["unresolved"] == 1
    )
    assert counts["not_applicable"] == 28 - 4 - 3 - 1 - 1
    assert counts["basis"] == {
        "specified": 1,
        "inherited": 2,
        "unlabelled": 0,
        "mixed": 1,
    }


def test_a_criterion_the_page_does_not_settle_is_unresolved_not_absent(tmp_path):
    _, rows, _ = _run(tmp_path, [_entry()], {"GN900": ("1.0", "1", _rows(PP5=None))})
    pp5 = _by_code(rows)["PP5"]
    assert (pp5["state"], pp5["reason"], pp5["basis"]) == (
        "unresolved",
        "no_strength_and_no_not_applicable_marker",
        "unresolved",
    )
    assert pp5["not_applicable_marker"] is False and pp5["strength_count"] == 0
    assert pp5["retired_in_calculator"] is True
    assert len(pp5["instruction_sha256"]) == 64  # what production reads is hashed
    assert {row["criterion"] for row in rows if row["retired_in_calculator"]} == {
        "PP5",
        "BP6",
    }
    assert _by_code(rows)["BP6"]["state"] == "not_applicable"


def test_modification_types_decide_how_instructions_reached_the_page():
    basis = AUDIT.strength_basis
    assert basis({"No change"}) == "inherited"
    assert basis({"No change", "None"}) == "inherited"
    assert basis({"None"}) == "unlabelled"
    assert basis(set()) == "unlabelled"
    assert basis({"No change", "Strength"}) == "specified"
    assert basis({"General recommendation"}) == "specified"
    assert basis({"Disease-specific", "Gene-specific"}) == "specified"


# --- frequency criteria through the production parser and assessor ----------


def test_a_fully_specified_rule_is_parsed_and_stops_only_for_evidence(tmp_path):
    overrides = {"BA1": [_strength("BA1", "Stand Alone", SIMPLE_RULE)]}
    _, rows, _ = _run(tmp_path, [_entry()], {"GN900": ("1.0", "1", _rows(**overrides))})
    frequency = _by_code(rows)["BA1"]["frequency"]
    assert frequency["class"] == "fully_parsed"
    assert frequency["evidence_state"] == "evidence_missing"
    assert frequency["assessor_material_binding"] is None
    parser = frequency["parser"]
    assert parser["outcome"] == "fully_parsed"
    assert parser["resolution_status"] == "resolved" and parser["interpreter"] is None
    assert (parser["measure"], parser["comparator"], parser["threshold_exact"]) == (
        "af",
        ">",
        "1/100",
    )
    assert (
        parser["callset"],
        parser["allowed_releases"],
        parser["reference_genome"],
    ) == ("exome", ["2.1.1"], "GRCh37")
    assert parser["names_dataset_release"] is True and parser["names_callset"] is True
    assert parser["trailing_modification_type"] is False
    assessor = frequency["assessor"]
    assert (assessor["status"], assessor["reason"]) == (
        "needs_review",
        "required_frequency_missing_or_ambiguous",
    )
    assert (
        assessor["rule_resolution_status"] == "resolved"
        and assessor["scene_dependent"] is False
    )
    assert [(o["scene_class"], o["scene_count"]) for o in assessor["outcomes"]] == [
        ("all", 1)
    ]


def test_a_narrative_cutoff_can_only_disprove(tmp_path):
    overrides = {"BS1": [_strength("BS1", "Strong", CUTOFF_RULE, "Disease-specific")]}
    _, rows, _ = _run(tmp_path, [_entry()], {"GN900": ("1.0", "1", _rows(**overrides))})
    frequency = _by_code(rows)["BS1"]["frequency"]
    assert frequency["class"] == "exclusion_only"
    assert frequency["evidence_state"] == "evidence_missing"
    parser = frequency["parser"]
    assert parser["interpreter"] == "necessary_population_cutoff"
    assert parser["evaluation_scope"] == "exclusion_only"
    assert (parser["measure"], parser["comparator"], parser["threshold_exact"]) == (
        "faf95",
        ">=",
        "1/1000",
    )
    assert parser["population_cutoff_grammar"] is True
    assert parser["inherits_ba1"] is False and parser["requires_ad"] is False
    assert frequency["assessor"]["reason"] == "required_frequency_missing_or_ambiguous"


def test_wording_the_parser_cannot_read_is_unsupported_and_evidence_is_not_reached(
    tmp_path,
):
    text = "One or fewer alleles observed in population databases."
    overrides = {"PM2": [_strength("PM2", "Supporting", text, "Gene-specific")]}
    _, rows, _ = _run(tmp_path, [_entry()], {"GN900": ("1.0", "1", _rows(**overrides))})
    frequency = _by_code(rows)["PM2"]["frequency"]
    assert frequency["class"] == "unsupported"
    assert frequency["evidence_state"] == "not_reached"
    parser = frequency["parser"]
    assert parser["resolution_status"] == "unresolved" and parser["measure"] is None
    assert parser["names_dataset_release"] is False and parser["names_callset"] is False
    assert parser["trailing_modification_type"] is True
    assert frequency["assessor"]["status"] == "needs_review"
    assert frequency["assessor"]["reason"] == "rule_unresolved"


def test_a_frequency_criterion_without_one_strength_is_not_assessed(tmp_path):
    overrides = {
        "BS1": [
            _strength("BS1", "Strong", "Many probands."),
            _strength("BS1", "Supporting", "Few probands."),
        ]
    }
    _, rows, _ = _run(tmp_path, [_entry()], {"GN900": ("1.0", "1", _rows(**overrides))})
    by_code = _by_code(rows)
    multi = by_code["BS1"]
    assert multi["state"] == "available" and multi["multi_strength"] is True
    assert (
        multi["frequency"]["class"]
        == multi["frequency"]["parser"]["outcome"]
        == "multi_strength_unsupported"
    )
    assert multi["frequency"]["evidence_state"] == "not_reached"
    assert (
        multi["frequency"]["assessor"]["reason"] == "frequency_rule_strength_unverified"
    )
    absent = by_code["PM2"]
    assert absent["state"] == "not_applicable"
    assert absent["frequency"]["class"] == "not_applicable"
    assert (
        absent["frequency"]["assessor"]["reason"]
        == "frequency_rule_strength_unverified"
    )
    assert absent["frequency"]["evidence_state"] == "not_reached"


def test_scene_gates_are_evaluated_once_per_judgement():
    ad = "HP:0000006"
    scenes = [("GENE_A", ad), ("GENE_B", ad)]
    first = {"gene": "GENE_A", "inheritance_id": ad}
    assert AUDIT.scene_classes({}, [], ad) == [("unspecified", {}, 0)]
    assert AUDIT.scene_classes({}, scenes, ad) == [("all", first, 2)]
    gated = {
        "interpreter": "necessary_population_cutoff",
        "required_gene": "gene_a",
        "requires_ad": True,
    }
    assert AUDIT.scene_classes(gated, scenes, ad) == [
        ("gene=ok;ad=ok", first, 1),
        ("gene=mismatch;ad=ok", {"gene": "GENE_B", "inheritance_id": ad}, 1),
    ]
    with_recessive = scenes + [("GENE_C", "HP:0000007")]
    assert [c[2] for c in AUDIT.scene_classes(gated, with_recessive, ad)] == [1, 1, 1]


def test_a_gated_rule_reports_the_scenes_it_does_not_apply_to(tmp_path):
    # The cutoff grammar reads a gene symbol as letters, digits and hyphens.
    rule = CUTOFF_HEAD.replace("is ≥0.001", "is ≥0.001 for genea") + (
        " Set confidence to 0.95 (95%). The threshold is applicable when assessing "
        "variants in the context of autosomal dominant disease."
    )
    overrides = {"BS1": [_strength("BS1", "Strong", rule, "Gene-specific")]}
    entry = _entry(genes=("GENEA", "GENEB"))
    _, rows, _ = _run(tmp_path, [entry], {"GN900": ("1.0", "1", _rows(**overrides))})
    frequency = _by_code(rows)["BS1"]["frequency"]
    assert frequency["class"] == "exclusion_only"
    assert frequency["parser"]["required_gene"] == "genea"
    assert frequency["parser"]["requires_ad"] is True
    assessor = frequency["assessor"]
    assert assessor["scene_dependent"] is True
    assert [
        (o["scene_class"], o["gene"], o["reason"]) for o in assessor["outcomes"]
    ] == [
        ("gene=ok;ad=ok", "GENEA", "required_frequency_missing_or_ambiguous"),
        ("gene=mismatch;ad=ok", "GENEB", "population_rule_scene_mismatch"),
    ]
    assert (assessor["status"], assessor["reason"]) == (
        "needs_review",
        "required_frequency_missing_or_ambiguous",
    )
    assert frequency["evidence_state"] == "evidence_missing"


# --- summary, output and failure handling ------------------------------------


def _two_key_corpus():
    overrides = {
        "PVS1": [_strength("PVS1", "Very Strong", "Null variant.", "Disease-specific")],
        "PP5": None,
        "BA1": [_strength("BA1", "Stand Alone", SIMPLE_RULE)],
    }
    entries = [_entry(), _entry(spec_id="GN901", rule_set_id="2", modes=())]
    return entries, {"GN900": ("1.0", "1", _rows(**overrides))}


def test_summary_counts_every_row_once_and_is_stable_across_runs(tmp_path):
    entries, pages = _two_key_corpus()
    first = _run(tmp_path, entries, pages)
    second = _run(tmp_path, entries, pages)
    assert json.dumps(first[1]) == json.dumps(second[1])
    left = AUDIT.summarize({"data": entries}, *first)
    right = AUDIT.summarize({"data": entries}, *second)
    assert json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)
    assert left["keys"] == 2 and left["released_specifications"] == 2
    assert left["rows"] == 56 == sum(left["state_counts"].values())
    assert left["pages"] == {"readable": 1, "missing": 1, "unreadable": 0}
    assert left["state_counts"] == {
        "not_applicable": 25,
        "available": 2,
        "unresolved": 1,
        "unreadable": 0,
        "missing": 28,
    }
    assert left["available"]["basis_counts"]["specified"] == 1
    assert left["available"]["basis_counts"]["unlabelled"] == 1
    assert left["unresolved_by_criterion"] == {"PP5": 1}
    ba1 = left["frequency"]["BA1"]
    assert (
        ba1["class_counts"]["fully_parsed"] == 1 and ba1["class_counts"]["missing"] == 1
    )
    assert ba1["class_by_evidence_state"]["fully_parsed"] == {
        "evidence_missing": 1,
        "not_reached": 0,
    }
    assert ba1["keys_by_class"]["fully_parsed"] == ["GN900:1.0:1"]
    assert left["scene_binding"] == {"stated": 1, "mode_silent": 1, "unspecified": 0}
    assert left["frequency"]["PM2"]["unsupported_wording"]["total"] == 0
    assert left["audit_errors"] == [] and left["index"]["errors"] == []


def test_unsupported_wording_says_what_the_rule_names():
    def row(spec_id, names_dataset, names_callset, trailing, cutoff=False):
        parser = {
            "outcome": "unsupported",
            "names_dataset_release": names_dataset,
            "names_callset": names_callset,
            "trailing_modification_type": trailing,
            "population_cutoff_grammar": cutoff,
            "comparison_signs": 1,
        }
        return {
            "spec_id": spec_id,
            "version": "1.0",
            "rule_set_id": "1",
            "frequency": {"parser": parser},
        }

    code_rows = [
        row("GN900", True, True, True, cutoff=True),
        row("GN901", False, False, False),
        row("GN902", True, False, True),
        {"frequency": {"parser": {"outcome": "fully_parsed"}}},
        {"frequency": None},
    ]
    wording = AUDIT.unsupported_wording(code_rows)
    assert wording["total"] == 3
    assert wording["names_dataset_release_and_callset"] == 1
    assert wording["names_dataset_release"] == 2 and wording["names_callset"] == 1
    assert wording["names_neither"] == 1
    assert wording["narrative_cutoff_grammar"] == 1
    assert wording["with_trailing_modification_type"] == 2
    assert wording["without_comparison_sign"] == 0
    assert wording["keys_naming_dataset_and_callset"] == ["GN900:1.0:1"]
    assert AUDIT.unsupported_wording([])["total"] == 0


def test_registry_text_is_written_only_when_asked_for(tmp_path):
    overrides = {
        "PVS1": [
            _strength(
                "PVS1", "Very Strong", "Null variant in the gene.", "Disease-specific"
            )
        ]
    }
    pages = {"GN900": ("1.0", "1", _rows(**overrides))}
    entries = [_entry()]
    _, plain, errors = _run(tmp_path, entries, pages)
    _, with_text, _ = _run(tmp_path, entries, pages, include_text=True)
    assert "Null variant" not in json.dumps(plain)
    assert "Null variant" not in json.dumps(
        AUDIT.summarize({"data": entries}, [], plain, errors)
    )
    strength = _by_code(with_text)["PVS1"]["strengths"][0]
    assert strength["text"] == "Null variant in the gene."
    assert _by_code(with_text)["BP1"]["not_applicable_comment"] == "Not Applicable"
    assert "text" not in _by_code(plain)["PVS1"]["strengths"][0]


def test_a_key_the_audit_cannot_process_is_recorded_and_the_others_continue(tmp_path):
    def broken(*_arguments, **_keywords):
        raise RuntimeError("broken reader")

    readers = SimpleNamespace(**{**vars(_readers()), "build_criterion_rules": broken})
    entries = [_entry(), _entry(spec_id="GN901", rule_set_id="2")]
    pages = {"GN900": ("1.0", "1", _rows()), "GN901": ("1.0", "2", _rows())}
    index, pages_dir = _corpus(tmp_path, entries, pages)
    records, rows, errors = AUDIT.audit(index, pages_dir, readers)
    assert errors == []
    assert [record["spec_id"] for record in records] == ["GN900", "GN901"]
    assert {record["audit_error"] for record in records} == {
        "RuntimeError: broken reader"
    }
    assert {row["state"] for row in rows} == {"unreadable"}
    assert {row["reason"] for row in rows} == {"audit_exception"}
    summary = AUDIT.summarize(index, records, rows, errors)
    assert [error["key"] for error in summary["audit_errors"]] == [
        "GN900:1.0:1",
        "GN901:1.0:2",
    ]


def test_a_specification_filter_narrows_the_audit(tmp_path):
    entries, pages = _two_key_corpus()
    records, rows, _ = _run(tmp_path, entries, pages, specs={"GN900"})
    assert [record["spec_id"] for record in records] == ["GN900"]
    assert len(rows) == 28


def test_main_writes_the_outputs_and_fails_on_requested_states(tmp_path):
    entries, pages = _two_key_corpus()
    _corpus(tmp_path, entries, pages)
    out = tmp_path / "out"
    arguments = [
        "--index",
        str(tmp_path / "index.json"),
        "--pages-dir",
        str(tmp_path / "pages"),
        "--out",
        str(out),
        "--quiet",
    ]
    assert AUDIT.main(arguments) == 0
    assert sorted(path.name for path in out.iterdir()) == [
        "rows.jsonl",
        "rule_sets.jsonl",
        "run.json",
        "summary.json",
    ]
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert summary["keys"] == 2 and summary["rows"] == 56
    rows_bytes = (out / "rows.jsonl").read_bytes()
    assert summary["output"]["rows_sha256"] == AUDIT._sha256(rows_bytes)
    assert len(rows_bytes.splitlines()) == 56
    run = json.loads((out / "run.json").read_text(encoding="utf-8"))
    assert run["tooluniverse"]["package_root"].endswith("tooluniverse/__init__.py")
    assert run["flags"] == {"include_text": False, "spec": [], "fail_on": []}
    assert "recorded_utc" not in json.dumps(summary)
    assert AUDIT.main(arguments + ["--fail-on", "unreadable"]) == 0
    assert AUDIT.main(arguments + ["--fail-on", "missing", "unresolved"]) == 1


def test_render_states_the_counts():
    classes = AUDIT.FREQUENCY_CLASSES
    summary = {
        "keys": 2,
        "released_specifications": 2,
        "pages": {"readable": 1, "missing": 1, "unreadable": 0},
        "rows": 56,
        "state_counts": {
            "not_applicable": 27,
            "available": 1,
            "unresolved": 0,
            "unreadable": 0,
            "missing": 28,
        },
        "available": {
            "single_strength": 1,
            "multi_strength": 0,
            "basis_counts": {
                "specified": 1,
                "inherited": 0,
                "unlabelled": 0,
                "mixed": 0,
            },
        },
        "index": {"errors": []},
        "audit_errors": [],
        "frequency": {
            code: {
                "class_counts": {name: 0 for name in classes},
                "class_by_evidence_state": {
                    name: {"evidence_missing": 0, "not_reached": 0} for name in classes
                },
                "unsupported_wording": {
                    "total": 0,
                    "narrative_cutoff_grammar": 0,
                    "names_dataset_release_and_callset": 0,
                    "names_neither": 0,
                    "with_trailing_modification_type": 0,
                    "without_comparison_sign": 0,
                },
            }
            for code in AUDIT.FREQUENCY_CRITERIA
        },
    }
    for code in AUDIT.FREQUENCY_CRITERIA:
        block = summary["frequency"][code]
        block["class_counts"]["missing"] = 1
        block["class_by_evidence_state"]["missing"]["not_reached"] = 1
    text = AUDIT.render(summary)
    assert (
        "Released: 2 rule sets over 2 specification versions; pages readable 1, missing 1, unreadable 0"
        in text
    )
    assert (
        "not_applicable 27 | available 1 | unresolved 0 | unreadable 0 | missing 28"
        in text
    )
    assert (
        "single strength 1, multi strength 0; basis specified 1, inherited 0, unlabelled 0, mixed 0"
        in text
    )
    assert "BA1: missing 1 [not_reached 1]" in text
    assert "unsupported:" not in text  # no wording line when nothing is unsupported
