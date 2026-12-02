"""Tests for EuropePMC_get_full_text (EuropePMCStructuredFullTextTool)."""

import pytest
from tooluniverse import ToolUniverse


@pytest.fixture(scope="module")
def tu():
    t = ToolUniverse()
    t.load_tools()
    return t


def _run(tu, **kwargs):
    return tu.run_one_function({"name": "EuropePMC_get_full_text", "arguments": kwargs})


def _skip_unless_article_arrived(result):
    """A live check of rows, manifest or download proves nothing until the host
    has delivered the article.

    `run` answers `status: error` with a `retrieval_trace` and no `metadata` when
    no source delivered readable JATS: a timeout, an HTML page, unparsable XML
    or a challenge served as 200. Europe PMC answered in 30-66 s per response on
    2026-12-02, past the fetch chain's read timeout, and that says nothing about
    this tool. An error that carries `metadata` is the tool's own answer about
    the article it did read, and still fails.
    """
    if (
        result.get("status") == "error"
        and "retrieval_trace" in result
        and "metadata" not in result
    ):
        pytest.skip(f"upstream wall: {str(result.get('error'))[:160]}")


# ------------------------------------------------------------------
# Tool loading
# ------------------------------------------------------------------


def test_tool_registered(tu):
    assert "EuropePMC_get_full_text" in tu.all_tool_dict
    tool = tu.all_tool_dict["EuropePMC_get_full_text"]
    assert tool["type"] == "EuropePMCStructuredFullTextTool"


# ------------------------------------------------------------------
# Success path: PMC ID
# ------------------------------------------------------------------


@pytest.mark.network
def test_pmcid_success(tu):
    result = _run(tu, pmcid="PMC7096075")
    assert result["status"] == "success"
    data = result["data"]
    assert "Ashwagandha" in data["title"]
    assert data["abstract"] is not None
    assert len(data["abstract"]) > 100


@pytest.mark.network
def test_pmcid_sections(tu):
    result = _run(tu, pmcid="PMC7096075")
    sections = result["data"]["sections"]
    assert "introduction" in sections
    assert "methods" in sections
    assert "results" in sections
    assert "discussion" in sections
    assert "conclusions" in sections


@pytest.mark.network
def test_pmcid_figures(tu):
    result = _run(tu, pmcid="PMC7096075")
    data = result["data"]
    assert data["figure_count"] >= 1
    assert len(data["figures"]) == data["figure_count"]
    fig = data["figures"][0]
    assert "label" in fig
    assert "caption" in fig


@pytest.mark.network
def test_pmcid_tables(tu):
    result = _run(tu, pmcid="PMC7096075")
    data = result["data"]
    assert data["table_count"] >= 1
    assert len(data["tables"]) == data["table_count"]
    tbl = data["tables"][0]
    assert "label" in tbl
    assert "caption" in tbl


@pytest.mark.network
def test_pmcid_references(tu):
    result = _run(tu, pmcid="PMC7096075")
    data = result["data"]
    assert data["reference_count"] >= 1
    assert len(data["references"]) == data["reference_count"]
    ref = data["references"][0]
    assert "id" in ref
    assert "text" in ref
    assert len(ref["text"]) > 10


@pytest.mark.network
def test_metadata(tu):
    result = _run(tu, pmcid="PMC7096075")
    meta = result["metadata"]
    assert meta["pmcid"] == "PMC7096075"
    assert meta["source"] is not None
    assert meta["format"] == "xml"


# ------------------------------------------------------------------
# PMC ID normalisation
# ------------------------------------------------------------------


@pytest.mark.network
def test_pmcid_without_prefix(tu):
    result = _run(tu, pmcid="7096075")
    assert result["status"] == "success"
    assert result["metadata"]["pmcid"] == "PMC7096075"


# ------------------------------------------------------------------
# Success path: PMID (auto-resolved)
# ------------------------------------------------------------------


@pytest.mark.network
def test_pmid_resolution(tu):
    result = _run(tu, pmid="32226684")
    assert result["status"] == "success"
    assert "Ashwagandha" in result["data"]["title"]
    assert result["metadata"]["pmcid"] == "PMC7096075"


# ------------------------------------------------------------------
# Error paths
# ------------------------------------------------------------------


def test_no_params(tu):
    result = _run(tu)
    assert result["status"] == "error"
    assert "pmcid" in result["error"].lower() or "pmid" in result["error"].lower()


@pytest.mark.network
def test_invalid_pmid(tu):
    result = _run(tu, pmid="999999999")
    assert result["status"] == "error"
    assert "resolve" in result["error"].lower() or "not" in result["error"].lower()


@pytest.mark.network
def test_invalid_pmcid_format(tu):
    # An unparseable id still goes out to the fetch chain, so this is a live
    # call: when Europe PMC stalled on 2026-12-02 it ran past the 60 s limit.
    result = _run(tu, pmcid="not_a_number_at_all")
    # Should either error gracefully or attempt and fail
    assert result["status"] in ("error", "success")


# ------------------------------------------------------------------
# max_section_chars truncation
# ------------------------------------------------------------------


@pytest.mark.network
def test_max_section_chars(tu):
    result = _run(tu, pmcid="PMC7096075", max_section_chars=1000)
    assert result["status"] == "success"
    sections = result["data"]["sections"]
    for key, val in sections.items():
        if isinstance(val, str):
            # Sections longer than 1000 chars should be truncated
            assert len(val) <= 1020  # 1000 + " ... [truncated]"


# ------------------------------------------------------------------
# Rows of one table, the supplementary manifest, and a download
#
# The recorded shapes and the measurements behind these are in
# tests/fixtures/europe_pmc/README.md; the offline tests are in
# tests/unit/test_europe_pmc_table_rows_and_supplements.py. These only check
# that the live service still answers in that shape.
# ------------------------------------------------------------------


@pytest.mark.network
def test_table_rows_live(tu):
    result = _run(tu, pmcid="PMC10220040", table_id="Tab3")
    _skip_unless_article_arrived(result)
    assert result["status"] == "success"
    table = result["data"]["table"]
    assert table["kind"] == "table"
    assert table["column_count"] == 4
    assert table["row_count"] == len(table["rows"]) == table["returned"]
    assert all(len(row["cells"]) == 4 for row in table["rows"])
    assert table["rows"][0]["row"] == 1
    assert table["header_rows"][0][0] == "Result type"
    assert len(result["metadata"]["xml_sha256"]) == 64


@pytest.mark.network
def test_table_paging_live(tu):
    first_result = _run(tu, pmcid="PMC10220040", table_id="Tab2", row_limit=5)
    _skip_unless_article_arrived(first_result)
    first = first_result["data"]["table"]
    assert first["returned"] == 5
    assert first["truncated"] is True
    assert first["next_row_offset"] == 5

    second_result = _run(
        tu,
        pmcid="PMC10220040",
        table_id="Tab2",
        row_offset=first["next_row_offset"],
        row_limit=5,
    )
    _skip_unless_article_arrived(second_result)
    second = second_result["data"]["table"]
    assert [row["row"] for row in second["rows"]] == [6, 7, 8, 9, 10]
    assert second["row_count"] == first["row_count"]


@pytest.mark.network
def test_supplement_manifest_live(tu):
    result = _run(tu, pmcid="PMC10220040", include_supplements=True)
    _skip_unless_article_arrived(result)
    assert result["status"] == "success"
    manifest = result["data"]["supplementary_materials"]

    assert [entry["id"] for entry in manifest] == ["MOESM1", "MOESM2"]
    first = manifest[0]
    assert first["caption"] == "Supplementary Tables"
    assert first["link_kind"] == "file"
    # No per-file URL exists, so none is ever composed.
    assert first["file_url"] is None
    assert first["archive_url"].endswith("/PMC10220040/supplementaryFiles")
    assert first["archive_member"] == first["href"]
    assert result["metadata"]["supplements"] == {"status": "ok", "count": 2}
    assert result["data"]["table_count"] == 3


@pytest.mark.network
def test_image_table_live(tu):
    result = _run(tu, pmcid="PMC3746050", table_id="T1")
    _skip_unless_article_arrived(result)
    assert result["status"] == "success"
    table = result["data"]["table"]
    assert table["kind"] == "graphic"
    assert table["rows"] is None
    assert table["file_url"] is None
    assert table["archive_url"] is None
    assert "image" in result["warning"]


@pytest.mark.network
def test_missing_table_live(tu):
    result = _run(tu, pmcid="PMC10220040", table_id="Tab9")
    _skip_unless_article_arrived(result)
    assert result["status"] == "error"
    assert [t["id"] for t in result["available_tables"]] == ["Tab1", "Tab2", "Tab3"]
