"""Range search over deterministic BGZF data, with no transport or cache."""

import struct

import pytest

from helpers.gnomad_all_sites_fixture import (
    BGZF_EOF_MARKER,
    EXOME_COLUMNS,
    GENOME_COLUMNS,
    _bgzf_block,
    fixture_lines,
    write_bgzf,
)
from tooluniverse.gnomad_allele_number import AlleleNumberSourceError
from tooluniverse.gnomad_bisection import lookup_by_bisection

pytestmark = pytest.mark.unit
LABELS = ("chr1", "chr2", "chr10", "chrX", "chrY", "chrM")


def _lookup(blob, pos, label="chr1", columns=GENOME_COLUMNS):
    def read(start, stop):
        assert 0 <= start < stop <= len(blob)
        return blob[start:stop]

    return lookup_by_bisection(read, len(blob), columns, LABELS, label, pos)


@pytest.mark.parametrize("block_bytes", [1, 47, 65536])
def test_split_header_and_rows_including_zero(tmp_path, block_bytes):
    """Reassemble arbitrarily split TSV data without discarding a zero AN."""
    lines = fixture_lines("exome")
    blob = write_bgzf(lines, tmp_path / "test.bgz", block_bytes)
    for line in lines[1:]:
        locus, an, *flags = line.split("\t")
        chrom, pos = locus.split(":")
        assert _lookup(blob, int(pos), chrom, EXOME_COLUMNS) == {
            "locus": locus,
            "chrom": chrom[3:],
            "pos": int(pos),
            "an": int(an),
            "flags": dict(zip(EXOME_COLUMNS[2:], flags)),
        }
    assert _lookup(blob, 1, "chr1", EXOME_COLUMNS) is None
    assert _lookup(blob, 11721, "chr1", EXOME_COLUMNS) is None
    assert _lookup(blob, 1, "chr10", EXOME_COLUMNS) is None
    assert _lookup(blob, 751, "chrM", EXOME_COLUMNS) is None


def test_bisects_large_file_across_members_and_chromosomes(tmp_path):
    """Bisect by chromosome rank and position, independent of row boundaries."""
    lines = ["locus\tAN"] + [
        f"{chrom}:{pos}\t{pos}" for chrom in LABELS for pos in range(2, 6001, 2)
    ]
    blob = write_bgzf(lines, tmp_path / "test.bgz", block_bytes=9)
    requests = []

    def read(start, stop):
        assert 0 <= start < stop <= len(blob)
        requests.append(stop - start)
        return blob[start:stop]

    for chrom, pos in [
        ("chr1", 2),
        ("chr2", 6001),
        ("chr10", 3000),
        ("chr10", 3001),
        ("chrM", 6000),
        ("chrM", 6001),
    ]:
        requests.clear()
        result = lookup_by_bisection(
            read, len(blob), GENOME_COLUMNS, LABELS, chrom, pos
        )
        if pos % 2:
            assert result is None
        else:
            assert result == {
                "locus": f"{chrom}:{pos}",
                "chrom": chrom[3:],
                "pos": pos,
                "an": pos,
                "flags": {},
            }
        assert 2 < len(requests) < 40
        assert sum(requests) < len(blob)


@pytest.mark.parametrize(
    "raw",
    [
        b"locus\tAN\n",
        b"wrong\tAN\nchr1:1\t0\n",
        b"locus\tAN\nchr1:2\t1",
        b"locus\tAN\nchr1:0\t1\n",
        b"locus\tAN\nchr1:1\t-1\n",
        b"locus\tAN\nchr1:1\t1\textra\n",
        b"locus\tAN\nchr1:1\n",
        b"locus\tAN\nchr1:1\t\xff\n",
        b"locus\tAN\nchrZ:1\t0\n",
        b"locus\tAN\nchr1:3\t1\nchr1:2\t0\n",
        b"locus\tAN\nchr1:2\t1\nchr1:2\t0\n",
        b"locus\tAN\nchr10:1\t0\nchr2:1\t0\n",
    ],
)
def test_invalid_rows_never_mean_absence(raw):
    """Reject unsorted, incomplete or malformed rows even for a missing target."""
    with pytest.raises(AlleleNumberSourceError):
        _lookup(_bgzf_block(raw) + BGZF_EOF_MARKER, 2)


def test_corrupt_truncated_or_interior_eof_never_means_absence():
    """Validate checksums, block boundaries and the final BGZF marker."""
    data = _bgzf_block(b"locus\tAN\nchr1:1\t0\n")
    broken = bytearray(data)
    broken[-8] ^= 1
    for blob in (
        broken + BGZF_EOF_MARKER,
        data,
        data + BGZF_EOF_MARKER[:-1],
        data + BGZF_EOF_MARKER * 2,
        data + b"garbage" + BGZF_EOF_MARKER,
    ):
        with pytest.raises(AlleleNumberSourceError):
            _lookup(blob, 2)


def test_unknown_label_and_short_read_are_errors():
    """Distinguish an unsupported chromosome or interrupted read from a gap."""
    with pytest.raises(AlleleNumberSourceError, match="chrom_label_not_in_source"):
        _lookup(b"", 1, "chrZ")
    with pytest.raises(AlleleNumberSourceError, match="truncated_range"):
        lookup_by_bisection(lambda a, b: b"", 100, GENOME_COLUMNS, LABELS, "chr1", 1)


def test_genome_scale_range_budget():
    """Generate only requested members of a virtual 12 GB sorted BGZF file."""
    width = 4096
    count = 3_000_000
    size = width * count + len(BGZF_EOF_MARKER)
    requests = []

    def member(index):
        if index == count:
            return BGZF_EOF_MARKER
        pos = index * 4 + 1
        header = b"locus\tAN\n" if not index else b""
        data = _bgzf_block(header + f"chr1:{pos}\t0\nchr1:{pos + 2}\t6\n".encode())
        # Pad the gzip extra field for direct addressing without storing an index.
        pad = width - len(data)
        return (
            data[:10]
            + struct.pack("<H", 6 + pad)
            + data[12:16]
            + struct.pack("<H2sH", width - 1, b"ZZ", pad - 4)
            + bytes(pad - 4)
            + data[18:]
        )

    def read(start, stop):
        assert 0 <= start < stop <= size
        requests.append(stop - start)
        chunks = range(start // width, (stop - 1) // width + 1)
        offset = start % width
        return b"".join(map(member, chunks))[offset : offset + stop - start]

    for pos, expected in [
        (7000001, 0),
        (7000002, None),
        (7000003, 6),
        (12000000, None),
    ]:
        requests.clear()
        row = lookup_by_bisection(read, size, GENOME_COLUMNS, LABELS, "chr1", pos)
        assert (row and row["an"]) == expected
        assert len(requests) < 40
        assert sum(requests) <= 6 * 1024 * 1024
