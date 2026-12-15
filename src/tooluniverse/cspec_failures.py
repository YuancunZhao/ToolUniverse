"""Failure classification and brief backoff for ClinGen CSpec index lookups.

Only transient transport failures of the CSpec index lookup (a closed TLS
connection such as OpenSSL ``UNEXPECTED_EOF_WHILE_READING``, a timeout, or a
reset connection) are retried inside one ``ClinGen_resolve_cspec`` call.
Certificate verification failures, DNS failures, HTTP errors, malformed bodies
and damaged index records fail immediately; TLS verification is never disabled
and HTTPS URLs are never downgraded.
"""

import random
import re
import socket
import ssl
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

# Module-level hooks so offline tests can observe waits without sleeping.
sleep = time.sleep

BASE_BACKOFF = 0.5
JITTER = 0.5
RATE_LIMIT_RETRY_AFTER = 30.0

# Every error_code value ClinGen_resolve_cspec can emit on `lookup_failed`.
KINDS: Tuple[str, ...] = (
    "tls_eof",
    "timeout",
    "connection_error",
    "tls_error",
    "name_resolution",
    "rate_limited",
    "server_error",
    "http_error",
    "invalid_response",
    "index_structure",
    "request_failed",
    "snapshot_unavailable",
    "snapshot_invalid",
    "snapshot_scene_mismatch",
)

_HTTP_STATUS_RE = re.compile(r"\bHTTP\s+(\d{3})\b")

_EOF_MARKERS = (
    "unexpected_eof_while_reading",
    "eof occurred in violation of protocol",
    "eof in violation of protocol",
    "ssleoferror",
)
_CERT_MARKERS = (
    "certificate_verify_failed",
    "certificate verify failed",
    "hostname mismatch",
    "sslcertverificationerror",
)
_DNS_MARKERS = (
    "nameresolutionerror",
    "failed to resolve",
    "nodename nor servname",
    "name or service not known",
    "temporary failure in name resolution",
    "gaierror",
)
_CONNECTION_MARKERS = (
    "connectionreseterror",
    "reset by peer",
    "remotedisconnected",
    "connection aborted",
    "broken pipe",
    "connection refused",
    "max retries exceeded",
)

_GUIDANCE: Dict[str, str] = {
    "tls_eof": (
        "The CSpec host closed the TLS connection and was retried briefly; "
        "wait briefly and rerun ClinGen_resolve_cspec. Do not fall back to "
        "generic rules or fabricate no_released_spec."
    ),
    "timeout": (
        "The CSpec index request timed out after retrying once; wait briefly "
        "and rerun ClinGen_resolve_cspec. Do not fall back to generic rules."
    ),
    "connection_error": (
        "The connection to the CSpec host was interrupted after brief retries; "
        "check network stability and rerun ClinGen_resolve_cspec."
    ),
    "tls_error": (
        "TLS certificate verification failed and is never disabled. Inspect "
        "the CSpec host certificate and local trust store before retrying "
        "ClinGen_resolve_cspec."
    ),
    "name_resolution": (
        "The CSpec host could not be resolved (offline or DNS error). Restore "
        "network connectivity and rerun ClinGen_resolve_cspec."
    ),
    "rate_limited": (
        "The CSpec registry returned HTTP 429 (rate limited). Wait at least "
        "retry.retry_after_seconds before rerunning ClinGen_resolve_cspec."
    ),
    "server_error": (
        "The CSpec registry returned a 5xx server error. Wait briefly and "
        "rerun ClinGen_resolve_cspec; do not assume no specification exists."
    ),
    "http_error": (
        "The CSpec index request returned a non-retryable HTTP error. Inspect "
        "the upstream status; do not treat this as no_applicable_spec."
    ),
    "invalid_response": (
        "The CSpec index returned a non-JSON or unexpected payload shape. Do "
        "not treat this as no_applicable_spec; inspect upstream service state."
    ),
    "index_structure": (
        "The CSpec index contained a structurally damaged record, so "
        "applicability cannot be decided. Do not treat this as "
        "no_applicable_spec."
    ),
    "request_failed": (
        "The CSpec index lookup failed before applicability could be "
        "determined. Do not fall back to generic rules."
    ),
    "snapshot_unavailable": (
        "The requested snapshot was not found in the active runtime directory. "
        "Set TOOLUNIVERSE_CSPEC_RUNTIME_DIR to the directory written by the "
        "resolver, pass a portable resolution_receipt, or rerun "
        "ClinGen_resolve_cspec."
    ),
    "snapshot_invalid": (
        "The snapshot identifier or cached snapshot file failed integrity "
        "checks (malformed id, symlink, or hash mismatch). Rerun "
        "ClinGen_resolve_cspec to write a fresh verified snapshot."
    ),
    "snapshot_scene_mismatch": (
        "The requested scene does not match the historical snapshot's scene. "
        "Supply the snapshot's exact scene or rerun ClinGen_resolve_cspec "
        "without snapshot_id."
    ),
}


def _jitter() -> float:
    return random.uniform(0.0, JITTER)


def backoff_wait(retry: int) -> float:
    """Positive exponential wait for 1-based ``retry`` with non-negative jitter."""
    if retry < 1:
        raise ValueError(f"retry must be >= 1, got {retry!r}")
    base = BASE_BACKOFF * (2 ** (retry - 1))
    factor = 1.0 + max(0.0, float(_jitter()))
    return round(base * factor, 3)


def _exception_chain(exc: BaseException) -> List[BaseException]:
    seen = set()
    chain: List[BaseException] = []
    stack: List[BaseException] = [exc]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        chain.append(current)
        for attr in ("__cause__", "__context__", "reason"):
            nested = getattr(current, attr, None)
            if isinstance(nested, BaseException):
                stack.append(nested)
        for arg in getattr(current, "args", ()):
            if isinstance(arg, BaseException):
                stack.append(arg)
    return chain


def _classification(kind: str, retryable: bool, max_attempts: int) -> Dict[str, Any]:
    return {
        "kind": kind,
        "retryable": retryable,
        "max_attempts": max_attempts,
    }


def classify_failure(exc: BaseException) -> Dict[str, Any]:
    """Classify a raised transport/lookup exception into kind and retry policy."""
    chain = _exception_chain(exc)
    text = " ".join(str(item) for item in chain).lower()

    for item in chain:
        if isinstance(item, socket.gaierror) or type(item).__name__ == (
            "NameResolutionError"
        ):
            return _classification("name_resolution", False, 1)
    if any(marker in text for marker in _DNS_MARKERS):
        return _classification("name_resolution", False, 1)

    for item in chain:
        if isinstance(item, ssl.SSLCertVerificationError):
            return _classification("tls_error", False, 1)
    if any(marker in text for marker in _CERT_MARKERS):
        return _classification("tls_error", False, 1)

    for item in chain:
        if isinstance(item, ssl.SSLEOFError):
            return _classification("tls_eof", True, 3)
    if any(marker in text for marker in _EOF_MARKERS):
        return _classification("tls_eof", True, 3)

    for item in chain:
        if isinstance(item, (requests.exceptions.SSLError, ssl.SSLError)):
            return _classification("tls_error", False, 1)

    for item in chain:
        if isinstance(item, requests.exceptions.Timeout):
            return _classification("timeout", True, 2)

    for item in chain:
        if isinstance(item, requests.exceptions.HTTPError):
            response = getattr(item, "response", None)
            status_code = getattr(response, "status_code", None)
            if status_code == 429:
                return _classification("rate_limited", True, 1)
            if isinstance(status_code, int) and 500 <= status_code < 600:
                return _classification("server_error", True, 1)
            return _classification("http_error", False, 1)

    for item in chain:
        if isinstance(
            item,
            (
                requests.exceptions.ConnectionError,
                ConnectionResetError,
                BrokenPipeError,
            ),
        ):
            return _classification("connection_error", True, 3)

    return _classification("request_failed", False, 1)


def classify_search_error(message: Any) -> Dict[str, Any]:
    """Classify an error message returned by ``ClinGenTool._search_cspec``."""
    text = str(message or "")
    lowered = text.lower()

    if (
        "unexpected cspec index response shape" in lowered
        or "was not valid json" in lowered
    ):
        return _classification("invalid_response", False, 1)
    if (
        "damaged record" in lowered
        or "is damaged:" in lowered
        or "normalizes to an empty identifier" in lowered
    ):
        return _classification("index_structure", False, 1)

    http_match = _HTTP_STATUS_RE.search(text)
    if http_match:
        status_code = int(http_match.group(1))
        if status_code == 429:
            return _classification("rate_limited", True, 1)
        if 500 <= status_code < 600:
            return _classification("server_error", True, 1)
        return _classification("http_error", False, 1)

    if any(marker in lowered for marker in _DNS_MARKERS):
        return _classification("name_resolution", False, 1)
    if any(marker in lowered for marker in _CERT_MARKERS):
        return _classification("tls_error", False, 1)
    if any(marker in lowered for marker in _EOF_MARKERS):
        return _classification("tls_eof", True, 3)
    if "sslerror" in lowered or "[ssl:" in lowered:
        return _classification("tls_error", False, 1)
    if "timeout" in lowered or "timed out" in lowered:
        return _classification("timeout", True, 2)
    if any(marker in lowered for marker in _CONNECTION_MARKERS):
        return _classification("connection_error", True, 3)
    return _classification("request_failed", False, 1)


def guidance_for(kind: str) -> str:
    return _GUIDANCE.get(kind, _GUIDANCE["request_failed"])


def no_retry_metadata(kind: str) -> Dict[str, Any]:
    return {
        "attempted": 1,
        "max_attempts": 1,
        "exhausted": True,
        "waited_seconds": 0.0,
        "backoff_seconds": [],
        "retry_after_seconds": (
            RATE_LIMIT_RETRY_AFTER if kind == "rate_limited" else None
        ),
    }


def _retry_after(kind: str, max_attempts: int, waits: List[float]) -> Optional[float]:
    if kind == "rate_limited":
        return RATE_LIMIT_RETRY_AFTER
    if waits:
        return round(BASE_BACKOFF * (2 ** (max_attempts - 1)), 3)
    return None


def lookup_failed_fields(
    kind: str,
    retryable: bool,
    retry: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Structured metadata attached to every ``lookup_failed`` payload."""
    return {
        "degraded": True,
        "error_code": kind,
        "retryable": retryable,
        "retry": retry if retry is not None else no_retry_metadata(kind),
        "guidance": guidance_for(kind),
    }


def run_index_search(
    search_fn: Callable[[], Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Run ``search_fn`` with brief retries for transient transport failures.

    Returns ``(search_result, None)`` on success, or ``(None, failure_fields)``
    where ``failure_fields`` carries ``reason``, ``degraded``, ``error_code``,
    ``retryable``, ``retry`` and ``guidance``.
    """
    attempted = 0
    waits: List[float] = []
    while True:
        attempted += 1
        try:
            result = search_fn()
        except Exception as exc:  # noqa: BLE001 - converted to lookup_failed
            classified = classify_failure(exc)
            reason = f"{type(exc).__name__}: {exc}"
        else:
            if isinstance(result, dict) and result.get("status") == "success":
                return result, None
            reason = (
                str(result.get("error") or "CSpec lookup failed")
                if isinstance(result, dict)
                else "CSpec lookup failed"
            )
            classified = classify_search_error(reason)

        kind = classified["kind"]
        max_attempts = classified["max_attempts"]
        retryable = classified["retryable"]
        if attempted < max_attempts:
            wait = backoff_wait(attempted)
            waits.append(wait)
            sleep(wait)
            continue

        retry = {
            "attempted": attempted,
            "max_attempts": max_attempts,
            "exhausted": True,
            "waited_seconds": round(sum(waits), 3),
            "backoff_seconds": list(waits),
            "retry_after_seconds": _retry_after(kind, max_attempts, waits),
        }
        return None, {
            "reason": reason,
            **lookup_failed_fields(kind, retryable, retry),
        }
