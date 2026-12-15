"""PubMed_search_articles: `query_mode`, and a zero that says what it is.

Measured live on 2026-12-14 against esearch.fcgi: the five-word query

    ATP1A3 truncating variant loss-of-function phenotype

returned 0 articles while `ATP1A3 truncating` returned 4. PubMed ANDs every
bare word, so a natural-language question about a variant matches nothing, and
the tool answered `{"data": [], "total": 0}` -- which reads as "no such
literature". Nothing in the response said the query was the problem, or what
to try instead.

`query_mode` now states what was sent, and a search reports whether it may be
over-constrained:

* `auto` (the default) groups each known bare word of a plain keyword query
  with its synonyms, in place. The original word stays the first alternative
  of its group, so a group matches at least what the bare word matched: the
  rewrite can only widen a search.
* A query carrying PubMed syntax -- a quoted phrase, a Boolean operator, a
  `[field]` tag -- is sent as written. No quote is removed, nothing is
  grouped inside it.
* `exact` sends any query untouched.
* Every search returns `submitted_query`, `effective_query`, `executed_query`
  (null when NCBI wrote no translation), `warnings`, `suggested_queries` and
  `possible_overconstraint`, beside the keys it already returned.

Nothing here makes a request: the esearch payload is mocked, and the summary
fetch is stubbed. The functions that decide the `term` are pure and are
tested directly.
"""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from tooluniverse.pubmed_tool import (
    _SYNONYM_GROUPS,
    PubMedRESTTool,
    _without_phrases,
    build_effective_query,
    is_simple_query,
    suggest_relaxed_queries,
)

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
SRC = REPO / "src" / "tooluniverse"

FIVE_WORDS = "ATP1A3 truncating variant loss-of-function phenotype"
GROUPED = (
    "ATP1A3 (truncating OR truncated OR truncation) "
    "(variant OR variants OR mutation OR mutations) "
    "loss of function (phenotype OR phenotypes OR phenotypic)"
)

ARTICLE = {"pmid": "1", "title": "An article", "authors": [], "url": "u"}

# Shapes of `esearchresult`, built here rather than recorded: only the keys
# the tool reads are set. `count` and `idlist` are whatever the case needs.
NO_ALTERATION = {"warninglist": None, "errorlist": None}
ZERO_TRANSLATION = (
    "atp1a3[All Fields] AND (truncating[All Fields] OR truncated[All Fields])"
)


def _run(esearch_result, arguments):
    """Run PubMed_search_articles against a mocked esearch, and report the
    parameters that were actually sent."""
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
    response = MagicMock()
    response.status_code = 200
    response.url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
    response.json.return_value = {"esearchresult": esearch_result}
    sent = {}

    def fake_request(session, method, url, *, params=None, **kwargs):
        sent.update(params or {})
        return response

    with (
        patch.object(tool, "_enforce_rate_limit"),
        patch.object(
            tool,
            "_fetch_summaries",
            return_value={"status": "success", "data": [dict(ARTICLE)]},
        ),
        patch("tooluniverse.pubmed_tool.request_with_retry", side_effect=fake_request),
    ):
        result = tool.run(arguments)
    return result, sent


# --- auto: known synonyms, grouped in place -----------------------------------


def test_auto_groups_each_known_word_and_leaves_every_other_word():
    assert build_effective_query(FIVE_WORDS) == GROUPED


def test_auto_is_the_default():
    grouped = build_effective_query(FIVE_WORDS)

    assert build_effective_query(FIVE_WORDS, "auto") == grouped
    assert build_effective_query(FIVE_WORDS, None) == grouped
    assert build_effective_query(FIVE_WORDS, "") == grouped


def test_a_word_outside_the_table_is_not_touched():
    """The fix that spaces a hyphenated compound (Fix-R9C-1) still applies,
    and a word with no known synonym is sent as it was."""
    query = "CYP3A5-guided tacrolimus dosing kidney transplant"

    assert build_effective_query(query) == query.replace("-", " ")


def test_the_typed_word_keeps_its_place_and_spelling():
    assert build_effective_query("Nonsense Truncating") == (
        "Nonsense (Truncating OR truncated OR truncation)"
    )


@pytest.mark.parametrize(
    "word", ["truncating", "variant", "pathogenic", "allele", "disorder"]
)
def test_every_group_starts_with_the_original_word(word):
    """The property that makes grouping safe: a group can only match what the
    bare word matched, plus more."""
    effective = build_effective_query(f"XYZ {word} ABC")

    group = "(" + " OR ".join((word, *_SYNONYM_GROUPS[word])) + ")"
    # In place, with the typed word first, and its neighbours untouched.
    assert effective == f"XYZ {group} ABC"
    assert group.startswith("(" + word + " OR ")


def test_the_synonym_table_is_small_symmetric_and_single_worded():
    assert len(_SYNONYM_GROUPS) <= 25
    for word, synonyms in _SYNONYM_GROUPS.items():
        assert word.isalnum() and word.islower(), word
        assert word not in synonyms, word
        for synonym in synonyms:
            # One bare word each: a phrase or a hyphenated compound is never
            # grouped, because a multi-word group cannot be written so that
            # it provably keeps what the bare words matched.
            assert synonym.isalnum() and synonym.islower(), (word, synonym)
            # Whichever form the caller used, the group is the same set.
            assert word in _SYNONYM_GROUPS[synonym], (word, synonym)


# --- a query with syntax is sent as written ----------------------------------


@pytest.mark.parametrize(
    "query",
    [
        '"JAK2 V617F thrombosis unicornwombatxyz"',
        '"loss-of-function" AND BRCA1',
        "BRCA1 AND mutation[tiab]",
        "retrocaval ureter[ti] AND laparoscopic",
        "p53[NotARealField]",
        "BRCA1 AND (p53 OR BRCA2)",
        "aspirin[Title] AND kabuki[Title] AND telomere[Title]",
    ],
)
def test_auto_never_rewrites_a_quoted_phrase_an_operator_or_a_field(query):
    """A quoted hyphen stays quoted and hyphenated; a word beside an operator
    or inside a field tag is not grouped."""
    assert build_effective_query(query) == query


def test_complex_boolean_and_fielded_queries_keep_hyphens_intact():
    """Complex Boolean/fielded expressions and quotes stay completely intact,
    including hyphens."""
    for query in (
        "COVID-19 AND vaccine",
        "loss-of-function[tiab] AND ATP1A3[tiab]",
        '"loss-of-function" AND COVID-19[Title]',
    ):
        assert build_effective_query(query) == query


@pytest.mark.parametrize(
    "query",
    [
        "cancer research",
        "COVID-19",
        "KMT2D 16342",
        "Kabuki syndrome KMT2D Chinese cohort mutation spectrum",
        "Alzheimer's disease",
    ],
)
def test_plain_keywords_are_simple(query):
    assert is_simple_query(query)


@pytest.mark.parametrize(
    "query",
    [
        "",
        '"a quoted phrase"',
        "KMT2D AND Kabuki",
        "p53[NotARealField]",
        "retrocaval ureter[ti]",
        "(a OR b)",
        "BRCA1 AND (",
        "cancer*",
        "2018:2024[dp]",
        "a AND b",
        "p.Val600Glu",
    ],
    ids=[
        "empty",
        "quoted",
        "boolean",
        "field-tag",
        "field-tag-bare",
        "parentheses",
        "stray-operator",
        "wildcard",
        "range",
        "lowercase-and",
        "hgvs",
    ],
)
def test_any_syntax_makes_a_query_ineligible_for_grouping(query):
    assert not is_simple_query(query)


# --- exact --------------------------------------------------------------------


@pytest.mark.parametrize(
    "query", [FIVE_WORDS, '"loss-of-function" AND BRCA1', "COVID-19 AND vaccine"]
)
def test_exact_sends_the_query_untouched(query):
    assert build_effective_query(query, "exact") == query


def test_exact_is_not_case_sensitive():
    assert build_effective_query(FIVE_WORDS, " Exact ") == FIVE_WORDS


@pytest.mark.parametrize("mode", ["fuzzy", "AUTO2", 3, True, []])
def test_an_unreadable_query_mode_is_an_error_not_a_fallback(mode):
    """Dropping to a mode the caller did not choose would be a silent
    downgrade."""
    with pytest.raises(ValueError, match="query_mode must be 'auto' or 'exact'"):
        build_effective_query("cancer", mode)


def test_a_non_string_query_is_refused_with_its_type():
    with pytest.raises(ValueError, match="query must be a string, got int"):
        build_effective_query(42)


# --- what the metadata reports ------------------------------------------------


def test_a_hit_reports_what_was_submitted_sent_and_run():
    result, sent = _run(
        {"idlist": ["1"], "count": "4", "querytranslation": ZERO_TRANSLATION}
        | NO_ALTERATION,
        {"query": FIVE_WORDS},
    )

    assert result["status"] == "success"
    # What was sent is what the metadata says was sent.
    assert sent["term"] == GROUPED
    metadata = result["metadata"]
    assert metadata["submitted_query"] == FIVE_WORDS
    assert metadata["effective_query"] == GROUPED
    # What ran is NCBI's record, not a reconstruction of it.
    assert metadata["executed_query"] == ZERO_TRANSLATION
    assert metadata["warnings"] == []
    assert metadata["suggested_queries"] == []
    assert metadata["possible_overconstraint"] is False
    # The keys that were already published are unchanged.
    assert metadata["query"] == FIVE_WORDS
    assert metadata["count"] == 1
    assert metadata["total"] == 4
    assert metadata["source"] == "PubMed"


def test_a_query_left_alone_reports_the_same_text_twice():
    query = "KMT2D AND Kabuki"

    result, sent = _run(
        {"idlist": ["1"], "count": "342", "querytranslation": "kmt2d[All Fields]"}
        | NO_ALTERATION,
        {"query": query},
    )

    assert sent["term"] == query
    assert result["metadata"]["submitted_query"] == query
    assert result["metadata"]["effective_query"] == query


def test_exact_mode_reaches_the_request():
    result, sent = _run(
        {"idlist": ["1"], "count": "4", "querytranslation": ZERO_TRANSLATION}
        | NO_ALTERATION,
        {"query": FIVE_WORDS, "query_mode": "exact"},
    )

    assert sent["term"] == FIVE_WORDS
    assert result["metadata"]["effective_query"] == FIVE_WORDS


def test_a_missing_translation_is_reported_as_null_not_omitted():
    result, _ = _run({"idlist": ["1"], "count": "4"}, {"query": FIVE_WORDS})

    assert "executed_query" in result["metadata"]
    assert result["metadata"]["executed_query"] is None


def test_an_unreadable_query_mode_fails_before_any_request_is_made():
    result, sent = _run(
        {"idlist": [], "count": "0"}, {"query": "cancer", "query_mode": "fuzzy"}
    )

    assert result["status"] == "error"
    assert "query_mode must be 'auto' or 'exact'" in result["error"]
    assert sent == {}


# --- a zero says it may be the query ------------------------------------------


def test_the_regression_zero_is_flagged_and_comes_with_broader_queries():
    result, _ = _run(
        {
            "idlist": [],
            "count": "0",
            "querytranslation": ZERO_TRANSLATION,
            "warninglist": {
                "phrasesignored": [],
                "quotedphrasesnotfound": [],
                "outputmessages": ["No items found."],
            },
            "errorlist": None,
        },
        {"query": FIVE_WORDS},
    )

    assert result["status"] == "success"
    assert result["data"] == []
    metadata = result["metadata"]
    assert metadata["total"] == 0
    assert metadata["possible_overconstraint"] is True
    # PubMed ran it as asked: an empty index for it is not an alteration.
    assert "query_not_executed_as_submitted" not in metadata
    assert "warning" not in metadata
    # The leading concepts, longest first, each dropping one constraint.
    assert metadata["suggested_queries"] == [
        "ATP1A3 truncating",
        "ATP1A3 truncating variant",
    ]
    assert any("no articles" in note for note in metadata["warnings"])
    assert any("ATP1A3 truncating" in note for note in metadata["warnings"])


def test_a_two_word_zero_suggests_its_first_word():
    result, _ = _run(
        {"idlist": [], "count": "0", "querytranslation": "kmt2d[All Fields]"}
        | NO_ALTERATION,
        {"query": "KMT2D 16342"},
    )

    assert result["metadata"]["possible_overconstraint"] is True
    assert result["metadata"]["suggested_queries"] == ["KMT2D"]


def test_field_tags_are_suggested_off_an_empty_search():
    query = (
        "aspirin[Title] AND kabuki[Title] AND telomere[Title] AND "
        "caffeine[Title] AND insulin[Title]"
    )

    result, _ = _run({"idlist": [], "count": "0"} | NO_ALTERATION, {"query": query})

    assert result["metadata"]["possible_overconstraint"] is True
    assert result["metadata"]["suggested_queries"] == [
        "aspirin AND kabuki AND telomere AND caffeine AND insulin",
        "aspirin[Title] AND kabuki[Title]",
        "aspirin[Title] AND kabuki[Title] AND telomere[Title]",
    ]


def test_a_date_range_is_named_when_it_narrows_an_empty_search():
    result, _ = _run(
        {"idlist": [], "count": "0"} | NO_ALTERATION,
        {"query": FIVE_WORDS, "mindate": "2024/01/01", "maxdate": "2024/12/31"},
    )

    notes = result["metadata"]["warnings"]

    assert any("date range" in note for note in notes)
    assert "2024/01/01" in next(note for note in notes if "date range" in note)


def test_a_dropped_quoted_phrase_is_flagged_even_when_hits_remain():
    """The phrase was tighter than the index: PubMed dropped it and answered
    a broader query, so the hits are not for what was asked."""
    query = '"JAK2 V617F thrombosis unicornwombatxyz"'
    result, sent = _run(
        {
            "idlist": ["1"],
            "count": "540",
            "querytranslation": "jak2[All Fields] AND v617f[All Fields]",
            "warninglist": {"quotedphrasesnotfound": [query]},
        },
        {"query": query},
    )

    # The phrase was sent exactly as written, quotes and all.
    assert sent["term"] == query
    metadata = result["metadata"]
    assert metadata["total"] == 540
    assert metadata["possible_overconstraint"] is True
    assert any("too restrictive" in note for note in metadata["warnings"])
    # Relaxing a phrase to its bare words.
    assert metadata["suggested_queries"] == ["JAK2 V617F thrombosis unicornwombatxyz"]
    # The disclosure that was already published is still there.
    assert metadata["query_not_executed_as_submitted"] is True
    assert metadata["quoted_phrases_not_found"] == [query]
    assert "BROADER" in metadata["warning"]


# --- the suggestions themselves -----------------------------------------------


def test_a_query_with_or_is_not_shortened():
    """Dropping a concept from an OR is not reliably a widening."""
    query = "(breast cancer[Title] OR lung cancer[Title]) AND smoking"

    assert suggest_relaxed_queries(query) == [
        "(breast cancer OR lung cancer) AND smoking"
    ]


def test_a_single_concept_offers_nothing():
    for query in ("KMT2D", '"unicornwombatxyz"', "cancer"):
        assert suggest_relaxed_queries(query) == []


def test_suggestions_are_capped_and_never_repeat_the_query():
    suggestions = suggest_relaxed_queries(
        "a1 AND b2 AND c3 AND d4 AND e5 AND f6 AND g7 AND h8"
    )

    assert len(suggestions) <= 4
    assert all(
        "a1 AND b2 AND c3 AND d4 AND e5 AND f6 AND g7 AND h8" != s for s in suggestions
    )


# --- an unmatched phrase is the named constraint -----------------------------


def test_an_unmatched_phrase_is_suggested_unquoted_while_hits_remain():
    assert suggest_relaxed_queries(
        '"no such phrase" AND p53', ['"no such phrase"'], hits_remain=True
    ) == ["no such phrase AND p53"]


def test_an_unmatched_phrase_is_never_suggested_on_its_own():
    """Dropping the other concept would leave the one phrase the index has
    just rejected -- narrower than the query, and certain to be empty."""
    suggestions = suggest_relaxed_queries(
        '"no such phrase" AND p53', ['"no such phrase"']
    )

    assert '"no such phrase"' not in suggestions
    assert "no such phrase" not in suggestions
    assert suggestions == ["no such phrase AND p53"]


def test_nothing_found_beyond_the_phrase_shortens_what_pubmed_already_ran():
    """PubMed dropped the phrase, ran the rest and got nothing, so the rest is
    offered shortened rather than again as it stands."""
    suggestions = suggest_relaxed_queries(
        '"no such phrase" AND BRCA1 AND diabetes AND cohort', ['"no such phrase"']
    )

    assert suggestions == [
        "no such phrase AND BRCA1 AND diabetes AND cohort",
        "BRCA1 AND diabetes",
    ]


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ('"no such phrase" AND p53', "p53"),
        ('p53 AND "no such phrase"', "p53"),
        ('A AND "no such phrase" AND B', "A AND B"),
        ('"no such phrase" AND A AND B', "A AND B"),
        ('"no such phrase"', ""),
    ],
)
def test_removing_a_phrase_leaves_no_dangling_conjunction(query, expected):
    assert _without_phrases(query, ['"no such phrase"']) == expected


# --- the catalogue entry ------------------------------------------------------


def _config():
    entries = json.loads(
        (SRC / "data" / "pubmed_tools.json").read_text(encoding="utf-8")
    )
    return next(e for e in entries if e["name"] == "PubMed_search_articles")


def test_query_mode_is_declared_with_auto_as_the_default():
    props = _config()["parameter"]["properties"]

    assert props["query_mode"]["enum"] == ["auto", "exact"]
    assert props["query_mode"]["default"] == "auto"
    # `query` is the only required parameter still.
    assert _config()["parameter"]["required"] == ["query"]


def test_the_schema_rejects_an_unreadable_mode_and_accepts_both():
    jsonschema = pytest.importorskip("jsonschema")
    validator = jsonschema.Draft202012Validator(_config()["parameter"])

    assert not list(validator.iter_errors({"query": "cancer"}))
    assert not list(validator.iter_errors({"query": "cancer", "query_mode": "exact"}))
    assert list(validator.iter_errors({"query": "cancer", "query_mode": "fuzzy"}))


def test_the_description_names_every_new_key_and_what_the_flag_means():
    description = _config()["description"]

    for key in (
        "submitted_query",
        "effective_query",
        "executed_query",
        "warnings",
        "suggested_queries",
        "possible_overconstraint",
    ):
        assert f"metadata.{key}" in description, key
    assert "query_mode" in description
    # The two statements the brief was written for.
    assert "not as absence of literature" in description
    assert "exact" in description
