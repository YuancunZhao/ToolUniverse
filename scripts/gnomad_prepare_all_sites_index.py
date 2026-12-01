#!/usr/bin/env python3
"""Prepare an opt-in local index for one official gnomAD v4.1 all-sites file.

gnomAD v4.1 publishes allele numbers for every called site as two bgzip TSVs
(exomes 1.15 GB, genomes 12.0 GB) with no tabix index, so no bounded remote
lookup exists. Run this once per deployment and per callset; it streams the
downloaded file, verifies it against the official object's size and MD5, and
writes a sparse block index plus a manifest that
``gnomad_get_site_allele_number`` validates before every lookup.

Setup (one-time, per deployment):

    # 1. Download the official objects (no per-call download is ever made).
    #    Source: https://gnomad.broadinstitute.org/downloads#v4-all-sites-allele-number
    BASE=https://storage.googleapis.com/gcp-public-data--gnomad/release/4.1/tsv
    DL=/path/to/downloads
    curl -fL --retry 5 -o "$DL/gnomad.exomes.v4.1.allele_number_all_sites.tsv.bgz" \\
        "$BASE/exomes/gnomad.exomes.v4.1.allele_number_all_sites.tsv.bgz"
    curl -fL --retry 5 -o "$DL/gnomad.genomes.v4.1.allele_number_all_sites.tsv.bgz" \\
        "$BASE/genomes/gnomad.genomes.v4.1.allele_number_all_sites.tsv.bgz"

    # 2. Index each callset into the directory the tool will read.
    OUT=/path/to/gnomad-all-sites
    python scripts/gnomad_prepare_all_sites_index.py --callset exome \\
        --file "$DL/gnomad.exomes.v4.1.allele_number_all_sites.tsv.bgz" --out-dir "$OUT"
    python scripts/gnomad_prepare_all_sites_index.py --callset genome \\
        --file "$DL/gnomad.genomes.v4.1.allele_number_all_sites.tsv.bgz" --out-dir "$OUT"

    # 3. Opt the deployment in.
    export TOOLUNIVERSE_GNOMAD_ALL_SITES_DIR="$OUT"

The manifest is written with ``kind: "official"`` only when the file's size and
MD5 equal the official object's (public GCS listing, verified 2026-12-01);
anything else is refused unless ``--fixture`` is given, which labels the source
``kind: "fixture"`` on every receipt so it can never pass for the real data.
"""

import argparse
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from tooluniverse.gnomad_allele_number import (  # noqa: E402
    ALL_SITES_ENV,
    ALL_SITES_MANIFEST_FORMAT,
    INDEX_SUFFIX,
    MANIFEST_NAME,
    OFFICIAL_ALL_SITES_RELEASES,
    PROVIDER,
    PROVIDER_URL,
    AlleleNumberSourceError,
    prepare_all_sites_index,
)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--callset", required=True, choices=("exome", "genome"))
    parser.add_argument("--file", required=True, help="local official .tsv.bgz")
    parser.add_argument(
        "--out-dir", required=True, help="directory for the index and manifest"
    )
    parser.add_argument(
        "--release", default="4.1", choices=tuple(OFFICIAL_ALL_SITES_RELEASES)
    )
    parser.add_argument(
        "--keep-download",
        action="store_true",
        help="copy the data file into --out-dir instead of moving it (default: move)",
    )
    parser.add_argument(
        "--fixture",
        action="store_true",
        help="accept a file that is not the official object and label the source kind=fixture",
    )
    args = parser.parse_args(argv)

    release = OFFICIAL_ALL_SITES_RELEASES[args.release]
    official = release["callsets"][args.callset]
    source = Path(args.file).expanduser()
    out_dir = Path(args.out_dir).expanduser()
    if not source.is_file():
        parser.error(f"{source} does not exist")
    if source.is_symlink():
        parser.error(f"{source} is a symlink; the official file must be a regular file")
    out_dir.mkdir(parents=True, exist_ok=True)
    data_path = out_dir / official["file"]
    if data_path.exists():
        parser.error(
            f"{data_path} already exists; remove it or choose another --out-dir"
        )
    if source.resolve() != data_path.resolve():
        (shutil.copy2 if args.keep_download else shutil.move)(
            str(source), str(data_path)
        )

    print(f"indexing {data_path} ({data_path.stat().st_size:,} bytes) ...", flush=True)
    try:
        stats = prepare_all_sites_index(
            data_path,
            data_path.with_name(data_path.name + INDEX_SUFFIX),
            callset=args.callset,
            release=args.release,
        )
    except AlleleNumberSourceError as exc:
        if not args.keep_download and not source.exists():
            shutil.move(str(data_path), str(source))
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(
        f"rows={stats['rows']:,} checkpoints={stats['checkpoints']:,} "
        f"chromosomes={len(stats['chrom_labels'])} sha256={stats['data_sha256']}"
    )

    size_ok = stats["size_bytes"] == official["official_size_bytes"]
    md5_ok = stats["data_md5_hex"] == official["official_md5_hex"]
    if args.fixture:
        kind = "fixture"
        official_md5 = None
        print(
            "warning: --fixture given; the source is labelled kind=fixture and is never evidence"
        )
    elif size_ok and md5_ok:
        kind = "official"
        official_md5 = official["official_md5_base64"]
    else:
        # Leave the deployment as it was: drop the index and put the download back.
        data_path.with_name(data_path.name + INDEX_SUFFIX).unlink(missing_ok=True)
        if not args.keep_download and not source.exists():
            shutil.move(str(data_path), str(source))
        else:
            data_path.unlink(missing_ok=True)
        print(
            "error: the file is not the official object "
            f"(size {'ok' if size_ok else 'MISMATCH'}, md5 {'ok' if md5_ok else 'MISMATCH'}); "
            "nothing was written to the manifest. Re-download it from "
            f"{official['source_url']} or pass --fixture for a clearly labelled test source.",
            file=sys.stderr,
        )
        return 3

    manifest_path = out_dir / MANIFEST_NAME
    manifest = (
        json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest_path.is_file() and not manifest_path.is_symlink()
        else {
            "format": ALL_SITES_MANIFEST_FORMAT,
            "kind": kind,
            "provider": PROVIDER,
            "provider_url": PROVIDER_URL,
            "release": args.release,
            "release_url": release["release_url"],
            "dataset": release["dataset"],
            "reference_genome": release["reference_genome"],
            "callsets": {},
        }
    )
    if (
        manifest.get("format") != ALL_SITES_MANIFEST_FORMAT
        or manifest.get("release") != args.release
    ):
        print(
            f"error: {manifest_path} belongs to another format or release",
            file=sys.stderr,
        )
        return 4
    manifest["kind"] = kind
    manifest["callsets"][args.callset] = {
        "file": official["file"],
        "index": data_path.name + INDEX_SUFFIX,
        "source_url": official["source_url"],
        "size_bytes": stats["size_bytes"],
        "sha256": stats["data_sha256"],
        "md5_hex": stats["data_md5_hex"],
        "rows": stats["rows"],
        "checkpoints": stats["checkpoints"],
        "columns": stats["columns"],
        "prepared_at": stats["prepared_at"],
        "official_md5_base64": official_md5,
        "official_size_bytes": official["official_size_bytes"],
    }
    manifest_path.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(f"wrote {manifest_path}")
    print(f"set {ALL_SITES_ENV}={out_dir} to enable gnomad_get_site_allele_number")
    return 0


if __name__ == "__main__":
    sys.exit(main())
