"""GenCC export loading: how a read can fail, what is cached, and for how long.

Every export body here is synthetic and shaped like the public GenCC
submissions export. No test reaches the network: ``requests.get`` is replaced
at the module, and every on-disk cache is pointed at the test's own temporary
directory, so nothing a test writes can reach a real user's shared cache.
"""

import base64
import email.utils
import hashlib
import io
import json
import os
import stat
import threading
import time
from datetime import datetime, timezone

import pytest
import requests
import urllib3.response

from tooluniverse import gencc_tool
from tooluniverse.gencc_tool import (
    GENCC_CACHE_FILE,
    GENCC_MIN_RETRY_AFTER_SECONDS,
    GENCC_TSV_URL,
    GenCCExportError,
    GenCCTool,
    _gencc_cache,
    _load_gencc_export,
)

pytestmark = pytest.mark.unit

COLUMNS = (
    "uuid",
    "gene_curie",
    "gene_symbol",
    "disease_curie",
    "disease_title",
    "classification_curie",
    "classification_title",
    "moi_curie",
    "submitter_title",
)
GENE_CONFIG = {
    "name": "GenCC_search_gene",
    "parameter": {"properties": {"operation": {"const": "search_gene"}}},
    "fields": {"operation": "search_gene"},
}


def export_text(rows=3, gene="TCF12"):
    """A synthetic submissions TSV with the export's own column names."""
    lines = ["\t".join(COLUMNS)]
    for index in range(rows):
        lines.append(
            "\t".join(
                (
                    f"GENCC_900000-{gene}-{index}",
                    "HGNC:11623",
                    gene,
                    "MONDO:0030534",
                    "synthetic disease",
                    "GENCC:100002",
                    "Strong",
                    "HP:0000006",
                    f"Synthetic Submitter {index}",
                )
            )
        )
    return "\n".join(lines) + "\n"


class Body:
    """A streamed HTTP response: bytes yielded on demand, ``close`` recorded.

    A chunk may be a callable (which may sleep or raise) or an exception, so a
    test can make a body trickle, stall or fail part-way. It carries the
    ``urllib3`` response a real download has, so the loader treats it as bytes
    that arrived over the transport, unless ``from_transport`` is False: then
    it is a stand-in, built by hand, as a test double or an offline replay's is.
    """

    def __init__(
        self, chunks, status=200, headers=None, url=GENCC_TSV_URL, from_transport=True
    ):
        self.chunks = chunks
        self.status_code = status
        self.headers = headers or {}
        self.url = url
        self.reason = {
            429: "Too Many Requests",
            503: "Service Unavailable",
            404: "Not Found",
            403: "Forbidden",
        }.get(status, "OK")
        self.encoding = "utf-8"
        self.closed = False
        self.reads = 0
        self.raw = (
            urllib3.response.HTTPResponse(
                body=io.BytesIO(b""),
                status=status,
                headers=self.headers,
                preload_content=False,
                decode_content=False,
            )
            if from_transport
            else None  # what a hand-built requests.Response carries
        )

    def iter_content(self, chunk_size=65536):
        for chunk in self.chunks:
            self.reads += 1
            if callable(chunk):
                chunk = chunk()
            if isinstance(chunk, BaseException):
                raise chunk
            yield chunk

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(
                f"{self.status_code} Error: {self.reason} for url: {self.url}",
                response=self,
            )

    def close(self):
        self.closed = True


def trickle():
    """Yield one byte every few milliseconds for about four seconds: a body
    far slower than any cap under test. It does end, so a download whose cap
    is not enforced fails the test instead of hanging it."""
    for _ in range(2000):
        time.sleep(0.002)
        yield b"x"


def ok_body(text=None):
    return Body([(text if text is not None else export_text()).encode("utf-8")])


def serve(monkeypatch, *responses):
    """Answer ``requests.get`` from ``responses`` in order; record every call."""
    calls = []
    remaining = list(responses)

    def fake_get(url, **kwargs):
        calls.append((url, kwargs))
        item = remaining.pop(0) if len(remaining) > 1 else responses[-1]
        if isinstance(item, BaseException):
            raise item
        return item

    monkeypatch.setattr("tooluniverse.gencc_tool.requests.get", fake_get)
    return calls


def cache_dir(tmp_path):
    return tmp_path / "gencc"


def cache_file(tmp_path):
    return cache_dir(tmp_path) / GENCC_CACHE_FILE


def reset_process_cache():
    """Forget what this process remembers, as another process would have nothing."""
    with gencc_tool._gencc_condition:
        _gencc_cache.update(data=None, provenance=None, timestamp=0)
        gencc_tool._gencc_inflight.clear()


@pytest.fixture(autouse=True)
def isolated_gencc(monkeypatch, tmp_path):
    """A cold process cache and a shared cache under the test's own directory."""
    reset_process_cache()
    monkeypatch.setenv("TOOLUNIVERSE_GENCC_CACHE_DIR", str(cache_dir(tmp_path)))
    for name in ("TOOLUNIVERSE_CACHE_DIR", "XDG_CACHE_HOME"):
        monkeypatch.delenv(name, raising=False)
    yield
    reset_process_cache()


def allowed_time(failure):
    return datetime.fromisoformat(failure.next_allowed_time)


# --------------------------------------------------------------------------- #
# 429: retryable, after the window the server names (or a floor)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "header, expected_seconds, expected_format",
    [
        ("120", 120.0, "seconds"),
        ("1", GENCC_MIN_RETRY_AFTER_SECONDS, "seconds"),  # never below the floor
        (None, GENCC_MIN_RETRY_AFTER_SECONDS, None),  # no advice: the floor
    ],
)
def test_rate_limit_is_retryable_after_the_advised_window(
    monkeypatch, header, expected_seconds, expected_format
):
    headers = {"Retry-After": header} if header is not None else {}
    serve(monkeypatch, Body([b"slow down"], status=429, headers=headers))
    before = datetime.fromtimestamp(time.time(), timezone.utc)

    with pytest.raises(GenCCExportError) as error:
        _load_gencc_export()

    failure = error.value
    assert failure.error_code == "rate_limited"
    assert failure.retryable is True
    assert failure.status_code == 429
    assert failure.retry_after_seconds == expected_seconds
    assert failure.retry_after_format == expected_format
    assert "429" in str(failure)
    # Not before the window has passed, and not an absurd time either.
    drift = abs((allowed_time(failure) - before).total_seconds() - expected_seconds)
    assert drift < 5


def test_retry_after_as_an_http_date_is_understood(monkeypatch):
    when = email.utils.formatdate(time.time() + 240, usegmt=True)
    serve(monkeypatch, Body([b"slow down"], status=429, headers={"Retry-After": when}))

    with pytest.raises(GenCCExportError) as error:
        _load_gencc_export()

    assert error.value.retry_after_format == "http_date"
    assert 230 <= error.value.retry_after_seconds <= 240


def test_an_unreadable_retry_after_falls_back_to_the_floor(monkeypatch):
    serve(
        monkeypatch,
        Body([b"slow down"], status=429, headers={"Retry-After": "later, maybe"}),
    )

    with pytest.raises(GenCCExportError) as error:
        _load_gencc_export()

    assert error.value.retry_after_seconds == GENCC_MIN_RETRY_AFTER_SECONDS
    assert error.value.retry_after_format is None


def test_a_rate_limited_read_is_never_cached_or_published(monkeypatch, tmp_path):
    serve(monkeypatch, Body([b"slow down"], status=429, headers={"Retry-After": "5"}))

    for _ in range(2):
        with pytest.raises(GenCCExportError):
            _load_gencc_export()

    assert _gencc_cache["data"] is None
    assert not cache_dir(tmp_path).exists()


def test_gencc_search_reports_the_rate_limit_and_when_to_retry(monkeypatch):
    serve(monkeypatch, Body([b"slow down"], status=429, headers={"Retry-After": "90"}))

    result = GenCCTool(GENE_CONFIG).run({"gene_symbol": "TCF12"})

    assert result["status"] == "error"
    assert result["error"].startswith("Failed to download GenCC data: ")
    assert "429" in result["error"]
    assert result["error_code"] == "rate_limited"
    assert result["retryable"] is True
    assert result["retry_after_seconds"] == 90.0
    assert datetime.fromisoformat(result["next_allowed_time"])
    assert result["status_code"] == 429


# --------------------------------------------------------------------------- #
# Other transport failures, each named
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "raised, code",
    [
        (requests.exceptions.ReadTimeout("Read timed out."), "timeout"),
        (requests.exceptions.ConnectTimeout("connect timed out"), "timeout"),
        (requests.exceptions.ConnectionError("gencc down"), "connection_error"),
    ],
)
def test_transport_failures_are_named_and_retryable(monkeypatch, raised, code):
    serve(monkeypatch, raised)

    with pytest.raises(GenCCExportError) as error:
        _load_gencc_export()

    assert error.value.error_code == code
    assert error.value.retryable is True
    assert str(raised) in str(error.value)


def test_a_read_that_stalls_part_way_is_a_timeout(monkeypatch):
    """``requests`` reports a mid-body read timeout as a ConnectionError."""
    stalled = requests.exceptions.ConnectionError(
        requests.exceptions.ReadTimeout("Read timed out. (read timeout=30)")
    )
    serve(monkeypatch, Body([export_text().encode("utf-8")[:50], stalled]))

    with pytest.raises(GenCCExportError) as error:
        _load_gencc_export()

    assert error.value.error_code == "timeout"


def test_a_body_that_is_cut_off_is_a_connection_error(monkeypatch):
    cut = requests.exceptions.ChunkedEncodingError("connection broken")
    serve(monkeypatch, Body([export_text().encode("utf-8")[:50], cut]))

    with pytest.raises(GenCCExportError) as error:
        _load_gencc_export()

    assert error.value.error_code == "connection_error"
    assert _gencc_cache["data"] is None


@pytest.mark.parametrize(
    "status, code, retryable",
    [
        (503, "upstream_unavailable", True),
        (404, "http_error", False),
        (403, "http_error", False),
    ],
)
def test_http_statuses_are_classified(monkeypatch, status, code, retryable):
    serve(monkeypatch, Body([b"nope"], status=status))

    with pytest.raises(GenCCExportError) as error:
        _load_gencc_export()

    assert error.value.error_code == code
    assert error.value.retryable is retryable
    assert error.value.status_code == status


def test_an_outage_with_retry_after_carries_it(monkeypatch):
    serve(
        monkeypatch,
        Body([b"unavailable"], status=503, headers={"Retry-After": "75"}),
    )

    with pytest.raises(GenCCExportError) as error:
        _load_gencc_export()

    assert error.value.error_code == "upstream_unavailable"
    assert error.value.retry_after_seconds == 75.0


def test_a_service_outage_still_reports_the_same_error_text(monkeypatch):
    """Control: the message the GenCC operations always showed is unchanged."""
    serve(monkeypatch, requests.exceptions.HTTPError("503 Service Unavailable"))

    result = GenCCTool(GENE_CONFIG).run({"gene_symbol": "TCF12"})

    assert result == {
        "status": "error",
        "error": "Failed to download GenCC data: 503 Service Unavailable",
        "error_code": "http_error",
        "retryable": False,
    }


# --------------------------------------------------------------------------- #
# A bad export is an error, never an empty success, and never cached
# --------------------------------------------------------------------------- #
BAD_EXPORTS = {
    "empty": "",
    "blank": "  \n\n",
    "html page": "<!doctype html><html><body>Maintenance</body></html>",
    "json error": '{"detail": "export is being rebuilt"}',
    "header only": "\t".join(COLUMNS) + "\n",
    "other columns": "a\tb\tc\n1\t2\t3\n",
    "truncated last row": export_text() + "GENCC_1\tHGNC:1\tTCF12",
}


@pytest.mark.parametrize("label", sorted(BAD_EXPORTS))
def test_a_bad_export_is_an_error_not_an_empty_success(monkeypatch, label):
    serve(monkeypatch, ok_body(BAD_EXPORTS[label]))

    with pytest.raises(GenCCExportError) as error:
        _load_gencc_export()

    assert error.value.error_code == "invalid_response"
    assert error.value.retryable is True


def test_a_bad_export_is_never_cached_or_published(monkeypatch, tmp_path):
    serve(monkeypatch, ok_body("<html>Maintenance</html>"))

    for _ in range(2):
        with pytest.raises(GenCCExportError):
            _load_gencc_export()

    assert _gencc_cache["data"] is None
    assert not cache_dir(tmp_path).exists()


def test_gencc_search_does_not_call_a_bad_export_zero_submissions(monkeypatch):
    serve(monkeypatch, ok_body("<html>Maintenance</html>"))

    result = GenCCTool(GENE_CONFIG).run({"gene_symbol": "TCF12"})

    assert result["status"] == "error"
    assert result["error_code"] == "invalid_response"
    assert "zero" not in result["error"]


def test_an_undecodable_body_is_an_invalid_response(monkeypatch):
    serve(monkeypatch, Body([b"\xff\xfe\x00\x01\x80\x81"]))

    with pytest.raises(GenCCExportError) as error:
        _load_gencc_export()

    assert error.value.error_code == "invalid_response"


def test_a_byte_order_mark_does_not_hide_the_first_column(monkeypatch):
    serve(monkeypatch, ok_body("\ufeff" + export_text()))

    loaded = _load_gencc_export()

    assert loaded["records"][0]["uuid"] == "GENCC_900000-TCF12-0"


# --------------------------------------------------------------------------- #
# The download itself is bounded in total
# --------------------------------------------------------------------------- #
def test_a_trickling_body_is_abandoned_at_the_total_cap(monkeypatch):
    body = Body(trickle())
    serve(monkeypatch, body)
    started = time.monotonic()

    with pytest.raises(GenCCExportError) as error:
        _load_gencc_export(hard_timeout=0.2)

    assert error.value.error_code == "deadline_exceeded"
    assert error.value.retryable is True
    assert time.monotonic() - started < 1.5
    assert body.closed  # the connection is released, not left trickling


def test_the_total_cap_is_the_gencc_tool_timeout(monkeypatch):
    """``timeout`` in the tool config bounds the whole download, not nothing."""
    body = Body(trickle())
    serve(monkeypatch, body)
    started = time.monotonic()

    result = GenCCTool(dict(GENE_CONFIG, timeout=0.2)).run({"gene_symbol": "TCF12"})

    assert result["status"] == "error"
    assert result["error_code"] == "deadline_exceeded"
    assert result["retryable"] is True
    assert time.monotonic() - started < 1.5
    assert body.closed


def test_an_oversized_export_is_refused(monkeypatch):
    monkeypatch.setattr(gencc_tool, "GENCC_MAX_EXPORT_BYTES", 1000)
    body = ok_body(export_text(rows=200))
    serve(monkeypatch, body)

    with pytest.raises(GenCCExportError) as error:
        _load_gencc_export()

    assert error.value.error_code == "invalid_response"
    assert body.closed


def test_a_read_that_fits_the_cap_completes_normally(monkeypatch):
    whole = export_text().encode("utf-8")
    body = Body([whole[:100], whole[100:]])
    serve(monkeypatch, body)

    loaded = _load_gencc_export(hard_timeout=5)

    assert len(loaded["records"]) == 3
    assert body.reads == 2
    assert body.closed


# --------------------------------------------------------------------------- #
# The shared cache: only a validated export, written atomically, with a TTL
# --------------------------------------------------------------------------- #
def test_a_fresh_export_is_published_once_and_read_by_a_cold_process(
    monkeypatch, tmp_path
):
    text = export_text()
    calls = serve(monkeypatch, Body([text.encode("utf-8")]))

    first = _load_gencc_export()
    reset_process_cache()  # another process: nothing remembered in memory
    second = _load_gencc_export()
    third = _load_gencc_export()  # this process has now read it once

    assert len(calls) == 1
    assert (first["cached"], first["cache"]) == (False, None)
    assert (second["cached"], second["cache"]) == (True, "shared")
    assert (third["cached"], third["cache"]) == (True, "process")
    # The receipt names the bytes and the moment of the original download.
    assert second["provenance"]["sha256"] == hashlib.sha256(text.encode()).hexdigest()
    assert second["provenance"]["retrieved_at"] == first["provenance"]["retrieved_at"]
    assert second["provenance"]["row_count"] == 3
    assert second["records"] == first["records"]
    # Exactly one file, nothing left over from the write.
    assert [item.name for item in cache_dir(tmp_path).iterdir()] == [GENCC_CACHE_FILE]


def test_an_expired_entry_is_not_reused(monkeypatch, tmp_path):
    calls = serve(monkeypatch, ok_body())
    _load_gencc_export()
    reset_process_cache()
    entry = json.loads(cache_file(tmp_path).read_text())
    entry["fetched_at_epoch"] -= 2 * entry["ttl_seconds"]  # two TTLs old
    cache_file(tmp_path).write_text(json.dumps(entry))

    again = _load_gencc_export()

    assert len(calls) == 2
    assert again["cached"] is False
    assert again["cache"] is None


def damaged_variants(tmp_path):
    """The same good entry, each damaged in one way a real file can be."""
    entry = json.loads(cache_file(tmp_path).read_text())

    def rewrite(**changes):
        return json.dumps(dict(entry, **changes))

    html = b"<html>Maintenance</html>"
    return {
        "not json": "{not json",
        "truncated json": json.dumps(entry)[: len(json.dumps(entry)) // 2],
        "not an object": "[1, 2, 3]",
        "other schema": rewrite(schema="something_else_v9"),
        "foreign url": rewrite(url="https://fixtures.invalid/gencc.tsv"),
        "content does not hash": rewrite(
            content_base64=base64.b64encode(b"tampered").decode()
        ),
        # Bytes that are a valid export in their own right: only the digest
        # can tell they are not the bytes this entry says it holds.
        "content swapped for another export": rewrite(
            content_base64=base64.b64encode(
                export_text(gene="IMPOSTOR").encode()
            ).decode()
        ),
        "content not base64": rewrite(content_base64="!!!not base64!!!"),
        "content not an export": rewrite(
            sha256=hashlib.sha256(html).hexdigest(),
            content_base64=base64.b64encode(html).decode(),
        ),
        "ttl absurd": rewrite(ttl_seconds=10**9),
        "ttl not a number": rewrite(ttl_seconds="an hour"),
        "fetched in the future": rewrite(fetched_at_epoch=time.time() + 10**6),
        "no sha256": rewrite(sha256=None),
    }


def test_a_damaged_entry_is_a_miss_never_an_error(monkeypatch, tmp_path):
    calls = serve(monkeypatch, ok_body())
    _load_gencc_export()
    variants = damaged_variants(tmp_path)

    for label, damaged in variants.items():
        reset_process_cache()
        cache_file(tmp_path).write_text(damaged)

        loaded = _load_gencc_export()  # never raises over a damaged file

        assert loaded["cached"] is False, label
        assert loaded["cache"] is None, label
        assert len(loaded["records"]) == 3, label
    assert len(calls) == 1 + len(variants)


def test_a_missing_or_unreadable_entry_is_a_miss(monkeypatch, tmp_path):
    calls = serve(monkeypatch, ok_body())
    assert gencc_tool._read_shared_cache() is None  # no file yet
    cache_dir(tmp_path).mkdir()
    cache_file(tmp_path).write_bytes(b"\x00" * 64)
    assert gencc_tool._read_shared_cache() is None  # present, but not an entry

    loaded = _load_gencc_export()

    assert loaded["cached"] is False
    assert len(calls) == 1  # one download, not one per failed read of the file


def test_the_write_goes_through_a_private_temporary_file_and_a_rename(
    monkeypatch, tmp_path
):
    serve(monkeypatch, ok_body())
    opened, renamed = [], []
    real_open, real_replace = os.open, os.replace
    target = cache_file(tmp_path)
    writing = os.O_WRONLY | os.O_RDWR

    def spying_open(path, flags, *args, **kwargs):
        opened.append((os.fspath(path), flags))
        return real_open(path, flags, *args, **kwargs)

    def spying_replace(src, dst, **kwargs):
        renamed.append((os.fspath(src), os.fspath(dst)))
        return real_replace(src, dst, **kwargs)

    monkeypatch.setattr(os, "open", spying_open)
    monkeypatch.setattr(os, "replace", spying_replace)

    _load_gencc_export()

    writes = [(path, flags) for path, flags in opened if flags & writing]
    assert len(writes) == 1
    ((temporary, flags),) = writes
    assert temporary != str(target)  # the entry itself is never written in place
    assert os.path.dirname(temporary) == str(
        target.parent
    )  # same volume: rename is atomic
    assert (
        flags & os.O_CREAT and flags & os.O_EXCL
    )  # the temporary file is this call's own
    assert renamed == [(temporary, str(target))]
    assert target.is_file()
    assert [item.name for item in target.parent.iterdir()] == [GENCC_CACHE_FILE]


def test_a_reader_never_sees_a_half_written_entry(monkeypatch, tmp_path):
    payload_a = gencc_tool._cache_entry(
        b"A" * 400_000, {"etag": '"a"'}, 1_800_000_000.0
    )
    payload_b = gencc_tool._cache_entry(
        b"B" * 300_000, {"etag": '"b"'}, 1_800_000_000.0
    )
    gencc_tool._publish(payload_a)
    size_a = cache_file(tmp_path).stat().st_size
    gencc_tool._publish(payload_b)
    size_b = cache_file(tmp_path).stat().st_size
    assert size_a != size_b

    stop = threading.Event()
    sizes = []

    def reader():
        while not stop.is_set():
            try:
                sizes.append(cache_file(tmp_path).stat().st_size)
            except FileNotFoundError:
                sizes.append("missing")

    observe = threading.Thread(target=reader, daemon=True)
    observe.start()
    try:
        for index in range(40):
            gencc_tool._publish(payload_a if index % 2 else payload_b)
    finally:
        stop.set()
        observe.join(5)

    assert len(sizes) > 20  # the reader was really looking
    assert "missing" not in sizes  # a rename replaces; it never unlinks first
    assert set(sizes) == {size_a, size_b}  # never a shorter, half-written file


def test_a_read_only_cache_directory_never_fails_the_read(monkeypatch, tmp_path):
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root writes through directory permissions")
    serve(monkeypatch, ok_body())
    cache_dir(tmp_path).mkdir()
    cache_dir(tmp_path).chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        loaded = _load_gencc_export()
    finally:
        cache_dir(tmp_path).chmod(stat.S_IRWXU)

    assert len(loaded["records"]) == 3
    assert loaded["cached"] is False
    assert "[Errno 13]" in loaded["cache_error"]


def test_a_refused_rename_is_reported_not_raised(monkeypatch, tmp_path):
    serve(monkeypatch, ok_body())

    def refused(*_args, **_kwargs):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "replace", refused)

    loaded = _load_gencc_export()

    assert len(loaded["records"]) == 3
    assert "Operation not permitted" in loaded["cache_error"]
    # The entry was never written in place, and the temporary file is gone.
    assert [item.name for item in cache_dir(tmp_path).iterdir()] == []


def test_a_failed_write_leaves_the_previous_entry_in_place(monkeypatch, tmp_path):
    """A write that fails part-way never costs the entry that was already there."""
    calls = serve(
        monkeypatch, ok_body(export_text(gene="AAA")), ok_body(export_text(gene="BBB"))
    )
    _load_gencc_export()
    # Age the stored entry so the next cold process must download again.
    entry = json.loads(cache_file(tmp_path).read_text())
    entry["fetched_at_epoch"] -= 2 * entry["ttl_seconds"]
    cache_file(tmp_path).write_text(json.dumps(entry))
    previous = cache_file(tmp_path).read_bytes()

    def refused(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", refused)
    reset_process_cache()

    loaded = _load_gencc_export()

    assert len(calls) == 2
    assert loaded["records"][0]["gene_symbol"] == "BBB"
    assert "No space left" in loaded["cache_error"]
    assert cache_file(tmp_path).read_bytes() == previous  # untouched, not truncated
    assert [item.name for item in cache_dir(tmp_path).iterdir()] == [GENCC_CACHE_FILE]


def test_the_shared_cache_can_be_switched_off(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_GENCC_CACHE_DIR", "off")
    calls = serve(monkeypatch, ok_body())

    _load_gencc_export()
    reset_process_cache()
    loaded = _load_gencc_export()

    assert len(calls) == 2
    assert loaded["cache"] is None and "cache_error" not in loaded
    assert not cache_dir(tmp_path).exists()


def test_a_response_with_no_transport_serves_its_call_and_no_other(
    monkeypatch, tmp_path
):
    """A hand-built response is a stand-in: used here, never offered onwards.

    An offline replay answers the real GenCC URL with a synthetic export. Its
    response is constructed by hand and has no transport layer. Whatever
    directory the environment names, those rows must stay inside the process
    that asked for them.
    """
    stand_in = Body([export_text().encode("utf-8")], from_transport=False)
    assert stand_in.raw is None  # as a hand-built requests.Response has none
    serve(monkeypatch, stand_in)

    first = _load_gencc_export()
    second = _load_gencc_export()  # the same process may use it again

    assert len(first["records"]) == 3
    assert first["cache"] is None and "cache_error" not in first
    assert "transport" in first["cache_note"]
    assert (second["cache"], "cache_note" in second) == ("process", False)
    assert not cache_dir(tmp_path).exists()


def test_the_shared_cache_guard_does_not_depend_on_the_directory_named(
    monkeypatch, tmp_path
):
    """The same stand-in wherever the environment would put the shared cache.

    The third arrangement is an offline replay's server exactly: no testing
    flag, no directory named, so the cache lives under the home directory.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(gencc_tool.Path, "home", classmethod(lambda cls: home))
    for name in ("TOOLUNIVERSE_CACHE_DIR", "XDG_CACHE_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("TOOLUNIVERSE_GENCC_CACHE_DIR")
    monkeypatch.delenv("TOOLUNIVERSE_TESTING")
    places = {
        "explicit directory": (
            tmp_path / "explicit",
            lambda: monkeypatch.setenv(
                "TOOLUNIVERSE_GENCC_CACHE_DIR", str(tmp_path / "explicit")
            ),
        ),
        "cache root": (
            tmp_path / "root" / "gencc",
            lambda: monkeypatch.setenv(
                "TOOLUNIVERSE_CACHE_DIR", str(tmp_path / "root")
            ),
        ),
        "home directory, no testing flag": (
            home / ".tooluniverse" / "gencc",
            lambda: None,
        ),
    }
    for label, (location, arrange) in places.items():
        arrange()
        # The cache is switched on, and it is that arrangement's location.
        assert gencc_tool._cache_location()[0] == location, label
        reset_process_cache()
        serve(monkeypatch, Body([export_text().encode("utf-8")], from_transport=False))

        loaded = _load_gencc_export()

        assert len(loaded["records"]) == 3, label
        assert not location.exists(), label
        monkeypatch.delenv("TOOLUNIVERSE_GENCC_CACHE_DIR", raising=False)
        monkeypatch.delenv("TOOLUNIVERSE_CACHE_DIR", raising=False)


def test_only_a_response_from_the_transport_is_published(monkeypatch, tmp_path):
    """The rule is about where the bytes came from, not about the body itself."""
    stand_in = Body([export_text().encode("utf-8")], from_transport=False)
    downloaded = Body([export_text().encode("utf-8")])
    assert downloaded.raw is not None and stand_in.raw is None
    serve(monkeypatch, downloaded)

    loaded = _load_gencc_export()

    assert loaded["cache"] is None
    assert "cache_note" not in loaded and "cache_error" not in loaded
    assert cache_file(tmp_path).is_file()


def test_a_test_process_never_writes_to_the_default_location(monkeypatch, tmp_path):
    """No explicit directory and a testing flag: the real home stays untouched."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.delenv("TOOLUNIVERSE_GENCC_CACHE_DIR")
    monkeypatch.setenv("TOOLUNIVERSE_TESTING", "1")
    monkeypatch.setattr(gencc_tool.Path, "home", classmethod(lambda cls: home))
    serve(monkeypatch, ok_body())

    loaded = _load_gencc_export()

    assert len(loaded["records"]) == 3
    assert list(home.iterdir()) == []
    assert gencc_tool._cache_location() == (None, "TOOLUNIVERSE_TESTING")


def test_an_explicit_directory_is_honoured_even_in_a_test_process(
    monkeypatch, tmp_path
):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.delenv("TOOLUNIVERSE_GENCC_CACHE_DIR")
    monkeypatch.setenv("TOOLUNIVERSE_TESTING", "1")
    explicit = tmp_path / "elsewhere"
    monkeypatch.setenv("TOOLUNIVERSE_GENCC_CACHE_DIR", str(explicit))
    serve(monkeypatch, ok_body())

    _load_gencc_export()

    assert [item.name for item in explicit.iterdir()] == [GENCC_CACHE_FILE]


def test_the_shared_cache_directory_follows_the_runtime_precedence(
    monkeypatch, tmp_path
):
    def location():
        return gencc_tool._cache_location()

    monkeypatch.setenv("TOOLUNIVERSE_GENCC_CACHE_DIR", str(tmp_path / "explicit"))
    assert location() == (tmp_path / "explicit", "TOOLUNIVERSE_GENCC_CACHE_DIR")

    monkeypatch.delenv("TOOLUNIVERSE_GENCC_CACHE_DIR")
    monkeypatch.setenv("TOOLUNIVERSE_CACHE_DIR", str(tmp_path / "root"))
    # An explicitly named cache root is honoured in a test process too: it is
    # the scratch directory a test is told to use.
    assert location() == (tmp_path / "root" / "gencc", "TOOLUNIVERSE_CACHE_DIR")

    monkeypatch.delenv("TOOLUNIVERSE_CACHE_DIR")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert location() == (None, "TOOLUNIVERSE_TESTING")  # implicit: withheld here
    monkeypatch.delenv("TOOLUNIVERSE_TESTING")
    assert location() == (tmp_path / "xdg" / "tooluniverse" / "gencc", "XDG_CACHE_HOME")

    monkeypatch.delenv("XDG_CACHE_HOME")
    home = tmp_path / "home2"
    monkeypatch.setattr(gencc_tool.Path, "home", classmethod(lambda cls: home))
    assert location() == (home / ".tooluniverse" / "gencc", "default")


# --------------------------------------------------------------------------- #
# Concurrent callers share one download
# --------------------------------------------------------------------------- #
def test_concurrent_callers_share_one_download(monkeypatch):
    release = threading.Event()
    text = export_text()

    def slow_chunk():
        assert release.wait(5)
        return text.encode("utf-8")

    calls = serve(monkeypatch, Body([slow_chunk]))
    results, errors = [], []

    def call():
        try:
            results.append(_load_gencc_export())
        except Exception as exc:  # noqa: BLE001 - recorded and asserted below
            errors.append(exc)

    owner = threading.Thread(target=call, daemon=True)
    owner.start()
    time.sleep(0.05)  # the owner is inside its download now
    waiter = threading.Thread(target=call, daemon=True)
    waiter.start()
    time.sleep(0.05)
    release.set()
    owner.join(5)
    waiter.join(5)

    assert errors == []
    assert len(calls) == 1
    assert len(results) == 2
    assert results[0]["records"] == results[1]["records"]
    assert sorted(item["cached"] for item in results) == [False, True]


def test_a_failed_download_is_shared_but_never_cached(monkeypatch):
    """Callers waiting on a download that fails all see it fail; none cache it."""
    release = threading.Event()

    def refusal():
        assert release.wait(5)
        raise requests.exceptions.ConnectionError("gencc down")

    calls = serve(monkeypatch, Body([refusal]))
    errors = []

    def call():
        try:
            _load_gencc_export()
        except GenCCExportError as exc:
            errors.append(exc)

    threads = [threading.Thread(target=call, daemon=True) for _ in range(3)]
    for thread in threads:
        thread.start()
        time.sleep(0.02)
    release.set()
    for thread in threads:
        thread.join(5)

    assert len(calls) == 1
    assert len(errors) == 3
    assert {error.error_code for error in errors} == {"connection_error"}
    assert _gencc_cache["data"] is None
