"""GN019 point-material identity and DOM boundary regressions."""

from copy import copy
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from tooluniverse.cspec_points import build_gn019_point_material

pytestmark = pytest.mark.unit

PAGE = (
    Path(__file__).resolve().parents[1] / "fixtures" / "cspec" / "GN019-2.1.html"
).read_text()
URL = "https://cspec.genome.network/cspec/ui/svi/doc/GN019?version=2.1"


def test_official_point_panel_binds_ranges_and_visible_strengths():
    material, error = build_gn019_point_material("GN019", "2.1", "635003681", URL, PAGE)

    assert error is None
    assert material["method"] == "gn019_point_v1"
    assert material["point_ranges"]["Pathogenic"]["minimum"] == 10
    assert material["point_ranges"]["Benign"]["maximum"] == -7
    assert "VeryStrong" not in material["point_values"]["PS3"]
    assert "VeryStrong" not in material["point_values"]["PS4"]
    assert "Strong" not in material["point_values"]["PM4"]
    assert material["point_values"]["PS3"]["Strong"] == 4
    assert material["point_values"]["PM4"]["Moderate"] == 2


@pytest.mark.parametrize(
    "version,rule_set_id,url,page,expected",
    [
        (
            "2.99",
            "635003681",
            URL.replace("2.1", "2.99"),
            PAGE.replace("Version 2.1", "Version 2.99").replace(
                '<span class="value">2.1</span>',
                '<span class="value">2.99</span>',
            ),
            "pinned",
        ),
        ("2.1", "9", URL, PAGE, "pinned"),
        (
            "2.1",
            "635003681",
            "https://cspec.example/GN019?version=2.1",
            PAGE,
            "official ClinGen host",
        ),
        (
            "2.1",
            "635003681",
            URL,
            PAGE.replace(
                '<span class="value single">10</span>',
                '<span class="value single">11</span>',
            ),
            "baseline",
        ),
        (
            "2.1",
            "635003681",
            URL,
            PAGE.replace(
                '<span class="value min">-1</span>', '<span class="value min">6</span>'
            ),
            "baseline",
        ),
    ],
)
def test_builder_rejects_wrong_identity_host_and_malformed_ranges(
    version, rule_set_id, url, page, expected
):
    material, error = build_gn019_point_material(
        "GN019", version, rule_set_id, url, page
    )

    assert material is None
    assert expected in error


@pytest.mark.parametrize(
    "node_type",
    ["criterion", "criterion details", "strength", "point value", "range value"],
)
def test_gn019_builder_rejects_duplicate_visible_rule_nodes(node_type):
    """Ambiguous markup must never become executable point material."""
    soup = BeautifulSoup(PAGE, "html.parser")
    parent = soup.select_one('tr.criteria-code.parent[data-cspec-cc-label="PM4"]')
    child = parent.find_next_sibling("tr")
    strength = child.select_one('.strength-spec[data-cspec-strength="Moderate"]')
    point = strength.select_one(".default-point-value .value")

    if node_type == "criterion":
        duplicate_child = copy(child)
        duplicate_child["class"].remove("child")
        child.insert_after(copy(parent), duplicate_child)
    elif node_type == "criterion details":
        child.insert_after(copy(child))
    elif node_type == "strength":
        duplicate = copy(strength)
        duplicate.select_one(".default-point-value .value").string = "8"
        strength.insert_after(duplicate)
    elif node_type == "point value":
        duplicate = copy(point)
        duplicate.string = "8"
        point.insert_after(duplicate)
    else:
        threshold = soup.select_one(
            'tr[data-cspec-inference="Pathogenic"] .value.single'
        )
        duplicate = copy(threshold)
        duplicate.string = "11"
        threshold.insert_after(duplicate)

    material, error = build_gn019_point_material(
        "GN019", "2.1", "635003681", URL, str(soup)
    )

    assert material is None
    assert error and "duplicate" in error
