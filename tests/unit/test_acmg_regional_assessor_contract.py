"""The assessor's published contract admits the inputs its code reads.

``ACMG_assess_regional_missense_constraint`` accepts an optional
``variant_position.reference_genome`` and pauses with
``variant_assembly_mismatch`` when it differs from the assembly the MCR source
is built on (docs/gnomad_regional_missense_constraint.md). The framework
validates every call against the catalog entry before the tool runs, so a
field the entry does not list never reaches the code. The handoff the source
tool documents was refused with ``ToolValidationError`` --
``'reference_genome' was unexpected`` -- until the entry listed the field,
which the source tool's own commit left to integration. The source tool was
reached over MCP in tests/integration/test_acmg_evidence_replay_stdio.py; this
file keeps the published contract and the code reading the same inputs.
"""

import json
from copy import deepcopy
from pathlib import Path

import pytest

from tooluniverse.clinical_calculators_tool import ClinicalCalculatorTool

pytestmark = pytest.mark.unit

CATALOG = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "tooluniverse"
    / "data"
    / "clinical_calculators_tools.json"
)
ENTRY = next(
    tool
    for tool in json.loads(CATALOG.read_text(encoding="utf-8"))
    if tool["name"] == "ACMG_assess_regional_missense_constraint"
)
SOURCE = (
    "https://storage.googleapis.com/gcp-public-data--gnomad/papers/2026-rmc/"
    "gnomad_v4.1.1_non_outlier_mcrs.tsv"
)


def _handoff(reference_genome="GRCh38"):
    """The handoff docs/gnomad_regional_missense_constraint.md documents."""
    arguments = {
        "gene": "TESTGENE",
        "transcript": "ENST00000123456.2",
        "consequence": "missense_variant",
        "variant_position": {"chrom": "chr3", "position": 150},
        "oe": 0.18,
        "oe_source": {
            "dataset": "gnomad_mcr",
            "version": "4.1.1",
            "metric": "regional_missense_oe",
            "region_id": "synthetic-mcr",
            "url": SOURCE,
            "transcript": "ENST00000123456",
            "assembly": "GRCh38",
            "chrom": "chr3",
            "start": 100,
            "end": 200,
            "region_count": 2,
        },
        "calibration": "2026_v3",
        "missense_mechanism": "common",
        "depletion_evidence": {"supported": True, "source": SOURCE},
        "cspec": {
            "status": "no_released_spec",
            "pm1_defined": False,
            "calibration_allowed": True,
        },
    }
    if reference_genome is not None:
        arguments["variant_position"]["reference_genome"] = reference_genome
    return arguments


def _tool():
    return ClinicalCalculatorTool(deepcopy(ENTRY))


def _message(error):
    return getattr(error, "message", str(error))


def test_published_schema_lists_the_declared_variant_assembly():
    """The entry lists every key the assessor reads under `variant_position`."""
    position = ENTRY["parameter"]["properties"]["variant_position"]
    assert set(position["properties"]) == {"chrom", "position", "reference_genome"}
    assert position["additionalProperties"] is False
    assert position["required"] == ["chrom", "position"]
    declared = position["properties"]["reference_genome"]
    assert declared["type"] == ["string", "null"]
    assert "GRCh37" in declared["description"] and "GRCh38" in declared["description"]
    assert "variant_assembly_mismatch" in declared["description"]


def test_omitting_the_assembly_is_unchanged():
    """A caller that does not declare the assembly gets what it always got."""
    arguments = _handoff(reference_genome=None)
    tool = _tool()
    assert tool.validate_parameters(arguments) is None
    result = tool.run(arguments)
    assert (result["status"], result["criterion"], result["reason"]) == (
        "met",
        "PP2",
        "calibrated_threshold_met",
    )


def test_a_matching_assembly_passes_the_framework_and_changes_nothing():
    arguments = _handoff("GRCh38")
    tool = _tool()
    assert tool.validate_parameters(arguments) is None
    assert tool.run(arguments) == tool.run(_handoff(reference_genome=None))


def test_a_mismatched_assembly_reaches_the_assessor_through_validation():
    """The pause is the assessor's own: validation lets the field through."""
    arguments = _handoff("GRCh37")
    tool = _tool()
    assert tool.validate_parameters(arguments) is None
    result = tool.run(arguments)
    assert (result["status"], result["reason"]) == (
        "needs_review",
        "variant_assembly_mismatch",
    ), result
    assert "variant_position.reference_genome" in result["rationale"]
    assert result["evidence_record"] is None


@pytest.mark.parametrize("declared", ["hg19", "GRCH38", ""])
def test_an_unrecognised_assembly_is_refused_by_the_assessor_with_its_reason(
    declared,
):
    """A label that names nothing is the assessor's structured error, named."""
    arguments = _handoff(declared)
    tool = _tool()
    assert tool.validate_parameters(arguments) is None
    result = tool.run(arguments)
    assert (result["status"], result["reason"]) == ("error", "invalid_variant_position")
    assert "GRCh37 or GRCh38" in result["error"]
    assert repr(declared) in result["error"]
    assert result["evidence_record"] is None


def test_variant_position_stays_closed():
    """Listing one field did not loosen the object: another is still refused."""
    arguments = _handoff()
    arguments["variant_position"]["assembly"] = "GRCh38"
    error = _tool().validate_parameters(arguments)
    assert error is not None
    assert "'assembly' was unexpected" in _message(error)


def test_a_position_across_assemblies_is_never_compared():
    """The mismatch is answered before anyone asks whether the base is inside."""
    arguments = _handoff("GRCh37")
    arguments["variant_position"]["position"] = 999
    tool = _tool()
    assert tool.validate_parameters(arguments) is None
    assert tool.run(arguments)["reason"] == "variant_assembly_mismatch"
