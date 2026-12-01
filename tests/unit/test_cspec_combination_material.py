"""Official-page combination chapters drive executable CSpec rules."""

import html
from pathlib import Path

import pytest

from tooluniverse.cspec_combination import (
    build_combination_material,
    verified_combination_rows,
)

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "cspec"


def _page(spec_id):
    return (FIXTURES / f"{spec_id}_page_fragment.txt").read_text()


@pytest.mark.parametrize(
    "spec_id,version,rule_set_id",
    [("GN094", "1.3", "1532496151"), ("GN003", "3.2", "135640513")],
)
def test_captured_official_chapter_supplies_actual_rows(spec_id, version, rule_set_id):
    page = _page(spec_id)
    assert "cspec_combination_v1" not in page

    material, error = build_combination_material(
        spec_id,
        version,
        rule_set_id,
        f"https://cspec.clinicalgenome.org/cspec/ui/svi/doc/{spec_id}?version={version}",
        page,
    )

    assert error is None
    assert material["method"] == "cspec_combination_v1"
    assert material["spec_id"] == spec_id
    assert material["version"] == version
    assert material["rule_set_id"] == rule_set_id
    assert len(material["rows"]) == 20
    assert material["rows"][0]["text"].startswith("1 Very Strong (")
    assert material["rows"][0]["source_location"].endswith("#combination-rules/row-1")
    assert material["rows"][-1]["source_location"].endswith("#combination-rules/row-20")


def test_missing_combination_chapter_is_not_executable():
    page = _page("GN094").replace("Rules for Combining Criteria\n", "")

    material, error = build_combination_material(
        "GN094", "1.3", "1532496151", "https://cspec.example/GN094?version=1.3", page
    )

    assert material is None
    assert "combining" in error.casefold()


def test_official_page_version_must_match_exactly():
    material, error = build_combination_material(
        "GN094",
        "1.2",
        "1532496151",
        "https://cspec.example/GN094?version=1.2",
        _page("GN094"),
    )

    assert material is None
    assert "version" in error


def test_link_without_official_material_is_not_executable():
    material, error = build_combination_material(
        "GN094",
        "1.3",
        "1532496151",
        "https://cspec.example/GN094?version=1.3",
        "",
    )

    assert material is None
    assert "material" in error


def test_unparseable_combination_row_is_not_executable():
    page = _page("GN094").replace(
        "≥ 2 Strong (PVS1_Strong, PS1, PS2, PS4, PM3_Strong, PM5_Strong, PM6_Strong, PP1_Strong)",
        "this captured row is not machine readable",
    )

    material, error = build_combination_material(
        "GN094", "1.3", "1532496151", "https://cspec.example/GN094?version=1.3", page
    )

    assert material is None
    assert "row" in error


@pytest.mark.parametrize(
    "spec_id,version,rule_set_id",
    [("GN094", "1.3", "1532496151"), ("GN003", "3.2", "135640513")],
)
def test_original_http_html_uses_exact_dom_panel_and_rule_containers(
    spec_id, version, rule_set_id
):
    page = (FIXTURES / f"{spec_id}-{version}.html").read_text()
    page_url = (
        f"https://cspec.clinicalgenome.org/cspec/ui/svi/doc/{spec_id}?version={version}"
    )

    material, error = build_combination_material(
        spec_id, version, rule_set_id, page_url, page
    )

    assert error is None
    assert len(material["rows"]) == 20
    assert material["rows"][0]["source_location"].endswith(
        f"rules-combinations-panel-{rule_set_id}/Rule1"
    )
    snapshot = {
        "response": {
            "spec_id": spec_id,
            "version": version,
            "rule_set_id": rule_set_id,
        },
        "public_material": {
            "official_page": {"url": page_url, "text": page},
            "combination": material,
        },
    }
    rows, error = verified_combination_rows(snapshot)
    assert error is None
    assert rows == material["rows"]


def test_version_token_must_equal_instead_of_matching_a_prefix():
    page = _page("GN094").replace("Version : 1.3 ", "Version : 1.3.1 ")

    material, error = build_combination_material(
        "GN094",
        "1.3",
        "1532496151",
        "https://cspec.example/GN094?version=1.3",
        page,
    )

    assert material is None
    assert "version" in error


def test_html_reverification_reextracts_the_same_visible_rows():
    page = _page("GN094")
    page_url = "https://cspec.example/GN094?version=1.3"
    html_page = "\n".join(
        f"<div>{html.escape(line)}</div>" for line in page.splitlines()
    )
    material, error = build_combination_material(
        "GN094", "1.3", "1532496151", page_url, html_page
    )
    assert error is None
    snapshot = {
        "response": {
            "spec_id": "GN094",
            "version": "1.3",
            "rule_set_id": "1532496151",
        },
        "public_material": {
            "official_page": {"url": page_url, "text": html_page},
            "combination": material,
        },
    }

    rows, error = verified_combination_rows(snapshot)

    assert error is None
    assert rows == material["rows"]
    assert [row["classification"] for row in rows].count("Likely Benign") == 4


def test_reverification_rejects_a_changed_classification_or_row_list():
    page_url = "https://cspec.example/GN094?version=1.3"
    material, error = build_combination_material(
        "GN094", "1.3", "1532496151", page_url, _page("GN094")
    )
    assert error is None
    material["rows"][-1]["classification"] = "Benign"
    snapshot = {
        "response": {
            "spec_id": "GN094",
            "version": "1.3",
            "rule_set_id": "1532496151",
        },
        "public_material": {
            "official_page": {"url": page_url, "text": _page("GN094")},
            "combination": material,
        },
    }

    rows, error = verified_combination_rows(snapshot)

    assert rows is None
    assert "extract" in error or "row" in error


# --------------------------------------------------------------------------- #
# P0 (2026-12-01): cross-criterion rules are read from each criterion's own
# versioned text on the rule-set page. Nothing is keyed on a specification or
# gene name: the same grammar under any identity is handled the same way, and
# conditional prose the runtime cannot execute is reported, never guessed.
# --------------------------------------------------------------------------- #
from tooluniverse.cspec_combination import (  # noqa: E402
    build_criterion_rules,
)

GN003_URL = "https://cspec.genome.network/cspec/ui/svi/doc/GN003?version=3.2"
GN094_URL = "https://cspec.genome.network/cspec/ui/svi/doc/GN094?version=1.3"


def _raw(spec_id, version):
    return (FIXTURES / f"{spec_id}-{version}.html").read_text(encoding="utf-8")


def _key(rule):
    return (rule["type"], rule["criterion"], rule["other"], rule.get("strength"))


def test_gn003_rules_come_from_the_versioned_criterion_text():
    material = build_criterion_rules(
        _raw("GN003", "3.2"), "GN003", "3.2", "135640513", GN003_URL
    )

    assert material["coverage"] == "criterion_dom"
    assert sorted(map(_key, material["rules"])) == [
        ("conditional_exclusion", "PS4", "BS1", None),
        ("mutual_exclusion", "PS4", "PP4", None),
        ("strength_override", "BS2", "BS1", "Supporting"),
    ]
    for rule in material["rules"]:
        assert rule["spec_id"] == "GN003"
        assert rule["version"] == "3.2"
        assert rule["rule_set_id"] == "135640513"
        assert rule["source_location"].startswith(f"{GN003_URL}#ruleSet-135640513-")
        assert rule["official_text"]
    by_key = {_key(rule): rule for rule in material["rules"]}
    # Quoted verbatim, punctuation included.
    assert by_key[("mutual_exclusion", "PS4", "PP4", None)]["official_text"] == (
        "However, this criterion may not be applied in combination with PP4."
    )
    override = by_key[("strength_override", "BS2", "BS1", "Supporting")]
    assert override["official_text"].startswith(
        "If BS1 is also applied, this criteria will be applied at the "
        "supporting evidence level"
    )
    assert override["source_location"].endswith("#ruleSet-135640513-BS2")
    assert material["visible_strengths"]["BS2"] == ["Strong", "Supporting"]


def test_gn094_carries_a_conditional_exclusion_and_an_unparsed_one():
    material = build_criterion_rules(
        _raw("GN094", "1.3"), "GN094", "1.3", "1532496151", GN094_URL
    )

    assert ("conditional_exclusion", "PM1", "PM5", "Strong") in set(
        map(_key, material["rules"])
    )
    # "only PS4 OR PM3 can be applied to a single case" has no supported
    # grammar: it is reported with its text and the code it regulates, so the
    # executor can pause when that code is met, instead of being guessed.
    per_case = [
        note for note in material["unparsed"] if "PS4 OR PM3" in note["official_text"]
    ]
    assert per_case and per_case[0]["criterion"] == "PS4"
    assert per_case[0]["referenced"] == ["PM3"]
    assert per_case[0]["source_location"].endswith("#ruleSet-1532496151-PS4")


def test_rule_reading_is_bound_to_identity_not_to_a_specification_name():
    # The same bytes under another identity yield the same rules: nothing in
    # the reader knows GN003, PTEN or any other name.
    page = (
        _raw("GN003", "3.2")
        .replace("GN003", "GN777")
        .replace("135640513", "777000")
        .replace('<span class="value">3.2</span>', '<span class="value">9.9</span>')
    )
    url = "https://cspec.genome.network/cspec/ui/svi/doc/GN777?version=9.9"

    material = build_criterion_rules(page, "GN777", "9.9", "777000", url)

    assert sorted(map(_key, material["rules"])) == [
        ("conditional_exclusion", "PS4", "BS1", None),
        ("mutual_exclusion", "PS4", "PP4", None),
        ("strength_override", "BS2", "BS1", "Supporting"),
    ]
    assert all(
        rule["source_location"].startswith(f"{url}#ruleSet-777000-")
        for rule in material["rules"]
    )
    assert all(rule["version"] == "9.9" for rule in material["rules"])


def test_a_text_rendering_cannot_supply_criterion_rules():
    material = build_criterion_rules(
        _page("GN003"), "GN003", "3.2", "135640513", GN003_URL
    )

    assert material["coverage"] == "unavailable"
    assert material["rules"] == []
    assert material["unparsed"] == []
    assert material["visible_strengths"] == {}


def test_combination_material_carries_the_rule_material_with_it():
    material, error = build_combination_material(
        "GN003", "3.2", "135640513", GN003_URL, _raw("GN003", "3.2")
    )

    assert error is None
    assert material["criterion_rules"]["rules"]
    assert material["criterion_rules"]["version"] == 1


@pytest.mark.parametrize(
    "sentence, expected",
    [
        (
            "However, this criterion may not be applied in combination with PP4.",
            ("mutual_exclusion", "PP4", None),
        ),
        (
            "This criterion may not be applied if BS1 applies.",
            ("conditional_exclusion", "BS1", None),
        ),
        (
            "If BS1 is also applied, this criteria will be applied at the "
            "supporting evidence level to avoid overcounting.",
            ("strength_override", "BS1", "Supporting"),
        ),
        (
            "PM1 may not be applied if PM5_Strong is applied to avoid overweighting.",
            ("conditional_exclusion", "PM5", "Strong"),
        ),
    ],
)
def test_supported_grammar(sentence, expected):
    from tooluniverse.cspec_rules import _sentence_rules

    rules, _rest = _sentence_rules("PS4", sentence, "GNX", "1.0", "rs", "https://x")
    assert len(rules) == 1
    rule = rules[0]
    assert (rule["type"], rule["other"], rule.get("strength")) == expected


@pytest.mark.parametrize(
    "sentence",
    [
        "This criterion is unlikely to be used for a condition as rare as PHTS.",
        "Two or more occurrences of PS2 OR two or more occurrences of PM6 AND "
        "one occurrence of PS2.",
        "PM6_Strong: Two occurrences of PM6.",
        "BS2_Supporting: meets criteria for BS2 but BS1 is also applied.",
    ],
)
def test_tier_definitions_and_plain_prose_are_not_rules(sentence):
    # Counting rules and a criterion's own tier definitions are the caller's
    # evaluation, not cross-criterion regulation the executor must run.
    from tooluniverse.cspec_rules import _sentence_rules

    rules, _rest = _sentence_rules("PS2", sentence, "GNX", "1.0", "rs", "https://x")
    assert rules == []
