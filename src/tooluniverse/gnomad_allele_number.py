"""Auditable all-sites allele numbers for gnomAD v4.1 (GRCh38), per callset.

gnomAD v4.1 (released 2024-04-19) publishes "sample ANs across every called
site in the gnomAD exomes and genomes" as two bgzip TSVs, and states that "for
any loci absent from these files, zero gnomAD samples had any kind of genotype
call" (https://gnomad.broadinstitute.org/news/2024-04-gnomad-v4-1/). That is
the denominator an ACMG frequency criterion implicitly relies on: an allele
missing from gnomAD means something only where gnomAD could have called it.

Three facts shape this module:

1. The browser does not display these numbers and its GraphQL API cannot
   answer for a non-variant locus, so no remote query proves a locus AN.
2. The public files (1.15 GB exomes, 12.0 GB genomes) have no published tabix
   index, so there is no bounded per-call remote lookup either. A per-call full
   download is deliberately not implemented.
3. The files are BGZF, which is byte-addressable: a one-time local index of
   block offsets turns each lookup into a seek plus one or two blocks.

The adapter therefore reads an opt-in, per-deployment copy prepared with
:func:`prepare_all_sites_index`, validates its provenance against the official
release (provider, release, dataset, assembly, callset, source URL, digests),
and reports every state distinctly. A verified positive AN, an explicit zero, a
missing row, an unconfigured or unreadable source, a mismatch and a transport
failure are different outcomes and never substitute for one another, and none
of them is PM2 evidence by itself.
"""

import hashlib
import json
import os
import re
import zlib
from bisect import bisect_right
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from .frequency_evidence import (
    build_allele_number_observation,
    classify_allele_number,
    store_frequency_observation,
)
from .gnomad_tool import gnomADGraphQLTool
from .tool_registry import register_tool

ALL_SITES_ENV = "TOOLUNIVERSE_GNOMAD_ALL_SITES_DIR"
ALL_SITES_MANIFEST_FORMAT = "tooluniverse-gnomad-all-sites-v1"
ALLELE_NUMBER_INDEX_FORMAT = "tooluniverse-gnomad-all-sites-index-v1"
INDEX_SUFFIX = ".tui.tsv"
MANIFEST_NAME = "manifest.json"
PROVIDER = "gnomAD"
PROVIDER_URL = "https://gnomad.broadinstitute.org"
ALL_SITES_CALLSETS = ("exome", "genome")

_HEAD_TAIL_BYTES = 65536
_MAX_SCAN_ROWS = 200_000
_BGZF_MAGIC = b"\x1f\x8b\x08\x04"

# Official v4.1 all-sites objects, as listed by the public GCS JSON API
# (https://storage.googleapis.com/storage/v1/b/gcp-public-data--gnomad/o?prefix=release/4.1/tsv/),
# verified 2026-11-30 and again 2026-12-01: no `.tbi` exists for either file.
# Columns and first rows were read from 64 KiB range requests.
OFFICIAL_ALL_SITES_RELEASES: Dict[str, Dict[str, Any]] = {
    "4.1": {
        "dataset": "gnomad_r4",
        "reference_genome": "GRCh38",
        "release_url": "https://gnomad.broadinstitute.org/news/2024-04-gnomad-v4-1/",
        "downloads_url": "https://gnomad.broadinstitute.org/downloads#v4-all-sites-allele-number",
        "callsets": {
            "exome": {
                "file": "gnomad.exomes.v4.1.allele_number_all_sites.tsv.bgz",
                "source_url": (
                    "https://storage.googleapis.com/gcp-public-data--gnomad/release/4.1/"
                    "tsv/exomes/gnomad.exomes.v4.1.allele_number_all_sites.tsv.bgz"
                ),
                "official_size_bytes": 1149738480,
                "official_md5_base64": "7nHOHM+lwdndhuHuGx0R4g==",
                "official_md5_hex": "ee71ce1ccfa5c1d9dd86e1ee1b1d11e2",
                "updated": "2024-04-17T00:04:54.552Z",
                "columns": (
                    "locus",
                    "AN",
                    "outside_broad_capture_region",
                    "outside_ukb_capture_region",
                    "outside_broad_calling_region",
                    "outside_ukb_calling_region",
                ),
            },
            "genome": {
                "file": "gnomad.genomes.v4.1.allele_number_all_sites.tsv.bgz",
                "source_url": (
                    "https://storage.googleapis.com/gcp-public-data--gnomad/release/4.1/"
                    "tsv/genomes/gnomad.genomes.v4.1.allele_number_all_sites.tsv.bgz"
                ),
                "official_size_bytes": 12012641029,
                "official_md5_base64": "cQFRbdedSNEMKPpUiyKISg==",
                "official_md5_hex": "7101516dd79d48d10c28fa548b22884a",
                "updated": "2024-04-17T00:04:55.080Z",
                "columns": ("locus", "AN"),
            },
        },
    }
}

_POSITIVE_NOTE = (
    "AN is the number of alleles with any genotype call at this single base in "
    "this callset; it is site interpretability, not a per-allele pass filter."
)
_ZERO_NOTE = (
    "An explicit AN=0 row: gnomAD listed the locus with zero called alleles in "
    "this callset (see region flags). This is a no-call denominator, not a "
    "zero allele frequency."
)
_NO_ROW_NOTE = (
    "The locus has no row in the gnomAD v4.1 all-sites file for this callset. "
    "Per the release note, 'for any loci absent from these files, zero gnomAD "
    "samples had any kind of genotype call' (not within the calling intervals, "
    "or not amenable to short-read sequencing). This is a coverage fact, not a "
    "zero allele frequency."
)
_INDEL_NOTE = (
    "The all-sites AN is per single base. For an indel it does not show that "
    "this indel was callable (sequence context, length and caller filters "
    "differ), so absence must not be read as rare from this number alone."
)
_MNV_NOTE = (
    "The all-sites AN is per single base. For a multi-base allele it is not "
    "allele-specific and says nothing about whether that allele was callable."
)
_AN_NOTES = {"positive": _POSITIVE_NOTE, "zero": _ZERO_NOTE, "no_row": _NO_ROW_NOTE}
_PM2_NOTE = (
    "Allele-number status is not PM2 evidence by itself. Apply the applicable "
    "rule (Released CSpec or ACMG/AMP) to the verified observation: a positive "
    "AN shows the site was callable in that callset, `zero_denominator` and "
    "`no_row` show it was not, and neither is a frequency. Variant-locus AN from "
    "another callset or release never fills a missing one."
)


class AlleleNumberSourceError(Exception):
    """A preindexed all-sites source cannot be used as asked.

    ``reason`` names the check that failed; ``outcome`` is the state the caller
    should report -- ``unavailable``, ``mismatch`` or ``source_error``.
    """

    def __init__(self, reason: str, detail: Any = None, outcome: str = "source_error"):
        super().__init__(reason if detail is None else f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail
        self.outcome = outcome


# --- BGZF (stdlib only) -------------------------------------------------------


def _read_bgzf_block(handle) -> Tuple[int, bytes]:
    """Read the BGZF block at the handle's position → (compressed size, data).

    Layout (htslib): 10 gzip header bytes with FLG=FEXTRA, ``XLEN`` (2), the
    extra subfields -- ``BC`` carries ``BSIZE``, the block size minus one --
    then the deflate stream, CRC32 and ISIZE.
    """
    start = handle.tell()
    head = handle.read(12)
    if len(head) < 12 or head[:4] != _BGZF_MAGIC:
        raise AlleleNumberSourceError("not_bgzf", f"offset {start}")
    xlen = int.from_bytes(head[10:12], "little")
    extra = handle.read(xlen)
    if len(extra) < xlen:
        raise AlleleNumberSourceError("truncated_bgzf", f"offset {start}")
    block_size = None
    cursor = 0
    while cursor + 4 <= xlen:
        subfield = extra[cursor : cursor + 2]
        sublen = int.from_bytes(extra[cursor + 2 : cursor + 4], "little")
        if subfield == b"BC" and sublen == 2:
            block_size = int.from_bytes(extra[cursor + 4 : cursor + 6], "little")
            break
        cursor += 4 + sublen
    if block_size is None:
        raise AlleleNumberSourceError("not_bgzf", f"no BC subfield at offset {start}")
    header_size = 12 + xlen
    total = block_size + 1
    body = handle.read(total - header_size)
    if len(body) < total - header_size:
        raise AlleleNumberSourceError("truncated_bgzf", f"offset {start}")
    deflate, checksum, isize = body[:-8], body[-8:-4], body[-4:]
    try:
        data = zlib.decompressobj(-15).decompress(deflate)
    except zlib.error as exc:  # pragma: no cover - corrupt input
        raise AlleleNumberSourceError("corrupt_bgzf_block", str(exc)) from exc
    if len(data) != int.from_bytes(isize, "little") or zlib.crc32(
        data
    ) & 0xFFFFFFFF != int.from_bytes(checksum, "little"):
        raise AlleleNumberSourceError("corrupt_bgzf_block", f"offset {start}")
    return total, data


def iter_bgzf_blocks(
    handle, coffset: Optional[int] = None
) -> Iterator[Tuple[int, bytes]]:
    """Yield ``(virtual offset of block start, decompressed bytes)`` for each block."""
    if coffset is not None:
        handle.seek(coffset)
    while True:
        start = handle.tell()
        if handle.read(4) != _BGZF_MAGIC:
            return
        handle.seek(start)
        total, data = _read_bgzf_block(handle)
        yield start, data


class _Digesting:
    """File wrapper that digests every byte read, for a single-pass sha256 + md5.

    The md5 is what the official object listing publishes, so it is the check
    that a downloaded file really is the official all-sites file; the sha256 is
    what the prepared index binds itself to.
    """

    def __init__(self, handle):
        self._handle = handle
        self.sha256 = hashlib.sha256()
        self.md5 = hashlib.md5(usedforsecurity=False)

    def tell(self):
        return self._handle.tell()

    def seek(self, *args):
        return self._handle.seek(*args)

    def read(self, size=-1):
        chunk = self._handle.read(size)
        self.sha256.update(chunk)
        self.md5.update(chunk)
        return chunk


def _parse_row(line: bytes) -> Tuple[str, int, List[str]]:
    fields = line.decode("utf-8").split("\t")
    try:
        label, position = fields[0].rsplit(":", 1)
        return label, int(position), fields
    except (IndexError, ValueError) as exc:
        raise AlleleNumberSourceError("unparseable_row", line[:80]) from exc


def prepare_all_sites_index(
    data_path,
    index_path,
    *,
    callset: str,
    release: str = "4.1",
    dataset: str = "gnomad_r4",
    reference_genome: str = "GRCh38",
    source_url: Optional[str] = None,
    prepared_at: Optional[str] = None,
    official_md5_base64: Optional[str] = None,
) -> Dict[str, Any]:
    """Index one official all-sites file so a locus is a seek plus a block.

    Streams the BGZF blocks once, hashing as it goes, and records for every
    block the first data row that starts in it: its chromosome label, position
    and virtual offset. The official columns for the callset are enforced, so
    a genome file cannot be indexed as exomes, and the rows must be grouped by
    chromosome and sorted by position, as the official files are.
    """
    official = OFFICIAL_ALL_SITES_RELEASES[release]["callsets"][callset]
    columns = list(official["columns"])
    data_path, index_path = Path(data_path), Path(index_path)
    if data_path.is_symlink():
        raise AlleleNumberSourceError("symlink_not_allowed", str(data_path))
    if not data_path.is_file():
        raise AlleleNumberSourceError(
            "data_file_missing", str(data_path), "unavailable"
        )

    checkpoints: List[Tuple[str, int, int]] = []
    header: List[str] = []
    labels: List[str] = []
    rows = 0
    pending = b""
    pending_start = 0
    last_label = None
    last_pos = -1

    def record(
        line: bytes, start_voffset: int, starts_in_block: bool, block: List[bool]
    ) -> None:
        nonlocal header, rows, last_label, last_pos
        text = line.decode("utf-8")
        if not header:
            header = text.split("\t")
            if header != columns:
                raise AlleleNumberSourceError(
                    "unexpected_columns", f"{header} != {columns}"
                )
            return
        label, position, fields = _parse_row(line)
        try:
            int(fields[1])
        except (IndexError, ValueError) as exc:
            raise AlleleNumberSourceError("unparseable_an", text[:80]) from exc
        rows += 1
        if label != last_label:
            if label in labels:
                raise AlleleNumberSourceError("not_grouped_by_chromosome", label)
            labels.append(label)
            last_label, last_pos = label, -1
        if position <= last_pos:
            raise AlleleNumberSourceError("not_sorted", f"{label}:{position}")
        last_pos = position
        if starts_in_block and not block[0]:
            checkpoints.append((label, position, start_voffset))
            block[0] = True

    with open(data_path, "rb") as raw:
        if raw.read(4) != _BGZF_MAGIC:
            raise AlleleNumberSourceError("not_bgzf", f"{data_path} is not a BGZF file")
        raw.seek(0)
        reader = _Digesting(raw)
        for coffset, block in iter_bgzf_blocks(reader, 0):
            old_pending = len(pending)
            data = pending + block
            seen = [False]
            cursor = 0
            while True:
                newline = data.find(b"\n", cursor)
                if newline < 0:
                    break
                starts_in_block = cursor >= old_pending
                # A BGZF virtual offset: compressed block offset << 16 | offset
                # of the byte within the block's decompressed data.
                start_voffset = (
                    pending_start
                    if not starts_in_block
                    else (coffset << 16) | (cursor - old_pending)
                )
                record(data[cursor:newline], start_voffset, starts_in_block, seen)
                cursor = newline + 1
            # Whatever follows the last newline is an incomplete line that the
            # next block completes; its start moves into this block only once
            # a newline has been seen in `data`.
            pending = data[cursor:]
            if cursor:
                pending_start = (coffset << 16) | (cursor - old_pending)
        digest_hex = reader.sha256.hexdigest()
        md5_hex = reader.md5.hexdigest()
        size = raw.seek(0, os.SEEK_END)
        raw.seek(0)
        head_sha256 = hashlib.sha256(raw.read(_HEAD_TAIL_BYTES)).hexdigest()
        raw.seek(max(0, size - _HEAD_TAIL_BYTES))
        tail_sha256 = hashlib.sha256(raw.read(_HEAD_TAIL_BYTES)).hexdigest()
        if pending.strip():
            record(pending, pending_start, True, [False])
    if not header:
        raise AlleleNumberSourceError(
            "unexpected_columns", f"{data_path} has no header row"
        )

    prepared = prepared_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    lines = [
        f"# format\t{ALLELE_NUMBER_INDEX_FORMAT}",
        f"# provider\t{PROVIDER}",
        f"# release\t{release}",
        f"# dataset\t{dataset}",
        f"# reference_genome\t{reference_genome}",
        f"# callset\t{callset}",
        f"# source_url\t{source_url or official['source_url']}",
        f"# official_md5_base64\t{official_md5_base64 or official['official_md5_base64']}",
        f"# data_file\t{data_path.name}",
        f"# data_size\t{size}",
        f"# data_sha256\t{digest_hex}",
        f"# data_md5\t{md5_hex}",
        f"# data_head_sha256\t{head_sha256}",
        f"# data_tail_sha256\t{tail_sha256}",
        f"# columns\t{','.join(columns)}",
        f"# rows\t{rows}",
        f"# checkpoints\t{len(checkpoints)}",
        f"# chrom_labels\t{','.join(labels)}",
        f"# prepared_at\t{prepared}",
        "chrom\tpos\tvoffset",
    ]
    body = [
        f"{label}\t{position}\t{voffset}" for label, position, voffset in checkpoints
    ]
    index_path.write_text("\n".join(lines + body) + "\n", encoding="utf-8")
    return {
        "release": release,
        "dataset": dataset,
        "reference_genome": reference_genome,
        "callset": callset,
        "source_url": source_url or official["source_url"],
        "file": data_path.name,
        "size_bytes": size,
        "data_sha256": digest_hex,
        "data_md5_hex": md5_hex,
        "data_head_sha256": head_sha256,
        "data_tail_sha256": tail_sha256,
        "rows": rows,
        "checkpoints": len(checkpoints),
        "columns": columns,
        "chrom_labels": labels,
        "prepared_at": prepared,
    }


# --- Loading and lookup -------------------------------------------------------


def _iter_rows_from(handle, voffset: int) -> Iterator[Tuple[str, int, List[str]]]:
    """Yield parsed rows starting at a BGZF virtual offset."""
    handle.seek(voffset >> 16)
    uoffset = voffset & 0xFFFF
    buffer = b""
    scanned = 0
    first = True
    for _block_offset, block in iter_bgzf_blocks(handle):
        if first:
            if uoffset > len(block):
                raise AlleleNumberSourceError("index_offset_out_of_block", voffset)
            block = block[uoffset:]
            first = False
        buffer += block
        while True:
            newline = buffer.find(b"\n")
            if newline < 0:
                break
            line = buffer[:newline]
            buffer = buffer[newline + 1 :]
            if not line:
                continue
            scanned += 1
            if scanned > _MAX_SCAN_ROWS:
                raise AlleleNumberSourceError("index_scan_exceeded", voffset)
            yield _parse_row(line)


class CallsetIndex:
    """The prepared checkpoints for one callset, with a bounded locus lookup.

    Checkpoints are in file order: grouped by chromosome, ascending within one.
    A chromosome's first rows may share a block with the previous chromosome's
    last rows and so have no checkpoint of their own, which is why the search
    runs over all checkpoints in file order and the scan skips rows that belong
    to an earlier chromosome.
    """

    def __init__(
        self,
        callset: str,
        data_path: Path,
        header: Dict[str, str],
        rows: List[Tuple[str, int, int]],
    ):
        self.callset = callset
        self.data_path = data_path
        self.header = header
        self.columns = header["columns"].split(",")
        self.checkpoints = rows
        self.labels = [
            label for label in header.get("chrom_labels", "").split(",") if label
        ]
        self.order = {label: index for index, label in enumerate(self.labels)}
        for label, position, _voffset in rows:
            if label not in self.order:
                raise AlleleNumberSourceError("index_label_unknown", label)
        self.keys = [
            (self.order[label], position) for label, position, _voffset in rows
        ]
        if any(later <= earlier for earlier, later in zip(self.keys, self.keys[1:])):
            raise AlleleNumberSourceError("index_not_sorted")

    @property
    def voffsets(self) -> List[int]:
        return [row[2] for row in self.checkpoints]

    def lookup(self, label: str, pos: int) -> Optional[Dict[str, Any]]:
        """Return the all-sites row for ``label:pos``, or None when there is none."""
        if label not in self.order:
            raise AlleleNumberSourceError(
                "chrom_label_not_in_source", self.labels, "unavailable"
            )
        index = bisect_right(self.keys, (self.order[label], pos)) - 1
        if index < 0:
            return None  # nothing precedes the first checkpoint
        with open(self.data_path, "rb") as handle:
            for row_label, row_pos, fields in _iter_rows_from(
                handle, self.checkpoints[index][2]
            ):
                if row_label not in self.order:
                    raise AlleleNumberSourceError("index_label_unknown", row_label)
                rank = self.order[row_label] - self.order[label]
                if rank > 0 or (rank == 0 and row_pos > pos):
                    return None
                if rank < 0:
                    continue
                if row_pos == pos:
                    return {
                        "locus": fields[0],
                        "chrom": label[3:] if label.startswith("chr") else label,
                        "pos": pos,
                        "an": int(fields[1]),
                        "flags": dict(zip(self.columns[2:], fields[2:])),
                    }
        return None


class AllSitesSource:
    """A validated per-deployment directory of preindexed gnomAD all-sites files."""

    def __init__(self, directory: Path, manifest: Dict[str, Any]):
        self.directory = directory
        self.manifest = manifest
        self._indexes: Dict[str, CallsetIndex] = {}

    def describe(self) -> Dict[str, Any]:
        return {
            "kind": "preindexed_all_sites",
            "provider": self.manifest["provider"],
            "provider_url": self.manifest.get("provider_url") or PROVIDER_URL,
            "directory": str(self.directory),
            "manifest_kind": self.manifest["kind"],
            "release": self.manifest["release"],
            "release_url": self.manifest.get("release_url"),
            "dataset": self.manifest["dataset"],
            "reference_genome": self.manifest["reference_genome"],
            "index_format": ALLELE_NUMBER_INDEX_FORMAT,
        }

    def source_block(self, callset: str) -> Dict[str, Any]:
        official = OFFICIAL_ALL_SITES_RELEASES[self.manifest["release"]]["callsets"][
            callset
        ]
        entry = self.manifest["callsets"][callset]
        return {
            "kind": "preindexed_all_sites",
            "provider": PROVIDER,
            "provider_url": PROVIDER_URL,
            "manifest_kind": self.manifest["kind"],
            "release": self.manifest["release"],
            "release_url": self.manifest.get("release_url"),
            "dataset": self.manifest["dataset"],
            "callset": callset,
            "reference_genome": self.manifest["reference_genome"],
            "source_url": official["source_url"],
            "file": entry["file"],
            "sha256": entry.get("sha256"),
            "official_md5_base64": official["official_md5_base64"],
            "official_size_bytes": official["official_size_bytes"],
            "size_bytes": entry.get("size_bytes"),
            "prepared_at": entry.get("prepared_at"),
            "index_format": ALLELE_NUMBER_INDEX_FORMAT,
            "columns": list(official["columns"]),
            "integrity": (
                "size, BGZF magic, head/tail sha256 and index digest verified at lookup; "
                "full sha256 verified at preparation"
            ),
        }

    def callset(self, callset: str) -> CallsetIndex:
        """Load and validate one callset; a damaged file is reported, not hidden."""
        if callset in self._indexes:
            return self._indexes[callset]
        official = OFFICIAL_ALL_SITES_RELEASES[self.manifest["release"]]["callsets"][
            callset
        ]
        entry = (self.manifest.get("callsets") or {}).get(callset)
        if not isinstance(entry, dict):
            raise AlleleNumberSourceError(
                "callset_not_prepared", callset, "unavailable"
            )
        if entry.get("source_url") != official["source_url"]:
            raise AlleleNumberSourceError(
                "source_url_mismatch", entry.get("source_url"), "mismatch"
            )
        if self.manifest["kind"] == "official":
            if entry.get("official_md5_base64") != official["official_md5_base64"]:
                raise AlleleNumberSourceError(
                    "official_provenance_mismatch", callset, "mismatch"
                )
        elif entry.get("official_md5_base64") is not None:
            raise AlleleNumberSourceError("fixture_claims_official_digest", callset)

        data_path = self._regular_file(entry.get("file"))
        index_path = self._regular_file(entry.get("index"))
        size = data_path.stat().st_size
        if size != entry.get("size_bytes"):
            raise AlleleNumberSourceError(
                "data_size_mismatch", f"{size} != {entry.get('size_bytes')}"
            )
        if (
            self.manifest["kind"] == "official"
            and size != official["official_size_bytes"]
        ):
            raise AlleleNumberSourceError("official_size_mismatch", size)
        with open(data_path, "rb") as handle:
            magic = handle.read(4)
            head_sha256 = hashlib.sha256(
                magic + handle.read(_HEAD_TAIL_BYTES - 4)
            ).hexdigest()
            handle.seek(max(0, size - _HEAD_TAIL_BYTES))
            tail_sha256 = hashlib.sha256(handle.read(_HEAD_TAIL_BYTES)).hexdigest()
        if magic != _BGZF_MAGIC:
            raise AlleleNumberSourceError("not_bgzf", str(data_path))

        header, rows = self._read_index(index_path)
        expected = {
            "format": ALLELE_NUMBER_INDEX_FORMAT,
            "provider": PROVIDER,
            "release": self.manifest["release"],
            "dataset": self.manifest["dataset"],
            "reference_genome": self.manifest["reference_genome"],
            "callset": callset,
            "source_url": official["source_url"],
            "data_file": entry.get("file"),
            "data_size": str(size),
            "data_sha256": entry.get("sha256"),
            "data_head_sha256": head_sha256,
            "data_tail_sha256": tail_sha256,
        }
        for key, value in expected.items():
            if header.get(key) != str(value):
                if key == "data_sha256":
                    raise AlleleNumberSourceError(
                        "index_digest_mismatch", header.get(key)
                    )
                if key.startswith("data_") and key.endswith("_sha256"):
                    raise AlleleNumberSourceError("data_digest_mismatch", key)
                raise AlleleNumberSourceError("index_identity_mismatch", key)
        if header.get("checkpoints") != str(len(rows)):
            raise AlleleNumberSourceError("index_truncated", f"{len(rows)} checkpoints")
        index = CallsetIndex(callset, data_path, header, rows)
        self._indexes[callset] = index
        return index

    def _regular_file(self, name: Optional[str]) -> Path:
        if not isinstance(name, str) or not name or "/" in name or name in {".", ".."}:
            raise AlleleNumberSourceError("invalid_file_name", name)
        path = self.directory / name
        if path.is_symlink():
            raise AlleleNumberSourceError("symlink_not_allowed", name)
        if not path.is_file():
            raise AlleleNumberSourceError("source_file_missing", name, "unavailable")
        return path

    def _read_index(
        self, index_path: Path
    ) -> Tuple[Dict[str, str], List[Tuple[str, int, int]]]:
        header: Dict[str, str] = {}
        rows: List[Tuple[str, int, int]] = []
        with open(index_path, encoding="utf-8") as handle:
            for line in handle:
                line = line.rstrip("\n")
                if line.startswith("# "):
                    key, _sep, value = line[2:].partition("\t")
                    header[key] = value
                elif line == "chrom\tpos\tvoffset":
                    continue
                elif line:
                    label, position, voffset = line.split("\t")
                    rows.append((label, int(position), int(voffset)))
        if header.get("format") != ALLELE_NUMBER_INDEX_FORMAT:
            raise AlleleNumberSourceError(
                "index_format_unsupported", header.get("format")
            )
        return header, rows


def load_all_sites_source(
    directory: Optional[Any],
    *,
    release: str,
    dataset: str,
    reference_genome: str,
) -> AllSitesSource:
    """Load and validate the configured all-sites directory for the requested identity.

    Raises :class:`AlleleNumberSourceError` whose ``outcome`` is ``unavailable``
    (nothing configured or present), ``mismatch`` (the source is for another
    release/provider) or ``source_error`` (present but not trustworthy).
    Per-callset integrity is checked when the callset is first used, so one
    damaged file does not silence the other callset.
    """
    if directory is None or not str(directory).strip():
        raise AlleleNumberSourceError("source_not_configured", None, "unavailable")
    directory = Path(str(directory)).expanduser()
    manifest_path = directory / MANIFEST_NAME
    if manifest_path.is_symlink():
        raise AlleleNumberSourceError("symlink_not_allowed", str(manifest_path))
    if not manifest_path.is_file():
        raise AlleleNumberSourceError(
            "source_not_configured",
            f"{MANIFEST_NAME} not found under {directory}",
            "unavailable",
        )
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AlleleNumberSourceError("manifest_invalid", str(exc)) from exc
    if not isinstance(manifest, dict):
        raise AlleleNumberSourceError("manifest_invalid", "not an object")
    if manifest.get("format") != ALL_SITES_MANIFEST_FORMAT:
        raise AlleleNumberSourceError(
            "manifest_format_unsupported", manifest.get("format")
        )
    if manifest.get("provider") != PROVIDER:
        raise AlleleNumberSourceError(
            "provider_mismatch", manifest.get("provider"), "mismatch"
        )
    if manifest.get("release") != release:
        raise AlleleNumberSourceError(
            "dataset_release_mismatch", manifest.get("release"), "mismatch"
        )
    if manifest.get("dataset") != dataset:
        raise AlleleNumberSourceError(
            "dataset_version_mismatch", manifest.get("dataset"), "mismatch"
        )
    if manifest.get("reference_genome") != reference_genome:
        raise AlleleNumberSourceError(
            "assembly_mismatch", manifest.get("reference_genome"), "mismatch"
        )
    if manifest.get("kind") not in {"official", "fixture"}:
        raise AlleleNumberSourceError("manifest_kind_invalid", manifest.get("kind"))
    return AllSitesSource(directory, manifest)


# --- Helpers ------------------------------------------------------------------

_VARIANT_ID_RE = re.compile(r"^([0-9A-Za-z.]+)-(\d+)-([ACGTN]+)-([ACGTN]+)$")


def normalize_chrom(value: str) -> str:
    """``chr1``/``1`` → ``1``; ``MT`` → ``M`` (gnomAD's label for the mitochondrion)."""
    chrom = str(value).strip()
    if chrom.lower().startswith("chr"):
        chrom = chrom[3:]
    chrom = chrom.upper()
    return "M" if chrom == "MT" else chrom


def locus_label(chrom: str) -> str:
    """The chromosome label used by the all-sites files (``1`` → ``chr1``)."""
    return "chr" + chrom


def parse_variant_id(value: str) -> Tuple[str, int, str, str]:
    """Split a gnomAD variant id ``chrom-pos-ref-alt`` into its parts."""
    match = _VARIANT_ID_RE.match(str(value).strip())
    if not match:
        raise ValueError(f"not a gnomAD variant id: {value!r}")
    return (
        normalize_chrom(match.group(1)),
        int(match.group(2)),
        match.group(3).upper(),
        match.group(4).upper(),
    )


def detectability(ref: Optional[str], alt: Optional[str]) -> Dict[str, Any]:
    """What a per-base site AN can and can't say about this allele."""
    if not ref or not alt:
        return {
            "status": "not_assessed",
            "reason": "no_variant_requested",
            "allele_specific": False,
        }
    if len(ref) == 1 and len(alt) == 1:
        return {"status": "snv_site", "note": _POSITIVE_NOTE, "allele_specific": True}
    if len(ref) != len(alt):
        return {
            "status": "uncertain",
            "reason": "indel_site_an_does_not_establish_indel_callability",
            "note": _INDEL_NOTE,
            "allele_specific": False,
        }
    return {
        "status": "uncertain",
        "reason": "multi_base_allele_site_an_not_allele_specific",
        "note": _MNV_NOTE,
        "allele_specific": False,
    }


# --- Tool ---------------------------------------------------------------------

_VARIANT_QUERY = (
    "query($variantId: String!, $dataset: DatasetId!) { "
    "variant(variantId: $variantId, dataset: $dataset) { "
    "variant_id reference_genome chrom pos ref alt "
    "exome { ac an } genome { ac an } } }"
)
_NOT_REQUESTED: Dict[str, Any] = {"status": "not_requested", "ac": None, "an": None}


def _parse_pos(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("pos must be a positive integer")
    try:
        pos = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError("pos must be a positive integer") from exc
    if pos < 1:
        raise ValueError("pos must be a positive integer")
    return pos


@register_tool("gnomADGetSiteAlleleNumber")
class gnomADGetSiteAlleleNumber(gnomADGraphQLTool):
    """Per-callset site allele number from a preindexed gnomAD v4.1 all-sites copy.

    Reads the deployment's prepared copy of the official v4.1 all-sites files
    (``TOOLUNIVERSE_GNOMAD_ALL_SITES_DIR``); nothing is downloaded per call.
    """

    def run(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        arguments = arguments or {}
        request, error = self._request(arguments)
        if error:
            return {
                "status": "error",
                "error": error,
                "error_code": "invalid_request",
                "data": None,
            }
        detect = detectability(request["ref"], request["alt"])

        identity_reason = self._identity_reason(request)
        if identity_reason:
            extra = {"supported_releases": list(OFFICIAL_ALL_SITES_RELEASES)}
            return self._respond(
                request,
                detect,
                None,
                None,
                [
                    self._failed(
                        c,
                        _NOT_REQUESTED,
                        detect,
                        "mismatch",
                        identity_reason,
                        None,
                        **extra,
                    )
                    for c in request["callsets"]
                ],
            )
        if request["locus_mismatch"]:
            return self._respond(
                request,
                detect,
                None,
                None,
                [
                    self._failed(
                        c,
                        _NOT_REQUESTED,
                        detect,
                        "mismatch",
                        "variant_locus_mismatch",
                        None,
                    )
                    for c in request["callsets"]
                ],
            )
        if request["variant_id"]:
            variant_lookup, alternates = self._lookup_variant(request)
        else:
            variant_lookup, alternates = None, {}

        try:
            source = load_all_sites_source(
                os.environ.get(ALL_SITES_ENV),
                release=request["release"],
                dataset=request["dataset"],
                reference_genome=request["reference_genome"],
            )
        except AlleleNumberSourceError as exc:
            return self._respond(
                request,
                detect,
                None,
                variant_lookup,
                [
                    self._failed(
                        c,
                        alternates.get(c, _NOT_REQUESTED),
                        detect,
                        exc.outcome,
                        exc.reason,
                        exc.detail,
                    )
                    for c in request["callsets"]
                ],
            )

        label = locus_label(request["chrom"])
        entries: List[Dict[str, Any]] = []
        observations: List[Dict[str, Any]] = []
        for callset in request["callsets"]:
            alternate = alternates.get(callset, _NOT_REQUESTED)
            if alternate["status"] == "mismatch":
                entries.append(
                    self._failed(
                        callset,
                        alternate,
                        detect,
                        "mismatch",
                        alternate.get("reason"),
                        None,
                    )
                )
                continue
            try:
                row = source.callset(callset).lookup(label, request["pos"])
            except AlleleNumberSourceError as exc:
                entries.append(
                    self._failed(
                        callset, alternate, detect, exc.outcome, exc.reason, exc.detail
                    )
                )
                continue
            except OSError as exc:
                entries.append(
                    self._failed(
                        callset,
                        alternate,
                        detect,
                        "source_error",
                        "source_unreadable",
                        str(exc),
                    )
                )
                continue
            an_status = (
                "no_row" if row is None else ("positive" if row["an"] > 0 else "zero")
            )
            entry = {
                "callset": callset,
                "an": row["an"] if row else None,
                "an_status": an_status,
                "status": classify_allele_number(
                    an_status, alternate["status"], detect["allele_specific"]
                ),
                "alternate": dict(alternate),
                "source": source.source_block(callset),
                "row": row,
                "detectability": detect,
                "semantic_note": _AN_NOTES[an_status],
                "observation_id": None,
            }
            if request["include_observation"]:
                observation = build_allele_number_observation(
                    locus=f"{label}:{request['pos']}",
                    chrom=request["chrom"],
                    pos=request["pos"],
                    dataset=request["dataset"],
                    dataset_release=request["release"],
                    reference_genome=request["reference_genome"],
                    callset=callset,
                    an=entry["an"],
                    an_status=an_status,
                    alternate_status=alternate["status"],
                    alternate_ac=alternate.get("ac"),
                    alternate_an=alternate.get("an"),
                    variant_id=request["variant_id"],
                    detectability=detect,
                    source=entry["source"],
                    row=row,
                    semantic_note=entry["semantic_note"],
                )
                try:
                    entry["observation_id"] = store_frequency_observation(observation)
                except (OSError, ValueError) as exc:
                    entry["observation_error"] = str(exc)
                else:
                    observations.append(
                        dict(observation, observation_id=entry["observation_id"])
                    )
            entries.append(entry)
        return self._respond(
            request, detect, source, variant_lookup, entries, observations
        )

    @staticmethod
    def _identity_reason(request: Dict[str, Any]) -> Optional[str]:
        release_info = OFFICIAL_ALL_SITES_RELEASES.get(request["release"])
        if release_info is None:
            return "release_not_supported"
        if request["dataset"] != release_info["dataset"]:
            return "dataset_version_mismatch"
        if request["reference_genome"] != release_info["reference_genome"]:
            return "assembly_mismatch"
        return None

    @staticmethod
    def _failed(
        callset, alternate, detect, outcome, reason, detail, **extra
    ) -> Dict[str, Any]:
        entry: Dict[str, Any] = {
            "callset": callset,
            "an": None,
            "an_status": outcome,
            "status": outcome,
            "alternate": dict(alternate),
            "source": None,
            "row": None,
            "detectability": detect,
            "observation_id": None,
            "reason": reason,
        }
        if detail is not None:
            entry["detail"] = detail
        if reason == "chrom_label_not_in_source":
            entry["chrom_labels"] = list(detail or [])
        entry.update(extra)
        return entry

    @staticmethod
    def _request(
        arguments: Dict[str, Any],
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        release = str(arguments.get("release") or "4.1").strip()
        dataset = str(arguments.get("dataset") or "gnomad_r4").strip()
        reference_genome = str(arguments.get("reference_genome") or "GRCh38").strip()
        callsets = arguments.get("callsets") or list(ALL_SITES_CALLSETS)
        if isinstance(callsets, str):
            callsets = [callsets]
        if (
            not isinstance(callsets, list)
            or not callsets
            or any(c not in ALL_SITES_CALLSETS for c in callsets)
            or len(set(callsets)) != len(callsets)
        ):
            return (
                None,
                "callsets must be a non-empty subset of ['exome', 'genome'] without duplicates; 'joint' has no all-sites file",
            )
        variant_id = arguments.get("variant_id")
        try:
            if variant_id:
                v_chrom, v_pos, ref, alt = parse_variant_id(str(variant_id))
            else:
                v_chrom = v_pos = ref = alt = None
            chrom = (
                normalize_chrom(arguments["chrom"])
                if arguments.get("chrom") is not None
                else None
            )
            pos = (
                _parse_pos(arguments["pos"])
                if arguments.get("pos") is not None
                else None
            )
        except ValueError as exc:
            return None, str(exc)
        chrom = chrom or v_chrom
        pos = pos if pos is not None else v_pos
        if chrom is None or pos is None:
            return None, "either chrom and pos (1-based) or variant_id is required"
        include_observation = arguments.get("include_observation", True)
        if not isinstance(include_observation, bool):
            return None, "include_observation must be a boolean"
        return {
            "chrom": chrom,
            "pos": pos,
            "ref": ref,
            "alt": alt,
            "variant_id": str(variant_id).strip() if variant_id else None,
            "locus_mismatch": v_chrom is not None
            and (v_chrom != chrom or v_pos != pos),
            "release": release,
            "dataset": dataset,
            "reference_genome": reference_genome,
            "callsets": list(ALL_SITES_CALLSETS)
            if len(callsets) == 2
            else list(callsets),
            "include_observation": include_observation,
        }, None

    def _lookup_variant(self, request: Dict[str, Any]):
        """Bind the allele through gnomAD's variant API; the AN still comes from the local file."""
        result = gnomADGraphQLTool.run(
            self,
            {"variantId": request["variant_id"], "dataset": request["dataset"]},
            query_schema=_VARIANT_QUERY,
        )
        lookup: Dict[str, Any] = {
            "variant_id": request["variant_id"],
            "url": result.get("url"),
        }
        if result["status"] != "success":
            code = result.get("error_code")
            lookup.update(
                status="error",
                error=result.get("error"),
                error_code=code,
                retryable=result.get("retryable"),
            )
            if "retry" in result:
                lookup["retry"] = result["retry"]
            if code in {"rate_limited", "transport_error", "upstream_unavailable"}:
                status = "transport_error"
            elif code == "not_found":
                status = "not_found"
            else:
                status = "unavailable"
            return lookup, {
                c: {"status": status, "ac": None, "an": None, "error_code": code}
                for c in ALL_SITES_CALLSETS
            }
        variant = (result.get("data") or {}).get("variant") or {}
        lookup.update(
            status="success",
            reference_genome=variant.get("reference_genome"),
            chrom=variant.get("chrom"),
            pos=variant.get("pos"),
            ref=variant.get("ref"),
            alt=variant.get("alt"),
            callsets={
                c: (
                    {"ac": None, "an": None}
                    if not isinstance(variant.get(c), dict)
                    else {"ac": variant[c].get("ac"), "an": variant[c].get("an")}
                )
                for c in ALL_SITES_CALLSETS
            },
        )
        if variant.get("reference_genome") != request["reference_genome"]:
            reason = "variant_assembly_mismatch"
        elif (
            variant.get("variant_id") != request["variant_id"]
            or str(variant.get("chrom")) != request["chrom"]
            or variant.get("pos") != request["pos"]
        ):
            reason = "variant_response_mismatch"
        else:
            reason = None
        if reason:
            lookup["mismatch_reason"] = reason
            return lookup, {
                c: {"status": "mismatch", "ac": None, "an": None, "reason": reason}
                for c in ALL_SITES_CALLSETS
            }
        by_callset = {}
        for callset in ALL_SITES_CALLSETS:
            if not isinstance(variant.get(callset), dict):
                # gnomAD returns a null block when the callset does not carry
                # the variant at all (e.g. seen in exomes only).
                by_callset[callset] = {
                    "status": "absent_from_callset",
                    "ac": None,
                    "an": None,
                }
                continue
            block = lookup["callsets"][callset]
            ac = block.get("ac")
            if isinstance(ac, int) and not isinstance(ac, bool) and ac > 0:
                status = "observed"
            elif ac == 0:
                # An explicit AC=0 record: the site was called in this callset
                # and this allele was not seen there.
                status = "ac_zero"
            else:
                # A present block with no usable count is unknown, never zero.
                status = "unavailable"
            by_callset[callset] = {
                "status": status,
                "ac": ac,
                "an": block.get("an"),
            }
            if status == "unavailable":
                by_callset[callset]["reason"] = "alternate_count_missing"
        return lookup, by_callset

    @staticmethod
    def _respond(
        request, detect, source, variant_lookup, entries, observations=None
    ) -> Dict[str, Any]:
        data = {
            "request": {
                "chrom": request["chrom"],
                "pos": request["pos"],
                "normalized_position": f"{locus_label(request['chrom'])}:{request['pos']}",
                "ref": request.get("ref"),
                "alt": request.get("alt"),
                "variant_id": request["variant_id"],
                "release": request["release"],
                "dataset": request["dataset"],
                "reference_genome": request["reference_genome"],
                "callsets": request["callsets"],
            },
            "source": source.describe() if source is not None else None,
            "variant_lookup": variant_lookup,
            "callsets": entries,
            "observations": observations or [],
            "queried_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "pm2_note": _PM2_NOTE,
        }
        return {
            "status": "success",
            "data": data,
            "url": "https://gnomad.broadinstitute.org/api",
        }
