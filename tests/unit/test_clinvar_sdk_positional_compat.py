"""Regression guard for the fixed-upstream ClinVar SDK positional contract.

The generated wrapper keeps ``gene, condition, variant_id, variant_name,
max_results, limit, offset, clinical_significance, gene_symbol, significance,
query`` in that order. A seven-argument call therefore carries variant name,
result count and offset without shifting them. New code should still prefer
keyword arguments; array and JSON-array-string inputs remain supported.

The shared client is mocked in memory; no test reaches NCBI, and the REAL
generated wrapper file is imported (not a re-implementation).
"""

import inspect
from unittest.mock import patch

import pytest

from tooluniverse.clinvar_tool import ClinVarSearchVariants
from tooluniverse.tools import ClinVar_search_variants

pytestmark = pytest.mark.unit


class _CapturingClient:
    """Stand-in for the shared client; records the submitted payload."""

    def __init__(self):
        self.captured = None

    def run_one_function(self, payload, **_kwargs):
        self.captured = payload
        return {"status": "success", "data": {}}


def test_upstream_positional_parameters_keep_their_order():
    parameters = list(inspect.signature(ClinVar_search_variants).parameters)
    assert parameters[:11] == [
        "gene",
        "condition",
        "variant_id",
        "variant_name",
        "max_results",
        "limit",
        "offset",
        "clinical_significance",
        "gene_symbol",
        "significance",
        "query",
    ]


def test_upstream_positional_call_preserves_variant_name_count_and_offset():
    client = _CapturingClient()
    with patch(
        "tooluniverse.tools.ClinVar_search_variants.get_shared_client",
        return_value=client,
    ):
        ClinVar_search_variants("HBB", None, None, "c.20A>T", 10, None, 5)

    arguments = client.captured["arguments"]
    assert arguments["gene"] == "HBB"
    assert arguments["variant_name"] == "c.20A>T"
    assert arguments["max_results"] == 10
    assert arguments["offset"] == 5


def test_max_results_keyword_passes_through():
    client = _CapturingClient()
    with patch(
        "tooluniverse.tools.ClinVar_search_variants.get_shared_client",
        return_value=client,
    ):
        ClinVar_search_variants("BRCA1", max_results=10)

    arguments = client.captured["arguments"]
    assert arguments["gene"] == "BRCA1"
    assert arguments["max_results"] == 10
    assert "variant_name" not in arguments


def test_variant_name_keyword_string_passes_through():
    client = _CapturingClient()
    with patch(
        "tooluniverse.tools.ClinVar_search_variants.get_shared_client",
        return_value=client,
    ):
        ClinVar_search_variants(gene="CYP2C19", variant_name="c.681G>A")

    arguments = client.captured["arguments"]
    assert arguments["gene"] == "CYP2C19"
    assert arguments["variant_name"] == "c.681G>A"


def test_variant_name_keyword_list_passes_through():
    client = _CapturingClient()
    with patch(
        "tooluniverse.tools.ClinVar_search_variants.get_shared_client",
        return_value=client,
    ):
        ClinVar_search_variants(variant_name=["rs4244285", "rs4986893"])

    arguments = client.captured["arguments"]
    assert arguments["variant_name"] == ["rs4244285", "rs4986893"]


# --------------------------------------------------------------------------- #
# Follow-up 2026-10-14 naming correction: these two tests DIRECTLY
# instantiate the handler against the REGISTERED config (schema validation
# via validate_parameters; return_schema field presence). They do NOT go
# through any MCP transport -- the exercised-through-a-real-SMCP-
# registration check lives in test_clinvar_malformed_summary_records.py
# (fastmcp in-memory client, all HTTP mocked).
# --------------------------------------------------------------------------- #
def _registered_config():
    from pathlib import Path

    from tooluniverse.utils import read_json_list

    for tool_config in read_json_list(
        Path(__file__).resolve().parents[2]
        / "src"
        / "tooluniverse"
        / "data"
        / "clinvar_tools.json"
    ):
        if tool_config.get("name") == "ClinVar_search_variants":
            return tool_config
    raise AssertionError("ClinVar_search_variants not found in clinvar_tools.json")


def test_direct_handler_with_registered_config_accepts_array_variant_name():
    tool = ClinVarSearchVariants(_registered_config())
    error = tool.validate_parameters(
        {"gene": "CYP2C19", "variant_name": ["rs4244285", "c.681G>A"]}
    )
    assert error is None, error


def test_registered_return_schema_exposes_completeness_fields():
    """Static schema inspection of the registered config (no handler call,
    no MCP transport)."""
    schema = _registered_config()["return_schema"]
    data_properties = schema["properties"]
    assert "details_complete" in data_properties
    assert "missing_variant_ids" in data_properties
    assert "warnings" in data_properties
