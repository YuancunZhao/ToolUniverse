"""Offline tests for the gnomAD online acceptance driver."""

import json
import os
from pathlib import Path

import pytest

from helpers.gnomad_all_sites_fixture import fixture_lines, write_bgzf
from scripts import verify_gnomad_online as verify
from tooluniverse.gnomad_allele_number import gnomADGetSiteAlleleNumber

pytestmark = pytest.mark.unit


def test_reference_extraction_and_replay(tmp_path, monkeypatch, capsys):
    """Distinguish absent, zero and positive AN over split rows and replay offline."""
    path = tmp_path / "exome.bgz"
    write_bgzf(fixture_lines("exome"), path, block_bytes=13)
    monkeypatch.setattr(verify, "_CHUNK", 41)
    assert verify.main(["--reference-only", "--exome", str(path)]) == 0
    output = capsys.readouterr().out
    refs = tmp_path / "refs.jsonl"
    refs.write_text(output)
    expected = {
        r["locus"]: r["reference_an"] for r in map(json.loads, output.splitlines())
    }
    assert expected == {
        "chr1:1": None,
        "chr1:11719": 0,
        "chr1:55039909": 1413216,
        "chr1:237773547": None,
        "chrX:10001": 0,
    }

    def fake_run(self, request):
        assert "TOOLUNIVERSE_GNOMAD_ALL_SITES_DIR" not in os.environ
        assert not list(
            Path(os.environ["TOOLUNIVERSE_GNOMAD_RANGE_INDEX_DIR"]).iterdir()
        )
        assert request["callsets"] == ["exome"]
        assert request["include_observation"] is False
        locus = f"{request['chrom']}:{request['pos']}"
        an = expected[locus]
        status = (
            "no_row"
            if an is None
            else "zero_denominator"
            if not an
            else "verified_positive_an"
        )
        return {
            "status": "success",
            "data": {
                "request": {"normalized_position": locus},
                "callsets": [{"callset": "exome", "an": an, "status": status}],
                "source": {"requests": 1, "attempts": {"exome": {"path": "C"}}},
            },
        }

    monkeypatch.setattr(gnomADGetSiteAlleleNumber, "run", fake_run)
    monkeypatch.setenv("TOOLUNIVERSE_GNOMAD_ALL_SITES_DIR", "keep")
    args = ["--reference-jsonl", str(refs), "--repeat", "2", "--bisection"]
    assert verify.main(args) == 0
    assert os.environ["TOOLUNIVERSE_GNOMAD_ALL_SITES_DIR"] == "keep"
    rows = list(map(json.loads, capsys.readouterr().out.splitlines()))
    assert len(rows) == 2 * len(expected)
    assert all(
        row["ok"]
        and row["source"] == {"requests": 1, "attempts": {"exome": {"path": "C"}}}
        for row in rows
    )
    expected["chr1:11719"] = None
    assert verify.main(args) == 1


def test_unavailable_is_not_a_missing_row(monkeypatch, capsys):
    """Transport failure fails the self-check even for a no-row control."""

    def broken(self, request):
        raise TimeoutError("timed out")

    monkeypatch.setattr(gnomADGetSiteAlleleNumber, "run", broken)
    assert verify.main(["--locus", "chr1:1"]) == 1
    rows = list(map(json.loads, capsys.readouterr().out.splitlines()))
    assert [r["callset"] for r in rows] == ["exome", "genome"]
    assert all(not r["ok"] and r["reason"] == "timed out" for r in rows)


def test_genome_chunk_boundaries(tmp_path, monkeypatch):
    """Exact matches at either chunk edge must not pick up a prefix neighbor."""
    path = tmp_path / "genome.bgz"
    write_bgzf(["locus\tAN", "chr1:11\t5", "chr1:121\t0", "chrX:1\t8"], path)
    monkeypatch.setattr(verify, "_CHUNK", len(b"chr1:11\t5\n"))
    assert verify._scan(
        path, "genome", ["chrX:1", "chr1:1", "chr1:11", "chr1:121"]
    ) == {
        "chr1:1": None,
        "chr1:11": 5,
        "chr1:121": 0,
        "chrX:1": 8,
    }
    with pytest.raises(ValueError, match="unexpected exome header"):
        verify._scan(path, "exome", ["chr1:11"])
