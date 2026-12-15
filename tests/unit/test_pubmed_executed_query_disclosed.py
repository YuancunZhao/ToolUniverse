"""PubMed_search_articles must report the query PubMed really ran.

PubMed does not run the text it is given. It maps each free word to MeSH
terms and synonyms, drops terms it cannot match, and ignores tags it does not
recognise, then returns the records that widened or narrowed query matched. It
writes the result down on every response, in `esearchresult.querytranslation`.
The tool read that field only when NCBI also listed a dropped term, so an
ordinary search, and every empty one, came back with `metadata.query` holding
the submitted text and nothing at all holding the executed one.

Measured live on 2026-12-02 against esearch.fcgi; the responses are recorded
under `tests/fixtures/pubmed_esearch/` and the tests below read them from
there, so nothing here depends on what the index holds today::

    term "KMT2D AND Kabuki"
      count 342   errorlist null
      querytranslation ("kmt2d protein human"[Supplementary Concept] OR
                        ... OR "kmt2d"[All Fields]) AND "Kabuki"[All Fields]

    term "KMT2D 16342"
      count 0      errorlist null
      querytranslation (... OR "kmt2d"[All Fields]) AND "16342"[All Fields]

    term "p53[NotARealField]"
      count 133681 errorlist {"phrasesnotfound": [], "fieldsnotfound": []}
      querytranslation "p53"[All Fields]

    term ""  (and any other server-side failure)
      esearchresult {"ERROR": "Empty term and query_key - nothing todo"}
      no count, idlist or querytranslation key at all

The first three came back as `{"count": 0, "total": N, "query": <submitted>,
"source": "PubMed"}`. A reader of the second could not tell an index that lacks
the paper from a query that asked for something else, and a reader of the third
was not told the field restriction had been dropped, because NCBI left
`fieldsnotfound` empty. The fourth came back as an ordinary empty search,
`status: success` and `total: 0`, because the tool looked for `ERROR` at the
top of the response and NCBI puts it inside `esearchresult`.

KMT2D is the sample the gap was found on, not a case the code knows about; the
non-KMT2D rows above guard that the behaviour is PubMed's and not the gene's.

These tests drive the real `PubMedRESTTool.run` against recorded payloads, with
the HTTP call and the summary fetch mocked, so no request is made.
"""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tooluniverse.ncbi_eutils_tool import esearch_query_disclosure
from tooluniverse.pubmed_tool import PubMedRESTTool

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
FIXTURES = REPO / "tests" / "fixtures" / "pubmed_esearch"
SRC = REPO / "src" / "tooluniverse"
OPT_IN = "always_report_executed_query"

_BASE_KEYS = {"count", "total", "query", "source"}

# Published on every article search, hit or miss. The last six arrived with
# `query_mode`: what was submitted, what was sent, what PubMed ran, and
# whether the query may be over-constrained. `executed_query` is among them,
# so it is now present -- as null -- even when NCBI wrote no translation.
_ALWAYS_PRESENT = _BASE_KEYS | {
    "submitted_query",
    "effective_query",
    "executed_query",
    "warnings",
    "suggested_queries",
    "possible_overconstraint",
}

# As `PubMedRESTTool._fetch_summaries` builds one from an esummary record.
ARTICLE = {
    "pmid": "43069355",
    "title": "A real article",
    "authors": ["Slavotinek A"],
    "author_count": 1,
    "authors_truncated": False,
    "journal": "NPJ Genomic Medicine",
    "pub_date": "2023",
    "pub_year": "2023",
    "doi": "10.1038/s41525-023-00353-0",
    "pmcid": "PMC10220040",
    "article_type": "Journal Article",
    "url": "https://pubmed.ncbi.nlm.nih.gov/43069355/",
    "doi_url": "https://doi.org/10.1038/s41525-023-00353-0",
    "pmc_url": "https://www.ncbi.nlm.nih.gov/pmc/articles/PMC10220040/",
}


def _recorded(name, **replace):
    """The verbatim `esearchresult` of a recorded response, with fields replaced."""
    text = (FIXTURES / f"{name}.json").read_text(encoding="utf-8")
    result = json.loads(text)["esearchresult"]
    result.update(replace)
    return result


def _run(esearch_result, query, summaries=None, response=None):
    """Run PubMed_search_articles against a mocked esearch response."""
    tool = PubMedRESTTool(
        {
            "name": "PubMed_search_articles",
            "fields": {
                "endpoint": "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi",
                "db": "pubmed",
                "retmode": "json",
            },
        }
    )
    if response is None:
        response = MagicMock()
        response.status_code = 200
        response.url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
        response.json.return_value = {"esearchresult": esearch_result}
    with (
        patch.object(tool, "_enforce_rate_limit"),
        patch.object(
            tool,
            "_fetch_summaries",
            return_value=summaries or {"status": "success", "data": [dict(ARTICLE)]},
        ),
        patch("tooluniverse.pubmed_tool.request_with_retry", return_value=response),
    ):
        return tool.run({"query": query})


# --- the executed query reaches the caller -----------------------------------


def test_an_ordinary_hit_reports_the_executed_query():
    result = _run(_recorded("esearch_kmt2d_and_kabuki_hit"), query="KMT2D AND Kabuki")
    metadata = result["metadata"]

    assert result["status"] == "success"
    assert len(result["data"]) == 1
    # What ran is what NCBI wrote down, not a reconstruction of it.
    assert (
        metadata["executed_query"]
        == _recorded("esearch_kmt2d_and_kabuki_hit")["querytranslation"]
    )
    # The submitted text is still reported beside it, unchanged.
    assert metadata["query"] == "KMT2D AND Kabuki"


def test_an_ordinary_hit_shows_the_automatic_term_mapping():
    """PubMed's help page calls this Automatic Term Mapping: a bare gene symbol
    becomes a `[Supplementary Concept]` clause. The caller can now see it."""
    metadata = _run(
        _recorded("esearch_kmt2d_and_kabuki_hit"), query="KMT2D AND Kabuki"
    )["metadata"]

    assert '"kmt2d protein human"[Supplementary Concept]' in metadata["executed_query"]
    assert metadata["executed_query"] != metadata["query"]


def test_a_valid_zero_reports_the_executed_query():
    result = _run(
        _recorded("esearch_valid_zero_nonkmt2d"),
        query=(
            "aspirin[Title] AND kabuki[Title] AND telomere[Title] AND "
            "caffeine[Title] AND insulin[Title]"
        ),
    )

    assert result["status"] == "success"
    assert result["data"] == []
    assert result["metadata"]["total"] == 0
    assert (
        result["metadata"]["executed_query"]
        == _recorded("esearch_valid_zero_nonkmt2d")["querytranslation"]
    )


def test_the_zero_alone_does_not_claim_the_query_was_not_executed():
    """`No items found.` is on every empty search. It says the index is empty
    for this query, not that PubMed ran a different one (Fix-54A-2)."""
    metadata = _run(
        _recorded("esearch_valid_zero_nonkmt2d"), query="aspirin[Title] AND ..."
    )["metadata"]

    assert "query_not_executed_as_submitted" not in metadata
    assert "warning" not in metadata
    assert "ncbi_messages" not in metadata


@pytest.mark.parametrize(
    ("fixture", "submitted", "mapping"),
    [
        (
            "esearch_kmt2d_16342_zero",
            "KMT2D 16342",
            # The number was ANDed as a free-text term next to the gene.
            '"16342"[All Fields]',
        ),
        (
            "esearch_kabuki_long_query_zero",
            "Kabuki syndrome KMT2D Chinese cohort mutation spectrum",
            # Six concepts, each expanded, all ANDed.
            '"mutational"[All Fields]',
        ),
    ],
    ids=["kmt2d-16342", "kabuki-long-query"],
)
def test_the_regression_zeros_show_what_emptied_them(fixture, submitted, mapping):
    result = _run(_recorded(fixture), query=submitted)
    metadata = result["metadata"]

    assert result["status"] == "success"
    assert result["metadata"]["total"] == 0
    # NCBI ran both exactly as submitted, so neither is an alteration...
    assert "query_not_executed_as_submitted" not in metadata
    # ...and the executed query is what shows the caller how it was read.
    assert mapping in metadata["executed_query"]
    assert metadata["query"] == submitted


# --- additive, and only from a non-blank translation -------------------------


@pytest.mark.parametrize(
    ("fixture", "submitted", "overconstrained"),
    [
        ("esearch_kmt2d_and_kabuki_hit", "KMT2D AND Kabuki", False),
        ("esearch_valid_zero_nonkmt2d", "aspirin[Title] AND ...", True),
    ],
    ids=["hit", "valid-zero"],
)
def test_an_unaffected_response_carries_only_the_always_present_keys(
    fixture, submitted, overconstrained
):
    """NCBI altered neither query, so no disclosure key is added: an
    unaffected response carries exactly the keys every search carries."""
    metadata = _run(_recorded(fixture), query=submitted)["metadata"]

    assert set(metadata) == _ALWAYS_PRESENT
    assert "query_not_executed_as_submitted" not in metadata
    assert "warning" not in metadata
    assert metadata["possible_overconstraint"] is overconstrained
    if overconstrained:
        # A valid zero is flagged as possibly over-constrained, without
        # being called an alteration, and comes with broader queries to try.
        assert any("no articles" in note for note in metadata["warnings"])
        assert metadata["suggested_queries"]
    else:
        assert metadata["warnings"] == []
        assert metadata["suggested_queries"] == []


@pytest.mark.parametrize(
    "translation",
    ["", "   ", None, 7, ["kmt2d"]],
    ids=["empty", "whitespace", "null", "not-a-string", "list"],
)
def test_no_executed_query_without_a_nonblank_translation(translation):
    esearch_result = _recorded("esearch_kmt2d_and_kabuki_hit", querytranslation=None)
    if translation is None:
        esearch_result.pop("querytranslation")
    else:
        esearch_result["querytranslation"] = translation

    metadata = _run(esearch_result, query="KMT2D AND Kabuki")["metadata"]

    # A blank cannot be reported as the query that ran. The key is on every
    # search now, so it says so with null rather than by being absent.
    assert metadata["executed_query"] is None
    assert set(metadata) == _ALWAYS_PRESENT


# --- what NCBI reports only through the executed query -----------------------


def test_an_ignored_field_tag_is_visible_in_the_executed_query():
    """NCBI dropped `[NotARealField]` and left `fieldsnotfound` empty, so the
    term-and-field disclosure has nothing to read. The executed query does."""
    result = _run(
        _recorded("esearch_unknown_field_ignored"), query="p53[NotARealField]"
    )
    metadata = result["metadata"]

    assert metadata["executed_query"] == '"p53"[All Fields]'
    assert "NotARealField" not in metadata["executed_query"]
    assert metadata["query"] == "p53[NotARealField]"


# --- the warnings that already existed stay ----------------------------------


def test_a_dropped_term_keeps_its_warning_beside_the_executed_query():
    metadata = _run(
        _recorded("esearch_dropped_term_hits_remain"), query="zzqxv nonsense term"
    )["metadata"]

    assert metadata["query_not_executed_as_submitted"] is True
    assert metadata["terms_not_found"] == ["zzqxv"]
    assert "REMAINING terms" in metadata["warning"]
    assert (
        metadata["executed_query"]
        == _recorded("esearch_dropped_term_hits_remain")["querytranslation"]
    )
    assert "zzqxv" not in metadata["executed_query"]
    assert set(metadata) == _ALWAYS_PRESENT | {
        "terms_not_found",
        "query_not_executed_as_submitted",
        "warning",
    }
    # Hits remain, so the caller is told what was dropped (above) rather than
    # sent looking for a broader query: a dropped bare term is "no such term",
    # not a query that was too tight.
    assert metadata["possible_overconstraint"] is False


# --- an upstream error is not a valid empty search ---------------------------


@pytest.mark.parametrize(
    ("fixture", "reason"),
    [
        ("esearch_error_empty_term", "Empty term and query_key - nothing todo"),
        ("esearch_error_invalid_db", "Invalid db name specified: no_such_db"),
    ],
    ids=["empty-term", "invalid-db"],
)
def test_an_upstream_error_is_not_returned_as_an_empty_search(fixture, reason):
    result = _run(_recorded(fixture), query="")

    assert result["status"] == "error"
    # NCBI's own reason reaches the caller; a `total: 0` hid it.
    assert reason in result["error"]
    assert "metadata" not in result
    assert result.get("data") != []


def test_an_upstream_error_and_a_valid_zero_are_told_apart():
    empty = _run(_recorded("esearch_error_empty_term"), query="")
    zero = _run(
        _recorded("esearch_valid_zero_nonkmt2d"), query="aspirin[Title] AND ..."
    )

    assert (empty["status"], zero["status"]) == ("error", "success")
    assert zero["data"] == [] and "executed_query" in zero["metadata"]
    assert "executed_query" not in json.dumps(empty)


# --- the other eutils consumers are untouched --------------------------------


@pytest.mark.parametrize(
    "fixture", ["esearch_kmt2d_and_kabuki_hit", "esearch_valid_zero_nonkmt2d"]
)
def test_the_shared_helper_stays_silent_by_default(fixture):
    """Six other modules nest this helper's result under `query_disclosure`.
    Their responses must not gain a key, so the default is unchanged."""
    assert esearch_query_disclosure(_recorded(fixture), source="MedGen") == {}


def test_the_shared_helper_adds_the_executed_query_only_on_request():
    recorded = _recorded("esearch_kmt2d_and_kabuki_hit")

    assert esearch_query_disclosure(recorded, source="nuccore", **{OPT_IN: True}) == {
        "executed_query": recorded["querytranslation"]
    }


@pytest.mark.parametrize(
    "translation",
    ["", "   ", None, 7, ["kmt2d"]],
    ids=["empty", "whitespace", "null", "not-a-string", "list"],
)
def test_the_opt_in_adds_nothing_without_a_nonblank_translation(translation):
    recorded = _recorded("esearch_kmt2d_and_kabuki_hit", querytranslation=None)
    if translation is None:
        recorded.pop("querytranslation")
    else:
        recorded["querytranslation"] = translation

    assert esearch_query_disclosure(recorded, source="nuccore", **{OPT_IN: True}) == {}


def test_only_pubmed_opts_in():
    """The modules that do not opt in keep the default, and PubMed asks."""
    consumers = [
        SRC / name
        for name in (
            "epigenomics_tool.py",
            "medgen_tool.py",
            "ncbi_nucleotide_tool.py",
            "ncbi_sra_tool.py",
            "sra_tool.py",
        )
    ]

    for path in consumers:
        assert OPT_IN not in path.read_text(encoding="utf-8"), path.name
    assert OPT_IN in (SRC / "pubmed_tool.py").read_text(encoding="utf-8")


# --- the fix is PubMed's, not the sample gene's ------------------------------


@pytest.mark.parametrize(
    "module", ["pubmed_tool.py", "ncbi_eutils_tool.py", "europe_pmc_tool.py"]
)
def test_no_gene_name_is_special_cased(module):
    source = (SRC / module).read_text(encoding="utf-8")

    for word in ("KMT2D", "Kabuki", "kabuki"):
        assert word not in source, f"{module} names {word}"


# --- the catalogue entry -----------------------------------------------------


def _config():
    entries = json.loads(
        (SRC / "data" / "pubmed_tools.json").read_text(encoding="utf-8")
    )
    return next(e for e in entries if e["name"] == "PubMed_search_articles")


def test_the_description_tells_the_caller_where_to_find_the_executed_query():
    description = _config()["description"]

    assert "metadata.executed_query" in description
    assert "metadata.query" in description


@pytest.mark.parametrize(
    ("shape", "article"),
    [
        ("ordinary", dict(ARTICLE)),
        ("partial", dict(ARTICLE, partial=True, warning="summary missing for PMID")),
    ],
    ids=["ordinary", "flagged-partial"],
)
def test_a_parsed_article_validates_against_exactly_one_branch(shape, article):
    """Every article carries `author_count`; a stub never does. That is the
    line between the two array branches, and without it an article flagged
    `partial` matched both and the tool's own payload failed its schema."""
    jsonschema = pytest.importorskip("jsonschema")

    matches = [
        i
        for i, branch in enumerate(_config()["return_schema"]["oneOf"])
        if not list(jsonschema.Draft202012Validator(branch).iter_errors([article]))
    ]

    assert matches == [0]


def test_a_stub_validates_against_exactly_one_branch():
    jsonschema = pytest.importorskip("jsonschema")
    # As `PubMedRESTTool.run` builds one when every summary fetch failed.
    stub = {
        "pmid": "43069355",
        "title": None,
        "authors": [],
        "journal": None,
        "pub_date": None,
        "pub_year": None,
        "doi": None,
        "pmcid": None,
        "article_type": None,
        "url": "https://pubmed.ncbi.nlm.nih.gov/43069355/",
        "partial": True,
        "warning": "Batch summary fetch failed (HTTP 500) for 3 PMIDs",
    }

    matches = [
        i
        for i, branch in enumerate(_config()["return_schema"]["oneOf"])
        if not list(jsonschema.Draft202012Validator(branch).iter_errors([stub]))
    ]

    assert matches == [1]
