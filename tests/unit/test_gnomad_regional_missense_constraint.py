"""Source behaviour of ``gnomad_get_regional_missense_constraint``.

The tool reads the published gnomAD regional missense constraint (MCR) records
for one transcript position and hands the ACMG assessor its ``oe`` and
``oe_source`` only when the variant-to-source mapping is verified.

Shapes below are recorded from the real sources; values are synthetic:

* the 4.1.1 tables have eleven columns and print every statistic as a
  five-significant-digit string in scientific notation (``7.4382e-01``), with an
  unversioned ``ENST`` transcript and no gene column;
* the 2.1.1 GraphQL field is gene-level, its ``chrom`` is unprefixed (``"3"``),
  its floats are full precision, and it names no transcript;
* a rate-limited gnomAD browser answers HTTP 429 with an HTML body and no
  ``Retry-After``;
* Cloud Storage answers a GET with ``x-goog-hash: md5=...``, a generation and the
  stored length.

Fully offline: ``requests.Session.get`` and ``requests.Session.post`` are patched.
"""

import ast
import base64
import hashlib
import json
import os
from pathlib import Path

import jsonschema
import pytest
import requests

from tooluniverse import gnomad_regional_missense_constraint as mod
from tooluniverse.acmg_regional_missense_constraint import (
    assess_regional_missense_constraint,
)

pytestmark = pytest.mark.unit

CATALOG = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "tooluniverse"
    / "data"
    / "gnomad_regional_missense_constraint_tools.json"
)
NON_OUTLIER_URL = mod.MCR_TABLES["non_outlier"]
ALL_URL = mod.MCR_TABLES["all"]
NON_OUTLIER_GENERATION = "1776297633020810"
ALL_GENERATION = "1776297635296587"
GENE_PAGE = "https://gnomad.broadinstitute.org/gene/ENSG00000123456?dataset=gnomad_r2_1"

HEADER = (
    "transcript\tn_total_transcript_regions\tchr\tregion_start\tregion_end\t"
    "region_obs\tregion_exp\tregion_oe\tregion_oe_chisq\tregion_oe_chisq_p\t"
    "is_high_coverage"
)

CODING_IN_REGION_1 = 52451407
CODING_IN_REGION_2 = 52452122
CODING_IN_REGION_3 = 52453808
INTRONIC_IN_REGION_1 = 52451350
FIVE_PRIME_UTR = 52451150

DATA_KEYS = {
    "query_status",
    "reason",
    "eligible",
    "query",
    "provenance",
    "mapping",
    "rows",
    "region",
    "oe",
    "oe_raw",
    "oe_source",
    "warnings",
    "notes",
}


def _md5(body: bytes) -> str:
    return hashlib.md5(body).hexdigest()


def _object_headers(body: bytes, generation: str) -> dict:
    """The headers Cloud Storage sends with a stored object."""
    return {
        "x-goog-hash": (
            "crc32c=xN5NGQ==, md5="
            + base64.b64encode(hashlib.md5(body).digest()).decode()
        ),
        "x-goog-generation": generation,
        "x-goog-stored-content-length": str(len(body)),
        "etag": f'"{_md5(body)}"',
        "content-length": str(len(body)),
    }


def _tsv(*rows) -> bytes:
    lines = [HEADER]
    lines += ["\t".join(str(value) for value in row) for row in rows]
    return ("\n".join(lines) + "\n").encode()


# Synthetic rows for invented transcripts. The values follow the published
# format -- counts as integers, everything else to five significant digits --
# and belong to no real gene.
_GENE_ROWS = (
    (
        "ENST00000123456",
        3,
        "chr3",
        52451278,
        52451819,
        41,
        "5.5120e+01",
        "7.4382e-01",
        "3.7204e+00",
        "5.3761e-02",
        "true",
    ),
    (
        "ENST00000123456",
        3,
        "chr3",
        52451820,
        52453000,
        2,
        "3.6425e+01",
        "5.4907e-02",
        "3.1535e+01",
        "1.0705e-08",
        "true",
    ),
    (
        "ENST00000123456",
        3,
        "chr3",
        52453001,
        52454015,
        6,
        "7.1142e+01",
        "8.4369e-02",
        "5.3514e+01",
        "3.1557e-14",
        "false",
    ),
    # One published region, on chrX.
    (
        "ENST00000234567",
        1,
        "chrX",
        10002000,
        10002400,
        3,
        "4.4110e+00",
        "6.8012e-01",
        "1.1503e+00",
        "2.8351e-01",
        "true",
    ),
    # Two regions with a gap between them.
    (
        "ENST00000345678",
        2,
        "chr1",
        150000000,
        150000400,
        10,
        "1.2100e+01",
        "8.2645e-01",
        "2.6446e-01",
        "6.0706e-01",
        "true",
    ),
    (
        "ENST00000345678",
        2,
        "chr1",
        150000900,
        150001100,
        1,
        "9.1200e+00",
        "1.0965e-01",
        "1.5221e+01",
        "9.8210e-05",
        "true",
    ),
)
# A transcript with an outlier region is absent from the non-outlier table and
# present in the all table.
_OUTLIER_ROWS = (
    (
        "ENST00000567890",
        2,
        "chr7",
        60001000,
        60002000,
        500,
        "3.2110e+02",
        "1.5571e+00",
        "9.8120e+01",
        "3.5400e-22",
        "true",
    ),
    (
        "ENST00000567890",
        2,
        "chr7",
        60002001,
        60003000,
        4,
        "1.1200e+01",
        "3.5714e-01",
        "4.6400e+00",
        "3.1250e-02",
        "true",
    ),
)
# Two rows of one transcript covering the same base. The published tables never
# do this; the fixture proves a row is never picked silently if one ever does.
_OVERLAPPING_ROWS = (
    (
        "ENST00000456789",
        2,
        "chr2",
        200000000,
        200000300,
        7,
        "2.0100e+01",
        "3.4826e-01",
        "8.4800e+00",
        "3.5600e-03",
        "true",
    ),
    (
        "ENST00000456789",
        2,
        "chr2",
        200000200,
        200000600,
        5,
        "1.8020e+01",
        "2.7747e-01",
        "9.0200e+00",
        "2.6700e-03",
        "true",
    ),
)
# A further region for the first gene, used to model a republished table.
_REPUBLISHED_ROWS = (
    (
        "ENST00000123456",
        4,
        "chr3",
        52451278,
        52451819,
        41,
        "5.5120e+01",
        "7.4382e-01",
        "3.7204e+00",
        "5.3761e-02",
        "true",
    ),
    (
        "ENST00000123456",
        4,
        "chr3",
        52451820,
        52453000,
        2,
        "3.6425e+01",
        "5.4907e-02",
        "3.1535e+01",
        "1.0705e-08",
        "true",
    ),
    (
        "ENST00000123456",
        4,
        "chr3",
        52453001,
        52454015,
        6,
        "7.1142e+01",
        "8.4369e-02",
        "5.3514e+01",
        "3.1557e-14",
        "false",
    ),
    (
        "ENST00000123456",
        4,
        "chr3",
        52454016,
        52454041,
        3,
        "1.9200e+01",
        "1.5625e-01",
        "1.3229e+01",
        "2.7100e-04",
        "true",
    ),
)

NON_OUTLIER = _tsv(*_GENE_ROWS, *_OVERLAPPING_ROWS)
ALL = _tsv(*_GENE_ROWS, *_OVERLAPPING_ROWS, *_OUTLIER_ROWS)

# Minus-strand gene; coding exons carry the published feature_type "CDS".
_EXONS_38 = (
    ("UTR", 52451100, 52451277),
    ("CDS", 52451278, 52451300),
    ("CDS", 52451407, 52451543),
    ("CDS", 52451760, 52451874),
    ("CDS", 52452122, 52452268),
    ("CDS", 52452499, 52452529),
    ("CDS", 52453808, 52454015),
    ("UTR", 52454016, 52454041),
)
_EXONS_37 = (
    ("UTR", 52485118, 52485293),
    ("CDS", 52485294, 52485322),
    ("CDS", 52485407, 52485543),
    ("CDS", 52485760, 52485874),
    ("CDS", 52486122, 52486268),
    ("CDS", 52486499, 52486529),
    ("CDS", 52488008, 52488031),
    ("UTR", 52488032, 52488086),
)


def _exons(exons):
    return [
        {"feature_type": kind, "start": start, "stop": stop}
        for kind, start, stop in exons
    ]


def _transcript(transcript_id, version, start, stop, exons, genome):
    return {
        "reference_genome": genome,
        "transcript_id": transcript_id,
        "transcript_version": version,
        "chrom": "3",
        "start": start,
        "stop": stop,
        "strand": "-",
        "exons": _exons(exons),
    }


def gene_38():
    """A GRCh38 gene document. The v2 regional field is null on this assembly."""
    return {
        "reference_genome": "GRCh38",
        "gene_id": "ENSG00000123456",
        "gene_version": "4",
        "symbol": "TESTGENE",
        "chrom": "3",
        "start": 52451100,
        "stop": 52454041,
        "strand": "-",
        "canonical_transcript_id": "ENST00000123456",
        "transcripts": [
            _transcript(
                "ENST00000123456", "2", 52451100, 52454041, _EXONS_38, "GRCh38"
            ),
            # A non-coding transcript carries plain "exon" features.
            _transcript(
                "ENST00000987654",
                "1",
                52452000,
                52453000,
                (("exon", 52452000, 52453000),),
                "GRCh38",
            ),
        ],
        "gnomad_constraint": {"obs_mis": 49, "exp_mis": 163.0, "oe_mis": 0.3006},
        "gnomad_v2_regional_missense_constraint": None,
    }


_REGIONS_37 = (
    {
        "chrom": "3",
        "start": 52485294,
        "stop": 52486122,
        "aa_start": "Glu161",
        "aa_stop": "Gly68",
        "obs_mis": 41,
        "exp_mis": 55.120411817012345,
        "obs_exp": 0.7438201134398712,
        "chisq_diff_null": 3.7204118291002345,
        "p_value": 0.053761128447109876,
    },
    {
        "chrom": "3",
        "start": 52486123,
        "stop": 52488031,
        "aa_start": "Asp67",
        "aa_stop": "Met1",
        "obs_mis": 2,
        "exp_mis": 36.42549256655613,
        "obs_exp": 0.05490660136841332,
        "chisq_diff_null": 32.53530576929296,
        "p_value": 1.1704675872784807e-08,
    },
)


def gene_37():
    """A GRCh37 gene document carrying the gene-level v2 regional record."""
    return {
        "reference_genome": "GRCh37",
        "gene_id": "ENSG00000123456",
        "gene_version": "3",
        "symbol": "TESTGENE",
        "chrom": "3",
        "start": 52485118,
        "stop": 52488086,
        "strand": "-",
        "canonical_transcript_id": "ENST00000123456",
        "transcripts": [
            _transcript(
                "ENST00000123456", "2", 52485118, 52488086, _EXONS_37, "GRCh37"
            ),
            _transcript(
                "ENST00000461086",
                "1",
                52485455,
                52486007,
                (("CDS", 52485455, 52486007),),
                "GRCh37",
            ),
        ],
        "gnomad_constraint": {"obs_mis": 49, "exp_mis": 163.0, "oe_mis": 0.3006},
        "gnomad_v2_regional_missense_constraint": {
            "has_no_rmc_evidence": False,
            "passed_qc": True,
            "regions": [dict(region) for region in _REGIONS_37],
        },
    }


class Response:
    def __init__(self, status_code, body=b"", headers=None, url=""):
        self.status_code = status_code
        self.body = body
        self.headers = headers or {}
        self.url = url
        self.text = body.decode("utf-8", "replace")

    def iter_content(self, chunk_size=1):
        for offset in range(0, len(self.body), chunk_size):
            yield self.body[offset : offset + chunk_size]

    def json(self):
        return json.loads(self.body)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(
                f"HTTP {self.status_code}", response=self
            )

    def close(self):
        pass


RATE_LIMITED = Response(
    429,
    b'<!doctype html><meta charset="utf-8"><meta name=viewport content="width=device-width, initial-scale=1">'
    b"<title>429</title>429 Too Many Requests",
    {"content-type": "text/html; charset=UTF-8"},
)


class ObjectStore:
    """Serves the two tables the way Cloud Storage does, and records requests."""

    def __init__(self, objects=None, script=None):
        self.objects = {NON_OUTLIER_URL: NON_OUTLIER, ALL_URL: ALL}
        self.objects.update(objects or {})
        self.script = script or {}
        self.requests = []
        self.generations = {
            NON_OUTLIER_URL: NON_OUTLIER_GENERATION,
            ALL_URL: ALL_GENERATION,
        }

    def validators(self, url, body):
        return _object_headers(body, self.generations[url])

    def __call__(self, url, headers=None, timeout=None, stream=None, **_):
        self.requests.append(
            {"url": url, "headers": dict(headers or {}), "timeout": timeout}
        )
        queued = self.script.get(url)
        if queued:
            response = queued.pop(0)
            if isinstance(response, Exception):
                raise response
            return response
        body = self.objects.get(url)
        if body is None:
            return Response(404, b"", url=url)
        validators = self.validators(url, body)
        if (headers or {}).get("If-None-Match") == validators["etag"]:
            return Response(304, b"", {"etag": validators["etag"]}, url=url)
        return Response(200, body, validators, url=url)


class Graphql:
    """Answers the gene query, or plays a scripted sequence of responses."""

    def __init__(self):
        self.genes = {
            ("TESTGENE", "GRCh38"): gene_38(),
            ("TESTGENE", "GRCh37"): gene_37(),
        }
        self.script = []
        self.requests = []

    def __call__(self, url, timeout=None, **kwargs):
        # The shared client posts its body as `json=`, which would shadow the
        # module of that name, so it is read out of the keyword arguments.
        payload = kwargs.get("json") or {}
        self.requests.append({"url": url, "payload": payload, "timeout": timeout})
        if self.script:
            response = self.script.pop(0)
            if isinstance(response, Exception):
                raise response
            return response
        variables = payload.get("variables") or {}
        gene = self.genes.get(
            (variables.get("geneSymbol"), variables.get("referenceGenome"))
        )
        # An unknown symbol is not an error upstream; the gene field is null.
        body = json.dumps({"data": {"gene": gene}}).encode()
        return Response(200, body, url=url)


def v4(position=CODING_IN_REGION_2, **changes):
    arguments = {
        "release": "4.1.1",
        "reference_genome": "GRCh38",
        "gene": "TESTGENE",
        "transcript": "ENST00000123456.2",
        "chrom": "chr3",
        "position": position,
    }
    arguments.update(changes)
    return arguments


def v2(position=52488008, **changes):
    arguments = {
        "release": "2.1.1",
        "reference_genome": "GRCh37",
        "gene": "TESTGENE",
        "transcript": "ENST00000123456.2",
        "chrom": "chr3",
        "position": position,
    }
    arguments.update(changes)
    return arguments


def check(data, name):
    return next(item for item in data["mapping"]["checks"] if item["name"] == name)


def cache_dir():
    return Path(os.environ["TOOLUNIVERSE_MCR_CACHE_DIR"])


def _pins(store):
    return {
        url: {
            "md5": _md5(body),
            "size": len(body),
            "generation": store.generations[url],
        }
        for url, body in store.objects.items()
    }


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """A private cache, no sleeping, and a clean in-memory state per test."""
    monkeypatch.setenv("TOOLUNIVERSE_MCR_CACHE_DIR", str(tmp_path / "mcr"))
    monkeypatch.delenv("TOOLUNIVERSE_CACHE_PERSIST", raising=False)
    monkeypatch.delenv("TOOLUNIVERSE_CACHE_ENABLED", raising=False)
    monkeypatch.setattr(mod, "_sleep", lambda seconds: None)
    monkeypatch.setattr("tooluniverse.gnomad_tool.time.sleep", lambda seconds: None)
    mod._reset_caches()
    yield
    mod._reset_caches()


@pytest.fixture
def tool():
    return mod.GnomADRegionalMissenseConstraintTool({"name": mod.TOOL_NAME})


@pytest.fixture
def sources(monkeypatch):
    """Both public sources, pinned to the synthetic tables they serve."""
    store = ObjectStore()
    api = Graphql()
    monkeypatch.setattr(mod.requests.Session, "get", store)
    monkeypatch.setattr(mod.requests.Session, "post", api)
    monkeypatch.setattr(mod, "INSPECTED_SNAPSHOTS", _pins(store))
    return store, api


# ── 4.1.1 / GRCh38 ─────────────────────────────────────────────────────────


def test_v4_match_returns_the_published_oe_and_an_assessor_source(tool, sources):
    """One validated region supplies ``oe`` and ``oe_source`` for the assessor."""
    data = tool.run(v4())["data"]
    assert (data["query_status"], data["reason"], data["eligible"]) == (
        "matched",
        "region_matched",
        True,
    )
    assert data["oe"] == 0.054907
    assert data["oe_raw"] == "5.4907e-02", "the published string is kept unrounded"
    assert data["oe_source"] == {
        "dataset": "gnomad_mcr",
        "version": "4.1.1",
        "metric": "regional_missense_oe",
        "region_id": "gnomad_v4.1.1_non_outlier_mcrs:ENST00000123456:chr3:52451820-52453000",
        "url": NON_OUTLIER_URL,
        # The source publishes the stable transcript without a version; none is added.
        "transcript": "ENST00000123456",
        "assembly": "GRCh38",
        "chrom": "chr3",
        "start": 52451820,
        "end": 52453000,
        "region_count": 3,
    }


def test_v4_raw_row_is_delivered_as_published(tool, sources):
    """Observed, expected and the statistics arrive as the source printed them."""
    data = tool.run(v4())["data"]
    (row,) = data["rows"]
    assert row == {
        "transcript": "ENST00000123456",
        "n_total_transcript_regions": "3",
        "chr": "chr3",
        "region_start": "52451820",
        "region_end": "52453000",
        "region_obs": "2",
        "region_exp": "3.6425e+01",
        "region_oe": "5.4907e-02",
        "region_oe_chisq": "3.1535e+01",
        "region_oe_chisq_p": "1.0705e-08",
        "is_high_coverage": "true",
    }
    assert data["region"] == {
        "chrom": "chr3",
        "start": 52451820,
        "end": 52453000,
        "chrom_as_published": "chr3",
    }


def test_v4_payload_is_accepted_by_the_offline_assessor(tool, sources):
    """The source's payload validates as an assessor ``oe_source`` unchanged."""
    data = tool.run(v4())["data"]
    result = assess_regional_missense_constraint(
        {
            "gene": "TESTGENE",
            "transcript": "ENST00000123456.2",
            "consequence": "missense_variant",
            "variant_position": {"chrom": "chr3", "position": CODING_IN_REGION_2},
            "missense_mechanism": "common",
            "cspec": {
                "status": "no_released_spec",
                "pm1_defined": False,
                "calibration_allowed": True,
            },
            "oe": data["oe"],
            "oe_source": data["oe_source"],
            "depletion_evidence": {"supported": True, "source": NON_OUTLIER_URL},
        }
    )
    assert (result["status"], result["criterion"], result["strength"]) == (
        "met",
        "PP2",
        "Moderate",
    )


def test_v4_published_zero_oe_is_passed_through(tool, sources, monkeypatch):
    """An observed count of zero is a published value, not a missing one."""
    store, api = sources
    store.objects[NON_OUTLIER_URL] = NON_OUTLIER.replace(b"5.4907e-02", b"0.0000e+00")
    monkeypatch.setattr(mod, "INSPECTED_SNAPSHOTS", _pins(store))
    data = tool.run(v4())["data"]
    assert (data["eligible"], data["oe"], data["oe_raw"]) == (True, 0.0, "0.0000e+00")


def test_v4_mapping_checks_name_expected_received_and_source(tool, sources):
    """Every mapping check is reported with both values and where they came from."""
    data = tool.run(v4(chrom="3"))["data"]
    assert data["mapping"]["status"] == "verified"
    reported = {item["name"]: item for item in data["mapping"]["checks"]}
    assert set(reported) == {
        "gene_symbol",
        "transcript_in_gene",
        "transcript_version",
        "transcript_chrom",
        "region_chrom",
        "position_in_region",
        "coding_position",
        "region_within_transcript",
    }
    assert all(item["passed"] is True for item in reported.values())
    version = reported["transcript_version"]
    assert (version["expected"], version["received"]) == ("2", "2")
    assert "gnomad.broadinstitute.org/api" in version["source"]
    assert reported["region_chrom"]["received"] == "chr3"
    assert "non_outlier_mcrs.tsv" in reported["region_chrom"]["source"]


def test_v4_provenance_identifies_the_source_and_its_integrity(tool, sources):
    """The answer names the table, its checksum and the assembly it is built on."""
    provenance = tool.run(v4())["data"]["provenance"]
    assert (provenance["release"], provenance["assembly"]) == ("4.1.1", "GRCh38")
    source = provenance["source"]
    assert source["url"] == NON_OUTLIER_URL
    assert source["table"] == "non_outlier"
    assert source["md5"] == _md5(NON_OUTLIER)
    assert source["size"] == len(NON_OUTLIER)
    assert source["generation"] == NON_OUTLIER_GENERATION
    assert source["integrity"] == "verified"
    assert source["matches_inspected_snapshot"] is True
    assert "GRCh38" in provenance["coordinate_convention"]
    assert "one-based" in provenance["coordinate_convention"]


def test_v4_table_is_downloaded_once_and_revalidated_cheaply(tool, sources):
    """A second lookup revalidates the stored copy instead of re-downloading."""
    tool.run(v4())
    tool.run(v4(position=CODING_IN_REGION_1))
    store, api = sources
    table_requests = [r for r in store.requests if r["url"] == NON_OUTLIER_URL]
    assert len(table_requests) == 2
    assert "If-None-Match" not in table_requests[0]["headers"]
    assert table_requests[1]["headers"]["If-None-Match"] == f'"{_md5(NON_OUTLIER)}"'
    # The gene document is reused too, which matters under the browser's rate limit.
    assert len(api.requests) == 1


def test_v4_position_outside_every_region_is_no_region(tool, sources):
    """A 5' UTR base has no regional OE and no payload is invented for it."""
    data = tool.run(v4(position=FIVE_PRIME_UTR))["data"]
    assert (data["query_status"], data["reason"], data["eligible"]) == (
        "no_region",
        "position_outside_regions",
        False,
    )
    assert data["rows"] == [] and data["oe"] is None and data["oe_source"] is None
    assert data["mapping"]["status"] == "not_evaluated"


def test_v4_position_inside_a_gap_is_no_region(tool, sources):
    """Regions may be non-adjacent; a base between two of them has no OE."""
    data = tool.run(
        v4(transcript="ENST00000345678.1", chrom="chr1", position=150000600)
    )["data"]
    assert (data["query_status"], data["reason"]) == (
        "no_region",
        "position_outside_regions",
    )


def test_v4_transcript_absent_from_both_tables_is_no_region(tool, sources):
    """An unknown stable ID is absent, which is a finding rather than an error."""
    data = tool.run(v4(transcript="ENST00000999999.1"))["data"]
    assert (data["query_status"], data["reason"]) == ("no_region", "transcript_absent")
    assert data["provenance"]["source"]["table"] == "all"


def test_v4_outlier_only_match_withholds_the_payload(tool, sources):
    """A transcript with an outlier region is reported, never assessed."""
    data = tool.run(
        v4(transcript="ENST00000567890.2", chrom="chr7", position=60001500)
    )["data"]
    assert (data["query_status"], data["reason"], data["eligible"]) == (
        "outlier_only",
        "transcript_has_outlier_regions",
        False,
    )
    assert data["oe"] is None and data["oe_source"] is None
    assert data["rows"] == [
        {
            "transcript": "ENST00000567890",
            "n_total_transcript_regions": "2",
            "chr": "chr7",
            "region_start": "60001000",
            "region_end": "60002000",
            "region_obs": "500",
            "region_exp": "3.2110e+02",
            "region_oe": "1.5571e+00",
            "region_oe_chisq": "9.8120e+01",
            "region_oe_chisq_p": "3.5400e-22",
            "is_high_coverage": "true",
        }
    ]
    assert data["provenance"]["source"]["table"] == "all"
    assert any("outlier" in warning for warning in data["warnings"])


def test_v4_outlier_transcript_position_outside_its_regions_is_no_region(tool, sources):
    """The all table distinguishes the case; it does not widen the coverage."""
    data = tool.run(
        v4(transcript="ENST00000567890.2", chrom="chr7", position=60009999)
    )["data"]
    assert (data["query_status"], data["reason"]) == (
        "no_region",
        "position_outside_regions",
    )
    assert any("outlier" in note for note in data["notes"])


def test_v4_overlapping_rows_are_ambiguous_and_none_is_selected(tool, sources):
    """Two regions covering one base are both returned and neither is assessed."""
    data = tool.run(
        v4(transcript="ENST00000456789.1", chrom="chr2", position=200000250)
    )["data"]
    assert (data["query_status"], data["reason"], data["eligible"]) == (
        "ambiguous",
        "overlapping_regions",
        False,
    )
    assert [row["region_start"] for row in data["rows"]] == [
        "200000000",
        "200000200",
    ]
    assert data["oe"] is None and data["oe_source"] is None


def _rename_transcript(gene):
    gene["transcripts"][0]["transcript_id"] = "ENST00000123457"


def _reversion_transcript(gene):
    gene["transcripts"][0]["transcript_version"] = "99"


def _resymbol_gene(gene):
    gene["symbol"] = "TESTGENEP"


@pytest.mark.parametrize(
    "mutate, failed, expected, received",
    [
        (_resymbol_gene, "gene_symbol", "TESTGENE", "TESTGENEP"),
        (_rename_transcript, "transcript_in_gene", "ENST00000123456", None),
        (_reversion_transcript, "transcript_version", "2", "99"),
    ],
)
def test_v4_gene_model_disagreement_is_mapping_unverified(
    tool, sources, mutate, failed, expected, received
):
    """A row the provider's gene model does not confirm is delivered unassessed."""
    gene = gene_38()
    mutate(gene)
    sources[1].genes[("TESTGENE", "GRCh38")] = gene
    data = tool.run(v4())["data"]
    assert (data["query_status"], data["eligible"]) == ("mapping_unverified", False)
    assert data["mapping"]["status"] == "unverified"
    failed_check = check(data, failed)
    assert (
        failed_check["passed"],
        failed_check["expected"],
        failed_check["received"],
    ) == (False, expected, received)
    assert failed_check["source"]
    assert data["oe"] is None and data["oe_source"] is None
    assert len(data["rows"]) == 1, "the raw row is still delivered"


def test_v4_transcript_version_mismatch_reports_both_versions(tool, sources):
    """A stale transcript version is refused with the provider's version shown."""
    data = tool.run(v4(transcript="ENST00000123456.1"))["data"]
    assert data["query_status"] == "mapping_unverified"
    version = check(data, "transcript_version")
    assert (version["expected"], version["received"]) == ("1", "2")
    assert data["eligible"] is False


def test_v4_transcript_without_coding_exons_cannot_place_the_position(tool, sources):
    """Without coding exons the base cannot be placed, so nothing is supplied."""
    gene = gene_38()
    gene["transcripts"][0]["exons"] = [
        {"feature_type": "exon", "start": 52451100, "stop": 52454041}
    ]
    sources[1].genes[("TESTGENE", "GRCh38")] = gene
    data = tool.run(v4())["data"]
    assert data["query_status"] == "mapping_unverified"
    assert check(data, "coding_position")["passed"] is False
    assert data["eligible"] is False


def test_v4_intronic_base_inside_a_region_interval_is_mapping_unverified(tool, sources):
    """Region intervals span introns; an intronic base is not a missense site."""
    data = tool.run(v4(position=INTRONIC_IN_REGION_1))["data"]
    assert data["query_status"] == "mapping_unverified"
    assert check(data, "position_in_region")["passed"] is True
    assert check(data, "coding_position")["passed"] is False
    assert data["oe"] is None and data["oe_source"] is None
    assert data["rows"], "the row is delivered for review"


def test_v4_wrong_chromosome_label_is_mapping_unverified(tool, sources):
    """Calling chr4 for a chr3 transcript is refused on both transcript and row."""
    data = tool.run(v4(chrom="chr4"))["data"]
    assert data["query_status"] == "mapping_unverified"
    assert check(data, "transcript_chrom")["passed"] is False
    assert check(data, "region_chrom")["passed"] is False


def test_v4_unrecognised_gene_is_mapping_unverified(tool, sources):
    """A symbol the provider does not know leaves the row unverifiable."""
    data = tool.run(v4(gene="NOSUCHGENE"))["data"]
    assert (data["query_status"], data["reason"]) == (
        "mapping_unverified",
        "gene_not_found",
    )
    assert data["eligible"] is False and data["rows"]


def test_v4_table_changed_since_inspection_withholds_the_payload(
    tool, sources, monkeypatch
):
    """A table that is not the inspected one is delivered, not assessed."""
    # The pin describes no table, so nothing can be confirmed as inspected.
    monkeypatch.setattr(mod, "INSPECTED_SNAPSHOTS", {})
    data = tool.run(v4())["data"]
    assert (data["query_status"], data["reason"], data["eligible"]) == (
        "matched",
        "table_differs_from_inspected_snapshot",
        False,
    )
    assert data["oe"] is None and data["oe_source"] is None and data["rows"]
    assert data["provenance"]["source"]["integrity"] == "verified"
    assert data["provenance"]["source"]["matches_inspected_snapshot"] is False


def test_v4_truncated_transfer_is_an_integrity_error_and_is_not_cached(tool, sources):
    """A body shorter than the stored object is never parsed; the next call refetches."""
    truncated = Response(
        200, NON_OUTLIER[:-40], _object_headers(NON_OUTLIER, NON_OUTLIER_GENERATION)
    )
    sources[0].script[NON_OUTLIER_URL] = [truncated]
    result = tool.run(v4())
    assert result["status"] == "error"
    assert (result["reason"], result["component"], result["retryable"]) == (
        "source_integrity_failed",
        "mcr_table",
        False,
    )
    assert "discarded unread" in result["error"]
    assert (result["expected"], result["received"]) == (
        str(len(NON_OUTLIER)),
        len(NON_OUTLIER) - 40,
    )
    assert result["data"] is None
    assert not cache_dir().exists()
    recovered = tool.run(v4())
    assert recovered["status"] == "success" and recovered["data"]["eligible"]


def test_v4_altered_transfer_fails_the_md5_check(tool, sources):
    """A body of the right length that is not the stored object is refused too."""
    altered = bytearray(NON_OUTLIER)
    altered[NON_OUTLIER.index(b"5.4907e-02")] = ord("6")
    sources[0].script[NON_OUTLIER_URL] = [
        Response(
            200, bytes(altered), _object_headers(NON_OUTLIER, NON_OUTLIER_GENERATION)
        )
    ]
    result = tool.run(v4())
    assert result["status"] == "error"
    assert result["reason"] == "source_integrity_failed"
    assert "md5" in result["error"].lower()
    assert result["expected"] == _md5(NON_OUTLIER)
    assert result["received"] == _md5(bytes(altered))
    assert not cache_dir().exists()


def test_v4_unexpected_table_layout_is_an_integrity_error(tool, sources):
    """A renamed or missing column is a broken source, never an empty answer."""
    sources[0].objects[NON_OUTLIER_URL] = NON_OUTLIER.replace(
        b"region_oe\t", b"regional_oe\t"
    )
    result = tool.run(v4())
    assert result["status"] == "error"
    assert result["reason"] == "source_integrity_failed"
    assert "region_oe" in result["error"]


def test_v4_unparseable_statistic_is_an_integrity_error(tool, sources):
    """A published OE that is not a number cannot reach the assessor."""
    sources[0].objects[NON_OUTLIER_URL] = NON_OUTLIER.replace(
        b"5.4907e-02", b"not_a_number"
    )
    result = tool.run(v4())
    assert result["status"] == "error"
    assert result["reason"] == "source_integrity_failed"


def test_v4_outlier_table_failure_is_not_read_as_absence(tool, sources):
    """Without the all table an absent transcript cannot be classified."""
    sources[0].script[ALL_URL] = [RATE_LIMITED] * mod.GNOMAD_MAX_ATTEMPTS
    result = tool.run(v4(transcript="ENST00000999999.1"))
    assert result["status"] == "error"
    assert (result["reason"], result["component"], result["retryable"]) == (
        "source_unavailable",
        "outlier_table",
        True,
    )
    assert result["data"] is None


def test_v4_mapping_provider_rate_limit_is_an_error_that_is_not_cached(tool, sources):
    """Exhausted 429s are reported as unavailable, and the next call retries."""
    store, api = sources
    api.script = [RATE_LIMITED] * mod.GNOMAD_MAX_ATTEMPTS
    result = tool.run(v4())
    assert result["status"] == "error"
    assert (result["reason"], result["component"], result["retryable"]) == (
        "source_unavailable",
        "gene_mapping",
        True,
    )
    assert result["error_code"] == "rate_limited"
    assert result["data"] is None
    # The row that was already read is still disclosed on the error.
    assert result["rows"] and result["rows"][0]["region_oe"] == "5.4907e-02"
    assert len(api.requests) == mod.GNOMAD_MAX_ATTEMPTS
    retried = tool.run(v4())
    assert retried["status"] == "success"
    assert retried["data"]["query_status"] == "matched"


def test_v4_mapping_provider_recovers_within_the_bound(tool, sources):
    """One 429 followed by a 200 succeeds inside a single call's retry budget."""
    store, api = sources
    api.script = [RATE_LIMITED]
    result = tool.run(v4())
    assert result["status"] == "success"
    assert result["data"]["query_status"] == "matched"
    assert len(api.requests) == 2


def test_v4_mapping_provider_transport_error_is_unavailable(tool, sources):
    store, api = sources
    api.script = [
        requests.exceptions.ReadTimeout("timed out")
    ] * mod.GNOMAD_MAX_ATTEMPTS
    result = tool.run(v4())
    assert result["status"] == "error"
    assert (result["reason"], result["retryable"]) == ("source_unavailable", True)
    assert result["error_code"] == "transport_error"


def test_v4_table_rate_limit_recovers_within_the_bound(tool, sources):
    """The table download retries a 429 with bounded backoff and then succeeds."""
    store, api = sources
    store.script[NON_OUTLIER_URL] = [RATE_LIMITED]
    result = tool.run(v4())
    assert result["status"] == "success"
    table_requests = [r for r in store.requests if r["url"] == NON_OUTLIER_URL]
    assert len(table_requests) == 2


def test_v4_table_rate_limit_exhausted_is_unavailable_and_not_cached(tool, sources):
    store, api = sources
    store.script[NON_OUTLIER_URL] = [RATE_LIMITED] * mod.GNOMAD_MAX_ATTEMPTS
    result = tool.run(v4())
    assert result["status"] == "error"
    assert (result["reason"], result["component"], result["retryable"]) == (
        "source_unavailable",
        "mcr_table",
        True,
    )
    assert result["data"] is None
    assert not cache_dir().exists()
    store.script[NON_OUTLIER_URL] = []
    assert tool.run(v4())["status"] == "success"


def test_v4_table_honours_a_capped_retry_after(tool, sources, monkeypatch):
    """A long Retry-After is cut to the shared client's ceiling."""
    waits = []
    monkeypatch.setattr(mod, "_sleep", waits.append)
    store, api = sources
    store.script[NON_OUTLIER_URL] = [
        Response(503, b"", {"Retry-After": "3600"}),
        Response(503, b"", {"Retry-After": "1"}),
    ]
    result = tool.run(v4())
    assert result["status"] == "success"
    assert waits == [mod.GNOMAD_MAX_RETRY_AFTER_SECONDS, 1.0]


def test_v4_table_transport_error_is_unavailable(tool, sources):
    store, api = sources
    store.script[NON_OUTLIER_URL] = [
        requests.exceptions.ConnectionError("dropped")
    ] * mod.GNOMAD_MAX_ATTEMPTS
    result = tool.run(v4())
    assert result["status"] == "error"
    assert (result["reason"], result["retryable"], result["component"]) == (
        "source_unavailable",
        True,
        "mcr_table",
    )


def test_v4_table_permanent_http_error_is_not_retryable(tool, sources):
    store, api = sources
    store.script[NON_OUTLIER_URL] = [Response(404, b"", {})]
    result = tool.run(v4())
    assert result["status"] == "error"
    assert (result["reason"], result["retryable"], result["status_code"]) == (
        "source_unavailable",
        False,
        404,
    )


def test_v4_oversized_table_is_refused(tool, sources):
    """The download is bounded in bytes as well as in time."""
    store, api = sources
    store.objects[NON_OUTLIER_URL] = b"x" * (mod.MCR_MAX_TABLE_BYTES + 1)
    result = tool.run(v4())
    assert result["status"] == "error"
    assert result["reason"] == "source_integrity_failed"
    assert "larger than" in result["error"]


def test_fetches_are_time_bounded(tool, sources):
    """Every request to either source carries an explicit finite timeout."""
    tool.run(v4())
    store, api = sources
    assert store.requests and all(
        0 < request["timeout"] <= mod.MCR_FETCH_TIMEOUT_SECONDS
        for request in store.requests
    )
    assert api.requests and all(
        0 < request["timeout"] <= 60 for request in api.requests
    )


def test_disk_cache_is_keyed_by_source_identity(tool, sources):
    """The stored copy is named by generation and checksum, and verified on read."""
    tool.run(v4())
    (stored,) = list(cache_dir().rglob("*.tsv"))
    assert stored.name == (
        f"gnomad_v4.1.1_non_outlier_mcrs.{NON_OUTLIER_GENERATION}.{_md5(NON_OUTLIER)}.tsv"
    )
    assert stored.read_bytes() == NON_OUTLIER
    # A tampered copy is discarded rather than trusted.
    stored.write_bytes(b"tampered")
    mod._reset_caches()
    assert tool.run(v4())["data"]["eligible"] is True
    assert stored.read_bytes() == NON_OUTLIER


def test_new_object_generation_never_reuses_the_old_copy(tool, sources, monkeypatch):
    """A republished table is stored under its own identity and used from then on."""
    tool.run(v4())
    (previous,) = list(cache_dir().rglob("*.tsv"))
    store, api = sources
    republished = _tsv(*_REPUBLISHED_ROWS, *_OVERLAPPING_ROWS)
    store.objects[NON_OUTLIER_URL] = republished
    store.generations[NON_OUTLIER_URL] = "1776297633999999"
    monkeypatch.setattr(mod, "INSPECTED_SNAPSHOTS", _pins(store))
    result = tool.run(v4())
    assert result["status"] == "success"
    assert result["data"]["eligible"] is True
    assert result["data"]["oe_source"]["region_count"] == 4, "the new table answered"
    assert result["data"]["provenance"]["source"]["generation"] == "1776297633999999"
    # The superseded copy is not kept alongside the current one.
    (current,) = list(cache_dir().rglob("*.tsv"))
    assert current.name != previous.name
    assert current.name == (
        f"gnomad_v4.1.1_non_outlier_mcrs.1776297633999999.{_md5(republished)}.tsv"
    )
    assert current.read_bytes() == republished


def test_cache_can_be_switched_off(tool, sources, monkeypatch):
    """With caching disabled every call refetches and nothing is written."""
    monkeypatch.setenv("TOOLUNIVERSE_CACHE_ENABLED", "false")
    tool.run(v4())
    tool.run(v4())
    store, api = sources
    assert len([r for r in store.requests if r["url"] == NON_OUTLIER_URL]) == 2
    assert len(api.requests) == 2
    assert not cache_dir().exists()


def test_cache_persistence_can_be_switched_off(tool, sources, monkeypatch):
    """In-memory reuse still works when nothing may be written to disk."""
    monkeypatch.setenv("TOOLUNIVERSE_CACHE_PERSIST", "false")
    tool.run(v4())
    tool.run(v4())
    store, api = sources
    assert len(api.requests) == 1
    assert not cache_dir().exists()


# ── 2.1.1 / GRCh37 ─────────────────────────────────────────────────────────


def test_v2_match_returns_the_published_oe_and_an_assessor_source(tool, sources):
    """One validated region supplies ``oe`` and ``oe_source`` from GraphQL."""
    data = tool.run(v2())["data"]
    assert (data["query_status"], data["reason"], data["eligible"]) == (
        "matched",
        "region_matched",
        True,
    )
    assert data["oe"] == 0.05490660136841332
    assert data["oe_raw"] == 0.05490660136841332
    assert data["oe_source"] == {
        "dataset": "gnomad_mcr",
        "version": "2.1.1",
        "metric": "regional_missense_oe",
        "region_id": "gnomad_v2_regional_missense_constraint:ENSG00000123456:chr3:52486123-52488031",
        "url": GENE_PAGE,
        "transcript": "ENST00000123456",
        "assembly": "GRCh37",
        "chrom": "chr3",
        "start": 52486123,
        "end": 52488031,
        "region_count": 2,
    }
    (row,) = data["rows"]
    assert row == _REGIONS_37[1], "the provider's region is delivered as returned"
    assert data["region"] == {
        "chrom": "chr3",
        "start": 52486123,
        "end": 52488031,
        "chrom_as_published": "3",
    }


def test_v2_payload_is_accepted_by_the_offline_assessor(tool, sources):
    """The legacy calibration's assessor accepts the payload unchanged."""
    data = tool.run(v2())["data"]
    result = assess_regional_missense_constraint(
        {
            "calibration": "2024_pm1",
            "gene": "TESTGENE",
            "transcript": "ENST00000123456.2",
            "consequence": "missense_variant",
            "variant_position": {"chrom": "chr3", "position": 52488008},
            "missense_mechanism": "common",
            "cspec": {
                "status": "no_released_spec",
                "pm1_defined": False,
                "calibration_allowed": True,
            },
            "oe": data["oe"],
            "oe_source": data["oe_source"],
            "depletion_evidence": {"supported": True, "source": GENE_PAGE},
            "hotspot_or_critical_domain_evidence": {
                "fact_id": "synthetic-hotspot",
                "source": "synthetic independent structural evidence",
                "max_strength": "Moderate",
            },
        }
    )
    assert (result["status"], result["criterion"], result["strength"]) == (
        "met",
        "PM1",
        "Moderate",
    )


def test_v2_binding_is_the_provider_canonical_transcript(tool, sources):
    """The gene-level record is bound through the provider's documented join key."""
    data = tool.run(v2())["data"]
    binding = check(data, "rmc_transcript")
    assert (binding["passed"], binding["expected"], binding["received"]) == (
        True,
        "ENST00000123456",
        "ENST00000123456",
    )
    assert data["mapping"]["status"] == "verified"
    assert data["provenance"]["source"]["field_path"] == (
        "Gene.gnomad_v2_regional_missense_constraint"
    )


def test_v2_non_canonical_transcript_is_mapping_unverified(tool, sources):
    """A transcript the record was not built on is delivered without a payload."""
    data = tool.run(v2(transcript="ENST00000461086.1", position=52485460))["data"]
    assert (data["query_status"], data["eligible"]) == ("mapping_unverified", False)
    assert check(data, "rmc_transcript")["passed"] is False
    assert data["oe"] is None and data["oe_source"] is None and data["rows"]


def test_v2_intronic_base_inside_a_region_interval_is_mapping_unverified(tool, sources):
    """A base between coding exons is inside the interval and still refused."""
    data = tool.run(v2(position=52485350))["data"]
    assert data["query_status"] == "mapping_unverified"
    assert check(data, "coding_position")["passed"] is False
    assert data["eligible"] is False


def test_v2_position_outside_the_regions_is_no_region(tool, sources):
    data = tool.run(v2(position=52485150))["data"]
    assert (data["query_status"], data["reason"]) == (
        "no_region",
        "position_outside_regions",
    )


def test_v2_wrong_chromosome_label_is_mapping_unverified(tool, sources):
    data = tool.run(v2(chrom="chr4"))["data"]
    assert data["query_status"] == "mapping_unverified"
    assert check(data, "transcript_chrom")["passed"] is False
    assert check(data, "region_chrom")["passed"] is False


def test_v2_searched_without_evidence_is_no_region_and_never_substitutes(tool, sources):
    """The browser draws a gene-level OE here; this tool returns no region."""
    gene = gene_37()
    gene["gnomad_v2_regional_missense_constraint"] = {
        "has_no_rmc_evidence": True,
        "passed_qc": False,
        "regions": [],
    }
    sources[1].genes[("TESTGENE", "GRCh37")] = gene
    data = tool.run(v2())["data"]
    assert (data["query_status"], data["reason"], data["eligible"]) == (
        "no_region",
        "no_rmc_evidence",
        False,
    )
    assert data["rows"] == [] and data["oe"] is None and data["oe_source"] is None
    # The fixture's gene-level missense OE is 0.3006; it must not leak in.
    assert "0.3006" not in json.dumps(data)


def test_v2_unsearched_gene_is_no_region(tool, sources):
    gene = gene_37()
    gene["gnomad_v2_regional_missense_constraint"].update(
        has_no_rmc_evidence=False, passed_qc=False
    )
    sources[1].genes[("TESTGENE", "GRCh37")] = gene
    data = tool.run(v2())["data"]
    assert (data["query_status"], data["reason"]) == ("no_region", "rmc_not_available")


def test_v2_null_regional_record_is_no_region(tool, sources):
    gene = gene_37()
    gene["gnomad_v2_regional_missense_constraint"] = None
    sources[1].genes[("TESTGENE", "GRCh37")] = gene
    data = tool.run(v2())["data"]
    assert (data["query_status"], data["reason"]) == ("no_region", "rmc_not_available")


def test_v2_unrecognised_gene_is_no_region(tool, sources):
    data = tool.run(v2(gene="NOSUCHGENE"))["data"]
    assert (data["query_status"], data["reason"]) == ("no_region", "gene_not_found")


def test_v2_gene_symbol_disagreement_is_mapping_unverified(tool, sources):
    gene = gene_37()
    gene["symbol"] = "TESTGENEP"
    sources[1].genes[("TESTGENE", "GRCh37")] = gene
    data = tool.run(v2())["data"]
    assert data["query_status"] == "mapping_unverified"
    assert check(data, "gene_symbol")["received"] == "TESTGENEP"


def test_v2_transcript_version_mismatch_is_mapping_unverified(tool, sources):
    data = tool.run(v2(transcript="ENST00000123456.9"))["data"]
    assert data["query_status"] == "mapping_unverified"
    assert check(data, "transcript_version")["received"] == "2"


def test_v2_overlapping_regions_are_ambiguous(tool, sources):
    """Two provider regions covering one base are both returned, neither used."""
    gene = gene_37()
    regions = gene["gnomad_v2_regional_missense_constraint"]["regions"]
    regions[1] = dict(regions[0], start=52485600)
    sources[1].genes[("TESTGENE", "GRCh37")] = gene
    data = tool.run(v2(position=52485760))["data"]
    assert (data["query_status"], data["reason"], data["eligible"]) == (
        "ambiguous",
        "overlapping_regions",
        False,
    )
    assert [row["start"] for row in data["rows"]] == [52485294, 52485600]


def test_v2_missing_oe_is_matched_but_not_eligible(tool, sources):
    """A region with no published OE stays a match, and nothing is derived."""
    gene = gene_37()
    gene["gnomad_v2_regional_missense_constraint"]["regions"][1]["obs_exp"] = None
    sources[1].genes[("TESTGENE", "GRCh37")] = gene
    data = tool.run(v2())["data"]
    assert (data["query_status"], data["reason"], data["eligible"]) == (
        "matched",
        "oe_not_supplied",
        False,
    )
    assert data["oe"] is None and data["oe_source"] is None
    assert data["rows"][0]["obs_exp"] is None
    assert data["rows"][0]["obs_mis"] == 2 and data["rows"][0]["exp_mis"]


def test_v2_non_numeric_oe_is_an_integrity_error(tool, sources):
    gene = gene_37()
    gene["gnomad_v2_regional_missense_constraint"]["regions"][1]["obs_exp"] = "0.05"
    sources[1].genes[("TESTGENE", "GRCh37")] = gene
    result = tool.run(v2())
    assert result["status"] == "error"
    assert result["reason"] == "source_integrity_failed"


def test_v2_rate_limit_exhausted_is_unavailable_and_not_cached(tool, sources):
    store, api = sources
    api.script = [RATE_LIMITED] * mod.GNOMAD_MAX_ATTEMPTS
    result = tool.run(v2())
    assert result["status"] == "error"
    assert (result["reason"], result["component"], result["retryable"]) == (
        "source_unavailable",
        "rmc_source",
        True,
    )
    assert result["error_code"] == "rate_limited"
    assert result["data"] is None
    retried = tool.run(v2())
    assert retried["status"] == "success" and retried["data"]["eligible"]


def test_v2_gene_document_is_reused_within_a_process(tool, sources):
    tool.run(v2(position=52485460))
    tool.run(v2())
    store, api = sources
    assert len(api.requests) == 1


def test_v2_is_read_on_grch37_only(tool, sources):
    """The v2 record is a GRCh37 object; the request never names GRCh38."""
    tool.run(v2())
    store, api = sources
    assert api.requests[0]["payload"]["variables"] == {
        "geneSymbol": "TESTGENE",
        "referenceGenome": "GRCh37",
    }


# ── input contract ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("release, genome", [("4.1.1", "GRCh37"), ("2.1.1", "GRCh38")])
def test_release_and_assembly_must_agree(tool, sources, release, genome):
    """A release is bound to one assembly; nothing is lifted over."""
    result = tool.run(v4(release=release, reference_genome=genome))
    assert result["status"] == "error"
    assert result["reason"] == "release_assembly_mismatch"
    expected = mod.MCR_RELEASES[release]["assembly"]
    assert (result["expected"], result["received"]) == (expected, genome)
    assert result["data"] is None
    store, api = sources
    assert store.requests == [] and api.requests == []


@pytest.mark.parametrize(
    "changes, fragment",
    [
        ({"transcript": "ENST00000123456"}, "versioned"),
        ({"transcript": "ENST00000123456.0"}, "versioned"),
        ({"transcript": "NM_000000.1"}, "versioned"),
        ({"position": 0}, "position"),
        ({"position": -5}, "position"),
        ({"position": 1.5}, "position"),
        ({"position": True}, "position"),
        ({"chrom": "chrM"}, "chrom"),
        ({"chrom": "chr23"}, "chrom"),
        ({"gene": " "}, "gene"),
        ({"release": "3.1.2"}, "release"),
    ],
)
def test_invalid_input_is_a_structured_error(tool, sources, changes, fragment):
    result = tool.run(v4(**changes))
    assert result["status"] == "error"
    assert result["reason"] == "invalid_input"
    assert fragment in result["error"]
    assert result["data"] is None


def test_unversioned_transcript_does_not_get_a_version_assigned(tool, sources):
    """The caller's version is verified, never inferred from the provider."""
    result = tool.run(v4(transcript="ENST00000123456"))
    assert result["reason"] == "invalid_input"
    assert "ENST00000123456.2" not in result["error"]
    store, api = sources
    assert api.requests == [], "the provider is not consulted to invent a version"


@pytest.mark.parametrize("chrom", ["chr3", "3"])
def test_chromosome_may_carry_or_omit_the_prefix(tool, sources, chrom):
    data = tool.run(v4(chrom=chrom))["data"]
    assert data["query_status"] == "matched" and data["eligible"]


@pytest.mark.parametrize("chrom", ["CHR3", "chr03", " 3", "3 ", ""])
def test_other_chromosome_spellings_are_refused(tool, sources, chrom):
    result = tool.run(v4(chrom=chrom))
    assert result["reason"] == "invalid_input"


def test_missing_arguments_are_a_structured_error(tool, sources):
    result = tool.run({})
    assert result["status"] == "error"
    assert result["reason"] == "invalid_input"
    assert result["data"] is None


def test_run_survives_a_null_argument_map(tool, sources):
    assert tool.run(None)["reason"] == "invalid_input"


# ── registration and contract ──────────────────────────────────────────────


def catalog():
    return json.loads(CATALOG.read_text())[0]


def test_catalog_declares_the_tool_on_its_dedicated_class():
    config = catalog()
    assert config["name"] == mod.TOOL_NAME == "gnomad_get_regional_missense_constraint"
    assert config["type"] == mod.TOOL_TYPE
    assert config["parameter"]["additionalProperties"] is False
    assert sorted(config["parameter"]["required"]) == sorted(
        ["release", "reference_genome", "gene", "transcript", "chrom", "position"]
    )


def test_catalog_example_is_valid_and_the_schema_rejects_the_wrong_shapes():
    parameter = catalog()["parameter"]
    jsonschema.validate(v4(), parameter)
    jsonschema.validate(v2(chrom="3"), parameter)
    for invalid in (
        dict(v4(), reference_genome="hg19"),
        dict(v4(), transcript="ENST00000123456"),
        dict(v4(), position=0),
        dict(v4(), extra=1),
    ):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(invalid, parameter)


def _outcomes(tool, sources):
    """One result per outcome the tool can produce."""
    outcomes = [
        tool.run(v4()),
        tool.run(v4(position=FIVE_PRIME_UTR)),
        tool.run(v4(transcript="ENST00000999999.1")),
        tool.run(v4(transcript="ENST00000567890.2", chrom="chr7", position=60001500)),
        tool.run(v4(transcript="ENST00000456789.1", chrom="chr2", position=200000250)),
        tool.run(v4(position=INTRONIC_IN_REGION_1)),
        tool.run(v4(transcript="ENST00000123456.1")),
        tool.run(v2()),
        tool.run(v2(position=52485150)),
        tool.run(v2(gene="NOSUCHGENE")),
    ]
    sources[0].script[NON_OUTLIER_URL] = [RATE_LIMITED] * mod.GNOMAD_MAX_ATTEMPTS
    mod._reset_caches()
    outcomes.append(tool.run(v4(position=CODING_IN_REGION_3)))
    outcomes.append(tool.run(v4(release="2.1.1")))
    sources[1].script = [RATE_LIMITED] * mod.GNOMAD_MAX_ATTEMPTS
    outcomes.append(tool.run(v2(position=52485460)))
    outcomes.append(tool.run(v4(transcript="ENST00000123456")))
    return outcomes


def test_every_outcome_validates_against_the_catalog_schema(tool, sources):
    """Success shapes satisfy the data branch alone; failures the error branch."""
    success, error = catalog()["return_schema"]["oneOf"]
    outcomes = _outcomes(tool, sources)
    assert [result["status"] for result in outcomes].count("success") == 10
    for result in outcomes:
        if result["status"] == "success":
            jsonschema.validate(result["data"], success)
            with pytest.raises(jsonschema.ValidationError):
                jsonschema.validate(result["data"], error)
            assert "error" not in result
        else:
            assert isinstance(result["error"], str) and result["error"]
            assert result["data"] is None
            jsonschema.validate(result, error)
            # The framework's own envelope must fit the same branch.
            jsonschema.validate(
                {"status": "error", "error": result["error"], "error_details": {}},
                error,
            )


def test_data_carries_exactly_the_documented_keys(tool, sources):
    """No significance flag or derived statistic is ever added to the answer."""
    for result in _outcomes(tool, sources):
        if result["status"] == "success":
            assert set(result["data"]) == DATA_KEYS


def test_the_schema_admits_in_a_row_only_what_the_sources_publish(tool, sources):
    """A row value is text, a number or null; nothing else is a published row.

    The table prints every column as text and the provider's region fields are
    strings, integers, floats or null. A declaration that also admitted a
    boolean, a list or an object would be a type list too wide to fail.
    """
    success, _ = catalog()["return_schema"]["oneOf"]
    for arguments in (v4(), v2()):
        data = tool.run(arguments)["data"]
        assert data["rows"]
        jsonschema.validate(data, success)
    row = dict(tool.run(v4())["data"]["rows"][0])
    assert all(isinstance(value, str) for value in row.values())
    for published in ("1.7989e-01", 19, 0.7402663985765202, None):
        admitted = {**tool.run(v4())["data"], "rows": [{**row, "added": published}]}
        jsonschema.validate(admitted, success)
    for foreign in (True, [1], {"obs": 1}):
        refused = {**tool.run(v4())["data"], "rows": [{**row, "added": foreign}]}
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(refused, success)
        replaced = {**tool.run(v4())["data"], "rows": [{**row, "region_oe": foreign}]}
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(replaced, success)


def test_success_branch_never_matches_a_framework_error_envelope():
    """The framework's own error envelope must satisfy only the error branch."""
    success, error = catalog()["return_schema"]["oneOf"]
    envelope = {
        "status": "error",
        "error": "x",
        "error_details": {"type": "validation"},
    }
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(envelope, success)
    jsonschema.validate(envelope, error)


def test_outcome_vocabulary_is_exactly_the_documented_one(tool, sources):
    statuses = {
        result["data"]["query_status"]
        for result in _outcomes(tool, sources)
        if result["status"] == "success"
    }
    assert statuses == set(mod.QUERY_STATUSES)
    assert set(mod.QUERY_STATUSES) == {
        "matched",
        "no_region",
        "ambiguous",
        "outlier_only",
        "mapping_unverified",
    }
    assert set(mod.ERROR_REASONS) == {
        "source_unavailable",
        "release_assembly_mismatch",
        "invalid_input",
        "source_integrity_failed",
    }


def test_tool_class_is_found_by_lazy_ast_discovery():
    """A source checkout loads the tool without a rebuilt static registry."""
    from tooluniverse.tool_registry import _discover_from_ast

    mapping = _discover_from_ast()
    assert mapping[mod.TOOL_TYPE] == "gnomad_regional_missense_constraint"


def test_inspected_snapshots_are_the_published_tables():
    """The pinned fingerprints are the ones read from the public bucket."""
    assert mod.MCR_TABLES == {
        "non_outlier": "https://storage.googleapis.com/gcp-public-data--gnomad/papers/2026-rmc/gnomad_v4.1.1_non_outlier_mcrs.tsv",
        "all": "https://storage.googleapis.com/gcp-public-data--gnomad/papers/2026-rmc/gnomad_v4.1.1_all_mcrs.tsv",
    }
    assert mod.INSPECTED_SNAPSHOTS[NON_OUTLIER_URL] == {
        "md5": "1f1a0df2299f4806be065ae0da38c94d",
        "size": 3537434,
        "generation": "1776297633020810",
    }
    assert mod.INSPECTED_SNAPSHOTS[ALL_URL] == {
        "md5": "ea37039d177bb8d3355f8a750c4a384f",
        "size": 3825578,
        "generation": "1776297635296587",
    }


def test_shared_client_surface_is_what_this_module_imports():
    """The module must not lean on private names of gnomad_tool."""
    source = Path(mod.__file__).read_text()
    imported = [
        alias.name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom)
        and node.level == 1
        and node.module == "gnomad_tool"
        for alias in node.names
    ]
    assert imported and all(not name.startswith("_") for name in imported), imported
    for private_call in ("._send(", "._parse(", "._post("):
        assert private_call not in source, private_call
