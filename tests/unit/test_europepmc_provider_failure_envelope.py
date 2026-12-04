"""The contract of a failed Europe PMC search, pinned at the engine boundary.

``EuropePMC_search_articles`` used to wrap an upstream outage as a successful
result: HTTP 503 came back as ``status: success`` with one publication-shaped
row titled "Error" and ``total_results: null``. A caller that reads ``data``
received an article that does not exist, and one that only counts rows
reported a hit. A provider failure is now a top-level error with no ``data``
at all, which is what lets a caller tell "Europe PMC is down" from "nothing
matched".

The key set of that error is pinned through ``run_one_function`` -- the path
the SDK wrapper, the CLI and both MCP modes share -- so a field cannot be
added or dropped silently. ``return_schema`` is deliberately left alone: the
tool answers the ``{status, data, metadata}`` envelope, so its schema is a
contract on ``data`` and is never asked about the error (see
tests/unit/test_return_schemas_accept_the_framework_error_envelope.py).
"""

from unittest.mock import patch

import pytest
import requests

from tooluniverse import ToolUniverse
from tooluniverse.europe_pmc_tool import EuropePMCTool

pytestmark = pytest.mark.unit

TOOL = "EuropePMC_search_articles"
SEARCH = {"name": TOOL, "arguments": {"query": "q", "limit": 5}}
HTTP_FIELDS = {"status", "error", "retryable", "metadata", "status_code", "reason"}
PAYLOAD_FIELDS = {"status", "error", "retryable", "metadata"}


class _Response:
    def __init__(self, status_code, payload=None, reason=""):
        self.status_code = status_code
        self.reason = reason
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("no JSON body")
        return self._payload


@pytest.fixture(scope="module")
def tu():
    """A universe that loaded only the search tool, as a compact server would."""
    universe = ToolUniverse()
    universe.load_tools(include_tools=[TOOL])
    assert TOOL in universe.all_tool_dict
    return universe


def _mocked(response, call):
    """Run ``call`` with Europe PMC answering ``response`` and no retry pause.

    Every call in this file goes through here. One that does not reaches the
    live service, and a comparison against it compares a mock to the network.
    """
    with (
        patch("tooluniverse.europe_pmc_tool.request_with_retry", return_value=response),
        patch("time.sleep"),
    ):
        return call()


def _through_engine(tu, response):
    return _mocked(response, lambda: tu.run_one_function(SEARCH))


def test_an_upstream_outage_is_an_error_with_a_fixed_shape(tu):
    """HTTP 503 names the status, says it is worth retrying, and returns no rows."""
    result = _through_engine(tu, _Response(503, reason="Service Unavailable"))

    assert set(result) == HTTP_FIELDS
    assert result["status"] == "error"
    assert result["error"] == "Europe PMC API error 503"
    assert result["status_code"] == 503
    assert result["reason"] == "Service Unavailable"
    assert result["retryable"] is True
    assert result["metadata"] == {
        "query": "q",
        "source": "Europe PMC",
        "total_results": None,
    }


def test_the_engine_forwards_the_tools_own_error_unchanged(tu):
    """The SDK, CLI and MCP paths all call ``run_one_function``; none may rewrap it."""
    response = _Response(503, reason="Service Unavailable")
    tool = EuropePMCTool({"name": TOOL})
    direct = _mocked(response, lambda: tool.run(SEARCH["arguments"]))

    assert _through_engine(tu, response) == direct


def test_a_non_retryable_status_is_not_offered_as_worth_retrying(tu):
    """``retryable`` has to mean something: a 404 will not fix itself."""
    result = _through_engine(tu, _Response(404, reason="Not Found"))

    assert set(result) == HTTP_FIELDS
    assert result["status"] == "error"
    assert result["status_code"] == 404
    assert result["retryable"] is False


def test_an_invalid_payload_is_a_retryable_error_without_http_fields(tu):
    """A 200 whose body is not a search response carries no status to report."""
    result = _through_engine(tu, _Response(200, payload={"version": "6.9"}))

    assert set(result) == PAYLOAD_FIELDS
    assert result["status"] == "error"
    assert "unexpected response" in result["error"]
    assert result["retryable"] is True
    assert result["metadata"]["total_results"] is None


def test_a_genuine_zero_is_still_a_successful_empty_search(tu):
    """Control: only a failure changes shape; ``hitCount: 0`` is an answer."""
    empty = {"hitCount": 0, "resultList": {"result": []}}
    result = _through_engine(tu, _Response(200, payload=empty))

    assert result["status"] == "success"
    assert result["data"] == []
    assert result["metadata"]["count"] == 0
    assert result["metadata"]["total_results"] == 0
    assert "retryable" not in result


@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (
            requests.exceptions.ReadTimeout("Read timed out. (read timeout=20)"),
            "ToolUnavailableError",
        ),
        (requests.exceptions.ConnectionError("DNS lookup failed"), "ToolServerError"),
        (
            requests.exceptions.SSLError(
                "[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred"
            ),
            "ToolServerError",
        ),
    ],
    ids=["read-timeout", "connection-error", "ssl-eof"],
)
def test_a_transport_failure_is_an_error_not_an_empty_search(tu, exc, kind):
    """Seen live on 2026-12-04: Europe PMC answered six calls this way, 31-94 s each.

    ``request_with_retry`` raises rather than returning a response, so the tool's
    own conversion never runs. The engine still has to answer an error with no
    rows, which is what keeps a stalled service from reading as "nothing matched".
    """
    with (
        patch("tooluniverse.europe_pmc_tool.request_with_retry", side_effect=exc),
        patch("time.sleep"),
    ):
        result = tu.run_one_function(SEARCH)

    assert set(result) == {"status", "error", "error_details"}
    assert result["status"] == "error"
    assert str(exc)[:20] in result["error"]
    assert result["error_details"]["type"] == kind
    assert result["error_details"]["retriable"] is True
