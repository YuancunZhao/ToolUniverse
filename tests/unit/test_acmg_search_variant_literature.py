"""ACMG_search_variant_literature: alias-aware Europe PMC search for a variant.

Every response here is canned; nothing reaches the network. The shapes pinned
come from the module's own records and from Europe PMC's search API, measured
live on 2026-12-22:

    "p.Gln197*"                       HTTP 503 once, then 200 with hitCount 7
    (XIAP OR BIRC4) AND (              200, 13,407 hits (not rejected)
    Q197*                              376 hits (a prefix wildcard, unquoted)
    (XIAP OR BIRC4) AND "Q197X"        0 hits; bare "Q197X" 11, none about XIAP
    EXT_ID:<pmid> AND SRC:MED          1 hit

so a non-200 is a failed query and never zero hits, no star is ever sent inside
quotes, every specific query is ANDed with the gene, and a PMID has its own
lookup form. A recorded Europe PMC full text
(tests/fixtures/europe_pmc/PMC10220040_fullTextXML.xml) carries a DOCTYPE, so
safe parsing rejects entity declarations, not DTDs.
"""

import hashlib
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "src" / "tooluniverse" / "data" / "europe_pmc_tools.json"

from tooluniverse.acmg_variant_literature import (  # noqa: E402
    derive_variant_forms,
    gene_terms,
    normalize_pmids,
)
from tooluniverse.europe_pmc_tool import (  # noqa: E402
    ACMGSearchVariantLiteratureTool,
    EuropePMCTool,
)

SEARCH_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
TOOL_NAME = "ACMG_search_variant_literature"

XIAP = {"gene": "XIAP", "protein_hgvs": "p.Gln197Ter", "coding_hgvs": "c.589C>T"}
PROTEIN_FORMS = [
    "Gln197Ter",
    "p.Gln197Ter",
    "Q197X",
    "p.Q197X",
    "Q197Ter",
    "p.Q197Ter",
    "Q197*",
    "Gln197*",
]
CODING_FORMS = ["c.589C>T", "589C>T", "C589T"]
BROADER_QUERY = (
    "(XIAP OR BIRC4) AND (mutation OR variant OR pathogenic OR "
    '"case report" OR nonsense OR frameshift OR missense OR "loss of function")'
)


# ---------------------------------------------------------------------------
# canned Europe PMC
# ---------------------------------------------------------------------------


def _response(status_code=200, *, text=None, payload=None, content_type=None):
    response = MagicMock()
    response.status_code = status_code
    response.reason = "OK" if status_code == 200 else "Service Unavailable"
    response.url = SEARCH_URL
    if payload is not None:
        text = json.dumps(payload)
        content_type = content_type or "application/json"
        response.json.return_value = payload
    else:
        response.json.side_effect = ValueError("not JSON")
    response.headers = {"content-type": content_type or "text/html"}
    response.text = text if text is not None else "<html></html>"
    return response


def _xml(text, status_code=200):
    return _response(status_code, text=text, content_type="application/xml")


def _record(idx, *, pmcid=None, oa="Y", source="MED", title=None):
    rec = {
        "id": str(idx),
        "source": source,
        "pmid": str(idx) if source == "MED" else None,
        "title": title or f"Article {idx}",
        "abstractText": f"Abstract of {idx}.",
        "pubYear": "2020",
        "doi": f"10.1000/{idx}",
        "isOpenAccess": oa,
        "citedByCount": 1,
        "journalInfo": {"journal": {"title": "J Med"}},
    }
    if pmcid:
        rec["pmcid"] = pmcid
    return rec


class FakeEuropePMC:
    """Search answered by a substring of the query; full text by route.

    ``search`` maps a query fragment to a list of records, a ``(records,
    hit_count)`` pair, or a bare HTTP status code (a failed query). ``fulltext``
    maps a PMCID to ``{route fragment: response}``; any route not listed
    answers 404. ``raise_for`` makes matching search queries raise.
    """

    def __init__(self, search=None, fulltext=None, default_status=200, raise_for=()):
        self.search = search or {}
        self.fulltext = fulltext or {}
        self.default_status = default_status
        self.raise_for = raise_for
        self.calls = []

    def __call__(self, session, method, url, params=None, **kwargs):
        self.calls.append((url, params))
        if url.endswith("/search"):
            return self._search(params)
        return self._fulltext(url)

    def _search(self, params):
        query = params["query"]
        for fragment in self.raise_for:
            if fragment in query:
                raise ConnectionError(f"simulated outage for {query!r}")
        for fragment, answer in self.search.items():
            if fragment not in query:
                continue
            if isinstance(answer, int):
                return _response(answer)
            records, hits = answer if isinstance(answer, tuple) else (answer, None)
            hits = len(records) if hits is None else hits
            page = records[: params["pageSize"]]
            if params.get("resultType") == "core":
                result = page
            else:
                result = [{"id": r["id"], "journalTitle": "Lite J"} for r in page]
            return _response(
                payload={"hitCount": hits, "resultList": {"result": result}}
            )
        if self.default_status != 200:
            return _response(self.default_status)
        return _response(payload={"hitCount": 0, "resultList": {"result": []}})

    def _fulltext(self, url):
        for pmcid, routes in self.fulltext.items():
            # The Europe PMC and HTML routes name the PMCID; OAI and efetch only its digits.
            named = (pmcid in url, pmcid.removeprefix("PMC") in url)
            for fragment, response in routes.items():
                if any(named) and fragment in url:
                    if isinstance(response, Exception):
                        raise response
                    return response
        return _response(404)

    def search_queries(self):
        return [p["query"] for url, p in self.calls if url.endswith("/search")]

    def fulltext_urls(self):
        return [url for url, _ in self.calls if not url.endswith("/search")]


def _run(arguments, fake):
    tool = ACMGSearchVariantLiteratureTool({"name": TOOL_NAME})
    with patch("tooluniverse.europe_pmc_tool.request_with_retry", side_effect=fake):
        with patch("tooluniverse.europe_pmc_tool.time.sleep"):
            return tool.run(arguments)


def _queries(result, tier):
    return [q for q in result["data"]["queries"] if q["tier"] == tier]


def _article(result, idx):
    return next(a for a in result["data"]["articles"] if a["article_id"] == str(idx))


def _evidence(article, kind):
    return [e for e in article["evidence"] if e["locator"]["kind"] == kind]


# A JATS article with the variant in a paragraph, a table row, a table footnote,
# a figure caption and a supplementary caption, plus a reference that mentions
# it and two things no program can read here: a table published as an image and
# a supplementary spreadsheet.
JATS = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE article PUBLIC "-//NLM//DTD JATS (Z39.96) Journal Archiving and Interchange DTD v1.4 20220331//EN" "JATS-archive1.ent">
<article xmlns:xlink="http://www.w3.org/1999/xlink" article-type="case-report">
  <front><article-meta>
    <article-id pub-id-type="pmcid">PMC90000001</article-id>
    <title-group><article-title>Two families with XIAP deficiency</article-title></title-group>
    <abstract><p>We describe a nonsense variant in XIAP.</p></abstract>
  </article-meta></front>
  <body>
    <sec sec-type="results"><title>Results</title>
      <sec><title>The c.589C>T variant</title>
        <p>Sequencing identified <italic>XIAP</italic> c.589C>T (p.Gln197Ter) in the hemizygous state; primers are in <xref ref-type="supplementary-material" rid="sup1">Table S1</xref>.</p>
      </sec>
      <sec><title>Genotype summary</title>
        <p>The variant list is given in Table 1 and Table 2.</p>
        <ref-list><ref id="ref2"><p>Earlier reports of Q197Ter in other families are cited here.</p></ref></ref-list>
        <table-wrap id="Tab1"><label>Table 1</label><caption>Genotypes of affected individuals</caption>
          <table><thead><tr><th>Patient</th><th>Gene</th><th>Nucleotide</th><th>Protein</th></tr></thead>
          <tbody>
            <tr><td>P1</td><td>XIAP</td><td>c.589C&gt;T</td><td>p.Gln197Ter</td></tr>
            <tr><td>P2</td><td>XIAP</td><td>c.1000del</td><td>p.Gln334fs</td></tr>
          </tbody></table>
          <table-wrap-foot><fn><p>All variants were Sanger confirmed; c.589C&gt;T was maternally inherited.</p></fn></table-wrap-foot>
        </table-wrap>
        <table-wrap id="Tab2"><label>Table 2</label><caption>Functional data</caption><graphic xlink:href="Tab2.jpg" mimetype="image" mime-subtype="jpeg"/></table-wrap>
      </sec>
      <fig id="Fig1"><label>Fig. 1</label><caption>Pedigree of the family carrying Q197*.</caption><graphic xlink:href="Fig1.jpg"/></fig>
    </sec>
  </body>
  <back>
    <ref-list><ref id="ref1"><p>A previous report of Q197X in another family.</p></ref></ref-list>
    <supplementary-material id="sup1"><label>Table S1</label><caption>Primers used for c.589C&gt;T</caption><media xlink:href="mmc1.xlsx" mimetype="application" mime-subtype="vnd.ms-excel.sheet.macroEnabled.12"/></supplementary-material>
  </back>
</article>
"""
NAMESPACED_JATS = JATS.replace(
    "<article ",
    '<article xmlns="https://jats.nlm.nih.gov/ns/archiving/1.4/" ',
    1,
)


def _jats_fulltext(pmcid="PMC90000001", xml=JATS):
    return {pmcid: {"fullTextXML": _xml(xml)}}


# ---------------------------------------------------------------------------
# query construction
# ---------------------------------------------------------------------------


def test_every_specific_query_is_the_gene_anded_with_one_form():
    fake = FakeEuropePMC()
    result = _run(XIAP, fake)
    assert result["status"] == "success"
    specific = _queries(result, "specific")
    expected = {f'(XIAP OR BIRC4) AND "{f}"' for f in PROTEIN_FORMS[:6] + CODING_FORMS}
    expected |= {"(XIAP OR BIRC4) AND Q197*", "(XIAP OR BIRC4) AND Gln197*"}
    assert {q["query"] for q in specific} == expected
    assert sorted(fake.search_queries()) == sorted(
        q["query"] for q in result["data"]["queries"]
    )


def test_no_star_is_ever_sent_inside_quotes():
    fake = FakeEuropePMC()
    result = _run(XIAP, fake)
    starred = [q for q in _queries(result, "specific") if "*" in q["query"]]
    assert {q["query"] for q in starred} == {
        "(XIAP OR BIRC4) AND Q197*",
        "(XIAP OR BIRC4) AND Gln197*",
    }
    assert all(q["wildcard"] for q in starred)
    assert not any(
        q["wildcard"] for q in _queries(result, "specific") if "*" not in q["query"]
    )
    assert all(
        '*"' not in q["query"] and '"*' not in q["query"]
        for q in result["data"]["queries"]
    )


def test_forms_are_exposed_and_deduplicated_across_notations():
    fake = FakeEuropePMC()
    arguments = dict(XIAP, protein_hgvs=["p.Gln197Ter", "Q197X", "p.Gln197*"])
    result = _run(arguments, fake)
    forms = result["data"]["variant_forms"]
    assert forms == {"protein": PROTEIN_FORMS, "coding": CODING_FORMS}
    assert len(_queries(result, "specific")) == len(PROTEIN_FORMS) + len(CODING_FORMS)


def test_the_broader_query_is_sent_once_and_can_be_disabled():
    result = _run(XIAP, FakeEuropePMC())
    broader = _queries(result, "broader_gene")
    assert [q["query"] for q in broader] == [BROADER_QUERY]
    assert broader[0]["query_id"] == "B1" and broader[0]["form"] is None
    result = _run(dict(XIAP, broader_page_size=0), FakeEuropePMC())
    assert _queries(result, "broader_gene") == []
    assert result["data"]["counts"]["broader_articles"] == 0


def test_xiap_and_birc4_are_paired_automatically():
    result = _run(XIAP, FakeEuropePMC())
    assert result["data"]["gene_terms"] == ["XIAP", "BIRC4"]
    assert "BIRC4" in result["data"]["alias_note"]
    result = _run(dict(XIAP, gene="BIRC4"), FakeEuropePMC())
    assert result["data"]["gene_terms"] == ["BIRC4", "XIAP"]
    assert "XIAP" in result["data"]["alias_note"]


def test_supplied_aliases_are_used_for_any_gene_without_an_auto_note():
    arguments = dict(XIAP, gene="TSC2", coding_hgvs="c.589C>T")
    arguments.pop("protein_hgvs")
    fake = FakeEuropePMC()
    result = _run(dict(arguments, gene_aliases=["LAM", "LAM"]), fake)
    data = result["data"]
    assert data["gene_terms"] == ["TSC2", "LAM"] and data["alias_note"] is None
    assert all(
        q["query"].startswith("(TSC2 OR LAM) AND ")
        for q in _queries(result, "specific")
    )
    supplied = _run(dict(XIAP, gene_aliases=["BIRC4", "MIHA"]), FakeEuropePMC())["data"]
    assert (
        supplied["gene_terms"] == ["XIAP", "BIRC4", "MIHA"]
        and supplied["alias_note"] is None
    )


def test_a_quoted_multiword_alias_becomes_a_phrase():
    arguments = {
        "gene": "TSC2",
        "gene_aliases": ["tuberin"],
        "protein_hgvs": "p.Arg1742Ter",
    }
    fake = FakeEuropePMC()
    result = _run(arguments, fake)
    assert result["data"]["gene_terms"] == ["TSC2", "tuberin"]
    assert all(
        q["query"].startswith("(TSC2 OR tuberin) AND ")
        for q in _queries(result, "specific")
    )


# ---------------------------------------------------------------------------
# dedup, tiers, supplied PMIDs
# ---------------------------------------------------------------------------


def _mixed_search():
    return {
        'AND "c.589C>T"': [_record(1, pmcid="PMC1"), _record(2)],
        "AND Q197*": [_record(1, pmcid="PMC1"), _record(3, pmcid="PMC3")],
        "mutation OR variant": [_record(3, pmcid="PMC3"), _record(4)],
    }


def test_articles_are_deduplicated_by_stable_id_with_every_match_kept():
    fake = FakeEuropePMC(_mixed_search())
    result = _run(XIAP, fake)
    articles = result["data"]["articles"]
    assert [a["stable_id"] for a in articles] == ["MED:1", "MED:2", "MED:3", "MED:4"]
    one = _article(result, 1)
    assert [(m["tier"], m["form"]) for m in one["matched_by"]] == [
        ("specific", "c.589C>T"),
        ("specific", "Q197*"),
    ]
    three = _article(result, 3)
    assert three["primary_tier"] == "specific"
    assert three["tiers"] == ["specific", "broader_gene"]
    assert [m["tier"] for m in three["matched_by"]] == ["specific", "broader_gene"]
    four = _article(result, 4)
    assert four["primary_tier"] == "broader_gene" and four["tiers"] == ["broader_gene"]
    counts = result["data"]["counts"]
    assert (counts["specific_articles"], counts["broader_articles"]) == (3, 1)
    assert counts["articles_returned"] == 4


def test_supplied_pmids_are_included_even_when_no_specific_query_hits():
    arguments = dict(XIAP, candidate_pmids=["111", "PMID:222", "PMC333", "999"])
    fake = FakeEuropePMC(
        {
            "EXT_ID:111 AND SRC:MED": [_record(111, pmcid="PMC111")],
            "EXT_ID:222 AND SRC:MED": [_record(222)],
            "PMCID:PMC333": [_record("333x", source="PMC", pmcid="PMC333")],
        }
    )
    result = _run(arguments, fake)
    data = result["data"]
    assert data["search_status"] == "completed"
    assert data["specific_search_outcome"] == "no_hits"
    assert "supplied PMID" in data["specific_search_note"]
    assert [a["primary_tier"] for a in data["articles"]] == ["supplied_pmid"] * 3
    assert all(a["supplied_pmid"] for a in data["articles"])
    assert data["unresolved_pmids"] == ["999"]
    assert data["counts"]["supplied_pmids"] == 4
    assert data["counts"]["supplied_pmids_found"] == 3
    pmid_queries = _queries(result, "supplied_pmid")
    assert [q["query"] for q in pmid_queries] == [
        "EXT_ID:111 AND SRC:MED",
        "EXT_ID:222 AND SRC:MED",
        "PMCID:PMC333",
        "EXT_ID:999 AND SRC:MED",
    ]
    assert pmid_queries[3]["hit_count"] == 0
    assert _article(result, "333x")["stable_id"] == "PMC:333x"


def test_articles_are_returned_in_tier_order_and_bounded_by_max_results():
    many = [_record(100 + i) for i in range(30)]
    fake = FakeEuropePMC(
        {
            "mutation OR variant": many,
            "AND Q197*": many[:5],
            "EXT_ID:5 AND SRC:MED": [_record(5)],
        }
    )
    result = _run(dict(XIAP, candidate_pmids=["5"], max_results=8), fake)
    articles = result["data"]["articles"]
    assert len(articles) == 8
    assert [a["primary_tier"] for a in articles] == ["supplied_pmid"] + [
        "specific"
    ] * 5 + ["broader_gene"] * 2
    assert any(
        "26 candidates" in n and "8 returned" in n
        for n in result["data"]["truncation"]["notes"]
    )
    assert result["data"]["truncation"]["search_truncated"] is True


# ---------------------------------------------------------------------------
# failures are failures: no false absence
# ---------------------------------------------------------------------------


def test_a_503_is_a_failed_query_not_zero_hits():
    fake = FakeEuropePMC({'AND "Q197X"': 503})
    result = _run(XIAP, fake)
    data = result["data"]
    assert result["status"] == "success"
    assert data["search_status"] == "partial"
    assert data["specific_search_outcome"] == "unknown"
    (failure,) = data["failures"]
    assert failure["status"] == "error" and failure["hit_count"] is None
    assert failure["status_code"] == 503 and failure["retryable"] is True
    assert "503" in failure["error"]
    assert data["counts"]["queries_failed"] == 1
    assert data["counts"]["queries_succeeded"] == len(data["queries"]) - 1
    assert "not established" in data["specific_search_note"]


def test_one_failed_query_does_not_hide_hits_found_by_another():
    fake = FakeEuropePMC({'AND "c.589C>T"': [_record(1)], 'AND "Q197X"': 503})
    result = _run(XIAP, fake)
    data = result["data"]
    assert data["search_status"] == "partial"
    assert data["specific_search_outcome"] == "hits"
    assert [a["stable_id"] for a in data["articles"]] == ["MED:1"]
    assert len(data["failures"]) == 1


def test_a_broader_failure_alone_leaves_the_specific_outcome_intact():
    fake = FakeEuropePMC({"mutation OR variant": 503})
    result = _run(XIAP, fake)
    data = result["data"]
    assert data["search_status"] == "partial"
    assert data["specific_search_outcome"] == "no_hits"
    assert [f["tier"] for f in data["failures"]] == ["broader_gene"]


def test_every_query_failing_is_an_error_not_an_empty_success():
    fake = FakeEuropePMC(default_status=503)
    result = _run(XIAP, fake)
    assert result["status"] == "error"
    planned = len(PROTEIN_FORMS) + len(CODING_FORMS) + 1
    assert result["error"] == (
        f"Europe PMC search failed for all {planned} queries; no result was "
        "obtained, which is not evidence of absence"
    )
    assert result["retryable"] is True
    assert len(result["failures"]) == planned and "data" not in result


def test_a_malformed_200_body_is_a_failed_query():
    bad = MagicMock()
    bad.status_code = 200
    bad.reason = "OK"
    bad.headers = {"content-type": "application/json"}
    bad.text = '{"version": "6.9"}'
    bad.json.return_value = {"version": "6.9"}
    fake = FakeEuropePMC()
    original = fake._search
    fake._search = (
        lambda params: bad if '"Q197X"' in params["query"] else original(params)
    )
    result = _run(XIAP, fake)
    data = result["data"]
    (failure,) = data["failures"]
    assert failure["form"] == "Q197X" and failure["hit_count"] is None
    assert "hitCount" in failure["error"]
    assert data["specific_search_outcome"] == "unknown"


def test_an_exception_in_one_query_is_that_querys_failure():
    fake = FakeEuropePMC(raise_for=['"Q197X"'])
    result = _run(XIAP, fake)
    data = result["data"]
    assert result["status"] == "success" and data["search_status"] == "partial"
    (failure,) = data["failures"]
    assert failure["form"] == "Q197X"
    assert failure["error"].startswith("ConnectionError: simulated outage")
    assert failure["status_code"] is None and failure["retryable"] is None
    assert len(data["queries"]) == len(PROTEIN_FORMS) + len(CODING_FORMS) + 1


def test_no_hits_is_stated_for_europe_pmc_and_these_forms_only():
    result = _run(XIAP, FakeEuropePMC())
    data = result["data"]
    assert data["search_status"] == "completed"
    assert data["specific_search_outcome"] == "no_hits"
    assert data["articles"] == [] and data["failures"] == []
    note = data["specific_search_note"]
    assert "Europe PMC returned 0 records for every specific query (11 queries" in note
    assert "It is not evidence that the variant is unreported" in note
    assert "does not" in data["scope_note"] and "ACMG" in data["scope_note"]


# ---------------------------------------------------------------------------
# bounded pagination, truncation, bounded inputs
# ---------------------------------------------------------------------------


def test_a_short_page_is_not_read_as_a_short_result_set():
    fake = FakeEuropePMC({'AND "Q197X"': ([_record(i) for i in range(60)], 50)})
    result = _run(XIAP, fake)
    (query,) = [q for q in _queries(result, "specific") if q["form"] == "Q197X"]
    assert (query["hit_count"], query["returned"], query["truncated"]) == (50, 10, True)
    assert "10 of 50" in query["truncation_note"]
    assert result["data"]["truncation"]["search_truncated"] is True
    assert result["data"]["truncation"]["fulltext_scan_truncated"] is False
    assert len(result["data"]["articles"]) == 10


def test_values_over_the_maximum_are_reduced_and_named():
    arguments = dict(
        XIAP,
        max_results=500,
        specific_page_size=99,
        candidate_pmids=[str(i) for i in range(25)],
    )
    fake = FakeEuropePMC()
    result = _run(arguments, fake)
    note = result["data"]["bounded_inputs_note"]
    assert "max_results 500 was reduced to the maximum of 100" in note
    assert "specific_page_size 99 was reduced to the maximum of 50" in note
    assert "candidate_pmids 25 was reduced to the maximum of 20" in note
    assert result["data"]["counts"]["supplied_pmids"] == 20
    assert len(_queries(result, "supplied_pmid")) == 20


@pytest.mark.parametrize(
    "arguments, named",
    [
        ({"gene": "XIAP"}, "coding_hgvs"),
        ({"gene": "   ", "protein_hgvs": "p.Gln197Ter"}, "gene"),
        ({"protein_hgvs": "p.Gln197Ter"}, "gene"),
        (dict(XIAP, candidate_pmids=["111", "12ab"]), "12ab"),
        (dict(XIAP, max_results=0), "max_results"),
        (dict(XIAP, max_results="10"), "max_results"),
        (dict(XIAP, max_fulltext_scans=-1), "max_fulltext_scans"),
        (dict(XIAP, window_chars=5), "window_chars"),
    ],
)
def test_bad_input_is_an_error_that_names_the_input(arguments, named):
    fake = FakeEuropePMC()
    result = _run(arguments, fake)
    assert result["status"] == "error"
    assert named in result["error"] and result["retryable"] is False
    assert fake.calls == []


def test_zero_fulltext_scans_makes_no_fetch():
    fake = FakeEuropePMC(_mixed_search(), fulltext=_jats_fulltext("PMC1"))
    result = _run(dict(XIAP, max_fulltext_scans=0), fake)
    assert fake.fulltext_urls() == []
    assert all(
        a["fulltext"]["status"] == "budget_exhausted"
        for a in result["data"]["articles"]
        if a["pmcid"]
    )
    assert all(a["evidence"] == [] for a in result["data"]["articles"])


# ---------------------------------------------------------------------------
# full-text scan: tables, captions, supplementary locators, gaps
# ---------------------------------------------------------------------------


def test_fulltext_reads_table_rows_captions_and_supplementary_locators():
    fake = FakeEuropePMC(
        {"AND Q197*": [_record(1, pmcid="PMC90000001")]}, fulltext=_jats_fulltext()
    )
    result = _run(XIAP, fake)
    article = _article(result, 1)
    fulltext = article["fulltext"]
    assert fulltext["status"] == "scanned" and fulltext["outcome"] == "variant_found"
    assert fulltext["source"] == "Europe PMC fullTextXML"
    assert fulltext["xml_sha256"] == hashlib.sha256(JATS.encode()).hexdigest()
    assert fulltext["retrieval_trace"][0]["attempt"] == "europe_pmc_fulltextxml"

    kinds = [e["locator"]["kind"] for e in article["evidence"]]
    assert kinds == [
        "body",
        "body",
        "table_row",
        "table_footnote",
        "figure_caption",
        "supplementary_material",
    ]

    (row,) = _evidence(article, "table_row")
    assert (
        row["locator"]["table_label"] == "Table 1"
        and row["locator"]["table_id"] == "Tab1"
    )
    assert (
        row["locator"]["row"] == 1
        and row["locator"]["section"] == "Results > Genotype summary"
    )
    assert row["text"] == "P1 | XIAP | c.589C>T | p.Gln197Ter"
    # Forms are listed in the order they were searched (protein, then coding).
    assert row["matched_forms"] == ["Gln197Ter", "p.Gln197Ter", "c.589C>T", "589C>T"]
    assert row["matched_texts"] == ["Gln197Ter", "p.Gln197Ter", "c.589C>T", "589C>T"]
    assert row["occurrences"] == 4
    assert row["snippet"] == row["text"] and row["supplementary_refs"] == []

    (footnote,) = _evidence(article, "table_footnote")
    assert footnote["locator"]["table_label"] == "Table 1"
    assert "maternally inherited" in footnote["text"]

    (figure,) = _evidence(article, "figure_caption")
    assert figure["locator"]["fig_label"] == "Fig. 1" and figure["matched_forms"] == [
        "Q197*"
    ]

    title, paragraph = _evidence(article, "body")
    assert (
        title["locator"]["title"] is True and title["locator"]["section"] == "Results"
    )
    assert title["text"] == "The c.589C>T variant"
    assert paragraph["locator"]["title"] is False
    assert paragraph["locator"]["section"] == "Results > The c.589C>T variant"
    (ref,) = paragraph["supplementary_refs"]
    assert ref["label"] == "Table S1" and ref["href"] == "mmc1.xlsx"
    assert ref["archive_url"].endswith("/PMC90000001/supplementaryFiles")
    assert ref["media_type"] == "application/vnd.ms-excel.sheet.macroEnabled.12"

    (supp,) = _evidence(article, "supplementary_material")
    assert (
        supp["locator"]["supplementary_label"] == "Table S1"
        and supp["locator"]["href"] == "mmc1.xlsx"
    )

    # Everything the scan could not read is named, nothing is downloaded for it.
    parts = {(p["kind"], p["id"]): p["reason"] for p in fulltext["unparsed_parts"]}
    assert parts == {
        ("table", "Tab2"): "published_as_graphic",
        ("supplementary_file", "sup1"): "not_downloaded",
    }
    # "Q197X" occurs only in the reference list, so it is not among the forms read.
    assert sorted(set(fulltext["matched_forms"])) == sorted(
        PROTEIN_FORMS[:2] + CODING_FORMS[:2] + ["Q197*"]
    )
    assert fulltext["evidence_found"] == 6 and fulltext["evidence_returned"] == 6
    assert result["data"]["counts"]["fulltext_variant_found"] == 1
    assert result["data"]["fulltext_gaps"] == []


def test_the_reference_list_is_not_evidence():
    fake = FakeEuropePMC(
        {'AND "Q197X"': [_record(1, pmcid="PMC90000001")]}, fulltext=_jats_fulltext()
    )
    article = _article(_run(XIAP, fake), 1)
    # Once in <back>, once inside a body section: neither is the article's own statement.
    assert "report of Q197X" in JATS and "reports of Q197Ter" in JATS
    assert all("report" not in e["text"] for e in article["evidence"])
    assert "Q197X" not in article["fulltext"]["matched_forms"]
    assert "Q197Ter" not in article["fulltext"]["matched_forms"]
    assert "reference" in article["fulltext"]["note"]


def test_a_namespaced_article_from_the_oai_route_is_scanned():
    xml = _response(404, text="not found")
    oai = _xml(NAMESPACED_JATS)
    oai.url = "https://www.ncbi.nlm.nih.gov/pmc/oai/oai.cgi?verb=GetRecord"
    fake = FakeEuropePMC(
        {"AND Q197*": [_record(1, pmcid="PMC90000001")]},
        fulltext={"PMC90000001": {"fullTextXML": xml, "oai.cgi": oai}},
    )
    article = _article(_run(XIAP, fake), 1)
    assert article["fulltext"]["status"] == "scanned"
    assert article["fulltext"]["source"] == "NCBI PMC OAI (JATS)"
    assert (
        article["fulltext"]["xml_sha256"]
        == hashlib.sha256(NAMESPACED_JATS.encode()).hexdigest()
    )
    assert [t["status_code"] for t in article["fulltext"]["retrieval_trace"]] == [
        404,
        200,
    ]
    assert [e["locator"]["kind"] for e in article["evidence"]] == [
        "body",
        "body",
        "table_row",
        "table_footnote",
        "figure_caption",
        "supplementary_material",
    ]


def test_entity_declarations_are_rejected_before_parsing():
    hostile = JATS.replace(
        "<article ",
        '<!DOCTYPE article [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><article ',
        1,
    ).replace("Q197*.</caption>", "&xxe; Q197*.</caption>")
    assert "&xxe;" in hostile
    fake = FakeEuropePMC(
        {"AND Q197*": [_record(1, pmcid="PMC90000001")]},
        fulltext=_jats_fulltext(xml=hostile),
    )
    result = _run(XIAP, fake)
    article = _article(result, 1)
    assert article["fulltext"]["status"] == "unparsed"
    assert article["fulltext"]["reason"] == "entity_declarations_rejected"
    assert article["fulltext"]["outcome"] is None and article["evidence"] == []
    (gap,) = result["data"]["fulltext_gaps"]
    assert (
        gap["stable_id"] == "MED:1" and gap["reason"] == "entity_declarations_rejected"
    )


def test_an_oversized_document_is_not_parsed(monkeypatch):
    import tooluniverse.europe_pmc_tool as module

    monkeypatch.setattr(module, "_LIT_XML_MAX_CHARS", 1000)
    fake = FakeEuropePMC(
        {"AND Q197*": [_record(1, pmcid="PMC90000001")]}, fulltext=_jats_fulltext()
    )
    article = _article(_run(XIAP, fake), 1)
    assert article["fulltext"]["status"] == "unparsed"
    assert article["fulltext"]["reason"] == "oversized"


def test_a_document_that_is_not_jats_is_unparsed():
    fake = FakeEuropePMC(
        {"AND Q197*": [_record(1, pmcid="PMC90000001")]},
        fulltext=_jats_fulltext(xml="<html><body>Just a moment...</body></html>"),
    )
    article = _article(_run(XIAP, fake), 1)
    assert article["fulltext"]["status"] == "unparsed"
    assert article["fulltext"]["reason"] == "not_jats"
    assert "Just a moment" in article["fulltext"]["note"]


def test_a_fetch_that_fails_is_a_gap_with_its_status_code():
    fake = FakeEuropePMC({"AND Q197*": [_record(1, pmcid="PMC90000001")]})
    result = _run(XIAP, fake)
    article = _article(result, 1)
    assert article["fulltext"]["status"] == "fetch_failed"
    assert article["fulltext"]["reason"] == "http_404"
    assert article["fulltext"]["outcome"] is None
    assert [t["status_code"] for t in article["fulltext"]["retrieval_trace"]] == [
        404,
        404,
        404,
        404,
    ]
    (gap,) = result["data"]["fulltext_gaps"]
    assert gap == {
        "stable_id": "MED:1",
        "pmid": "1",
        "pmcid": "PMC90000001",
        "title": "Article 1",
        "status": "fetch_failed",
        "reason": "http_404",
        "note": gap["note"],
    }
    assert "PMC90000001" in gap["note"] and "not been read" in gap["note"]


def test_an_html_fetch_is_reported_and_not_scanned():
    page = _response(200, text="<html><main>full text</main></html>")
    fake = FakeEuropePMC(
        {"AND Q197*": [_record(1, pmcid="PMC90000001")]},
        fulltext={"PMC90000001": {"pmc.ncbi.nlm.nih.gov": page}},
    )
    article = _article(_run(XIAP, fake), 1)
    assert article["fulltext"]["status"] == "html_only"
    assert article["fulltext"]["reason"] == "retrieved_as_html"
    assert article["evidence"] == []


def test_a_scanned_article_without_the_forms_says_so():
    quiet = (
        JATS.replace("c.589C>T (p.Gln197Ter)", "a nonsense variant")
        .replace(
            "<td>c.589C&gt;T</td><td>p.Gln197Ter</td>",
            "<td>c.1A&gt;G</td><td>p.Lys1Ter</td>",
        )
        .replace("carrying Q197*", "carrying the variant")
        .replace("The c.589C>T variant", "The variant")
        .replace("c.589C&gt;T was", "it was")
        .replace("Primers used for c.589C&gt;T", "Primers used")
    )
    body_text = quiet.replace("report of Q197X", "").replace("reports of Q197Ter", "")
    assert (
        "589C" not in body_text
        and "Q197" not in body_text
        and "Gln197Ter" not in body_text
    )
    fake = FakeEuropePMC(
        {"AND Q197*": [_record(1, pmcid="PMC90000001")]},
        fulltext=_jats_fulltext(xml=quiet),
    )
    result = _run(XIAP, fake)
    article = _article(result, 1)
    assert article["fulltext"]["status"] == "scanned"
    assert article["fulltext"]["outcome"] == "variant_not_found"
    assert article["evidence"] == [] and article["fulltext"]["matched_forms"] == []
    assert result["data"]["fulltext_gaps"] == []
    assert result["data"]["counts"]["fulltext_variant_found"] == 0


def test_records_without_a_fulltext_route_are_a_named_gap():
    fake = FakeEuropePMC(
        {"AND Q197*": [_record(1, oa="N"), _record(2, pmcid="PMC2", oa="N")]}
    )
    result = _run(XIAP, fake)
    assert _article(result, 1)["fulltext"]["status"] == "no_pmcid"
    second = _article(result, 2)["fulltext"]
    assert second["status"] == "fetch_failed" and second["reason"] == "http_404"
    # A full text that was not read says nothing either way about the variant.
    assert [_article(result, i)["fulltext"]["outcome"] for i in (1, 2)] == [None, None]
    assert result["data"]["counts"]["fulltext_variant_found"] == 0
    assert {g["stable_id"] for g in result["data"]["fulltext_gaps"]} == {
        "MED:1",
        "MED:2",
    }


def test_the_scan_budget_is_bounded_and_disclosed():
    records = [_record(i, pmcid=f"PMC{i}") for i in (1, 2, 3)]
    fake = FakeEuropePMC(
        {"AND Q197*": records, "mutation OR variant": records},
        fulltext={
            f"PMC{i}": {"fullTextXML": _xml(JATS.replace("PMC90000001", f"PMC{i}"))}
            for i in (1, 2, 3)
        },
    )
    result = _run(dict(XIAP, max_fulltext_scans=1), fake)
    statuses = [a["fulltext"]["status"] for a in result["data"]["articles"]]
    assert statuses == ["scanned", "budget_exhausted", "budget_exhausted"]
    assert len(fake.fulltext_urls()) == 1
    truncation = result["data"]["truncation"]
    assert truncation["fulltext_scan_truncated"] is True
    assert any("1 of 3" in note for note in truncation["notes"])
    assert _article(result, 2)["fulltext"]["reason"] == "scan_budget"


def test_supplied_pmids_are_scanned_before_search_hits():
    records = {
        f"PMC{i}": {"fullTextXML": _xml(JATS.replace("PMC90000001", f"PMC{i}"))}
        for i in (1, 9)
    }
    fake = FakeEuropePMC(
        {
            "AND Q197*": [_record(1, pmcid="PMC1")],
            "EXT_ID:9 AND SRC:MED": [_record(9, pmcid="PMC9")],
        },
        fulltext=records,
    )
    result = _run(dict(XIAP, candidate_pmids=["9"], max_fulltext_scans=1), fake)
    assert _article(result, 9)["fulltext"]["status"] == "scanned"
    assert _article(result, 1)["fulltext"]["status"] == "budget_exhausted"


def test_evidence_and_snippets_are_bounded():
    padded = JATS.replace(
        "<p>The variant list is given in Table 1 and Table 2.</p>",
        "<p>"
        + ("lorem ipsum " * 300)
        + "Q197X was absent."
        + (" lorem ipsum" * 300)
        + "</p>",
    )
    fake = FakeEuropePMC(
        {"AND Q197*": [_record(1, pmcid="PMC90000001")]},
        fulltext=_jats_fulltext(xml=padded),
    )
    article = _article(_run(dict(XIAP, window_chars=40), fake), 1)
    assert (
        article["fulltext"]["evidence_found"] == 7
        and article["fulltext"]["evidence_returned"] == 7
    )
    (long_paragraph,) = [e for e in article["evidence"] if "lorem" in e["text"]]
    assert (
        long_paragraph["text"].endswith("… [truncated]")
        and len(long_paragraph["text"]) <= 620
    )
    assert len(long_paragraph["snippet"]) <= 2 * 40 + 20
    assert "Q197X" in long_paragraph["snippet"] and long_paragraph[
        "snippet"
    ].startswith("…")
    # Fewer snippets than units: the first ones in document order are kept and the cut is counted.
    article = _article(_run(dict(XIAP, max_snippets_per_article=2), fake), 1)
    assert (
        article["fulltext"]["evidence_found"] == 7
        and article["fulltext"]["evidence_returned"] == 2
    )
    assert [e["locator"]["kind"] for e in article["evidence"]] == ["body", "body"]


def test_matching_ignores_case_and_keeps_the_articles_spelling():
    lower = JATS.replace("carrying Q197*.", "carrying q197*.")
    fake = FakeEuropePMC(
        {"AND Q197*": [_record(1, pmcid="PMC90000001")]},
        fulltext=_jats_fulltext(xml=lower),
    )
    article = _article(_run(XIAP, fake), 1)
    (figure,) = _evidence(article, "figure_caption")
    assert figure["matched_forms"] == ["Q197*"] and figure["matched_texts"] == ["q197*"]


def test_a_form_is_not_matched_inside_a_longer_notation():
    nearby = JATS.replace(
        "The variant list is given in Table 1 and Table 2.",
        "The variant c.1589C>T and Q1970X were absent.",
    )
    fake = FakeEuropePMC(
        {"AND Q197*": [_record(1, pmcid="PMC90000001")]},
        fulltext=_jats_fulltext(xml=nearby),
    )
    article = _article(_run(XIAP, fake), 1)
    paragraph = [e for e in _evidence(article, "body") if "were absent" in e["text"]]
    assert paragraph == []
    # The other units still match, so the article is read, not skipped.
    assert article["fulltext"]["outcome"] == "variant_found"


# ---------------------------------------------------------------------------
# the search helper and the registration
# ---------------------------------------------------------------------------


def test_search_without_lite_makes_one_request_and_reads_the_journal_from_core():
    tool = EuropePMCTool({"name": "EuropePMC_search_articles"})
    for lite in (True, False):
        fake = FakeEuropePMC({"XIAP": [_record(1)]})
        with patch("tooluniverse.europe_pmc_tool.request_with_retry", side_effect=fake):
            articles, hits = tool._search("XIAP", 1, lite=lite)
        assert hits == 1 and articles[0]["title"] == "Article 1"
        assert [p["resultType"] for _, p in fake.calls] == (
            ["core", "lite"] if lite else ["core"]
        )
        assert articles[0]["journal"] == ("Lite J" if lite else "J Med")
    # The default is unchanged for every existing Europe PMC tool: two requests.
    fake = FakeEuropePMC({"XIAP": [_record(1)]})
    with patch("tooluniverse.europe_pmc_tool.request_with_retry", side_effect=fake):
        EuropePMCTool({"name": "EuropePMC_search_articles"})._search("XIAP", 1)
    assert [p["resultType"] for _, p in fake.calls] == ["core", "lite"]


def _config():
    tools = json.loads(CONFIG.read_text())
    return next(t for t in tools if t["name"] == TOOL_NAME)


def test_registration_names_the_class_and_its_required_inputs():
    config = _config()
    assert config["type"] == "ACMGSearchVariantLiteratureTool"
    parameter = config["parameter"]
    assert parameter["additionalProperties"] is False
    assert parameter["required"] == ["gene"]
    assert set(parameter["properties"]) == {
        "gene",
        "gene_aliases",
        "coding_hgvs",
        "protein_hgvs",
        "candidate_pmids",
        "max_results",
        "max_fulltext_scans",
        "specific_page_size",
        "broader_page_size",
        "window_chars",
        "max_snippets_per_article",
    }
    assert parameter["properties"]["max_results"]["default"] == 25
    assert parameter["properties"]["broader_page_size"]["default"] == 25
    assert "XIAP" in config["description"] and "BIRC4" in config["description"]
    assert "does not" in config["description"]


def test_the_success_payload_validates_against_the_return_schema():
    jsonschema = pytest.importorskip("jsonschema")
    records = {
        f"PMC{i}": {"fullTextXML": _xml(JATS.replace("PMC90000001", f"PMC{i}"))}
        for i in (1,)
    }
    fake = FakeEuropePMC(
        dict(_mixed_search(), **{"EXT_ID:9 AND SRC:MED": [_record(9, oa="N")]}),
        fulltext=records,
    )
    result = _run(dict(XIAP, candidate_pmids=["9"]), fake)
    errors = list(
        jsonschema.Draft7Validator(_config()["return_schema"]).iter_errors(result)
    )
    assert errors == []


def test_the_return_schema_covers_the_tool_error_and_the_framework_envelope():
    jsonschema = pytest.importorskip("jsonschema")
    from tooluniverse.exceptions import ToolError
    from tooluniverse.execute_function import ToolUniverse

    schema = _config()["return_schema"]
    validator = jsonschema.Draft7Validator(schema)
    envelope = ToolUniverse._create_dual_format_error(
        ToolUniverse.__new__(ToolUniverse), ToolError("upstream returned HTTP 500")
    )
    assert validator.is_valid(envelope)
    assert validator.is_valid(
        {"status": "error", "error": "`gene` is required.", "retryable": False}
    )
    all_failed = _run(XIAP, FakeEuropePMC(default_status=503))
    assert validator.is_valid(all_failed)
    success_only = jsonschema.Draft7Validator(schema["oneOf"][0])
    assert not success_only.is_valid(envelope)
    assert not success_only.is_valid(
        {"status": "success", "data": {"articles": "none"}, "metadata": {}}
    )


# ---------------------------------------------------------------------------
# pure helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "notation, forms",
    [
        ("p.Gln197Ter", PROTEIN_FORMS),
        ("Q197X", PROTEIN_FORMS),
        ("p.Gln197*", PROTEIN_FORMS),
        ("(P.Gln197Ter)", PROTEIN_FORMS),
        ("p.Gly12Val", ["Gly12Val", "p.Gly12Val", "G12V", "p.G12V", "G12*", "Gly12*"]),
        (
            "p.Gln197del",
            ["Gln197del", "p.Gln197del", "Q197del", "p.Q197del", "Q197*", "Gln197*"],
        ),
        (
            "p.Arg1733Terfs*17",
            [
                "Arg1733Terfs*17",
                "p.Arg1733Terfs*17",
                "R1733Xfs*17",
                "p.R1733Xfs*17",
                "R1733*",
                "Arg1733*",
            ],
        ),
    ],
)
def test_protein_notations_derive_their_search_forms(notation, forms):
    result = derive_variant_forms({"protein": [notation], "coding": []})
    assert result["protein"] == forms
    assert result["coding"] == []
    assert result["notes"] == []


def test_coding_notations_drop_the_transcript_and_add_nucleotide_only_forms():
    result = derive_variant_forms({"protein": [], "coding": ["NM_001167.5:c.589C>T"]})
    assert result["coding"] == CODING_FORMS
    result = derive_variant_forms(
        {"protein": [], "coding": ["c.589_591del", "g.123254098C>T"]}
    )
    assert result["coding"] == [
        "c.589_591del",
        "589_591del",
        "g.123254098C>T",
        "123254098C>T",
        "C123254098T",
    ]


def test_an_unrecognised_notation_is_still_searched_as_a_phrase_and_named():
    result = derive_variant_forms({"protein": ["not an hgvs"], "coding": []})
    assert result["protein"] == ["not an hgvs"]
    assert result["notes"] and "not an hgvs" in result["notes"][0]


def test_forms_are_capped_per_notation_class():
    notations = [f"p.Ala{i}Val" for i in range(1, 6)]
    result = derive_variant_forms({"protein": notations, "coding": []})
    assert len(result["protein"]) == 12
    assert any("12" in note for note in result["notes"])


@pytest.mark.parametrize(
    "value, expected",
    [
        (
            ["123", "PMID: 456", "PMC789", 321],
            [("123", "pmid"), ("456", "pmid"), ("PMC789", "pmcid"), ("321", "pmid")],
        ),
        ([], []),
    ],
)
def test_pmids_are_normalised(value, expected):
    ids, error = normalize_pmids(value)
    assert error is None
    assert [(i["id"], i["kind"]) for i in ids] == expected


def test_a_malformed_pmid_is_an_error_naming_it():
    ids, error = normalize_pmids(["123", "12ab"])
    assert ids == [] and "candidate_pmids[1]" in error and "12ab" in error


def test_gene_terms_sanitize_and_deduplicate_case_insensitively():
    terms, note, notes = gene_terms("TSC2", ["tsc2", "LAM", "L;AM", ""])
    assert terms == ["TSC2", "LAM"] and note is None
    assert len(notes) == 2
    terms, note, _ = gene_terms("xiap", [])
    assert terms == ["xiap", "BIRC4"] and note is not None
    terms, _, _ = gene_terms("  ;  ", [])
    assert terms == []
