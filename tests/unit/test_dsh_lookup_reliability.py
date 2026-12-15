"""Black-box acceptance for provider failures using real tool parsers and a mock HTTP boundary."""

from unittest.mock import patch
import json

import pytest
from requests import Response

from tooluniverse.gnomad_tool import GNOMAD_SELF_TEST_CACHE, gnomADGetVariantPopulations
from tooluniverse.mygene_tool import MyVariantTool


def reply(body, code=200, headers=None):
    response = Response()
    response.status_code = code
    response.url = "https://fixture.invalid"
    response._content = json.dumps(body).encode()
    response.headers.update(headers or {})
    return response


@pytest.fixture
def lookup():
    GNOMAD_SELF_TEST_CACHE.clear()
    yield gnomADGetVariantPopulations(
        {"name": "gnomad_get_variant_populations", "fields": {}}
    )
    GNOMAD_SELF_TEST_CACHE.clear()


CONTROL = {
    "data": {
        "variant": {
            "variant_id": "1-169549811-C-T",
            "reference_genome": "GRCh38",
            "rsid": "rs6025",
        }
    }
}
MISS = {"errors": [{"message": "Variant not found"}], "data": {"variant": None}}
QUERY = {"variant_id": "1-100-A-T", "dataset": "gnomad_r4"}


def test_false_negative_is_suppressed_until_control_passes(lookup):
    with patch.object(
        lookup, "_post", side_effect=[reply(MISS), reply(CONTROL), reply(MISS)]
    ) as send:
        failed = lookup.run(QUERY)
        assert (
            failed["lookup_status"] == "service_error"
            and failed["error_code"] != "not_found"
        )
        checked = lookup.run(QUERY)
        assert checked["lookup_status"] == "not_found" and checked["status_code"] == 200
        assert checked["self_test"]["passed"] is True
        assert send.call_count == 3


@pytest.mark.parametrize(
    "body",
    [
        {"data": {}},
        {"data": {"variant": None}},
        {"data": {"variant": {"variant_id": "1-123-A-T"}}},
        {"errors": [{"message": "Variant not found"}, {"message": "backend failure"}]},
    ],
)
def test_empty_mismatch_or_mixed_response_is_inconclusive(lookup, body):
    with patch.object(lookup, "_post", side_effect=[reply(CONTROL), reply(body)]):
        result = lookup.run(QUERY)
        assert result["lookup_status"] == "service_error", result
        assert result["error_code"] != "not_found"


def test_exhausted_rate_limit_is_not_absence(lookup):
    with (
        patch.object(lookup, "_post", return_value=reply({}, 429)),
        patch("tooluniverse.gnomad_tool.time.sleep") as wait,
    ):
        r = lookup.run(QUERY)
        assert (
            r["lookup_status"] == "rate_limited" and r["error_code"] == "rate_limited"
        )
        assert r["retry"]["waited_seconds"] >= 30
        assert sum(x.args[0] for x in wait.call_args_list) >= 30


def test_long_retry_after_does_not_cause_premature_retry(lookup):
    with (
        patch.object(
            lookup, "_post", return_value=reply({}, 429, {"Retry-After": "180"})
        ) as send,
        patch("tooluniverse.gnomad_tool.time.sleep") as wait,
    ):
        r = lookup.run(QUERY)
        assert send.call_count == 1 and not wait.called
        assert r["lookup_status"] == "rate_limited" and r["retry"]["next_allowed_time"]


@pytest.mark.parametrize(
    "body",
    [
        {"hits": []},
        {"hits": [], "total": 0, "error": "unavailable"},
        {"total": -1, "hits": []},
        {"total": 0, "hits": [{}]},
    ],
)
def test_malformed_myvariant_is_not_a_verified_miss(body):
    tool = MyVariantTool({"name": "MyVariant_query_variants"})
    with (
        patch.object(tool, "_run_query_self_test", return_value={"passed": True}),
        patch.object(
            tool, "_get_with_retry", return_value=(reply(body), {"attempts": 1})
        ),
    ):
        result = tool.run({"query": "dbsnp.rsid:rs99999999", "assembly": "hg38"})
        assert result["lookup_status"] == "service_error", result
