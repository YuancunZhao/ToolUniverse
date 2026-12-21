"""`tu run` tells a person what a lookup result says about itself.

`lookup_status` is the project's standardized word for how a data-source lookup
went -- ``found``, ``not_found``, ``service_error``, ``rate_limited`` or
``invalid_query`` -- and only ``not_found`` may feed later verification. A
verified gnomAD miss carries it with an ``absence`` block (a miss is not AC=0,
not a zero frequency, not a statement that the site was callable), a
``self_test`` (the positive control that makes the miss a verified one), and the
IDs to cite.

In text mode the CLI printed one line: ``Error: gnomAD API error: Variant not
found``. The status, the absence note, the control and the IDs were dropped --
visible only with ``--json``. Measured on ``2a954637`` (2026-12-21).

The text rendering now discloses what the envelope carries, after the error
summary it already printed. ``--json`` and ``--raw`` are untouched: the whole
envelope is printed as valid JSON, and the text mode never edits it.
"""

import copy
import json
from types import SimpleNamespace

import pytest

import tooluniverse.cli as cli

pytestmark = pytest.mark.unit

CONTROL_ID = "1-169549811-C-T"
MISS = {
    "status": "error",
    "error": "gnomAD API error: Variant not found",
    "url": "https://gnomad.broadinstitute.org/api",
    "status_code": 200,
    "detail": None,
    "data": None,
    "error_code": "not_found",
    "retryable": False,
    "variant_id_as_requested": "chr1:100:A:G",
    "query": {
        "variant_id": "1-100-A-G",
        "dataset": "gnomad_r4",
        "reference_genome": "GRCh38",
        "dataset_release": "4.1",
    },
    "lookup_status": "not_found",
    "self_test": {"passed": True, "cached": True, "error_code": None, "error": None},
    "diagnostics": {"positive_control": {"passed": True}, "refresh": False},
    "absence": {
        "status": "not_verified",
        "reason": "lookup_miss_is_not_a_verified_absence",
        "detectability": {"status": "snv_site", "allele_specific": True},
        "note": (
            "gnomAD has no record of this allele in dataset 'gnomad_r4'. That is "
            "a lookup miss: it is not AC=0, not a zero frequency, and not a "
            "statement that the site was callable."
        ),
    },
    "observation_reuse": {
        "observation_id": "gnomad_" + "a" * 64,
        "reused": True,
        "refresh": False,
        "fresh_lookup": "not_found",
        "outcome": None,
        "reason": "not_found",
    },
}
# An error envelope with no lookup in it: must render exactly as it did.
PLAIN_ERROR = {
    "status": "error",
    "error": "PDBe API error: 404 Client Error: Not Found for url: https://example/zzzz",
    "error_details": {"type": "ToolUnavailableError"},
    "suggestions": ["PDB_search"],
}
SUCCESS = {"status": "success", "data": {"value": 1}}


def _render(result):
    return cli._render_run(result)


# --- a verified miss ----------------------------------------------------------------


def test_a_verified_miss_shows_its_status_absence_control_and_ids():
    """At base only ``Error: gnomAD API error: Variant not found`` was printed."""
    rendered = _render(MISS)

    lines = rendered.splitlines()
    # The summary it always printed comes first, unchanged.
    assert lines[0] == "Error: gnomAD API error: Variant not found"
    assert "Lookup status: not_found" in lines
    assert "Absence: not_verified — lookup_miss_is_not_a_verified_absence" in lines
    assert "  " + MISS["absence"]["note"] in lines
    assert "Positive control: passed (cached)" in lines
    assert (
        "IDs: variant_id_as_requested=chr1:100:A:G, variant_id=1-100-A-G, "
        f"observation_id=gnomad_{'a' * 64}" in lines
    )


def test_the_miss_is_never_rendered_as_a_zero_or_an_absence():
    """The note says what a miss is not, and the text adds no number of its own."""
    rendered = _render(MISS)

    assert "it is not AC=0, not a zero frequency" in rendered
    assert "AC=0" not in rendered.replace("it is not AC=0, not a zero frequency", "")
    assert "af=0" not in rendered and "AF=0" not in rendered


def test_an_indel_miss_keeps_its_uncertain_absence():
    """The status and reason are the tool's; the renderer repeats them."""
    indel = copy.deepcopy(MISS)
    indel["absence"] = {
        "status": "uncertain",
        "reason": "allele_detectability_uncertain",
        "detectability": {"status": "indel", "allele_specific": False},
        "note": "For an indel or a multi-base allele the absence stays uncertain.",
    }

    lines = _render(indel).splitlines()

    assert "Absence: uncertain — allele_detectability_uncertain" in lines
    assert "  For an indel or a multi-base allele the absence stays uncertain." in lines


# --- other lookup outcomes: the status is disclosed, nothing is invented ------------


def test_a_rate_limit_says_so_and_cannot_be_read_as_a_miss():
    """A 429 is `rate_limited`, never `not_found`; the control says it failed."""
    limited = copy.deepcopy(MISS)
    limited.update(
        error="gnomAD API error: 429 Too Many Requests",
        error_code="rate_limited",
        lookup_status="rate_limited",
        retryable=True,
    )
    limited.pop("absence")
    limited["self_test"] = {
        "passed": False,
        "cached": False,
        "error_code": "rate_limited",
        "error": "gnomAD positive-control self-test failed",
    }

    lines = _render(limited).splitlines()

    assert "Lookup status: rate_limited" in lines
    assert "Positive control: failed (rate_limited)" in lines
    assert not any(line.startswith("Absence:") for line in lines)
    assert "not_found" not in "\n".join(lines)


def test_a_failed_control_is_named_with_its_code():
    """A miss without a passing control is not verified; the control says why."""
    unverified = copy.deepcopy(MISS)
    unverified["self_test"] = {
        "passed": False,
        "cached": False,
        "error_code": "self_test_mismatch",
        "error": "expected 1-169549811-C-T but received other",
    }

    assert (
        "Positive control: failed (self_test_mismatch)"
        in _render(unverified).splitlines()
    )


def test_only_the_ids_that_are_present_are_listed():
    """No observation offered: no observation id, and no empty placeholder."""
    bare = copy.deepcopy(MISS)
    bare.pop("observation_reuse")

    rendered = _render(bare)

    assert "IDs: variant_id_as_requested=chr1:100:A:G, variant_id=1-100-A-G" in rendered
    assert "observation_id" not in rendered


def test_no_ids_at_all_means_no_ids_line():
    bare = copy.deepcopy(MISS)
    for key in ("observation_reuse", "query", "variant_id_as_requested"):
        bare.pop(key)

    assert not any(line.startswith("IDs:") for line in _render(bare).splitlines())


# --- nothing else moved -------------------------------------------------------------


@pytest.mark.parametrize(
    "result", [PLAIN_ERROR, SUCCESS], ids=["plain-error", "success"]
)
def test_a_result_with_no_lookup_renders_exactly_as_before(result):
    """Controls: byte-identical to the rendering that predates this change."""
    rendered = _render(result)

    if result is SUCCESS:
        assert rendered == json.dumps(SUCCESS, indent=2, ensure_ascii=False)
    else:
        assert rendered.splitlines() == [
            "Error: PDBe API error: 404 Client Error: Not Found for url: https://example/zzzz",
            "  Did you mean: PDB_search?",
            "Tips:",
            "  • Check tool name spelling (names are case-sensitive)",
            "  • Run `tu find '<description>'` for natural-language search",
            "  • Run `tu grep <name>` to search by pattern",
        ]


def test_an_empty_lookup_status_block_adds_nothing():
    """A tool that names none of these keys gets the old rendering, nothing more."""
    silent = dict(PLAIN_ERROR, lookup_status=None, absence=None, self_test=None)

    assert _render(silent) == _render(PLAIN_ERROR)


# --- the JSON modes and the envelope itself -----------------------------------------


def _args(**flags):
    return SimpleNamespace(raw=flags.get("raw", False), json=flags.get("json", False))


@pytest.mark.parametrize("flags", [{"json": True}, {"raw": True}], ids=["json", "raw"])
def test_the_json_modes_print_the_whole_envelope_as_valid_json(capsys, flags):
    """The disclosure is for reading; `--json` and `--raw` are for parsing."""
    cli._print_result(MISS, _args(**flags), render_fn=_render)

    out, err = capsys.readouterr()
    assert err == ""
    assert json.loads(out) == MISS
    if flags.get("raw"):
        assert out.count("\n") == 1


def test_text_mode_goes_to_stderr_for_an_error_and_never_edits_the_envelope(capsys):
    """stdout stays clean for piping; the envelope is rendered, not rewritten."""
    before = copy.deepcopy(MISS)

    cli._print_result(MISS, _args(), render_fn=_render)

    out, err = capsys.readouterr()
    assert out == ""
    assert "Lookup status: not_found" in err
    assert MISS == before


def test_a_successful_lookup_still_prints_its_json_and_leaves_stdout_clean(capsys):
    """A found variant is a success envelope: the full JSON, on stdout, as before."""
    found = {
        "status": "success",
        "lookup_status": "found",
        "data": {"variant_id": "1-100-A-G"},
        "self_test": {"passed": True, "cached": True},
    }

    cli._print_result(found, _args(), render_fn=_render)

    out, err = capsys.readouterr()
    assert err == ""
    assert json.loads(out) == found


# --- through `tu run` itself --------------------------------------------------------


class _Engine:
    """Answers every call with one envelope; knows no tool by any other name."""

    def __init__(self, result):
        self.result = result
        self.all_tool_dict = {"gnomad_get_variant_populations": {}}

    def run_one_function(self, _function_call, **_kwargs):
        return copy.deepcopy(self.result)


def _run_cli(monkeypatch, capsys, result, *flags):
    """`tu run <tool> variant_id=...` with the engine replaced; (code, out, err)."""
    import sys

    monkeypatch.setattr(cli, "_get_tu", lambda: _Engine(result))
    # main() reads sys.argv and sets TOOLUNIVERSE_QUIET itself; both are restored.
    monkeypatch.setenv("TOOLUNIVERSE_QUIET", "1")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "tu",
            "run",
            "gnomad_get_variant_populations",
            "variant_id=chr1:100:A:G",
            *flags,
        ],
    )
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    captured = capsys.readouterr()
    return stopped.value.code, captured.out, captured.err


def test_tu_run_text_shows_the_disclosure_on_stderr_and_exits_nonzero(
    monkeypatch, capsys
):
    """A verified miss is still reported as the error envelope the tool returned."""
    code, out, err = _run_cli(monkeypatch, capsys, MISS)

    assert code == 1
    assert out == ""
    assert "Error: gnomAD API error: Variant not found" in err
    assert "Lookup status: not_found" in err
    assert "Positive control: passed" in err
    assert "variant_id_as_requested=chr1:100:A:G" in err


def test_tu_run_json_prints_only_the_envelope_on_stdout(monkeypatch, capsys):
    code, out, err = _run_cli(monkeypatch, capsys, MISS, "--json")

    assert code == 1
    assert json.loads(out) == MISS
    assert "Lookup status" not in out + err


def test_miss_receipt_ids_and_storage_failures_are_visible():
    miss = dict(
        MISS,
        frequency_evidence=[
            {"observation_id": "gnomad_new"},
            {"observation_error": "read only"},
        ],
    )
    text = _render(miss)
    assert text.count("observation_id=gnomad_new") == 1
    assert "Observation storage: read only" in text
