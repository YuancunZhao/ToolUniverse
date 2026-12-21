#!/usr/bin/env python3
"""Check online gnomAD v4.1 site ANs using the active Python installation.

    python scripts/verify_gnomad_online.py --repeat 2
    python scripts/verify_gnomad_online.py --exome exomes.tsv.bgz --genome genomes.tsv.bgz --reference-only > reference.jsonl
    python scripts/verify_gnomad_online.py --reference-jsonl reference.jsonl --bisection

Supply trusted, complete, sorted official BGZF files for independent comparison.
Without files, compare the default loci against pinned v4.1 reference values.
"""

import argparse
import gzip
import json
import os
import tempfile
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

_CHROMS = [f"chr{i}" for i in range(1, 23)] + ["chrX", "chrY", "chrM"]
# Extracted with --reference-only from the official v4.1 exome BGZF.
_EXOME_AN = {
    "chr1:1": None,
    "chr1:11719": 0,
    "chr1:55039909": 1413216,
    "chr1:237773547": 1440012,
    "chrX:10001": None,
}
_GENOME_AN = {
    "chr1:1": None,
    "chr1:11719": 0,
    "chr1:55039909": 152174,
    "chr1:237773547": 152328,
    "chrX:10001": 0,
}
_CHUNK = 4 * 1024 * 1024
_CALLSETS = ("exome", "genome")


def _key(locus):
    chrom, position = locus.split(":")
    pos = int(position)
    if pos < 1 or str(pos) != position:
        raise ValueError(f"invalid locus {locus!r}")
    return _CHROMS.index(chrom), pos


def _scan(path, callset, loci):
    """Search only chunks that cross a requested coordinate, independent of TU."""
    pending = sorted(loci, key=_key, reverse=True)
    rows = dict.fromkeys(loci)
    with gzip.open(path, "rb") as stream:
        header = stream.readline().split()
        if header[:2] != [b"locus", b"AN"] or len(header) != (
            6 if callset == "exome" else 2
        ):
            raise ValueError(f"unexpected {callset} header in {path}")
        previous = None
        while pending and (chunk := stream.read(_CHUNK)):
            if not chunk.endswith(b"\n"):
                chunk += stream.readline()
            if not chunk.endswith(b"\n"):
                raise ValueError(f"partial row in {path}")
            last = chunk.rfind(b"\n", 0, -1) + 1
            end = _key(chunk[last:].split(b"\t", 1)[0].decode())
            if previous is not None and end <= previous:
                raise ValueError(f"unsorted reference {path}")
            previous = end
            if _key(pending[-1]) > end:
                continue
            chunk = b"\n" + chunk
            while pending and _key(pending[-1]) <= end:
                locus = pending.pop()
                start = chunk.find(b"\n" + locus.encode() + b"\t")
                if start >= 0:
                    fields = chunk[start + 1 : chunk.index(b"\n", start + 1)].split(
                        b"\t"
                    )
                    if len(fields) != len(header) or not fields[1].isdigit():
                        raise ValueError(f"invalid {locus} in {path}")
                    rows[locus] = int(fields[1])
        if previous is None:
            raise ValueError(f"empty reference {path}")
    return rows


def _references(args):
    if args.reference_jsonl:
        refs = {}
        for line in args.reference_jsonl.read_text().splitlines():
            row = json.loads(line)
            callset, locus, an = row["callset"], row["locus"], row["reference_an"]
            _key(locus)
            if (
                callset not in _CALLSETS
                or (callset, locus) in refs
                or (an is not None and (type(an) is not int or an < 0))
            ):
                raise ValueError(f"invalid reference for {callset} {locus}")
            if not args.locus or locus in args.locus:
                refs[callset, locus] = an
        if not refs or set(args.locus or []) - {locus for _, locus in refs}:
            raise ValueError("missing reference loci")
        return refs
    loci = sorted(set(args.locus or _EXOME_AN), key=_key)
    refs = {}
    for callset in _CALLSETS:
        path = getattr(args, callset)
        if path:
            for locus, an in _scan(path, callset, loci).items():
                refs[callset, locus] = an
    return refs


def _online(args, refs):
    from tooluniverse import gnomad_allele_number as module

    tool = module.gnomADGetSiteAlleleNumber({"name": "gnomad_get_site_allele_number"})
    checks = refs or [(c, site) for c in _CALLSETS for site in args.locus or _EXOME_AN]
    failed = False
    for callset, locus in checks:
        chrom, pos = locus.split(":")
        request = {
            "chrom": chrom,
            "pos": int(pos),
            "callsets": [callset],
            "include_observation": False,
        }
        record = {"callset": callset, "locus": locus, "module": module.__file__}
        if refs:
            record["reference_an"] = refs[callset, locus]
        elif locus in _EXOME_AN:
            record["reference_an"] = (_EXOME_AN if callset == "exome" else _GENOME_AN)[
                locus
            ]
        previous = None
        for attempt in range(1, args.repeat + 1):
            started = perf_counter()
            try:
                result = tool.run(request)
            except Exception as exc:
                result = {"status": "error", "error": str(exc)}
            data = result.get("data") or {}
            entry = (data.get("callsets") or [{}])[0]
            an = entry.get("an")
            expected_status = (
                "no_row"
                if an is None
                else "zero_denominator"
                if an == 0
                else "verified_positive_an"
            )
            reason = entry.get("reason") or result.get("error")
            ok = (
                result.get("status") == "success"
                and data.get("request", {}).get("normalized_position") == locus
                and entry.get("callset") == callset
                and entry.get("status") == expected_status
                and "an" in entry
                and (an is None or (type(an) is int and an >= 0))
            )
            path = (
                (data.get("source") or {})
                .get("attempts", {})
                .get(callset, {})
                .get("path")
            )
            if not ok:
                reason = reason or "invalid_response"
            elif path != ("C" if args.bisection else "A"):
                reason = "unexpected_lookup_path"
            elif "reference_an" in record and an != record["reference_an"]:
                reason = "reference_mismatch"
            elif attempt > 1 and an != previous:
                reason = "inconsistent_repeat"
            ok = ok and not reason
            previous = an
            failed |= not ok
            print(
                json.dumps(
                    dict(
                        record,
                        attempt=attempt,
                        seconds=round(perf_counter() - started, 4),
                        status=entry.get("status", result.get("status")),
                        an=an,
                        reason=reason,
                        source=data.get("source"),
                        ok=ok,
                    )
                ),
                flush=True,
            )
    return int(failed)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--exome", type=Path)
    parser.add_argument("--genome", type=Path)
    parser.add_argument(
        "--reference-only", action="store_true", help="extract offline JSONL and exit"
    )
    parser.add_argument(
        "--reference-jsonl", type=Path, help="reuse --reference-only output"
    )
    parser.add_argument("--locus", action="append", help="repeatable, e.g. chr1:11719")
    parser.add_argument(
        "--repeat",
        type=int,
        nargs="?",
        const=2,
        default=1,
        help="runs per locus, including the first",
    )
    parser.add_argument(
        "--bisection", action="store_true", help="use an empty range-index directory"
    )
    args = parser.parse_args(argv)
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    if args.reference_jsonl and (args.exome or args.genome):
        parser.error("choose raw files or --reference-jsonl")
    if args.reference_only and not (args.exome or args.genome):
        parser.error("--reference-only requires a raw file")
    try:
        refs = _references(args)
    except (OSError, EOFError, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))
    if args.reference_only:
        for (callset, locus), an in refs.items():
            print(json.dumps(dict(callset=callset, locus=locus, reference_an=an)))
        return 0
    with patch.dict(os.environ), tempfile.TemporaryDirectory() as empty:
        os.environ.pop("TOOLUNIVERSE_GNOMAD_ALL_SITES_DIR", None)
        if args.bisection:
            os.environ["TOOLUNIVERSE_GNOMAD_RANGE_INDEX_DIR"] = empty
        return _online(args, refs)


if __name__ == "__main__":
    raise SystemExit(main())
