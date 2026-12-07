"""Published gnomAD regional missense constraint (MCR) records for one position.

`ACMG_assess_regional_missense_constraint` scores one published regional
missense observed/expected ratio (OE), and until now the caller had to find
that ratio, its region coordinates and its source link by hand. This tool
finds them.

Two published sources answer, one per release, and they are not alike:

* gnomAD 4.1.1 (GRCh38) publishes tables in a public bucket. Every statistic is
  a five-significant-digit string, the transcript is an unversioned Ensembl
  stable ID, and there is no gene column. Region intervals are one-based,
  inclusive GRCh38 genomic coordinates that span introns and tile the coding
  sequence of the transcript. The all-regions table is read only to tell a
  transcript that has outlier regions apart from an absent one.
* gnomAD 2.1.1 (GRCh37) is served by the browser's GraphQL API as a gene-level
  record. It names no transcript, its chromosome label has no ``chr`` prefix,
  and its floats are full precision. The provider's pipeline attaches it to
  the gene's Ensembl canonical transcript, which is the binding verified here.

What is refused, and why:

* Nothing is lifted over between assemblies and no release is substituted.
* A gene-level missense OE is never used in place of a regional one. The
  browser makes that substitution: for a gene that was searched and has no
  regional record, its RMC track draws one transcript-wide region from the
  gene's constraint summary. This tool reports that case as no region.
* The chi-square columns are passed through and never turned into a claim
  that a region is significantly depleted. That assessment belongs to the
  caller.
* A transcript that has outlier regions is reported with its row and without
  a payload.

The OE reaches the caller as ``oe`` and ``oe_source`` only when the mapping
from the variant to the source is verified: the provider's gene model
confirms the symbol, the transcript, its version and the chromosome, the base
lies in a coding exon of that transcript, and the base lies in exactly one
region. Otherwise the row is delivered and the payload withheld.

Failures are errors, never empty successes. A transient failure returns
``status: "error"`` so that neither this module nor the framework caches it,
and nothing is written to any cache until a table has passed verification.
"""

import base64
import csv
import hashlib
import io
import math
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

from .base_tool import BaseTool
from .gnomad_tool import (
    GNOMAD_BACKOFF_SECONDS,
    GNOMAD_MAX_ATTEMPTS,
    GNOMAD_MAX_RETRY_AFTER_SECONDS,
    GNOMAD_RETRY_STATUSES,
    gnomADGraphQLTool,
    parse_retry_after,
)
from .tool_registry import register_tool

TOOL_NAME = "gnomad_get_regional_missense_constraint"
TOOL_TYPE = "GnomADRegionalMissenseConstraintTool"

GNOMAD_API_URL = "https://gnomad.broadinstitute.org/api"
_RMC_ROOT = "https://storage.googleapis.com/gcp-public-data--gnomad/papers/2026-rmc/"
MCR_TABLES = {
    "non_outlier": _RMC_ROOT + "gnomad_v4.1.1_non_outlier_mcrs.tsv",
    "all": _RMC_ROOT + "gnomad_v4.1.1_all_mcrs.tsv",
}
# The provider publishes the type the GraphQL half reads from this file.
PROVIDER_SCHEMA_URL = (
    "https://github.com/broadinstitute/gnomad-browser/blob/main/"
    "graphql-api/src/graphql/types/constraint/"
    "gnomad-regional-missense-constraint.graphql"
)
MCR_RELEASES = {
    "4.1.1": {"assembly": "GRCh38", "method": "object_table"},
    "2.1.1": {"assembly": "GRCh37", "method": "graphql"},
}

# What the two public objects held when their layout, checksum and coordinates
# were inspected on 2026-12-07. The research calibrations the assessor applies
# were derived from these tables, so a table that no longer hashes to this
# fingerprint is delivered for review and its OE is withheld.
INSPECTED_SNAPSHOTS = {
    MCR_TABLES["non_outlier"]: {
        "md5": "1f1a0df2299f4806be065ae0da38c94d",
        "size": 3537434,
        "generation": "1776297633020810",
    },
    MCR_TABLES["all"]: {
        "md5": "ea37039d177bb8d3355f8a750c4a384f",
        "size": 3825578,
        "generation": "1776297635296587",
    },
}

_TABLE_COLUMNS = (
    "transcript",
    "n_total_transcript_regions",
    "chr",
    "region_start",
    "region_end",
    "region_obs",
    "region_exp",
    "region_oe",
    "region_oe_chisq",
    "region_oe_chisq_p",
    "is_high_coverage",
)

QUERY_STATUSES = (
    "matched",
    "no_region",
    "ambiguous",
    "outlier_only",
    "mapping_unverified",
)
ERROR_REASONS = (
    "source_unavailable",
    "release_assembly_mismatch",
    "invalid_input",
    "source_integrity_failed",
)

MCR_FETCH_TIMEOUT_SECONDS = 30.0
# The published tables are 3.5 MB and 3.8 MB; this refuses a wrong object.
MCR_MAX_TABLE_BYTES = 8 * 1024 * 1024
# The browser API answers bursts with HTTP 429, so one gene document is
# reused for a while instead of being requested again per position.
MCR_GENE_CACHE_TTL_SECONDS = 600.0

_TABLE_COORDINATES = (
    "one-based inclusive GRCh38 genomic intervals that include introns; "
    "region_start <= region_end on both strands"
)
_GRAPHQL_COORDINATES = (
    "one-based inclusive GRCh37 genomic intervals that include introns; "
    "start <= stop on both strands, as the min and max of the published "
    "endpoints"
)

_GENE_QUERY = """
query MCRGene($geneSymbol: String!, $referenceGenome: ReferenceGenomeId!) {
  gene(gene_symbol: $geneSymbol, reference_genome: $referenceGenome) {
    reference_genome
    gene_id
    gene_version
    symbol
    chrom
    start
    stop
    strand
    canonical_transcript_id
    transcripts {
      reference_genome
      transcript_id
      transcript_version
      chrom
      start
      stop
      strand
      exons { feature_type start stop }
    }
    gnomad_v2_regional_missense_constraint {
      has_no_rmc_evidence
      passed_qc
      regions {
        chrom
        start
        stop
        aa_start
        aa_stop
        obs_mis
        exp_mis
        obs_exp
        chisq_diff_null
        p_value
      }
    }
  }
}
"""

# A versioned Ensembl transcript: the stable ID and the version the caller
# asserts. The version is checked against the provider; it is never filled in.
_TRANSCRIPT = re.compile(r"(ENST[0-9]+)\.([1-9][0-9]*)")
_CHROMOSOME = re.compile(r"(?:chr([1-9]|1[0-9]|2[0-2]|X|Y)|([1-9]|1[0-9]|2[0-2]|X|Y))")
_TRANSIENT = (requests.exceptions.ConnectionError, requests.exceptions.Timeout)
_TRUTHY = {"true", "1", "yes"}

_LOCK = threading.Lock()
# url -> the verified table; (symbol, assembly) -> (when, gene document).
_TABLES: Dict[str, Dict[str, Any]] = {}
_GENES: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}


class _Integrity(Exception):
    """A source that answered, but not with the record it publishes."""

    def __init__(self, message: str, expected: Any = None, received: Any = None):
        super().__init__(message)
        self.expected = expected
        self.received = received


def _reset_caches() -> None:
    """Drop every in-memory copy. A changed environment calls this in tests."""
    with _LOCK:
        _TABLES.clear()
        _GENES.clear()


def _env_flag(name: str) -> bool:
    return os.getenv(name, "true").lower() in _TRUTHY


def _cache_dir() -> Path:
    configured = os.environ.get("TOOLUNIVERSE_MCR_CACHE_DIR")
    if configured and configured.strip():
        return Path(os.path.expanduser(configured))
    return Path.home() / ".tooluniverse" / "mcr_source"


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _failure(message: str, reason: str, **context: Any) -> Dict[str, Any]:
    """A failure envelope, with the reason on top where the docs say it is."""
    failure: Dict[str, Any] = {
        "status": "error",
        "error": message,
        "reason": reason,
        "data": None,
    }
    failure.update(context)
    return failure


def _damaged(error: _Integrity, component: str, url: Optional[str]) -> Dict[str, Any]:
    """A source that answered with something it does not publish."""
    return _failure(
        f"{error} This is a damaged source and not an empty result: no "
        "conclusion may be drawn from it.",
        "source_integrity_failed",
        component=component,
        url=url,
        expected=error.expected,
        received=error.received,
        retryable=False,
    )


def _chromosome_label(value: Any) -> Optional[str]:
    """``chr3`` for ``3`` or ``chr3``; None for anything else."""
    if not isinstance(value, str):
        return None
    match = _CHROMOSOME.fullmatch(value)
    if match is None:
        return None
    return "chr" + (match[1] or match[2])


def _echo(query: Dict[str, Any]) -> Dict[str, Any]:
    return {
        key: query[key]
        for key in (
            "release",
            "reference_genome",
            "gene",
            "transcript",
            "chrom",
            "chrom_as_requested",
            "position",
        )
    }


def _parse_query(
    arguments: Any,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Validate the lookup, refusing anything that would have to be guessed."""
    if not isinstance(arguments, dict):
        return None, _failure(
            "Supply the regional missense constraint lookup as an object.",
            "invalid_input",
        )
    problems = []
    release = arguments.get("release")
    if release not in MCR_RELEASES:
        problems.append(
            f"release must be one of {sorted(MCR_RELEASES)}; received {release!r}"
        )
    genome = arguments.get("reference_genome")
    if genome not in ("GRCh37", "GRCh38"):
        problems.append(
            f"reference_genome must be GRCh37 or GRCh38; received {genome!r}"
        )
    transcript = arguments.get("transcript")
    match = _TRANSCRIPT.fullmatch(transcript) if isinstance(transcript, str) else None
    if match is None:
        problems.append(
            "transcript must be a versioned Ensembl transcript such as "
            f"ENST00000000000.1; received {transcript!r}. The version is "
            "verified against the provider and is never assigned here"
        )
    position = arguments.get("position")
    if type(position) is not int or position < 1:
        problems.append(
            f"position must be a one-based integer base; received {position!r}"
        )
    chrom = _chromosome_label(arguments.get("chrom"))
    if chrom is None:
        problems.append(
            "chrom must be a nuclear chromosome with or without the chr "
            "prefix (chr1 to chr22, chrX, chrY); the regional records publish "
            f"no other chromosome; received {arguments.get('chrom')!r}"
        )
    gene = arguments.get("gene")
    if not isinstance(gene, str) or not gene.strip():
        problems.append(f"gene must be a non-empty HGNC symbol; received {gene!r}")
    if problems:
        return None, _failure(
            "Invalid regional missense constraint lookup: " + "; ".join(problems) + ".",
            "invalid_input",
            received=problems,
        )
    expected = MCR_RELEASES[release]["assembly"]
    if genome != expected:
        return None, _failure(
            f"Release and assembly do not match: gnomAD {release} regional "
            f"records are built on {expected}, so reference_genome must be "
            f"{expected}; received {genome}. Coordinates are not lifted over "
            "between assemblies; query the release built on the caller's "
            "assembly.",
            "release_assembly_mismatch",
            expected=expected,
            received=genome,
        )
    query = {
        "release": release,
        "reference_genome": genome,
        "gene": gene,
        "transcript": transcript,
        "transcript_id": match[1],
        "transcript_version": match[2],
        "chrom": chrom,
        "chrom_as_requested": arguments["chrom"],
        "position": position,
    }
    return query, None


# ── the published tables ────────────────────────────────────────────────────


def _header_md5(headers: Any) -> Optional[str]:
    """The MD5 Cloud Storage states for the object it just served."""
    try:
        values = (headers or {}).get("x-goog-hash", "")
    except Exception:  # noqa: BLE001 - a header is never worth a failure
        return None
    for value in str(values).split(","):
        token = value.strip()
        if token.startswith("md5="):
            try:
                return base64.b64decode(token[4:], validate=True).hex()
            except ValueError:
                return None
    return None


def _response_header(response: Any, name: str) -> Optional[str]:
    try:
        value = (getattr(response, "headers", None) or {}).get(name)
    except Exception:  # noqa: BLE001 - a header is never worth a failure
        return None
    return str(value) if value is not None else None


def _error_detail(response: Any) -> Optional[str]:
    """The start of an error body, read no further than 4 KB."""
    try:
        chunks, total = [], 0
        for chunk in response.iter_content(chunk_size=1024):
            chunks.append(chunk)
            total += len(chunk)
            if total >= 4096:
                break
        return b"".join(chunks).decode("utf-8", "replace")[:200]
    except Exception:  # noqa: BLE001 - the status line is reason enough
        return None


def _bounded_get(
    session: requests.Session, url: str, headers: Dict[str, str]
) -> Tuple[Any, Dict[str, Any]]:
    """One GET, retrying rate limits and transient failures a bounded number of times.

    The policy is the gnomAD family's own -- the attempt count, status set,
    backoff base and Retry-After ceiling that `gnomad_tool` defines and that
    the GraphQL half of this tool gets from the shared client.
    """
    retry: Dict[str, Any] = {
        "attempts": 0,
        "max_attempts": GNOMAD_MAX_ATTEMPTS,
        "exhausted": False,
        "status_codes": [],
    }
    for attempt in range(GNOMAD_MAX_ATTEMPTS):
        retry["attempts"] = attempt + 1
        try:
            response = session.get(
                url,
                headers=headers,
                timeout=MCR_FETCH_TIMEOUT_SECONDS,
                stream=True,
                allow_redirects=False,
            )
        except requests.exceptions.RequestException as exc:
            transient = isinstance(exc, _TRANSIENT)
            retry["status_codes"].append(None)
            if transient and attempt < GNOMAD_MAX_ATTEMPTS - 1:
                _sleep(GNOMAD_BACKOFF_SECONDS * (2**attempt))
                continue
            retry["exhausted"] = transient
            return exc, retry
        code = getattr(response, "status_code", None)
        retry["status_codes"].append(code)
        if code not in GNOMAD_RETRY_STATUSES:
            return response, retry
        if attempt == GNOMAD_MAX_ATTEMPTS - 1:
            retry["exhausted"] = True
            return response, retry
        seconds, _ = parse_retry_after(_response_header(response, "Retry-After"))
        if seconds is None:
            wait = GNOMAD_BACKOFF_SECONDS * (2**attempt)
        else:
            retry["retry_after_capped"] = seconds > GNOMAD_MAX_RETRY_AFTER_SECONDS
            wait = min(seconds, GNOMAD_MAX_RETRY_AFTER_SECONDS)
        _sleep(wait)
    return None, retry  # pragma: no cover - the loop returns on its last turn


def _unavailable(
    url: str,
    component: str,
    error: Optional[BaseException],
    status: Optional[int],
    retry: Dict[str, Any],
    response: Any = None,
) -> Dict[str, Any]:
    """A source that could not be read. Not a finding, and not cacheable."""
    if error is not None:
        message = f"gnomAD MCR source {url} could not be reached: {error}."
        code = "transport_error"
        retryable = isinstance(error, _TRANSIENT)
    else:
        detail = _error_detail(response) if response is not None else None
        message = f"gnomAD MCR source {url} returned HTTP {status}."
        if detail:
            message += f" Response: {detail}"
        if status == 429:
            code = "rate_limited"
        elif status in GNOMAD_RETRY_STATUSES:
            code = "upstream_unavailable"
        else:
            code = "http_error"
        retryable = status in GNOMAD_RETRY_STATUSES
    message += (
        " This is a failed lookup and not an empty result: no conclusion "
        "may be drawn from it. Retry, and if it persists report the tool "
        "name and arguments."
    )
    return _failure(
        message,
        "source_unavailable",
        component=component,
        url=url,
        status_code=None if error is not None else status,
        error_code=code,
        retryable=retryable,
        retry=retry if retry["attempts"] > 1 or retry["exhausted"] else None,
    )


def _parse_table(body: bytes, url: str) -> Dict[str, List[Dict[str, str]]]:
    """Index the table by transcript, refusing any other layout."""
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _Integrity(
            f"gnomAD MCR table {url} is not UTF-8 text ({exc}).",
            "UTF-8 text",
            "bytes that do not decode",
        ) from exc
    reader = csv.reader(io.StringIO(text, newline=""), delimiter="\t")
    header = next(reader, None)
    if header is None:
        raise _Integrity(
            f"gnomAD MCR table {url} is empty.",
            ", ".join(_TABLE_COLUMNS),
            "an empty object",
        )
    header = [column.strip() for column in header]
    if sorted(header) != sorted(_TABLE_COLUMNS):
        missing = [column for column in _TABLE_COLUMNS if column not in header]
        unexpected = [column for column in header if column not in _TABLE_COLUMNS]
        raise _Integrity(
            f"gnomAD MCR table {url} does not have the inspected layout. "
            f"Missing column(s): {', '.join(missing) or 'none'}. Unexpected "
            f"column(s): {', '.join(unexpected) or 'none'}. The inspected "
            f"header is: {', '.join(_TABLE_COLUMNS)}.",
            ", ".join(_TABLE_COLUMNS),
            ", ".join(header),
        )
    rows: Dict[str, List[Dict[str, str]]] = {}
    for number, fields in enumerate(reader, start=2):
        if not fields or all(not field.strip() for field in fields):
            continue
        if len(fields) != len(header):
            raise _Integrity(
                f"gnomAD MCR table {url} line {number} has {len(fields)} "
                f"fields where the header has {len(header)}.",
                len(header),
                len(fields),
            )
        row = dict(zip(header, fields))
        try:
            start, end = int(row["region_start"]), int(row["region_end"])
        except ValueError as exc:
            raise _Integrity(
                f"gnomAD MCR table {url} line {number} has region boundaries "
                f"{row['region_start']!r}-{row['region_end']!r} that are not "
                "integers.",
                "integer region_start and region_end",
                [row["region_start"], row["region_end"]],
            ) from exc
        if start < 1 or end < start:
            raise _Integrity(
                f"gnomAD MCR table {url} line {number} has region boundaries "
                f"{start}-{end}; expected one-based inclusive boundaries.",
                "1 <= region_start <= region_end",
                [start, end],
            )
        rows.setdefault(row["transcript"], []).append(row)
    if not rows:
        raise _Integrity(
            f"gnomAD MCR table {url} holds no rows.",
            "a table of region rows",
            "no rows",
        )
    return rows


def _table_stem(url: str) -> str:
    return url.rsplit("/", 1)[-1].removesuffix(".tsv")


def _stored_copy(url: str) -> Optional[Dict[str, Any]]:
    """A copy on disk from an earlier run, trusted only while it hashes to its name."""
    if not _env_flag("TOOLUNIVERSE_CACHE_PERSIST"):
        return None
    try:
        candidates = sorted(
            (_cache_dir() / "4.1.1").glob(f"{_table_stem(url)}.*.tsv"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        for path in candidates:
            body = path.read_bytes()
            generation, md5 = path.name.removesuffix(".tsv").split(".")[-2:]
            if hashlib.md5(body).hexdigest() == md5:
                # Its name records a generation and checksum verified earlier.
                return {
                    "body": body,
                    "md5": md5,
                    "size": len(body),
                    "generation": generation,
                    "integrity": "verified",
                }
            # It is not the table its name claims, so it is not kept.
            path.unlink()
    except OSError:
        return None
    return None


def _store_copy(table: Dict[str, Any]) -> None:
    """Keep a verified table under its own identity and drop superseded ones."""
    generation = table["generation"]
    if generation is None or not generation.isdigit():
        return
    directory = _cache_dir() / "4.1.1"
    target = directory / f"{_table_stem(table['url'])}.{generation}.{table['md5']}.tsv"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        staging = target.with_name(target.name + ".part")
        staging.write_bytes(table["body"])
        staging.replace(target)
        for path in directory.glob(f"{_table_stem(table['url'])}.*.tsv"):
            if path != target:
                path.unlink()
    except OSError:
        # A read-only home is common. The verified copy in memory still serves.
        return


def _load_table(
    session: requests.Session, url: str, component: str
) -> Tuple[Optional[Dict[str, Any]], str, Optional[Dict[str, Any]]]:
    """Return the verified table, how it was obtained, and a failure if any."""
    with _LOCK:
        cached = _TABLES.get(url) if _env_flag("TOOLUNIVERSE_CACHE_ENABLED") else None
    if cached is None:
        cached = _stored_copy(url)
    headers: Dict[str, str] = {}
    if cached is not None:
        # One request either confirms the stored copy or replaces it.
        headers["If-None-Match"] = f'"{cached["md5"]}"'
    response, retry = _bounded_get(session, url, headers)
    if isinstance(response, BaseException):
        return None, "not_used", _unavailable(url, component, response, None, retry)
    status = getattr(response, "status_code", None)
    try:
        if status == 304 and cached is not None:
            body, obtained = cached["body"], "hit"
        elif status == 200:
            chunks, total = [], 0
            for chunk in response.iter_content(chunk_size=1 << 16):
                total += len(chunk)
                if total > MCR_MAX_TABLE_BYTES:
                    raise _Integrity(
                        f"gnomAD MCR table {url} is larger than the "
                        f"{MCR_MAX_TABLE_BYTES}-byte bound and was not read.",
                        f"at most {MCR_MAX_TABLE_BYTES} bytes",
                        "a larger object",
                    )
                chunks.append(chunk)
            body, obtained = b"".join(chunks), "miss"
        else:
            failure = _unavailable(url, component, None, status, retry, response)
            return None, "not_used", failure
    except _Integrity as error:
        return None, "not_used", _damaged(error, component, url)
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            close()

    digest = hashlib.md5(body).hexdigest()
    pinned = INSPECTED_SNAPSHOTS.get(url)
    if obtained == "miss":
        stated = _header_md5(getattr(response, "headers", None))
        stored_length = _response_header(response, "x-goog-stored-content-length")
        if stored_length is not None and stored_length != str(len(body)):
            return (
                None,
                "not_used",
                _damaged(
                    _Integrity(
                        f"gnomAD MCR table {url} arrived as {len(body)} bytes; the "
                        f"object stores {stored_length}. The body was discarded "
                        "unread.",
                        stored_length,
                        len(body),
                    ),
                    component,
                    url,
                ),
            )
        if stated is not None and stated != digest:
            return (
                None,
                "not_used",
                _damaged(
                    _Integrity(
                        f"gnomAD MCR table {url} failed its MD5 check: the "
                        f"download hashes to {digest} but the object's own header "
                        f"says {stated}. The body was discarded unread.",
                        stated,
                        digest,
                    ),
                    component,
                    url,
                ),
            )
        # The transfer is verified against the header it came with, or
        # against the inspected fingerprint when no header states one.
        integrity = "verified" if stated == digest else "unverified"
        generation = _response_header(response, "x-goog-generation")
    else:
        integrity, generation = cached["integrity"], cached["generation"]
    if integrity == "unverified" and pinned is not None and pinned["md5"] == digest:
        integrity = "verified"
    if (
        integrity == "verified"
        and generation is None
        and pinned is not None
        and pinned["md5"] == digest
    ):
        generation = pinned["generation"]
    table = {
        "url": url,
        "body": body,
        "md5": digest,
        "sha256": hashlib.sha256(body).hexdigest(),
        "size": len(body),
        "generation": generation,
        "integrity": integrity,
        "matches_inspected": bool(
            pinned is not None
            and pinned["md5"] == digest
            and pinned["size"] == len(body)
        ),
        "rows": {},
    }
    try:
        table["rows"] = _parse_table(body, url)
    except _Integrity as error:
        return None, "not_used", _damaged(error, component, url)
    if _env_flag("TOOLUNIVERSE_CACHE_ENABLED"):
        with _LOCK:
            _TABLES[url] = table
        # Nothing reaches disk unless both the cache and persistence are on.
        if (
            obtained == "miss"
            and integrity == "verified"
            and _env_flag("TOOLUNIVERSE_CACHE_PERSIST")
        ):
            _store_copy(table)
    return table, obtained, None


def _transcript_rows(
    table: Dict[str, Any], transcript_id: str, version: str
) -> List[Dict[str, str]]:
    """Rows the table publishes under the caller's transcript.

    The table carries the unversioned stable ID. A table that ever published
    versions is matched on the exact versioned ID first, so the caller's
    version never chooses between rows on its own.
    """
    rows = table["rows"]
    return rows.get(f"{transcript_id}.{version}") or rows.get(transcript_id) or []


def _holding(rows: List[Any], position: int, start_key: str, end_key: str) -> List[Any]:
    """Rows whose one-based inclusive interval holds the base."""
    return [row for row in rows if int(row[start_key]) <= position <= int(row[end_key])]


def _region(chrom: Any, start: int, end: int) -> Dict[str, Any]:
    """The matched interval, labelled the way the assessor expects."""
    return {
        "chrom": _chromosome_label(chrom),
        "start": start,
        "end": end,
        "chrom_as_published": chrom,
    }


def _raw_row(row: Dict[str, str]) -> Dict[str, str]:
    return {column: row[column] for column in _TABLE_COLUMNS}


def _table_provenance(
    table: Dict[str, Any], name: str, obtained: str, gene: str = "not_used"
) -> Dict[str, Any]:
    return {
        "release": "4.1.1",
        "assembly": "GRCh38",
        "source": {
            "kind": "object_table",
            "url": table["url"],
            "api_url": None,
            "table": name,
            "field_path": None,
            "schema_url": None,
            "generation": table["generation"],
            "md5": table["md5"],
            "sha256": table["sha256"],
            "size": table["size"],
            "integrity": table["integrity"],
            "matches_inspected_snapshot": table["matches_inspected"],
        },
        "coordinate_convention": _TABLE_COORDINATES,
        "retrieved_at": _utcnow(),
        "cache": {"table": obtained, "gene": gene},
    }


def _published_number(value: Any, where: str, label: str, *, as_text: bool) -> float:
    """The published OE as a number, or an integrity failure. Never derived.

    The table prints the ratio as text; the GraphQL field carries a JSON
    number. Each is read only in the form its source publishes it, so a
    string where the provider promises a number is damage, not a value.
    """
    acceptable = str if as_text else (int, float)
    if isinstance(value, bool) or not isinstance(value, acceptable):
        raise _Integrity(
            f"gnomAD regional record {where} publishes {label} {value!r}, "
            "which is not a number.",
            "a number",
            value,
        )
    try:
        number = float(value)
    except ValueError as exc:
        raise _Integrity(
            f"gnomAD regional record {where} publishes {label} {value!r}, "
            "which is not a number.",
            "a number",
            value,
        ) from exc
    if not math.isfinite(number) or number < 0:
        raise _Integrity(
            f"gnomAD regional record {where} publishes {label} {value!r}; "
            "expected a finite, nonnegative observed/expected ratio.",
            "a finite nonnegative number",
            value,
        )
    return number


def _region_count(value: Any, url: str) -> int:
    try:
        count = int(value)
    except (TypeError, ValueError) as error:
        raise _Integrity(
            f"gnomAD MCR table {url} publishes n_total_transcript_regions "
            f"{value!r}, which is not an integer.",
            "an integer",
            value,
        ) from error
    if count < 1:
        raise _Integrity(
            f"gnomAD MCR table {url} publishes n_total_transcript_regions "
            f"{count}; expected at least 1.",
            "at least 1",
            count,
        )
    return count


# ── the provider's gene model ───────────────────────────────────────────────


def _fetch_gene(
    client: gnomADGraphQLTool, gene: str, assembly: str
) -> Tuple[Optional[Dict[str, Any]], str, Optional[Dict[str, Any]]]:
    """Return the provider's gene document, how it was obtained, and a failure.

    A ``None`` document with no failure is an answer, not an error: the
    browser returns a null ``gene`` field with HTTP 200 for a symbol it does
    not hold on that assembly, which the shared client reports as an empty
    response.
    """
    key = (gene, assembly)
    with _LOCK:
        remembered = (
            _GENES.get(key) if _env_flag("TOOLUNIVERSE_CACHE_ENABLED") else None
        )
    if remembered is not None and (
        time.monotonic() - remembered[0] <= MCR_GENE_CACHE_TTL_SECONDS
    ):
        return remembered[1], "hit", None
    result = client.run(
        {"geneSymbol": gene, "referenceGenome": assembly}, query_schema=_GENE_QUERY
    )
    if result.get("status") != "success":
        if (
            result.get("error_code") == "empty_response"
            and result.get("status_code") == 200
        ):
            return None, "miss", None
        return (
            None,
            "not_used",
            _failure(
                f"The gnomAD gene model for {gene} on {assembly} could not be "
                f"read: {result.get('error')}. This is a failed lookup and not an "
                "empty result; the regional record cannot be verified without it. "
                "Retry, and if it persists report the tool name and arguments.",
                "source_unavailable",
                component="gene_model",
                url=result.get("url") or GNOMAD_API_URL,
                status_code=result.get("status_code"),
                error_code=result.get("error_code"),
                retryable=bool(result.get("retryable")),
                retry=result.get("retry"),
            ),
        )
    document = (result.get("data") or {}).get("gene")
    if not isinstance(document, dict):
        raise _Integrity(
            f"The gnomAD gene model for {gene} on {assembly} is not an object.",
            "a Gene object",
            type(document).__name__,
        )
    if _env_flag("TOOLUNIVERSE_CACHE_ENABLED"):
        with _LOCK:
            _GENES[key] = (time.monotonic(), document)
    return document, "miss", None


def _transcripts(document: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The gene's transcripts, once the parts the mapping relies on are present."""
    gene = document.get("symbol")
    transcripts = document.get("transcripts")
    if not isinstance(transcripts, list) or not all(
        isinstance(entry, dict) for entry in transcripts
    ):
        raise _Integrity(
            f"The gnomAD gene model for {gene} has a transcript list that is "
            "not a list of transcripts.",
            "a list of GeneTranscript",
            type(transcripts).__name__,
        )
    for entry in transcripts:
        exons = entry.get("exons")
        if not isinstance(exons, list) or not all(
            isinstance(exon, dict) for exon in exons
        ):
            raise _Integrity(
                "The gnomAD gene model for "
                f"{gene} gives transcript {entry.get('transcript_id')!r} no "
                "list of exons.",
                "a list of Exon",
                type(exons).__name__,
            )
    return transcripts


def _coding_exon(transcript: Dict[str, Any], position: int) -> Optional[Dict[str, Any]]:
    """The coding exon of the transcript that holds the base, if one does."""
    for exon in transcript["exons"]:
        start, stop = exon.get("start"), exon.get("stop")
        if (
            exon.get("feature_type") == "CDS"
            and type(start) is int
            and type(stop) is int
            and start <= position <= stop
        ):
            return exon
    return None


def _mapping_checks(
    query: Dict[str, Any],
    document: Dict[str, Any],
    region_chrom: Any,
    region_start: Any,
    region_end: Any,
    region_source: str,
    bound_transcript: bool,
) -> List[Dict[str, Any]]:
    """Each comparison the mapping rests on, with both values and its source."""
    gene, assembly = query["gene"], query["reference_genome"]
    model = f"{GNOMAD_API_URL} gene(gene_symbol={gene!r}, reference_genome={assembly})"
    base, version, position = (
        query["transcript_id"],
        query["transcript_version"],
        query["position"],
    )
    transcripts = _transcripts(document)
    checks: List[Dict[str, Any]] = []

    def add(name, expected, received, source, passed=None):
        checks.append(
            {
                "name": name,
                "expected": expected,
                "received": received,
                "source": source,
                "passed": (expected == received) if passed is None else passed,
            }
        )

    add("gene_symbol", gene, document.get("symbol"), model + ".symbol")
    transcript = next(
        (entry for entry in transcripts if entry.get("transcript_id") == base), None
    )
    add(
        "transcript_in_gene",
        base,
        transcript.get("transcript_id") if transcript else None,
        model + ".transcripts.transcript_id",
    )
    published = transcript.get("transcript_version") if transcript else None
    add(
        "transcript_version",
        version,
        str(published) if published is not None else None,
        model + ".transcripts.transcript_version",
    )
    if bound_transcript:
        # The provider's pipeline attaches the gene-level v2 record here.
        add(
            "rmc_transcript",
            base,
            document.get("canonical_transcript_id"),
            model + ".canonical_transcript_id",
        )
    add(
        "transcript_chrom",
        query["chrom"],
        _chromosome_label(transcript.get("chrom")) if transcript else None,
        model + ".transcripts.chrom",
    )
    add("region_chrom", query["chrom"], _chromosome_label(region_chrom), region_source)
    interval = type(region_start) is int and type(region_end) is int
    add(
        "position_in_region",
        position,
        {"start": region_start, "end": region_end},
        region_source,
        interval and region_start <= position <= region_end,
    )
    exon = _coding_exon(transcript, position) if transcript else None
    add(
        "coding_position",
        position,
        {"start": exon["start"], "end": exon["stop"]} if exon else None,
        model + ".transcripts.exons",
        exon is not None,
    )
    span = (
        transcript
        and type(transcript.get("start")) is int
        and type(transcript.get("stop")) is int
    )
    add(
        "region_within_transcript",
        {"start": region_start, "end": region_end},
        ({"start": transcript["start"], "stop": transcript["stop"]} if span else None),
        model + ".transcripts.start/stop",
        bool(
            interval
            and span
            and transcript["start"] <= region_start <= region_end <= transcript["stop"]
        ),
    )
    return checks


# ── outcome assembly ────────────────────────────────────────────────────────


def _mapping_block(
    document: Optional[Dict[str, Any]],
    assembly: str,
    method: Optional[str],
    checks: Optional[List[Dict[str, Any]]],
) -> Dict[str, Any]:
    if checks is None:
        return {
            "status": "not_evaluated",
            "method": None,
            "provider": None,
            "checks": [],
        }
    return {
        "status": "verified"
        if all(item["passed"] for item in checks)
        else "unverified",
        "method": method,
        "provider": {
            "api_url": GNOMAD_API_URL,
            "reference_genome": assembly,
            "gene_id": document.get("gene_id"),
            "gene_version": document.get("gene_version"),
            "gene_symbol": document.get("symbol"),
            "canonical_transcript_id": document.get("canonical_transcript_id"),
        },
        "checks": checks,
    }


def _data(
    query: Dict[str, Any],
    status: str,
    reason: str,
    provenance: Dict[str, Any],
    *,
    mapping: Optional[List[Dict[str, Any]]] = None,
    method: Optional[str] = None,
    document: Optional[Dict[str, Any]] = None,
    rows: Any = (),
    region: Optional[Dict[str, Any]] = None,
    oe: Optional[float] = None,
    oe_raw: Any = None,
    oe_source: Optional[Dict[str, Any]] = None,
    eligible: bool = False,
    warnings: Any = (),
    notes: Any = (),
) -> Dict[str, Any]:
    return {
        "query_status": status,
        "reason": reason,
        "eligible": eligible,
        "query": _echo(query),
        "provenance": provenance,
        "mapping": _mapping_block(document, query["reference_genome"], method, mapping),
        "rows": list(rows),
        "region": region,
        "oe": oe,
        "oe_raw": oe_raw,
        "oe_source": oe_source,
        "warnings": list(warnings),
        "notes": list(notes),
    }


def _success(data: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "status": "success",
        "data": data,
        "url": data["provenance"]["source"]["url"],
    }


def _overlap_note(rows: List[Any]) -> List[str]:
    if len(rows) < 2:
        return []
    return [
        f"{len(rows)} published regions cover this base. None was selected: "
        "the published record is expected to tile a transcript without overlap."
    ]


def _coverage_warning(row: Dict[str, str]) -> List[str]:
    """The table's own quality flag for the row, repeated where it is read."""
    if row.get("is_high_coverage") != "false":
        return []
    return ["The published row is flagged is_high_coverage=false in the table."]


_TABLE_METHOD = (
    "The provider's GRCh38 gene model confirms the gene symbol, that the "
    "table's transcript belongs to the gene, its version and chromosome, that "
    "the base is in a coding exon of that transcript, and that one region "
    "holds the base."
)
_GRAPHQL_METHOD = (
    "The provider publishes the v2 record on the gene, and its pipeline "
    "attaches it to the gene's Ensembl canonical transcript on GRCh37. The "
    "gene model confirms the symbol, that transcript and its version, the "
    "chromosome, that the base is in a coding exon, and that one region "
    "holds the base."
)


def _assessed(
    query: Dict[str, Any],
    provenance: Dict[str, Any],
    document: Dict[str, Any],
    method: str,
    checks: List[Dict[str, Any]],
    rows: List[Any],
    region: Dict[str, Any],
    oe: Optional[float],
    oe_raw: Any,
    oe_source: Optional[Dict[str, Any]],
    *,
    reason: str = "region_matched",
    warnings: Any = (),
    notes: Any = (),
) -> Dict[str, Any]:
    """A region was identified; say whether it may be handed to the assessor."""
    failed = [item["name"] for item in checks if not item["passed"]]
    if failed:
        return _data(
            query,
            "mapping_unverified",
            "mapping_checks_failed",
            provenance,
            mapping=checks,
            method=method,
            document=document,
            rows=rows,
            region=region,
            notes=[
                "The published row is delivered for review. Its OE is withheld "
                "because the mapping from the variant to this record could not "
                f"be verified: {', '.join(failed)}."
            ],
        )
    return _data(
        query,
        "matched",
        reason,
        provenance,
        mapping=checks,
        method=method,
        document=document,
        rows=rows,
        region=region,
        oe=oe,
        oe_raw=oe_raw,
        oe_source=oe_source,
        eligible=oe is not None and oe_source is not None,
        warnings=warnings,
        notes=notes,
    )


@register_tool(TOOL_TYPE)
class GnomADRegionalMissenseConstraintTool(BaseTool):
    """Look up the published gnomAD regional missense constraint record at a base."""

    ENDPOINT_URL = GNOMAD_API_URL

    def __init__(self, tool_config: Dict[str, Any]):
        super().__init__(tool_config)
        self._session = requests.Session()
        self._session.headers.update(
            {"User-Agent": "ToolUniverse/1.0", "Accept-Encoding": "gzip, deflate"}
        )
        # The family's shared bounded client: one retry policy for both halves.
        self._graphql = gnomADGraphQLTool({"name": TOOL_NAME, "fields": {}})

    def run(self, arguments: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        query, failure = _parse_query(arguments)
        if failure is not None:
            return failure
        if MCR_RELEASES[query["release"]]["method"] == "object_table":
            return self._from_table(query)
        return self._from_graphql(query)

    # ── gnomAD 4.1.1: the published tables ──
    def _from_table(self, query: Dict[str, Any]) -> Dict[str, Any]:
        position = query["position"]
        table, obtained, failure = _load_table(
            self._session, MCR_TABLES["non_outlier"], "mcr_table"
        )
        if failure is not None:
            return dict(failure, query=_echo(query))
        rows = _transcript_rows(
            table, query["transcript_id"], query["transcript_version"]
        )
        if not rows:
            # Only the all table can tell an outlier transcript from an absent
            # one, so its failure is reported and never read as an absence.
            return self._absent_from_non_outlier(query, position)
        candidates = _holding(rows, position, "region_start", "region_end")
        provenance = _table_provenance(table, "non_outlier", obtained)
        if not candidates:
            return _success(
                _data(query, "no_region", "position_outside_regions", provenance)
            )
        if len(candidates) > 1:
            return _success(
                _data(
                    query,
                    "ambiguous",
                    "overlapping_regions",
                    provenance,
                    rows=[_raw_row(row) for row in candidates],
                    notes=_overlap_note(candidates),
                )
            )
        row = candidates[0]
        raw_rows = [_raw_row(row)]
        region = _region(row["chr"], int(row["region_start"]), int(row["region_end"]))
        try:
            # Parsed before the snapshot check, so a corrupt value is reported
            # as damage even when the table is not the inspected one either.
            oe = _published_number(
                row["region_oe"], table["url"], "region_oe", as_text=True
            )
            count = _region_count(row["n_total_transcript_regions"], table["url"])
        except _Integrity as error:
            return dict(_damaged(error, "mcr_table", table["url"]), query=_echo(query))
        if not table["matches_inspected"]:
            return _success(
                _data(
                    query,
                    "matched",
                    "table_differs_from_inspected_snapshot",
                    provenance,
                    rows=raw_rows,
                    region=region,
                    warnings=[
                        "The table is not the one inspected on 2026-12-07 "
                        f"(md5 {table['md5']}, {table['size']} bytes). The "
                        "published row is reported, but its OE is withheld "
                        "until the change is reviewed against the research "
                        "calibration."
                    ],
                )
            )
        document, gene_obtained, failure = _fetch_gene(
            self._graphql, query["gene"], "GRCh38"
        )
        if failure is not None:
            # The row was read; the model that would confirm it was not.
            return dict(
                failure,
                component="gene_mapping",
                query=_echo(query),
                rows=raw_rows,
            )
        provenance["cache"]["gene"] = gene_obtained
        if document is None:
            return _success(
                _data(
                    query,
                    "mapping_unverified",
                    "gene_not_found",
                    provenance,
                    rows=raw_rows,
                    region=region,
                    notes=[
                        "The provider holds no gene of this symbol on GRCh38, "
                        "so the table's transcript could not be tied to it."
                    ],
                )
            )
        try:
            checks = _mapping_checks(
                query,
                document,
                row["chr"],
                region["start"],
                region["end"],
                f"{table['url']} (row of {row['transcript']})",
                bound_transcript=False,
            )
        except _Integrity as error:
            return dict(
                _damaged(error, "gene_mapping", GNOMAD_API_URL), query=_echo(query)
            )
        return _success(
            _assessed(
                query,
                provenance,
                document,
                _TABLE_METHOD,
                checks,
                raw_rows,
                region,
                oe,
                row["region_oe"],
                {
                    "dataset": "gnomad_mcr",
                    "version": "4.1.1",
                    "metric": "regional_missense_oe",
                    "region_id": (
                        "gnomad_v4.1.1_non_outlier_mcrs:"
                        f"{row['transcript']}:{region['chrom']}:"
                        f"{region['start']}-{region['end']}"
                    ),
                    "url": table["url"],
                    # The table publishes the stable ID without a version.
                    "transcript": row["transcript"],
                    "assembly": "GRCh38",
                    "chrom": region["chrom"],
                    "start": region["start"],
                    "end": region["end"],
                    "region_count": count,
                },
                warnings=_coverage_warning(row),
            )
        )

    def _absent_from_non_outlier(
        self, query: Dict[str, Any], position: int
    ) -> Dict[str, Any]:
        """Classify a transcript the non-outlier table does not hold."""
        table, obtained, failure = _load_table(
            self._session, MCR_TABLES["all"], "outlier_table"
        )
        if failure is not None:
            return dict(failure, query=_echo(query))
        rows = _transcript_rows(
            table, query["transcript_id"], query["transcript_version"]
        )
        if not rows:
            return _success(
                _data(
                    query,
                    "no_region",
                    "transcript_absent",
                    _table_provenance(table, "all", obtained),
                )
            )
        candidates = _holding(rows, position, "region_start", "region_end")
        provenance = _table_provenance(table, "all", obtained)
        if not candidates:
            return _success(
                _data(
                    query,
                    "no_region",
                    "position_outside_regions",
                    provenance,
                    notes=[
                        "The transcript has outlier MCR regions and is absent "
                        "from the published non-outlier table; no published "
                        "region covers this base."
                    ],
                )
            )
        return _success(
            _data(
                query,
                "outlier_only",
                "transcript_has_outlier_regions",
                provenance,
                rows=[_raw_row(row) for row in candidates],
                region=_region(
                    candidates[0]["chr"],
                    int(candidates[0]["region_start"]),
                    int(candidates[0]["region_end"]),
                ),
                warnings=[
                    "The transcript has outlier MCR regions and is absent from "
                    "the published non-outlier table. Its published row is "
                    "reported, but its regional OE is not supplied for "
                    "assessment."
                ],
                notes=_overlap_note(candidates),
            )
        )

    # ── gnomAD 2.1.1: the provider's gene-level record ──
    def _from_graphql(self, query: Dict[str, Any]) -> Dict[str, Any]:
        position = query["position"]
        try:
            document, obtained, failure = _fetch_gene(
                self._graphql, query["gene"], "GRCh37"
            )
            if failure is not None:
                return dict(failure, component="rmc_source", query=_echo(query))
            gene_id = document.get("gene_id") if document is not None else None
            gene_page = (
                f"https://gnomad.broadinstitute.org/gene/{gene_id}?dataset=gnomad_r2_1"
                if gene_id
                else GNOMAD_API_URL
            )
            provenance = {
                "release": "2.1.1",
                "assembly": "GRCh37",
                "source": {
                    "kind": "graphql",
                    "url": gene_page,
                    "api_url": GNOMAD_API_URL,
                    "table": None,
                    "field_path": "Gene.gnomad_v2_regional_missense_constraint",
                    "schema_url": PROVIDER_SCHEMA_URL,
                    "generation": None,
                    "md5": None,
                    "sha256": None,
                    "size": None,
                    "integrity": "not_applicable",
                    "matches_inspected_snapshot": None,
                },
                "coordinate_convention": _GRAPHQL_COORDINATES,
                "retrieved_at": _utcnow(),
                "cache": {"table": "not_used", "gene": obtained},
            }
            if document is None:
                return _success(_data(query, "no_region", "gene_not_found", provenance))
            record = document.get("gnomad_v2_regional_missense_constraint")
            if not isinstance(record, dict) or record.get("regions") is None:
                return _success(
                    _data(query, "no_region", "rmc_not_available", provenance)
                )
            if record.get("has_no_rmc_evidence") is True:
                # The browser draws a gene-level OE here. This tool does not.
                return _success(
                    _data(query, "no_region", "no_rmc_evidence", provenance)
                )
            if record.get("passed_qc") is not True:
                return _success(
                    _data(query, "no_region", "rmc_not_available", provenance)
                )
            regions = record["regions"]
            if not isinstance(regions, list) or not all(
                isinstance(item, dict) for item in regions
            ):
                raise _Integrity(
                    "The provider's v2 regional record for "
                    f"{query['gene']} has a regions field that is not a list "
                    "of regions.",
                    "a list of GnomadV2RegionalMissenseConstraintRegion",
                    type(regions).__name__,
                )
            if not regions:
                return _success(
                    _data(query, "no_region", "no_rmc_evidence", provenance)
                )
            candidates = []
            for index, item in enumerate(regions):
                start, stop = item.get("start"), item.get("stop")
                if type(start) is not int or type(stop) is not int:
                    raise _Integrity(
                        "The provider's v2 regional record for "
                        f"{query['gene']} has region {index} with boundaries "
                        f"{start!r}-{stop!r} that are not integers.",
                        "integer start and stop",
                        [start, stop],
                    )
                if start <= position <= stop:
                    candidates.append((index, item))
            if not candidates:
                return _success(
                    _data(query, "no_region", "position_outside_regions", provenance)
                )
            if len(candidates) > 1:
                held = [item for _, item in candidates]
                return _success(
                    _data(
                        query,
                        "ambiguous",
                        "overlapping_regions",
                        provenance,
                        rows=held,
                        notes=_overlap_note(held),
                    )
                )
            index, item = candidates[0]
            region = _region(item.get("chrom"), item["start"], item["stop"])
            checks = _mapping_checks(
                query,
                document,
                item.get("chrom"),
                item["start"],
                item["stop"],
                (
                    f"{GNOMAD_API_URL} Gene.gnomad_v2_regional_missense_constraint"
                    f".regions[{index}]"
                ),
                bound_transcript=True,
            )
            raw = item.get("obs_exp")
            if raw is None:
                return _success(
                    _assessed(
                        query,
                        provenance,
                        document,
                        _GRAPHQL_METHOD,
                        checks,
                        [item],
                        region,
                        None,
                        None,
                        None,
                        reason="oe_not_supplied",
                        notes=[
                            "The provider publishes no observed/expected ratio "
                            "for this region. Nothing was derived from its "
                            "observed and expected counts."
                        ],
                    )
                )
            oe = _published_number(
                raw, f"for {query['gene']}", "obs_exp", as_text=False
            )
            return _success(
                _assessed(
                    query,
                    provenance,
                    document,
                    _GRAPHQL_METHOD,
                    checks,
                    [item],
                    region,
                    oe,
                    raw,
                    {
                        "dataset": "gnomad_mcr",
                        "version": "2.1.1",
                        "metric": "regional_missense_oe",
                        "region_id": (
                            "gnomad_v2_regional_missense_constraint:"
                            f"{gene_id}:{region['chrom']}:"
                            f"{region['start']}-{region['end']}"
                        ),
                        "url": gene_page,
                        # Published without a version; none is added.
                        "transcript": document.get("canonical_transcript_id"),
                        "assembly": "GRCh37",
                        "chrom": region["chrom"],
                        "start": region["start"],
                        "end": region["end"],
                        "region_count": len(regions),
                    },
                )
            )
        except _Integrity as error:
            return dict(
                _damaged(error, "rmc_source", GNOMAD_API_URL), query=_echo(query)
            )
