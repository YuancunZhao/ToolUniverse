"""Live: PubMed_search_articles reports the query PubMed really ran.

The recorded responses and the measurements are in tests/fixtures/pubmed_esearch/;
the offline tests are in tests/unit/test_pubmed_executed_query_disclosed.py. These
check that NCBI still answers in that shape. None asserts a hit count: the index
grows, and the count is not what is being tested.
"""

import pytest

from tooluniverse import ToolUniverse

pytestmark = pytest.mark.network


@pytest.fixture(scope="module")
def tu():
    t = ToolUniverse()
    t.load_tools()
    return t


def _run(tu, query):
    return tu.run_one_function(
        {"name": "PubMed_search_articles", "arguments": {"query": query, "limit": 2}}
    )


def test_ordinary_hit_reports_the_executed_query(tu):
    result = _run(tu, "KMT2D AND Kabuki")

    assert result["status"] == "success"
    metadata = result["metadata"]
    assert metadata["query"] == "KMT2D AND Kabuki"
    # PubMed's Automatic Term Mapping expands the bare gene symbol.
    assert '"Kabuki"[All Fields]' in metadata["executed_query"]
    # The keys every search carries are all present; an unaltered hit adds
    # no disclosure key on top of them.
    assert {
        "count",
        "total",
        "query",
        "source",
        "submitted_query",
        "effective_query",
        "executed_query",
        "warnings",
        "suggested_queries",
        "possible_overconstraint",
    } <= set(metadata)
    assert not {"warning", "query_not_executed_as_submitted"} & set(metadata)


def test_a_valid_zero_reports_the_executed_query_and_no_warning(tu):
    result = _run(
        tu,
        "aspirin[Title] AND kabuki[Title] AND telomere[Title] AND "
        "caffeine[Title] AND insulin[Title]",
    )

    assert result["status"] == "success"
    metadata = result["metadata"]
    assert "executed_query" in metadata
    # PubMed ran it as asked; an empty index for it is not an alteration.
    assert "query_not_executed_as_submitted" not in metadata
    assert "warning" not in metadata


def test_an_empty_query_is_an_error_not_an_empty_search(tu):
    """NCBI answers `Empty term and query_key - nothing todo` with no count.

    The tool read `count` as its default and used to return `total: 0`.
    """
    result = _run(tu, "")

    assert result["status"] == "error"
    assert "Empty term" in result["error"]
    assert "metadata" not in result
