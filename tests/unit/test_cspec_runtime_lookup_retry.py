"""A transient failure of the CSpec index lookup is retried briefly, and a
lookup that still fails is named.

P1-9 (2026-12-14). Measured 2026-12-11: the CSpec host closed the TLS
connection mid-handshake (OpenSSL ``UNEXPECTED_EOF_WHILE_READING``), the
resolver answered ``lookup_failed`` with the bare exception text, and the next
call to the same host succeeded. ``lookup_failed`` carried nothing a caller
could act on -- no statement that it is a degraded result, whether another call
could succeed, how long to wait, or that anything had been retried.

Contract, additive to ``resolution_status`` and ``reason``:

    degraded    always true on ``lookup_failed``: nothing here may be classified
    error_code  one named kind of failure
    retryable   whether calling again can succeed
    retry       attempted, max_attempts, exhausted, waited_seconds,
                backoff_seconds (each wait made) and retry_after_seconds
    guidance    what to do next

Only a closed TLS connection, a timeout and a connection reset are retried
inside one call. A certificate that does not verify, a host that does not
resolve, any other 4xx, an index that is not the expected document and a
damaged record are reported at once. TLS verification is never disabled.

Failures are built the way ``requests`` raises them and reach the resolver
through the real ``ClinGenTool._search_cspec`` handler, so each kind is pinned
to the text that handler really returns. No test reaches the network and no
test sleeps: the policy's clock and jitter are replaced.
"""

import json
import ssl
from pathlib import Path

import jsonschema
import pytest
import requests

from helpers.cspec_resolver_scene import (
    Reply,
    SCENE,
    Scene,
    certificate_expired,
    connection_reset,
    damaged_index,
    hostname_unresolved,
    http_status,
    not_json,
    read_timeout,
    tls_eof,
)
from tooluniverse.clingen_tool import ClinGenTool

pytestmark = pytest.mark.unit

CATALOG = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "tooluniverse"
    / "data"
    / "clingen_tools.json"
)

NO_RETRY = {
    "attempted": 1,
    "max_attempts": 1,
    "exhausted": True,
    "waited_seconds": 0.0,
    "backoff_seconds": [],
    "retry_after_seconds": None,
}


def _tool():
    return ClinGenTool(
        {"name": "ClinGen_resolve_cspec", "fields": {"operation": "resolve_cspec"}}
    )


@pytest.fixture
def clock(monkeypatch):
    """Replace the retry policy's sleep and jitter; yields the waits made."""
    from tooluniverse import cspec_failures

    waits = []
    monkeypatch.setattr(cspec_failures, "sleep", waits.append)
    monkeypatch.setattr(cspec_failures, "_jitter", lambda: 0.0)
    return waits


@pytest.fixture
def resolve(monkeypatch, tmp_path):
    """Serve the synthetic scene with the given index failures, then resolve."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))

    def run(index_replies=(), **extra):
        scene = Scene(index_replies=index_replies)
        monkeypatch.setattr("requests.get", scene.get)
        return _tool().run(dict(SCENE, **extra)), scene

    run.snapshot_dir = tmp_path
    return run


# --------------------------------------------------------------------------- #
# Retried
# --------------------------------------------------------------------------- #
def test_a_closed_tls_connection_is_retried_until_the_index_answers(resolve, clock):
    result, scene = resolve([tls_eof(), tls_eof()])

    assert result["status"] == "success"
    assert result["data"]["resolution_status"] == "resolved"
    assert len(scene.index_calls()) == 3
    assert clock == [0.5, 1.0]


def test_a_timeout_gets_one_retry_because_each_attempt_can_cost_the_full_timeout(
    resolve, clock
):
    result, scene = resolve([read_timeout()])

    assert result["data"]["resolution_status"] == "resolved"
    assert len(scene.index_calls()) == 2
    assert clock == [0.5]


def test_a_reset_connection_is_retried(resolve, clock):
    result, scene = resolve([connection_reset()])

    assert result["data"]["resolution_status"] == "resolved"
    assert len(scene.index_calls()) == 2
    assert clock == [0.5]


def test_the_retry_repeats_the_same_verified_https_lookup(resolve, clock):
    result, scene = resolve([tls_eof(), tls_eof()])

    assert result["data"]["resolution_status"] == "resolved"
    index_calls = scene.index_calls()
    assert len(index_calls) == 3
    for kwargs in index_calls:
        assert kwargs.get("verify", True) is not False
        assert kwargs.get("timeout") == 60
    requested = {url for url, _kwargs in scene.calls}
    assert requested  # the index, the detail, the page and the method were read
    assert all(url.startswith("https://") for url in requested)


# --------------------------------------------------------------------------- #
# Not retried
# --------------------------------------------------------------------------- #
NEVER_RETRIED = [
    ("certificate", certificate_expired, "tls_error", False),
    ("hostname", hostname_unresolved, "name_resolution", False),
    ("http-404", lambda: http_status(404), "http_error", False),
    ("http-429", lambda: http_status(429), "rate_limited", True),
    ("http-503", lambda: http_status(503), "server_error", True),
    ("not-json", not_json, "invalid_response", False),
    ("wrong-shape", lambda: Reply(["not", "a", "dict"]), "invalid_response", False),
]


@pytest.mark.parametrize(
    "reply, code, retryable",
    [row[1:] for row in NEVER_RETRIED],
    ids=[row[0] for row in NEVER_RETRIED],
)
def test_only_a_transient_transport_failure_is_retried(
    resolve, clock, reply, code, retryable
):
    # One failing reply, then a healthy index: a retried lookup would succeed.
    result, scene = resolve([reply()])

    data = result["data"]
    assert data["resolution_status"] == "lookup_failed"
    assert data["error_code"] == code
    assert data["retryable"] is retryable
    assert len(scene.index_calls()) == 1
    assert clock == []
    assert data["retry"] == {
        **NO_RETRY,
        "retry_after_seconds": 30.0 if code == "rate_limited" else None,
    }
    # A failed lookup stores nothing a later call could mistake for a receipt.
    assert list(resolve.snapshot_dir.iterdir()) == []


def test_a_damaged_index_record_is_not_retried(resolve, clock):
    result, scene = resolve([damaged_index()])

    data = result["data"]
    assert data["resolution_status"] == "lookup_failed"
    assert data["error_code"] == "index_structure"
    assert data["retryable"] is False
    assert "damaged record" in data["reason"]
    assert len(scene.index_calls()) == 1
    assert clock == []


def test_a_certificate_failure_is_reported_and_never_worked_around(resolve, clock):
    result, scene = resolve([certificate_expired()])

    data = result["data"]
    assert data["error_code"] == "tls_error"
    assert data["retryable"] is False
    assert data["retry"] == NO_RETRY
    assert "CERTIFICATE_VERIFY_FAILED" in data["reason"]
    assert "never disabled" in data["guidance"]
    assert len(scene.index_calls()) == 1
    for kwargs in scene.index_calls():
        assert kwargs.get("verify", True) is not False


def test_a_rate_limited_lookup_says_how_long_to_wait(resolve, clock):
    result, _scene = resolve([http_status(429)])

    data = result["data"]
    assert data["retryable"] is True
    assert data["retry"]["retry_after_seconds"] == 30.0
    assert "429" in data["reason"]


# --------------------------------------------------------------------------- #
# Exhausted
# --------------------------------------------------------------------------- #
def test_a_persistent_tls_failure_ends_in_a_named_degraded_lookup_failed(
    resolve, clock
):
    result, scene = resolve([tls_eof()] * 10)

    data = result["data"]
    assert result["status"] == "success"
    assert data["resolution_status"] == "lookup_failed"
    assert data["degraded"] is True
    assert data["error_code"] == "tls_eof"
    assert data["retryable"] is True
    assert data["retry"] == {
        "attempted": 3,
        "max_attempts": 3,
        "exhausted": True,
        "waited_seconds": 1.5,
        "backoff_seconds": [0.5, 1.0],
        "retry_after_seconds": 2.0,
    }
    assert "UNEXPECTED_EOF_WHILE_READING" in data["reason"]
    assert "retried" in data["guidance"]
    assert "ClinGen_resolve_cspec" in data["guidance"]
    assert len(scene.index_calls()) == 3
    # There is no receipt to copy: no id, no method, nothing stored.
    assert "resolution_id" not in data
    assert "combination_method" not in data
    assert list(resolve.snapshot_dir.iterdir()) == []


def test_a_persistent_timeout_stops_after_its_single_retry(resolve, clock):
    result, scene = resolve([read_timeout()] * 10)

    data = result["data"]
    assert data["resolution_status"] == "lookup_failed"
    assert data["error_code"] == "timeout"
    assert data["retryable"] is True
    assert data["retry"] == {
        "attempted": 2,
        "max_attempts": 2,
        "exhausted": True,
        "waited_seconds": 0.5,
        "backoff_seconds": [0.5],
        "retry_after_seconds": 1.0,
    }
    assert "Timeout" in data["reason"]
    assert len(scene.index_calls()) == 2


def test_a_lookup_that_raises_past_the_search_is_a_lookup_failed_not_a_raise(
    resolve, clock
):
    """A TLS error ``_search_cspec`` does not catch must not escape the tool."""
    escaped = ssl.SSLEOFError(
        8, "[SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol"
    )

    result, scene = resolve([escaped] * 10)

    data = result["data"]
    assert data["resolution_status"] == "lookup_failed"
    assert data["error_code"] == "tls_eof"
    assert "SSLEOFError" in data["reason"]
    assert len(scene.index_calls()) == 3


# --------------------------------------------------------------------------- #
# Failures that are not lookups of the index
# --------------------------------------------------------------------------- #
def test_an_unknown_snapshot_is_degraded_and_not_retryable(resolve):
    result, scene = resolve(snapshot_id="cspec_" + "0" * 64)

    data = result["data"]
    assert data["resolution_status"] == "lookup_failed"
    assert data["degraded"] is True
    assert data["error_code"] == "snapshot_unavailable"
    assert data["retryable"] is False
    assert data["retry"] == NO_RETRY
    assert "TOOLUNIVERSE_CSPEC_RUNTIME_DIR" in data["guidance"]
    assert scene.calls == []


def test_a_malformed_snapshot_id_is_refused_without_a_lookup(resolve):
    result, scene = resolve(snapshot_id="../outside")

    data = result["data"]
    assert data["resolution_status"] == "lookup_failed"
    assert data["error_code"] == "snapshot_invalid"
    assert data["retryable"] is False
    assert "invalid CSpec snapshot_id" in data["reason"]
    assert scene.calls == []


def test_a_replay_for_another_scene_is_named_and_not_retryable(resolve):
    receipt = resolve()[0]["data"]

    result, scene = resolve(
        snapshot_id=receipt["resolution_id"], mondo_id="MONDO:0009999"
    )

    data = result["data"]
    assert data["resolution_status"] == "lookup_failed"
    assert data["error_code"] == "snapshot_scene_mismatch"
    assert data["retryable"] is False
    assert "does not match the historical snapshot" in data["reason"]
    assert scene.calls == []


# --------------------------------------------------------------------------- #
# The classifier, and what stays untouched
# --------------------------------------------------------------------------- #
def test_each_failure_is_classified_from_the_exception_itself():
    from tooluniverse import cspec_failures

    table = [
        (tls_eof(), "tls_eof"),
        (certificate_expired(), "tls_error"),
        (hostname_unresolved(), "name_resolution"),
        (connection_reset(), "connection_error"),
        (read_timeout(), "timeout"),
        (ssl.SSLEOFError(8, "EOF occurred in violation of protocol"), "tls_eof"),
        # An HTTP error with no response attached carries no status to read.
        (requests.exceptions.HTTPError("429 Too Many Requests"), "http_error"),
        (ValueError("Expecting value"), "request_failed"),
    ]
    for failure, kind in table:
        classified = cspec_failures.classify_failure(failure)
        assert classified["kind"] == kind, failure
        assert set(classified) == {"kind", "retryable", "max_attempts"}

    rate_limited = requests.exceptions.HTTPError(
        "429 Too Many Requests", response=http_status(429)
    )
    assert cspec_failures.classify_failure(rate_limited)["kind"] == "rate_limited"
    assert (
        cspec_failures.classify_failure(
            requests.exceptions.HTTPError("503", response=http_status(503))
        )["kind"]
        == "server_error"
    )


def test_backoff_grows_and_its_jitter_is_never_negative(monkeypatch):
    from tooluniverse import cspec_failures

    monkeypatch.setattr(cspec_failures, "_jitter", lambda: 0.0)
    smallest = [cspec_failures.backoff_wait(retry) for retry in (1, 2)]
    monkeypatch.setattr(cspec_failures, "_jitter", lambda: cspec_failures.JITTER)
    largest = [cspec_failures.backoff_wait(retry) for retry in (1, 2)]

    assert smallest == [0.5, 1.0]
    assert largest == [0.75, 1.5]
    assert cspec_failures.backoff_wait(3) > largest[1]


def test_the_public_search_tool_is_not_retried(monkeypatch):
    """Control: the retry belongs to the resolver's lookup, not to search."""
    scene = Scene(index_replies=[read_timeout()])
    monkeypatch.setattr("requests.get", scene.get)
    tool = ClinGenTool(
        {"name": "ClinGen_search_cspec", "fields": {"operation": "search_cspec"}}
    )

    result = tool.run({"gene": "MYOC"})

    assert result["status"] == "error"
    assert "Timeout" in result["error"]
    assert len(scene.index_calls()) == 1
    assert "degraded" not in result


def test_every_lookup_failed_the_resolver_can_answer_matches_its_declared_schema(
    resolve, clock
):
    entry = next(
        item
        for item in json.loads(CATALOG.read_text())
        if item["name"] == "ClinGen_resolve_cspec"
    )
    outcomes = [
        resolve([tls_eof()] * 10)[0],
        resolve([read_timeout()] * 10)[0],
        resolve([certificate_expired()])[0],
        resolve([http_status(429)])[0],
        resolve([not_json()])[0],
        resolve(snapshot_id="cspec_" + "0" * 64)[0],
        resolve(snapshot_id="../outside")[0],
    ]

    for outcome in outcomes:
        assert outcome["data"]["resolution_status"] == "lookup_failed"
        jsonschema.validate(outcome["data"], entry["return_schema"])


def test_real_time_timeout_retry_waits_briefly_without_mock_clock(
    monkeypatch, tmp_path
):
    """One real-time check: brief backoff genuinely sleeps and stays bounded."""
    import time

    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    scene = Scene(index_replies=[read_timeout(), read_timeout()])
    monkeypatch.setattr("requests.get", scene.get)

    started = time.monotonic()
    result = _tool().run(dict(SCENE))
    elapsed = time.monotonic() - started

    data = result["data"]
    assert data["resolution_status"] == "lookup_failed"
    assert data["error_code"] == "timeout"
    assert data["retry"]["attempted"] == 2
    assert data["retry"]["waited_seconds"] >= 0.5
    assert 0.45 <= elapsed < 5.0
