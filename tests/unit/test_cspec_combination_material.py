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
