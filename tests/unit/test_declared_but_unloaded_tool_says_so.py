"""A tool that is declared but not loaded must say so, on every surface.

ToolUniverse already explains two reasons a shipped tool is absent from
``all_tool_dict``: an unmet API key and a remote connection that did not load.
It explained nothing for the third: the tool is in the catalogue and this
selection did not load it -- its category was not asked for, or a name/type
filter dropped it. Measured on an installed 1.5.12 started with
``--compact-mode --categories pubmed``, ``get_tool_info`` and ``execute_tool``
answered for ``ClinVar_search_variants`` exactly what they answered for
``ZZZ_not_a_real_tool``: "not found". The only hint was a generic "verify tool
is available in loaded categories" that does not say whether it is.

The reason is now reported through the existing error envelope -- ``status``,
``error`` and ``error_details`` are unchanged as keys; ``error_details.details``
gains a structured reason -- and the text avoids the words "not found", which
the CLI treats as "the name is wrong, suggest alternatives".

Every case reads the shipped JSON for its precondition, because a renamed
category or tool should fail here loudly instead of leaving nothing to test.
"""

import json
from pathlib import Path

import pytest

from tooluniverse import ToolUniverse
from tooluniverse.default_config import default_tool_files
from tooluniverse.tool_discovery_tools import GetToolInfoTool, GrepToolsTool

pytestmark = pytest.mark.unit

HIDDEN = "ClinVar_search_variants"
HIDDEN_CATEGORY = "clinvar"
LOADED_CATEGORY = "pubmed"
LOADED_TOOL = "PubMed_search_articles"
UNKNOWN = "ZZZ_not_a_real_tool"
OFFLINE_TOOL = "ClinicalCalc_qSOFA"
OFFLINE_CATEGORY = "clinical_calculators"


def _declared_in(category, name):
    """True when the shipped JSON for ``category`` declares ``name``."""
    data = json.loads(Path(default_tool_files[category]).read_text(encoding="utf-8"))
    items = [data] if isinstance(data, dict) else data
    return any(isinstance(t, dict) and t.get("name") == name for t in items)


@pytest.fixture(autouse=True)
def _preconditions():
    assert _declared_in(HIDDEN_CATEGORY, HIDDEN), "rename: pick another hidden tool"
    assert _declared_in(LOADED_CATEGORY, LOADED_TOOL), (
        "rename: pick another loaded tool"
    )
    assert _declared_in(OFFLINE_CATEGORY, OFFLINE_TOOL), "rename: pick another tool"
    assert not any(
        _declared_in(category, UNKNOWN) for category in default_tool_files
    ), "the unknown-name control is declared somewhere"


@pytest.fixture(scope="module")
def tu_categories():
    tu = ToolUniverse()
    tu.load_tools(categories=[LOADED_CATEGORY], clear_existing=True)
    return tu


@pytest.fixture(scope="module")
def tu_exclude():
    tu = ToolUniverse()
    tu.load_tools(exclude_tools=[OFFLINE_TOOL], clear_existing=True)
    return tu


@pytest.fixture(scope="module")
def tu_include():
    tu = ToolUniverse()
    tu.load_tools(include_tools=[LOADED_TOOL], clear_existing=True)
    return tu


@pytest.fixture(scope="module")
def tu_exclude_type():
    tu = ToolUniverse()
    tu.load_tools(exclude_tool_types=["ClinicalCalculatorTool"], clear_existing=True)
    return tu


def _envelope_is_preserved(result):
    assert set(result) == {"status", "error", "error_details"}, result
    assert result["status"] == "error"
    assert isinstance(result["error"], str)
    details = result["error_details"]
    assert details["type"] == "ToolUnavailableError"
    assert details["message"] == result["error"]
    assert details["retriable"] is False
    assert isinstance(details["next_steps"], list) and details["next_steps"]


# ---------------------------------------------------------------------------
# run_one_function -- the path execute_tool and tu run go through
# ---------------------------------------------------------------------------


def test_run_names_the_category_that_was_not_loaded(tu_categories):
    result = tu_categories.run_one_function({"name": HIDDEN, "arguments": {}})

    _envelope_is_preserved(result)
    assert "not found" not in result["error"].lower()
    assert HIDDEN in result["error"]
    assert f"'{HIDDEN_CATEGORY}'" in result["error"]
    assert "not loaded" in result["error"]
    assert (
        f"loaded {result['error_details']['details']['loaded_categories']}"
        in result["error"]
    )
    structured = result["error_details"]["details"]
    assert structured["availability"] == "not_loaded"
    assert structured["reason"] == "category_not_loaded"
    assert structured["filter"] is None
    assert structured["category"] == HIDDEN_CATEGORY
    assert structured["loaded_categories"] < structured["available_categories"]
    # The steps say how to get the tool; they do not send anyone spelling-hunting.
    steps = " ".join(result["error_details"]["next_steps"])
    assert f"--categories {HIDDEN_CATEGORY}" in steps
    assert "spelling" not in steps.lower()


def test_run_on_an_unknown_tool_keeps_its_message_and_empty_details(tu_categories):
    result = tu_categories.run_one_function({"name": UNKNOWN, "arguments": {}})

    _envelope_is_preserved(result)
    assert result["error"] == f"Tool '{UNKNOWN}' not found even after loading tools"
    assert result["error_details"]["details"] == {}
    assert "spelling" in " ".join(result["error_details"]["next_steps"])


def test_run_on_a_tool_in_the_loaded_category_is_unaffected(tu_categories):
    """Control: the explanation must not fire for a tool that is simply there."""
    result = tu_categories.run_one_function(
        {"name": LOADED_TOOL, "arguments": {"high_resp_rate": True}}
    )

    assert result["status"] == "error"  # wrong arguments, but the tool ran
    assert "query" in result["error"]  # its own validation message
    assert result["error_details"]["details"].get("availability") != "not_loaded"


def test_run_names_the_name_filter_that_dropped_the_tool(tu_exclude):
    assert OFFLINE_TOOL not in tu_exclude.all_tool_dict
    result = tu_exclude.run_one_function({"name": OFFLINE_TOOL, "arguments": {}})

    _envelope_is_preserved(result)
    assert "not found" not in result["error"].lower()
    assert "excluded" in result["error"]
    structured = result["error_details"]["details"]
    assert structured["availability"] == "not_loaded"
    assert structured["reason"] == "excluded_by_filter"
    assert structured["filter"] == "exclude_tools"
    assert structured["category"] == OFFLINE_CATEGORY
    assert any(
        "--exclude-tools" in step for step in result["error_details"]["next_steps"]
    )


def test_run_names_the_include_list_the_tool_is_not_on(tu_include):
    assert LOADED_TOOL in tu_include.all_tool_dict
    result = tu_include.run_one_function({"name": HIDDEN, "arguments": {}})

    _envelope_is_preserved(result)
    structured = result["error_details"]["details"]
    assert structured["reason"] == "excluded_by_filter"
    assert structured["filter"] == "include_tools"
    assert any(
        "--include-tools" in step for step in result["error_details"]["next_steps"]
    )


def test_run_names_the_type_filter_that_dropped_the_tool(tu_exclude_type):
    result = tu_exclude_type.run_one_function({"name": OFFLINE_TOOL, "arguments": {}})

    structured = result["error_details"]["details"]
    assert structured["availability"] == "not_loaded"
    assert structured["filter"] == "exclude_tool_types"
    assert "ClinicalCalculatorTool" in result["error"]


def test_a_dropped_tool_is_not_reported_as_a_spelling_problem(tu_exclude):
    result = tu_exclude.run_one_function({"name": OFFLINE_TOOL, "arguments": {}})
    steps = " ".join(result["error_details"]["next_steps"])

    assert "spelling" not in steps.lower()
    assert OFFLINE_TOOL in steps


def test_a_gated_tool_in_an_unloaded_category_still_says_which_category():
    """The category is the reason it is absent here; the key is what comes next."""
    tu = ToolUniverse()
    tu.load_tools(categories=[LOADED_CATEGORY], clear_existing=True)
    name = "Consensus_search_papers"
    assert _declared_in("consensus", name)
    assert name not in tu.all_tool_dict
    assert name not in tu._excluded_api_key_tools  # never read, so never gated here

    result = tu.run_one_function({"name": name, "arguments": {}})

    assert result["error_details"]["details"]["category"] == "consensus"
    assert result["error_details"]["details"]["required_api_keys"] == [
        "CONSENSUS_API_KEY"
    ]


def test_a_hidden_agent_tool_also_says_it_needs_an_llm_key(tu_categories):
    """An agent's LLM-key gate is not declared as ``required_api_keys``.

    Loading its category is only the first step; the second is the key. A
    REST tool with a declared key is already told so, and the agent was not.
    """
    from tooluniverse.tool_discovery_tools import GetToolInfoTool

    name = "ADMETAnalyzerAgent"
    assert _declared_in("drug_discovery_agents", name)
    assert name not in tu_categories.all_tool_dict

    result = tu_categories.run_one_function({"name": name, "arguments": {}})
    info = GetToolInfoTool({"name": "get_tool_info"}, tooluniverse=tu_categories).run(
        {"tool_names": name, "detail_level": "description"}
    )

    details = result["error_details"]["details"]
    assert details["reason"] == "category_not_loaded"
    assert details["agent"] is True
    assert "required_api_keys" not in details
    assert "LLM API key" in result["error"]
    assert "LLM API key" in info["error"]
    assert any("LLM API key" in step for step in result["error_details"]["next_steps"])


def test_a_hidden_ordinary_tool_does_not_mention_an_llm_key(tu_categories):
    result = tu_categories.run_one_function({"name": HIDDEN, "arguments": {}})

    assert set(result["error_details"]["details"]) == {
        "availability",
        "reason",
        "filter",
        "category",
        "loaded_categories",
        "available_categories",
    }
    assert "LLM" not in result["error"]


def _first_hidden_long_name(tu):
    """A shipped tool with a name too long to register, in a category not loaded."""
    from tooluniverse.tool_name_utils import shorten_tool_name

    loaded = set(tu.tool_category_dicts)
    for category in sorted(default_tool_files):
        if category in loaded:
            continue
        data = json.loads(
            Path(default_tool_files[category]).read_text(encoding="utf-8")
        )
        for tool in sorted(
            (t for t in data if isinstance(t, dict)), key=lambda t: t.get("name", "")
        ):
            name = tool.get("name", "")
            if len(name) > tu.MAX_TOOL_NAME_LENGTH:
                shortened = shorten_tool_name(name, tu.MAX_TOOL_NAME_LENGTH)
                assert shortened != name and shortened not in tu.all_tool_dict
                return name, shortened, category
    pytest.fail("no shipped tool has a name longer than MAX_TOOL_NAME_LENGTH")


def test_the_abbreviated_spelling_of_a_hidden_long_name_is_explained_too(tu_categories):
    """Either spelling resolves for a loaded tool; a hidden one must not differ.

    Measured on the candidate build: under ``--categories pubmed`` the full
    name of ``ADMETAI_predict_solubility_lipophilicity_hydration`` was
    explained and its registered abbreviation answered a bare "not found".
    """
    from tooluniverse.tool_discovery_tools import GetToolInfoTool

    original, shortened, category = _first_hidden_long_name(tu_categories)
    by_short = tu_categories.run_one_function({"name": shortened, "arguments": {}})
    by_original = tu_categories.run_one_function({"name": original, "arguments": {}})

    assert "not found" not in by_short["error"].lower(), by_short
    assert original in by_short["error"], "the documented spelling was not named"
    assert f"category '{category}'" in by_short["error"]
    assert (
        by_short["error_details"]["details"] == by_original["error_details"]["details"]
    )

    info = GetToolInfoTool({"name": "get_tool_info"}, tooluniverse=tu_categories).run(
        {"tool_names": shortened, "detail_level": "description"}
    )
    assert info["name"] == shortened
    assert info["error"] == by_short["error"]


def test_an_abbreviation_that_matches_no_declared_tool_is_still_not_found(
    tu_categories,
):
    result = tu_categories.run_one_function(
        {"name": "ADMETAI_pred_solu_lipo_hydrX", "arguments": {}}
    )

    assert (
        result["error"]
        == "Tool 'ADMETAI_pred_solu_lipo_hydrX' not found even after loading tools"
    )
    assert result["error_details"]["details"] == {}


def test_resolving_an_abbreviation_leaves_the_loaded_registry_names_alone(
    tu_categories,
):
    """The abbreviation index is separate from the registry's own name mapper.

    The mapper hands out ``_2`` suffixes in registration order, so priming it
    with names that are not loaded could give a loaded tool's abbreviation to
    another tool. The tables must be byte-identical after a lookup.
    """
    _original, shortened, _category = _first_hidden_long_name(tu_categories)
    mapper = tu_categories.name_mapper
    before = (
        dict(mapper._original_to_short),
        dict(mapper._short_to_original),
    )

    explained = tu_categories._unloaded_tool_explanation(shortened)

    assert explained is not None, "nothing was explained; this case proves nothing"
    # Whatever the mapper already holds (ordinary lookups of unknown names cache
    # themselves in it), resolving an abbreviation must add nothing.
    assert (mapper._original_to_short, mapper._short_to_original) == before


def test_the_explanation_is_dropped_once_the_category_is_loaded():
    tu = ToolUniverse()
    tu.load_tools(categories=[LOADED_CATEGORY], clear_existing=True)
    hidden = tu.run_one_function({"name": HIDDEN, "arguments": {}})
    assert hidden["error_details"]["details"].get("availability") == "not_loaded"

    tu.load_tools(categories=[LOADED_CATEGORY, HIDDEN_CATEGORY], clear_existing=True)
    loaded = tu.run_one_function({"name": HIDDEN, "arguments": {"unrecognized": 1}})

    assert "Unrecognized parameter" in loaded["error"]  # the tool itself answered
    assert loaded["error_details"]["details"].get("availability") != "not_loaded"


def test_the_unloaded_index_is_built_once_per_selection(tu_categories):
    tu_categories._unloaded_tool_explanation(UNKNOWN)  # a miss builds the index
    first = tu_categories.__dict__.get("_unloaded_category_index")
    assert first is not None and HIDDEN in first[1]
    assert first[0][0] == frozenset(tu_categories.tool_category_dicts)
    tu_categories._unloaded_tool_explanation(UNKNOWN)
    tu_categories._unloaded_tool_explanation(HIDDEN)

    assert tu_categories.__dict__.get("_unloaded_category_index") is first


# ---------------------------------------------------------------------------
# get_tool_info -- must agree with run
# ---------------------------------------------------------------------------


def test_get_tool_info_description_agrees_with_run(tu_categories):
    run = tu_categories.run_one_function({"name": HIDDEN, "arguments": {}})
    info = GetToolInfoTool({"name": "get_tool_info"}, tooluniverse=tu_categories).run(
        {"tool_names": HIDDEN, "detail_level": "description"}
    )

    assert info["name"] == HIDDEN
    assert info["error"] == run["error"]
    assert info["error_details"] == run["error_details"]
    assert info["error_details"]["details"]["reason"] == "category_not_loaded"


def test_get_tool_info_full_single_agrees_with_run(tu_categories):
    run = tu_categories.run_one_function({"name": HIDDEN, "arguments": {}})
    info = GetToolInfoTool({"name": "get_tool_info"}, tooluniverse=tu_categories).run(
        {"tool_names": HIDDEN, "detail_level": "full"}
    )

    assert set(info) == {"status", "error", "error_details"}
    assert info["status"] == "error"
    assert info["error"] == run["error"]
    assert info == {
        "status": "error",
        "error": run["error"],
        "error_details": {
            "type": "ToolUnavailableError",
            "message": run["error"],
            "retriable": False,
            "next_steps": run["error_details"]["next_steps"],
            "details": {
                "availability": "not_loaded",
                "reason": "category_not_loaded",
                "filter": None,
                "category": HIDDEN_CATEGORY,
                "loaded_categories": run["error_details"]["details"][
                    "loaded_categories"
                ],
                "available_categories": run["error_details"]["details"][
                    "available_categories"
                ],
            },
        },
    }


def test_get_tool_info_for_an_unknown_tool_is_unchanged(tu_categories):
    tool = GetToolInfoTool({"name": "get_tool_info"}, tooluniverse=tu_categories)

    full = tool.run({"tool_names": UNKNOWN, "detail_level": "full"})
    brief = tool.run({"tool_names": UNKNOWN, "detail_level": "description"})

    assert full == {"status": "error", "error": f"Tool '{UNKNOWN}' not found"}
    assert brief == {"name": UNKNOWN, "error": "not found"}


def test_get_tool_info_batch_explains_the_hidden_and_leaves_the_unknown_alone(
    tu_categories,
):
    result = GetToolInfoTool({"name": "get_tool_info"}, tooluniverse=tu_categories).run(
        {"tool_names": [LOADED_TOOL, HIDDEN, UNKNOWN], "detail_level": "full"}
    )

    assert result["total_requested"] == 3
    assert result["total_found"] == 1
    by_name = {t["name"]: t for t in result["tools"] if "error" in t}
    assert (
        by_name[HIDDEN]["error_details"]["details"]["reason"] == "category_not_loaded"
    )
    assert by_name[HIDDEN]["error"] != "not found"
    assert by_name[UNKNOWN] == {"name": UNKNOWN, "error": "not found"}


def test_get_tool_info_never_says_not_found_for_a_dropped_tool(tu_exclude):
    tool = GetToolInfoTool({"name": "get_tool_info"}, tooluniverse=tu_exclude)

    for level in ("description", "full"):
        result = tool.run({"tool_names": OFFLINE_TOOL, "detail_level": level})

        assert "not found" not in json.dumps(result).lower(), result
        assert "exclude_tools" in json.dumps(result)


# ---------------------------------------------------------------------------
# grep_tools and tool_specification
# ---------------------------------------------------------------------------


def test_grep_offers_hidden_tools_when_nothing_loaded_matches(tu_categories):
    result = GrepToolsTool({"name": "grep_tools"}, tooluniverse=tu_categories).run(
        {"pattern": "ClinVar", "field": "name"}
    )

    assert result["total_matches"] == 0
    hidden = [u for u in result["unloaded_matches"] if u["name"] == HIDDEN]
    assert hidden == [
        {
            "name": HIDDEN,
            "category": HIDDEN_CATEGORY,
            "reason": "category_not_loaded",
            "filter": None,
        }
    ]
    assert all(
        u["reason"] in ("category_not_loaded", "excluded_by_filter")
        for u in result["unloaded_matches"]
    )


def test_grep_does_not_offer_hidden_tools_when_something_loaded_matches(
    tu_categories,
):
    result = GrepToolsTool({"name": "grep_tools"}, tooluniverse=tu_categories).run(
        {"pattern": "PubMed", "field": "name"}
    )

    assert result["total_matches"] >= 1
    assert "unloaded_matches" not in result


def test_grep_does_not_offer_hidden_tools_for_an_unknown_name(tu_categories):
    result = GrepToolsTool({"name": "grep_tools"}, tooluniverse=tu_categories).run(
        {"pattern": UNKNOWN, "field": "name"}
    )

    assert result["total_matches"] == 0
    assert "unloaded_matches" not in result
    assert "gated_matches" not in result


def test_grep_offers_a_tool_dropped_by_a_name_filter(tu_exclude):
    result = GrepToolsTool({"name": "grep_tools"}, tooluniverse=tu_exclude).run(
        {"pattern": OFFLINE_TOOL, "field": "name"}
    )

    assert result["unloaded_matches"] == [
        {
            "name": OFFLINE_TOOL,
            "category": OFFLINE_CATEGORY,
            "reason": "excluded_by_filter",
            "filter": "exclude_tools",
        }
    ]


def test_tool_specification_warns_why_a_hidden_tool_is_absent(tu_categories, caplog):
    with caplog.at_level("WARNING"):
        assert tu_categories.tool_specification(HIDDEN) is None

    assert f"'{HIDDEN_CATEGORY}'" in caplog.text
    assert "not loaded" in caplog.text
    assert "not found" not in caplog.text


# ---------------------------------------------------------------------------
# CLI rendering
# ---------------------------------------------------------------------------


def test_render_grep_lists_hidden_tools_and_how_to_load_them():
    from tooluniverse.cli import _render_grep

    d = {
        "tools": [],
        "total_matches": 0,
        "field": "name",
        "pattern": "ClinVar",
        "unloaded_matches": [
            {
                "name": HIDDEN,
                "category": HIDDEN_CATEGORY,
                "reason": "category_not_loaded",
            }
        ],
    }
    result = _render_grep(d)

    assert "0 loaded matches" in result
    assert HIDDEN in result
    assert f"--categories {HIDDEN_CATEGORY}" in result
    assert "tip: tool names use underscores" not in result


def test_render_info_shows_the_reason_without_did_you_mean():
    from tooluniverse.cli import _render_info

    d = {
        "name": HIDDEN,
        "error": f"Tool '{HIDDEN}' is in the catalogue but is not loaded.",
    }
    result = _render_info(d)

    assert HIDDEN in result
    assert "is not loaded" in result
    assert "Did you mean" not in result
    assert "tu grep" not in result


def test_render_info_for_an_unknown_tool_still_suggests_a_search():
    from tooluniverse.cli import _render_info

    result = _render_info({"name": UNKNOWN, "error": "not found"})

    assert "not found" in result
    assert f"tu grep {UNKNOWN}" in result


def test_cmd_run_offers_no_alternatives_for_a_tool_whose_name_is_already_right(
    tu_exclude, monkeypatch, capsys
):
    """``cmd_run`` suggests near-miss names for an unknown tool. For a tool that
    is declared and merely not loaded, alternatives are noise -- the same
    reasoning the function already applies to API-key-gated tools."""
    import argparse

    import tooluniverse.cli as cli

    monkeypatch.setattr(cli, "_get_tu", lambda: tu_exclude)
    ns = argparse.Namespace(
        tool_name=OFFLINE_TOOL, arguments=["{}"], json=True, raw=False, output=None
    )
    with pytest.raises(SystemExit):
        cli.cmd_run(ns)

    out = capsys.readouterr().out
    assert "exclude_tools" in out
    assert '"suggestions"' not in out


# ---------------------------------------------------------------------------
# tu info -- the command a person types, rendering the same reason
# ---------------------------------------------------------------------------


def _tu_info(name, monkeypatch, capsys):
    """What ``tu info <name>`` prints for a tool it could not show."""
    import argparse

    import tooluniverse.cli as cli

    tu = ToolUniverse()
    tu.load_tools(categories=[LOADED_CATEGORY, "compact_mode"], clear_existing=True)
    monkeypatch.setattr(cli, "_get_tu", lambda: tu)
    with pytest.raises(SystemExit) as exc:
        cli.cmd_info(
            argparse.Namespace(tool_names=[name], detail="brief", json=False, raw=False)
        )
    assert exc.value.code == 1
    return capsys.readouterr().err


def test_tu_info_tells_a_hidden_agent_about_its_llm_key(monkeypatch, capsys):
    """``get_tool_info`` and ``tu info`` must give one reason for one name."""
    out = _tu_info("ADMETAnalyzerAgent", monkeypatch, capsys)

    assert "LLM API key" in out
    assert "not found" not in out.lower()
    assert "Did you mean" not in out


def test_tu_info_explains_the_abbreviated_spelling_by_its_full_name(
    tu_categories, monkeypatch, capsys
):
    """The card names the documented spelling, not the one that was typed."""
    original, shortened, category = _first_hidden_long_name(tu_categories)
    out = _tu_info(shortened, monkeypatch, capsys)

    assert original in out, "the documented spelling was not named"
    assert f"category '{category}'" in out
    assert "not found" not in out.lower()
    assert "Did you mean" not in out
