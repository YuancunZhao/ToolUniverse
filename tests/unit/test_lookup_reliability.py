"""Offline tests for lookup_reliability, gnomad_get_variant_populations, and MyVariant_query_variants.

Uses mocked transports and fake clocks only (no live network requests).
Covers:
- Standardized `lookup_status` (`found`, `not_found`, `invalid_query`,
  `service_error`, `rate_limited`) preserving `error_code` and `query` identity.
- Positive-control self-test per (endpoint, dataset, assembly) with 5-minute
  TTL on successful checks only, concurrent in-flight sharing, and no recursion.
- Exact positive controls: GRCh38 `gnomad_r4` `1-169549811-C-T` (`rs6025`),
  GRCh37 `gnomad_r2_1` `1-169519049-T-C` (`rs6025`), MyVariant `hg38`
  `dbsnp.rsid:rs1801133` incl `chr1:g.11796321G>A`, MyVariant `hg19`
  `dbsnp.rsid:rs1801133` incl `chr1:g.11856378G>A`.
- Never reporting negatives without a valid positive check, HTTP 200 success,
  and an explicit business miss; GraphQL errors / empty / mixed GraphQL never
  imply absence; no AC=0 inference; free-text zero distinct from absence.
- 429 exponential backoff (2/4/8/16s + non-negative jitter), Retry-After
  (seconds & HTTP-date), 90s budget cutoff with `next_allowed_time`,
  cumulative wait history, and elapsed time.
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import patch

import pytest
import requests

from tooluniverse.gnomad_tool import (
    GNOMAD_SELF_TEST_CACHE,
    gnomADGetVariantPopulations,
)
from tooluniverse.lookup_reliability import (
    LOOKUP_STATUS_FOUND,
    LOOKUP_STATUS_INVALID_QUERY,
    LOOKUP_STATUS_NOT_FOUND,
    LOOKUP_STATUS_RATE_LIMITED,
    LOOKUP_STATUS_SERVICE_ERROR,
    PositiveControlCache,
    execute_with_retry,
)
from tooluniverse.mygene_tool import MYVARIANT_SELF_TEST_CACHE, MyVariantTool

pytestmark = pytest.mark.unit


GNOMAD_CONFIG = {
    "type": "gnomADGetVariantPopulations",
    "name": "gnomad_get_variant_populations",
    "parameter": {
        "type": "object",
        "properties": {
            "variant_id": {"type": "string"},
            "dataset": {"type": "string"},
        },
        "required": ["variant_id"],
    },
}

MYVARIANT_CONFIG = {
    "name": "MyVariant_query_variants",
    "fields": {"operation": "query"},
}


class _FakeClock:
    def __init__(self, start_mono: float = 1000.0):
        self.mono = start_mono
        self.utc = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.mono

    def utcnow(self) -> datetime:
        return self.utc

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.mono += seconds
        self.utc += timedelta(seconds=seconds)


class _FakeResponse:
    def __init__(self, payload, status_code=200, headers=None, text=""):
        self._payload = payload
        self.status_code = status_code
        self.headers = dict(headers or {})
        self.text = text
        self.url = "https://gnomad.broadinstitute.org/api"

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(str(self.status_code), response=self)

    def json(self):
        if isinstance(self._payload, BaseException):
            raise self._payload
        return self._payload


def _gnomad_control_response(variant_id="1-169549811-C-T", rsid="rs6025", rg="GRCh38"):
    chrom, pos, ref, alt = variant_id.split("-")
    return _FakeResponse(
        {
            "data": {
                "variant": {
                    "variant_id": variant_id,
                    "reference_genome": rg,
                    "chrom": chrom,
                    "pos": int(pos),
                    "ref": ref,
                    "alt": alt,
                    "rsid": rsid,
                }
            }
        }
    )


def _myvariant_control_response(assembly="hg38"):
    if assembly == "hg38":
        hits = [
            {"_id": "chr1:g.11796321G>C", "dbsnp": {"rsid": "rs1801133"}},
            {"_id": "chr1:g.11796321G>A", "dbsnp": {"rsid": "rs1801133"}},
        ]
    else:
        hits = [
            {"_id": "chr1:g.11856378G>C", "dbsnp": {"rsid": "rs1801133"}},
            {"_id": "chr1:g.11856378G>A", "dbsnp": {"rsid": "rs1801133"}},
        ]
    return _FakeResponse({"total": len(hits), "hits": hits})


@pytest.fixture(autouse=True)
def _clear_self_test_caches():
    GNOMAD_SELF_TEST_CACHE.clear()
    MYVARIANT_SELF_TEST_CACHE.clear()
    yield
    GNOMAD_SELF_TEST_CACHE.clear()
    MYVARIANT_SELF_TEST_CACHE.clear()


# --- Retry policy tests (fake clock) -----------------------------------------


def test_retry_2_4_8_16_schedule_with_jitter_and_wait_history():
    clock = _FakeClock()
    attempts = 0

    def send():
        nonlocal attempts
        attempts += 1
        return _FakeResponse({}, status_code=429)

    outcome, retry = execute_with_retry(
        send,
        retry_statuses=frozenset({429}),
        transient_exceptions=(requests.exceptions.Timeout,),
        jitter_fn=lambda _base: 0.25,
        sleep_fn=clock.sleep,
        monotonic_fn=clock.monotonic,
        utcnow_fn=clock.utcnow,
    )

    assert outcome.status_code == 429
    assert attempts == 5
    assert clock.sleeps == [2.25, 4.25, 8.25, 16.25]
    assert retry["attempts"] == 5
    assert retry["exhausted"] is True
    assert retry["budget_exceeded"] is False
    assert retry["waited_seconds"] == pytest.approx(31.0)
    assert retry["elapsed_seconds"] == pytest.approx(31.0)
    assert len(retry["wait_history"]) == 4
    assert retry["next_allowed_time"] is not None


def test_retry_honors_retry_after_seconds_and_http_date_and_stops_over_90s_budget():
    clock = _FakeClock()
    future_date = format_datetime(clock.utcnow() + timedelta(seconds=100), usegmt=True)
    responses = [
        _FakeResponse({}, status_code=429, headers={"Retry-After": "10"}),
        _FakeResponse({}, status_code=429, headers={"Retry-After": future_date}),
    ]
    idx = 0

    def send():
        nonlocal idx
        resp = responses[idx]
        idx += 1
        return resp

    outcome, retry = execute_with_retry(
        send,
        retry_statuses=frozenset({429}),
        transient_exceptions=(requests.exceptions.Timeout,),
        budget_seconds=90.0,
        jitter_fn=lambda _base: 0.0,
        sleep_fn=clock.sleep,
        monotonic_fn=clock.monotonic,
        utcnow_fn=clock.utcnow,
    )

    assert outcome.status_code == 429
    assert clock.sleeps == [10.0]  # 2nd Retry-After (90s remaining + 10s elapsed > 90s)
    assert retry["attempts"] == 2
    assert retry["exhausted"] is True
    assert retry["budget_exceeded"] is True
    assert retry["retry_after_format"] == "http_date"
    assert retry["waited_seconds"] == pytest.approx(10.0)
    assert retry["elapsed_seconds"] == pytest.approx(10.0)
    assert len(retry["wait_history"]) == 1
    assert (
        retry["next_allowed_time"]
        == (clock.utcnow() + timedelta(seconds=90.0)).isoformat()
    )


# --- PositiveControlCache tests (TTL, concurrency, no recursion) -------------


def test_positive_control_cache_5min_ttl_success_only():
    clock = _FakeClock()
    cache = PositiveControlCache(ttl_seconds=300.0, monotonic_fn=clock.monotonic)
    calls = 0

    def failing_probe():
        nonlocal calls
        calls += 1
        return {"passed": False, "error_code": "service_error"}

    def passing_probe():
        nonlocal calls
        calls += 1
        return {"passed": True}

    # Failures are never cached.
    assert cache.ensure(("ep", "ds", "GRCh38"), failing_probe)["passed"] is False
    assert cache.ensure(("ep", "ds", "GRCh38"), failing_probe)["passed"] is False
    assert calls == 2

    # First success is cached for 300s.
    first = cache.ensure(("ep", "ds", "GRCh38"), passing_probe, now_fn=clock.utcnow)
    assert first["passed"] is True and first["cached"] is False
    assert calls == 3

    clock.mono += 299.0
    second = cache.ensure(("ep", "ds", "GRCh38"), passing_probe, now_fn=clock.utcnow)
    assert second["passed"] is True and second["cached"] is True
    assert calls == 3

    clock.mono += 2.0  # total 301s > 300s TTL
    third = cache.ensure(("ep", "ds", "GRCh38"), passing_probe, now_fn=clock.utcnow)
    assert third["passed"] is True and third["cached"] is False
    assert calls == 4


def test_positive_control_cache_concurrent_sharing_and_no_recursion():
    cache = PositiveControlCache(ttl_seconds=300.0)
    entered = threading.Event()
    release = threading.Event()
    probe_calls = 0

    def slow_probe():
        nonlocal probe_calls
        probe_calls += 1
        entered.set()
        release.wait(timeout=5.0)
        return {"passed": True}

    results: list[dict] = []

    def worker():
        results.append(cache.ensure(("ep", "gnomad_r4", "GRCh38"), slow_probe))

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    assert entered.wait(timeout=5.0)
    t2.start()
    release.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert probe_calls == 1
    assert len(results) == 2
    assert all(r["passed"] is True for r in results)
    assert any(r.get("shared_inflight") is True for r in results)

    # Re-entrancy / recursion guard on the same thread.
    def recursive_probe():
        inner = cache.ensure(("ep", "rec", "GRCh38"), recursive_probe)
        assert inner["passed"] is False
        assert inner["recursion_refused"] is True
        return {"passed": True}

    outer = cache.ensure(("ep", "rec", "GRCh38"), recursive_probe)
    assert outer["passed"] is True


# --- gnomad_get_variant_populations reliability contract ---------------------


def test_gnomad_populations_never_reports_not_found_if_positive_control_fails(
    monkeypatch,
):
    monkeypatch.setattr("tooluniverse.gnomad_tool.time.sleep", lambda _s: None)
    tool = gnomADGetVariantPopulations(GNOMAD_CONFIG)
    responses = [
        # Positive control returns wrong variant -> self-test mismatch
        _gnomad_control_response(variant_id="1-999-A-G", rsid="rs999"),
    ]
    idx = 0

    def post(*_args, **_kwargs):
        nonlocal idx
        resp = responses[min(idx, len(responses) - 1)]
        idx += 1
        return resp

    tool.session.post = post

    result = tool.run({"variant_id": "X-154367694-TA-T", "dataset": "gnomad_r4"})

    assert result["status"] == "error"
    assert result["lookup_status"] == LOOKUP_STATUS_SERVICE_ERROR
    assert result["error_code"] == "self_test_mismatch"
    assert result["self_test"]["passed"] is False
    assert result["query"]["variant_id"] == "X-154367694-TA-T"
    assert result["query"]["dataset"] == "gnomad_r4"
    assert result["query"]["reference_genome"] == "GRCh38"


def test_gnomad_populations_mixed_graphql_and_empty_never_not_found():
    for payload in (
        {
            "errors": [{"message": "Variant not found"}],
            "data": {"variant": {"variant_id": "1-100-A-G"}},
        },
        {
            "errors": [{"message": "Variant not found"}, {"message": "secondary"}],
            "data": None,
        },
        {"data": {"variant": None}},
    ):
        tool = gnomADGetVariantPopulations(GNOMAD_CONFIG)
        tool.session.post = lambda *_a, _p=payload, **_kw: _FakeResponse(_p)
        result = tool.run({"variant_id": "1-100-A-G", "dataset": "gnomad_r4"})
        assert result["status"] == "error"
        assert result["lookup_status"] == LOOKUP_STATUS_SERVICE_ERROR
        assert result["error_code"] != "not_found"


def test_gnomad_populations_verified_miss_grch37_and_lenient_formats():
    tool = gnomADGetVariantPopulations(GNOMAD_CONFIG)
    sent_ids = []

    def post(_url, json=None, timeout=None):  # noqa: ARG001
        vid = json["variables"]["variantId"]
        sent_ids.append(vid)
        if vid == "1-169519049-T-C":
            return _gnomad_control_response(
                variant_id="1-169519049-T-C", rsid="rs6025", rg="GRCh37"
            )
        return _FakeResponse(
            {"errors": [{"message": "Variant not found"}], "data": {"variant": None}}
        )

    tool.session.post = post

    result = tool.run({"variant_id": "chr1:100:A:G", "dataset": "gnomad_r2_1"})

    assert sent_ids == ["1-169519049-T-C", "1-100-A-G"]
    assert result["status"] == "error"
    assert result["lookup_status"] == LOOKUP_STATUS_NOT_FOUND
    assert result["error_code"] == "not_found"
    assert result["data"] is None  # never infers AC=0
    assert result["self_test"]["passed"] is True
    assert result["query"] == {
        "variant_id": "1-100-A-G",
        "dataset": "gnomad_r2_1",
        "reference_genome": "GRCh37",
        "dataset_release": None,
    }


# --- MyVariant_query_variants reliability contract ---------------------------


def test_myvariant_query_structured_miss_requires_positive_control():
    tool = MyVariantTool(MYVARIANT_CONFIG)

    def fake_get(_url, params=None, timeout=None):  # noqa: ARG001
        if params["q"] == "dbsnp.rsid:rs1801133":
            return _myvariant_control_response(params.get("assembly", "hg19"))
        return _FakeResponse({"total": 0, "hits": []})

    with patch("tooluniverse.mygene_tool.requests.get", side_effect=fake_get):
        hg38 = tool.run({"query": "clinvar.846620", "assembly": "hg38"})
        hg19 = tool.run({"query": "VCV000846620", "assembly": "hg19"})

    assert hg38["lookup_status"] == LOOKUP_STATUS_NOT_FOUND
    assert hg38["query"]["effective_query"] == "clinvar.variant_id:846620"
    assert hg38["self_test"]["passed"] is True
    assert hg38["self_test"]["matched_id"] == "chr1:g.11796321G>A"

    assert hg19["lookup_status"] == LOOKUP_STATUS_NOT_FOUND
    assert hg19["query"]["effective_query"] == "clinvar.variant_id:846620"
    assert hg19["self_test"]["passed"] is True
    assert hg19["self_test"]["matched_id"] == "chr1:g.11856378G>A"


def test_myvariant_query_free_text_zero_is_distinct_from_absence():
    tool = MyVariantTool(MYVARIANT_CONFIG)

    with patch(
        "tooluniverse.mygene_tool.requests.get",
        side_effect=[
            _myvariant_control_response(),
            _FakeResponse({"total": 0, "hits": []}),
        ],
    ):
        result = tool.run({"query": "nonexistent free text phrase", "assembly": "hg38"})

    assert result["status"] == "success"
    assert result["lookup_status"] == LOOKUP_STATUS_INVALID_QUERY
    assert result["zero_hits_distinct_from_absence"] is True
    assert result["error_code"] == "free_text_no_hits"
    assert result["query"]["query_type"] == "free_text"


def test_myvariant_query_self_test_failure_blocks_not_found():
    tool = MyVariantTool(MYVARIANT_CONFIG)

    def fake_get(_url, params=None, timeout=None):  # noqa: ARG001
        if params["q"] == "dbsnp.rsid:rs1801133":
            # Missing expected chr1:g.11796321G>A
            return _FakeResponse({"total": 1, "hits": [{"_id": "chr1:g.11796321G>C"}]})
        return _FakeResponse({"total": 0, "hits": []})

    with patch("tooluniverse.mygene_tool.requests.get", side_effect=fake_get):
        result = tool.run({"query": "rs99999999999", "assembly": "hg38"})

    assert result["status"] == "error"
    assert result["lookup_status"] == LOOKUP_STATUS_SERVICE_ERROR
    assert result["error_code"] == "self_test_mismatch"
    assert result["self_test"]["passed"] is False


def test_myvariant_query_429_retries_and_reports_rate_limited(monkeypatch):
    clock = _FakeClock()
    monkeypatch.setattr("tooluniverse.mygene_tool.time.sleep", clock.sleep)
    monkeypatch.setattr(
        "tooluniverse.mygene_tool._myvariant_monotonic", clock.monotonic
    )
    monkeypatch.setattr("tooluniverse.mygene_tool._myvariant_utcnow", clock.utcnow)
    tool = MyVariantTool(MYVARIANT_CONFIG)

    with patch(
        "tooluniverse.mygene_tool.requests.get",
        return_value=_FakeResponse({}, status_code=429),
    ):
        result = tool.run({"query": "rs6025", "assembly": "hg38"})

    assert result["status"] == "error"
    assert result["lookup_status"] == LOOKUP_STATUS_RATE_LIMITED
    assert result["error_code"] == "rate_limited"
    assert result["retry"]["attempts"] == 5
    assert result["retry"]["exhausted"] is True
    assert result["retry"]["waited_seconds"] >= 30.0
