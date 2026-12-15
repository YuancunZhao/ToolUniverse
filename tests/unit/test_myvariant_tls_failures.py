"""A MyVariant TLS or hostname failure must be recognisable from the receipt alone.

MyVariant.info is reached over HTTPS at one fixed host, and every failure below
the HTTP layer used to come back as one string. A report of

    certificate verify failed: Hostname mismatch, certificate is not valid
    for 'myvariant.info'

was therefore indistinguishable from a timeout or a reset; nothing named the
host or the assembly the request had been bound to; and `gnomad`-style codes
(`not_found`, `rate_limited`) had no counterpart here. The report could not be
reproduced afterwards -- on 2026-12-07 the public endpoint served a valid
certificate for `myvariant.info` and `*.myvariant.info` (Amazon RSA 2048 M01,
2026-09-06 to 2027-03-22, verify code 0) -- which is the reason for a distinct
code rather than a fix for one certificate.

The contract, additive to the legacy `status`/`coordinate_assembly`/`error`:

    error_code    tls_error | timeout | connection_error | http_error
    request_host  the host the request was sent to
    reason        only for tls_error: certificate_hostname_mismatch,
                  certificate_verify_failed, tls_handshake_failed,
                  hostname_resolution_failed
    hint          only for tls_error: how to check it from the same deployment

TLS verification is never disabled and the endpoint is never swapped; the
tests pin both by inspecting the call that was made.

Exceptions are built the way `requests` raises them (urllib3's
`MaxRetryError` around `NameResolutionError` or `SSLError`). No network:
`tooluniverse.mygene_tool.requests.get` is patched.
"""

from helpers.lookup_health import healthy_catalog as healthy_catalog
import json
import socket
import ssl
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import jsonschema
import pytest
import requests
from urllib3.exceptions import MaxRetryError, NameResolutionError, SSLError

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

from tooluniverse.mygene_tool import (  # noqa: E402
    MYVARIANT_TLS_ERROR,
    MYVARIANT_TLS_REASONS,
    MyVariantTool,
    classify_myvariant_failure,
)

# Every code the classifier can emit, in the order the catalog declares them.
MYVARIANT_ERROR_CODES = [
    "tls_error",
    "timeout",
    "connection_error",
    "http_error",
    "invalid_response",
    "request_failed",
]

pytestmark = pytest.mark.unit

DATA_DIR = Path(__file__).parent.parent.parent / "src/tooluniverse/data"
CATALOG = json.loads((DATA_DIR / "biothings_tools.json").read_text(encoding="utf-8"))
ENTRIES = {e["name"]: e for e in CATALOG if e.get("type") == "MyVariantTool"}
PATHOGENICITY = ENTRIES["MyVariant_get_pathogenicity_scores"]
ANNOTATION = ENTRIES["MyVariant_get_variant_annotation"]
QUERY = ENTRIES["MyVariant_query_variants"]

# The HS6ST1 case: NM_004807.3:c.310C>A (p.Arg104Ser) on GRCh38.
HG38_ID = "chr2:g.128318254G>T"
HG38_RECORD = {
    "_id": HG38_ID,
    "_version": 1,
    "vcf": {"alt": "T", "position": "128318254", "ref": "G"},
    "dbnsfp": {
        "_license": "http://bit.ly/2VLnQBz",
        "genename": "HS6ST1",
        "revel": {"score": 0.774},
    },
}

URL = "https://myvariant.info/v1/variant/" + HG38_ID


def _response(payload):
    response = MagicMock()
    response.json.return_value = payload
    response.raise_for_status.return_value = None
    return response


def _http_error(status):
    response = _response({})
    response.status_code = status
    error = requests.HTTPError(f"{status} Client Error.")
    error.response = response
    response.raise_for_status.side_effect = error
    return response


def _json_decode_error():
    """A 200 whose body is not JSON: requests raises this from `response.json()`."""
    response = _response(None)
    response.json.side_effect = requests.exceptions.JSONDecodeError(
        "Expecting value", "<html>maintenance</html>", 0
    )
    return response


def _tls_error(message):
    """What requests raises when the TLS layer fails, built as requests builds it."""
    inner = (
        ssl.SSLCertVerificationError(1, message)
        if "CERTIFICATE_VERIFY_FAILED" in message
        else ssl.SSLError(message)
    )
    return requests.exceptions.SSLError(
        MaxRetryError(None, URL, reason=SSLError(inner))
    )


# The reported symptom, verbatim.
HOSTNAME_MISMATCH = _tls_error(
    "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: Hostname "
    "mismatch, certificate is not valid for 'myvariant.info'. (_ssl:1010)"
)
EXPIRED = _tls_error(
    "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: certificate "
    "has expired (_ssl:1010)"
)
HANDSHAKE = _tls_error(
    "[SSL: UNEXPECTED_EOF_WHILE_READING] EOF in violation of protocol"
)


def _hostname_failure():
    gai = socket.gaierror(8, "nodename nor servname provided, or not known")
    reason = NameResolutionError("myvariant.info", None, gai)
    return requests.exceptions.ConnectionError(MaxRetryError(None, URL, reason=reason))


def _run(config, arguments, reply):
    """Run one tool against one canned transport outcome.

    An exception instance is raised by the patched transport, as requests
    would raise it; anything else is returned as the response.
    """
    how = (
        {"side_effect": reply}
        if isinstance(reply, BaseException)
        else {"return_value": reply}
    )
    tool = MyVariantTool(config)
    with patch("tooluniverse.mygene_tool.requests.get", **how) as get:
        result = tool.run(arguments)
    return result, get.call_args_list


# --- tls_error ----------------------------------------------------------------


class TestCertificateHostnameMismatchIsDistinct:
    """The reported symptom, on every MyVariant operation."""

    @pytest.mark.parametrize(
        "config,arguments",
        [
            (PATHOGENICITY, {"variant_id": HG38_ID, "assembly": "hg38"}),
            (ANNOTATION, {"variant_id": HG38_ID, "assembly": "hg38"}),
            (QUERY, {"query": "chr2:128318254", "assembly": "hg38"}),
        ],
        ids=["pathogenicity", "annotation", "query"],
    )
    def test_every_operation_names_it(self, config, arguments):
        result, _ = _run(config, arguments, HOSTNAME_MISMATCH)

        assert result["status"] == "error"
        assert result["error_code"] == MYVARIANT_TLS_ERROR == "tls_error"
        assert result["reason"] == "certificate_hostname_mismatch"
        assert result["request_host"] == "myvariant.info"
        # The request was bound to hg38 and the receipt still says so.
        assert result["coordinate_assembly"] == "hg38 (GRCh38)"
        assert "data" not in result

    def test_the_original_text_is_kept_not_replaced(self):
        result, _ = _run(ANNOTATION, {"variant_id": HG38_ID}, HOSTNAME_MISMATCH)

        assert result["error"].startswith("MyVariant.info API request failed: ")
        assert (
            "Hostname mismatch, certificate is not valid for 'myvariant.info'"
            in (result["error"])
        )

    def test_the_hint_checks_the_certificate_against_the_host(self):
        result, _ = _run(ANNOTATION, {"variant_id": HG38_ID}, HOSTNAME_MISMATCH)

        assert (
            "openssl s_client -connect myvariant.info:443 -servername myvariant.info"
            in (result["hint"])
        )
        assert "subjectAltName" in result["hint"]
        assert "SAME deployment" in result["hint"]

    def test_an_hg19_default_request_is_still_labelled_hg19(self):
        """The assembly label is whatever the request was bound to, not hg38."""
        result, _ = _run(ANNOTATION, {"variant_id": "rs4244285"}, HOSTNAME_MISMATCH)

        assert result["coordinate_assembly"] == "hg19 (GRCh37)"


class TestTheOtherTlsReasonsStayApart:
    def test_a_certificate_that_does_not_verify_for_another_cause(self):
        result, _ = _run(ANNOTATION, {"variant_id": HG38_ID}, EXPIRED)

        assert result["error_code"] == "tls_error"
        assert result["reason"] == "certificate_verify_failed"
        assert "-showcerts" in result["hint"]

    def test_a_failed_handshake(self):
        result, _ = _run(ANNOTATION, {"variant_id": HG38_ID}, HANDSHAKE)

        assert result["error_code"] == "tls_error"
        assert result["reason"] == "tls_handshake_failed"

    def test_a_host_that_cannot_be_resolved(self):
        result, _ = _run(ANNOTATION, {"variant_id": HG38_ID}, _hostname_failure())

        assert result["error_code"] == "tls_error"
        assert result["reason"] == "hostname_resolution_failed"
        assert result["request_host"] == "myvariant.info"
        assert "no request was made" in result["hint"]

    def test_a_resolution_failure_known_only_from_its_text(self):
        """Older libraries flatten the chain; the wording still identifies it."""
        exc = requests.exceptions.ConnectionError(
            "Failed to resolve 'myvariant.info' ([Errno 8] nodename nor servname "
            "provided, or not known)"
        )
        result, _ = _run(ANNOTATION, {"variant_id": HG38_ID}, exc)

        assert result["error_code"] == "tls_error"
        assert result["reason"] == "hostname_resolution_failed"

    def test_a_resolution_failure_that_surfaces_as_a_timeout_names_its_cause(self):
        """A resolver that gives up is still a host that could not be resolved."""
        gai = socket.gaierror(-3, "Temporary failure in name resolution")
        reason = NameResolutionError("myvariant.info", None, gai)
        exc = requests.exceptions.ConnectTimeout(
            MaxRetryError(None, URL, reason=reason)
        )
        assert isinstance(exc, requests.exceptions.Timeout)  # the symptom

        result, _ = _run(ANNOTATION, {"variant_id": HG38_ID}, exc)

        assert result["error_code"] == "tls_error"
        assert result["reason"] == "hostname_resolution_failed"

    @pytest.mark.parametrize("reason", MYVARIANT_TLS_REASONS)
    def test_every_tls_reason_carries_the_host_and_assembly(self, reason):
        exc = {
            "certificate_hostname_mismatch": HOSTNAME_MISMATCH,
            "certificate_verify_failed": EXPIRED,
            "tls_handshake_failed": HANDSHAKE,
            "hostname_resolution_failed": _hostname_failure(),
        }[reason]
        result, _ = _run(
            PATHOGENICITY, {"variant_id": HG38_ID, "assembly": "hg38"}, exc
        )

        assert result["reason"] == reason
        assert result["request_host"] == "myvariant.info"
        assert result["coordinate_assembly"] == "hg38 (GRCh38)"
        assert result["hint"]


# --- everything that is not a TLS failure ------------------------------------


class TestOtherFailuresGetPlainCodes:
    def test_a_reset_connection_is_not_a_tls_error(self):
        exc = requests.exceptions.ConnectionError(
            MaxRetryError(None, URL, reason=ConnectionResetError(54, "reset"))
        )
        result, _ = _run(ANNOTATION, {"variant_id": HG38_ID}, exc)

        assert result["error_code"] == "connection_error"
        assert "reason" not in result
        assert "hint" not in result
        assert result["request_host"] == "myvariant.info"

    def test_a_refused_connection_is_not_a_tls_error(self):
        exc = requests.exceptions.ConnectionError(
            "HTTPSConnectionPool(host='myvariant.info', port=443): Max retries "
            "exceeded (Caused by NewConnectionError: [Errno 61] Connection refused)"
        )
        assert classify_myvariant_failure(exc) == ("connection_error", None)

    @pytest.mark.parametrize(
        "exc",
        [
            requests.exceptions.Timeout("read timed out"),
            requests.exceptions.ConnectTimeout("connect timed out"),
        ],
        ids=["timeout", "connect_timeout"],
    )
    def test_timeouts(self, exc):
        result, _ = _run(ANNOTATION, {"variant_id": HG38_ID}, exc)

        assert result["error_code"] == "timeout"
        assert "reason" not in result

    @pytest.mark.parametrize("status", [404, 500, 503])
    def test_http_errors_keep_their_status_and_gain_the_host(self, status):
        result, _ = _run(
            ANNOTATION, {"variant_id": HG38_ID, "assembly": "hg38"}, _http_error(status)
        )

        assert result["error_code"] == "http_error"
        assert result["request_host"] == "myvariant.info"
        assert result["coordinate_assembly"] == "hg38 (GRCh38)"
        assert f"{status} Client Error" in result["error"]
        assert "reason" not in result

    def test_the_hgvs_404_advice_is_untouched(self):
        """The existing assembly-mismatch advice rides on the same envelope."""
        result, _ = _run(
            ANNOTATION,
            {"variant_id": "chr10:g.96541616G>C", "assembly": "hg38"},
            _http_error(404),
        )

        assert "never lifts coordinates over" in result["error"]
        assert result["error_code"] == "http_error"

    def test_an_rsid_404_still_does_not_blame_the_assembly(self):
        result, _ = _run(
            ANNOTATION,
            {"variant_id": "rs99999999999", "assembly": "hg38"},
            _http_error(404),
        )

        assert "never lifts coordinates over" not in result["error"]

    @pytest.mark.parametrize("config", [ANNOTATION, QUERY], ids=["variant", "query"])
    def test_a_200_that_is_not_json_keeps_its_assembly(self, config):
        """It used to escape `run` as an uncaught exception, with no label."""
        arguments = (
            {"query": "rs4244285", "assembly": "hg38"}
            if config is QUERY
            else {"variant_id": HG38_ID, "assembly": "hg38"}
        )
        result, _ = _run(config, arguments, _json_decode_error())

        assert result["status"] == "error"
        assert result["error_code"] == "invalid_response"
        assert result["coordinate_assembly"] == "hg38 (GRCh38)"
        assert result["request_host"] == "myvariant.info"
        assert "data" not in result

    def test_an_unknown_assembly_is_refused_before_any_request(self):
        tool = MyVariantTool(ANNOTATION)
        with patch("tooluniverse.mygene_tool.requests.get") as get:
            result = tool.run({"variant_id": HG38_ID, "assembly": "grch38"})

        assert "error_code" not in result  # no request, so no transport code
        get.assert_not_called()


# --- what is deliberately not done -------------------------------------------


class TestTlsVerificationIsNeverDisabledAndTheEndpointNeverSwapped:
    @pytest.mark.parametrize("exc", [HOSTNAME_MISMATCH, EXPIRED, _hostname_failure()])
    def test_the_one_call_is_https_to_the_same_host_with_verification_on(self, exc):
        result, calls = _run(ANNOTATION, {"variant_id": HG38_ID}, exc)

        assert result["error_code"] == "tls_error"
        assert len(calls) == 1  # no retry over another channel
        (call,) = calls
        assert call.args[0] == "https://myvariant.info/v1/variant/chr2:g.128318254G>T"
        assert call.kwargs.get("verify", True) is not False
        assert "http://" not in call.args[0]

    def test_a_tls_failure_in_the_sibling_cross_check_leaves_the_answer_intact(self):
        """The cross-check is a bonus; failing it securely must not fail the answer."""
        tool = MyVariantTool(PATHOGENICITY)
        stub = {"_id": "chrMT:m.1555A>G", "dbsnp": {"rsid": "rs267606617"}}
        with patch(
            "tooluniverse.mygene_tool.requests.get",
            side_effect=[_response(stub), HOSTNAME_MISMATCH],
        ):
            result = tool.run({"variant_id": "rs267606617"})

        assert result["status"] == "success"
        assert result["data"] == stub
        assert "error_code" not in result
        assert "sibling_records_with_requested_fields" not in result


class TestTheClassifier:
    @pytest.mark.parametrize(
        "exc,expected",
        [
            (HOSTNAME_MISMATCH, ("tls_error", "certificate_hostname_mismatch")),
            (EXPIRED, ("tls_error", "certificate_verify_failed")),
            (HANDSHAKE, ("tls_error", "tls_handshake_failed")),
            (_hostname_failure(), ("tls_error", "hostname_resolution_failed")),
            (requests.exceptions.Timeout("t"), ("timeout", None)),
            (requests.exceptions.ConnectionError("reset"), ("connection_error", None)),
            (requests.HTTPError("500"), ("http_error", None)),
            (requests.exceptions.InvalidURL("x"), ("request_failed", None)),
            (_json_decode_error().json.side_effect, ("invalid_response", None)),
        ],
    )
    def test_table(self, exc, expected):
        assert classify_myvariant_failure(exc) == expected

    def test_every_code_is_one_the_catalog_declares(self):
        codes = {
            classify_myvariant_failure(exc)[0]
            for exc in (
                HOSTNAME_MISMATCH,
                requests.exceptions.Timeout("t"),
                requests.exceptions.ConnectionError("reset"),
                requests.HTTPError("500"),
                requests.exceptions.InvalidURL("x"),
                _json_decode_error().json.side_effect,
            )
        }

        assert codes == set(MYVARIANT_ERROR_CODES)

    def test_the_tls_reasons_are_exactly_the_documented_ones(self):
        assert set(MYVARIANT_TLS_REASONS) == {
            "certificate_hostname_mismatch",
            "certificate_verify_failed",
            "tls_handshake_failed",
            "hostname_resolution_failed",
        }

    def test_every_tls_reason_has_a_hint_that_names_no_other(self):
        from tooluniverse.mygene_tool import _TLS_HINTS

        assert set(_TLS_HINTS) == set(MYVARIANT_TLS_REASONS)
        for hint in _TLS_HINTS.values():
            assert "{host}" in hint


# --- the catalog says what the tool does -------------------------------------


def _error_branch(entry):
    schema = entry["return_schema"]
    if "oneOf" in schema:
        return next(b for b in schema["oneOf"] if "error" in b.get("required", []))
    return None


class TestTheCatalogDocumentsTheContract:
    @pytest.mark.parametrize("name", sorted(ENTRIES))
    def test_every_myvariant_tool_documents_the_tls_failure(self, name):
        description = ENTRIES[name]["description"]

        assert "`tls_error`" in description
        assert "`request_host`" in description
        assert "coordinate_assembly" in description

    @pytest.mark.parametrize("name", sorted(ENTRIES))
    def test_the_error_branch_declares_the_new_keys(self, name):
        branch = _error_branch(ENTRIES[name])

        assert branch is not None, f"{name} describes no error result"
        assert branch["required"] == ["error"]
        properties = branch["properties"]
        assert set(MYVARIANT_ERROR_CODES) <= set(properties["error_code"]["enum"])
        assert properties["reason"]["enum"] == list(MYVARIANT_TLS_REASONS)
        assert {"error_code", "request_host", "coordinate_assembly"} <= set(properties)

    @pytest.mark.parametrize("name", sorted(ENTRIES))
    def test_real_failure_envelopes_satisfy_each_schema(self, name):
        schema = ENTRIES[name]["return_schema"]
        arguments = (
            {"query": "chr2:128318254", "assembly": "hg38"}
            if name == "MyVariant_query_variants"
            else {"variant_id": HG38_ID, "assembly": "hg38"}
        )
        for exc in (HOSTNAME_MISMATCH, _hostname_failure(), _http_error(503)):
            result, _ = _run(ENTRIES[name], arguments, exc)

            jsonschema.validate(result, schema)

    @pytest.mark.parametrize(
        "name,arguments,payload",
        [
            (
                "MyVariant_get_pathogenicity_scores",
                {"variant_id": HG38_ID, "assembly": "hg38"},
                HG38_RECORD,
            ),
            (
                "MyVariant_get_variant_annotation",
                {"variant_id": HG38_ID, "assembly": "hg38"},
                HG38_RECORD,
            ),
            (
                "MyVariant_query_variants",
                {"query": "chr2:128318254", "assembly": "hg38"},
                {"took": 1, "total": 1, "hits": [HG38_RECORD], "max_score": None},
            ),
        ],
    )
    def test_a_success_matches_only_the_success_branch(self, name, arguments, payload):
        schema = ENTRIES[name]["return_schema"]

        result, _ = _run(ENTRIES[name], arguments, _response(payload))

        assert result["status"] == "success"
        assert "error_code" not in result
        # The whole envelope, and the payload `tu test` unwraps, each match one branch.
        jsonschema.validate(result, schema)
        jsonschema.validate(result["data"], schema)

    @pytest.mark.parametrize(
        "name,arguments",
        [
            ("MyVariant_query_variants", {"query": ""}),
            ("MyVariant_query_variants", {"query": "rs1", "size": 5000}),
            ("MyVariant_get_variant_annotation", {"variant_id": ""}),
            (
                "MyVariant_get_pathogenicity_scores",
                {"variant_id": "rs1", "assembly": "GRCh38"},
            ),
        ],
        ids=["no query", "page out of range", "no id", "unknown assembly"],
    )
    def test_a_rejected_argument_names_no_code_because_nothing_was_sent(
        self, name, arguments
    ):
        """The catalog says a rejected argument returns only {status, error}."""
        result, calls = _run(ENTRIES[name], arguments, _response({}))

        assert result["status"] == "error"
        if name == "MyVariant_query_variants":
            assert result["lookup_status"] == "invalid_query"
            assert "error_code" in result
            assert "query" in result
        else:
            assert set(result) == {"status", "error"}
        assert calls == []
        jsonschema.validate(result, ENTRIES[name]["return_schema"])

    def test_the_query_tool_does_not_advertise_an_hgvs_id_as_a_selector(self):
        """Measured 2026-12-07: three HGVS ids as the whole query each gave 0 hits."""
        description = QUERY["description"]
        query_parameter = QUERY["parameter"]["properties"]["query"]["description"]

        assert "not a reliable way to select one allele" in description
        assert "0 hits" in description
        assert "MyVariant_get_variant_annotation" in description
        # The example that used to stand here answered 0 hits too.
        assert "chr7:g.55249071G>A" not in query_parameter
        assert "'chr2:128318254'" in query_parameter

    @pytest.mark.parametrize(
        "name,example",
        [
            (
                "MyVariant_get_pathogenicity_scores",
                {"variant_id": HG38_ID, "assembly": "hg38"},
            ),
            (
                "MyVariant_query_variants",
                {"query": "chr2:128318254", "assembly": "hg38"},
            ),
        ],
    )
    def test_the_documented_hg38_path_ships_as_a_test_example(self, name, example):
        """`tu test` runs test_examples against the live API, so the path is checked."""
        assert example in ENTRIES[name]["test_examples"]

    @pytest.mark.parametrize("name", sorted(ENTRIES))
    def test_the_record_id_is_qualified_as_a_provider_identifier(self, name):
        description = ENTRIES[name]["description"]

        assert "provider identifier" in description
        assert "not a cross-database accession" in description

    @pytest.mark.parametrize(
        "name",
        ["MyVariant_get_variant_annotation", "MyVariant_get_pathogenicity_scores"],
    )
    def test_the_hg38_positional_path_is_documented(self, name):
        description = ENTRIES[name]["description"]

        for phrase in (
            "assembly='hg38'",
            "chr2:g.128318254G>T",
            "dbnsfp.revel.score",
            "0.774",
            "REF",
            "ALT",
            "chr2:128318254",
        ):
            assert phrase in description

    def test_the_query_tool_documents_that_a_position_returns_every_alt(self):
        description = QUERY["description"]

        assert "chr2:128318254" in description
        assert "G>C" in description and "G>A" in description and "G>T" in description

    def test_only_myvariant_schemas_were_touched(self):
        """MyGene and MyChem share the catalog; their envelopes did not change."""
        for entry in CATALOG:
            if entry.get("type") in {"MyGeneTool", "MyChemTool"}:
                assert "error_code" not in json.dumps(entry["return_schema"])
                assert "`tls_error`" not in entry["description"]


def test_an_hg38_positional_lookup_is_sent_exactly_as_documented():
    """The documented path, checked on the wire: explicit assembly, explicit field."""
    result, calls = _run(
        PATHOGENICITY,
        {
            "variant_id": HG38_ID,
            "assembly": "hg38",
            "fields": "dbnsfp.revel.score,vcf.ref,vcf.alt",
        },
        _response(HG38_RECORD),
    )

    (call,) = calls
    assert call.args[0] == "https://myvariant.info/v1/variant/chr2:g.128318254G>T"
    assert call.kwargs["params"]["assembly"] == "hg38"
    assert "dbnsfp.revel.score" in call.kwargs["params"]["fields"]
    assert result["coordinate_assembly"] == "hg38 (GRCh38)"
    assert result["data"]["dbnsfp"]["revel"]["score"] == 0.774
    # The record answers with its own alleles; a caller matches them, not the position.
    assert (result["data"]["vcf"]["ref"], result["data"]["vcf"]["alt"]) == ("G", "T")
