"""Verified random access to the immutable gnomAD v4.1 all-sites objects."""

import hashlib
import io
import os
import struct
import tempfile
import time
from bisect import bisect_right
from pathlib import Path

import requests

from .gnomad_allele_number import (
    AlleleNumberSourceError,
    OFFICIAL_ALL_SITES_RELEASES,
    _parse_row,
    _read_bgzf_block,
)

# Each entry covers a group of consecutive BGZF members. A checkpoint is
# the first complete row after the first newline (header in the first group).
RECORD = struct.Struct(">BIQ32s")
GROUP_BYTES = 256 * 1024
LABELS = tuple(f"chr{i}" for i in range(1, 23)) + ("chrX", "chrY", "chrM")
INDEX_DIR = Path(__file__).parent / "data" / "gnomad"
OBJECTS = OFFICIAL_ALL_SITES_RELEASES["4.1"]["callsets"]
GENERATIONS = {"exome": "1713312294386520", "genome": "1713312294896637"}
INDEX_DIGESTS = {
    "exome": "dc3a32bf54d3e911eda5d71f56a0fdaa29d53e04ecafb6166b9bff08c05897fa",
    "genome": "eca2464e628772e488931d3612e877d43381129e75f29b0c377ba9dce7907302",
}


def index_name(callset):
    return f"gnomad.{callset}.v4.1.an.idx"


def build_index(stream, spec, group_bytes=GROUP_BYTES):
    """Maintainer only. Bind every compressed byte before releasing an index."""
    checksum = hashlib.md5(usedforsecurity=False)
    full = hashlib.sha256()
    offset = 0
    index = bytearray()
    previous = None
    remaining = spec["official_size_bytes"]
    while remaining:
        # Official objects have BC as the first gzip extra subfield.
        buf = stream.read(min(remaining, group_bytes + 65536))
        end = 0
        while end < len(buf) and (end < group_bytes or len(buf) == remaining):
            if (
                buf[end : end + 4] != b"\x1f\x8b\x08\x04"
                or buf[end + 12 : end + 16] != b"BC\x02\x00"
            ):
                raise AlleleNumberSourceError("invalid_bgzf_header", offset + end)
            length = int.from_bytes(buf[end + 16 : end + 18], "little") + 1
            if length < 28 or end + length > len(buf):
                raise AlleleNumberSourceError("truncated_bgzf", offset + end)
            end += length
        if not end:
            raise AlleleNumberSourceError("truncated_bgzf", offset)
        compressed = buf[:end]
        stream.seek(offset + end)
        checksum.update(compressed)
        full.update(compressed)
        head = io.BytesIO(compressed)
        data = b""
        while data.count(b"\n") < 2 and head.tell() < end:
            data += _read_bgzf_block(head)[1]
        fields = data.split(b"\n", 2)
        if not offset and fields[0] != "\t".join(spec["columns"]).encode():
            raise AlleleNumberSourceError("unexpected_columns")
        if len(fields) != 3:
            raise AlleleNumberSourceError("incomplete_checkpoint", offset)
        label, pos, _ = _parse_row(fields[1])
        key = LABELS.index(label), pos
        if previous and previous >= key:
            raise AlleleNumberSourceError("not_sorted", offset)
        index.extend(RECORD.pack(*key, offset, hashlib.sha256(compressed).digest()))
        previous = key
        offset += end
        remaining -= end
    if stream.read(1) or checksum.hexdigest() != spec["official_md5_hex"]:
        raise AlleleNumberSourceError("official_object_mismatch")
    return bytes(index), full.hexdigest()


def _indexed_row(read, index, size, columns, label, pos):
    """Scan at most two authenticated groups, including the straddling row."""
    target = LABELS.index(label), pos
    records = list(RECORD.iter_unpack(index))
    i = max(0, bisect_right(records, target + (size,)) - 1)
    pending = b""
    for group in range(i, min(i + 2, len(records))):
        _, _, start, digest = records[group]
        stop = records[group + 1][2] if group + 1 < len(records) else size
        compressed = read(start, stop, digest.hex())
        stream = io.BytesIO(compressed)
        raw = bytearray()
        while stream.tell() < len(compressed):
            raw.extend(_read_bgzf_block(stream)[1])
        # First line is a header or the previous group's final row. The
        # second group's first complete checkpoint already exceeds target.
        head, sep, rest = raw.partition(b"\n")
        if not sep:
            raise AlleleNumberSourceError("incomplete_checkpoint", start)
        if group == i:
            body = rest
        else:
            body = pending + head + b"\n"
        prefix = f"\n{label}:{pos}\t".encode()
        data = b"\n" + body
        match = data.find(prefix)
        if match >= 0:
            end = data.find(b"\n", match + 1)
            if end >= 0:
                _, _, fields = _parse_row(data[match + 1 : end])
                if len(fields) != len(columns) or not fields[1].isdigit():
                    raise AlleleNumberSourceError("invalid_all_sites_row")
                return {
                    "locus": fields[0],
                    "chrom": label[3:],
                    "pos": pos,
                    "an": int(fields[1]),
                    "flags": dict(zip(columns[2:], fields[2:])),
                }
        pending = data.rsplit(b"\n", 1)[-1]
    if pending:
        raise AlleleNumberSourceError("truncated_last_row")
    return None


class RangeSource:
    """One lookup with a shared bounded transfer budget across A and C."""

    MAX_BYTES = 12 * 1024 * 1024
    MAX_REQUESTS = 64
    MAX_SECONDS = 60

    def __init__(self, session, refresh=False):
        self.session = session
        self.refresh = refresh
        self.started = time.monotonic()
        self.requests = self.bytes = self.cache_hits = 0
        self.provenance = {}
        self.attempts = {}

    def describe(self):
        return {
            "kind": "remote_all_sites",
            "release": "4.1",
            "dataset": "gnomad_r4",
            "reference_genome": "GRCh38",
            "requests": self.requests,
            "bytes": self.bytes,
            "cache_hits": self.cache_hits,
            "elapsed_seconds": round(time.monotonic() - self.started, 3),
            "attempts": self.attempts,
        }

    def source_block(self, callset):
        return self.provenance[callset]

    def _get(self, callset, start, stop):
        # Only retry a failed connection before receiving a response. Never
        # retry or downgrade a bad range, digest, certificate or a rate limit.
        before = self.bytes
        try:
            return self._read_once(callset, start, stop)
        except AlleleNumberSourceError as exc:
            cause = exc.__cause__
            if not isinstance(cause, requests.ConnectionError) or isinstance(
                cause, requests.Timeout
            ):
                raise
            if (
                isinstance(cause, requests.exceptions.SSLError)
                and "EOF" not in str(cause).upper()
            ):
                raise
            if (
                self.bytes != before
                or self.MAX_SECONDS - (time.monotonic() - self.started) < 1
            ):
                raise
            self.attempts[callset]["retry_reason"] = type(cause).__name__
            time.sleep(0.5)
        return self._read_once(callset, start, stop)

    def _read_once(self, callset, start, stop):
        spec = OBJECTS[callset]
        size = spec["official_size_bytes"]
        remaining = self.MAX_SECONDS - (time.monotonic() - self.started)
        if not 0 <= start < stop <= size or stop - start > 512 * 1024:
            raise AlleleNumberSourceError("invalid_range")
        if (
            remaining <= 0
            or self.requests >= self.MAX_REQUESTS
            or self.bytes + stop - start > self.MAX_BYTES
        ):
            raise AlleleNumberSourceError(
                "range_budget_exhausted", outcome="unavailable"
            )
        self.requests += 1
        try:
            with self.session.get(
                spec["source_url"],
                params={"generation": GENERATIONS[callset]},
                headers={
                    "Range": f"bytes={start}-{stop - 1}",
                    "Accept-Encoding": "identity",
                },
                timeout=min(remaining, 12),
                stream=True,
                allow_redirects=False,
            ) as resp:
                h = resp.headers
                if resp.status_code == 429:
                    raise AlleleNumberSourceError(
                        "rate_limited",
                        {"retry_after": h.get("Retry-After")},
                        "transport_error",
                    )
                if resp.status_code != 206:
                    raise AlleleNumberSourceError(
                        "unexpected_range_status", resp.status_code, "transport_error"
                    )
                if (
                    h.get("Content-Range") != f"bytes {start}-{stop - 1}/{size}"
                    or h.get("Content-Length") != str(stop - start)
                    or h.get("Content-Encoding", "identity") != "identity"
                    or h.get("x-goog-generation") != GENERATIONS[callset]
                    or h.get("ETag") != '"' + spec["official_md5_hex"] + '"'
                ):
                    raise AlleleNumberSourceError("range_identity_mismatch")
                buf = bytearray()
                for chunk in resp.iter_content(16384):
                    self.bytes += len(chunk)
                    if (
                        time.monotonic() - self.started >= self.MAX_SECONDS
                        or len(buf) + len(chunk) > stop - start
                    ):
                        raise AlleleNumberSourceError("range_budget_exhausted")
                    buf.extend(chunk)
                if len(buf) != stop - start:
                    raise AlleleNumberSourceError("truncated_range")
                return bytes(buf)
        except requests.RequestException as exc:
            raise AlleleNumberSourceError(
                "range_transport_error", type(exc).__name__, "transport_error"
            ) from exc

    def lookup(self, callset, label, pos):
        from .utils import get_user_cache_dir

        if label not in LABELS:
            raise AlleleNumberSourceError(
                "chrom_label_not_in_source", list(LABELS), "unavailable"
            )
        spec = OBJECTS[callset]
        size = spec["official_size_bytes"]
        columns = spec["columns"]
        directory = Path(os.getenv("TOOLUNIVERSE_GNOMAD_RANGE_INDEX_DIR") or INDEX_DIR)
        path = directory / index_name(callset)
        info = {
            "path": "A",
            "generation": GENERATIONS[callset],
            "ranges": [],
            "network_status": "not_requested",
            "cache_hits": 0,
        }
        self.attempts[callset] = info
        # Do not put volatile timings or cache state in content-addressed receipts.
        source = {
            "kind": "remote_all_sites",
            "provider": "gnomAD",
            "manifest_kind": "official",
            "release": "4.1",
            "dataset": "gnomad_r4",
            "reference_genome": "GRCh38",
            "callset": callset,
            "source_url": spec["source_url"],
            "generation": GENERATIONS[callset],
            "size_bytes": size,
            "official_md5_hex": spec["official_md5_hex"],
        }
        self.provenance[callset] = source
        cache = (
            Path(
                os.getenv("TOOLUNIVERSE_CACHE_DIR") or get_user_cache_dir()
            ).expanduser()
            / "gnomad"
            / "4.1"
            / callset
            / GENERATIONS[callset]
        )

        def read(start, stop, digest=None):
            info["ranges"].append([start, stop])
            entry = cache / digest if digest else None
            if entry and not self.refresh:
                try:
                    with entry.open("rb") as saved:
                        data = saved.read(stop - start + 1)
                except OSError:
                    pass
                else:
                    if (
                        len(data) != stop - start
                        or hashlib.sha256(data).hexdigest() != digest
                    ):
                        raise AlleleNumberSourceError("cache_digest_mismatch")
                    self.cache_hits += 1
                    info["cache_hits"] += 1
                    return data
            try:
                data = self._get(callset, start, stop)
            except AlleleNumberSourceError:
                info["network_status"] = "failed"
                raise
            info["network_status"] = "received"
            if not entry:
                return data
            if hashlib.sha256(data).hexdigest() != digest:
                raise AlleleNumberSourceError("block_digest_mismatch")
            tmp_path = None
            try:
                entry.parent.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=entry.parent, delete=False) as tmp:
                    tmp_path = Path(tmp.name)
                    tmp.write(data)
                os.replace(tmp.name, entry)
            except OSError as exc:
                info["cache_warning"] = str(exc)
            finally:
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)
            return data

        try:
            with path.open("rb") as f:
                index = f.read(8 * 1024 * 1024 + 1)
        except (FileNotFoundError, TimeoutError) as exc:
            return self._fallback(callset, label, pos, read, exc)
        digest = hashlib.sha256(index).hexdigest()
        if (
            not index
            or digest != INDEX_DIGESTS.get(callset)
            or len(index) % RECORD.size
        ):
            raise AlleleNumberSourceError("index_digest_mismatch")
        source.update(
            method="indexed_range",
            index_sha256=digest,
            integrity="pinned generation, index and group SHA-256, BGZF CRC",
        )
        return _indexed_row(read, index, size, columns, label, pos)

    def _fallback(self, callset, label, pos, read, exc):
        from .gnomad_bisection import lookup_by_bisection

        info = self.attempts[callset]
        info.update(
            path="C",
            fallback_reason="index_missing"
            if isinstance(exc, FileNotFoundError)
            else "index_timeout",
        )
        spec = OBJECTS[callset]
        self.provenance[callset].update(
            method="bgzf_bisection",
            integrity="pinned generation, object ETag and BGZF CRC; no independent group digest",
        )
        row = lookup_by_bisection(
            read, spec["official_size_bytes"], spec["columns"], LABELS, label, pos
        )
        if row is None or row["an"] <= 0:
            info["needs_review"] = True
        return row


def valid_remote_receipt(observation):
    """Recheck the pinned v4.1 object and row when consuming a stored receipt."""
    from .gnomad_allele_number import parse_variant_id

    source = observation.get("source")
    callset = observation.get("callset")
    if not isinstance(source, dict) or callset not in ("exome", "genome"):
        return False
    spec = OBJECTS[callset]
    if (
        source.get("kind") != "remote_all_sites"
        or source.get("provider") != "gnomAD"
        or source.get("source_url") != spec["source_url"]
        or source.get("generation") != GENERATIONS[callset]
        or source.get("official_md5_hex") != spec["official_md5_hex"]
        or source.get("size_bytes") != spec["official_size_bytes"]
    ):
        return False
    if source.get("method") == "indexed_range":
        if not source.get("index_sha256") or source[
            "index_sha256"
        ] != INDEX_DIGESTS.get(callset):
            return False
    elif source.get("method") != "bgzf_bisection" or "index_sha256" in source:
        return False
    try:
        chrom, pos, ref, alt = parse_variant_id(observation.get("variant_id") or "")
    except (ValueError, TypeError):
        return False
    row = observation.get("row")
    return (
        len(ref) == len(alt) == 1
        and ref != alt
        and isinstance(row, dict)
        and row.get("locus") == observation.get("locus") == f"chr{chrom}:{pos}"
        and row.get("chrom") == observation.get("chrom") == chrom
        and row.get("pos") == observation.get("pos") == pos
        and type(row.get("an")) is int
        and row["an"] == observation.get("an")
        and row["an"] > 0
    )
