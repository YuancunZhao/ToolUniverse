"""scripts/verify_acmg_evidence_chain.py grew DSH3 cases without breaking DSH2.

The verifier runs against whatever ToolUniverse the launching interpreter
imports, so its new cases switch on what that backend declares, never on this
checkout. These tests pin that gating, the case selection and the synthetic
fixtures without loading a tool catalog or starting a server.
"""

import importlib.util
import sys
from pathlib import Path

import tooluniverse
import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "verify_acmg_evidence_chain.py"


@pytest.fixture(scope="module")
def verifier():
    spec = importlib.util.spec_from_file_location("verify_acmg_evidence_chain", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _Backend:
    """The smallest ToolUniverse stand-in: a registry and one canned answer."""

    def __init__(self, names, answer=None):
        self.all_tool_dict = {name: {} for name in names}
        self.answer = answer
        self.calls = []

    def run_one_function(self, call):
        self.calls.append(call["name"])
        return self.answer


def _declaring(verifier, **changes):
    """A backend whose ACMG_get_workflow_info answers with ``changes`` applied."""
    data = {
        "tooluniverse_version": tooluniverse.__version__,
        "workflow_contract": 3,
        "capabilities": sorted(verifier.DSH3_CAPABILITIES),
        **changes,
    }
    backend = _Backend(
        verifier.REQUIRED | verifier.DSH3_TOOLS,
        {"status": "success", "data": data},
    )
    return backend, tooluniverse.__version__


def test_default_offline_run_selects_every_case_but_the_opt_in_sensitivity(verifier):
    """H and I are routine; S runs only when asked for."""
    assert verifier.selected_cases(None, False, False) == set("ABCDEFGHI")
    assert verifier.selected_cases(None, True, False) == set("AEFG")
    assert verifier.selected_cases("a,s", False, False) == {"A", "S"}
    assert verifier.selected_cases("A", False, True) == {"A", "S"}
    with pytest.raises(RuntimeError):
        verifier.selected_cases("S", True, False)
    with pytest.raises(RuntimeError):
        verifier.selected_cases("A,Z", False, False)


def test_dsh3_tests_are_discovered_by_name_not_listed_by_hand(verifier):
    """Every DSH3 worker adds a file; the group must not need editing for it."""
    (pattern,) = verifier.TEST_GROUPS["I"]
    assert pattern == "test_acmg_dsh3*.py"
    assert (ROOT / "tests/unit" / "test_acmg_dsh3_acceptance_verifier.py").match(
        pattern
    )


def test_backend_without_workflow_info_is_reported_as_pre_dsh3(verifier):
    """A DSH2 backend is skipped with a reason; it is neither failed nor passed."""
    backend = _Backend(verifier.REQUIRED)
    info = verifier.contract(backend, "1.5.12+acmg.dsh2")
    assert info["dsh3"] is False and info["workflow_contract"] is None
    assert "ACMG_get_workflow_info" in info["reason"]
    assert info["expected_version"] == "1.5.12+acmg.dsh2"
    assert info["tooluniverse_version"] == tooluniverse.__version__
    assert backend.calls == []


def test_workflow_info_must_report_contract_3_and_the_expected_version(verifier):
    """What the backend says about itself is what the DSH3 cases key on."""
    backend, version = _declaring(verifier)
    info = verifier.contract(backend, version)
    assert info["dsh3"] is True and info["workflow_contract"] == 3
    assert info["reason"] is None
    assert info["capabilities"] == sorted(verifier.DSH3_CAPABILITIES)
    assert backend.calls == ["ACMG_get_workflow_info"]
    for changes in ({"workflow_contract": 2}, {"tooluniverse_version": "0.0"}):
        backend, version = _declaring(verifier, **changes)
        with pytest.raises(RuntimeError):
            verifier.contract(backend, version)


def test_requiring_dsh3_fails_only_an_older_backend(verifier):
    """--require-dsh3 turns a skip into a failure and must not touch a good one."""
    verifier.require_dsh3({"dsh3": True, "reason": None})
    with pytest.raises(RuntimeError, match="not registered"):
        verifier.require_dsh3(
            {"dsh3": False, "reason": "ACMG_get_workflow_info is not registered"}
        )


def test_dsh3_cases_run_or_say_why_they_did_not(verifier):
    """One gate serves H, I and S: a reason when skipped, otherwise the result."""
    reason = "ACMG_get_workflow_info is not registered"
    assert verifier.gated({"dsh3": False, "reason": reason}, lambda: "ran") == (
        "skipped: " + reason
    )
    assert verifier.gated({"dsh3": True}, lambda: "ran") == "ran"


def test_child_processes_cannot_reach_the_network(verifier, monkeypatch):
    """The in-process HTTP block does not cover the CLI and MCP children."""
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NO_PROXY", "internal.example")
    env = verifier.offline_env()
    assert {
        env[k] for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
    } == {"http://127.0.0.1:9"}
    assert env["NO_PROXY"] == env["no_proxy"] == "localhost,127.0.0.1,::1"


def test_entrypoints_refuse_to_run_under_pythonpath(verifier, monkeypatch):
    """PYTHONPATH redirects every process to one tree and would hide a wrong install."""
    monkeypatch.setenv("PYTHONPATH", "/some/checkout/src")
    monkeypatch.setattr(
        verifier.subprocess, "run", lambda *a, **k: pytest.fail("a child was started")
    )
    with pytest.raises(RuntimeError, match="unset PYTHONPATH"):
        verifier.entrypoints(object(), {"dsh3": False, "reason": "unused"})


def test_schema_error_fixture_fails_before_any_resolution_is_loaded(verifier):
    """Two faults in separate objects, 28 criteria and no real snapshot."""
    request = verifier.schema_error_request()
    assert len(request["evidence"]) == 28
    assert request["variant_context"]["reference_genome"] == "wrong"
    assert request["rule_context"]["combination_method"] == 4
    assert "resolution_receipt" not in request["rule_context"]


def test_expected_version_comes_from_the_project_table(verifier):
    """Other tables carry a version too; only [project] is the package's."""
    text = (
        '[project]\nname = "tooluniverse"\nversion = "1.5.12+acmg.dsh3"\n\n'
        '[tool.other]\nversion = "9.9.9"\n'
    )
    assert verifier.project_version(text) == "1.5.12+acmg.dsh3"
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert verifier.checkout_version() == verifier.project_version(pyproject)


def test_sensitivity_fixture_changes_the_classification(verifier):
    """The RELA case is worth running only while the policies disagree."""
    assert {values[0] for values in verifier.DRAFTS.values()} == {"not_met", "met"}
    outcomes = {values[2:] for values in verifier.DRAFTS.values()}
    outcomes.add(verifier.LEGACY[2:])
    assert outcomes == {(5, "VUS"), (6, "Likely Pathogenic")}
