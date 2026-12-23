"""`ACMG_validate_evidence` takes a calculator request in either of two shapes.

`ACMG_calculate_classification` takes `variant_context`, `rule_context`,
`evidence` and `blocking_issues` at the top level, while its preflight required
`{"request": {...}}`. A caller that passed the calculator's own shape to the
preflight got ``acmg_validate_evidence calculation error: 'request'`` (a
KeyError surfaced as a tool failure), and a caller that passed both shapes got
an answer from ``request`` alone with the top-level fields silently ignored.

The preflight now accepts either shape. When both are supplied they must agree:
a field that differs is rejected by name, and no shape wins. The calculator is
untouched -- it still takes only its top-level shape, and its catalogue entry is
not edited here.

Everything runs offline against a synthetic worksheet. Each behavioural test
failed at base ``2a954637`` for the reason its docstring gives; the two
controls (the calculator's behaviour and its entry) passed there and still do.
"""

import copy
import hashlib
import inspect
import json
from pathlib import Path

import jsonschema
import pytest

from tooluniverse import cspec_runtime
from tooluniverse.clinical_calculators_tool import ClinicalCalculatorTool

pytestmark = pytest.mark.unit

CATALOG = (
    Path(__file__).resolve().parents[2]
    / "src/tooluniverse/data/clinical_calculators_tools.json"
)
ENTRIES = {
    entry["name"]: entry for entry in json.loads(CATALOG.read_text(encoding="utf-8"))
}
CALCULATOR_KEYS = ("variant_context", "rule_context", "evidence", "blocking_issues")


def _run(name, **arguments):
    return ClinicalCalculatorTool({"name": name, "fields": {"calculator": name}}).run(
        arguments
    )


def _tool(name):
    """The tool as the engine builds it, with the catalogue's own config."""
    return ClinicalCalculatorTool(copy.deepcopy(ENTRIES[name]))


@pytest.fixture
def worksheet(tmp_path, monkeypatch):
    """A prepared worksheet from a synthetic generic (no-applicable-spec) scene."""
    cache = tmp_path / "cspec"
    cache.mkdir()
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(cache))
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path / "obs"))
    scene = {
        "gene": "RELA",
        "mondo_id": "MONDO:0032659",
        "inheritance_id": "HP:0000006",
        "criterion": None,
    }
    identity = {"spec_id": None, "version": None, "rule_set_id": None}
    material = {
        "identity": identity,
        "resolution_status": "no_applicable_spec",
        "scene": scene,
    }
    digest = hashlib.sha256(cspec_runtime._canonical(material).encode()).hexdigest()
    snapshot_id = "cspec_" + digest
    response = dict(
        identity,
        scene=scene,
        resolution_id=snapshot_id,
        resolution_status="no_applicable_spec",
        material_sha256=digest,
        combination_method="tavtigian2020",
        historical=False,
        current_index_reconfirmed=True,
    )
    (cache / f"{snapshot_id}.json").write_text(
        json.dumps(
            {
                "resolution_id": snapshot_id,
                "material_sha256": digest,
                "response": response,
                "scene": scene,
                "public_material": material,
            }
        )
    )
    result = _run(
        "acmg_prepare_evidence",
        resolution_id=snapshot_id,
        variant="NM_021975.4:c.1515_1516del",
        genomic_id="11-65431321-TCG-T",
        reference_genome="GRCh38",
    )
    assert result["status"] == "success", result
    return result["data"]["request"]


def _met(worksheet, code, strength):
    row = next(r for r in worksheet["evidence"] if r["criterion"] == code)
    row.update(
        status="met",
        strength=strength,
        rationale=f"Synthetic evidence for {code}",
        source_refs=["synthetic:fixture"],
        rule_refs=["synthetic:rule"],
        evidence_ids=[f"obs:{code}"],
        source_facts=[
            {
                "source_id": "synthetic:fixture",
                "subject_id": "synthetic:subject",
                "observation_type": "fixture",
                "observation_id": f"observation:{code}",
            }
        ],
    )


def _top_level(worksheet):
    """The calculator's own shape: the four top-level fields and nothing else."""
    return {key: copy.deepcopy(worksheet[key]) for key in CALCULATOR_KEYS}


# --- the top-level shape is preflighted like the wrapped one --------------------


def test_the_calculator_shape_is_preflighted_like_the_wrapped_shape(worksheet):
    """At base: ``acmg_validate_evidence calculation error: 'request'``."""
    wrapped = _run("acmg_validate_evidence", request=worksheet)
    top_level = _run("acmg_validate_evidence", **_top_level(worksheet))

    assert wrapped["status"] == "success"
    assert top_level == wrapped
    assert top_level["data"]["classification"] is None
    assert "point_contributions" not in top_level["data"]


def test_a_complete_review_is_ready_through_the_top_level_shape(worksheet):
    """The shape changes nothing about the verdict: a sound review is ready."""
    worksheet["rule_context"]["applicable_rules_complete"] = True
    _met(worksheet, "PVS1", "Strong")

    data = _run("acmg_validate_evidence", **_top_level(worksheet))["data"]

    assert data["ready"] is True and data["errors"] == []


@pytest.mark.parametrize(
    "damage, expected_path",
    [
        # Caught by the schema: a met record without a strength.
        ("strength", "evidence[27].strength"),
        # Caught by the calculator's own check, on a sound complete review:
        # the disease is not the one the scene resolved.
        ("disease", "variant_context.disease"),
    ],
)
def test_the_top_level_shape_collects_the_same_errors_as_the_wrapped_shape(
    worksheet, damage, expected_path
):
    """A damaged worksheet reports the same problems whichever shape carries it."""
    worksheet["rule_context"]["applicable_rules_complete"] = True
    _met(worksheet, "PVS1", None if damage == "strength" else "Strong")
    if damage == "disease":
        worksheet["variant_context"]["disease"] = "AIFBL3"

    wrapped = _run("acmg_validate_evidence", request=worksheet)
    top_level = _run("acmg_validate_evidence", **_top_level(worksheet))

    assert top_level == wrapped
    assert top_level["data"]["ready"] is False
    assert expected_path in {error["path"] for error in top_level["data"]["errors"]}


def test_a_partial_top_level_shape_reports_each_missing_field(worksheet):
    """Only `evidence` supplied: the three absent fields are named, in one pass.

    A missing required property is a schema error, reported at the parent's
    path and naming the property -- the same report the wrapped shape gives.
    """
    result = _run("acmg_validate_evidence", evidence=worksheet["evidence"])

    assert result["status"] == "success", result
    errors = result["data"]["errors"]
    assert {error["path"] for error in errors} == {""}
    for field in ("variant_context", "rule_context", "blocking_issues"):
        assert any(f"'{field}' is a required property" in e["detail"] for e in errors)
    assert result["data"]["ready"] is False


def test_an_unexpected_top_level_field_is_reported_and_never_dropped(worksheet):
    """A caller-supplied classification is refused, not quietly ignored."""
    arguments = dict(_top_level(worksheet), classification="Pathogenic", total_score=12)

    result = _run("acmg_validate_evidence", **arguments)

    assert result["status"] == "success", result
    reported = json.dumps(result["data"]["errors"])
    assert "classification" in reported and "total_score" in reported
    assert result["data"]["ready"] is False


# --- both shapes at once ---------------------------------------------------------


def test_identical_shapes_supplied_together_are_accepted(worksheet):
    """Repetition is not a conflict: the answer equals the wrapped shape's."""
    both = dict(_top_level(worksheet), request=copy.deepcopy(worksheet))

    assert _run("acmg_validate_evidence", **both) == _run(
        "acmg_validate_evidence", request=worksheet
    )


def _add_a_record(worksheet, field):
    changed = copy.deepcopy(worksheet[field])
    if field == "evidence":
        changed.append(copy.deepcopy(changed[0]))
    elif field == "blocking_issues":
        changed.append({"code": "note", "severity": "material", "message": "x"})
    elif field == "variant_context":
        changed["genomic_id"] = "11-65431321-TCG-TT"
    else:
        changed["applicable_rules_complete"] = not changed["applicable_rules_complete"]
    assert changed != worksheet[field]
    return changed


def _drop_the_field(worksheet, field):
    """The wrapped copy lacks the field the top-level shape supplies."""
    partial = {key: worksheet[key] for key in CALCULATOR_KEYS if key != field}
    return partial, copy.deepcopy(worksheet[field])


@pytest.mark.parametrize("field", CALCULATOR_KEYS)
@pytest.mark.parametrize("change", ["differs", "absent-from-request"])
def test_a_field_that_differs_between_the_shapes_is_rejected_by_name(
    worksheet, field, change
):
    """At base the top-level fields were ignored and `request` answered alone."""
    if change == "differs":
        wrapped, top_level = copy.deepcopy(worksheet), _top_level(worksheet)
        top_level[field] = _add_a_record(worksheet, field)
    else:
        wrapped, value = _drop_the_field(worksheet, field)
        top_level = {field: value}

    result = _run("acmg_validate_evidence", request=wrapped, **top_level)

    assert result["status"] == "error"
    assert result["error_code"] == "conflicting_request_forms"
    assert result["error_details"]["fields"] == [field]
    assert field in result["error"]
    # Neither shape is preflighted: there is no answer to prefer.
    assert "ready" not in result and "data" not in result


def test_every_conflicting_field_is_reported_in_one_pass(worksheet):
    """Two fields disagree: both are named, in one refusal."""
    top_level = _top_level(worksheet)
    top_level["evidence"] = _add_a_record(worksheet, "evidence")
    top_level["blocking_issues"] = _add_a_record(worksheet, "blocking_issues")

    result = _run("acmg_validate_evidence", request=worksheet, **top_level)

    assert result["status"] == "error"
    assert result["error_details"]["fields"] == ["blocking_issues", "evidence"]


def test_an_unexpected_field_beside_a_request_is_reported_not_merged(worksheet):
    """Nothing at the top level is dropped because `request` is present."""
    before = copy.deepcopy(worksheet)

    result = _run("acmg_validate_evidence", request=worksheet, classification="Benign")

    assert result["status"] == "success", result
    assert any(
        "classification" in error["detail"] for error in result["data"]["errors"]
    )
    # Reported from a copy: the field was not written into the caller's request.
    assert worksheet == before


def test_a_request_that_is_not_an_object_beside_the_calculator_shape_is_a_conflict(
    worksheet,
):
    """A list cannot agree with anything, so the two shapes cannot both stand."""

    result = _run(
        "acmg_validate_evidence",
        request=[{"variant_context": "x"}],
        **_top_level(worksheet),
    )

    assert result["status"] == "error"
    assert result["error_code"] == "conflicting_request_forms"
    assert result["error_details"]["fields"] == sorted(CALCULATOR_KEYS)


def test_a_request_that_is_not_an_object_alone_is_still_a_collected_error():
    """Unchanged from base: the schema check reports the non-object."""

    result = _run("acmg_validate_evidence", request=["not", "an", "object"])

    assert result["status"] == "success"
    assert result["data"]["errors"][0]["path"] == ""
    assert "is not of type 'object'" in result["data"]["errors"][0]["detail"]


def test_conflicting_shapes_leave_the_callers_objects_untouched(worksheet):
    """The adapter copies; it never edits what the caller passed."""
    top_level = _top_level(worksheet)
    top_level["blocking_issues"] = _add_a_record(worksheet, "blocking_issues")
    before = copy.deepcopy((worksheet, top_level))

    _run("acmg_validate_evidence", request=worksheet, **top_level)

    assert (worksheet, top_level) == before


# --- no shape at all -------------------------------------------------------------


def test_no_shape_at_all_names_both_accepted_shapes():
    """At base: ``acmg_validate_evidence calculation error: 'request'``."""

    result = _run("acmg_validate_evidence")

    assert result["status"] == "error"
    assert result["error_code"] == "invalid_request"
    for name in ("request", *CALCULATOR_KEYS):
        assert name in result["error"]
    assert "calculation error" not in result["error"]


# --- the catalogue entry and the SDK wrapper -------------------------------------


def _parameter_schema():
    return ENTRIES["ACMG_validate_evidence"]["parameter"]


@pytest.mark.parametrize(
    "shape",
    ["wrapped", "top-level", "partial-top-level", "both"],
)
def test_the_parameter_schema_admits_both_shapes(worksheet, shape):
    """The engine validates arguments against this schema before the handler."""
    top_level = _top_level(worksheet)
    arguments = {
        "wrapped": {"request": worksheet},
        "top-level": top_level,
        "partial-top-level": {"evidence": worksheet["evidence"]},
        "both": dict(top_level, request=copy.deepcopy(worksheet)),
    }[shape]

    assert _tool("ACMG_validate_evidence").validate_parameters(arguments) is None


@pytest.mark.parametrize(
    "arguments",
    [{}, {"request": {}, "classification": "Pathogenic"}, {"gene": "BRCA1"}],
    ids=["empty", "extra-field", "unknown-field"],
)
def test_the_parameter_schema_still_refuses_what_it_refused(arguments):
    """Relaxing the shape opened no door: empty, extra and unknown stay refused."""
    assert _tool("ACMG_validate_evidence").validate_parameters(arguments) is not None


def test_the_parameter_schema_hoists_the_shape_without_re_validating_it():
    """The top-level fields carry their type and nothing more.

    Were they declared with the calculator's constraints, an incomplete
    worksheet in the top-level shape would be refused by the engine before the
    preflight could collect its errors -- unlike the same worksheet wrapped.
    """
    schema = _parameter_schema()

    # The optional reported_literature rides beside either shape, typed only.
    assert set(schema["properties"]) == {
        "request",
        *CALCULATOR_KEYS,
        "reported_literature",
    }
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is False
    # Not required: either shape alone is a complete call. Not free: {} is not.
    assert "required" not in schema
    assert schema["minProperties"] == 1
    for key in CALCULATOR_KEYS:
        expected = "array" if key in ("evidence", "blocking_issues") else "object"
        assert schema["properties"][key]["type"] == expected
        assert set(schema["properties"][key]) == {"type", "description"}
    literature = schema["properties"]["reported_literature"]
    assert literature["type"] == "array"
    assert set(literature) == {"type", "description"}
    assert schema["properties"]["request"] == {
        "type": "object",
        "description": (
            "Full ACMG_calculate_classification request to preflight. Nested "
            "errors are collected in the response."
        ),
    }


def test_the_return_schema_declares_the_error_paths_and_only_what_they_emit():
    """Each error envelope validates, names no undeclared key, and is load-bearing."""
    schema = ENTRIES["ACMG_validate_evidence"]["return_schema"]
    declared = set(schema["properties"])
    top_level = {"variant_context": {}, "rule_context": {}, "evidence": []}

    envelopes = [
        _run("acmg_validate_evidence"),
        _run("acmg_validate_evidence", request={"a": 1}, **top_level),
        # The success envelope: what the schema always described.
        _run("acmg_validate_evidence", request={"variant_context": {}}),
    ]
    assert [envelope["status"] for envelope in envelopes] == [
        "error",
        "error",
        "success",
    ]
    for envelope in envelopes:
        assert set(envelope) <= declared, envelope
        jsonschema.validate(envelope, schema)

    # Without the two new declarations nothing extra is admitted, so each
    # error envelope is refused: the declarations are what let it through.
    closed = dict(
        schema,
        additionalProperties=False,
        properties={
            key: value
            for key, value in schema["properties"].items()
            if key not in ("error_code", "error_details")
        },
    )
    for envelope in envelopes[:2]:
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(envelope, closed)


def test_the_calculator_entry_and_behaviour_are_unchanged(worksheet):
    """Controls: passed at base. The calculator takes only its top-level shape."""
    calculator = ENTRIES["ACMG_calculate_classification"]["parameter"]

    assert calculator["required"] == list(CALCULATOR_KEYS)
    assert calculator["additionalProperties"] is False
    assert "request" not in calculator["properties"]

    calculator_tool = _tool("ACMG_calculate_classification")
    wrapped = calculator_tool.run({"request": worksheet})
    assert wrapped["status"] == "error"
    assert wrapped["error"].startswith(
        "ACMG_calculate_classification: missing required field(s): variant_context"
    )
    assert calculator_tool.validate_parameters({"request": worksheet}) is not None
    assert calculator_tool.validate_parameters(_top_level(worksheet)) is None


def test_the_sdk_wrapper_passes_both_shapes_through(monkeypatch):
    """`tooluniverse.tools.ACMG_validate_evidence` offers what the schema admits."""
    import importlib

    # The package re-exports the function under the same name; the module is
    # what holds the client the wrapper calls.
    wrapper = importlib.import_module("tooluniverse.tools.ACMG_validate_evidence")

    sent = []

    class _Client:
        def run_one_function(self, function_call, **_kwargs):
            sent.append(function_call)
            return {"status": "success", "data": {}}

    monkeypatch.setattr(wrapper, "get_shared_client", lambda: _Client())
    function = wrapper.ACMG_validate_evidence
    # `request` stays the first positional parameter: ACMG_validate_evidence(x) as before.
    assert list(inspect.signature(function).parameters)[:5] == [
        "request",
        *CALCULATOR_KEYS,
    ]

    function(request={"variant_context": {}})
    function(variant_context={}, rule_context={}, evidence=[], blocking_issues=[])
    function({"variant_context": {}})

    assert [call["arguments"] for call in sent] == [
        {"request": {"variant_context": {}}},
        {
            "variant_context": {},
            "rule_context": {},
            "evidence": [],
            "blocking_issues": [],
        },
        # The positional call an existing caller makes, unchanged.
        {"request": {"variant_context": {}}},
    ]
