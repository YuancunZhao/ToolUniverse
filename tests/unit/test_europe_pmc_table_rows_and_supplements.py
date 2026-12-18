"""EuropePMC_get_full_text must give a caller the rows of one table, and say
where a table or supplementary file is that is not in the article XML.

The tool returned an article overview: sections, figure and table captions,
references. A caption is all a caller got for a table, and nothing at all for
supplementary material. To read "Table 3, the X-linked row" or "Supplementary
Table 14" a caller had to leave the tool and find the file by hand.

Three facts about the source, measured on 2026-12-02 and recorded under
`tests/fixtures/europe_pmc/`, decide the shape of the fix:

* PMC10220040 has three tables with real `<table>` markup. `Tab3` keeps an
  empty first cell on 13 of its 16 body rows to mean "continued from the row
  above", `Tab2` has full-width `<td colspan="5">` section rows and sub-rows
  that begin with an em space. Compacting empty cells there moves every value
  one column left.
* PMC3746050 has twelve tables and no `<table>`: every one is a
  `<graphic xlink:href="pghn-15-197-i001.jpg">` image. The overview listed all
  twelve as `{id, label, caption}`, indistinguishable from tables with rows.
* Supplementary files have no per-file URL a program can use. The Europe PMC
  and PMC `bin/` paths answered 403, a JavaScript challenge and 404. The one
  route is `https://www.ebi.ac.uk/europepmc/webservices/rest/<PMCID>/
  supplementaryFiles`, a zip of the whole article's files (200,
  `application/zip`, for `hasSuppl: Y`; a truncated body and then HTTP 500 for
  an article with no supplementary files).

So rows come from the XML already fetched; a table that is an image says so
and gives the upstream `xlink:href` and nothing invented beside it; and a
supplementary file is downloaded only when asked for, through `download_file`,
with the download's outcome reported apart from the manifest.

KMT2D is not involved here: the samples are a sequencing-yield paper and a
Wilson disease paper, chosen for their markup. All tests run offline against
the recorded XML, with the HTTP calls mocked.
"""

import hashlib
import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest
import requests

from tooluniverse import europe_pmc_tool
from tooluniverse.default_config import default_tool_files
from tooluniverse.europe_pmc_tool import EuropePMCStructuredFullTextTool
from tooluniverse.file_download_tool import FileDownloadTool
from tooluniverse.utils import read_json_list

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "europe_pmc"
P3EGS = (FIXTURES / "PMC10220040_fullTextXML.xml").read_text(encoding="utf-8")
WILSON = (FIXTURES / "PMC3746050_fullTextXML.xml").read_text(encoding="utf-8")
DIGEST = json.loads(
    (FIXTURES / "PMC10220040_default_output_digest.json").read_text(encoding="utf-8")
)

P3EGS_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC10220040/fullTextXML"
ARCHIVE = (
    "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC10220040/supplementaryFiles"
)
MOESM1 = "41525_2023_353_MOESM1_ESM.pdf"
MOESM2 = "41525_2023_353_MOESM2_ESM.pdf"

# The <article> start tag of the OAI-PMH response for this article
# (https://pmc.ncbi.nlm.nih.gov/api/oai/v1/mh/?verb=GetRecord&metadataPrefix=pmc&
# identifier=oai:pubmedcentral.nih.gov:10220040, recorded 2026-12-02). Its
# default namespace is what puts every tag of the article into one.
_OAI_ARTICLE_OPEN = (
    '<article xmlns="https://jats.nlm.nih.gov/ns/archiving/1.4/" '
    'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
    'xmlns:mml="http://www.w3.org/1998/Math/MathML" '
    'xmlns:xlink="http://www.w3.org/1999/xlink" '
    'xmlns:ali="http://www.niso.org/schemas/ali/1.0/" '
    "xsi:schemaLocation="
    '"https://jats.nlm.nih.gov/ns/archiving/1.4/ '
    'https://jats.nlm.nih.gov/archiving/1.4/xsd/JATS-archivearticle1-4.xsd" '
    'article-type="research-article" xml:lang="en" dtd-version="1.4">'
)
OAI_P3EGS = (
    '<OAI-PMH xmlns="http://www.openarchives.org/OAI/2.0/">'
    "<GetRecord><record><metadata>"
    + re.sub(r"\A\s*<!DOCTYPE[^>]*>", "", P3EGS, count=1).replace(
        '<article article-type="research-article"', _OAI_ARTICLE_OPEN, 1
    )
    + "</metadata></record></GetRecord></OAI-PMH>"
)
assert _OAI_ARTICLE_OPEN in OAI_P3EGS and "<!DOCTYPE" not in OAI_P3EGS

_DOWNLOAD_HTTP = "tooluniverse.file_download_tool.requests.get"


def _config():
    return next(
        t
        for t in read_json_list(default_tool_files["EuropePMC"])
        if t["name"] == "EuropePMC_get_full_text"
    )


class _Resp:
    def __init__(self, status_code=200, text=P3EGS, url=P3EGS_URL):
        self.status_code = status_code
        self.text = text
        self.url = url
        self.headers = {"content-type": "application/xml"}


def _run(arguments, xml=P3EGS, status_code=200):
    """Run the tool against a mocked full-text fetch. Returns (result, mock)."""
    tool = EuropePMCStructuredFullTextTool(_config())
    with patch.object(
        europe_pmc_tool, "request_with_retry", return_value=_Resp(status_code, xml)
    ) as fetch:
        return tool.run(arguments), fetch


def _table(result):
    assert result["status"] == "success", result
    return result["data"]["table"]


# --- what is given back by default is unchanged ------------------------------


def _digest(result):
    data = result["data"]

    def entry(text):
        return {"len": len(text), "sha256": hashlib.sha256(text.encode()).hexdigest()}

    return {
        "envelope_keys": sorted(result),
        "data_keys": sorted(data),
        "metadata": result["metadata"],
        "title": data["title"],
        "abstract": entry(data["abstract"]),
        "sections": {
            key: (
                entry(value)
                if isinstance(value, str)
                else [{"title": e["title"], **entry(e["text"])} for e in value]
            )
            for key, value in data["sections"].items()
        },
        "figures": data["figures"],
        "tables": data["tables"],
        "reference_count": data["reference_count"],
        "references_digest": entry(json.dumps(data["references"], ensure_ascii=False)),
        "figure_count": data["figure_count"],
        "table_count": data["table_count"],
    }


def test_the_default_output_is_what_it_was_before():
    """Captions included: pinned against a digest recorded before the change."""
    result, _ = _run({"pmcid": "PMC10220040"})

    assert result["status"] == "success"
    assert _digest(result) == {k: v for k, v in DIGEST.items() if k != "_note"}


def test_the_default_output_still_lists_captions_only_for_tables():
    tables = _run({"pmcid": "PMC10220040"})[0]["data"]["tables"]

    assert [t["id"] for t in tables] == ["Tab1", "Tab2", "Tab3"]
    assert tables[2] == {
        "id": "Tab3",
        "label": "Table 3",
        "caption": "Diagnostic yield and inconclusive rate by mode of inheritance.",
    }
    for table in tables:
        assert set(table) == {"id", "label", "caption"}


def test_an_image_table_is_still_listed_like_any_other_by_default():
    """The overview is not changed by this work, so the Wilson tables, which
    have no rows anywhere in the XML, keep their `{id, label, caption}` entries.
    `table_id` is what tells them apart."""
    data = _run({"pmcid": "PMC3746050"}, xml=WILSON)[0]["data"]

    assert data["table_count"] == 12
    assert data["tables"][0] == {
        "id": "T1",
        "label": "Table 1",
        "caption": "Clinical Manifestations of 516 Korean Patients with Wilson Disease",
    }


# --- provenance: what a read carries -----------------------------------------


@pytest.mark.parametrize(
    ("arguments", "hashed"),
    [
        ({}, False),
        ({"max_section_chars": 2000}, False),
        ({"table_id": "Tab3"}, True),
        ({"include_supplements": True}, True),
        ({"table_id": "Tab3", "include_supplements": True}, True),
    ],
    ids=["default", "default-short-sections", "table", "supplements", "both"],
)
def test_a_content_hash_is_reported_on_table_and_supplement_reads_only(
    arguments, hashed
):
    """FULLTEXT_STRATEGY.md tells a reader what to cite, so it is what a read
    carries: every successful read says where it came from, only a table or
    supplement read also hashes the article, and none carries a trace."""
    result, _ = _run({"pmcid": "PMC10220040", **arguments})

    assert result["status"] == "success"
    metadata = result["metadata"]
    assert (metadata["source"], metadata["format"]) == ("Europe PMC fullTextXML", "xml")
    assert ("xml_sha256" in metadata) is hashed
    if hashed:
        assert (
            metadata["xml_sha256"] == hashlib.sha256(P3EGS.encode("utf-8")).hexdigest()
        )
    assert "retrieval_trace" not in result


@pytest.mark.parametrize(
    ("arguments", "xml"),
    [
        ({}, "<html><body><h1>Just a moment...</h1></body></html>"),
        ({"table_id": "Tab9"}, P3EGS),
        ({"include_supplements": True, "row_limit": 0}, P3EGS),
    ],
    ids=["not-an-article", "missing-table", "rejected-before-fetch"],
)
def test_a_retrieval_trace_comes_only_with_a_read_that_fetched(arguments, xml):
    """A trace is the record of the routes tried, so it is on a read that failed
    after the fetch and on none other: not a successful read (above), and not a
    request refused before anything was fetched. Every request made is in it."""
    result, fetch = _run({"pmcid": "PMC10220040", **arguments}, xml=xml)

    assert result["status"] == "error"
    assert ("retrieval_trace" in result) is (fetch.call_count > 0)
    if fetch.call_count:
        assert [entry["attempt"] for entry in result["retrieval_trace"]] == [
            "europe_pmc_fulltextxml"
        ] * fetch.call_count


# --- rows of one table -------------------------------------------------------


def test_rows_keep_their_empty_cells_and_column_positions():
    rows = _table(_run({"pmcid": "PMC10220040", "table_id": "Tab3"})[0])["rows"]

    assert [r["row"] for r in rows] == list(range(1, 17))
    assert rows[0]["cells"] == [
        "Definite/Probable Positive",
        "AD1, de novo",
        "67 (12.7%)",
        "34 (10.8)",
    ]
    # An empty first cell means "same result type as the row above".
    assert rows[1]["cells"] == ["", "AD, inherited", "14 (2.6%)", "4 (1.3%)"]
    assert all(len(r["cells"]) == 4 for r in rows)


def test_the_header_and_footnote_come_with_the_rows():
    table = _table(_run({"pmcid": "PMC10220040", "table_id": "Tab3"})[0])

    assert table["header_rows"] == [
        [
            "Result type",
            "Mode of inheritance",
            "Pediatric (n = 529)",
            "Prenatal (n = 316)",
        ]
    ]
    assert table["footnote"] == "AD1 autosomal dominant, AR2 autosomal recessive."
    assert table["caption"] == (
        "Diagnostic yield and inconclusive rate by mode of inheritance."
    )
    assert table["label"] == "Table 3"


def test_a_colspan_cell_leaves_the_columns_it_covers_empty_not_shifted():
    table = _table(_run({"pmcid": "PMC10220040", "table_id": "Tab2"})[0])

    assert table["column_count"] == 5
    assert table["rows"][0]["cells"] == [
        "Pediatric inclusion criteria (n = 529)",
        None,
        None,
        None,
        None,
    ]
    assert table["rows"][1]["cells"] == [
        "ID + MCA",
        "71 (28.2)",
        "31 (12.3)",
        "150 (59.5)",
        "252 (47.6)",
    ]
    assert table["spans"] == [
        {"row": 1, "col": 0, "rowspan": 1, "colspan": 5},
        {"row": 14, "col": 0, "rowspan": 1, "colspan": 5},
    ]


def test_an_indented_sub_row_keeps_its_indent():
    """The em space the publisher put in front of a sub-row is the only thing
    that ties it to the row above; collapsing it away loses the hierarchy."""
    table = _table(_run({"pmcid": "PMC10220040", "table_id": "Tab2"})[0])

    assert table["rows"][14]["cells"][0] == "Isolated anomaly"
    assert table["rows"][15]["cells"][0] == " Cardiovascular"
    assert table["rows"][16]["cells"][0] == " Central nervous system"


def test_inline_markup_becomes_the_text_a_reader_sees():
    table = _table(_run({"pmcid": "PMC10220040", "table_id": "Tab2"})[0])

    # <italic toggle="yes">n</italic> (%<sup>a</sup>) in the header.
    assert table["header_rows"][0][1] == "Definitive/probable positive n (%a)"
    # Other<sup>c</sup>: the footnote marker stays attached to its word.
    assert table["rows"][11]["cells"][0] == "Otherc"


# --- pagination is bounded and finite ----------------------------------------


def test_a_page_names_the_rows_it_holds_and_the_next_offset():
    table = _table(
        _run(
            {
                "pmcid": "PMC10220040",
                "table_id": "Tab3",
                "row_offset": 5,
                "row_limit": 5,
            }
        )[0]
    )

    assert [r["row"] for r in table["rows"]] == [6, 7, 8, 9, 10]
    assert table["row_count"] == 16
    assert table["row_offset"] == 5 and table["row_limit"] == 5
    assert table["returned"] == 5
    assert table["truncated"] is True
    assert table["next_row_offset"] == 10
    assert "page_note" not in table


def test_the_last_partial_page_ends_the_iteration():
    table = _table(
        _run(
            {
                "pmcid": "PMC10220040",
                "table_id": "Tab3",
                "row_offset": 14,
                "row_limit": 5,
            }
        )[0]
    )

    assert [r["row"] for r in table["rows"]] == [15, 16]
    assert table["returned"] == 2
    assert table["truncated"] is False
    assert table["next_row_offset"] is None


def test_an_offset_past_the_end_is_an_empty_page_not_a_loop():
    table = _table(
        _run({"pmcid": "PMC10220040", "table_id": "Tab3", "row_offset": 16})[0]
    )
    beyond = _table(
        _run({"pmcid": "PMC10220040", "table_id": "Tab3", "row_offset": 900})[0]
    )

    for page in (table, beyond):
        assert page["rows"] == []
        assert page["returned"] == 0
        assert page["row_count"] == 16
        assert page["truncated"] is False
        assert page["next_row_offset"] is None
    assert "16 body rows" in table["page_note"]
    assert "900" in beyond["page_note"]


def test_a_huge_limit_is_cut_to_the_maximum_and_says_so():
    table = _table(
        _run({"pmcid": "PMC10220040", "table_id": "Tab2", "row_limit": 100000})[0]
    )

    assert table["row_limit"] == 500
    assert table["truncated"] is False  # 31 rows fit
    assert table["bounded_inputs_note"] == (
        "row_limit 100000 was reduced to the maximum of 500."
    )


@pytest.mark.parametrize(
    ("arguments", "parameter"),
    [
        ({"row_limit": 0}, "row_limit"),
        ({"row_limit": -3}, "row_limit"),
        ({"row_offset": -1}, "row_offset"),
        ({"row_limit": "ten"}, "row_limit"),
        ({"row_offset": 2.5}, "row_offset"),
        ({"row_limit": True}, "row_limit"),
    ],
    ids=["zero-limit", "negative-limit", "negative-offset", "text", "fraction", "bool"],
)
def test_an_unusable_bound_is_an_error_not_a_silent_default(arguments, parameter):
    result, fetch = _run({"pmcid": "PMC10220040", "table_id": "Tab3", **arguments})

    assert result["status"] == "error"
    assert parameter in result["error"]
    # Rejected before anything is fetched.
    assert fetch.call_count == 0


def test_a_long_cell_is_cut_and_the_cut_is_counted():
    xml = _article(
        '<table-wrap id="T1"><label>Table 1</label><table><tbody><tr>'
        "<td>" + "x" * 6000 + "</td><td>short</td>"
        "</tr><tr><td>a</td><td>b</td></tr></tbody></table></table-wrap>"
    )

    table = _table(_run({"pmcid": "PMC999", "table_id": "T1"}, xml=xml)[0])

    assert table["rows"][0]["cells"][0] == "x" * 5000 + "... [truncated]"
    assert table["cells_truncated"] == 1
    assert table["rows"][1]["cells"] == ["a", "b"]


def test_a_caller_can_raise_the_cell_bound_within_its_maximum():
    xml = _article(
        '<table-wrap id="T1"><label>Table 1</label><table><tbody><tr>'
        "<td>" + "x" * 6000 + "</td></tr></tbody></table></table-wrap>"
    )

    table = _table(
        _run({"pmcid": "PMC999", "table_id": "T1", "max_cell_chars": 6000}, xml=xml)[0]
    )
    over = _table(
        _run({"pmcid": "PMC999", "table_id": "T1", "max_cell_chars": 999999}, xml=xml)[
            0
        ]
    )

    assert table["rows"][0]["cells"] == ["x" * 6000]
    assert table["cells_truncated"] == 0
    assert "bounded_inputs_note" not in table
    assert over["bounded_inputs_note"] == (
        "max_cell_chars 999999 was reduced to the maximum of 50000."
    )


# --- finding the table -------------------------------------------------------


def test_a_table_can_be_asked_for_by_its_label():
    table = _table(_run({"pmcid": "PMC10220040", "table_id": "Table 3"})[0])

    assert table["id"] == "Tab3"


def test_a_table_that_is_not_there_is_an_error_naming_what_is():
    result, _ = _run({"pmcid": "PMC10220040", "table_id": "Tab9"})

    assert result["status"] == "error"
    assert "Tab9" in result["error"]
    assert result["available_tables"] == [
        {"id": "Tab1", "label": "Table 1", "kind": "table"},
        {"id": "Tab2", "label": "Table 2", "kind": "table"},
        {"id": "Tab3", "label": "Table 3", "kind": "table"},
    ]
    assert "data" not in result


def test_a_label_shared_by_two_tables_is_an_error_naming_both():
    xml = _article(
        '<table-wrap id="T1"><label>Table 1</label><table><tbody><tr><td>a</td></tr>'
        "</tbody></table></table-wrap>"
        '<table-wrap id="T2"><label>Table 1</label><table><tbody><tr><td>b</td></tr>'
        "</tbody></table></table-wrap>"
    )

    result, _ = _run({"pmcid": "PMC999", "table_id": "Table 1"}, xml=xml)

    assert result["status"] == "error"
    assert "T1" in result["error"] and "T2" in result["error"]


def test_a_table_request_returns_the_table_not_the_whole_article():
    result, _ = _run({"pmcid": "PMC10220040", "table_id": "Tab3"})

    assert set(result["data"]) == {"title", "table"}
    assert result["data"]["title"] == DIGEST["title"]
    assert result["metadata"] == {
        "pmcid": "PMC10220040",
        "source": "Europe PMC fullTextXML",
        "format": "xml",
        "xml_url": P3EGS_URL,
        "xml_sha256": hashlib.sha256(P3EGS.encode("utf-8")).hexdigest(),
    }


# --- tables that are not rows ------------------------------------------------


def test_an_image_table_says_it_is_an_image_instead_of_having_no_rows():
    result, _ = _run({"pmcid": "PMC3746050", "table_id": "T1"}, xml=WILSON)

    assert result["status"] == "success"
    table = result["data"]["table"]
    assert table["kind"] == "graphic"
    assert table["href"] == "pghn-15-197-i001.jpg"
    assert table["label"] == "Table 1"
    assert table["caption"] == (
        "Clinical Manifestations of 516 Korean Patients with Wilson Disease"
    )
    assert table["footnote"] == "Values are presented as number (%)."
    # No rows are invented for it, and it is not an empty table either.
    assert table["rows"] is None
    assert table["row_count"] is None
    assert "image" in result["warning"]
    assert "pghn-15-197-i001.jpg" in result["warning"]


def test_no_download_link_is_invented_for_an_image_table():
    """The article has no supplementary files, so the archive route does not
    exist for it, and the `bin/` paths are not a programmatic route at all."""
    table = _run({"pmcid": "PMC3746050", "table_id": "T1"}, xml=WILSON)[0]["data"][
        "table"
    ]

    assert table["file_url"] is None
    assert table["archive_url"] is None
    assert table["archive_member"] is None
    assert table["link_kind"] == "file"


def test_the_missing_table_error_lists_image_tables_as_such():
    result, _ = _run({"pmcid": "PMC3746050", "table_id": "nope"}, xml=WILSON)

    assert result["available_tables"][0] == {
        "id": "T1",
        "label": "Table 1",
        "kind": "graphic",
    }
    assert {t["kind"] for t in result["available_tables"]} == {"graphic"}


@pytest.mark.parametrize(
    ("body", "kind"),
    [
        (
            '<media xmlns:xlink="http://www.w3.org/1999/xlink" xlink:href="doc-S1.docx"/>',
            "media",
        ),
        (
            '<ext-link xmlns:xlink="http://www.w3.org/1999/xlink" '
            'xlink:href="https://example.org/supplement">Supplement</ext-link>',
            "link",
        ),
        ("", "none"),
    ],
    ids=["media", "link", "caption-only"],
)
def test_every_way_of_having_no_rows_is_named(body, kind):
    xml = _article(
        f'<table-wrap id="T1"><label>Table 1</label>'
        f"<caption><p>A table that is not in the XML</p></caption>{body}</table-wrap>"
    )

    result, _ = _run({"pmcid": "PMC999", "table_id": "T1"}, xml=xml)

    assert result["status"] == "success"
    table = result["data"]["table"]
    assert table["kind"] == kind
    assert table["rows"] is None
    assert result["warning"]


def test_an_absolute_link_is_passed_on_as_the_upstream_gave_it():
    xml = _article(
        '<table-wrap id="T1"><label>Table 1</label><ext-link '
        'xmlns:xlink="http://www.w3.org/1999/xlink" '
        'xlink:href="https://example.org/supplement">Supplement</ext-link>'
        "</table-wrap>"
    )

    table = _table(_run({"pmcid": "PMC999", "table_id": "T1"}, xml=xml)[0])

    assert table["link_kind"] == "url"
    assert table["file_url"] == "https://example.org/supplement"
    assert table["archive_url"] is None


def test_a_table_pointing_at_a_supplementary_file_is_tied_to_the_manifest_entry():
    """This is the shape "Table 1 is available as Supplementary Table S1" has
    when the publisher links the file: the link exists upstream, so the tool
    reads it and does not guess one."""
    xml = _article(
        '<table-wrap id="Tab1"><label>Table 1</label><caption><p>Mutations</p>'
        '</caption><media xmlns:xlink="http://www.w3.org/1999/xlink" '
        'xlink:href="app-S1.xlsx"/></table-wrap>',
        supplementary=(
            '<supplementary-material id="MOESM1"><label>Supplementary Table S1</label>'
            '<media xmlns:xlink="http://www.w3.org/1999/xlink" '
            'xlink:href="app-S1.xlsx"/></supplementary-material>'
        ),
    )

    table = _table(_run({"pmcid": "PMC999", "table_id": "Tab1"}, xml=xml)[0])

    assert table["kind"] == "media"
    assert table["supplement_id"] == "MOESM1"
    assert table["archive_member"] == "app-S1.xlsx"
    assert table["archive_url"] == (
        "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC999/supplementaryFiles"
    )


# --- the supplementary manifest ----------------------------------------------


def test_the_manifest_lists_what_the_article_declares():
    result, fetch = _run({"pmcid": "PMC10220040", "include_supplements": True})
    manifest = result["data"]["supplementary_materials"]

    assert [entry["id"] for entry in manifest] == ["MOESM1", "MOESM2"]
    first = manifest[0]
    assert first["caption"] == "Supplementary Tables"
    assert first["label"] is None
    # The upstream locator, verbatim.
    assert first["href"] == MOESM1
    assert first["href_source"] == "media/@xlink:href"
    assert first["link_kind"] == "file"
    assert first["media_type"] is None
    # No per-file URL exists, so none is made up; the archive is the route.
    assert first["file_url"] is None
    assert first["archive_url"] == ARCHIVE
    assert first["archive_member"] == MOESM1
    assert manifest[1]["caption"] == "Reporting Summary"
    assert manifest[1]["archive_member"] == MOESM2
    # The rest of the overview is still there.
    assert result["data"]["table_count"] == 3
    assert result["metadata"]["supplements"] == {"status": "ok", "count": 2}
    # Discovering the manifest fetched the article once and no file.
    assert fetch.call_count == 1
    assert fetch.call_args.args[2] == P3EGS_URL


def test_the_manifest_names_the_labels_the_article_cites_a_file_for():
    result, _ = _run({"pmcid": "PMC10220040", "include_supplements": True})
    manifest = result["data"]["supplementary_materials"]

    assert manifest[0]["cited_as"] == [
        "1",
        "2",
        "S12",
        "3",
        "4",
        "5",
        "6",
        "S5",
        "S6",
        "7",
        "8",
        "9",
        "10",
        "11",
        "12",
        "13",
    ]
    assert manifest[0]["citation_count"] == 28
    assert manifest[1]["cited_as"] == ["Nature Research Reporting Summary"]


def test_a_table_the_article_only_mentions_is_not_bound_to_a_file():
    """The data-availability note names "Supplementary Table 14" in plain
    text, with no <xref>. Nothing in the XML ties 14 to a file, so the
    manifest must not: the file is found by its title, not by a made-up link."""
    first = _run({"pmcid": "PMC10220040", "include_supplements": True})[0]["data"][
        "supplementary_materials"
    ][0]

    assert "14" not in first["cited_as"]
    assert "S14" not in first["cited_as"]
    assert first["caption"] == "Supplementary Tables"


def test_no_supplementary_material_is_an_empty_manifest_not_a_failure():
    result, _ = _run({"pmcid": "PMC3746050", "include_supplements": True}, xml=WILSON)

    assert result["status"] == "success"
    assert result["data"]["supplementary_materials"] == []
    assert result["metadata"]["supplements"] == {"status": "ok", "count": 0}


@pytest.mark.parametrize(
    "status_code",
    [404, 403, 500],
)
def test_a_failed_article_fetch_is_an_error_not_an_empty_manifest(status_code):
    result, _ = _run(
        {"pmcid": "PMC10220040", "include_supplements": True}, status_code=status_code
    )

    assert result["status"] == "error"
    assert "data" not in result
    assert result["retrieval_trace"]


def test_an_unparseable_article_is_an_error_not_an_empty_manifest():
    result, _ = _run(
        {"pmcid": "PMC10220040", "include_supplements": True},
        xml="<article><body><p>an unescaped & breaks this</p></body></article>",
    )

    assert result["status"] == "error"
    assert "data" not in result
    assert "XML parse error" in result["error"]


def test_a_table_request_on_an_unparseable_article_is_an_error():
    result, _ = _run({"pmcid": "PMC10220040", "table_id": "Tab3"}, xml="not xml at all")

    assert result["status"] == "error"
    assert "rows" not in json.dumps(result)


def test_the_recorded_article_is_parsed_the_same_from_the_oai_host():
    """The tool's second source, the PMC OAI-PMH host, returns the article
    inside an OAI envelope and with a JATS namespace on every tag. The parser
    used to look elements up by bare name, which matched nothing there and
    gave back an empty article as a success."""
    plain, _ = _run({"pmcid": "PMC10220040"})
    from_oai, _ = _run({"pmcid": "PMC10220040"}, xml=OAI_P3EGS)

    assert from_oai["status"] == "success"
    assert _digest(from_oai) == _digest(plain)
    assert from_oai["data"]["table_count"] == 3


def test_rows_and_the_manifest_are_read_the_same_from_the_oai_host():
    table = _table(_run({"pmcid": "PMC10220040", "table_id": "Tab3"}, xml=OAI_P3EGS)[0])
    manifest = _run(
        {"pmcid": "PMC10220040", "include_supplements": True}, xml=OAI_P3EGS
    )[0]["data"]["supplementary_materials"]

    assert table["row_count"] == 16
    assert table["rows"][0]["cells"][1] == "AD1, de novo"
    assert [entry["archive_member"] for entry in manifest] == [MOESM1, MOESM2]


@pytest.mark.parametrize(
    ("supplementary", "expected"),
    [
        (
            '<supplementary-material id="MOESM1"><caption><p>Data</p></caption>'
            "</supplementary-material>",
            {
                "link_kind": "none",
                "href": None,
                "archive_url": None,
                "archive_member": None,
            },
        ),
        (
            '<supplementary-material id="MOESM1"><media '
            'xmlns:xlink="http://www.w3.org/1999/xlink" '
            'xlink:href="app-S1.pdf" mimetype="application" mime-subtype="pdf"/>'
            "</supplementary-material>",
            {"link_kind": "file", "media_type": "application/pdf"},
        ),
        (
            '<supplementary-material id="MOESM1"><ext-link '
            'xmlns:xlink="http://www.w3.org/1999/xlink" '
            'xlink:href="https://example.org/dataset">Dataset</ext-link>'
            "</supplementary-material>",
            {"link_kind": "url", "file_url": "https://example.org/dataset"},
        ),
        (
            '<supplementary-material id="MOESM1"><ext-link '
            'xmlns:xlink="http://www.w3.org/1999/xlink" '
            'xlink:href="GSE12345">Dataset</ext-link></supplementary-material>',
            {"link_kind": "none", "href": "GSE12345"},
        ),
    ],
    ids=["caption-only", "file", "url", "bare-identifier"],
)
def test_each_kind_of_supplementary_reference_is_reported_as_it_is(
    supplementary, expected
):
    xml = _article(supplementary=supplementary)

    entry = _run({"pmcid": "PMC999", "include_supplements": True}, xml=xml)[0]["data"][
        "supplementary_materials"
    ][0]

    for key, value in expected.items():
        assert entry[key] == value


def test_a_file_reference_in_an_article_without_supplementary_files_has_no_route():
    """`hasSuppl: N` is the one state where the archive endpoint fails (it
    answered 500), so no archive URL is offered for it."""
    xml = _article(
        '<supplementary-material id="MOESM1"><media '
        'xmlns:xlink="http://www.w3.org/1999/xlink" xlink:href=" "/></supplementary-material>'
    )

    entry = _run({"pmcid": "PMC999", "include_supplements": True}, xml=xml)[0]["data"][
        "supplementary_materials"
    ][0]

    assert entry["href"] is None
    assert entry["archive_url"] is None


def test_the_manifest_alone_downloads_nothing():
    with patch(_DOWNLOAD_HTTP) as http:
        result, fetch = _run({"pmcid": "PMC10220040", "include_supplements": True})

    assert result["status"] == "success"
    assert http.call_count == 0
    assert fetch.call_count == 1
    assert "download" not in result


def test_attachment_timeout_preserves_the_article_manifest(tmp_path):
    """The existing downloader reports failure separately from discovery."""
    result, _ = _run({"pmcid": "PMC10220040", "include_supplements": True})
    item = result["data"]["supplementary_materials"][0]
    download = FileDownloadTool({"name": "download_file"})

    with patch(_DOWNLOAD_HTTP, side_effect=requests.Timeout()) as request:
        failure = download.run(
            {
                "url": item["archive_url"],
                "output_path": str(tmp_path / "supplements.zip"),
                "timeout": 7,
            }
        )

    assert (item["archive_url"], item["archive_member"]) == (ARCHIVE, MOESM1)
    assert request.call_args.kwargs["timeout"] == 7
    assert failure["status"] == "error"
    assert "timed out" in failure["error"]


@pytest.mark.parametrize(
    "arguments",
    [{}, {"include_supplements": True}, {"table_id": "Tab3"}],
    ids=["default", "manifest", "table"],
)
def test_a_page_that_is_not_an_article_is_an_error_not_an_empty_one(arguments):
    """A plain HTML page is well-formed XML. Parsing it used to give an
    article with no title, sections, tables or references, as a success."""
    result, _ = _run(
        {"pmcid": "PMC10220040", **arguments},
        xml="<html><body><h1>Just a moment...</h1></body></html>",
    )

    assert result["status"] == "error"
    assert "not a JATS article" in result["error"]
    assert "Just a moment" in result["error"]
    assert "data" not in result


# --- catalogue entry ---------------------------------------------------------


def _catalog():
    return json.loads(
        (
            Path(__file__).resolve().parents[2]
            / "src/tooluniverse/data/europe_pmc_tools.json"
        ).read_text(encoding="utf-8")
    )


def test_the_entry_declares_every_new_parameter_and_no_new_requirement():
    entry = next(e for e in _catalog() if e["name"] == "EuropePMC_get_full_text")
    properties = entry["parameter"]["properties"]

    assert entry["parameter"]["required"] == []
    for name in (
        "table_id",
        "row_offset",
        "row_limit",
        "max_cell_chars",
        "include_supplements",
    ):
        assert name in properties, name
    for name in ("row_limit", "max_cell_chars"):
        assert (
            properties[name]["maximum"]
            == {
                "row_limit": 500,
                "max_cell_chars": 50000,
            }[name]
        )
        assert (
            properties[name]["minimum"]
            == {
                "row_limit": 1,
                "max_cell_chars": 200,
            }[name]
        )
    assert properties["row_offset"]["minimum"] == 0
    assert properties["include_supplements"]["default"] is False


def test_the_description_tells_a_caller_how_to_reach_a_row_and_a_file():
    description = next(e for e in _catalog() if e["name"] == "EuropePMC_get_full_text")[
        "description"
    ]

    for phrase in (
        "table_id",
        "row_offset",
        "row_limit",
        "include_supplements",
        "download_file",
        "archive_url",
        "not evidence",
    ):
        assert phrase in description, phrase


@pytest.mark.parametrize(
    ("xml", "arguments"),
    [
        (P3EGS, {}),
        (P3EGS, {"table_id": "Tab3"}),
        (P3EGS, {"table_id": "Tab2", "row_limit": 4}),
        (P3EGS, {"include_supplements": True}),
        (P3EGS, {"table_id": "Tab1", "include_supplements": True}),
        (WILSON, {"table_id": "T1"}),
    ],
    ids=[
        "default",
        "table",
        "paged-table",
        "manifest",
        "table+manifest",
        "image-table",
    ],
)
def test_each_data_payload_validates_against_exactly_one_branch(xml, arguments):
    jsonschema = pytest.importorskip("jsonschema")
    entry = next(e for e in _catalog() if e["name"] == "EuropePMC_get_full_text")
    branches = entry["return_schema"]["oneOf"]
    result, _ = _run({"pmcid": "PMC10220040", **arguments}, xml=xml)

    payload = result["data"]
    matches = [
        i
        for i, branch in enumerate(branches)
        if not list(jsonschema.Draft202012Validator(branch).iter_errors(payload))
    ]
    assert matches == [0], json.dumps(payload)[:400]
    assert not list(
        jsonschema.Draft202012Validator(entry["return_schema"]).iter_errors(payload)
    )


def test_the_failure_envelope_validates_against_the_error_branch():
    jsonschema = pytest.importorskip("jsonschema")
    entry = next(e for e in _catalog() if e["name"] == "EuropePMC_get_full_text")
    result, _ = _run({"pmcid": "PMC10220040", "table_id": "Tab9"})

    assert not list(
        jsonschema.Draft202012Validator(entry["return_schema"]["oneOf"][1]).iter_errors(
            {"error": result["error"]}
        )
    )


# --- small JATS builder ------------------------------------------------------


def _article(body="", supplementary=""):
    """A minimal article in the shape the recorded ones have.

    Written for the cases the two recorded articles do not contain: a rowspan,
    a label two tables share, a table that is a media or a link, and each kind
    of supplementary reference.
    """
    back = (
        f'<back><sec sec-type="supplementary-material"><title>Supplementary '
        f"information</title>{supplementary}</sec></back>"
        if supplementary
        else ""
    )
    return (
        '<article article-type="research-article">'
        "<front><article-meta><title-group><article-title>"
        "A small article</article-title></title-group></article-meta></front>"
        f"<body><sec><title>Results</title><p>See Table 1</p>{body}</sec></body>"
        f"{back}</article>"
    )


def test_a_rowspan_leaves_the_cell_below_it_empty_not_shifted():
    xml = _article(
        '<table-wrap id="T1"><label>Table 1</label><table>'
        "<thead><tr><th>Group</th><th>Case</th><th>Value</th></tr></thead><tbody>"
        '<tr><td rowspan="2">A</td><td>first</td><td>1</td></tr>'
        "<tr><td>second</td><td>2</td></tr>"
        "</tbody></table></table-wrap>"
    )

    table = _table(_run({"pmcid": "PMC999", "table_id": "T1"}, xml=xml)[0])

    assert table["rows"][0]["cells"] == ["A", "first", "1"]
    assert table["rows"][1]["cells"] == [None, "second", "2"]
    assert table["spans"] == [{"row": 1, "col": 0, "rowspan": 2, "colspan": 1}]
    assert table["column_count"] == 3


def test_a_namespaced_formula_inside_a_cell_becomes_its_text():
    xml = _article(
        '<table-wrap id="T1"><label>Table 1</label><table><tbody><tr>'
        "<td>p.<italic>P</italic>"
        '<inline-formula><mml:math xmlns:mml="http://www.w3.org/1998/Math/MathML">'
        "<mml:mn>73</mml:mn></mml:math></inline-formula>ter</td><td>b</td>"
        "</tr></tbody></table></table-wrap>"
    )

    table = _table(_run({"pmcid": "PMC999", "table_id": "T1"}, xml=xml)[0])

    assert table["rows"][0]["cells"] == ["p.P73ter", "b"]
