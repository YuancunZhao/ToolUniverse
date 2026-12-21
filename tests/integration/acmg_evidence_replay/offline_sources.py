"""Offline provider sources for the ACMG evidence cross-tool replay.

This module runs INSIDE the stdio server subprocess of
``tests/integration/test_acmg_evidence_replay_stdio.py``, installed by a short
bootstrap before the installed ``tooluniverse-smcp-stdio`` entry script is
executed. It extends the P0 replay transport
(``acmg_p0_replay.offline_transport``) with the three providers the evidence
workstream added, and changes nothing about how that transport behaves:

* the two published gnomAD MCR tables in the public bucket, answered the way
  Cloud Storage answers a stored object (MD5 in ``x-goog-hash``, a generation,
  the stored length) and revalidated with ``If-None-Match`` -> HTTP 304;
* the gnomAD gene document the MCR source tool corroborates a row against,
  keyed on the GraphQL variables ``geneSymbol`` and ``referenceGenome``;
* the release-pinned MANE v0.95 summary and CDS GTF that decide the 4.1.1
  mapping, served as gzip objects with the module's pins rebound to their
  synthetic bytes;
* the GenCC submissions export and the ClinGen gene-validity file, in the
  layouts their adapters parse.

The P0 route table is installed beside them so ``gnomad_get_variant`` answers
from the P0 fixtures; its revision binding stays in the P0 manifest.

Two doubles are declared here rather than hidden in a fixture:

``INSPECTED_SNAPSHOTS``
    ``gnomad_get_regional_missense_constraint`` withholds the OE of a table
    that does not hash to the fingerprint inspected on 2026-12-07. The real
    tables are 3.5 MB and 3.8 MB and are not shipped, so the synthetic tables
    are pinned to their own checksum, size and generation -- the same double
    ``tests/unit/test_gnomad_regional_missense_constraint.py`` uses. Nothing
    else about the tool is replaced: it downloads, verifies, parses, maps and
    caches exactly as it does live.
``PINNED_MANE``
    rebound to the SHA-256 and size of the synthetic MANE objects, just as
    ``INSPECTED_SNAPSHOTS`` is rebound for the MCR tables. The real release
    objects are not shipped; the parsing, mapping and caching paths are real.
``TOOLUNIVERSE_MCR_CACHE_DIR``
    pointed into the state directory, so the copies the tool keeps of verified
    objects never land under the user's home.

One declared sequence: the ClinGen route answers a valid file once, then HTTP
503, then a blank HTTP 200. The first gene read succeeds and is cached for the
hour; the next gene meets the outage, and a retry meets the empty 200.

Every attempt is appended to ``route_log.jsonl``, as in the P0 replay, with two
additions: the ``If-None-Match`` validator the request carried, and a
``socket_attempt`` entry written at the moment the socket guard fires (a server
that is terminated rather than exited would never flush a summary written at
shutdown).

Nothing here is production code and nothing here is imported by the package
under ``src/``.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.metadata
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from acmg_p0_replay.offline_transport import OfflineTransport, Route, build_routes

GNOMAD = "https://gnomad.broadinstitute.org/api"
GENCC_TSV_URL = "https://search.thegencc.org/download/action/submissions-export-tsv"
CLINGEN_GENE_VALIDITY_URL = (
    "https://search.clinicalgenome.org/kb/gene-validity/download"
)
RMC_ROOT = "https://storage.googleapis.com/gcp-public-data--gnomad/papers/2026-rmc/"
NON_OUTLIER_URL = RMC_ROOT + "gnomad_v4.1.1_non_outlier_mcrs.tsv"
ALL_URL = RMC_ROOT + "gnomad_v4.1.1_all_mcrs.tsv"
MANE_ROOT = "https://ftp.ncbi.nlm.nih.gov/refseq/MANE/MANE_human/release_0.95/"
MANE_SOURCES = {
    "summary": MANE_ROOT + "MANE.GRCh38.v0.95.summary.txt.gz",
    "gtf": MANE_ROOT + "MANE.GRCh38.v0.95.select_ensembl_genomic.gtf.gz",
}
MANE_SUMMARY_URL = MANE_SOURCES["summary"]
MANE_GTF_URL = MANE_SOURCES["gtf"]

TSV = "text/tab-separated-values; charset=utf-8"
CSV = "text/csv; charset=utf-8"

FIXTURES = Path("tests") / "integration" / "fixtures" / "acmg_evidence_replay"
P0_FIXTURES = Path("tests") / "integration" / "fixtures" / "acmg_p0_replay"
TRACKED_CSPEC = Path("tests") / "fixtures" / "cspec"
TRACKED_CLINVAR = Path("tests") / "fixtures" / "clinvar"

# Generations of the two synthetic objects. Deliberately not the published ones.
GENERATIONS = {"non_outlier": "9900000000000001", "all": "9900000000000002"}
TABLES = {"non_outlier": NON_OUTLIER_URL, "all": ALL_URL}
ASSEMBLIES = ("GRCh38", "GRCh37")


def _validators(body: bytes, generation: str) -> dict[str, str]:
    """The headers Cloud Storage sends with a stored object."""
    md5 = hashlib.md5(body).hexdigest()
    return {
        "x-goog-hash": "crc32c=xN5NGQ==, md5="
        + base64.b64encode(bytes.fromhex(md5)).decode(),
        "x-goog-generation": generation,
        "x-goog-stored-content-length": str(len(body)),
        "etag": f'"{md5}"',
    }


def synthetic_pins(fixtures: Path) -> dict[str, dict[str, Any]]:
    """What the two synthetic tables are pinned to, read from their bytes."""
    pins = {}
    for name, url in TABLES.items():
        body = (fixtures / "gnomad" / url.rsplit("/", 1)[-1]).read_bytes()
        pins[url] = {
            "md5": hashlib.md5(body).hexdigest(),
            "size": len(body),
            "generation": GENERATIONS[name],
        }
    return pins


def synthetic_mane_pins(fixtures: Path, current: dict) -> dict:
    """The release pins, rebound to the synthetic objects actually served."""
    pins = {}
    for name, url in MANE_SOURCES.items():
        body = (fixtures / "mane" / url.rsplit("/", 1)[-1]).read_bytes()
        pins[name] = {
            **current[name],
            "sha256": hashlib.sha256(body).hexdigest(),
            "size": len(body),
        }
    return pins


def build_source_routes(fixtures: Path) -> list[Route]:
    """The evidence workstream's providers, answered from the fixture bytes."""
    gnomad = fixtures / "gnomad"
    routes: list[Route] = []
    for name, url in TABLES.items():
        body = (gnomad / url.rsplit("/", 1)[-1]).read_bytes()
        validators = _validators(body, GENERATIONS[name])
        # The object itself, then HTTP 304 for every later request: the tool
        # revalidates a table it already holds with If-None-Match.
        routes.append(
            Route(
                f"mcr.table.{name}",
                "GET",
                url,
                body,
                content_type=TSV,
                headers=validators,
                responses=[(200, {}, body), (304, {"etag": validators["etag"]}, b"")],
            )
        )
    for name, url in MANE_SOURCES.items():
        body = (fixtures / "mane" / url.rsplit("/", 1)[-1]).read_bytes()
        routes.append(
            Route(
                f"mane.v0_95.{name}",
                "GET",
                url,
                body,
                content_type="application/x-gzip",
                headers={
                    "content-length": str(len(body)),
                    "last-modified": "Wed, 16 Jun 2021 18:19:17 GMT",
                },
            )
        )
    for assembly in ASSEMBLIES:
        routes.append(
            Route(
                f"gnomad.mcr.gene.TESTGENE.{assembly}",
                "POST",
                GNOMAD,
                (gnomad / f"gene_TESTGENE_{assembly}.json").read_bytes(),
                json_match={"geneSymbol": "TESTGENE", "referenceGenome": assembly},
            )
        )
    validity = (fixtures / "clingen" / "gene-validity-synthetic.csv").read_bytes()
    routes.append(
        Route(
            "gencc.export.synthetic",
            "GET",
            GENCC_TSV_URL,
            (fixtures / "gencc" / "submissions-export-synthetic.tsv").read_bytes(),
            content_type=TSV,
            headers={
                "ETag": '"acmg-evidence-replay-gencc"',
                "Last-Modified": "Mon, 07 Dec 2026 00:00:00 GMT",
            },
        )
    )
    routes.append(
        Route(
            "clingen.gene_validity.synthetic",
            "GET",
            CLINGEN_GENE_VALIDITY_URL,
            validity,
            content_type=CSV,
            # A valid read, then an outage, then a successful but empty body.
            responses=[
                (200, {}, validity),
                (
                    503,
                    {"Content-Type": "text/plain; charset=utf-8"},
                    b"synthetic outage: service unavailable\n",
                ),
                (200, {"Content-Type": CSV}, b""),
            ],
        )
    )
    return routes


class EvidenceTransport(OfflineTransport):
    """The P0 transport, plus each request's validator and every socket attempt."""

    _validator: str | None = None

    def request(self, session, method, url, **kwargs):
        headers = kwargs.get("headers")
        self._validator = (
            headers.get("If-None-Match") if isinstance(headers, dict) else None
        )
        return super().request(session, method, url, **kwargs)

    def _log(self, entry: dict[str, Any]) -> None:
        entry["if_none_match"] = self._validator
        super()._log(entry)

    def _connect(self, *_args, **_kwargs):
        self.socket_attempts += 1
        self._log(
            {
                "n": None,
                "t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "method": None,
                "url": None,
                "route": None,
                "event": "socket_attempt",
                "status": None,
            }
        )
        raise OSError("offline replay: network access is disabled")


def install(state_dir: str, root: str) -> EvidenceTransport:
    """Entry used by the subprocess bootstrap."""
    repo = Path(root)
    state = Path(state_dir)
    state.mkdir(parents=True, exist_ok=True)
    fixtures = repo / FIXTURES
    routes = build_source_routes(fixtures) + build_routes(
        repo / P0_FIXTURES, repo / TRACKED_CSPEC, repo / TRACKED_CLINVAR
    )
    transport = EvidenceTransport(routes, state / "route_log.jsonl").install()
    os.environ["TOOLUNIVERSE_MCR_CACHE_DIR"] = str(state / "mcr")
    # The GenCC export is a shared on-disk cache too. This process answers the
    # real GenCC URL with a synthetic export; without this it would publish
    # those rows to the cache a real user's later scene checks read.
    os.environ["TOOLUNIVERSE_GENCC_CACHE_DIR"] = str(state / "gencc")

    import tooluniverse
    import tooluniverse.gnomad_regional_missense_constraint as source

    source.INSPECTED_SNAPSHOTS = synthetic_pins(fixtures)
    source.PINNED_MANE = synthetic_mane_pins(fixtures, source.PINNED_MANE)
    (state / "server_origin.json").write_text(
        json.dumps(
            {
                "tooluniverse_file": tooluniverse.__file__,
                "source_module": source.__file__,
                "version": importlib.metadata.version("tooluniverse"),
                "executable": sys.executable,
                "prefix": sys.prefix,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    print(
        "[acmg-evidence-replay-sources] installed; "
        f"routes={len(transport.routes)} state={state} pid={os.getpid()} "
        f"package={tooluniverse.__file__}",
        file=sys.stderr,
        flush=True,
    )
    return transport
