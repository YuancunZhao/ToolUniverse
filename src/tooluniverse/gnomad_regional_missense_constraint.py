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
from the variant to the source is verified by the annotation the source was
built on. The two releases are proved differently and never stand in for
each other:

* 4.1.1 was built on NCBI's MANE Select v0.95, so that release decides. Its
  summary pairs the gene with the versioned transcript, its status and its
  chromosome; its same-release GTF places the base in a coding exon of that
  transcript; and one published region holds the base. The provider's current
  gene model is reported in its own ``current_model`` block and decides
  nothing: it was not the record the table was built on. A transcript the
  release's summary does not hold -- the paper's Ensembl-canonical fallback,
  about four percent of the table -- stays ``mapping_unverified`` until the
  caller supplies that exact model.
* 2.1.1 is verified against the provider's GRCh37 gene model, which carries
  the record: the symbol, the canonical transcript the record is bound to
  and its version, the chromosome, a coding base and exactly one region.

In both cases a withheld mapping delivers the row and withholds the payload.

Failures are errors, never empty successes. A transient failure returns
``status: "error"`` so that neither this module nor the framework caches it,
and nothing is written to any cache until a table has passed verification.
"""

import base64
import csv
import gzip
import hashlib
import io
import math
import os
import re
import threading
import time
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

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
# The 4.1.1 tables name a transcript by its unversioned Ensembl ID and were
# built on the annotation of their own day. NCBI still publishes that
# annotation, MANE Select v0.95, as two objects, and a transcript is tied to a
# gene only through them: the summary pairs the gene with the versioned
# transcript, and the same release's GTF gives its coding model. Each is pinned
# by the digest and length of the official download of 2026-12-07, so a stored
# copy that hashes to its pin is that object and needs no request.
MANE_NAME = "NCBI MANE Select v0.95"
_MANE_RELEASE = "https://ftp.ncbi.nlm.nih.gov/refseq/MANE/MANE_human/release_0.95/"
MANE_SOURCES = {
    "summary": _MANE_RELEASE + "MANE.GRCh38.v0.95.summary.txt.gz",
    "gtf": _MANE_RELEASE + "MANE.GRCh38.v0.95.select_ensembl_genomic.gtf.gz",
}
# Names the releases this one was built from: MANE 0.95, RefSeq 109.20210514
# and Ensembl 105.
MANE_VERSIONS_URL = _MANE_RELEASE + "README_versions.txt"
PINNED_MANE = {
    "summary": {
        "url": MANE_SOURCES["summary"],
        "sha256": "0fcd097f0facfbedb00d559a015bf440e2d23e0a1ad2e4c6bcea72371e701ddd",
        "size": 1064795,
        "max_bytes": 4 * 1024 * 1024,
        "text_cap": 32 * 1024 * 1024,
    },
    "gtf": {
        "url": MANE_SOURCES["gtf"],
        "sha256": "2a28eb97c7977b36957ac2b009d9987ccaabf30c0f0628492322650c66852bf8",
        "size": 7353338,
        "max_bytes": 16 * 1024 * 1024,
        "text_cap": 512 * 1024 * 1024,
    },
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
# The provider's current gene model is asked once, briefly, for 4.1.1: it
# corroborates and never decides, so it must not sit through the family's
# retry waits.
MCR_CORROBORATION_TIMEOUT_SECONDS = 10.0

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
# asserts. The version is checked against the record's own annotation; it is
# never filled in.
_TRANSCRIPT = re.compile(r"(ENST[0-9]+)\.([1-9][0-9]*)")
_CHROMOSOME = re.compile(r"(?:chr([1-9]|1[0-9]|2[0-2]|X|Y)|([1-9]|1[0-9]|2[0-2]|X|Y))")
_TRANSIENT = (requests.exceptions.ConnectionError, requests.exceptions.Timeout)
_TRUTHY = {"true", "1", "yes"}

_LOCK = threading.Lock()
# url -> the verified table; (symbol, assembly) -> (when, gene document);
# name -> (how obtained, the parsed release-pinned object).
_TABLES: Dict[str, Dict[str, Any]] = {}
_GENES: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}
_MANE: Dict[str, Tuple[str, Dict[str, Any]]] = {}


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
        _MANE.clear()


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
            "verified against the annotation the record was built on and is "
            "never assigned here"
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
    table: Dict[str, Any],
    name: str,
    obtained: str,
    gene: str = "not_used",
    mane: str = "not_used",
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
        "cache": {"table": obtained, "mane": mane, "gene": gene},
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


# ── the release-pinned transcript model ─────────────────────────────────────

_MANE_SUMMARY_COLUMNS = (
    "#NCBI_GeneID",
    "Ensembl_Gene",
    "HGNC_ID",
    "symbol",
    "name",
    "RefSeq_nuc",
    "RefSeq_prot",
    "Ensembl_nuc",
    "Ensembl_prot",
    "MANE_status",
    "GRCh38_chr",
    "chr_start",
    "chr_end",
    "chr_strand",
)
_MANE_DIRECTORY = "mane_v0.95"
_VERSIONED_TRANSCRIPT = re.compile(r"ENST[0-9]+\.[1-9][0-9]*")
_GTF_ATTRIBUTE = re.compile(r'([A-Za-z_0-9]+) "([^"]*)"')


def _pinned_file(name: str) -> Path:
    """Where a copy of a pinned object is kept: under its release and its digest."""
    pin = PINNED_MANE[name]
    stem = Path(pin["url"]).name.removesuffix(".gz")
    return _cache_dir() / "4.1.1" / _MANE_DIRECTORY / f"{stem}.{pin['sha256']}.gz"


def _pinned_lines(body: bytes, name: str) -> Iterator[str]:
    """The object's lines, decompressed no further than a bound above its size."""
    pin = PINNED_MANE[name]
    seen = 0
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(body)) as handle:
            for raw in handle:
                seen += len(raw)
                if seen > pin["text_cap"]:
                    raise _Integrity(
                        f"The release-pinned object {pin['url']} expands beyond "
                        f"{pin['text_cap']} bytes.",
                        f"at most {pin['text_cap']} bytes",
                        "more",
                    )
                yield raw.decode("utf-8")
    except (OSError, EOFError, ValueError, zlib.error) as error:
        raise _Integrity(
            f"The release-pinned object {pin['url']} is not the gzip text it "
            f"publishes: {error!r}.",
            "a gzip object of text",
            type(error).__name__,
        ) from error


def _parse_mane_summary(body: bytes) -> Dict[str, Dict[str, str]]:
    """The release's rows, by the stable Ensembl ID of each transcript."""
    url = MANE_SOURCES["summary"]
    lines = iter(_pinned_lines(body, "summary"))
    header = next(lines, "").rstrip("\r\n").split("\t")
    if len(header) != len(_MANE_SUMMARY_COLUMNS) or set(header) != set(
        _MANE_SUMMARY_COLUMNS
    ):
        missing = sorted(set(_MANE_SUMMARY_COLUMNS) - set(header))
        raise _Integrity(
            f"The NCBI MANE v0.95 summary {url} does not open with the fourteen "
            f"published columns; missing or renamed: {missing}.",
            list(_MANE_SUMMARY_COLUMNS),
            header,
        )
    rows: Dict[str, Dict[str, str]] = {}
    for number, line in enumerate(lines, 2):
        if not line.strip():
            continue
        fields = line.rstrip("\r\n").split("\t")
        if len(fields) != len(header):
            raise _Integrity(
                f"Line {number} of the NCBI MANE v0.95 summary {url} has "
                f"{len(fields)} fields.",
                len(header),
                len(fields),
            )
        row = dict(zip(header, fields))
        versioned = row["Ensembl_nuc"]
        if _VERSIONED_TRANSCRIPT.fullmatch(versioned) is None:
            raise _Integrity(
                f"Line {number} of the NCBI MANE v0.95 summary {url} names the "
                f"transcript {versioned!r}, which is not a versioned Ensembl "
                "transcript.",
                "a versioned Ensembl transcript",
                versioned,
            )
        stable = versioned.split(".")[0]
        if stable in rows:
            raise _Integrity(
                f"The NCBI MANE v0.95 summary {url} names {stable} on more than "
                f"one row: {rows[stable]['Ensembl_nuc']} and {versioned}.",
                "one row per transcript",
                [rows[stable]["Ensembl_nuc"], versioned],
            )
        rows[stable] = row
    if not rows:
        raise _Integrity(
            f"The NCBI MANE v0.95 summary {url} holds no rows.",
            "a summary of transcripts",
            "no rows",
        )
    return rows


def _parse_mane_gtf(body: bytes) -> Dict[str, Dict[str, Any]]:
    """The release's transcript records by versioned ID, each with its coding model."""
    url = MANE_SOURCES["gtf"]
    model: Dict[str, Dict[str, Any]] = {}
    for number, line in enumerate(_pinned_lines(body, "gtf"), 1):
        if line.startswith("#") or (
            "\tCDS\t" not in line and "\ttranscript\t" not in line
        ):
            continue
        fields = line.rstrip("\r\n").split("\t")
        if len(fields) != 9:
            raise _Integrity(
                f"Line {number} of the NCBI MANE v0.95 GTF {url} has "
                f"{len(fields)} fields.",
                9,
                len(fields),
            )
        attributes = dict(_GTF_ATTRIBUTE.findall(fields[8]))
        versioned = attributes.get("transcript_id")
        if not versioned:
            raise _Integrity(
                f"Line {number} of the NCBI MANE v0.95 GTF {url} names no transcript.",
                'a transcript_id "..." attribute',
                fields[8][:160],
            )
        entry = model.setdefault(
            versioned,
            {
                "transcript_id": versioned,
                "cds": [],
                "gene_id": None,
                "gene_name": None,
                "chrom": fields[0],
                "strand": fields[6],
                "start": None,
                "end": None,
            },
        )
        try:
            start, end = int(fields[3]), int(fields[4])
        except ValueError as error:
            raise _Integrity(
                f"Line {number} of the NCBI MANE v0.95 GTF {url} has boundaries "
                f"{fields[3]!r}-{fields[4]!r} that are not integers.",
                "integer boundaries",
                [fields[3], fields[4]],
            ) from error
        if start > end:
            raise _Integrity(
                f"Line {number} of the NCBI MANE v0.95 GTF {url} has the "
                f"reversed interval {start}-{end}.",
                "start <= end",
                [start, end],
            )
        if fields[2] == "CDS":
            entry["cds"].append((start, end))
        else:
            entry.update(
                gene_id=attributes.get("gene_id"),
                gene_name=attributes.get("gene_name"),
                start=start,
                end=end,
            )
    for entry in model.values():
        entry["cds"].sort()
    if not model:
        raise _Integrity(
            f"The NCBI MANE v0.95 GTF {url} holds no transcript records.",
            "transcript and CDS records",
            "no records",
        )
    return model


def _stored_pinned(name: str) -> Optional[bytes]:
    """A copy on disk from an earlier run, trusted only while it matches its pin.

    The pin is a digest of the official object, so a copy that matches is that
    object and needs no request. One that does not is not kept.
    """
    if not _env_flag("TOOLUNIVERSE_CACHE_PERSIST"):
        return None
    pin = PINNED_MANE[name]
    path = _pinned_file(name)
    try:
        body = path.read_bytes()
    except OSError:
        return None
    if len(body) == pin["size"] and hashlib.sha256(body).hexdigest() == pin["sha256"]:
        return body
    try:
        path.unlink()
    except OSError:
        pass
    return None


def _store_pinned(name: str, body: bytes) -> None:
    """Keep a verified object under its digest; drop copies of other digests."""
    if not _env_flag("TOOLUNIVERSE_CACHE_PERSIST"):
        return
    path = _pinned_file(name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        staging = path.with_name(path.name + ".part")
        staging.write_bytes(body)
        staging.replace(path)
        stem = Path(PINNED_MANE[name]["url"]).name.removesuffix(".gz")
        for other in path.parent.glob(f"{stem}.*.gz"):
            if other != path:
                other.unlink()
    except OSError:
        # A read-only home is common. The verified object in memory still serves.
        return


def _download_pinned(
    session: requests.Session, name: str, component: str
) -> Tuple[Optional[bytes], Optional[Dict[str, Any]]]:
    """Fetch a pinned object within a bound: ``(body, None)`` or ``(None, failure)``."""
    url, pin = MANE_SOURCES[name], PINNED_MANE[name]
    response, retry = _bounded_get(session, url, {})
    if isinstance(response, BaseException):
        return None, _unavailable(url, component, response, None, retry)
    status = getattr(response, "status_code", None)
    try:
        if status != 200:
            return None, _unavailable(url, component, None, status, retry, response)
        chunks, total = [], 0
        for chunk in response.iter_content(chunk_size=1 << 16):
            total += len(chunk)
            if total > pin["max_bytes"]:
                raise _Integrity(
                    f"The release-pinned object {url} is larger than the "
                    f"{pin['max_bytes']}-byte bound and was not read.",
                    f"at most {pin['max_bytes']} bytes",
                    "a larger object",
                )
            chunks.append(chunk)
        return b"".join(chunks), None
    except _Integrity as error:
        return None, _damaged(error, component, url)
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            close()


def _load_pinned(
    session: requests.Session, name: str, component: str
) -> Tuple[Optional[Dict[str, Any]], str, Optional[Dict[str, Any]]]:
    """Return the parsed release-pinned object, how it was obtained, and a failure.

    Nothing is read from a body until its length and its SHA-256 are the pinned
    ones, and nothing reaches memory or disk before it has parsed.
    """
    url, pin = MANE_SOURCES[name], PINNED_MANE[name]
    with _LOCK:
        remembered = (
            _MANE.get(name) if _env_flag("TOOLUNIVERSE_CACHE_ENABLED") else None
        )
    if remembered is not None:
        return remembered[1], remembered[0], None
    body = _stored_pinned(name)
    obtained = "hit"
    if body is None:
        body, failure = _download_pinned(session, name, component)
        if failure is not None:
            return None, "not_used", failure
        obtained = "miss"
    if len(body) != pin["size"]:
        return (
            None,
            "not_used",
            _damaged(
                _Integrity(
                    f"The release-pinned MANE v0.95 object {url} arrived as "
                    f"{len(body)} bytes; the release pinned on 2026-12-07 is "
                    f"{pin['size']} bytes. The body was discarded unread.",
                    pin["size"],
                    len(body),
                ),
                component,
                url,
            ),
        )
    digest = hashlib.sha256(body).hexdigest()
    if digest != pin["sha256"]:
        return (
            None,
            "not_used",
            _damaged(
                _Integrity(
                    f"The release-pinned MANE v0.95 object {url} failed its "
                    f"SHA-256 check: the download hashes to {digest} but the "
                    f"release pinned on 2026-12-07 is {pin['sha256']}. The body "
                    "was discarded unread.",
                    pin["sha256"],
                    digest,
                ),
                component,
                url,
            ),
        )
    try:
        parsed = (
            _parse_mane_summary(body) if name == "summary" else _parse_mane_gtf(body)
        )
    except _Integrity as error:
        return None, "not_used", _damaged(error, component, url)
    if _env_flag("TOOLUNIVERSE_CACHE_ENABLED"):
        with _LOCK:
            _MANE[name] = (obtained, parsed)
        # Nothing reaches disk unless both the cache and persistence are on.
        if obtained == "miss":
            _store_pinned(name, body)
    return parsed, obtained, None


def _add_check(
    checks: List[Dict[str, Any]],
    name: str,
    expected: Any,
    received: Any,
    source: str,
    passed: Optional[bool] = None,
) -> None:
    checks.append(
        {
            "name": name,
            "expected": expected,
            "received": received,
            "source": source,
            "passed": (expected == received) if passed is None else passed,
        }
    )


def _pinned_int(text: str, column: str, url: str) -> int:
    try:
        return int(text)
    except ValueError as error:
        raise _Integrity(
            f"The NCBI MANE v0.95 summary {url} publishes {column} {text!r}, "
            "which is not an integer.",
            "an integer",
            text,
        ) from error


def _pinned_checks(
    query: Dict[str, Any],
    row: Dict[str, str],
    region: Dict[str, Any],
    summary_row: Optional[Dict[str, str]],
    entry: Optional[Dict[str, Any]],
    region_source: str,
) -> List[Dict[str, Any]]:
    """Each comparison the 4.1.1 mapping rests on, with both values and its source.

    Every check reads the table, the release-pinned summary or the same
    release's GTF. Only the queried base has to be coding: a region is a
    genomic interval and may span introns.
    """
    gene, chrom, position = query["gene"], query["chrom"], query["position"]
    versioned, version = query["transcript"], query["transcript_version"]
    summary_url, gtf_url = MANE_SOURCES["summary"], MANE_SOURCES["gtf"]
    checks: List[Dict[str, Any]] = []
    if summary_row is None:
        _add_check(
            checks,
            "transcript_in_mane_v0_95",
            versioned,
            None,
            f"{summary_url} (column Ensembl_nuc)",
        )
        return checks
    column = f"{summary_url} (column "
    released = summary_row["Ensembl_nuc"]
    _add_check(checks, "gene_symbol", gene, summary_row["symbol"], column + "symbol)")
    # The row was found by the stable ID, so the version is what is left to agree.
    _add_check(
        checks,
        "transcript_version",
        version,
        released.split(".")[1],
        column + "Ensembl_nuc)",
    )
    _add_check(
        checks,
        "mane_status",
        "MANE Select",
        summary_row["MANE_status"],
        column + "MANE_status)",
    )
    _add_check(
        checks,
        "transcript_chrom",
        chrom,
        "chr" + summary_row["GRCh38_chr"],
        column + "GRCh38_chr)",
    )
    span = {
        "start": _pinned_int(summary_row["chr_start"], "chr_start", summary_url),
        "end": _pinned_int(summary_row["chr_end"], "chr_end", summary_url),
    }
    _add_check(
        checks,
        "position_in_transcript",
        position,
        span,
        column + "chr_start/chr_end)",
        span["start"] <= position <= span["end"],
    )
    interval = {"start": region["start"], "end": region["end"]}
    _add_check(
        checks, "region_chrom", chrom, _chromosome_label(row["chr"]), region_source
    )
    _add_check(checks, "position_in_region", position, interval, region_source, True)
    if entry is None:
        _add_check(
            checks,
            "cds_model",
            released,
            None,
            f"{gtf_url} (transcript_id)",
        )
        _add_check(
            checks,
            "gtf_gene",
            summary_row["Ensembl_Gene"],
            None,
            f"{gtf_url} (gene_id)",
        )
        _add_check(
            checks, "coding_position", position, None, f"{gtf_url} (CDS of {released})"
        )
        _add_check(
            checks,
            "region_within_transcript",
            interval,
            None,
            f"{gtf_url} (transcript {released})",
        )
        return checks
    _add_check(
        checks,
        "cds_model",
        released,
        entry["transcript_id"],
        f"{gtf_url} (transcript_id)",
    )
    _add_check(
        checks,
        "gtf_gene",
        summary_row["Ensembl_Gene"],
        entry["gene_id"],
        f"{gtf_url} (gene_id of {released})",
    )
    cds = next(
        (bounds for bounds in entry["cds"] if bounds[0] <= position <= bounds[1]),
        None,
    )
    _add_check(
        checks,
        "coding_position",
        position,
        {"start": cds[0], "end": cds[1]} if cds else None,
        f"{gtf_url} (CDS of {released})",
        cds is not None,
    )
    _add_check(
        checks,
        "region_within_transcript",
        interval,
        {"start": entry["start"], "end": entry["end"]},
        f"{gtf_url} (transcript {released})",
        entry["start"] <= interval["start"] <= interval["end"] <= entry["end"],
    )
    return checks


def _historical_block(
    summary_row: Optional[Dict[str, str]], entry: Optional[Dict[str, Any]]
) -> Dict[str, Any]:
    """What the release-pinned objects say, kept apart from the checks and the current model."""
    summary_pin, gtf_pin = PINNED_MANE["summary"], PINNED_MANE["gtf"]
    block: Dict[str, Any] = {
        "name": MANE_NAME,
        "versions_url": MANE_VERSIONS_URL,
        "summary": {
            "url": summary_pin["url"],
            "sha256": summary_pin["sha256"],
            "bytes": summary_pin["size"],
        },
        "gtf": None,
        "ncbi_gene_id": None,
        "ensembl_gene": None,
        "hgnc_id": None,
        "symbol": None,
        "ensembl_nuc": None,
        "refseq_nuc": None,
        "mane_status": None,
        "chrom": None,
        "start": None,
        "end": None,
        "strand": None,
        "gtf_gene_id": None,
        "gtf_gene_name": None,
        "cds": [],
    }
    if summary_row is not None:
        block.update(
            ncbi_gene_id=summary_row["#NCBI_GeneID"],
            ensembl_gene=summary_row["Ensembl_Gene"],
            hgnc_id=summary_row["HGNC_ID"],
            symbol=summary_row["symbol"],
            ensembl_nuc=summary_row["Ensembl_nuc"],
            refseq_nuc=summary_row["RefSeq_nuc"],
            mane_status=summary_row["MANE_status"],
            chrom="chr" + summary_row["GRCh38_chr"],
            start=_pinned_int(
                summary_row["chr_start"], "chr_start", MANE_SOURCES["summary"]
            ),
            end=_pinned_int(summary_row["chr_end"], "chr_end", MANE_SOURCES["summary"]),
            strand=summary_row["chr_strand"],
        )
    if entry is not None:
        block.update(
            gtf={
                "url": gtf_pin["url"],
                "sha256": gtf_pin["sha256"],
                "bytes": gtf_pin["size"],
            },
            gtf_gene_id=entry["gene_id"],
            gtf_gene_name=entry["gene_name"],
            cds=[[start, end] for start, end in entry["cds"]],
        )
    return block


# ── the provider's gene model ───────────────────────────────────────────────


def _fetch_gene(
    client: gnomADGraphQLTool, gene: str, assembly: str, required: bool = True
) -> Tuple[Optional[Dict[str, Any]], str, Optional[Dict[str, Any]]]:
    """Return the provider's gene document, how it was obtained, and a failure.

    A ``None`` document with no failure is an answer, not an error: the
    browser returns a null ``gene`` field with HTTP 200 for a symbol it does
    not hold on that assembly, which the shared client reports as an empty
    response. A lookup that is not ``required`` says so in its failure.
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
                "empty result"
                + (
                    "; the regional record cannot be verified without it"
                    if required
                    else ""
                )
                + ". Retry, and if it persists report the tool name and arguments.",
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


def _graphql_provider(document: Dict[str, Any], assembly: str) -> Dict[str, Any]:
    """The identity the provider's gene document gives a record."""
    return {
        "api_url": GNOMAD_API_URL,
        "reference_genome": assembly,
        "gene_id": document.get("gene_id"),
        "gene_version": document.get("gene_version"),
        "gene_symbol": document.get("symbol"),
        "canonical_transcript_id": document.get("canonical_transcript_id"),
    }


def _mapping_block(
    provider: Optional[Dict[str, Any]],
    method: Optional[str],
    checks: Optional[List[Dict[str, Any]]],
    historical: Optional[Dict[str, Any]],
    current_model: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """The checks that decided, the release-pinned evidence and the current model.

    The three are kept apart: ``checks`` are what eligibility rests on,
    ``historical`` is the release-pinned evidence they read, and
    ``current_model`` is the provider's model of today, which is reported and
    decides nothing.
    """
    if checks is None:
        return {
            "status": "not_evaluated",
            "method": None,
            "provider": None,
            "checks": [],
            "historical": None,
            "current_model": None,
        }
    return {
        "status": "verified"
        if all(item["passed"] for item in checks)
        else "unverified",
        "method": method,
        "provider": provider,
        "checks": checks,
        "historical": historical,
        "current_model": current_model,
    }


def _data(
    query: Dict[str, Any],
    status: str,
    reason: str,
    provenance: Dict[str, Any],
    *,
    mapping: Optional[List[Dict[str, Any]]] = None,
    method: Optional[str] = None,
    provider: Optional[Dict[str, Any]] = None,
    historical: Optional[Dict[str, Any]] = None,
    current_model: Optional[Dict[str, Any]] = None,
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
        "mapping": _mapping_block(provider, method, mapping, historical, current_model),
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
    "The table was built on NCBI's MANE Select v0.95 annotation, so that "
    "release decides: its summary pairs the gene with the versioned transcript "
    "and places it on the chromosome, its same-release GTF places the base in "
    "a coding exon, and one published region holds the base. The provider's "
    "current gene model is reported beside them and decides nothing."
)
_GRAPHQL_METHOD = (
    "The provider publishes the v2 record on the gene, and its pipeline "
    "attaches it to the gene's Ensembl canonical transcript on GRCh37. The "
    "gene model confirms the symbol, that transcript and its version, the "
    "chromosome, that the base is in a coding exon, and that one region "
    "holds the base."
)


def _corroborate(
    client: gnomADGraphQLTool, query: Dict[str, Any]
) -> Tuple[Dict[str, Any], List[str], str]:
    """Ask the provider's current gene model once. It is reported and decides nothing.

    Returns the ``current_model`` block, any warning it raises, and how the
    gene document was obtained. A model that cannot be read is ``unavailable``
    and costs the answer nothing.
    """
    gene, chrom, position = query["gene"], query["chrom"], query["position"]
    base, version = query["transcript_id"], query["transcript_version"]
    block: Dict[str, Any] = {
        "status": "unavailable",
        "api_url": GNOMAD_API_URL,
        "provider": None,
        "checks": [],
        "error": None,
    }
    document, obtained, failure = _fetch_gene(client, gene, "GRCh38", required=False)
    if failure is not None:
        block["error"] = (
            "The provider's current gene model could not be read "
            f"({failure.get('error_code') or failure.get('status_code')}). It "
            "corroborates only: the release-pinned mapping stands on its own."
        )
        return block, [], "unavailable"
    if document is None:
        block["error"] = (
            f"The provider holds no gene of the symbol {gene} on GRCh38. It "
            "corroborates only: the release-pinned mapping stands on its own."
        )
        return block, [], obtained
    model = f"{GNOMAD_API_URL} gene(gene_symbol={gene!r}, reference_genome='GRCh38')"
    checks: List[Dict[str, Any]] = []
    try:
        transcripts = _transcripts(document)
        _add_check(
            checks,
            "current_gene_symbol",
            gene,
            document.get("symbol"),
            model + ".symbol",
        )
        transcript = next(
            (entry for entry in transcripts if entry.get("transcript_id") == base),
            None,
        )
        _add_check(
            checks,
            "current_transcript_in_gene",
            base,
            transcript.get("transcript_id") if transcript else None,
            model + ".transcripts.transcript_id",
        )
        published = transcript.get("transcript_version") if transcript else None
        _add_check(
            checks,
            "current_transcript_version",
            version,
            str(published) if published is not None else None,
            model + ".transcripts.transcript_version",
        )
        _add_check(
            checks,
            "current_transcript_chrom",
            chrom,
            _chromosome_label(transcript.get("chrom")) if transcript else None,
            model + ".transcripts.chrom",
        )
        exon = _coding_exon(transcript, position) if transcript else None
        _add_check(
            checks,
            "current_coding_position",
            position,
            {"start": exon["start"], "end": exon["stop"]} if exon else None,
            model + ".transcripts.exons",
            exon is not None,
        )
    except _Integrity as error:
        block.update(
            checks=checks,
            error=f"The provider's current gene model is not as published: {error}",
        )
        return block, [], obtained
    failed = [item["name"] for item in checks if not item["passed"]]
    block.update(provider=_graphql_provider(document, "GRCh38"), checks=checks)
    if not failed:
        block["status"] = "agrees"
        return block, [], obtained
    block["status"] = "differs"
    return (
        block,
        [
            "The provider's current gene model differs from the release-pinned "
            f"mapping in: {', '.join(failed)}. The table was built on {MANE_NAME}, "
            "which decides; the current model is reported for information and "
            "changes nothing."
        ],
        obtained,
    )


def _assessed(
    query: Dict[str, Any],
    provenance: Dict[str, Any],
    provider: Optional[Dict[str, Any]],
    method: str,
    checks: List[Dict[str, Any]],
    rows: List[Any],
    region: Dict[str, Any],
    oe: Optional[float],
    oe_raw: Any,
    oe_source: Optional[Dict[str, Any]],
    *,
    reason: str = "region_matched",
    historical: Optional[Dict[str, Any]] = None,
    current_model: Optional[Dict[str, Any]] = None,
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
            provider=provider,
            historical=historical,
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
        provider=provider,
        historical=historical,
        current_model=current_model,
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
        # The current gene model only corroborates a 4.1.1 mapping, so it gets
        # one attempt inside its own short budget and never delays the answer.
        self._corroborator = gnomADGraphQLTool({"name": TOOL_NAME, "fields": {}})
        self._corroborator.max_attempts = 1
        self._corroborator.timeout = MCR_CORROBORATION_TIMEOUT_SECONDS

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
        # The table names only a stable transcript ID. The release it was built
        # on -- NCBI's MANE Select v0.95 -- is what ties that transcript to the
        # gene, its version and a coding base. The row was read before the
        # model, so every failure below still discloses it.
        region_source = f"{table['url']} (row of {row['transcript']})"
        summary, summary_obtained, failure = _load_pinned(
            self._session, "summary", "mane_summary"
        )
        if failure is not None:
            return dict(failure, query=_echo(query), rows=raw_rows)
        provenance["cache"]["mane"] = summary_obtained
        summary_row = summary.get(query["transcript_id"])
        if summary_row is None:
            # The paper falls back to the Ensembl canonical transcript for the
            # rest. This release's summary does not hold it, and nothing else
            # published ties it to the gene, so the row is not assessed.
            return _success(
                _data(
                    query,
                    "mapping_unverified",
                    "transcript_not_in_mane_v0_95",
                    provenance,
                    mapping=_pinned_checks(
                        query, row, region, None, None, region_source
                    ),
                    method=_TABLE_METHOD,
                    historical=_historical_block(None, None),
                    rows=raw_rows,
                    region=region,
                    notes=[
                        f"The table publishes {query['transcript_id']} without a "
                        "gene, and the release it was built on does not pair it "
                        "with one: it is not a MANE Select v0.95 transcript. The "
                        "published row is delivered for review and its OE is "
                        "withheld.",
                        "To verify this mapping the caller must supply the exact "
                        "transcript assignment the table used -- the GENCODE v39 "
                        "model as VEP v105 applied it to gnomAD 4.1.1 -- showing "
                        "this gene, this transcript version and that the base is "
                        "coding in it. The provider's current gene model is not "
                        "that record and is not consulted for this row.",
                    ],
                )
            )
        model, gtf_obtained, failure = _load_pinned(self._session, "gtf", "mane_gtf")
        if failure is not None:
            return dict(failure, query=_echo(query), rows=raw_rows)
        provenance["cache"]["mane"] = (
            "miss" if "miss" in (summary_obtained, gtf_obtained) else "hit"
        )
        try:
            checks = _pinned_checks(
                query,
                row,
                region,
                summary_row,
                model.get(summary_row["Ensembl_nuc"]),
                region_source,
            )
            historical = _historical_block(
                summary_row, model.get(summary_row["Ensembl_nuc"])
            )
        except _Integrity as error:
            return dict(
                _damaged(error, "mane_summary", MANE_SOURCES["summary"]),
                query=_echo(query),
                rows=raw_rows,
            )
        if not all(item["passed"] for item in checks):
            return _success(
                _assessed(
                    query,
                    provenance,
                    None,
                    _TABLE_METHOD,
                    checks,
                    raw_rows,
                    region,
                    oe,
                    row["region_oe"],
                    None,
                    historical=historical,
                )
            )
        # Eligibility is settled. The provider's current model is asked once,
        # reported beside the pinned evidence, and changes nothing either way.
        current_model, warnings, gene_obtained = _corroborate(self._corroborator, query)
        provenance["cache"]["gene"] = gene_obtained
        return _success(
            _assessed(
                query,
                provenance,
                None,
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
                historical=historical,
                current_model=current_model,
                warnings=_coverage_warning(row) + warnings,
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
                "cache": {"table": "not_used", "mane": "not_used", "gene": obtained},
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
                        _graphql_provider(document, "GRCh37"),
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
                    _graphql_provider(document, "GRCh37"),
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
