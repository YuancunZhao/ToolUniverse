"""`tu run` and `tu test` must not read a null `error` as a failure.

`ACMG_assess_ps4_lrcalc` always writes `error` beside its result and leaves it
null when nothing failed: a research-only model answer comes back as
`{"status": "model_only", "reason": "no_selected_rule", "error": null, ...}`.
`cmd_run` exited non-zero on the mere presence of the key, `_print_result`
routed the rendered result to stderr as if it were an error, `_render_run`
replaced the whole result with "Error: unknown error", and `tu test` reported
"tool returned error: None" through `_tool_error_message`.

A null error is an empty slot, not a failure. An error status still fails,
with or without a message, and a non-null error still fails everything below.

The tests are hermetic: `_get_tu` is replaced with a stub whose
`run_one_function` returns a canned envelope, so nothing below the CLI runs
and the shared `disable_network` fixture blocks `Session.request` underneath
it. The last group drives the real PS4 tool through the same CLI path,
offline, so the envelope is the tool's own rather than a copy of it.
"""

import argparse
import copy
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tooluniverse import cli

pytestmark = pytest.mark.unit

TOOL = "ACMG_assess_ps4_lrcalc"

# The top-level shape of the real model-only answer, trimmed.
MODEL_ONLY = {
    "status": "model_only",
    "reason": "no_selected_rule",
    "rationale": (
        "No CSpec resolution was selected, so there is no VCEP rule to "
        "authorize a PS4 record"
    ),
    "error": None,
    "reasons": [
        {
            "code": "no_selected_rule",
            "detail": (
                "No CSpec resolution was selected, so there is no VCEP rule to "
                "authorize a PS4 record"
            ),
        }
    ],
    "missing_dependency": None,
    "aggregation": {
        "status": "single_cohort",
        "lr": 5.2913217335503795,
        "model_direction": "pathogenic",
        "model_strength": "Moderate",
        "blocked_reasons": [],
    },
    "rule_authorization": {"authorized": False, "permitted_strengths": []},
    "recommendation": {
        "criterion": None,
        "scorable": False,
        "strength": None,
        "points": None,
        "model_strength": "Moderate",
    },
    "evidence_record": None,
    "warnings": [],
}
# The same tool when something really failed: an error status and a message.
FAILED = {
    "status": "error",
    "error": "PS4 calculation failed: cohort denominators are missing",
    "error_details": {"retriable": False, "type": "ValidationError"},
}
# An error status that carries no message is still an error.
SILENT_ERROR = {"status": "error", "error": None, "reasons": []}
# A tool-layer error that lacks `status` is caught by its message.
ERROR_WITHOUT_STATUS = {"error": "upstream is down"}
FOUND = {"status": "success", "data": {"value": 1}, "error": None}
NO_STATUS = {"error": None, "value": 1}

# Any non-None text: reported as a failure, whatever the wording.
REPORTED = object()

MODES = {"text": (), "json": ("--json",), "raw": ("--raw",)}


class _Engine:
    """Answers every call with one envelope; knows no tool by any other name."""

    def __init__(self, result, tool_def=None):
        self.result = result
        self.all_tool_dict = {TOOL: tool_def if tool_def is not None else {}}
        self.calls = []

    def run_one_function(self, function_call, **_kwargs):
        self.calls.append(copy.deepcopy(function_call))
        return copy.deepcopy(self.result)


def _run_cli(monkeypatch, capsys, result, *flags, arguments=()):
    """`tu run <tool> [args] [flags]` with the engine replaced.

    Returns (exit code, stdout, stderr, the calls the engine received).
    """
    engine = _Engine(result)
    monkeypatch.setattr(cli, "_get_tu", lambda: engine)
    # main() reads sys.argv and sets TOOLUNIVERSE_QUIET itself; both are restored.
    monkeypatch.setenv("TOOLUNIVERSE_QUIET", "1")
    monkeypatch.setattr(sys, "argv", ["tu", "run", TOOL, *arguments, *flags])
    try:
        cli.main()
    except SystemExit as stopped:
        code = stopped.code
    else:
        code = 0  # a successful command returns; the interpreter exits 0
    captured = capsys.readouterr()
    return code, captured.out, captured.err, engine.calls


def _run_cmd_test(monkeypatch, capsys, result, use_json=False):
    """Run cmd_test on one canned result; (exit code or None, stdout)."""
    engine = _Engine(result, tool_def={"name": TOOL, "description": "x"})
    monkeypatch.setattr(cli, "_get_tu", lambda: engine)
    namespace = argparse.Namespace(
        tool_name=TOOL, args_json=json.dumps({"q": 1}), config=None, json=use_json
    )
    code = None
    try:
        cli.cmd_test(namespace)
    except SystemExit as stopped:
        code = stopped.code
    return code, capsys.readouterr().out


# --- the shared predicate ----------------------------------------------------------


@pytest.mark.parametrize(
    "result,expected",
    [
        (MODEL_ONLY, None),
        (FOUND, None),
        (NO_STATUS, None),
        (SILENT_ERROR, REPORTED),
        ({"status": "error", "error": "upstream is down"}, "upstream is down"),
        (ERROR_WITHOUT_STATUS, "upstream is down"),
        (dict(MODEL_ONLY, error="boom"), "boom"),
        # Controls: unchanged behaviour. A success status decides, and an
        # openFDA count row is data even though it carries an `error` key.
        ({"status": "success", "error": "ignored"}, None),
        ([{"error": "API request failed: 503"}], "API request failed: 503"),
        ([{"term": "NAUSEA", "count": 62, "error": None}], None),
        ("plain text", None),
    ],
    ids=[
        "model_only",
        "success",
        "no_status",
        "error_status_without_message",
        "error_status",
        "error_without_status",
        "model_only_with_message",
        "success_decides",
        "list_sentinel",
        "count_row",
        "text",
    ],
)
def test_tool_error_message_reads_a_null_error_as_no_error(result, expected):
    message = cli._tool_error_message(copy.deepcopy(result))

    if expected is REPORTED:
        assert message is not None
    else:
        assert message == expected


# --- `tu run`: exit code and streams, in every output mode -------------------------


@pytest.mark.parametrize("flags", MODES.values(), ids=MODES)
def test_tu_run_exits_zero_for_a_model_only_result(monkeypatch, capsys, flags):
    """The model answer is the result: printed in full, on stdout, exit 0."""
    before = copy.deepcopy(MODEL_ONLY)

    code, out, err, _ = _run_cli(monkeypatch, capsys, MODEL_ONLY, *flags)

    assert code == 0, (code, out, err)
    assert json.loads(out) == MODEL_ONLY
    assert "model_only" not in err and "Error" not in err
    assert MODEL_ONLY == before  # rendered, never rewritten
    if flags == MODES["raw"]:
        assert out.count("\n") == 1


@pytest.mark.parametrize("flags", MODES.values(), ids=MODES)
def test_tu_run_exits_one_for_a_genuine_error(monkeypatch, capsys, flags):
    """A real failure is unchanged: exit 1, the summary on stderr in text mode."""
    code, out, err, _ = _run_cli(monkeypatch, capsys, FAILED, *flags)

    assert code == 1
    if flags:
        assert json.loads(out) == FAILED
        assert "PS4 calculation failed" not in err
    else:
        assert out == ""
        assert "Error: PS4 calculation failed" in err


@pytest.mark.parametrize("flags", MODES.values(), ids=MODES)
def test_tu_run_exits_one_for_an_error_status_without_a_message(
    monkeypatch, capsys, flags
):
    code, out, err, _ = _run_cli(monkeypatch, capsys, SILENT_ERROR, *flags)

    assert code == 1
    if flags:
        assert json.loads(out) == SILENT_ERROR
    else:
        assert out == "" and "Error" in err


@pytest.mark.parametrize("flags", MODES.values(), ids=MODES)
def test_tu_run_exits_one_for_an_error_without_a_status(monkeypatch, capsys, flags):
    code, out, err, _ = _run_cli(monkeypatch, capsys, ERROR_WITHOUT_STATUS, *flags)

    assert code == 1
    if flags:
        assert json.loads(out) == ERROR_WITHOUT_STATUS
    else:
        assert out == "" and "Error: upstream is down" in err


@pytest.mark.parametrize("result", [FOUND, NO_STATUS], ids=["success", "no_status"])
def test_tu_run_exits_zero_for_a_null_error_on_other_results(
    monkeypatch, capsys, result
):
    code, out, err, _ = _run_cli(monkeypatch, capsys, result)

    assert code == 0
    assert json.loads(out) == result
    assert err == ""


def test_tu_run_passes_the_arguments_through_untouched(monkeypatch, capsys):
    arguments = {"variant_context": {"variant": "NM_999999.1:c.1000C>T"}, "cohorts": []}

    code, _, _, calls = _run_cli(
        monkeypatch, capsys, MODEL_ONLY, arguments=(json.dumps(arguments),)
    )

    assert code == 0
    assert calls == [
        {
            "name": "execute_tool",
            "arguments": {"tool_name": TOOL, "arguments": arguments},
        }
    ]


# --- the renderers -----------------------------------------------------------------


def test_render_run_prints_a_model_only_result_rather_than_an_error_summary():
    rendered = cli._render_run(MODEL_ONLY)

    assert rendered == json.dumps(MODEL_ONLY, indent=2, ensure_ascii=False)
    assert "Error" not in rendered


def test_render_run_still_summarises_a_genuine_error():
    rendered = cli._render_run(FAILED)

    assert rendered.splitlines()[0] == "Error: " + FAILED["error"]
    assert cli._render_run(SILENT_ERROR).startswith("Error:")


def _args(**flags):
    return SimpleNamespace(raw=flags.get("raw", False), json=flags.get("json", False))


@pytest.mark.parametrize(
    "result,stream",
    [
        (MODEL_ONLY, "out"),
        (NO_STATUS, "out"),
        (FOUND, "out"),
        (FAILED, "err"),
        (SILENT_ERROR, "err"),
        (ERROR_WITHOUT_STATUS, "err"),
    ],
    ids=[
        "model_only",
        "no_status",
        "success",
        "genuine_error",
        "error_status_without_message",
        "error_without_status",
    ],
)
def test_print_result_routes_by_whether_there_is_an_error(capsys, result, stream):
    """stdout stays clean for piping: only a real error is rendered to stderr."""
    cli._print_result(result, _args(), render_fn=cli._render_run)

    captured = capsys.readouterr()
    printed = getattr(captured, stream)
    other = getattr(captured, "err" if stream == "out" else "out")

    assert printed != "" and other == ""


# --- `tu test` ---------------------------------------------------------------------


@pytest.mark.parametrize("use_json", [False, True], ids=["text", "json"])
def test_tu_test_passes_a_model_only_result(
    monkeypatch, capsys, disable_network, use_json
):
    code, out = _run_cmd_test(monkeypatch, capsys, MODEL_ONLY, use_json)

    assert code is None  # every test passed
    if use_json:
        summary = json.loads(out)
        assert (summary["status"], summary["passed"], summary["failed"]) == (
            "success",
            1,
            0,
        )
        assert summary["tests"][0]["failures"] == []
    else:
        assert "All 1 test(s) passed" in out
        assert "tool returned error" not in out


@pytest.mark.parametrize("use_json", [False, True], ids=["text", "json"])
@pytest.mark.parametrize(
    "result",
    [FAILED, SILENT_ERROR, ERROR_WITHOUT_STATUS],
    ids=["genuine_error", "error_status_without_message", "error_without_status"],
)
def test_tu_test_still_fails_every_real_error(
    monkeypatch, capsys, disable_network, result, use_json
):
    code, out = _run_cmd_test(monkeypatch, capsys, result, use_json)

    assert code == 1
    if use_json:
        summary = json.loads(out)
        assert (summary["status"], summary["failed"]) == ("error", 1)
        assert any("error" in failure for failure in summary["tests"][0]["failures"])
    else:
        assert "1/1 test(s) failed" in out
        assert "tool returned error" in out


# --- the real PS4 tool through the real CLI path -----------------------------------


def _ps4_catalog():
    catalog = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "tooluniverse"
        / "data"
        / "clinical_calculators_tools.json"
    )
    return {
        config["name"]: config
        for config in json.loads(catalog.read_text(encoding="utf-8"))
    }


class _RealPS4Engine:
    """`execute_tool` for one tool: the registered class, the catalog's config."""

    def __init__(self):
        self.config = _ps4_catalog()[TOOL]
        self.all_tool_dict = {TOOL: self.config}

    def run_one_function(self, function_call, **_kwargs):
        from tooluniverse.clinical_calculators_tool import ClinicalCalculatorTool

        assert function_call["name"] == "execute_tool"
        call = function_call["arguments"]
        assert call["tool_name"] == TOOL
        return ClinicalCalculatorTool(self.config).run(call["arguments"])


@pytest.mark.parametrize("flags", MODES.values(), ids=MODES)
def test_the_real_model_only_answer_exits_zero_through_tu_run(
    monkeypatch, capsys, disable_network, flags
):
    example = _ps4_catalog()[TOOL]["test_examples"][0]
    monkeypatch.setattr(cli, "_get_tu", _RealPS4Engine)
    monkeypatch.setenv("TOOLUNIVERSE_QUIET", "1")
    monkeypatch.setattr(sys, "argv", ["tu", "run", TOOL, json.dumps(example), *flags])

    try:
        cli.main()
    except SystemExit as stopped:
        code = stopped.code
    else:
        code = 0  # a successful command returns; the interpreter exits 0

    captured = capsys.readouterr()
    result = json.loads(captured.out)

    assert code == 0, captured.err
    assert result["status"] == "model_only"
    assert result["reason"] == "no_selected_rule"
    assert "error" in result and result["error"] is None
    assert "model_only" not in captured.err
