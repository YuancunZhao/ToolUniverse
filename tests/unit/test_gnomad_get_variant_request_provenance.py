"""`gnomad_get_variant` must say which request a miss is a fact about.

A miss from this tool was a bare `not_found` that named neither the dataset
nor the assembly the id had been looked up in, and four caller errors were
reported as something else. Verified live 2026-12-07 against
``variant(variantId, dataset)``:

    13-20189546-AC-A  (GRCh38 id)   gnomad_r4   found
                                    gnomad_r2_1  "Variant not found"
    13-20763685-AC-A  (GRCh37 id)   gnomad_r2_1  found
                                    gnomad_r4    "Variant not found"

The two misses have byte-identical upstream bodies, so nothing in the legacy
envelope could tell "absent from the GRCh38 callset" from "this id does not
exist in GRCh37". For an ACMG frequency criterion that difference is the whole
claim. The fix is additive: every receipt, success or failure, carries a
top-level `query` block (variant_id, dataset, reference_genome,
dataset_release) describing the request as normalised and sent, and the
caller errors are named:

    invalid_variant_id   gnomAD's "Invalid variant ID" was `graphql_error`
    invalid_dataset      an unknown DatasetId is served as HTTP 500 and was
                         reported `upstream_unavailable`, retryable; a
                         `dataset` given as an empty string is refused here,
                         before anything is sent
    variant_mismatch     a success about another variant was a success

The block describes the request, and states nothing it cannot know:

    reference_genome  only for a dataset id gnomAD is known to serve
                      (GNOMAD_DATASET_IDS, exact spelling). For any other id,
                      including one gnomAD is about to reject, it is null, and
                      the assembly on `data` is never a fallback guess either.
    dataset_release   null for every dataset. The browser API's `gnomad_r4` is
                      a rolling dataset; the "4.1" pin belongs to the
                      all-sites files and to the AF/FAF and allele-number
                      receipts, which keep it and are not touched.

The tool opts in through its own catalog entry; nothing changes for the other
tools on the class, which `TestToolsThatDoNotOptInAreUntouched` pins.

Responses below mirror the recorded live shapes. No network:
`requests.Session.post` is patched.
"""

import json
from pathlib import Path
from unittest.mock import patch

import jsonschema
import pytest
import requests

from tooluniverse.gnomad_allele_number import OFFICIAL_ALL_SITES_RELEASES
from tooluniverse.gnomad_tool import (
    GNOMAD_DATASET_IDS,
    gnomADGetVariantPopulations,
    gnomADGraphQLQueryTool,
    parse_variant_id_lenient,
    request_bound_assembly,
    resolve_dataset_assembly,
)

pytestmark = pytest.mark.unit

CATALOG = (
    Path(__file__).resolve().parents[2] / "src/tooluniverse/data/gnomad_tools.json"
)
GNOMAD_TOOLS = json.loads(CATALOG.read_text(encoding="utf-8"))
ENTRY = next(e for e in GNOMAD_TOOLS if e["name"] == "gnomad_get_variant")
POPULATIONS_ENTRY = next(
    e for e in GNOMAD_TOOLS if e["name"] == "gnomad_get_variant_populations"
)

# gnomAD's own answers, as recorded 2026-12-07. `rsid` and `genome` really are
# null for the G>A sibling; `exome` really is null under the genomes-only r3.
GJB2_GRCH38 = {
    "variant_id": "13-20189546-AC-A",
    "chrom": "13",
    "pos": 20189546,
    "ref": "AC",
    "alt": "A",
    "rsid": "rs80338939",
    "genome": {"af": 0.006268023860628646, "an": 151882, "ac": 952},
    "exome": {"af": 0.007131226053639847, "an": 1461600, "ac": 10423},
}
GJB2_GRCH37 = {
    "variant_id": "13-20763685-AC-A",
    "chrom": "13",
    "pos": 20763685,
    "ref": "AC",
    "alt": "A",
    "rsid": "rs398123814",
    "genome": {"af": 0.00794663943320355, "an": 31334, "ac": 249},
    "exome": {"af": 0.005967228366792053, "an": 249362, "ac": 1488},
}
# HS6ST1 c.310C>A (p.Arg104Ser) is absent from every dataset; its G>A sibling
# at the same locus is filed in the v4 exomes with AC=0 and no rsID.
HS6ST1_CASE_ID = "2-128318254-G-T"
HS6ST1_SIBLING_GA = {
    "variant_id": "2-128318254-G-A",
    "chrom": "2",
    "pos": 128318254,
    "ref": "G",
    "alt": "A",
    "rsid": None,
    "genome": None,
    "exome": {"af": 0, "an": 1423460, "ac": 0},
}
NOT_FOUND = {"errors": [{"message": "Variant not found"}], "data": {"variant": None}}
INVALID_ID = {"errors": [{"message": "Invalid variant ID"}], "data": {"variant": None}}
# The raw body of the HTTP 500 an unknown DatasetId gets: compact JSON, so the
# quotes inside the message are escaped. The tool only ever sees this text.
DATASET_500_BODY = (
    '{"errors":[{"message":"Variable \\"$dataset\\" got invalid value '
    '\\"gnomad_r9_future\\"; Value \\"gnomad_r9_future\\" does not exist in '
    '\\"DatasetId\\" enum. Did you mean the enum value \\"gnomad_r2_1\\"?"}]}'
)
QUERY_KEYS = {"variant_id", "dataset", "reference_genome", "dataset_release"}


class _Response:
    def __init__(self, body=None, status_code=200, text=""):
        self._body = body
        self.status_code = status_code
        self.text = text
        self.url = "https://gnomad.broadinstitute.org/api"
        self.headers = {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code), response=self)

    def json(self):
        return self._body


def _run(arguments, responder, config=ENTRY):
    """Run the real catalog config against a canned responder.

    The responder receives the GraphQL variables of each request and the
    request's ordinal, and returns one ``_Response``. Backoff sleeps are
    patched out so a retried 429/500 costs no time. Returns
    ``(result, requests_sent)``.
    """
    tool = gnomADGraphQLQueryTool(config)
    calls = []

    def post(url, json=None, **kwargs):
        variables = dict((json or {}).get("variables") or {})
        calls.append({"url": url, "variables": variables})
        return responder(variables, len(calls))

    with (
        patch.object(tool.session, "post", side_effect=post),
        patch("tooluniverse.gnomad_tool.time.sleep", lambda _seconds: None),
    ):
        result = tool.run(arguments)
    return result, calls


def _reset(_variables, _ordinal):
    raise requests.ConnectionError("reset")


def _found(variant):
    return lambda _variables, _n: _Response({"data": {"variant": dict(variant)}})


def _gnomad(found):
    """Answer the way gnomAD does, keyed on BOTH the dataset and the id.

    Keying on the dataset alone answered the GRCh38 id with the GRCh37 record
    -- which is precisely what the mismatch guard exists to refuse.
    """

    def respond(variables, _n):
        variant = found.get((variables["dataset"], variables["variantId"]))
        return _Response({"data": {"variant": dict(variant)}} if variant else NOT_FOUND)

    return respond


# What the live API answered on 2026-12-07: each id resolves only in the
# dataset built on its own assembly.
RECORDED = {
    ("gnomad_r4", GJB2_GRCH38["variant_id"]): GJB2_GRCH38,
    ("gnomad_r2_1", GJB2_GRCH37["variant_id"]): GJB2_GRCH37,
}


# --- catalog contract ---------------------------------------------------------


class TestCatalogEntryOptsInAndNothingElseChanges:
    def test_the_entry_opts_in_without_changing_its_type(self):
        # The type is what the generated registry keys on; it stays as it was.
        assert ENTRY["type"] == "gnomADGraphQLQueryTool"
        assert ENTRY["fields"]["request_provenance"] == "variant_dataset"

    def test_the_upstream_query_and_the_default_dataset_are_unchanged(self):
        """Existing defaults must remain compatible: same query, same default."""
        assert ENTRY["fields"]["default_variables"] == {"dataset": "gnomad_r3"}
        assert ENTRY["parameter"]["properties"]["dataset"]["default"] == "gnomad_r3"
        assert ENTRY["parameter"]["required"] == ["variant_id"]
        assert ENTRY["fields"]["query_schema"] == (
            "query($variantId: String!, $dataset: DatasetId!) { "
            "variant(variantId: $variantId, dataset: $dataset) { "
            "variant_id chrom pos ref alt rsid genome { af an ac } "
            "exome { af an ac } } }"
        )

    def test_no_other_gnomad_tool_opts_in(self):
        opted = [
            e["name"]
            for e in GNOMAD_TOOLS
            if (e.get("fields") or {}).get("request_provenance")
        ]

        assert opted == ["gnomad_get_variant"]

    def test_the_description_documents_the_block_and_the_caller_errors(self):
        description = ENTRY["description"]

        for phrase in (
            "`query`",
            "`dataset_release`",
            "always null: no exact release is asserted",
            "stated only for a dataset id gnomAD is known to serve",
            "never inferred from the dataset name",
            "`invalid_variant_id`",
            "`invalid_dataset`",
            "given as an empty string",
            "`variant_mismatch`",
            "looked up verbatim",
        ):
            assert phrase in description

    def test_the_dataset_parameter_says_a_blank_value_is_refused_not_defaulted(self):
        parameter = ENTRY["parameter"]["properties"]["dataset"]["description"]

        assert "an empty value means the default" not in parameter
        assert (
            "An explicitly empty `dataset` is rejected as `invalid_dataset`"
            in parameter
        )
        assert "omit it (or pass null) to use the default" in parameter

    def test_the_ids_an_assembly_is_stated_for_are_the_ones_the_catalog_lists(self):
        """`GNOMAD_DATASET_IDS` and the entry's allowed values are one list, so
        they cannot drift apart silently. Both are gnomAD's `DatasetId` enum as
        served on 2026-12-07."""
        description = ENTRY["parameter"]["properties"]["dataset"]["description"]
        allowed = description.split("Allowed values: ", 1)[1].split(". ", 1)[0]
        listed = {value.strip() for value in allowed.split(",")}

        assert listed == set(GNOMAD_DATASET_IDS)
        assert len(listed) == 14

    def test_error_branch_declares_the_query_block(self):
        error_branch = ENTRY["return_schema"]["oneOf"][1]

        assert error_branch["required"] == ["error"]
        assert set(error_branch["properties"]["query"]["properties"]) == QUERY_KEYS
        assert (
            "invalid_dataset" in error_branch["properties"]["error_code"]["description"]
        )
        release = error_branch["properties"]["query"]["properties"]["dataset_release"]
        assert "Always null" in release["description"]
        assert "'4.1' for gnomad_r4" not in release["description"]

    def test_success_branch_still_describes_the_data_payload(self):
        """`tu test` validates the unwrapped `data` against this schema, so the
        top-level `query` block must NOT be required here: `data` does not
        carry it, and requiring it would fail every healthy call."""
        success_branch = ENTRY["return_schema"]["oneOf"][0]

        assert success_branch["required"] == ["variant"]
        assert "query" not in success_branch["properties"]

    @pytest.mark.parametrize(
        "variant",
        [GJB2_GRCH38, GJB2_GRCH37, HS6ST1_SIBLING_GA],
    )
    def test_recorded_live_records_satisfy_the_success_schema(self, variant):
        """`genome` and `rsid` are null on real records and were not nullable."""
        result, _ = _run({"variant_id": variant["variant_id"]}, _found(variant))

        assert result["status"] == "success"
        jsonschema.validate(result["data"], ENTRY["return_schema"])

    @pytest.mark.parametrize(
        "arguments,responder",
        [
            ({"variant_id": "13-20189546-AC-A"}, lambda _v, _n: _Response(NOT_FOUND)),
            ({"variant_id": "nope"}, lambda _v, _n: _Response(INVALID_ID)),
            (
                {"variant_id": "13-20189546-AC-A", "dataset": "x"},
                lambda _v, _n: _Response(None, 500, DATASET_500_BODY),
            ),
            ({"variant_id": "13-20189546-AC-A", "dataset": "  "}, _found(GJB2_GRCH38)),
            ({"variant_id": "13-20189546-AC-A", "dataset": "x"}, _reset),
        ],
    )
    def test_every_failure_the_tool_raises_satisfies_the_schema(
        self, arguments, responder
    ):
        result, _ = _run(arguments, responder)

        assert result["status"] == "error"
        assert "query" in result
        jsonschema.validate(result, ENTRY["return_schema"])


# --- the block on success ----------------------------------------------------


class TestQueryBlockOnSuccess:
    def test_the_block_sits_beside_the_legacy_keys_and_names_the_request(self):
        """The same variant under its GRCh37 id in the GRCh37 dataset."""
        result, _ = _run(
            {"variant_id": "13-20763685-AC-A", "dataset": "gnomad_r2_1"},
            _gnomad(RECORDED),
        )

        assert set(result) == {"status", "data", "url", "query"}
        assert result["query"] == {
            "variant_id": "13-20763685-AC-A",
            "dataset": "gnomad_r2_1",
            "reference_genome": "GRCh37",
            "dataset_release": None,
        }
        assert result["data"]["variant"] == GJB2_GRCH37

    def test_an_omitted_dataset_is_reported_as_the_default_that_answered(self):
        result, calls = _run({"variant_id": "13-20189546-AC-A"}, _found(GJB2_GRCH38))

        assert calls[0]["variables"]["dataset"] == "gnomad_r3"
        assert result["query"]["dataset"] == "gnomad_r3"

    def test_existing_success_provenance_is_untouched(self):
        """The `data` disclosure that predates this change keeps its values."""
        result, _ = _run({"variant_id": "13-20189546-AC-A"}, _found(GJB2_GRCH38))

        assert result["data"]["dataset"] == "gnomad_r3"
        assert result["data"]["reference_genome"] == "GRCh38"
        assert result["data"]["variant"] == GJB2_GRCH38

    @pytest.mark.parametrize(
        "dataset,assembly",
        [
            ("gnomad_r4", "GRCh38"),
            ("gnomad_r3", "GRCh38"),
            ("gnomad_r3_non_cancer", "GRCh38"),
            ("gnomad_r2_1", "GRCh37"),
            ("gnomad_r2_1_non_topmed", "GRCh37"),
            ("exac", "GRCh37"),
            ("gnomad_r4_non_ukb", "GRCh38"),
        ],
    )
    def test_assembly_follows_the_dataset_and_no_release_is_asserted(
        self, dataset, assembly
    ):
        result, _ = _run(
            {"variant_id": "13-20189546-AC-A", "dataset": dataset},
            _found(GJB2_GRCH38),
        )

        assert result["query"]["reference_genome"] == assembly
        assert result["query"]["dataset_release"] is None

    def test_the_block_has_exactly_the_four_documented_keys(self):
        result, _ = _run({"variant_id": "13-20189546-AC-A"}, _found(GJB2_GRCH38))

        assert set(result["query"]) == QUERY_KEYS


class TestNoReleaseIsAssertedForALookup:
    """The `gnomad_r4` the browser API serves is a rolling dataset, not the
    frozen v4.1 release, so a lookup receipt names no exact release. Where
    "4.1" was already pinned -- on the AF/FAF receipts and on the allele-number
    receipts -- it stays, and that logic is not touched."""

    @pytest.mark.parametrize(
        "dataset", [*sorted(GNOMAD_DATASET_IDS), "gnomad_r9_future", None]
    )
    def test_the_query_block_asserts_no_release_for_any_dataset(self, dataset):
        arguments = {"variant_id": "13-20189546-AC-A"}
        if dataset is not None:
            arguments["dataset"] = dataset
        result, _ = _run(arguments, _found(GJB2_GRCH38))

        assert result["query"]["dataset_release"] is None

    @pytest.mark.parametrize(
        "dataset,release",
        [
            ("gnomad_r4", "4.1"),
            ("gnomad_r4_non_ukb", None),
            ("gnomad_r3", None),
            ("gnomad_r2_1", None),
        ],
    )
    def test_the_frequency_receipts_keep_their_own_pin(self, dataset, release):
        """`gnomad_get_variant_populations` stored AF/FAF receipts that said
        "4.1" for gnomad_r4 before any of this; it still does."""
        tool = gnomADGetVariantPopulations(POPULATIONS_ENTRY)
        with patch("tooluniverse.gnomad_tool.store_frequency_observation") as store:
            observation = tool._frequency_observation(
                dict(GJB2_GRCH38, reference_genome="GRCh38"),
                dataset,
                "genome",
                "https://gnomad.broadinstitute.org/api",
            )

        assert observation["dataset_release"] == release
        assert store.call_count == 1

    def test_the_allele_number_release_is_untouched(self):
        assert OFFICIAL_ALL_SITES_RELEASES["4.1"]["dataset"] == "gnomad_r4"

    @pytest.mark.parametrize(
        "dataset",
        [
            None,
            "",
            "gnomad_r9_future",
            # A known family, but not an id gnomAD serves: nothing is inferred
            # from the prefix, from another case, or from a neighbouring id.
            "GNOMAD_R4",
            "gnomad_r4 ",
            " gnomad_r4",
            "gnomad_r4_typo",
            "gnomad_r9",
            "gnomad_sv_r4",
            "gnomad_r4_mito",
        ],
    )
    def test_request_bound_assembly_never_falls_back_to_a_guess(self, dataset):
        assert request_bound_assembly(dataset) is None

    def test_request_bound_assembly_is_stated_for_a_known_id_exactly_as_spelled(self):
        assert request_bound_assembly("gnomad_r2_1") == "GRCh37"
        assert request_bound_assembly("gnomad_r4") == "GRCh38"
        assert request_bound_assembly("exac") == "GRCh37"
        # The legacy lookup keeps its prefix match and its GRCh38 fallback;
        # that behaviour is not changed here, which is exactly why the block
        # does not use it.
        assert resolve_dataset_assembly("gnomad_r9_future") == "GRCh38"
        assert resolve_dataset_assembly("GNOMAD_R4") == "GRCh38"

    def test_an_unrecognised_dataset_reports_no_assembly(self):
        result, _ = _run(
            {"variant_id": "13-20189546-AC-A", "dataset": "gnomad_r9_future"},
            _found(GJB2_GRCH38),
        )

        assert result["query"]["reference_genome"] is None
        assert result["query"]["dataset_release"] is None


class TestTheDataBlockStatesNoAssemblyNobodyStated:
    """The disclosure on `data` is under the same rule as the `query` block."""

    def test_a_dataset_gnomad_accepts_but_this_module_does_not_know(self):
        """A dataset released after the id list was recorded: the lookup
        succeeds and nothing is inferred about its assembly, on `data` or on
        `query`."""
        result, _ = _run(
            {"variant_id": "13-20189546-AC-A", "dataset": "gnomad_r9_future"},
            _found(GJB2_GRCH38),
        )

        assert result["status"] == "success"
        assert result["data"]["dataset"] == "gnomad_r9_future"
        assert result["data"]["reference_genome"] is None
        assert "dataset_note" not in result["data"]
        assert result["query"]["reference_genome"] is None

    def test_the_assembly_gnomad_states_in_the_record_wins_over_the_table(self):
        record = dict(GJB2_GRCH38, reference_genome="GRCh37")

        result, _ = _run(
            {"variant_id": "13-20189546-AC-A", "dataset": "gnomad_r4"}, _found(record)
        )

        assert result["data"]["reference_genome"] == "GRCh37"
        # The request is still described as the request: it was bound to GRCh38.
        assert result["query"]["reference_genome"] == "GRCh38"

    def test_a_known_dataset_keeps_its_table_assembly_and_its_callset_note(self):
        record = dict(GJB2_GRCH38, exome=None)

        result, _ = _run(
            {"variant_id": "13-20189546-AC-A", "dataset": "gnomad_r3"}, _found(record)
        )

        assert result["data"]["reference_genome"] == "GRCh38"
        assert "genome-only callset" in result["data"]["dataset_note"]


# --- the block on failure ----------------------------------------------------


class TestQueryBlockOnFailureKeepsTheLegacyEnvelope:
    def test_not_found(self):
        result, _ = _run(
            {"variant_id": "13-20189546-AC-A"}, lambda _v, _n: _Response(NOT_FOUND)
        )

        assert result["status"] == "error"
        assert result["error"] == "Variant not found"
        assert result["error_code"] == "not_found"
        assert result["retryable"] is False
        assert result["data"] is None
        assert result["status_code"] == 200
        assert result["query"]["variant_id"] == "13-20189546-AC-A"

    def test_empty_response(self):
        result, _ = _run(
            {"variant_id": "13-20189546-AC-A"},
            lambda _v, _n: _Response({"data": {"variant": None}}),
        )

        assert result["error_code"] == "empty_response"
        assert result["query"]["dataset"] == "gnomad_r3"

    def test_rate_limited_stays_retryable_with_its_retry_block(self):
        result, calls = _run(
            {"variant_id": "13-20189546-AC-A", "dataset": "gnomad_r4"},
            lambda _v, _n: _Response(None, 429, "<!doctype html>429"),
        )

        assert len(calls) == 3
        assert result["error_code"] == "rate_limited"
        assert result["retryable"] is True
        assert result["retry"]["exhausted"] is True
        assert result["query"] == {
            "variant_id": "13-20189546-AC-A",
            "dataset": "gnomad_r4",
            "reference_genome": "GRCh38",
            "dataset_release": None,
        }

    def test_transport_error(self):
        result, _ = _run(
            {"variant_id": "13-20189546-AC-A"},
            _reset,
        )

        assert result["error_code"] == "transport_error"
        assert result["retryable"] is True
        assert result["query"]["dataset"] == "gnomad_r3"

    def test_an_unrelated_graphql_error_is_left_alone(self):
        body = {"errors": [{"message": "internal server error"}]}
        result, _ = _run(
            {"variant_id": "13-20189546-AC-A"}, lambda _v, _n: _Response(body)
        )

        assert result["error_code"] == "graphql_error"
        assert result["error"] == "internal server error"
        assert "query" in result

    def test_a_genuine_outage_stays_upstream_unavailable_and_retryable(self):
        result, _ = _run(
            {"variant_id": "13-20189546-AC-A", "dataset": "gnomad_r4"},
            lambda _v, _n: _Response(None, 500, "<html>Internal Server Error</html>"),
        )

        assert result["error_code"] == "upstream_unavailable"
        assert result["retryable"] is True
        assert result["query"]["dataset"] == "gnomad_r4"


# --- the same id in two builds -----------------------------------------------


class TestTheSameIdMissesDifferentlyInGnomadR21AndR4:
    """The case that motivated the block: one id, two datasets, two meanings."""

    def test_a_grch38_id_is_found_in_r4_and_misses_in_r2_1(self):
        in_r4, _ = _run(
            {"variant_id": "13-20189546-AC-A", "dataset": "gnomad_r4"},
            _gnomad(RECORDED),
        )
        in_r21, _ = _run(
            {"variant_id": "13-20189546-AC-A", "dataset": "gnomad_r2_1"},
            _gnomad(RECORDED),
        )

        assert in_r4["status"] == "success"
        assert in_r4["query"]["reference_genome"] == "GRCh38"
        assert in_r21["status"] == "error"
        assert in_r21["error_code"] == "not_found"
        assert in_r21["query"]["reference_genome"] == "GRCh37"

    def test_the_grch37_id_is_the_mirror_image(self):
        in_r4, _ = _run(
            {"variant_id": "13-20763685-AC-A", "dataset": "gnomad_r4"},
            _gnomad(RECORDED),
        )
        in_r21, _ = _run(
            {"variant_id": "13-20763685-AC-A", "dataset": "gnomad_r2_1"},
            _gnomad(RECORDED),
        )

        assert in_r4["error_code"] == "not_found"
        assert in_r21["status"] == "success"

    def test_two_identical_misses_carry_different_contexts(self):
        """HS6ST1 c.310C>A is absent everywhere. Upstream says the same thing
        to both datasets; only the `query` block says that one miss was
        evaluated in GRCh38 and the other in GRCh37, so neither can be read
        as a fact about the other's assembly."""
        in_r4, _ = _run(
            {"variant_id": HS6ST1_CASE_ID, "dataset": "gnomad_r4"},
            lambda _v, _n: _Response(NOT_FOUND),
        )
        in_r21, _ = _run(
            {"variant_id": HS6ST1_CASE_ID, "dataset": "gnomad_r2_1"},
            lambda _v, _n: _Response(NOT_FOUND),
        )

        # Indistinguishable without the block.
        for key in (
            "status",
            "error",
            "error_code",
            "retryable",
            "status_code",
            "data",
        ):
            assert in_r4[key] == in_r21[key]
        assert in_r4["error_code"] == "not_found"
        # Distinguishable with it.
        assert in_r4["query"] == {
            "variant_id": HS6ST1_CASE_ID,
            "dataset": "gnomad_r4",
            "reference_genome": "GRCh38",
            "dataset_release": None,
        }
        assert in_r21["query"] == {
            "variant_id": HS6ST1_CASE_ID,
            "dataset": "gnomad_r2_1",
            "reference_genome": "GRCh37",
            "dataset_release": None,
        }

    def test_the_assembly_comes_from_the_dataset_and_never_from_a_coordinate(self):
        """The same coordinate under two datasets is reported in two frames:
        nothing is inferred from how large the position is."""
        assert request_bound_assembly("gnomad_r2_1") == "GRCh37"
        assert request_bound_assembly("gnomad_r4") == "GRCh38"
        # A GRCh38 coordinate asked of a GRCh37 dataset is still GRCh37-bound.
        result, _ = _run(
            {"variant_id": "13-20189546-AC-A", "dataset": "gnomad_r2_1"},
            lambda _v, _n: _Response(NOT_FOUND),
        )

        assert result["query"]["reference_genome"] == "GRCh37"


# --- caller errors -----------------------------------------------------------


class TestCallerErrorsAreNamed:
    @pytest.mark.parametrize(
        "variant_id",
        ["nope", "19-44908822-C", "2-128318254-G-T-C", "19-44908822-C-T-T"],
    )
    def test_invalid_variant_id_is_not_a_graphql_error(self, variant_id):
        result, _ = _run(
            {"variant_id": variant_id, "dataset": "gnomad_r4"},
            lambda _v, _n: _Response(INVALID_ID),
        )

        assert result["status"] == "error"
        assert result["error_code"] == "invalid_variant_id"
        assert result["retryable"] is False
        assert result["data"] is None
        assert variant_id in result["error"]
        assert "chrom-pos-ref-alt" in result["error"]
        assert result["query"]["variant_id"] == variant_id

    def test_an_rsid_is_told_apart_from_a_variant_id(self):
        result, _ = _run(
            {"variant_id": "rs121912728", "dataset": "gnomad_r4"},
            lambda _v, _n: _Response(INVALID_ID),
        )

        assert result["error_code"] == "invalid_variant_id"
        assert "rsID" in result["error"]
        assert "gnomad_search_variants" in result["error"]

    def test_a_missing_id_is_refused_before_any_request(self):
        result, calls = _run(
            {"variant_id": "", "dataset": "gnomad_r4"}, _found(GJB2_GRCH38)
        )

        assert calls == []
        assert result["error_code"] == "invalid_variant_id"
        assert result["retryable"] is False
        assert result["data"] is None
        assert result["query"]["variant_id"] is None
        assert result["query"]["dataset"] == "gnomad_r4"

    @pytest.mark.parametrize(
        # The first two gnomAD rejects outright. The third is on this module's
        # own list of served ids: should gnomAD ever retire it, the assembly
        # this module believed it bound the request to is withdrawn.
        "dataset",
        ["gnomad_r9_future", "GNOMAD_R4", "gnomad_r3_non_cancer"],
    )
    def test_invalid_dataset_is_a_caller_error_not_an_outage(self, dataset):
        body = DATASET_500_BODY.replace("gnomad_r9_future", dataset)
        result, _ = _run(
            {"variant_id": "13-20189546-AC-A", "dataset": dataset},
            lambda _v, _n: _Response(None, 500, body),
        )

        assert result["status"] == "error"
        assert result["error_code"] == "invalid_dataset"
        assert result["retryable"] is False
        assert dataset in result["error"]
        # The legacy envelope is kept, including the status and the retry trace.
        assert result["status_code"] == 500
        assert result["data"] is None
        assert result["retry"]["attempts"] == 3
        assert result["query"]["dataset"] == dataset
        # A dataset gnomAD says does not exist has no assembly to bind to.
        assert result["query"]["reference_genome"] is None
        assert result["query"]["dataset_release"] is None

    @pytest.mark.parametrize("blank", ["", " ", "\t\n"], ids=["empty", "space", "tabs"])
    def test_an_explicitly_blank_dataset_is_refused_before_any_request(self, blank):
        """`dataset=""` is not a request for the default. It is refused here,
        with nothing sent, as the same caller error an unknown dataset gets."""
        result, calls = _run(
            {"variant_id": "13-20189546-AC-A", "dataset": blank}, _found(GJB2_GRCH38)
        )

        assert calls == []
        assert result["status"] == "error"
        assert result["error_code"] == "invalid_dataset"
        assert result["retryable"] is False
        assert result["data"] is None
        assert "empty string" in result["error"]
        assert "Omit it to use this tool's default ('gnomad_r3')" in result["error"]
        assert result["query"] == {
            "variant_id": "13-20189546-AC-A",
            "dataset": blank.strip(),
            "reference_genome": None,
            "dataset_release": None,
        }

    def test_a_null_dataset_is_an_omission_not_a_blank(self):
        result, calls = _run(
            {"variant_id": "13-20189546-AC-A", "dataset": None}, _found(GJB2_GRCH38)
        )

        assert result["status"] == "success"
        assert calls[0]["variables"]["dataset"] == "gnomad_r3"
        assert result["query"]["dataset"] == "gnomad_r3"

    def test_syntax_dataset_transport_and_miss_stay_four_different_things(self):
        """The four ways a lookup fails to produce numbers must never collapse
        into one code: each has a different remedy."""
        bad_syntax, _ = _run(
            {"variant_id": "19-44908822-C"}, lambda _v, _n: _Response(INVALID_ID)
        )
        bad_dataset, _ = _run(
            {"variant_id": "13-20189546-AC-A", "dataset": "gnomad_r9_future"},
            lambda _v, _n: _Response(None, 500, DATASET_500_BODY),
        )
        unreachable, _ = _run({"variant_id": "13-20189546-AC-A"}, _reset)
        absent, _ = _run(
            {"variant_id": "13-20189546-AC-A"},
            lambda _v, _n: _Response(NOT_FOUND),
        )

        codes = {
            result["error_code"]
            for result in (bad_syntax, bad_dataset, unreachable, absent)
        }

        assert codes == {
            "invalid_variant_id",
            "invalid_dataset",
            "transport_error",
            "not_found",
        }
        assert len(codes) == 4
        # Only the transport failure is worth retrying as it stands.
        assert [
            r["retryable"] for r in (bad_syntax, bad_dataset, unreachable, absent)
        ] == [
            False,
            False,
            True,
            False,
        ]

    def test_an_invalid_dataset_is_still_sent_verbatim(self):
        """Only a blank is refused here. Every other dataset id is sent as
        given: gnomAD stays the authority, so a dataset released later is not
        refused on a local list."""
        _, calls = _run(
            {"variant_id": "13-20189546-AC-A", "dataset": "gnomad_r9_future"},
            lambda _v, _n: _Response(None, 500, DATASET_500_BODY),
        )

        assert {c["variables"]["dataset"] for c in calls} == {"gnomad_r9_future"}

    def test_an_unknown_wording_degrades_to_the_legacy_code(self):
        """If gnomAD rephrases the coercion error, it is an outage again, never
        a false `invalid_dataset`."""
        result, _ = _run(
            {"variant_id": "13-20189546-AC-A", "dataset": "gnomad_r9"},
            lambda _v, _n: _Response(None, 500, '{"errors":[{"message":"boom"}]}'),
        )

        assert result["error_code"] == "upstream_unavailable"
        assert result["retryable"] is True


class TestAVerifiedMismatchIsNotASuccess:
    def test_an_answer_about_another_variant_reports_no_numbers(self):
        other = dict(GJB2_GRCH38, variant_id="13-20189547-AC-A", pos=20189547)
        result, _ = _run({"variant_id": "13-20189546-AC-A"}, _found(other))

        assert result["status"] == "error"
        assert result["error_code"] == "variant_mismatch"
        assert result["retryable"] is False
        assert result["data"] is None
        assert result["detail"]["requested"] == {
            "chrom": "13",
            "pos": 20189546,
            "ref": "AC",
            "alt": "A",
        }
        assert result["detail"]["returned"]["pos"] == 20189547
        assert result["query"]["variant_id"] == "13-20189546-AC-A"

    @pytest.mark.parametrize("change", [{"alt": "T"}, {"ref": "AG"}, {"chrom": "14"}])
    def test_each_component_is_checked(self, change):
        result, _ = _run(
            {"variant_id": "13-20189546-AC-A"}, _found(dict(GJB2_GRCH38, **change))
        )

        assert result["error_code"] == "variant_mismatch"

    @pytest.mark.parametrize(
        # gnomAD's parser accepts all of these, and answers with the
        # canonical id. None of them is a mismatch.
        "variant_id",
        [
            "13-20189546-AC-A",
            "chr13-20189546-AC-A",
            "13_20189546_AC_A",
            "013-20189546-AC-A",
            "13-020189546-AC-A",
        ],
    )
    def test_gnomads_lenient_spellings_are_not_mismatches(self, variant_id):
        result, calls = _run({"variant_id": variant_id}, _found(GJB2_GRCH38))

        assert result["status"] == "success", result
        # Sent exactly as given (apart from whitespace), never canonicalised.
        assert calls[0]["variables"]["variantId"] == variant_id
        assert result["query"]["variant_id"] == variant_id

    def test_a_record_that_cannot_be_checked_is_never_a_mismatch(self):
        """A query that does not ask for chrom/pos/ref/alt leaves nothing to
        verify; 'not verifiable' must not become 'different'."""
        config = json.loads(json.dumps(ENTRY))
        config["fields"]["query_schema"] = "query { variant { variant_id } }"
        result, _ = _run(
            {"variant_id": "13-20189546-AC-A"},
            lambda _v, _n: _Response({"data": {"variant": {"variant_id": "x"}}}),
            config,
        )

        assert result["status"] == "success"

    def test_an_id_that_does_not_parse_is_simply_not_cross_checked(self):
        assert parse_variant_id_lenient("rs121912728") is None
        assert parse_variant_id_lenient("nope") is None
        assert parse_variant_id_lenient(" chr13-20189546-ac-a ") == (
            "13",
            20189546,
            "AC",
            "A",
        )


# --- normalisation -----------------------------------------------------------


class TestNormalisationHappensBeforeTheRequestLeaves:
    def test_whitespace_is_stripped_from_both_and_the_block_shows_what_was_sent(self):
        result, calls = _run(
            {"variant_id": " 13-20189546-AC-A ", "dataset": " gnomad_r4 "},
            _found(GJB2_GRCH38),
        )

        assert calls[0]["variables"] == {
            "dataset": "gnomad_r4",
            "variantId": "13-20189546-AC-A",
        }
        assert result["query"]["variant_id"] == "13-20189546-AC-A"
        assert result["query"]["dataset"] == "gnomad_r4"

    def test_nothing_else_is_rewritten(self):
        """The id is not canonicalised and the dataset's case is left alone:
        both are looked up verbatim, and the block describes what was sent."""
        _, calls = _run(
            {"variant_id": "chr13-20189546-ac-a", "dataset": "GNOMAD_R4"},
            lambda _v, _n: _Response(
                None, 500, DATASET_500_BODY.replace("gnomad_r9_future", "GNOMAD_R4")
            ),
        )

        assert calls[0]["variables"] == {
            "dataset": "GNOMAD_R4",
            "variantId": "chr13-20189546-ac-a",
        }


# --- tools that do not opt in ------------------------------------------------


class TestToolsThatDoNotOptInAreUntouched:
    LEGACY = {
        "name": "gnomad_get_variant",
        "fields": {
            "query_schema": "query($variantId: String!, $dataset: DatasetId!) { variant }",
            "variable_map": {"variant_id": "variantId"},
            "default_variables": {"dataset": "gnomad_r3"},
        },
    }

    def test_no_query_block_on_success(self):
        result, _ = _run(
            {"variant_id": "13-20189546-AC-A"}, _found(GJB2_GRCH38), config=self.LEGACY
        )

        assert result["status"] == "success"
        assert "query" not in result

    def test_no_query_block_on_failure(self):
        result, _ = _run(
            {"variant_id": "13-20189546-AC-A"},
            lambda _v, _n: _Response(NOT_FOUND),
            config=self.LEGACY,
        )

        assert result["error_code"] == "not_found"
        assert "query" not in result

    def test_an_invalid_id_stays_a_graphql_error_for_them(self):
        result, _ = _run(
            {"variant_id": "nope"},
            lambda _v, _n: _Response(INVALID_ID),
            config=self.LEGACY,
        )

        assert result["error_code"] == "graphql_error"

    def test_an_invalid_dataset_stays_an_outage_for_them(self):
        result, _ = _run(
            {"variant_id": "13-20189546-AC-A", "dataset": "gnomad_r9"},
            lambda _v, _n: _Response(None, 500, DATASET_500_BODY),
            config=self.LEGACY,
        )

        assert result["error_code"] == "upstream_unavailable"
        assert result["retryable"] is True

    def test_nothing_is_normalised_for_them(self):
        _, calls = _run(
            {"variant_id": " 13-20189546-AC-A ", "dataset": " gnomad_r4 "},
            _found(GJB2_GRCH38),
            config=self.LEGACY,
        )

        assert calls[0]["variables"] == {
            "dataset": " gnomad_r4 ",
            "variantId": " 13-20189546-AC-A ",
        }

    def test_an_empty_dataset_is_sent_as_it_was_for_them(self):
        """The refusal of a blank `dataset` is part of the opt-in; a tool that
        has not opted in still sends the empty string and lets gnomAD answer."""
        result, calls = _run(
            {"variant_id": "13-20189546-AC-A", "dataset": ""},
            lambda _v, _n: _Response(None, 500, DATASET_500_BODY),
            config=self.LEGACY,
        )

        assert calls[0]["variables"]["dataset"] == ""
        assert result["error_code"] == "upstream_unavailable"

    def test_an_unknown_dataset_still_gets_the_legacy_assembly_on_data(self):
        """`describe_dataset`'s GRCh38 fallback is the legacy disclosure and is
        not changed; withdrawing it is part of the opt-in."""
        result, _ = _run(
            {"variant_id": "13-20189546-AC-A", "dataset": "gnomad_r9_future"},
            _found(GJB2_GRCH38),
            config=self.LEGACY,
        )

        assert result["data"]["dataset"] == "gnomad_r9_future"
        assert result["data"]["reference_genome"] == "GRCh38"
