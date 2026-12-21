"""Synthetic RYR2 preflight through public tools, without injecting receipts."""

import pytest
import test_gnomad_range as ranges
from helpers.acmg_sources import isolated_receipts as isolated_receipts
from helpers.gnomad_all_sites_fixture import fixture_lines
from helpers.lookup_health import healthy_catalog as healthy_catalog
from test_acmg_calculate_classification import args, build_evidence
from test_acmg_dsh3_workflow import _met, _run
from test_gnomad_allele_number import NOT_FOUND, _Response

from tooluniverse.gnomad_tool import gnomADGetVariantPopulations

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("isolated_receipts")]
catalog = ranges.catalog
VARIANT = "1-237773547-T-C"


@pytest.fixture(autouse=True)
def _ryr2_catalog(monkeypatch):
    def lines(callset):
        rows = fixture_lines(callset)
        if callset == "exome":
            rows = [rows[0], "chr1:237773547\t1440012\tfalse\tfalse\tfalse\tfalse"]
        return rows

    monkeypatch.setattr(ranges, "fixture_lines", lines)


@pytest.mark.parametrize("method", ["indexed_range", "bgzf_bisection"])
def test_ryr2_pm2_requires_both_public_receipts_in_one_callset(
    catalog, monkeypatch, tmp_path, method
):
    """Only the matching verified miss and positive exome site AN pass preflight."""
    if method == "bgzf_bisection":
        monkeypatch.setenv(
            "TOOLUNIVERSE_GNOMAD_RANGE_INDEX_DIR", str(tmp_path / "missing")
        )
    populations = gnomADGetVariantPopulations(
        {"name": "gnomad_get_variant_populations"}
    )

    def miss(url, *, json, **kwargs):
        assert json["variables"]["variantId"] == VARIANT
        return _Response(NOT_FOUND)

    for tool in (populations, catalog):
        monkeypatch.setattr(tool.session, "post", miss)

    def lookup(callset):
        result = populations.run(
            {
                "variant_id": VARIANT,
                "callset": callset,
                "include_frequency_evidence": True,
            }
        )
        assert result["lookup_status"] == "not_found" and result["self_test"]["passed"]
        (receipt,) = result["frequency_evidence"]
        assert receipt["callset"] == callset and receipt["lookup_status"] == "not_found"
        assert receipt["ac"] is receipt["an"] is receipt["af"] is None
        return receipt["observation_id"]

    exome = lookup("exome")
    data = catalog.run({"variant_id": VARIANT, "callsets": ["exome"]})["data"]
    (entry,) = data["callsets"]
    assert data["variant_lookup"]["self_test"]["passed"]
    assert entry["source"]["method"] == method
    assert entry["status"] == "covered_no_alternate" and entry["an"] == 1440012
    site = entry["observation_id"]

    # Bind only the synthetic CSpec scene before adding the public frequency IDs.
    request = args(
        build_evidence(),
        variant_context={
            "variant": VARIANT,
            "genomic_id": VARIANT,
            "reference_genome": "GRCh38",
            "gene": "RYR2",
            "disease": "MONDO:0000001",
            "inheritance_mode": "HP:0000006",
        },
    )
    _met(request, "PM2", "Supporting")
    pm2 = next(row for row in request["evidence"] if row["criterion"] == "PM2")

    def preflight(*ids):
        pm2["frequency_observation_ids"] = list(ids)
        data = _run("acmg_validate_evidence", request=request)["data"]
        assert not data["errors"] and data["classification"] is None
        return [
            r for r in data["review_reasons"] if "PM2" in r.get("affected_criteria", [])
        ]

    assert not preflight(exome, site)
    assert preflight(exome)
    assert preflight(exome, "gnomad_" + "0" * 64)
    assert preflight(site)
    assert preflight(lookup("genome"), site)
