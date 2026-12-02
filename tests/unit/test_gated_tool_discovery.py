"""Regression guard for Fix-R13D-1: a tool with unmet `required_api_keys`
(e.g. USPTO tools needing USPTO_API_KEY) is dropped from `all_tool_dict`
entirely during loading -- correct for keeping an agent's active tool list
clean -- but that made `tu grep`/`tu info` report such tools as flatly
nonexistent, contradicting `tu run`'s own "requires API key(s) not set"
message for the exact same tool name. Confirmed live: `tu grep uspto` and
`tu info get_patent_overview_by_text_query` both looked identical to "no
such tool", even though the tool exists, is correctly registered, and just
needs an env var set.

These tests cover the three layers of the fix:
  - GetToolInfoTool._not_found_error / GrepToolsTool.run: surface
    `_excluded_api_key_tools` instead of a bare "not found".
  - cli._render_info / cli._render_grep: render that distinction instead of
    collapsing every error back to a hardcoded "not found" message.

The any-of gate (every AgenticTool is held back until ONE of several LLM keys is
set, and is recorded in `_excluded_any_api_key_tools`) was left out of that fix.
Measured on an installed 1.5.12 with no LLM key: `execute_tool` on
`ADMETAnalyzerAgent` answered "requires at least one API key: ..." while
`get_tool_info`, `grep_tools` and `tu info` said the same tool did not exist.
The second half of this file closes that, and the last test checks it against
the shipped catalogue rather than a hand-built fake.
"""

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

from tooluniverse.tool_discovery_tools import GetToolInfoTool, GrepToolsTool
from tooluniverse.tool_finder_keyword import ToolFinderKeyword

pytestmark = pytest.mark.unit

ANY_OF_KEYS = ["AZURE_OPENAI_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"]


def _fake_tooluniverse(all_tool_dict=None, excluded=None, excluded_any=None):
    tu = MagicMock()
    tu.all_tool_dict = all_tool_dict or {}
    tu._excluded_api_key_tools = excluded or {}
    tu._excluded_any_api_key_tools = excluded_any or {}
    return tu


# ---------------------------------------------------------------------------
# GetToolInfoTool
# ---------------------------------------------------------------------------


def test_info_gated_tool_reports_missing_key_not_generic_not_found():
    tu = _fake_tooluniverse(
        excluded={"get_patent_overview_by_text_query": ["USPTO_API_KEY"]}
    )
    tool = GetToolInfoTool({"name": "get_tool_info"}, tooluniverse=tu)

    result = tool.run(
        {"tool_names": "get_patent_overview_by_text_query", "detail_level": "description"}
    )

    assert result["error"] != "not found"
    assert "USPTO_API_KEY" in result["error"]


def test_info_genuinely_missing_tool_still_says_not_found():
    tu = _fake_tooluniverse()
    tool = GetToolInfoTool({"name": "get_tool_info"}, tooluniverse=tu)

    result = tool.run(
        {"tool_names": "TotallyFakeToolName123", "detail_level": "description"}
    )

    assert result["error"] == "not found"


def test_info_batch_mode_distinguishes_gated_from_missing():
    tu = _fake_tooluniverse(excluded={"gated_tool": ["SOME_KEY"]})
    tool = GetToolInfoTool({"name": "get_tool_info"}, tooluniverse=tu)

    result = tool.run(
        {"tool_names": ["gated_tool", "fake_tool"], "detail_level": "description"}
    )

    by_name = {t["name"]: t["error"] for t in result["tools"]}
    assert "SOME_KEY" in by_name["gated_tool"]
    assert by_name["fake_tool"] == "not found"


# ---------------------------------------------------------------------------
# GrepToolsTool
# ---------------------------------------------------------------------------


def test_grep_zero_matches_surfaces_gated_tool_by_name():
    tu = _fake_tooluniverse(
        all_tool_dict={},
        excluded={"get_patent_overview_by_text_query": ["USPTO_API_KEY"]},
    )
    tool = GrepToolsTool({"name": "grep_tools"}, tooluniverse=tu)

    result = tool.run({"pattern": "patent_overview"})

    assert result["total_matches"] == 0
    assert result["gated_matches"] == [
        {"name": "get_patent_overview_by_text_query", "missing_api_keys": ["USPTO_API_KEY"]}
    ]


def test_grep_with_real_matches_does_not_surface_gated_tools():
    tu = _fake_tooluniverse(
        all_tool_dict={
            "PubMed_search_articles": {"name": "PubMed_search_articles", "description": "search pubmed"}
        },
        excluded={"unrelated_gated_tool": ["SOME_KEY"]},
    )
    tool = GrepToolsTool({"name": "grep_tools"}, tooluniverse=tu)

    result = tool.run({"pattern": "pubmed"})

    assert result["total_matches"] == 1
    assert "gated_matches" not in result


def test_grep_no_gated_matches_omits_the_key():
    tu = _fake_tooluniverse(all_tool_dict={}, excluded={"foo_tool": ["FOO_KEY"]})
    tool = GrepToolsTool({"name": "grep_tools"}, tooluniverse=tu)

    result = tool.run({"pattern": "totally_unrelated_zzz"})

    assert result["total_matches"] == 0
    assert "gated_matches" not in result


# ---------------------------------------------------------------------------
# CLI rendering
# ---------------------------------------------------------------------------


def test_render_info_shows_gated_message_verbatim():
    from tooluniverse.cli import _render_info

    d = {
        "name": "get_patent_overview_by_text_query",
        "error": "requires API key(s) not set: USPTO_API_KEY. Set them as environment variables and retry.",
    }
    result = _render_info(d)
    assert "USPTO_API_KEY" in result
    assert "Did you mean" not in result


def test_render_info_still_shows_did_you_mean_for_real_not_found():
    from tooluniverse.cli import _render_info

    d = {
        "error": "not found",
        "name": "UniProt_search_typo",
        "suggestions": ["UniProt_search", "UniProt_get_entry_by_accession"],
    }
    result = _render_info(d)
    assert "Did you mean" in result


def test_render_grep_shows_gated_matches():
    from tooluniverse.cli import _render_grep

    d = {
        "tools": [],
        "total_matches": 0,
        "field": "name",
        "pattern": "uspto",
        "gated_matches": [
            {"name": "get_patent_overview_by_text_query", "missing_api_keys": ["USPTO_API_KEY"]}
        ],
    }
    result = _render_grep(d)
    assert "get_patent_overview_by_text_query" in result
    assert "USPTO_API_KEY" in result


# ---------------------------------------------------------------------------
# Keyword finder
# ---------------------------------------------------------------------------


def test_find_indexes_gated_tool_without_making_it_executable():
    gated_config = {
        "name": "BioGRID_get_chemical_interactions",
        "description": "Find BioGRID chemical and protein interactions",
        "type": "BioGRIDRESTTool",
        "category": "BioGRID",
        "parameter": {"type": "object", "properties": {}},
    }
    tu = _fake_tooluniverse(
        all_tool_dict={"loaded_tool": {"name": "loaded_tool"}},
        excluded={"BioGRID_get_chemical_interactions": ["BIOGRID_ACCESS_KEY"]},
    )
    tu.return_all_loaded_tools.return_value = [
        {
            "name": "loaded_tool",
            "description": "An unrelated loaded tool",
            "type": "TestTool",
            "category": "test",
            "parameter": {"type": "object", "properties": {}},
        }
    ]
    tu._excluded_api_key_tool_configs = {
        "BioGRID_get_chemical_interactions": gated_config
    }

    result = json.loads(
        ToolFinderKeyword({}, tooluniverse=tu)._run_json_search(
            {"description": "BioGRID_get_chemical_interactions", "limit": 5}
        )
    )

    assert "BioGRID_get_chemical_interactions" not in tu.all_tool_dict
    assert result["tools"][0]["name"] == "BioGRID_get_chemical_interactions"
    assert result["tools"][0]["available"] is False
    assert result["tools"][0]["missing_api_keys"] == ["BIOGRID_ACCESS_KEY"]
    assert result["processing_info"]["gated_tools_indexed"] == 1


def test_render_find_labels_gated_tool():
    from tooluniverse.cli import _render_find

    result = _render_find(
        {
            "total_matches": 1,
            "tools": [
                {
                    "name": "BioGRID_get_chemical_interactions",
                    "description": "Find BioGRID interactions",
                    "relevance_score": 10.0,
                    "available": False,
                    "missing_api_keys": ["BIOGRID_ACCESS_KEY"],
                }
            ],
        }
    )

    assert "BioGRID_get_chemical_interactions" in result
    assert "requires: BIOGRID_ACCESS_KEY" in result


# ---------------------------------------------------------------------------
# The any-of gate: a tool held back until ONE of several keys is set
# ---------------------------------------------------------------------------


def test_info_tool_gated_on_any_one_key_names_those_keys():
    """`get_tool_info` must agree with `execute_tool` about why the tool is absent."""
    tu = _fake_tooluniverse(excluded_any={"ADMETAnalyzerAgent": ANY_OF_KEYS})
    tool = GetToolInfoTool({"name": "get_tool_info"}, tooluniverse=tu)

    result = tool.run(
        {"tool_names": "ADMETAnalyzerAgent", "detail_level": "description"}
    )

    assert result["error"] != "not found"
    assert "requires at least one API key" in result["error"]
    for key in ANY_OF_KEYS:
        assert key in result["error"]


def test_info_full_detail_for_any_of_gated_tool_is_an_error_naming_the_keys():
    """The single-tool ``full`` path builds its own envelope; it must agree too."""
    tu = _fake_tooluniverse(excluded_any={"ADMETAnalyzerAgent": ANY_OF_KEYS})
    tu.tool_specification.return_value = None
    tool = GetToolInfoTool({"name": "get_tool_info"}, tooluniverse=tu)

    result = tool.run({"tool_names": "ADMETAnalyzerAgent", "detail_level": "full"})

    assert result["status"] == "error"
    assert "requires at least one API key" in result["error"]
    assert "not found" not in result["error"]


def test_info_batch_separates_any_of_gated_all_of_gated_and_missing():
    tu = _fake_tooluniverse(
        excluded={"Consensus_search_papers": ["CONSENSUS_API_KEY"]},
        excluded_any={"ADMETAnalyzerAgent": ANY_OF_KEYS},
    )
    tool = GetToolInfoTool({"name": "get_tool_info"}, tooluniverse=tu)

    result = tool.run(
        {
            "tool_names": [
                "ADMETAnalyzerAgent",
                "Consensus_search_papers",
                "ZZZ_not_a_real_tool",
            ],
            "detail_level": "description",
        }
    )

    by_name = {t["name"]: t["error"] for t in result["tools"]}
    assert "requires at least one API key" in by_name["ADMETAnalyzerAgent"]
    assert "CONSENSUS_API_KEY" in by_name["Consensus_search_papers"]
    assert "at least one" not in by_name["Consensus_search_papers"]
    assert by_name["ZZZ_not_a_real_tool"] == "not found"
    assert result["total_found"] == 0


def test_info_any_of_gate_is_read_only_from_a_real_mapping():
    """A universe without that attribute, or with a mock in its place, is "not found".

    Duck-typed universes (and MagicMock fakes) are common in tests and in user
    code; a truthy stand-in must not be joined into a key list.
    """

    class _NoAttribute:
        all_tool_dict = {}
        _excluded_api_key_tools = {}

    mocked = MagicMock()  # every attribute, this one included, is a truthy mock
    mocked.all_tool_dict = {}
    mocked._excluded_api_key_tools = {}

    for tu in (mocked, _NoAttribute(), _fake_tooluniverse()):
        tool = GetToolInfoTool({"name": "get_tool_info"}, tooluniverse=tu)

        result = tool.run({"tool_names": "SomeAgent", "detail_level": "description"})

        assert result["error"] == "not found"
        assert (
            GrepToolsTool({"name": "grep_tools"}, tooluniverse=tu)
            .run({"pattern": "SomeAgent"})
            .get("gated_matches")
            is None
        )


def test_grep_zero_matches_surfaces_any_of_gated_tool_and_says_any_of():
    tu = _fake_tooluniverse(
        all_tool_dict={}, excluded_any={"ADMETAnalyzerAgent": ANY_OF_KEYS}
    )
    tool = GrepToolsTool({"name": "grep_tools"}, tooluniverse=tu)

    result = tool.run({"pattern": "ADMET"})

    assert result["total_matches"] == 0
    assert result["gated_matches"] == [
        {
            "name": "ADMETAnalyzerAgent",
            "missing_api_keys": ANY_OF_KEYS,
            "any_of": True,
        }
    ]


def test_grep_keeps_the_shape_of_an_all_of_gated_match():
    """The existing entry shape is pinned by callers; only the any-of case is new."""
    tu = _fake_tooluniverse(
        all_tool_dict={},
        excluded={"get_patent_overview_by_text_query": ["USPTO_API_KEY"]},
        excluded_any={"OtherAgent": ANY_OF_KEYS},
    )
    tool = GrepToolsTool({"name": "grep_tools"}, tooluniverse=tu)

    result = tool.run({"pattern": "patent_overview"})

    assert result["gated_matches"] == [
        {
            "name": "get_patent_overview_by_text_query",
            "missing_api_keys": ["USPTO_API_KEY"],
        }
    ]


def test_grep_any_of_and_all_of_gated_matches_are_listed_together():
    tu = _fake_tooluniverse(
        all_tool_dict={},
        excluded={"ADMET_gated_all": ["SOME_KEY"]},
        excluded_any={"ADMETAnalyzerAgent": ANY_OF_KEYS},
    )
    tool = GrepToolsTool({"name": "grep_tools"}, tooluniverse=tu)

    result = tool.run({"pattern": "admet"})

    # The all-of entries stay first and unchanged, so a caller that already read
    # ``gated_matches[0]`` for an all-of tool still gets the same entry; the
    # any-of entries are appended.
    assert [g["name"] for g in result["gated_matches"]] == [
        "ADMET_gated_all",
        "ADMETAnalyzerAgent",
    ]
    assert "any_of" not in result["gated_matches"][0]
    assert result["gated_matches"][1]["any_of"] is True


def test_render_grep_says_any_of_only_where_it_applies():
    from tooluniverse.cli import _render_grep

    d = {
        "tools": [],
        "total_matches": 0,
        "field": "name",
        "pattern": "admet",
        "gated_matches": [
            {
                "name": "ADMETAnalyzerAgent",
                "missing_api_keys": ANY_OF_KEYS,
                "any_of": True,
            },
            {"name": "ADMET_gated_all", "missing_api_keys": ["SOME_KEY"]},
        ],
    }
    result = _render_grep(d)

    assert "ADMETAnalyzerAgent" in result and "ADMET_gated_all" in result
    agent_line = next(ln for ln in result.splitlines() if "ADMETAnalyzerAgent" in ln)
    other_line = next(ln for ln in result.splitlines() if "ADMET_gated_all" in ln)
    assert "any one of" in agent_line and "OPENAI_API_KEY" in agent_line
    assert "any one of" not in other_line and "SOME_KEY" in other_line


def test_render_info_shows_the_any_of_message_verbatim():
    from tooluniverse.cli import _render_info

    d = {
        "name": "ADMETAnalyzerAgent",
        "error": "requires at least one API key: " + ", ".join(ANY_OF_KEYS) + ".",
    }
    result = _render_info(d)
    assert "ADMETAnalyzerAgent" in result
    assert "OPENAI_API_KEY" in result
    assert "Did you mean" not in result
    assert "tu grep" not in result


class _BareUniverse:
    """A ToolUniverse with no tool loading, for the engine's own lookup paths."""

    def __init__(self, excluded_any):
        from tooluniverse import ToolUniverse

        self.tu = ToolUniverse.__new__(ToolUniverse)
        self.tu.all_tool_dict = {"RealTool": {"name": "RealTool"}}
        self.tu._excluded_api_key_tools = {}
        self.tu._excluded_any_api_key_tools = excluded_any
        self.tu._auto_load_tools_if_empty = lambda *a, **k: True


def test_tool_specification_on_an_any_of_gated_tool_names_a_key_not_a_spelling(
    caplog,
):
    tu = _BareUniverse({"AgenticDemo": ANY_OF_KEYS}).tu
    with caplog.at_level("WARNING"):
        assert tu.tool_specification("AgenticDemo") is None

    assert "OPENAI_API_KEY" in caplog.text
    assert "not found" not in caplog.text


def test_tool_specification_for_a_missing_tool_still_warns_not_found(caplog):
    tu = _BareUniverse({}).tu
    with caplog.at_level("WARNING"):
        assert tu.tool_specification("ZZZQQQ_not_a_tool") is None

    assert "not found" in caplog.text


def test_execute_and_info_agree_on_a_shipped_agent():
    """The two gateway paths on one real agent: same reason, same key offered.

    This is the contradiction as measured: ``execute_tool`` said the tool
    needs an LLM key and ``get_tool_info`` said no such tool exists.
    """
    from tooluniverse import ToolUniverse
    from tooluniverse.agentic_tool import AgenticTool

    if AgenticTool.has_any_api_keys():
        pytest.skip("an LLM key is set, so no agent is gated in this environment")

    tu = ToolUniverse()
    tu.load_tools()
    assert tu._excluded_any_api_key_tools, "no shipped agent was held back"
    name = sorted(tu._excluded_any_api_key_tools)[0]

    run = tu.run_one_function({"name": name, "arguments": {}})
    info = GetToolInfoTool({"name": "get_tool_info"}, tooluniverse=tu).run(
        {"tool_names": name, "detail_level": "description"}
    )

    assert run["status"] == "error"
    assert "requires at least one API key" in run["error"]
    assert "requires at least one API key" in info["error"]
    run_keys = run["error"].split("API key:", 1)[1].split(".")[0]
    info_keys = info["error"].split("API key:", 1)[1].split(".")[0]
    assert run_keys == info_keys, "the two surfaces offered different keys"


def test_every_shipped_agent_is_explained_by_get_tool_info_not_called_missing():
    """Reads the shipped catalogue the way a user without an LLM key gets it.

    A fake proves the branch works; this proves the branch is reached for the
    tools that are actually shipped. Skips when an LLM key is set, because then
    the agents load and there is nothing to explain.
    """
    from tooluniverse import ToolUniverse
    from tooluniverse.agentic_tool import AgenticTool

    if AgenticTool.has_any_api_keys():
        pytest.skip("an LLM key is set, so no agent is gated in this environment")

    tu = ToolUniverse()
    tu.load_tools()
    gated = tu._excluded_any_api_key_tools
    assert gated, "no shipped agent was held back; the precondition is gone"
    assert not (set(gated) & set(tu.all_tool_dict))

    tool = GetToolInfoTool({"name": "get_tool_info"}, tooluniverse=tu)
    result = tool.run({"tool_names": sorted(gated), "detail_level": "description"})

    bare = [t["name"] for t in result["tools"] if t.get("error") == "not found"]
    assert not bare, f"{len(bare)} shipped agents reported as nonexistent: {bare[:5]}"
    assert result["total_found"] == 0
    for entry in result["tools"]:
        assert "requires at least one API key" in entry["error"], entry
        offered = entry["error"].split("API key:", 1)[1].split(".")[0]
        assert set(offered.strip().split(", ")) == set(gated[entry["name"]])

    first = sorted(gated)[0]
    grep = GrepToolsTool({"name": "grep_tools"}, tooluniverse=tu).run(
        {"pattern": first, "field": "name"}
    )
    assert grep["total_matches"] == 0
    assert grep["gated_matches"] == [
        {"name": first, "missing_api_keys": gated[first], "any_of": True}
    ]
