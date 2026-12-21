"""Search a sorted all-sites BGZF object through verified byte ranges."""

from io import BytesIO

from .gnomad_allele_number import (
    _BGZF_MAGIC,
    _parse_row,
    _read_bgzf_block,
    AlleleNumberSourceError,
)

_BLOCK = 65536  # BGZF maximum compressed and uncompressed member size
_PROBE = 2 * _BLOCK  # reach the next header and read at least one full member


def _rows(blob, start, size, columns, order):
    """Yield complete rows with the compressed end of their last member."""
    stream = BytesIO(blob)
    pending = b""
    first = True
    previous = None
    expanded = 0
    while stream.tell() < len(blob):
        offset = stream.tell()
        length, block = _read_bgzf_block(stream)
        end = start + stream.tell()
        if length < 28 or stream.tell() != offset + length or len(block) > _BLOCK:
            raise AlleleNumberSourceError("corrupt_bgzf_block", start + offset)
        if not block:
            if end != size or pending:
                raise AlleleNumberSourceError("unexpected_bgzf_eof", end)
            return
        expanded += len(block)
        if expanded > 8 * 1024 * 1024:
            raise AlleleNumberSourceError("index_scan_exceeded", start)
        lines = (pending + block).split(b"\n")
        pending = lines.pop()
        if len(pending) > _BLOCK:
            raise AlleleNumberSourceError("invalid_all_sites_row")
        for line in lines:
            if first:
                first = False
                # An interior member may begin halfway through a row.
                if not start and line != "\t".join(columns).encode():
                    raise AlleleNumberSourceError("unexpected_columns")
                continue
            try:
                chrom, pos, fields = _parse_row(line)
                an = int(fields[1])
                if (
                    chrom not in order
                    or pos <= 0
                    or fields[0] != f"{chrom}:{pos}"
                    or len(fields) != len(columns)
                    or an < 0
                    or fields[1] != str(an)
                    or any(flag not in ("true", "false") for flag in fields[2:])
                ):
                    raise AlleleNumberSourceError("invalid_all_sites_row")
            except (IndexError, ValueError) as exc:
                raise AlleleNumberSourceError("invalid_all_sites_row") from exc
            key = order[chrom], pos
            if previous is not None and key <= previous:
                raise AlleleNumberSourceError("not_sorted", fields[0])
            previous = key
            yield key, fields, end
    if start + len(blob) == size:
        raise AlleleNumberSourceError("missing_bgzf_eof")


def lookup_by_bisection(read, size, columns, labels, label, pos):
    """Return the exact row, or None for a gap witnessed in a contiguous scan.

    The caller pins a sorted official object and supplies read(start, stop)
    with an exclusive stop. Never infer absence from disjoint samples.
    """
    order = {chrom: index for index, chrom in enumerate(labels)}
    if label not in order:
        raise AlleleNumberSourceError("chrom_label_not_in_source", label, "unavailable")
    if type(pos) is not int or pos <= 0:
        raise AlleleNumberSourceError("invalid_position")
    if (
        type(size) is not int
        or size <= 0
        or len(order) != len(labels)
        or tuple(columns[:2]) != ("locus", "AN")
    ):
        raise AlleleNumberSourceError("invalid_all_sites_metadata")
    target = order[label], pos

    def fetch(start, stop):
        data = read(start, stop)
        if not isinstance(data, (bytes, bytearray)) or len(data) != stop - start:
            raise AlleleNumberSourceError("truncated_range", start)
        return data

    def probe(start):
        data = fetch(start, start + _PROBE)
        skip = data.find(_BGZF_MAGIC) if start else 0
        if not 0 <= skip < _BLOCK:
            raise AlleleNumberSourceError("not_bgzf", start)
        offset = start + skip
        row = next(_rows(data[skip:], offset, size, columns, order), None)
        if row is None:
            raise AlleleNumberSourceError("no_complete_row", offset)
        return offset, row[0], row[2]

    lo, hi, stop = 0, size, size
    lower = upper = None
    if size > 2 * _PROBE:
        _, lower, _ = probe(0)  # verify header and first row
        if target < lower:
            return None
    while hi - lo > 2 * _PROBE:
        offset, key, end = probe((lo + hi) // 2)
        if key <= lower or (upper is not None and key >= upper):
            raise AlleleNumberSourceError("not_sorted", offset)
        if key <= target:
            lo, lower = offset, key
        else:
            hi, upper, stop = offset, key, end

    # Re-read both anchors and every member between them, including split rows.
    first = result = None
    confirmed_upper = upper is None
    for key, fields, _ in _rows(fetch(lo, stop), lo, size, columns, order):
        if first is None:
            first = key
        if key == upper:
            confirmed_upper = True
        if key == target:
            result = {
                "locus": fields[0],
                "chrom": label[3:] if label.startswith("chr") else label,
                "pos": pos,
                "an": int(fields[1]),
                "flags": dict(zip(columns[2:], fields[2:])),
            }
    if first is None or (lower is not None and first != lower) or not confirmed_upper:
        raise AlleleNumberSourceError("unconfirmed_range", lo)
    return result
