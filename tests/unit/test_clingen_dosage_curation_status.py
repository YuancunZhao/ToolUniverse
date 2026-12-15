"""Offline unit tests for ClinGen_search_dosage_sensitivity P0-3 hardening.

Covers:
- Dosage CSV header validation (refusing empty/HTML/malformed CSVs)
- Explicit `curation_status`: has_entry / no_entry / gene_not_found / unknown
- HGNC approved gene identity verification on misses, distinguishing:
  - approved symbol with no ClinGen dosage entry (`no_entry`)
  - retired/withdrawn symbol (`gene_not_found`)
  - previous symbol (`prev_symbol`, `gene_not_found`)
  - alias symbol (`alias_symbol`, `gene_not_found`)
  - unrecognized symbol (`gene_not_found`)
  - HGNC service error (`unknown`)
- Never inferring loss-of-function (LoF) mechanism from absence of a curation
"""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from tooluniverse.clingen_tool import ClinGenTool

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]

DOSAGE_CSV = (
    '"CLINGEN DOSAGE SENSITIVITY CURATIONS","","","","",""\n'
    '"FILE CREATED: 2026-12-14","","","","",""\n'
    '"GENE SYMBOL","HGNC ID","HAPLOINSUFFICIENCY","TRIPLOSENSITIVITY","ONLINE REPORT","DATE"\n'
    '"MECP2","HGNC:6990","3","3","https://search.clinicalgenome.org/kb/gene-dosage/HGNC:6990","2024-01-01"\n'
    '"OTC","HGNC:8512","3","0","https://search.clinicalgenome.org/kb/gene-dosage/HGNC:8512","2024-01-01"\n'
)


def _tool():
    return ClinGenTool(
        {
            "name": "ClinGen_search_dosage_sensitivity",
            "fields": {"operation": "search_dosage_sensitivity", "timeout": 30},
        }
    )


def _csv_response(text: str = DOSAGE_CSV):
    resp = MagicMock()
    resp.text = text
    resp.raise_for_status = MagicMock()
    return resp


def _hgnc_response(docs):
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {"response": {"numFound": len(docs), "docs": docs}}
    return resp


def test_curated_gene_returns_has_entry_without_hgnc_call():
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return _csv_response()

    with patch("tooluniverse.clingen_tool.requests.get", side_effect=fake_get):
        result = _tool().run({"gene": "MECP2"})

    assert result["status"] == "success"
    assert result["curation_status"] == "has_entry"
    assert result["total"] == 1
    assert result["gene_searched"] == "MECP2"
    assert result["source"] == "ClinGen Dosage Sensitivity"
    assert result["data"][0]["HAPLOINSUFFICIENCY"] == "3"
    assert result["data"][0]["TRIPLOSENSITIVITY"] == "3"
    assert len(calls) == 1
    assert "gene-dosage/download" in calls[0]


def test_hgnc_approved_miss_returns_no_entry_and_never_infers_lof():
    def fake_get(url, **kwargs):
        if "gene-dosage/download" in url:
            return _csv_response()
        if "/fetch/symbol/ATP1A3" in url:
            return _hgnc_response(
                [{"symbol": "ATP1A3", "hgnc_id": "HGNC:801", "status": "Approved"}]
            )
        raise AssertionError(f"Unexpected URL: {url}")

    with patch("tooluniverse.clingen_tool.requests.get", side_effect=fake_get):
        result = _tool().run({"gene": "ATP1A3"})

    assert result["status"] == "success"
    assert result["data"] == []
    assert result["total"] == 0
    assert result["gene_searched"] == "ATP1A3"
    assert result["curation_status"] == "no_entry"
    assert result["hgnc_verification"] == {
        "status": "approved",
        "approved_symbol": "ATP1A3",
        "hgnc_id": "HGNC:801",
        "hgnc_status": "Approved",
    }
    assert "never infer LoF" in result["note"]


def test_hgnc_retired_symbol_returns_gene_not_found():
    def fake_get(url, **kwargs):
        if "gene-dosage/download" in url:
            return _csv_response()
        if "/fetch/symbol/OLDGENE" in url:
            return _hgnc_response(
                [
                    {
                        "symbol": "OLDGENE",
                        "hgnc_id": "HGNC:99999",
                        "status": "Symbol Withdrawn",
                    }
                ]
            )
        raise AssertionError(f"Unexpected URL: {url}")

    with patch("tooluniverse.clingen_tool.requests.get", side_effect=fake_get):
        result = _tool().run({"gene": "OLDGENE"})

    assert result["status"] == "success"
    assert result["curation_status"] == "gene_not_found"
    assert result["hgnc_verification"]["status"] == "retired"
    assert result["hgnc_verification"]["hgnc_status"] == "Symbol Withdrawn"
    assert "never infer LoF" in result["note"]


def test_hgnc_previous_symbol_returns_gene_not_found_with_approved_suggestion():
    def fake_get(url, **kwargs):
        if "gene-dosage/download" in url:
            return _csv_response()
        if "/fetch/symbol/MLL2" in url:
            return _hgnc_response([])
        if "/fetch/prev_symbol/MLL2" in url:
            return _hgnc_response(
                [{"symbol": "KMT2D", "hgnc_id": "HGNC:7133", "status": "Approved"}]
            )
        raise AssertionError(f"Unexpected URL: {url}")

    with patch("tooluniverse.clingen_tool.requests.get", side_effect=fake_get):
        result = _tool().run({"gene": "MLL2"})

    assert result["status"] == "success"
    assert result["curation_status"] == "gene_not_found"
    assert result["hgnc_verification"]["status"] == "previous_symbol"
    assert result["hgnc_verification"]["approved_symbols"] == ["KMT2D"]
    assert "KMT2D" in result["note"]
    assert "never infer LoF" in result["note"]


def test_hgnc_alias_symbol_returns_gene_not_found_with_approved_suggestion():
    def fake_get(url, **kwargs):
        if "gene-dosage/download" in url:
            return _csv_response()
        if "/fetch/symbol/P65" in url:
            return _hgnc_response([])
        if "/fetch/prev_symbol/P65" in url:
            return _hgnc_response([])
        if "/fetch/alias_symbol/P65" in url:
            return _hgnc_response(
                [{"symbol": "RELA", "hgnc_id": "HGNC:9955", "status": "Approved"}]
            )
        raise AssertionError(f"Unexpected URL: {url}")

    with patch("tooluniverse.clingen_tool.requests.get", side_effect=fake_get):
        result = _tool().run({"gene": "P65"})

    assert result["status"] == "success"
    assert result["curation_status"] == "gene_not_found"
    assert result["hgnc_verification"]["status"] == "alias_symbol"
    assert result["hgnc_verification"]["approved_symbols"] == ["RELA"]
    assert "RELA" in result["note"]
    assert "never infer LoF" in result["note"]


def test_hgnc_unrecognized_symbol_returns_gene_not_found():
    def fake_get(url, **kwargs):
        if "gene-dosage/download" in url:
            return _csv_response()
        return _hgnc_response([])

    with patch("tooluniverse.clingen_tool.requests.get", side_effect=fake_get):
        result = _tool().run({"gene": "FAKEGENE999"})

    assert result["status"] == "success"
    assert result["curation_status"] == "gene_not_found"
    assert result["hgnc_verification"]["status"] == "not_found"
    assert "never infer LoF" in result["note"]


def test_hgnc_service_error_returns_unknown_not_gene_not_found():
    def fake_get(url, **kwargs):
        if "gene-dosage/download" in url:
            return _csv_response()
        raise requests.exceptions.ConnectionError("HGNC unreachable")

    with patch("tooluniverse.clingen_tool.requests.get", side_effect=fake_get):
        result = _tool().run({"gene": "ATP1A3"})

    assert result["status"] == "success"
    assert result["data"] == []
    assert result["total"] == 0
    assert result["curation_status"] == "unknown"
    assert result["hgnc_verification"]["status"] == "service_error"
    assert "ConnectionError" in result["hgnc_verification"]["error"]
    assert "never infer LoF" in result["note"]


@pytest.mark.parametrize(
    "bad_csv",
    [
        "",
        "<html><body>502 Bad Gateway</body></html>",
        '"GENE SYMBOL","HGNC ID","DISEASE LABEL"\n"MECP2","HGNC:6990","Rett"\n',
    ],
    ids=["empty", "html-error-page", "missing-dosage-columns"],
)
def test_invalid_dosage_csv_header_returns_error(bad_csv):
    with patch(
        "tooluniverse.clingen_tool.requests.get", return_value=_csv_response(bad_csv)
    ):
        result = _tool().run({"gene": "MECP2"})

    assert result["status"] == "error"
    assert result["curation_status"] == "unknown"
    assert "header" in result["error"].lower() or "empty" in result["error"].lower()


def test_dosage_http_error_returns_curation_status_unknown():
    resp = MagicMock()
    resp.status_code = 503
    resp.text = "Service Unavailable"
    resp.headers = {}
    resp.raise_for_status.side_effect = requests.exceptions.HTTPError(response=resp)

    with patch("tooluniverse.clingen_tool.requests.get", return_value=resp):
        result = _tool().run({"gene": "MECP2"})

    assert result["status"] == "error"
    assert result["curation_status"] == "unknown"
    assert "503" in result["error"]


def test_dosage_timeout_returns_curation_status_unknown():
    with patch(
        "tooluniverse.clingen_tool.requests.get",
        side_effect=requests.exceptions.Timeout("timed out"),
    ):
        result = _tool().run({"gene": "MECP2"})

    assert result["status"] == "error"
    assert result["curation_status"] == "unknown"


def test_gene_region_header_variant_is_accepted():
    region_csv = (
        '"CLINGEN DOSAGE SENSITIVITY CURATIONS","","","","",""\n'
        '"GENE/REGION","HGNC ID","HAPLOINSUFFICIENCY","TRIPLOSENSITIVITY","ONLINE REPORT","DATE"\n'
        '"MECP2","HGNC:6990","3","3","url","2024-01-01"\n'
    )
    with patch(
        "tooluniverse.clingen_tool.requests.get", return_value=_csv_response(region_csv)
    ):
        result = _tool().run({"gene": "MECP2"})

    assert result["status"] == "success"
    assert result["curation_status"] == "has_entry"
    assert result["total"] == 1


def test_clingen_tools_json_documents_curation_status():
    entries = json.loads(
        (REPO / "src" / "tooluniverse" / "data" / "clingen_tools.json").read_text(
            encoding="utf-8"
        )
    )
    entry = next(e for e in entries if e["name"] == "ClinGen_search_dosage_sensitivity")
    desc = entry["description"]
    for token in (
        "curation_status",
        "has_entry",
        "no_entry",
        "gene_not_found",
        "unknown",
    ):
        assert token in desc
