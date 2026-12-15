"""Reliability primitives shared by the variant lookup providers.

Three pieces, used by ``gnomad_get_variant_populations`` and
``MyVariant_query_variants``:

``lookup_status``
    A closed set -- ``found``, ``not_found``, ``invalid_query``,
    ``service_error``, ``rate_limited`` -- that says how far a lookup result
    may be trusted. It is added beside the provider's own ``error_code``, which
    is left exactly as it was. Only ``not_found`` is a verified negative.

:func:`execute_with_retry`
    Bounded retry for HTTP 429 and transient failures: 2/4/8/16 s exponential
    backoff plus non-negative jitter, ``Retry-After`` (delta-seconds or
    HTTP-date) honoured as a floor that can lengthen but never shorten a wait,
    a 90 s total budget, and a receipt of every wait.

:class:`PositiveControlCache`
    A first-use positive control per (endpoint, dataset, assembly), cached for
    five minutes on success only and shared between concurrent callers. A
    lookup miss is never reported as ``not_found`` unless this check passed.
"""

import random
import threading
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

LOOKUP_STATUS_FOUND = "found"
LOOKUP_STATUS_NOT_FOUND = "not_found"
LOOKUP_STATUS_INVALID_QUERY = "invalid_query"
LOOKUP_STATUS_SERVICE_ERROR = "service_error"
LOOKUP_STATUS_RATE_LIMITED = "rate_limited"

LOOKUP_STATUSES = frozenset(
    {
        LOOKUP_STATUS_FOUND,
        LOOKUP_STATUS_NOT_FOUND,
        LOOKUP_STATUS_INVALID_QUERY,
        LOOKUP_STATUS_SERVICE_ERROR,
        LOOKUP_STATUS_RATE_LIMITED,
    }
)

# Four waits of 2 + 4 + 8 + 16 s, so a persistent 429 without Retry-After keeps
# the caller waiting at least 30 s before it is reported as rate_limited.
DEFAULT_BACKOFF_SCHEDULE: Tuple[float, ...] = (2.0, 4.0, 8.0, 16.0)
DEFAULT_RETRY_BUDGET_SECONDS = 90.0
DEFAULT_SELF_TEST_TTL_SECONDS = 300.0
DEFAULT_JITTER_FRACTION = 0.25
MAX_JITTER_SECONDS = 1.0

# How long a thread sharing another thread's in-flight check waits before it
# gives up and reports the check as failed. The owner always signals, so this
# is only a guard against a thread that never returns.
_INFLIGHT_WAIT_SECONDS = 120.0


def utcnow() -> datetime:
    """The current UTC time, as a timezone-aware datetime."""
    return datetime.now(timezone.utc)


def default_jitter(base_seconds: float) -> float:
    """Non-negative jitter: up to a quarter of the wait, at most one second."""
    if base_seconds <= 0.0:
        return 0.0
    return random.uniform(
        0.0, min(MAX_JITTER_SECONDS, base_seconds * DEFAULT_JITTER_FRACTION)
    )


def parse_retry_after(
    value: Any, now: Optional[datetime] = None
) -> Tuple[Optional[float], Optional[str]]:
    """Seconds to wait per a ``Retry-After`` header, and which syntax it used.

    RFC 9110 allows either delay-seconds or an HTTP-date. Returns
    ``(seconds, "seconds" | "http_date")``, with seconds clamped at zero (a
    date in the past asks for no wait), or ``(None, None)`` when the header is
    absent or cannot be read.
    """
    if value is None:
        return None, None
    text = str(value).strip()
    if not text:
        return None, None
    try:
        return max(0.0, float(text)), "seconds"
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None, None
    if when is None:
        return None, None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    current = now or utcnow()
    return max(0.0, (when - current).total_seconds()), "http_date"


def _retry_after_header(response: Any) -> Any:
    """The ``Retry-After`` header of a response, whatever its case."""
    try:
        headers = getattr(response, "headers", None) or {}
        value = headers.get("Retry-After")
        if value is not None:
            return value
        for name, header in headers.items():
            if str(name).lower() == "retry-after":
                return header
    except Exception:  # noqa: BLE001 - never raise from an error path
        return None
    return None


def _is_transient(exc: BaseException, transient_exceptions: Any) -> bool:
    """True when a raised exception is worth another attempt.

    ``transient_exceptions`` is either a tuple of exception types or a
    predicate, so a caller can retry a reset connection without retrying a
    certificate that did not verify.
    """
    if callable(transient_exceptions):
        return bool(transient_exceptions(exc))
    return isinstance(exc, transient_exceptions)


def execute_with_retry(
    send_once: Callable[[], Any],
    *,
    retry_statuses: frozenset,
    transient_exceptions: Any,
    backoff_schedule: Tuple[float, ...] = DEFAULT_BACKOFF_SCHEDULE,
    max_attempts: Optional[int] = None,
    budget_seconds: float = DEFAULT_RETRY_BUDGET_SECONDS,
    jitter_fn: Optional[Callable[[float], float]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    utcnow_fn: Callable[[], datetime] = utcnow,
) -> Tuple[Any, Dict[str, Any]]:
    """Run ``send_once`` up to ``max_attempts`` times; return the last outcome.

    The first value is the response, or the exception when the attempts ran
    out on a raised request. The second is the ``retry`` receipt::

        attempts, max_attempts, exhausted, status_codes
        budget_seconds, budget_exceeded
        waited_seconds        time actually slept, cumulative
        elapsed_seconds       first attempt started to return
        wait_history          one entry per sleep: attempt, status_code,
                              wait_seconds, basis, retry_after_seconds
        retry_after_seconds, retry_after_format   the last header read
        next_allowed_time     ISO-8601 UTC, set when the caller was told to
                              wait longer than was spent here

    A wait is the schedule's backoff, lengthened to a readable ``Retry-After``
    and never shortened below it, plus non-negative jitter. Before sleeping it
    is checked against the budget: a wait that would carry the total past
    ``budget_seconds`` is not started, and the last response is returned at
    once with ``budget_exceeded`` and ``next_allowed_time``. The budget bounds
    waiting and attempts, not the duration of any single request.
    """
    attempts = (
        len(backoff_schedule) + 1 if max_attempts is None else max(1, int(max_attempts))
    )
    if jitter_fn is None:
        jitter_fn = default_jitter
    started = monotonic_fn()
    wait_history: List[Dict[str, Any]] = []
    retry: Dict[str, Any] = {
        "attempts": 0,
        "max_attempts": attempts,
        "exhausted": False,
        "budget_seconds": float(budget_seconds),
        "budget_exceeded": False,
        "status_codes": [],
        "retry_after_seconds": None,
        "retry_after_format": None,
        "waited_seconds": 0.0,
        "elapsed_seconds": 0.0,
        "wait_history": wait_history,
        "next_allowed_time": None,
    }

    def _planned_wait(response: Any, attempt: int) -> Dict[str, Any]:
        index = min(attempt, len(backoff_schedule) - 1) if backoff_schedule else 0
        floor = float(backoff_schedule[index]) if backoff_schedule else 0.0
        seconds, kind = parse_retry_after(
            _retry_after_header(response), now=utcnow_fn()
        )
        if kind is None:
            wait, basis = floor, "exponential_backoff"
        else:
            wait, basis = max(seconds, floor), f"retry_after_{kind}"
        return {
            "attempt": attempt + 1,
            "status_code": getattr(response, "status_code", None),
            "wait_seconds": wait + max(0.0, float(jitter_fn(wait))),
            "basis": basis,
            "retry_after_seconds": seconds,
            "retry_after_format": kind,
        }

    def _finish(
        outcome: Any, *, exhausted: bool, planned: Optional[Dict[str, Any]]
    ) -> Tuple[Any, Dict[str, Any]]:
        retry["exhausted"] = exhausted
        if planned is not None and exhausted:
            retry["next_allowed_time"] = (
                utcnow_fn() + timedelta(seconds=planned["wait_seconds"])
            ).isoformat()
        retry["elapsed_seconds"] = round(max(0.0, monotonic_fn() - started), 6)
        return outcome, retry

    for attempt in range(attempts):
        retry["attempts"] = attempt + 1
        try:
            response = send_once()
        except Exception as exc:  # noqa: BLE001 - classified just below
            retry["status_codes"].append(None)
            if not _is_transient(exc, transient_exceptions):
                return _finish(exc, exhausted=False, planned=None)
            if attempt == attempts - 1:
                return _finish(exc, exhausted=True, planned=None)
            # No server advice accompanies a dropped connection.
            outcome: Any = exc
            planned = _planned_wait(None, attempt)
        else:
            outcome = response
            code = getattr(response, "status_code", None)
            retry["status_codes"].append(code)
            if code not in retry_statuses:
                return _finish(response, exhausted=False, planned=None)
            planned = _planned_wait(response, attempt)
            if attempt == attempts - 1:
                return _finish(response, exhausted=True, planned=planned)

        retry["retry_after_seconds"] = planned["retry_after_seconds"]
        retry["retry_after_format"] = planned["retry_after_format"]
        elapsed = max(0.0, monotonic_fn() - started)
        if elapsed + planned["wait_seconds"] > budget_seconds:
            retry["budget_exceeded"] = True
            return _finish(outcome, exhausted=True, planned=planned)
        sleep_fn(planned["wait_seconds"])
        retry["waited_seconds"] = round(
            retry["waited_seconds"] + planned["wait_seconds"], 6
        )
        wait_history.append(
            {
                key: planned[key]
                for key in (
                    "attempt",
                    "status_code",
                    "wait_seconds",
                    "basis",
                    "retry_after_seconds",
                )
            }
        )
        retry["elapsed_seconds"] = round(max(0.0, monotonic_fn() - started), 6)
    return None, retry  # pragma: no cover - every branch returns inside the loop


class _InflightCheck:
    __slots__ = ("event", "result")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Optional[Dict[str, Any]] = None


class PositiveControlCache:
    """Thread-safe five-minute cache of passed positive-control checks.

    Only a passed check is remembered, for ``ttl_seconds``. A failed check is
    never cached, so the next lookup tries again. While one thread runs the
    check, other threads asking for the same key wait for its result instead of
    each sending their own probe. A check that asks for its own key again on
    the same thread is refused rather than recursed into.
    """

    def __init__(
        self,
        *,
        ttl_seconds: float = DEFAULT_SELF_TEST_TTL_SECONDS,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ttl_seconds = float(ttl_seconds)
        self._monotonic = monotonic_fn
        self._lock = threading.Lock()
        self._entries: Dict[Tuple[str, ...], Tuple[float, Dict[str, Any]]] = {}
        self._inflight: Dict[Tuple[str, ...], _InflightCheck] = {}
        self._local = threading.local()

    def clear(self) -> None:
        """Forget every remembered check."""
        with self._lock:
            self._entries.clear()

    def store(self, key: Tuple[str, ...], outcome: Dict[str, Any]) -> None:
        """Remember a passed check until its time to live is over."""
        if not outcome.get("passed"):
            return
        with self._lock:
            self._entries[key] = (
                self._monotonic() + self.ttl_seconds,
                dict(outcome, cached=True),
            )

    def _this_thread_checks(self) -> set:
        checks = getattr(self._local, "checks", None)
        if checks is None:
            checks = set()
            self._local.checks = checks
        return checks

    def ensure(
        self,
        key: Tuple[str, ...],
        probe_fn: Callable[[], Dict[str, Any]],
        *,
        now_fn: Callable[[], datetime] = utcnow,
    ) -> Dict[str, Any]:
        """The remembered result for ``key``, or run ``probe_fn`` once to get it.

        ``probe_fn`` returns a dict with ``passed`` and whatever the caller
        wants on the receipt. The result carries ``cached`` (a remembered
        check) or ``shared_inflight`` (another thread's check, waited for).
        """
        if key in self._this_thread_checks():
            return {
                "passed": False,
                "cached": False,
                "recursion_refused": True,
                "error_code": "self_test_recursion",
                "error": "A positive-control check asked for its own result; it was not run again.",
            }

        with self._lock:
            remembered = self._entries.get(key)
            if remembered is not None:
                expires_at, outcome = remembered
                if self._monotonic() < expires_at:
                    return dict(outcome)
                del self._entries[key]
            check = self._inflight.get(key)
            owner = check is None
            if owner:
                check = _InflightCheck()
                self._inflight[key] = check

        if not owner:
            check.event.wait(_INFLIGHT_WAIT_SECONDS)
            if check.result is None:
                return {
                    "passed": False,
                    "cached": False,
                    "shared_inflight": True,
                    "error_code": "self_test_incomplete",
                    "error": "The positive-control check running in another thread did not finish.",
                }
            return dict(check.result, shared_inflight=True)

        self._this_thread_checks().add(key)
        outcome: Optional[Dict[str, Any]] = None
        try:
            try:
                outcome = dict(probe_fn())
            except Exception as exc:  # noqa: BLE001 - a broken check is a failed one
                outcome = {
                    "passed": False,
                    "error_code": "self_test_failed",
                    "error": str(exc),
                }
            if outcome.get("passed"):
                checked_at = now_fn()
                outcome["checked_at"] = checked_at.isoformat()
                outcome["expires_at"] = (
                    checked_at + timedelta(seconds=self.ttl_seconds)
                ).isoformat()
                self.store(key, outcome)
            outcome["cached"] = False
            return outcome
        finally:
            self._this_thread_checks().discard(key)
            with self._lock:
                check.result = outcome
                self._inflight.pop(key, None)
            check.event.set()
