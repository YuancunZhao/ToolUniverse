"""SMCP applies the selection it was given, even when a workspace profile preloaded tools.

ToolUniverse seeds ``profile.yaml`` into any workspace directory it is given and
applies it at construction, so a fresh instance has the whole catalogue loaded
before anyone asks for anything. A workspace directory exists whenever the
server is started with ``--workspace DIR`` or ``TOOLUNIVERSE_HOME``, with
``--global`` and a ``~/.tooluniverse``, or from a directory holding a
``.tooluniverse``.

``_setup_smcp_tools`` read ANY loaded tools as "the caller configured this
already; load nothing". For a universe the server built itself that skipped the
one place the command line's selection is applied. Measured on an installed
1.5.12 with ``TOOLUNIVERSE_HOME`` set (``tests/integration```
/test_stdio_selection_filters.py`` drives the real server):

===================================  ==========================================
``tooluniverse-smcp-stdio`` with   workspace directory      no workspace
===================================  ==========================================
compact ``--categories pubmed``     649 categories loaded    3 categories loaded
direct ``--include-tools A B``      2,747 tools advertised   3 tools advertised
direct ``--exclude-tools X``        X advertised             X absent
direct ``--categories pubmed``      2,747 tools advertised   not measured
===================================  ==========================================

while the launcher had printed ``📂 Tool categories: pubmed`` and ``✅ Including
only specific tools: 2 tools``.

A universe the CALLER built and handed over is different: that one really is a
configuration, and it is left exactly as it was (pinned below).

The inverse defect is pinned here too: once ``--include-tools`` is honoured in
compact mode, the gateway's own four tools were dropped by it -- they are
catalogue entries in the ``compact_mode`` category and on nobody's allowlist --
leaving a compact server that advertised ``find_tools`` and nothing else.
"""

import json
import re
from pathlib import Path

import pytest
import yaml

from tooluniverse import ToolUniverse
from tooluniverse.execute_function import default_tool_files

pytestmark = pytest.mark.unit

smcp = pytest.importorskip("tooluniverse.smcp")
SMCP = smcp.SMCP

ALLOWED = ["PubMed_search_articles", "ClinicalCalc_qSOFA"]
GATEWAY = {"list_tools", "grep_tools", "get_tool_info", "execute_tool"}
# The compact gateway's own two categories. They are shipped JSON, so they are
# "built-in" names, but they are this server's plumbing rather than a subject
# area: a category or allowlist selection is allowed to bring them along.
PLUMBING_CATEGORIES = {"tool_finder", "compact_mode"}


def _built_in_json_names():
    """Names the shipped JSON declares: the ones a category or allowlist selects."""
    names = set()
    for path in default_tool_files.values():
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, list):
            names.update(t.get("name") for t in data if isinstance(t, dict))
    return names


def _built_in_names_of_type(tool_type):
    """Shipped names selected by a tool-type allowlist."""
    names = set()
    for path in default_tool_files.values():
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, list):
            names.update(
                t.get("name")
                for t in data
                if isinstance(t, dict) and t.get("type") == tool_type
            )
    return names


def _built_in_names_by_category():
    names = {}
    for category, path in default_tool_files.items():
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, list):
            names[category] = {t.get("name") for t in data if isinstance(t, dict)}
    return names


def _subject_area_built_ins_loaded(tu):
    """Shipped tools outside the gateway's plumbing that this universe loaded."""
    plumbing = {
        name
        for category, names in _built_in_names_by_category().items()
        if category in PLUMBING_CATEGORIES
        for name in names
    }
    return (_built_in_json_names() - plumbing) & set(tu.all_tool_dict)


@pytest.fixture
def seeded_workspace(tmp_path, monkeypatch):
    """A workspace directory, which ToolUniverse seeds with its default profile."""
    monkeypatch.setenv("TOOLUNIVERSE_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def no_workspace(tmp_path, monkeypatch):
    """No workspace anywhere: not HOME, not the cwd, no TOOLUNIVERSE_HOME."""
    monkeypatch.delenv("TOOLUNIVERSE_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _restrictive_workspace(tmp_path, monkeypatch, categories):
    """A workspace whose profile names categories, as a user would edit it."""
    monkeypatch.setenv("TOOLUNIVERSE_HOME", str(tmp_path))
    ToolUniverse()  # seeds the default profile.yaml
    profile = tmp_path / "profile.yaml"
    text = profile.read_text(encoding="utf-8")
    # Only the ``tools:`` block's ``categories: []`` is replaced; the pattern is
    # anchored to the start of a line so nothing else in the file can match.
    text, changed = re.subn(
        r"^(\s+)categories:\s*\[\].*$",
        lambda m: f"{m.group(1)}categories: [{', '.join(categories)}]",
        text,
        flags=re.MULTILINE,
    )
    assert changed == 1, f"expected one ``categories: []`` line, replaced {changed}"
    profile.write_text(text)
    return tmp_path


# ---------------------------------------------------------------------------
# A workspace profile preloaded the catalogue, and the server was given a selection
# ---------------------------------------------------------------------------


def test_compact_server_loads_only_the_categories_it_was_asked_for(seeded_workspace):
    server = SMCP(
        name="probe",
        tool_categories=["pubmed"],
        compact_mode=True,
        search_enabled=False,
    )

    assert (seeded_workspace / "profile.yaml").is_file(), "no workspace profile existed"
    assert any(n.startswith("PubMed_") for n in server.tooluniverse.all_tool_dict), (
        "the category the server asked for was not loaded"
    )
    loaded = _subject_area_built_ins_loaded(server.tooluniverse)
    assert loaded and all(n.startswith("PubMed_") for n in loaded), (
        f"{len(loaded)} subject-area tools loaded, not all from the category asked for"
    )
    assert GATEWAY <= server._exposed_tools, "the compact gateway lost its entry points"


def test_direct_server_loads_only_the_tools_on_its_allowlist(seeded_workspace):
    server = SMCP(name="probe", include_tools=ALLOWED, search_enabled=False)

    assert _subject_area_built_ins_loaded(server.tooluniverse) == set(ALLOWED)
    assert server._exposed_tools == set(ALLOWED), (
        f"{len(server._exposed_tools)} tools exposed for an allowlist of {len(ALLOWED)}"
    )


def test_direct_server_loads_only_the_categories_it_was_asked_for(seeded_workspace):
    server = SMCP(name="probe", tool_categories=["pubmed"], search_enabled=False)

    loaded = _subject_area_built_ins_loaded(server.tooluniverse)
    assert loaded and all(n.startswith("PubMed_") for n in loaded), (
        f"{len(loaded)} subject-area tools loaded, not all from the category asked for"
    )
    assert server._exposed_tools <= {"find_tools"} | loaded


def test_extra_config_files_are_loaded_with_a_workspace_in_compact_mode(
    seeded_workspace,
):
    """Already right in compact mode (by the same side effect as an exclusion); must stay right."""
    extra = seeded_workspace / "extra.json"
    extra.write_text(
        json.dumps(
            [
                {
                    "name": "probe_extra_tool",
                    "description": "declared in an extra config file",
                    "type": "ListTools",
                    "category": "probe_extra",
                    "parameter": {"type": "object", "properties": {}},
                }
            ]
        )
    )
    server = SMCP(
        name="probe",
        tool_config_files={"probe_extra": str(extra)},
        compact_mode=True,
        search_enabled=False,
    )

    assert "probe_extra_tool" in server.tooluniverse.all_tool_dict
    assert GATEWAY <= server._exposed_tools


@pytest.mark.parametrize(
    ("selection", "absent"),
    [
        ({"exclude_tools": ["ClinicalCalc_qSOFA"]}, {"ClinicalCalc_qSOFA"}),
        ({"exclude_categories": ["clinical_calculators"]}, {"ClinicalCalc_qSOFA"}),
        ({"exclude_tool_types": ["ClinicalCalculatorTool"]}, {"ClinicalCalc_qSOFA"}),
    ],
)
def test_direct_server_applies_an_exclusion_with_a_workspace(
    seeded_workspace, selection, absent
):
    """Each exclusion flag on its own, on a server that preloaded everything."""
    server = SMCP(name="probe", search_enabled=False, **selection)
    loaded = set(server.tooluniverse.all_tool_dict)

    assert any(n.startswith("PubMed_") for n in loaded), (
        "the rest of the catalogue is gone"
    )
    assert len(loaded) > 1000
    assert not (absent & loaded), f"{sorted(absent)} survived {selection}"
    assert not (absent & server._exposed_tools), f"{sorted(absent)} is still advertised"


def test_direct_server_applies_a_type_allowlist_with_a_workspace(seeded_workspace):
    server = SMCP(
        name="probe",
        include_tool_types=["ClinicalCalculatorTool"],
        search_enabled=False,
    )
    expected = _built_in_names_of_type("ClinicalCalculatorTool")

    assert expected, "the shipped calculators were renamed; pick another type"
    assert _subject_area_built_ins_loaded(server.tooluniverse) == expected
    assert server._exposed_tools <= expected | {"find_tools"}


# ---------------------------------------------------------------------------
# The gateway must survive an allowlist (no workspace: the path where it was honoured)
# ---------------------------------------------------------------------------


def test_compact_gateway_is_exposed_even_under_an_allowlist(no_workspace):
    server = SMCP(
        name="probe", include_tools=ALLOWED, compact_mode=True, search_enabled=False
    )

    assert not (no_workspace / ".tooluniverse").exists(), "a workspace appeared"
    assert _subject_area_built_ins_loaded(server.tooluniverse) == set(ALLOWED), (
        "the allowlist was not applied; this case is only meaningful when it is"
    )
    assert GATEWAY <= server._exposed_tools, (
        f"compact mode exposed only {sorted(server._exposed_tools)}"
    )


def test_an_excluded_gateway_tool_stays_excluded(no_workspace):
    """The operator can still switch a gateway tool off; only the include list is bypassed."""
    server = SMCP(
        name="probe",
        include_tools=ALLOWED,
        exclude_tools=["execute_tool"],
        compact_mode=True,
        search_enabled=False,
    )

    assert {"list_tools", "grep_tools", "get_tool_info"} <= server._exposed_tools
    assert "execute_tool" not in server._exposed_tools


def test_compact_gateway_survives_the_workspace_profile_allowlist(seeded_workspace):
    """Workspace allowlists restrict subject tools while preserving the gateway."""
    ToolUniverse()
    profile = seeded_workspace / "profile.yaml"
    config = yaml.safe_load(profile.read_text(encoding="utf-8"))
    config["tools"]["include_tools"] = ALLOWED
    profile.write_text(yaml.safe_dump(config), encoding="utf-8")

    server = SMCP(name="probe", compact_mode=True, search_enabled=False)

    assert _subject_area_built_ins_loaded(server.tooluniverse) == set(ALLOWED)
    assert GATEWAY <= server._exposed_tools


# ---------------------------------------------------------------------------
# What must NOT change
# ---------------------------------------------------------------------------


def test_compact_server_without_a_selection_keeps_what_the_profile_loaded(
    seeded_workspace,
):
    """The everyday launch: ``--compact-mode`` and nothing else."""
    server = SMCP(name="probe", compact_mode=True, search_enabled=False)

    assert len(server.tooluniverse.all_tool_dict) > 1000, (
        "a plain compact server must serve the catalogue the workspace profile loaded"
    )
    assert GATEWAY <= server._exposed_tools


def test_a_universe_the_caller_built_is_left_as_it_is(no_workspace):
    """An SDK caller's own ToolUniverse is a configuration, selection flags or not."""
    tu = ToolUniverse()
    tu.load_tools(include_tools=["PubMed_search_articles"], clear_existing=True)
    before = dict(tu.all_tool_dict)

    server = SMCP(
        name="probe",
        tooluniverse_config=tu,
        include_tools=["ClinicalCalc_qSOFA"],
        search_enabled=False,
    )

    assert tu.all_tool_dict == before, "the caller's universe was reloaded"
    assert set(server._exposed_tools) == {"PubMed_search_articles"}


def test_compact_server_honours_an_exclusion_with_a_workspace(seeded_workspace):
    """Was already right in compact mode (by a side effect); must stay right."""
    server = SMCP(
        name="probe",
        exclude_tools=["ClinicalCalc_qSOFA"],
        compact_mode=True,
        search_enabled=False,
    )

    assert "ClinicalCalc_qSOFA" not in server.tooluniverse.all_tool_dict
    assert len(server.tooluniverse.all_tool_dict) > 1000


# ---------------------------------------------------------------------------
# How an explicit selection combines with a profile that restricts
# ---------------------------------------------------------------------------


def test_an_explicit_category_replaces_a_restrictive_workspace_profile(
    tmp_path, monkeypatch
):
    _restrictive_workspace(tmp_path, monkeypatch, ["uniprot"])
    server = SMCP(
        name="probe",
        tool_categories=["pubmed"],
        compact_mode=True,
        search_enabled=False,
    )
    names = set(server.tooluniverse.all_tool_dict)

    assert any(n.startswith("PubMed_") for n in names), "the explicit category lost"
    assert not [
        n for n in _built_in_json_names() & names if n.startswith("UniProt_")
    ], "the workspace profile's category survived an explicit --categories"


def test_a_filter_the_operator_did_not_name_inherits_the_workspace_profile(
    tmp_path, monkeypatch
):
    """``load_tools``' documented rule: an omitted filter takes the profile's value."""
    _restrictive_workspace(tmp_path, monkeypatch, ["uniprot"])
    server = SMCP(
        name="probe",
        exclude_tools=["ClinicalCalc_qSOFA"],
        compact_mode=True,
        search_enabled=False,
    )
    names = set(server.tooluniverse.all_tool_dict)

    assert any(n.startswith("UniProt_") for n in names), (
        "the profile's category was dropped"
    )
    assert not [n for n in _built_in_json_names() & names if n.startswith("PubMed_")], (
        "a server given only --exclude-tools loaded outside the profile's categories"
    )
    assert "ClinicalCalc_qSOFA" not in names
