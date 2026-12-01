"""Deterministic tiny BGZF all-sites fixture for the gnomAD allele-number adapter.

The official gnomAD v4.1 all-sites files are 1.15 GB (exomes) and 12.0 GB (genomes)
bgzip-compressed TSVs with no published tabix index. These helpers write a
byte-identical miniature in the same format (multi-member gzip with BGZF ``BC``
block-size extra fields) so the adapter's reader, index builder and lookup run
against the real shape without any download.

Rows are modelled on the first lines read from the official files (64 KiB range
reads, 2026-11-30): exomes carry ``locus``, ``AN`` and four region flags, genomes
carry ``locus`` and ``AN`` only. ``chr1:11719`` really is ``AN=0`` in the exome file.
"""

import struct
import zlib

FIXTURE_PREPARED_AT = "2026-12-01T00:00:00Z"

EXOME_COLUMNS = (
    "locus",
    "AN",
    "outside_broad_capture_region",
    "outside_ukb_capture_region",
    "outside_broad_calling_region",
    "outside_ukb_calling_region",
)
GENOME_COLUMNS = ("locus", "AN")

EXOME_FILE = "gnomad.exomes.v4.1.allele_number_all_sites.tsv.bgz"
GENOME_FILE = "gnomad.genomes.v4.1.allele_number_all_sites.tsv.bgz"

# Small enough that ~40 rows span a dozen blocks and several rows straddle a
# block boundary, which is what bgzip does to real files at 64 KiB.
FIXTURE_BLOCK_BYTES = 96


def _bgzf_block(data: bytes) -> bytes:
    """Encode one BGZF block the way htslib does: gzip + FEXTRA + ``BC`` BSIZE."""
    deflater = zlib.compressobj(level=6, method=zlib.DEFLATED, wbits=-15)
    deflated = deflater.compress(data) + deflater.flush()
    # 18 header bytes + deflated data + CRC32 + ISIZE, minus one: BSIZE is the
    # htslib convention for "last byte offset within the block".
    block_size = len(deflated) + 25
    head = (
        b"\x1f\x8b\x08\x04"  # ID1 ID2 CM=deflate FLG=FEXTRA
        + b"\x00\x00\x00\x00"  # MTIME: fixed so the bytes are reproducible
        + b"\x00\xff"  # XFL, OS=unknown
        + struct.pack("<H", 6)  # XLEN
        + b"BC"
        + struct.pack("<HH", 2, block_size)
    )
    tail = struct.pack("<II", zlib.crc32(data) & 0xFFFFFFFF, len(data))
    return head + deflated + tail


BGZF_EOF_MARKER = _bgzf_block(b"")


def write_bgzf(lines, path, block_bytes=FIXTURE_BLOCK_BYTES) -> bytes:
    """Write ``lines`` as a BGZF file split at fixed byte offsets (not row bounds)."""
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    blob = b"".join(
        _bgzf_block(payload[i : i + block_bytes])
        for i in range(0, len(payload), block_bytes)
    )
    blob += BGZF_EOF_MARKER
    with open(path, "wb") as handle:
        handle.write(blob)
    return blob


def _exome_rows():
    # (position, AN, broad_capture, ukb_capture, broad_calling, ukb_calling),
    # in the files' order: grouped by chromosome, ascending position.
    spec = [
        (10001, 0, "true", "true", "false", "true"),
        (11719, 0, "true", "true", "false", "true"),
        (11720, 0, "true", "true", "false", "true"),
        (69511, 1413216, "false", "false", "false", "false"),
        (69512, 1413216, "false", "false", "false", "false"),
        (122161, 0, "true", "true", "false", "true"),
        (55039909, 1413216, "false", "false", "false", "false"),
        (55039910, 1413210, "false", "false", "false", "false"),
        (55051215, 1413216, "false", "false", "false", "false"),
    ]
    rows = [f"chr1:{pos}\t{an}\t{b}\t{u}\t{bc}\t{uc}" for pos, an, b, u, bc, uc in spec]
    rows += [
        "chr2:10001\t0\ttrue\ttrue\tfalse\ttrue",
        "chr2:20000\t1413216\tfalse\tfalse\tfalse\tfalse",
        "chrX:10001\t0\ttrue\ttrue\tfalse\ttrue",
        "chrX:1000000\t741482\tfalse\tfalse\tfalse\tfalse",
        "chrY:10001\t0\ttrue\ttrue\tfalse\ttrue",
        "chrY:2781480\t1413216\tfalse\tfalse\tfalse\tfalse",
        "chrM:1\t0\ttrue\ttrue\tfalse\ttrue",
        "chrM:750\t1413216\tfalse\tfalse\tfalse\tfalse",
    ]
    return ["\t".join(EXOME_COLUMNS)] + rows


def _genome_rows():
    spec = [
        (10001, 16),
        (10002, 16),
        (10003, 16),
        (69511, 152174),
        (69512, 152174),
        (55039909, 152174),
        (55039910, 152174),
        (55051215, 152170),
    ]
    rows = [f"chr1:{pos}\t{an}" for pos, an in spec]
    rows += [
        "chr2:10001\t152174",
        "chr2:20000\t152174",
        "chrX:10001\t0",
        "chrX:1000000\t74148",
        "chrY:10001\t0",
        "chrY:2781480\t152174",
        "chrM:1\t0",
        "chrM:750\t152174",
    ]
    return ["\t".join(GENOME_COLUMNS)] + rows


def fixture_lines(callset):
    if callset == "exome":
        return _exome_rows()
    if callset == "genome":
        return _genome_rows()
    raise ValueError(f"unsupported callset: {callset!r}")


def build_fixture_directory(directory, kind="fixture"):
    """Write the complete all-sites fixture (data, index, manifest) into ``directory``.

    The index and manifest are produced by the adapter's own preparation code, so
    the committed fixture is exactly what a deployment would prepare from the
    official file -- only the size, the hash and ``kind`` differ.
    """
    import json
    from pathlib import Path

    from tooluniverse.gnomad_allele_number import (
        OFFICIAL_ALL_SITES_RELEASES,
        prepare_all_sites_index,
    )

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    release = OFFICIAL_ALL_SITES_RELEASES["4.1"]
    manifest = {
        "format": "tooluniverse-gnomad-all-sites-v1",
        "kind": kind,
        "provider": "gnomAD",
        "provider_url": "https://gnomad.broadinstitute.org",
        "release": "4.1",
        "release_url": release["release_url"],
        "dataset": "gnomad_r4",
        "reference_genome": "GRCh38",
        "callsets": {},
    }
    for callset, official in release["callsets"].items():
        data_path = directory / official["file"]
        blob = write_bgzf(fixture_lines(callset), data_path)
        index_path = directory / (official["file"] + ".tui.tsv")
        stats = prepare_all_sites_index(
            data_path,
            index_path,
            callset=callset,
            prepared_at=FIXTURE_PREPARED_AT,
        )
        assert stats["size_bytes"] == len(blob)
        entry = {
            "file": official["file"],
            "index": index_path.name,
            "source_url": official["source_url"],
            "size_bytes": stats["size_bytes"],
            "sha256": stats["data_sha256"],
            "rows": stats["rows"],
            "checkpoints": stats["checkpoints"],
            "columns": list(stats["columns"]),
            "prepared_at": FIXTURE_PREPARED_AT,
            # Only a real official download can satisfy the official size and
            # digest checks; the fixture never claims the official digest.
            "official_md5_base64": (
                None if kind == "fixture" else official["official_md5_base64"]
            ),
            "official_size_bytes": official["official_size_bytes"],
        }
        manifest["callsets"][callset] = entry
    (directory / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return directory


def fixture_digests(directory):
    """SHA-256 of every fixture file, keyed by file name (determinism proof)."""
    import hashlib
    from pathlib import Path

    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(Path(directory).iterdir())
        if path.is_file()
    }
