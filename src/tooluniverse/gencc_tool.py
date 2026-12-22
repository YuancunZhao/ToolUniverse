"""
GenCC (Gene Curation Coalition) tool for ToolUniverse.

GenCC aggregates gene-disease validity classifications from multiple expert
curators (ClinGen, Ambry Genetics, Genomics England PanelApp, OMIM, Orphanet,
etc.). It provides standardized gene-disease validity evidence levels:
Definitive, Strong, Moderate, Limited, Disputed, Refuted, Animal Model Only,
and No Known Disease Relationship.

Since GenCC has no REST API, this tool downloads and parses the TSV bulk
export from https://search.thegencc.org/download/action/submissions-export-tsv

API Documentation:
- GenCC website: https://thegencc.org
- Data downloads: https://search.thegencc.org/download

How a read is kept honest and bounded
-------------------------------------
* One download is bounded **in total** by ``hard_timeout``. A per-read timeout
  alone does not bound a download: a server that keeps trickling bytes resets
  it on every chunk.
* Only an export that parses and validates is used or cached. An empty body,
  an HTML page served with 200, or a download cut short is an error, never a
  "successful" answer with no submissions.
* Every failure is named (:class:`GenCCExportError`): a 429 is ``rate_limited``
  and says when to come back (``Retry-After``, or a floor when none is given),
  a timeout is ``timeout``, a bad body is ``invalid_response``.
* A validated export is kept twice: in the process (one hour), and in a file
  that other processes — the MCP server, a ``tu run`` — read instead of each
  downloading the export again. Only bytes that arrived through the HTTP
  transport are offered to that file: a response constructed by hand (a test
  double, an offline replay) serves its own call and nothing else. The file
  is written through a private temporary file and a rename, so a reader never
  sees a half-written export, and it is validated again on every read. A cache
  that cannot be written is reported on the read it could not serve, and never
  fails it.
"""

import base64
import binascii
import csv
import hashlib
import io
import json
import os
import re
import socket
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
import urllib3.response

from .base_tool import BaseTool
from .lookup_reliability import parse_retry_after
from .tool_registry import register_tool

GENCC_TSV_URL = "https://search.thegencc.org/download/action/submissions-export-tsv"

# Columns the search operations and the ACMG scene preflight read. A body whose
# header lacks any of them is not a submissions export.
GENCC_REQUIRED_COLUMNS = ("gene_symbol", "disease_curie", "classification_title")

# One download's bounds: to connect, to wait for any one read, and in total.
GENCC_CONNECT_TIMEOUT = 10.0
GENCC_READ_TIMEOUT = 30.0
GENCC_DOWNLOAD_TIMEOUT = 120.0
GENCC_CHUNK_BYTES = 64 * 1024
GENCC_MAX_EXPORT_BYTES = 128 * 1024 * 1024  # the export is a few MB; this is a guard

# A 429 says when to come back when it carries Retry-After. Without it, or with
# a shorter one, a caller is told to wait at least this long: the evidence
# chain's standing floor for a rate-limited provider.
GENCC_MIN_RETRY_AFTER_SECONDS = 30.0

# The shared, on-disk copy of the export. One directory per installation or
# user, chosen like the CSpec runtime directory; see :func:`_cache_location`.
GENCC_CACHE_ENV = "TOOLUNIVERSE_GENCC_CACHE_DIR"
GENCC_CACHE_SCHEMA = "tooluniverse_gencc_export_cache_v1"
GENCC_CACHE_FILE = "gencc_submissions_export.json"
GENCC_CACHE_MAX_TTL_SECONDS = 24 * 3600.0
GENCC_CACHE_DIRNAME = "gencc"
# A timestamp this far into the future is a clock that moved, not a fresh read.
_CACHE_CLOCK_SKEW_SECONDS = 300.0
# Said on a read whose bytes were not, and could not be, offered to others.
_STAND_IN_NOTE = (
    "not offered to the shared cache: the response did not come from the HTTP "
    "transport, so it is not evidence of a download"
)

_GENCC_USER_AGENT = "ToolUniverse/GenCC"
_SHA256 = re.compile(r"[0-9a-f]{64}")
_CACHE_OFF = frozenset({"0", "off", "no", "false", "none"})
# ``requests`` reports ISO-8859-1 for a text body that names no charset, which
# would garble a UTF-8 export without raising.
_LATIN_1 = frozenset({"iso-8859-1", "latin-1", "latin1"})

# Cache for GenCC data (module-level). `provenance` records how the export a
# caller reads was identified (etag, last-modified, sha256); it is written with
# the rows and never changes what the search operations return. `timestamp` is
# when those bytes were fetched (wall clock, epoch seconds).
_gencc_cache = {
    "data": None,
    "provenance": None,
    "timestamp": 0,
    "ttl": 3600,  # 1 hour cache
}

# Guards `_gencc_cache` and `_gencc_inflight`. While one caller downloads the
# export, other callers of the same process wait for its outcome instead of
# each starting a download of their own.
_gencc_condition = threading.Condition()
_gencc_inflight: Dict[str, "_InflightDownload"] = {}

# Classification hierarchy from most to least confident
CLASSIFICATION_ORDER = {
    "Definitive": 1,
    "Strong": 2,
    "Moderate": 3,
    "Limited": 4,
    "Animal Model Only": 5,
    "Disputed": 6,
    "Refuted": 7,
    "No Known Disease Relationship": 8,
}

RATE_LIMITED = "rate_limited"
UPSTREAM_UNAVAILABLE = "upstream_unavailable"
HTTP_ERROR = "http_error"
TIMEOUT = "timeout"
CONNECTION_ERROR = "connection_error"
REQUEST_ERROR = "request_error"
DEADLINE_EXCEEDED = "deadline_exceeded"
INVALID_RESPONSE = "invalid_response"

# A failed request may simply be sent again later for these; the others name a
# request that will fail the same way.
_RETRYABLE = frozenset(
    {
        RATE_LIMITED,
        UPSTREAM_UNAVAILABLE,
        TIMEOUT,
        CONNECTION_ERROR,
        DEADLINE_EXCEEDED,
        INVALID_RESPONSE,
    }
)


class GenCCExportError(requests.exceptions.RequestException):
    """The export could not be read: how it failed, and whether to try again.

    ``error_code`` is one of ``rate_limited``, ``upstream_unavailable``,
    ``http_error``, ``timeout``, ``connection_error``, ``request_error``,
    ``deadline_exceeded``, ``invalid_response``. ``retryable`` says whether the
    same request can succeed later; ``retry_after_seconds`` and
    ``next_allowed_time`` say when. It derives from ``RequestException`` so a
    caller that already catches request failures keeps catching this one.
    """

    def __init__(
        self,
        message: str,
        *,
        error_code: str,
        retryable: bool,
        retry_after_seconds: Optional[float] = None,
        retry_after_format: Optional[str] = None,
        next_allowed_time: Optional[str] = None,
        status_code: Optional[int] = None,
        elapsed_seconds: Optional[float] = None,
    ):
        super().__init__(message)
        self.error_code = error_code
        self.retryable = bool(retryable)
        self.retry_after_seconds = retry_after_seconds
        self.retry_after_format = retry_after_format
        self.next_allowed_time = next_allowed_time
        self.status_code = status_code
        self.elapsed_seconds = elapsed_seconds

    def diagnostics(self) -> Dict[str, Any]:
        """The fields a failure report adds beside its message."""
        report: Dict[str, Any] = {
            "error_code": self.error_code,
            "retryable": self.retryable,
        }
        for key in ("retry_after_seconds", "next_allowed_time", "status_code"):
            value = getattr(self, key)
            if value is not None:
                report[key] = value
        return report


class _InflightDownload:
    __slots__ = ("done", "result", "error")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: Optional[Dict[str, Any]] = None
        self.error: Optional[BaseException] = None


# --------------------------------------------------------------------------- #
# Row matching (unchanged)
# --------------------------------------------------------------------------- #
def _disease_matches(record: Dict[str, str], query_lower: str) -> bool:
    """Match a GenCC record by disease name or curie, with word-tokenized fallback.

    Exact substring match first. If that fails, falls back to requiring all
    query words to appear in the disease title (handles hyphens in GenCC names,
    e.g. 'breast cancer' matches 'breast-ovarian cancer, familial...').
    """
    title = record.get("disease_title", "").lower()
    curie = record.get("disease_curie", "").lower()
    orig = record.get("disease_original_curie", "").lower()
    if query_lower in title or query_lower in curie or query_lower in orig:
        return True
    # Word-tokenized fallback: all words in the query must appear in title
    words = query_lower.split()
    return len(words) > 1 and all(w in title for w in words)


def _gene_matches(record: Dict[str, str], gene_symbol: str) -> bool:
    """Match a GenCC record by gene symbol, checking both current and submitted HGNC symbol.

    Needed because HGNC renames genes (e.g. GBA → GBA1); submissions may use the old name.
    """
    return (
        record.get("gene_symbol", "").upper() == gene_symbol
        or record.get("submitted_as_hgnc_symbol", "").upper() == gene_symbol
    )


# --------------------------------------------------------------------------- #
# Provenance, validation and decoding
# --------------------------------------------------------------------------- #
def _gencc_provenance(
    response: Any,
    records: List[Dict[str, str]],
    *,
    content: Optional[bytes] = None,
    fetched_at: Optional[float] = None,
) -> dict[str, Any]:
    """How the export a caller read was identified.

    GenCC publishes no version label, so the receipt names the response headers
    that do change when the file does (ETag, Last-Modified), the SHA-256 of the
    bytes and the row count. Every field is optional: a response without headers
    (a test double, a stripped proxy) yields None rather than failing the read.
    ``retrieved_at`` is when the bytes were fetched, never when they were read
    back from a cache.
    """
    headers = getattr(response, "headers", None) or {}
    body = getattr(response, "content", None) if content is None else content
    fetched = time.time() if fetched_at is None else fetched_at
    return {
        "source": "GenCC (Gene Curation Coalition)",
        "url": GENCC_TSV_URL,
        "resolved_url": getattr(response, "url", None),
        "etag": headers.get("ETag"),
        "last_modified": headers.get("Last-Modified"),
        "retrieved_at": datetime.fromtimestamp(fetched, timezone.utc).isoformat(
            timespec="seconds"
        ),
        "sha256": (
            hashlib.sha256(body).hexdigest()
            if isinstance(body, (bytes, bytearray))
            else None
        ),
        "row_count": len(records),
    }


def _invalid(message: str, started: Optional[float] = None) -> GenCCExportError:
    return GenCCExportError(
        message,
        error_code=INVALID_RESPONSE,
        retryable=True,
        elapsed_seconds=_elapsed(started),
    )


def _elapsed(started: Optional[float]) -> Optional[float]:
    return None if started is None else round(max(0.0, time.monotonic() - started), 3)


def _decode(content: bytes, declared: Any) -> Tuple[str, str]:
    """``(text, encoding)``: the export as text, and the charset that read it.

    UTF-8 unless the response names another charset. A byte-order mark is
    dropped so it does not become part of the first column name. Bytes that
    are text in no recognized encoding are an invalid response.
    """
    declared = declared.strip() if isinstance(declared, str) else ""
    order: List[str] = []
    if declared and declared.lower() not in _LATIN_1:
        order.append(declared)
    order += ["utf-8-sig", "utf-8"]
    if declared:
        order.append(declared)
    for name in dict.fromkeys(order):
        try:
            return content.decode(name).lstrip("\ufeff"), name
        except (UnicodeDecodeError, LookupError):
            continue
    raise GenCCExportError(
        "the export is not text in a recognized encoding",
        error_code=INVALID_RESPONSE,
        retryable=True,
    )


def _parse_export(text: str, started: Optional[float] = None) -> List[Dict[str, str]]:
    """The export's rows, or :class:`GenCCExportError` when the body is not one.

    Three checks, each about a way a real download goes wrong: the header must
    carry the columns the export is read through (an HTML page or a JSON error
    served with 200 does not), there must be at least one row (an empty body or
    a bare header does not), and the last row must be complete (a download cut
    short ends mid-row).
    """
    reader = csv.DictReader(io.StringIO(text), delimiter="\t")
    columns = reader.fieldnames or []
    missing = [name for name in GENCC_REQUIRED_COLUMNS if name not in columns]
    if not columns or missing:
        raise _invalid(
            "the body is not a GenCC submissions export (missing column(s): "
            + ("none: there is no header row" if not columns else ", ".join(missing))
            + ")",
            started,
        )
    records = list(reader)
    if not records:
        raise _invalid("the export has no submission rows", started)
    last = records[-1]
    if None in last or any(value is None for value in last.values()):
        raise _invalid(
            "the export's last row is incomplete: the download was cut short",
            started,
        )
    return records


# --------------------------------------------------------------------------- #
# Naming failures
# --------------------------------------------------------------------------- #
def _header(response: Any, name: str) -> Any:
    try:
        headers = getattr(response, "headers", None) or {}
        value = headers.get(name)
        if value is not None:
            return value
        for key, item in headers.items():
            if str(key).lower() == name.lower():
                return item
    except Exception:  # noqa: BLE001 - never raise from an error path
        return None
    return None


def _is_timeout(error: BaseException) -> bool:
    """Whether a transport failure is a read or connect that took too long.

    ``requests`` reports a read that times out part-way through a body as a
    ``ConnectionError`` wrapping the timeout, so the cause is looked at too.
    """
    timeouts = (requests.exceptions.Timeout, socket.timeout, TimeoutError)
    seen: set = set()
    node: Optional[BaseException] = error
    while node is not None and id(node) not in seen:
        seen.add(id(node))
        if isinstance(node, timeouts) or type(node).__name__ in (
            "ReadTimeoutError",
            "ConnectTimeoutError",
        ):
            return True
        for argument in node.args:
            if isinstance(argument, BaseException) and _is_timeout(argument):
                return True
        node = node.__cause__ or node.__context__
    return False


def _transport_failure(error: BaseException, started: float) -> GenCCExportError:
    if isinstance(error, requests.exceptions.Timeout) or _is_timeout(error):
        code = TIMEOUT
    elif isinstance(
        error,
        (requests.exceptions.ConnectionError, requests.exceptions.ChunkedEncodingError),
    ):
        # A connection that dropped, before the request or part-way through the body.
        code = CONNECTION_ERROR
    elif isinstance(error, requests.exceptions.HTTPError):
        code = HTTP_ERROR
    else:
        code = REQUEST_ERROR
    response = getattr(error, "response", None)
    status = getattr(response, "status_code", None)
    return GenCCExportError(
        str(error),
        error_code=code,
        retryable=code in _RETRYABLE,
        status_code=status if isinstance(status, int) else None,
        elapsed_seconds=_elapsed(started),
    )


def _status_code_name(status: int) -> str:
    if status == 429:
        return RATE_LIMITED
    if status >= 500 or status in (408, 425):
        return UPSTREAM_UNAVAILABLE
    return HTTP_ERROR


def _retry_window(response: Any) -> Tuple[float, Optional[str], str]:
    """``(seconds, format, not-before)`` to advise after a retryable status.

    ``Retry-After`` is honoured as a floor that can lengthen the wait but never
    shorten it below :data:`GENCC_MIN_RETRY_AFTER_SECONDS`.
    """
    seconds, kind = parse_retry_after(_header(response, "Retry-After"))
    seconds = (
        GENCC_MIN_RETRY_AFTER_SECONDS
        if seconds is None
        else max(seconds, GENCC_MIN_RETRY_AFTER_SECONDS)
    )
    not_before = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(
        timespec="seconds"
    )
    return seconds, kind, not_before


def _http_failure(
    response: Any, status: Optional[int], message: str, started: float
) -> GenCCExportError:
    status = status if isinstance(status, int) else None
    code = _status_code_name(status) if status is not None else HTTP_ERROR
    seconds = kind = not_before = None
    if code in _RETRYABLE:
        seconds, kind, not_before = _retry_window(response)
    return GenCCExportError(
        message,
        error_code=code,
        retryable=code in _RETRYABLE,
        retry_after_seconds=seconds,
        retry_after_format=kind,
        next_allowed_time=not_before,
        status_code=status,
        elapsed_seconds=_elapsed(started),
    )


def _status_message(response: Any, status: Optional[int]) -> str:
    if status is None:
        return "the response carries no HTTP status"
    return (
        f"{status} Error: {getattr(response, 'reason', None) or 'request failed'} "
        f"for url: {getattr(response, 'url', None) or GENCC_TSV_URL}"
    )


# --------------------------------------------------------------------------- #
# The download, bounded in total
# --------------------------------------------------------------------------- #
def _hard_timeout(value: Any) -> float:
    """A positive number of seconds, else the default total cap."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return GENCC_DOWNLOAD_TIMEOUT
    return float(value) if value > 0 else GENCC_DOWNLOAD_TIMEOUT


def _download(hard_timeout: float) -> Tuple[bytes, Any]:
    """Fetch the export's bytes once, or raise :class:`GenCCExportError`.

    The whole call is bounded by ``hard_timeout`` plus at most one read
    timeout: the connect and read timeouts never exceed what is left, and the
    elapsed time is checked after every chunk, so a body that keeps trickling
    is abandoned at the cap and its connection closed.
    """
    started = time.monotonic()
    response = None
    try:
        response = requests.get(
            GENCC_TSV_URL,
            timeout=(
                min(GENCC_CONNECT_TIMEOUT, hard_timeout),
                min(GENCC_READ_TIMEOUT, hard_timeout),
            ),
            headers={"User-Agent": _GENCC_USER_AGENT},
            stream=True,
        )
        status = getattr(response, "status_code", None)
        if not isinstance(status, int):
            # A response that does not say: let it speak for itself.
            try:
                response.raise_for_status()
            except requests.exceptions.HTTPError as error:
                raise _http_failure(
                    getattr(error, "response", None),
                    None,
                    str(error),
                    started,
                ) from error
        elif not 200 <= status < 300:
            raise _http_failure(
                response, status, _status_message(response, status), started
            )

        chunks: List[bytes] = []
        size = 0
        iterate = getattr(response, "iter_content", None)
        if callable(iterate):
            for chunk in iterate(chunk_size=GENCC_CHUNK_BYTES):
                if not chunk:
                    continue
                size += len(chunk)
                if size > GENCC_MAX_EXPORT_BYTES:
                    raise _invalid(
                        f"the export exceeds {GENCC_MAX_EXPORT_BYTES} bytes and "
                        "was not read further",
                        started,
                    )
                if time.monotonic() - started > hard_timeout:
                    raise GenCCExportError(
                        f"the download did not finish within {hard_timeout:g} s "
                        "and was abandoned",
                        error_code=DEADLINE_EXCEEDED,
                        retryable=True,
                        elapsed_seconds=_elapsed(started),
                    )
                chunks.append(chunk)
        else:
            chunks.append(bytes(getattr(response, "content", b"") or b""))
            size = len(chunks[0])
            if size > GENCC_MAX_EXPORT_BYTES:
                raise _invalid(
                    f"the export exceeds {GENCC_MAX_EXPORT_BYTES} bytes", started
                )
        if time.monotonic() - started > hard_timeout:
            raise GenCCExportError(
                f"the download did not finish within {hard_timeout:g} s and was abandoned",
                error_code=DEADLINE_EXCEEDED,
                retryable=True,
                elapsed_seconds=_elapsed(started),
            )
        return b"".join(chunks), response
    except GenCCExportError:
        raise  # already named; not a transport failure to classify again
    except requests.exceptions.RequestException as error:
        raise _transport_failure(error, started) from error
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001 - releasing a connection is best effort
                pass


# --------------------------------------------------------------------------- #
# The shared, on-disk cache
# --------------------------------------------------------------------------- #
def _cache_location() -> Tuple[Optional[Path], str]:
    """Where the shared export lives, and which setting chose it.

    ``TOOLUNIVERSE_GENCC_CACHE_DIR`` names the directory outright (``off``
    switches the shared cache off); otherwise it sits under
    ``TOOLUNIVERSE_CACHE_DIR``, like the CSpec runtime. An explicitly named
    directory is always honoured. The implicit locations (``XDG_CACHE_HOME``,
    the home directory) are withheld from a test process that names none: a
    fixture answered over a replaced ``requests`` must never be published to
    the cache a real user's later calls read.
    """
    configured = (os.environ.get(GENCC_CACHE_ENV) or "").strip()
    if configured:
        if configured.lower() in _CACHE_OFF:
            return None, "off"
        return Path(configured).expanduser(), GENCC_CACHE_ENV
    cache_root = (os.environ.get("TOOLUNIVERSE_CACHE_DIR") or "").strip()
    if cache_root:
        return (
            Path(cache_root).expanduser() / GENCC_CACHE_DIRNAME,
            "TOOLUNIVERSE_CACHE_DIR",
        )
    testing = (os.environ.get("TOOLUNIVERSE_TESTING") or "").strip().lower()
    if testing and testing not in _CACHE_OFF:
        return None, "TOOLUNIVERSE_TESTING"
    xdg_cache = (os.environ.get("XDG_CACHE_HOME") or "").strip()
    if xdg_cache:
        return (
            Path(xdg_cache).expanduser() / "tooluniverse" / GENCC_CACHE_DIRNAME,
            "XDG_CACHE_HOME",
        )
    return Path.home() / ".tooluniverse" / GENCC_CACHE_DIRNAME, "default"


def _cache_entry(
    content: bytes,
    provenance: Dict[str, Any],
    fetched_at_epoch: float,
    text_encoding: str = "utf-8",
) -> Dict[str, Any]:
    """The JSON object the shared cache stores for one export."""
    return {
        "schema": GENCC_CACHE_SCHEMA,
        "url": GENCC_TSV_URL,
        "fetched_at_epoch": float(fetched_at_epoch),
        "ttl_seconds": float(_gencc_cache["ttl"]),
        "sha256": hashlib.sha256(content).hexdigest(),
        "content_base64": base64.b64encode(content).decode("ascii"),
        "text_encoding": text_encoding,
        "provenance": dict(provenance),
    }


def _publish(entry: Dict[str, Any]) -> Optional[str]:
    """Write one entry so every reader sees either the old one or this one.

    The bytes go to a temporary file only this call can own, in the same
    directory as the entry, and are renamed over the entry in one step. A
    reader therefore never observes a truncated or half-written export, and a
    previous good entry survives a failed write. Returns None, or why nothing
    was written: that is a disclosure for the read, never an error for it.
    """
    location, _source = _cache_location()
    if location is None:
        return None
    pending: Optional[Path] = None
    try:
        payload = json.dumps(entry, ensure_ascii=False).encode("utf-8")
        location.mkdir(parents=True, exist_ok=True)
        target = location / GENCC_CACHE_FILE
        pending = location / f".{GENCC_CACHE_FILE}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        # O_EXCL: the temporary file is this call's own. 0o666: the kernel applies
        # the umask, as it does for a plain write, so another account can read it.
        descriptor = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(pending, target)
        finally:
            try:
                os.unlink(pending)
            except FileNotFoundError:
                pass
        return None
    except (OSError, TypeError, ValueError) as error:
        return f"{type(error).__name__}: {error}"


def _validated_entry(
    raw: bytes, now: Optional[float] = None
) -> Optional[Dict[str, Any]]:
    """The stored entry, only if it is intact, this export's, and still fresh."""
    if not raw or len(raw) > 2 * GENCC_MAX_EXPORT_BYTES:
        return None
    try:
        entry = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if (
        not isinstance(entry, dict)
        or entry.get("schema") != GENCC_CACHE_SCHEMA
        or entry.get("url") != GENCC_TSV_URL
    ):
        return None
    digest = entry.get("sha256")
    encoded = entry.get("content_base64")
    fetched = entry.get("fetched_at_epoch")
    ttl = entry.get("ttl_seconds")
    provenance = entry.get("provenance")
    if (
        not isinstance(digest, str)
        or not _SHA256.fullmatch(digest)
        or not isinstance(encoded, str)
        or not isinstance(provenance, dict)
        or isinstance(fetched, bool)
        or not isinstance(fetched, (int, float))
        or isinstance(ttl, bool)
        or not isinstance(ttl, (int, float))
        or not 0 < ttl <= GENCC_CACHE_MAX_TTL_SECONDS
    ):
        return None
    current = time.time() if now is None else now
    if fetched > current + _CACHE_CLOCK_SKEW_SECONDS or current - fetched >= ttl:
        return None
    try:
        content = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        return None
    if hashlib.sha256(content).hexdigest() != digest:
        return None
    entry["content"] = content
    return entry


def _read_shared_cache(now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """A validated, fresh export from the shared cache, or None.

    Everything is checked again on the way out: the stored bytes must hash to
    the digest the entry names, and must still parse as a submissions export.
    A damaged, foreign or expired file is a miss, never an error.
    """
    location, _source = _cache_location()
    if location is None:
        return None
    try:
        raw = (location / GENCC_CACHE_FILE).read_bytes()
    except OSError:
        return None
    entry = _validated_entry(raw, now)
    if entry is None:
        return None
    encoding = entry.get("text_encoding")
    try:
        records = _parse_export(
            _decode(
                entry["content"], encoding if isinstance(encoding, str) else "utf-8"
            )[0]
        )
    except GenCCExportError:
        return None
    return {
        "records": records,
        "provenance": dict(entry["provenance"], row_count=len(records)),
        "fetched_at_epoch": float(entry["fetched_at_epoch"]),
        "sha256": entry["sha256"],
    }


# --------------------------------------------------------------------------- #
# Loading, with both caches
# --------------------------------------------------------------------------- #
def _process_cache_hit(now: float) -> Optional[Dict[str, Any]]:
    data = _gencc_cache["data"]
    if data is None:
        return None
    age = now - _gencc_cache["timestamp"]
    if age < 0 or age >= _gencc_cache["ttl"]:
        return None
    return {
        "records": data,
        "provenance": dict(_gencc_cache["provenance"] or {}),
        "cached": True,
        "cache": "process",
    }


def _came_from_transport(response: Any) -> bool:
    """Whether the bytes arrived through the HTTP transport.

    A response built by hand (a test double, an offline replay's stand-in) has
    no transport layer: ``requests`` gives a real one a ``urllib3`` response.
    A stand-in may serve the call that made it, but it is no evidence that the
    export was downloaded, so it is never offered to other processes through
    the shared cache, whatever directory a harness has (or has not) named.
    """
    return isinstance(getattr(response, "raw", None), urllib3.response.HTTPResponse)


def _load_uncached(hard_timeout: float) -> Dict[str, Any]:
    """One export from the shared cache or the network, never from this process's."""
    shared = _read_shared_cache()
    if shared is not None:
        return dict(shared, cached=True, cache="shared", cache_error=None)
    fetched_at = time.time()
    content, response = _download(hard_timeout)
    text, text_encoding = _decode(content, getattr(response, "encoding", None))
    records = _parse_export(text)
    provenance = _gencc_provenance(
        response, records, content=content, fetched_at=fetched_at
    )
    loaded = {
        "records": records,
        "provenance": provenance,
        "content": content,
        "fetched_at_epoch": fetched_at,
        "cached": False,
        "cache": None,
        "cache_error": None,
        "cache_note": None,
    }
    # Only now, with the bytes parsed and validated, are they offered to others.
    if _came_from_transport(response):
        loaded["cache_error"] = _publish(
            _cache_entry(content, provenance, fetched_at, text_encoding)
        )
    else:
        loaded["cache_note"] = _STAND_IN_NOTE
    return loaded


def _same_failure(error: GenCCExportError) -> GenCCExportError:
    """This failure again, for a caller that waited on it."""
    return GenCCExportError(
        str(error),
        error_code=error.error_code,
        retryable=error.retryable,
        retry_after_seconds=error.retry_after_seconds,
        retry_after_format=error.retry_after_format,
        next_allowed_time=error.next_allowed_time,
        status_code=error.status_code,
        elapsed_seconds=error.elapsed_seconds,
    )


def _public(loaded: Dict[str, Any], **overrides: Any) -> Dict[str, Any]:
    result = {
        "records": loaded["records"],
        "provenance": dict(loaded["provenance"]),
        "cached": loaded["cached"],
        "cache": loaded["cache"],
    }
    if loaded.get("cache_error"):
        result["cache_error"] = loaded["cache_error"]
    if loaded.get("cache_note"):
        result["cache_note"] = loaded["cache_note"]
    result.update(overrides)
    return result


def _load_gencc_export(hard_timeout: Optional[float] = None) -> dict[str, Any]:
    """Download (or reuse) the parsed export together with its provenance.

    Reuse comes from whichever cache has a fresh, validated copy: this
    process's, then the shared file. Otherwise the export is downloaded once,
    bounded in total by ``hard_timeout``, and offered to both. While that
    download runs, other callers in this process wait for its outcome rather
    than each downloading the export again.

    The result carries ``records`` and ``provenance``; ``cached`` and ``cache``
    (``"process"``, ``"shared"`` or None for a download) say where it came from;
    and ``cache_error`` when the shared copy could not be written.
    """
    cap = _hard_timeout(hard_timeout)
    with _gencc_condition:
        hit = _process_cache_hit(time.time())
        if hit is not None:
            return hit
        flight = _gencc_inflight.get(GENCC_TSV_URL)
        owner = flight is None
        if owner:
            flight = _InflightDownload()
            _gencc_inflight[GENCC_TSV_URL] = flight
    if not owner:
        # Bounded by the owner's own total cap.
        flight.done.wait()
        if flight.error is not None:
            raise (
                _same_failure(flight.error)
                if isinstance(flight.error, GenCCExportError)
                else flight.error
            )
        return dict(flight.result or {}, cached=True, cache="process")
    try:
        loaded = _load_uncached(cap)
        with _gencc_condition:
            _gencc_cache.update(
                data=loaded["records"],
                provenance=dict(loaded["provenance"]),
                timestamp=loaded["fetched_at_epoch"],
            )
            flight.result = _public(loaded)
        return dict(flight.result)
    except BaseException as error:
        flight.error = error
        raise
    finally:
        with _gencc_condition:
            if _gencc_inflight.get(GENCC_TSV_URL) is flight:
                del _gencc_inflight[GENCC_TSV_URL]
        flight.done.set()


def _download_gencc_data() -> List[Dict[str, str]]:
    """Download and parse GenCC TSV data with caching."""
    return _load_gencc_export()["records"]


def _failed_download(error: Exception) -> Dict[str, Any]:
    """The GenCC operations' error envelope: what failed, and whether to retry."""
    if isinstance(error, GenCCExportError):
        message = f"Failed to download GenCC data: {error}"
        if error.retryable and error.next_allowed_time:
            message += (
                f" Retry after {error.retry_after_seconds:g} s "
                f"(not before {error.next_allowed_time})."
            )
        return {"status": "error", "error": message, **error.diagnostics()}
    if isinstance(error, requests.exceptions.RequestException):
        return {
            "status": "error",
            "error": f"Failed to download GenCC data: {str(error)}",
        }
    return {"status": "error", "error": f"Unexpected error: {str(error)}"}


@register_tool("GenCCTool")
class GenCCTool(BaseTool):
    """
    Tool for querying GenCC gene-disease validity classifications.

    GenCC (Gene Curation Coalition) aggregates gene-disease validity
    assessments from multiple expert curators worldwide. Classifications
    range from Definitive to Refuted, following ClinGen gene-disease
    validity framework standards.

    No authentication required. Data is downloaded from GenCC bulk export.
    """

    def __init__(self, tool_config: Dict[str, Any]):
        super().__init__(tool_config)
        # The whole download must finish within this many seconds.
        self.timeout: float = tool_config.get("timeout", GENCC_DOWNLOAD_TIMEOUT)
        self.parameter = tool_config.get("parameter", {})

    def _records(self) -> List[Dict[str, str]]:
        return _load_gencc_export(hard_timeout=self.timeout)["records"]

    def run(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Execute GenCC operation."""
        operation = arguments.get("operation", "")
        # Auto-fill operation from tool config const if not provided by user
        if not operation:
            operation = self.get_schema_const_operation()

        if operation == "search_gene":
            return self._search_gene(arguments)
        elif operation == "search_disease":
            return self._search_disease(arguments)
        elif operation == "get_classifications":
            return self._get_classifications(arguments)
        else:
            return {
                "status": "error",
                "error": f"Unknown operation: {operation}. Supported: search_gene, search_disease, get_classifications",
            }

    def _search_gene(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """
        Get gene-disease validity classifications for a gene.

        Args:
            arguments: Dict containing:
                - gene_symbol: HGNC gene symbol (e.g., BRCA2, TP53)
                - classification: Optional filter by classification level
        """
        gene_symbol = arguments.get("gene_symbol", "").strip().upper()
        if not gene_symbol:
            return {
                "status": "error",
                "error": "Missing required parameter: gene_symbol",
            }

        classification_filter = arguments.get("classification", "")

        try:
            records = self._records()

            # Filter by gene symbol
            matches = [r for r in records if _gene_matches(r, gene_symbol)]

            # Optional classification filter
            if classification_filter:
                matches = [
                    r
                    for r in matches
                    if classification_filter.lower()
                    in r.get("classification_title", "").lower()
                ]

            # Build structured results
            results = []
            seen = set()
            for r in matches:
                key = (
                    r.get("disease_curie", ""),
                    r.get("submitter_title", ""),
                    r.get("classification_title", ""),
                )
                if key in seen:
                    continue
                seen.add(key)
                results.append(
                    {
                        "gene_symbol": r.get("gene_symbol", ""),
                        "gene_curie": r.get("gene_curie", ""),
                        "disease_title": r.get("disease_title", ""),
                        "disease_curie": r.get("disease_curie", ""),
                        "classification": r.get("classification_title", ""),
                        "mode_of_inheritance": r.get("moi_title", ""),
                        "submitter": r.get("submitter_title", ""),
                        "submitted_date": r.get("submitted_as_date", ""),
                    }
                )

            # Sort by classification strength
            results.sort(
                key=lambda x: CLASSIFICATION_ORDER.get(x["classification"], 99)
            )

            metadata: Dict[str, Any] = {
                "source": "GenCC (Gene Curation Coalition)",
                "gene_symbol": gene_symbol,
            }
            if not results:
                # GenCC uses current HGNC-approved symbols; older/alias symbols return empty.
                metadata["note"] = (
                    f"No GenCC submissions found for '{gene_symbol}'. "
                    "GenCC uses current HGNC-approved gene symbols. "
                    "If the gene was recently renamed (e.g. GBA→GBA1), "
                    "try the current approved symbol from HGNC."
                )
            return {
                "status": "success",
                "data": {
                    "gene_symbol": gene_symbol,
                    "submissions": results,
                    "submission_count": len(results),
                    "unique_diseases": len(set(r["disease_curie"] for r in results)),
                },
                "metadata": metadata,
            }

        except Exception as e:
            return _failed_download(e)

    def _search_disease(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """
        Find genes with validity evidence for a disease.

        Args:
            arguments: Dict containing:
                - disease: Disease name or MONDO/OMIM ID to search
                - classification: Optional filter by classification level
        """
        disease = (
            arguments.get("disease") or arguments.get("disease_name", "")
        ).strip()
        if not disease:
            return {"status": "error", "error": "Missing required parameter: disease"}

        classification_filter = arguments.get("classification", "")

        try:
            records = self._records()

            # Search by disease name (case-insensitive contains) or disease curie
            disease_lower = disease.lower()
            matches = [r for r in records if _disease_matches(r, disease_lower)]

            # Optional classification filter
            if classification_filter:
                matches = [
                    r
                    for r in matches
                    if classification_filter.lower()
                    in r.get("classification_title", "").lower()
                ]

            # Deduplicate and structure results
            results = []
            seen = set()
            for r in matches:
                key = (
                    r.get("gene_symbol", ""),
                    r.get("disease_curie", ""),
                    r.get("submitter_title", ""),
                    r.get("classification_title", ""),
                )
                if key in seen:
                    continue
                seen.add(key)
                results.append(
                    {
                        "gene_symbol": r.get("gene_symbol", ""),
                        "gene_curie": r.get("gene_curie", ""),
                        "disease_title": r.get("disease_title", ""),
                        "disease_curie": r.get("disease_curie", ""),
                        "classification": r.get("classification_title", ""),
                        "mode_of_inheritance": r.get("moi_title", ""),
                        "submitter": r.get("submitter_title", ""),
                        "submitted_date": r.get("submitted_as_date", ""),
                    }
                )

            # Sort by classification strength
            results.sort(
                key=lambda x: CLASSIFICATION_ORDER.get(x["classification"], 99)
            )

            return {
                "status": "success",
                "data": {
                    "disease": disease,
                    "submissions": results,
                    "submission_count": len(results),
                    "unique_genes": len(set(r["gene_symbol"] for r in results)),
                },
                "metadata": {
                    "source": "GenCC (Gene Curation Coalition)",
                    "disease": disease,
                },
            }

        except Exception as e:
            return _failed_download(e)

    def _get_classifications(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """
        Get summary of all gene-disease validity classification levels.

        Returns classification levels with counts and descriptions.
        Optionally filter by submitter organization.

        Args:
            arguments: Dict containing:
                - submitter: Optional filter by submitting organization name
        """
        submitter_filter = arguments.get("submitter", "").strip()
        gene_symbol = arguments.get("gene_symbol", "").strip().upper()
        disease_filter = arguments.get("disease", "").strip().lower()

        try:
            records = self._records()

            if gene_symbol:
                records = [r for r in records if _gene_matches(r, gene_symbol)]
            if disease_filter:
                records = [r for r in records if _disease_matches(r, disease_filter)]
            if submitter_filter:
                records = [
                    r
                    for r in records
                    if submitter_filter.lower() in r.get("submitter_title", "").lower()
                ]

            # Count classifications
            classification_counts = {}
            submitter_counts = {}
            for r in records:
                cls = r.get("classification_title", "Unknown")
                classification_counts[cls] = classification_counts.get(cls, 0) + 1
                sub = r.get("submitter_title", "Unknown")
                submitter_counts[sub] = submitter_counts.get(sub, 0) + 1

            # Build ordered classification summary
            classifications = []
            for cls_name in sorted(
                classification_counts.keys(),
                key=lambda x: CLASSIFICATION_ORDER.get(x, 99),
            ):
                classifications.append(
                    {
                        "classification": cls_name,
                        "count": classification_counts[cls_name],
                        "rank": CLASSIFICATION_ORDER.get(cls_name, 99),
                    }
                )

            # Top submitters
            top_submitters = sorted(submitter_counts.items(), key=lambda x: -x[1])[:20]

            return {
                "status": "success",
                "data": {
                    "classifications": classifications,
                    "total_submissions": len(records),
                    "unique_genes": len(set(r.get("gene_symbol", "") for r in records)),
                    "unique_diseases": len(
                        set(r.get("disease_curie", "") for r in records)
                    ),
                    "top_submitters": [
                        {"name": s[0], "count": s[1]} for s in top_submitters
                    ],
                },
                "metadata": {
                    "source": "GenCC (Gene Curation Coalition)",
                    "note": "Classifications follow ClinGen gene-disease validity framework",
                },
            }

        except Exception as e:
            return _failed_download(e)
