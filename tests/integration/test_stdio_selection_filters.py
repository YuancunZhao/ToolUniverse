#!/usr/bin/env python3
"""The stdio MCP server serves the selection it was started with, and says why a tool is absent.

These drive ``run_stdio_server`` in a subprocess -- the transport, the
handshake and the compact gateway exactly as an MCP host gets them -- because
the defects here were only visible that way. Measured on an installed 1.5.12:

* with a workspace directory present (``TOOLUNIVERSE_HOME``, ``--workspace``,
  ``--global`` + ``~/.tooluniverse``, ``./.tooluniverse``), every selection
  flag was silently dropped: ``--categories pubmed`` loaded 649 categories and
  ``--include-tools A B`` advertised 2,747 tools;
* with no workspace, ``--compact-mode --include-tools A B`` honoured the
  allowlist and lost all four gateway tools to it;
* an agent gated on an LLM key was "not found" to ``get_tool_info`` and needed
  a key to ``execute_tool``;
* a tool hidden by ``--categories`` was byte-identical to a name that does not
  exist.

Each case makes its own precondition -- a seeded workspace, or none at all --
because that is what decides which path the server takes.
"""

import json
import os
import select
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

_SRC_PATH = str(Path(__file__).parent.parent.parent / "src")
_PYTHON = sys.executable

pytestmark = [pytest.mark.integration, pytest.mark.stdio, pytest.mark.timeout(300)]

GATEWAY = {"find_tools", "list_tools", "grep_tools", "get_tool_info", "execute_tool"}
OFFLINE_TOOL = "ClinicalCalc_qSOFA"
OFFLINE_ARGS = {"high_resp_rate": True, "altered_mentation": False, "low_sbp": False}
HIDDEN = "ClinVar_search_variants"
HIDDEN_CATEGORY = "clinvar"
UNKNOWN = "ZZZ_not_a_real_tool"
AGENT = "ADMETAnalyzerAgent"


class _Server:
    """One ``tooluniverse-smcp-stdio`` subprocess speaking JSON-RPC over stdio."""

    def __init__(self, args, workspace):
        self.args = args
        self.workspace = workspace  # "seeded" | "none"
        self.proc = None
        self._id = 0
        self.log = None

    def __enter__(self):
        root = Path(tempfile.mkdtemp(prefix="tu-stdio-"))
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "LANG": "en_US.UTF-8",
            "HOME": str(root / "home"),
            # No key of any kind is passed on: what is gated here is gated.
            "TOOLUNIVERSE_QUIET": "1",
        }
        (root / "home").mkdir()
        cwd = root / "cwd"
        cwd.mkdir()
        if self.workspace == "seeded":
            env["TOOLUNIVERSE_HOME"] = str(root / "ws")
        self.log = open(root / "stderr.log", "w+", encoding="utf-8")  # noqa: SIM115
        code = (
            f"import sys; sys.path.insert(0, {_SRC_PATH!r}); "
            "import os; os.environ['TOOLUNIVERSE_STDIO_MODE'] = '1'; "
            f"sys.argv = ['tooluniverse-smcp-stdio', *{self.args!r}]; "
            "from tooluniverse.smcp_server import run_stdio_server; run_stdio_server()"
        )
        self.proc = subprocess.Popen(
            [_PYTHON, "-c", code],
            cwd=str(cwd),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.log,
            text=True,
            bufsize=1,
        )
        self.root = root
        try:
            self._request(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "selection-test", "version": "1.0.0"},
                },
                timeout=240,
            )
            self.proc.stdin.write(
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})
                + "\n"
            )
            self.proc.stdin.flush()
        except Exception:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *exc):
        if self.proc:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
            try:
                self.proc.terminate()
                self.proc.wait(timeout=10)
            except Exception:
                self.proc.kill()
        if self.log:
            self.log.close()
        return False

    def _request(self, method, params, timeout=120):
        self._id += 1
        want = self._id
        self.proc.stdin.write(
            json.dumps(
                {"jsonrpc": "2.0", "id": want, "method": method, "params": params}
            )
            + "\n"
        )
        self.proc.stdin.flush()
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(f"server exited rc={self.proc.returncode}")
            ready, _, _ = select.select([self.proc.stdout], [], [], 1.0)
            if not ready:
                continue
            line = self.proc.stdout.readline()
            if not line.strip().startswith("{"):
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if message.get("id") == want:
                return message
        raise TimeoutError(f"no answer to {method} within {timeout}s")

    def list_tools(self):
        message = self._request("tools/list", {})
        return sorted(t["name"] for t in message["result"]["tools"])

    def call(self, name, arguments):
        """The JSON a gateway tool returned, or the MCP text when it is not JSON."""
        message = self._request("tools/call", {"name": name, "arguments": arguments})
        result = message.get("result") or {}
        if message.get("error"):
            return {"_rpc_error": message["error"].get("message")}
        payload = result.get("structuredContent")
        if payload is None:
            for block in result.get("content") or []:
                if block.get("type") == "text":
                    try:
                        return json.loads(block["text"])
                    except ValueError:
                        return {
                            "_text": block["text"],
                            "_is_error": bool(result.get("isError")),
                        }
        return payload if payload is not None else {"_empty": True}

    def loaded_categories(self):
        payload = self.call("list_tools", {"mode": "categories"})
        for key in ("categories", "by_category"):
            if isinstance(payload.get(key), (dict, list)):
                return set(payload[key])
        return {k for k, v in payload.items() if isinstance(v, (list, dict))}


def _is_unloaded(payload, category):
    """The "declared but not loaded" answer, as opposed to a bare "not found"."""
    text = json.dumps(payload)
    return (
        '"availability": "not_loaded"' in text
        and "not found" not in text.lower()
        and f"category '{category}'" in text
    )


# ---------------------------------------------------------------------------
# A workspace profile preloaded the catalogue
# ---------------------------------------------------------------------------


def test_compact_categories_with_a_workspace_profile_serve_only_that_category():
    with _Server(["--compact-mode", "--categories", "pubmed"], "seeded") as server:
        assert (server.root / "ws" / "profile.yaml").is_file(), (
            "no workspace profile existed"
        )

        assert set(server.list_tools()) == GATEWAY
        loaded = server.loaded_categories()
        assert "pubmed" in loaded and HIDDEN_CATEGORY not in loaded, (
            f"{len(loaded)} categories loaded for --categories pubmed"
        )


def test_compact_says_a_tool_outside_its_categories_is_not_loaded():
    """The gateway's answer for a filter-hidden tool, and its difference from an unknown one."""
    with _Server(["--compact-mode", "--categories", "pubmed"], "seeded") as server:
        info = server.call(
            "get_tool_info", {"tool_names": HIDDEN, "detail_level": "description"}
        )
        run = server.call("execute_tool", {"tool_name": HIDDEN, "arguments": {}})
        unknown_info = server.call(
            "get_tool_info", {"tool_names": UNKNOWN, "detail_level": "description"}
        )
        unknown_run = server.call(
            "execute_tool", {"tool_name": UNKNOWN, "arguments": {}}
        )

    assert info["name"] == HIDDEN and _is_unloaded(info, HIDDEN_CATEGORY), info
    assert info["error"] == run["error"], "get_tool_info and execute_tool disagreed"
    assert run["status"] == "error" and _is_unloaded(run, HIDDEN_CATEGORY), run
    assert run["error_details"]["details"]["reason"] == "category_not_loaded"
    assert "--categories clinvar" in " ".join(run["error_details"]["next_steps"])
    # The controls keep the wording they have always had.
    assert unknown_info == {"name": UNKNOWN, "error": "not found"}
    assert (
        unknown_run["error"] == f"Tool '{UNKNOWN}' not found even after loading tools"
    )
    assert unknown_run["error_details"]["details"] == {}


def test_direct_allowlist_with_a_workspace_profile_advertises_only_the_allowlist():
    """Direct mode exposes the allowlisted tools themselves; there is no gateway here."""
    with _Server(["--include-tools", OFFLINE_TOOL, HIDDEN], "seeded") as server:
        advertised = set(server.list_tools())
        allowed = server.call(OFFLINE_TOOL, OFFLINE_ARGS)
        outside = server.call("PubMed_search_articles", {})

    assert advertised == {OFFLINE_TOOL, HIDDEN, "find_tools"}, (
        f"{len(advertised)} tools advertised for an allowlist of two"
    )
    assert allowed.get("status") != "error", allowed
    assert outside.get("_is_error") and "Unknown tool" in outside.get("_text", ""), (
        outside
    )


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--exclude-tools", OFFLINE_TOOL),
        ("--exclude-categories", "clinical_calculators"),
        ("--exclude-tool-types", "ClinicalCalculatorTool"),
    ],
)
def test_direct_exclusions_with_a_workspace_profile_are_applied(flag, value):
    with _Server([flag, value], "seeded") as server:
        advertised = server.list_tools()

    assert OFFLINE_TOOL not in advertised, f"{flag} {value} was ignored"
    assert any(name.startswith("PubMed_") for name in advertised), "the rest is gone"


# ---------------------------------------------------------------------------
# No workspace: the allowlist is honoured, and the gateway must survive it
# ---------------------------------------------------------------------------


def test_compact_allowlist_keeps_the_gateway_and_serves_only_the_allowlist():
    with _Server(
        ["--compact-mode", "--include-tools", OFFLINE_TOOL, HIDDEN], "none"
    ) as server:
        # No workspace PROFILE was applied. (~/.tooluniverse itself may appear:
        # the loader writes its missing-key template there.)
        assert not (server.root / "home" / ".tooluniverse" / "profile.yaml").exists()
        assert not (server.root / "cwd" / ".tooluniverse").exists()
        advertised = set(server.list_tools())
        inside = server.call(
            "execute_tool", {"tool_name": OFFLINE_TOOL, "arguments": OFFLINE_ARGS}
        )
        spec = server.call(
            "get_tool_info", {"tool_names": HIDDEN, "detail_level": "description"}
        )
        outside = server.call(
            "execute_tool", {"tool_name": "PubMed_search_articles", "arguments": {}}
        )

    assert advertised == GATEWAY, f"compact mode advertised {sorted(advertised)}"
    assert inside.get("status") != "error", inside
    assert spec.get("name") == HIDDEN and "error" not in spec, spec
    assert _is_unloaded(outside, "pubmed"), outside


# ---------------------------------------------------------------------------
# A tool gated on an LLM key: the same answer from every gateway path
# ---------------------------------------------------------------------------


def test_an_agent_gated_on_an_llm_key_is_not_reported_as_nonexistent():
    from tooluniverse.agentic_tool import AgenticTool

    if AgenticTool.has_any_api_keys():
        pytest.skip("an LLM key is set in this environment, so no agent is gated")

    with _Server(["--compact-mode"], "none") as server:
        info = server.call(
            "get_tool_info", {"tool_names": AGENT, "detail_level": "description"}
        )
        run = server.call("execute_tool", {"tool_name": AGENT, "arguments": {}})
        grep = server.call("grep_tools", {"pattern": AGENT, "field": "name"})

    assert "requires at least one API key" in info["error"], info
    assert "not found" not in info["error"].lower()
    assert "requires at least one API key" in run["error"], run
    offered_by_run = run["error"].split("API key:", 1)[1].split(".")[0]
    offered_by_info = info["error"].split("API key:", 1)[1].split(".")[0]
    assert offered_by_run == offered_by_info
    assert grep["total_matches"] == 0
    assert grep["gated_matches"][0]["name"] == AGENT
    assert grep["gated_matches"][0]["any_of"] is True


# ---------------------------------------------------------------------------
# A hidden agent names its second gate; either spelling of a long name resolves
# ---------------------------------------------------------------------------

AGENT_CATEGORY = "drug_discovery_agents"
LONG_TOOL = "ADMETAI_predict_solubility_lipophilicity_hydration"
LONG_CATEGORY = "admetai"


def _abbreviation(name):
    """The registered spelling of a name too long to register, by the real rule."""
    from tooluniverse import ToolUniverse
    from tooluniverse.tool_name_utils import shorten_tool_name

    return shorten_tool_name(name, ToolUniverse.MAX_TOOL_NAME_LENGTH)


def test_compact_says_a_hidden_agent_also_needs_an_llm_key():
    """Loading the category is only the first gate an agent has to pass."""
    with _Server(["--compact-mode", "--categories", "pubmed"], "seeded") as server:
        info = server.call(
            "get_tool_info", {"tool_names": AGENT, "detail_level": "description"}
        )
        run = server.call("execute_tool", {"tool_name": AGENT, "arguments": {}})
        ordinary = server.call(
            "get_tool_info", {"tool_names": HIDDEN, "detail_level": "description"}
        )

    assert info["name"] == AGENT and _is_unloaded(info, AGENT_CATEGORY), info
    assert "LLM API key" in info["error"]
    assert "not found" not in info["error"].lower()
    assert run["error"] == info["error"], "get_tool_info and execute_tool disagreed"
    assert run["error_details"]["details"]["agent"] is True
    assert any("LLM API key" in step for step in run["error_details"]["next_steps"])
    # A hidden tool that is not an agent is not sent looking for a key.
    assert "LLM" not in ordinary["error"], ordinary


def test_compact_explains_the_abbreviated_spelling_of_a_hidden_long_name():
    """Either spelling of a loaded long name resolves; a hidden one must not differ."""
    short = _abbreviation(LONG_TOOL)
    assert short != LONG_TOOL, "the fixture name is not abbreviated at all"
    with _Server(["--compact-mode", "--categories", "pubmed"], "seeded") as server:
        by_short = server.call(
            "get_tool_info", {"tool_names": short, "detail_level": "description"}
        )
        run = server.call("execute_tool", {"tool_name": short, "arguments": {}})
        unknown = server.call(
            "get_tool_info", {"tool_names": short + "X", "detail_level": "description"}
        )

    assert by_short["name"] == short and _is_unloaded(by_short, LONG_CATEGORY), by_short
    assert LONG_TOOL in by_short["error"], "the documented spelling was not named"
    assert run["status"] == "error" and run["error"] == by_short["error"], run
    assert f"--categories {LONG_CATEGORY}" in " ".join(
        run["error_details"]["next_steps"]
    )
    assert unknown == {"name": short + "X", "error": "not found"}


def test_direct_advertises_a_long_name_under_its_registered_spelling():
    """The abbreviation table is for tools that are not loaded. A loaded one keeps
    the name the registry gave it, which is what the host is told to call."""
    with _Server(["--include-tools", LONG_TOOL], "seeded") as server:
        advertised = set(server.list_tools())

    assert advertised == {_abbreviation(LONG_TOOL), "find_tools"}, advertised
