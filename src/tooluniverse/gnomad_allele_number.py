"""Auditable all-sites allele numbers for gnomAD v4.1 (GRCh38), per callset.

gnomAD v4.1 (released 2024-04-19) publishes "sample ANs across every called
site in the gnomAD exomes and genomes" as two bgzip TSVs, and states that "for
any loci absent from these files, zero gnomAD samples had any kind of genotype
call" (https://gnomad.broadinstitute.org/news/2024-04-gnomad-v4-1/). That is
the denominator an ACMG frequency criterion implicitly relies on: an allele
missing from gnomAD means something only where gnomAD could have called it.

Remote lookups read authenticated BGZF groups using the packaged sparse
index. Operators can still select a local all-sites directory. Neither a
site denominator nor a failed lookup establishes an allele frequency.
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
from .gnomad_tool import (
    GNOMAD_POSITIVE_CONTROLS,
    gnomADGetVariantPopulations,
    gnomADGraphQLTool,
)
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


def _read_bgzf_block(handle, head=None) -> Tuple[int, bytes]:
    """Read the BGZF block at the handle's position → (compressed size, data).

    Layout (htslib): 10 gzip header bytes with FLG=FEXTRA, ``XLEN`` (2), the
    extra subfields -- ``BC`` carries ``BSIZE``, the block size minus one --
    then the deflate stream, CRC32 and ISIZE.
    """
    start = handle.tell() if head is None else handle.tell() - len(head)
    if head is None:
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
        if cursor + 4 + sublen > xlen:
            raise AlleleNumberSourceError("truncated_bgzf", f"offset {start}")
        if subfield == b"BC" and sublen == 2:
            block_size = int.from_bytes(extra[cursor + 4 : cursor + 6], "little")
            break
        cursor += 4 + sublen
    if block_size is None:
        raise AlleleNumberSourceError("not_bgzf", f"no BC subfield at offset {start}")
    header_size = 12 + xlen
    total = block_size + 1
    if total < header_size + 10:
        raise AlleleNumberSourceError("corrupt_bgzf_block", f"offset {start}")
    body = handle.read(total - header_size)
    if len(body) < total - header_size:
        raise AlleleNumberSourceError("truncated_bgzf", f"offset {start}")
    deflate, checksum, isize = body[:-8], body[-8:-4], body[-4:]
    try:
        decoder = zlib.decompressobj(-15)
        data = decoder.decompress(deflate, 65537)
        if not decoder.eof or decoder.unused_data or len(data) > 65536:
            raise AlleleNumberSourceError("corrupt_bgzf_block", f"offset {start}")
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
        head = handle.read(12)
        if not head:
            return
        _, data = _read_bgzf_block(handle, head)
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

    def lookup(self, callset, label, pos):
        return self.callset(callset).lookup(label, pos)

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


def configured_all_sites_directory() -> Optional[Path]:
    """The directory named by the deployment setting, or None when it is blank."""
    setting = os.environ.get(ALL_SITES_ENV)
    if setting is None or not str(setting).strip():
        return None
    return Path(str(setting).strip()).expanduser()


def load_all_sites_source(
    directory: Optional[Any],
    *,
    release: str,
    dataset: str,
    reference_genome: str,
) -> AllSitesSource:
    """Load and validate the configured all-sites directory for the requested identity.

    Raises :class:`AlleleNumberSourceError` whose ``outcome`` is ``unavailable``
    (nothing configured -- ``source_not_configured``; or a path is configured
    and holds no manifest -- ``manifest_missing``), ``mismatch`` (the source is
    for another release/provider) or ``source_error`` (present but not
    trustworthy). The two ``unavailable`` reasons are kept apart because they
    are fixed differently: one by setting a variable, the other by preparing,
    or correcting the path of, a directory. Per-callset integrity is checked
    when the callset is first used, so one damaged file does not silence the
    other callset.
    """
    if directory is None or not str(directory).strip():
        raise AlleleNumberSourceError(
            "source_not_configured", f"{ALL_SITES_ENV} is not set", "unavailable"
        )
    directory = Path(str(directory)).expanduser()
    manifest_path = directory / MANIFEST_NAME
    if manifest_path.is_symlink():
        raise AlleleNumberSourceError("symlink_not_allowed", str(manifest_path))
    if not manifest_path.is_file():
        where = (
            f"{directory} does not exist"
            if not directory.is_dir()
            else f"{MANIFEST_NAME} not found under {directory}"
        )
        raise AlleleNumberSourceError("manifest_missing", where, "unavailable")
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


# --- Deployment diagnostics ---------------------------------------------------
#
# `unavailable` carried one reason, `source_not_configured`, for two different
# states of a deployment: the setting had never been made, or it pointed at a
# directory holding no manifest. The first is fixed by setting a variable, the
# second by preparing -- or correcting the path of -- a directory, and an
# operator told the first while in the second re-exports the variable and
# learns nothing. They are separate reasons now, and every failure that is
# about the source also says what a ready source for that request has to
# contain and the step that gets there.
#
# Three states stay three states. `unavailable` and `mismatch` and
# `source_error` (an integrity failure) are about the deployment and get a
# diagnostics block. `no_row` is none of them: it is a row outcome read from a
# validated source -- an authoritative absence, stored as a receipt -- and is a
# result rather than a fault. A lookup never gets a diagnostics block because
# of a `no_row`, and never gets a receipt because of an `unavailable`.
#
# Nothing here downloads or writes. The actions are text for the operator; the
# tool itself does not fetch the all-sites files at call time.

_PREPARE_SCRIPT = "scripts/gnomad_prepare_all_sites_index.py"
_DOC = "docs/gnomad_all_sites_allele_number.md"

# Reasons that mean a file, index or manifest is not what the preparation
# script wrote or has changed since.
_INTEGRITY_REASONS = frozenset(
    {
        "manifest_invalid",
        "manifest_format_unsupported",
        "manifest_kind_invalid",
        "symlink_not_allowed",
        "invalid_file_name",
        "source_file_missing",
        "data_size_mismatch",
        "official_size_mismatch",
        "not_bgzf",
        "truncated_bgzf",
        "corrupt_bgzf_block",
        "index_format_unsupported",
        "index_label_unknown",
        "index_not_sorted",
        "index_offset_out_of_block",
        "index_scan_exceeded",
        "index_digest_mismatch",
        "data_digest_mismatch",
        "index_identity_mismatch",
        "index_truncated",
    }
)

# Reasons that mean a manifest entry does not describe the official object.
_PROVENANCE_REASONS = frozenset(
    {
        "source_url_mismatch",
        "official_provenance_mismatch",
        "fixture_claims_official_digest",
    }
)

# Mismatches about the request itself, not the deployment: the variant_id and
# the chrom/pos disagree, or gnomAD's answer is not the variant asked for.
_REQUEST_MISMATCH_REASONS = frozenset(
    {"variant_locus_mismatch", "variant_response_mismatch", "variant_assembly_mismatch"}
)
_SOURCE_FAILURE_STATUSES = (
    "unavailable",
    "mismatch",
    "source_error",
    "transport_error",
)

_VARIANT_LOCUS_AN_NOTE = (
    "An AN from gnomAD's variant API -- `alternate.an` here, or the `an` on any "
    "other ALT's record at the same locus -- only corroborates that the locus "
    "had called genotypes in that callset. It is never the target allele's AC, "
    "it says nothing about whether the target allele is absent, and it is not a "
    "substitute for the all-sites receipt: no receipt is stored for it and the "
    "callset's status stays as reported."
)


def all_sites_expectation(
    release: str,
    dataset: str,
    reference_genome: str,
    callsets: Tuple[str, ...] = ALL_SITES_CALLSETS,
) -> Dict[str, Any]:
    """What a ready source for this request must be, stated without reading anything."""
    info = OFFICIAL_ALL_SITES_RELEASES.get(release)
    callsets_info = (info or {}).get("callsets", {})
    return {
        "setting": ALL_SITES_ENV,
        "manifest": MANIFEST_NAME,
        "manifest_format": ALL_SITES_MANIFEST_FORMAT,
        "provider": PROVIDER,
        "release": release,
        "dataset": dataset,
        "reference_genome": reference_genome,
        "supported_releases": list(OFFICIAL_ALL_SITES_RELEASES),
        "callsets": {
            callset: (
                {
                    "file": callsets_info[callset]["file"],
                    "official_md5_hex": callsets_info[callset]["official_md5_hex"],
                    "prepare": f"python {_PREPARE_SCRIPT} --callset {callset} --file {callsets_info[callset]['file']} --out-dir <directory> --keep-download",
                    "source_url": callsets_info[callset]["source_url"],
                    "official_size_bytes": callsets_info[callset][
                        "official_size_bytes"
                    ],
                }
                if callset in callsets_info
                else None
            )
            for callset in callsets
        },
    }


def _remedy(reason: str, callsets: List[str]) -> str:
    """The one step that addresses `reason`, naming the callsets it applies to."""
    names = ", ".join(callsets) or "both callsets"
    if reason == "rate_limited":
        return "Respect Retry-After before retrying the affected callset."
    if reason in (
        "range_budget_exhausted",
        "range_transport_error",
        "unexpected_range_status",
    ):
        return f"Remote lookup for {names} was incomplete. Retry later or use a verified local file."
    if reason == "source_not_configured":
        return (
            f"Set {ALL_SITES_ENV} to a directory prepared with {_PREPARE_SCRIPT} "
            f"for each callset (see {_DOC}), then restart the server. This tool "
            "local mode downloads nothing from all-sites. Use source_mode=online for remote AN."
        )
    if reason == "manifest_missing":
        return (
            "A path is configured but holds no prepared source: either it is the "
            "wrong directory, or the directory was never prepared. Run "
            f"{_PREPARE_SCRIPT} once per callset with --out-dir set to that path "
            f"(it writes {MANIFEST_NAME}), or point {ALL_SITES_ENV} at the "
            "directory that was prepared."
        )
    if reason == "callset_not_prepared":
        return (
            "The manifest has no entry for this callset. Run "
            f"{_PREPARE_SCRIPT} --callset <callset> --out-dir <the configured "
            "directory> for it."
        )
    if reason in _INTEGRITY_REASONS:
        return (
            f"A manifest, data file or index for {names} was not produced by the "
            "preparation script, or has changed since. A manifest or index is "
            f"only trusted when the script wrote it: re-run {_PREPARE_SCRIPT} "
            "for the affected callset into the configured directory."
        )
    if reason in _PROVENANCE_REASONS:
        return (
            f"The manifest entry for {names} does not describe the official "
            f"object. Re-run {_PREPARE_SCRIPT}; a file that is not the official "
            "object needs --fixture and is then labelled kind=fixture on every "
            "receipt."
        )
    if reason == "chrom_label_not_in_source":
        return (
            "Nothing to redeploy: the all-sites files list only the chromosomes "
            "gnomAD called, and this locus's chromosome is not among them (the "
            "labels present are in `chrom_labels`)."
        )
    if reason == "source_unreadable":
        return (
            "The server process cannot read a source file. Check that the user "
            "it runs as can read the configured directory and everything in it."
        )
    if reason in {
        "release_not_supported",
        "dataset_version_mismatch",
        "assembly_mismatch",
        "provider_mismatch",
        "dataset_release_mismatch",
    }:
        return (
            "The configured source is for another release, dataset, assembly or "
            "provider than this request asked for. Point "
            f"{ALL_SITES_ENV} at a source prepared for the identity listed in "
            "`expected`; nothing is substituted from another release."
        )
    return f"See {_DOC} for `{reason}`."


def source_failures(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The callset entries whose failure is about the deployment, not the request."""
    return [
        entry
        for entry in entries
        if entry.get("status") in _SOURCE_FAILURE_STATUSES
        and entry.get("reason") not in _REQUEST_MISMATCH_REASONS
    ]


def deployment_diagnostics(
    request: Dict[str, Any], failures: List[Dict[str, Any]]
) -> Dict[str, Any]:
    """Say why no site AN could be read, and what the deployment needs.

    `failures` are :func:`source_failures` entries. The block states the
    setting, the path it names and whether that path exists, what a ready
    source for this exact request has to contain, which callset failed why, and
    one action per distinct reason. It carries no allele number and is not a
    receipt.
    """
    by_reason: Dict[str, List[str]] = {}
    for entry in failures:
        by_reason.setdefault(entry.get("reason"), []).append(entry["callset"])
    directory = configured_all_sites_directory()
    return {
        "ready": False,
        "setting": ALL_SITES_ENV,
        "configured_path": str(directory) if directory is not None else None,
        "directory_exists": directory.is_dir() if directory is not None else False,
        "expected": all_sites_expectation(
            request["release"],
            request["dataset"],
            request["reference_genome"],
            tuple(request["callsets"]),
        ),
        "callsets": {
            entry["callset"]: {"status": entry["status"], "reason": entry.get("reason")}
            for entry in failures
        },
        "actions": [_remedy(reason, names) for reason, names in by_reason.items()],
        "variant_locus_an_note": _VARIANT_LOCUS_AN_NOTE,
    }


def check_all_sites_source(
    release: str = "4.1",
    dataset: str = "gnomad_r4",
    reference_genome: str = "GRCh38",
    callsets: Tuple[str, ...] = ALL_SITES_CALLSETS,
    directory: Optional[Any] = None,
) -> Dict[str, Any]:
    """Readiness report for the deployment's all-sites source. Reads, never writes.

    Run this once when deploying, instead of discovering the state from a
    lookup. It validates the manifest and then EACH requested callset on its
    own -- identity, provenance, size, BGZF magic, head/tail digests and index
    -- so a deployment can see that exomes are ready while genomes are not.

    A ``ready`` report means a lookup will be answered from the files. It is
    not an allele-number receipt and carries no AN. Call it with no arguments
    to check the configured deployment::

        python -c "import json; from tooluniverse.gnomad_allele_number import \\
check_all_sites_source; print(json.dumps(check_all_sites_source(), indent=2))"

    Args:
        release: gnomAD release the source must be prepared for.
        dataset: dataset the all-sites files must belong to.
        reference_genome: assembly of the all-sites coordinates.
        callsets: callsets that must each be ready.
        directory: directory to check; defaults to the deployment setting.

    Returns:
        ``ready`` plus, per callset, ``ready`` or the failure that stopped it.
    """
    report: Dict[str, Any] = {
        "ready": False,
        "setting": ALL_SITES_ENV,
        "configured_path": None,
        "directory_exists": False,
        "source": None,
        "expected": all_sites_expectation(release, dataset, reference_genome, callsets),
        "callsets": {},
        "actions": [],
    }
    if directory is None:
        directory = configured_all_sites_directory()
    else:
        directory = Path(str(directory)).expanduser()
    if directory is None:
        report["problem"] = {
            "status": "unavailable",
            "reason": "source_not_configured",
            "detail": f"{ALL_SITES_ENV} is not set",
        }
        report["actions"] = [_remedy("source_not_configured", [])]
        return report
    report["configured_path"] = str(directory)
    report["directory_exists"] = directory.is_dir()
    try:
        source = load_all_sites_source(
            directory,
            release=release,
            dataset=dataset,
            reference_genome=reference_genome,
        )
    except AlleleNumberSourceError as exc:
        report["problem"] = {
            "status": exc.outcome,
            "reason": exc.reason,
            "detail": exc.detail,
        }
        report["actions"] = [_remedy(exc.reason, list(callsets))]
        return report
    report["source"] = source.describe()
    problems: Dict[str, List[str]] = {}
    for callset in callsets:
        try:
            index = source.callset(callset)
        except AlleleNumberSourceError as exc:
            report["callsets"][callset] = {
                "status": exc.outcome,
                "reason": exc.reason,
                "detail": exc.detail,
            }
            problems.setdefault(exc.reason, []).append(callset)
        except OSError as exc:
            report["callsets"][callset] = {
                "status": "source_error",
                "reason": "source_unreadable",
                "detail": str(exc),
            }
            problems.setdefault("source_unreadable", []).append(callset)
        else:
            report["callsets"][callset] = {
                "status": "ready",
                "manifest_kind": source.manifest["kind"],
                "checkpoints": len(index.checkpoints),
                "chrom_labels": list(index.labels),
            }
    report["ready"] = not problems
    report["actions"] = [_remedy(reason, names) for reason, names in problems.items()]
    return report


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
    """Per-callset site AN from the pinned v4.1 objects or a prepared local copy."""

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
            mode = arguments.get("source_mode", "auto")
            if mode == "local" or (mode == "auto" and configured_all_sites_directory()):
                source = load_all_sites_source(
                    os.environ.get(ALL_SITES_ENV),
                    release=request["release"],
                    dataset=request["dataset"],
                    reference_genome=request["reference_genome"],
                )
            else:
                from .gnomad_range import RangeSource

                source = RangeSource(
                    self.session, refresh=arguments.get("refresh", False)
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
                row = source.lookup(callset, label, request["pos"])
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
            if request["include_observation"] and alternate["status"] not in {
                "transport_error",
                "unavailable",
            }:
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
        if arguments.get("source_mode", "auto") not in ("auto", "local", "online"):
            return None, "source_mode must be auto, local or online"
        if not isinstance(arguments.get("refresh", False), bool):
            return None, "refresh must be a boolean"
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

    _SELF_TEST_QUERY = gnomADGetVariantPopulations._SELF_TEST_QUERY

    def _lookup_variant(self, request: Dict[str, Any]):
        """Require the same healthy catalog as the populations lookup."""
        dataset, assembly = request["dataset"], request["reference_genome"]
        probe = gnomADGetVariantPopulations._run_positive_self_test(
            self, dataset, assembly
        )
        if probe.get("passed"):
            result = gnomADGraphQLTool.run(
                self,
                {"variantId": request["variant_id"], "dataset": dataset},
                query_schema=_VARIANT_QUERY,
            )
            control = GNOMAD_POSITIVE_CONTROLS[assembly]["variant_id"]
            if result.get("error_code") == "not_found" and parse_variant_id(
                request["variant_id"]
            ) == parse_variant_id(control):
                result = {"status": "error", "error_code": "self_test_failed"}
        else:
            limited = probe.get("error_code") == "rate_limited"
            result = {
                "status": "error",
                "error_code": "rate_limited" if limited else "self_test_failed",
                "error": probe.get("error"),
                "retryable": True,
            }
        lookup: Dict[str, Any] = {
            "self_test": probe,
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
            or variant.get("ref") != request["ref"]
            or variant.get("alt") != request["alt"]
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
            if callset in variant and variant[callset] is None:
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
            elif (
                type(ac) is int
                and ac == 0
                and type(block.get("an")) is int
                and block["an"] > 0
            ):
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
        failures = source_failures(entries)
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
            # Why the deployment could not answer, when it could not. Null when
            # every requested callset answered from a validated source -- a
            # `no_row` is such an answer and never produces a block here.
            "diagnostics": (
                deployment_diagnostics(request, failures) if failures else None
            ),
            "queried_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "pm2_note": _PM2_NOTE,
        }
        return {
            "status": "success",
            "data": data,
            "url": "https://gnomad.broadinstitute.org/api",
        }
