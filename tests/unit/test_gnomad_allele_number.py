"""Auditable all-sites allele numbers for gnomAD v4.1 (GRCh38), per callset.

gnomAD v4.1 publishes "sample ANs across every called site in the gnomAD exomes
and genomes" as two bgzip TSVs with no tabix index, and says "for any loci absent
from these files, zero gnomAD samples had any kind of genotype call"
(https://gnomad.broadinstitute.org/news/2024-04-gnomad-v4-1/). The browser does
not display them and its GraphQL API cannot answer for a non-variant locus, so
this adapter reads a per-deployment preindexed copy of those files and reports
every state distinctly -- a verified positive AN, an explicit zero, no row,
unavailable, mismatch or a transport failure -- without ever turning one into
another or into PM2 evidence.
"""

import gzip
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import requests

from helpers.gnomad_all_sites_fixture import (
    EXOME_FILE,
    build_fixture_directory,
    fixture_digests,
    fixture_lines,
    write_bgzf,
)
from tooluniverse.frequency_evidence import (
    evaluate_allele_number_observation,
    evaluate_frequency_rule,
    load_frequency_observation,
    parse_frequency_rule,
)
from tooluniverse.gnomad_allele_number import (
    ALL_SITES_ENV,
    AlleleNumberSourceError,
    gnomADGetSiteAlleleNumber,
    iter_bgzf_blocks,
    load_all_sites_source,
    normalize_chrom,
    parse_variant_id,
    prepare_all_sites_index,
)
from tooluniverse.gnomad_tool import gnomADGetVariantPopulations

pytestmark = pytest.mark.unit

COMMITTED_FIXTURE = (
    Path(__file__).resolve().parents[1] / "fixtures" / "gnomad" / "all_sites_v4_1"
)
EXOME_URL = (
    "https://storage.googleapis.com/gcp-public-data--gnomad/release/4.1/tsv/exomes/"
    "gnomad.exomes.v4.1.allele_number_all_sites.tsv.bgz"
)
GENOME_URL = EXOME_URL.replace("/exomes/", "/genomes/").replace(".exomes.", ".genomes.")

TOOL_CONFIG = {
    "type": "gnomADGetSiteAlleleNumber",
    "name": "gnomad_get_site_allele_number",
    "parameter": {
        "type": "object",
        "properties": {"chrom": {"type": "string"}, "pos": {"type": "integer"}},
    },
}


@pytest.fixture(autouse=True)
def _observation_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path / "obs"))


@pytest.fixture(scope="module")
def source_dir(tmp_path_factory):
    return build_fixture_directory(tmp_path_factory.mktemp("all_sites"))


@pytest.fixture
def configured(source_dir, monkeypatch):
    monkeypatch.setenv(ALL_SITES_ENV, str(source_dir))
    return source_dir


class _Response:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code
        self.url = "https://gnomad.broadinstitute.org/api"
        self.text = "<!doctype html>429 Too Many Requests" if status_code == 429 else ""

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(str(self.status_code), response=self)

    def json(self):
        return self.payload


def _variant_payload(
    variant_id="1-55039909-T-G",
    chrom="1",
    pos=55039909,
    ref="T",
    alt="G",
    exome=None,
    genome=None,
    reference_genome="GRCh38",
):
    return {
        "data": {
            "variant": {
                "variant_id": variant_id,
                "reference_genome": reference_genome,
                "chrom": chrom,
                "pos": pos,
                "ref": ref,
                "alt": alt,
                "exome": exome,
                "genome": genome,
            }
        }
    }


NOT_FOUND = {"errors": [{"message": "Variant not found"}], "data": {"variant": None}}


def _tool(scripts=None, monkeypatch=None):
    tool = gnomADGetSiteAlleleNumber(TOOL_CONFIG)
    calls = []
    if scripts is not None:
        sequence = list(scripts)

        def post(*_args, **_kwargs):
            item = sequence[min(len(calls), len(sequence) - 1)]
            calls.append(item)
            if isinstance(item, BaseException):
                raise item
            return item

        tool.session.post = post
    else:
        tool.session.post = lambda *_a, **_k: pytest.fail("unexpected gnomAD request")
    if monkeypatch is not None:
        monkeypatch.setattr("tooluniverse.gnomad_tool.time.sleep", lambda _s: None)
    tool.calls = calls
    return tool


def _by_callset(result):
    assert result["status"] == "success", result
    return {entry["callset"]: entry for entry in result["data"]["callsets"]}


# --- fixture and reader ------------------------------------------------------


def test_committed_fixture_is_byte_reproducible(tmp_path):
    regenerated = build_fixture_directory(tmp_path / "regen")

    assert fixture_digests(regenerated) == fixture_digests(COMMITTED_FIXTURE)
    manifest = json.loads((COMMITTED_FIXTURE / "manifest.json").read_text())
    assert manifest["kind"] == "fixture"  # never mistaken for the official download
    assert manifest["release"] == "4.1"
    assert manifest["callsets"]["exome"]["official_md5_base64"] is None


def test_fixture_bgzf_is_plain_gzip_too():
    # BGZF is multi-member gzip; the fixture must decompress with the stdlib.
    with gzip.open(COMMITTED_FIXTURE / EXOME_FILE, "rt") as handle:
        assert handle.read() == "\n".join(fixture_lines("exome")) + "\n"


def test_bgzf_reader_matches_htslib_bgzip(tmp_path):
    if shutil.which("bgzip") is None:
        pytest.skip("bgzip not installed")
    lines = fixture_lines("genome")
    plain = tmp_path / "sites.tsv"
    plain.write_text("\n".join(lines) + "\n")
    packed = tmp_path / "sites.tsv.bgz"
    subprocess.run(["bgzip", "-c", str(plain)], check=True, stdout=open(packed, "wb"))
    with open(packed, "rb") as handle:
        data = b"".join(block for _voffset, block in iter_bgzf_blocks(handle))
    assert data.decode() == plain.read_text()


def test_normalize_and_parse_helpers():
    assert normalize_chrom("chr1") == "1"
    assert normalize_chrom("x") == "X"
    assert normalize_chrom("MT") == "M"
    assert parse_variant_id("1-55039909-TC-T") == ("1", 55039909, "TC", "T")
    with pytest.raises(ValueError):
        parse_variant_id("rs12345")
    with pytest.raises(ValueError):
        parse_variant_id("1-55039909")


# --- verified lookup ---------------------------------------------------------


def test_positive_an_is_reported_per_callset_with_full_provenance(configured):
    result = _tool().run({"chrom": "1", "pos": 55039909})
    entries = _by_callset(result)

    assert entries["exome"]["an"] == 1413216
    assert entries["genome"]["an"] == 152174
    for name, entry in entries.items():
        assert entry["status"] == "verified_positive_an"
        assert entry["an_status"] == "positive"
        assert entry["row"]["locus"] == "chr1:55039909"
        source = entry["source"]
        assert source["kind"] == "preindexed_all_sites"
        assert source["manifest_kind"] == "fixture"
        assert source["provider"] == "gnomAD"
        assert source["release"] == "4.1"
        assert source["dataset"] == "gnomad_r4"
        assert source["callset"] == name
        assert source["reference_genome"] == "GRCh38"
        assert source["source_url"] == (EXOME_URL if name == "exome" else GENOME_URL)
        assert source["sha256"] and source["official_size_bytes"]
    assert entries["exome"]["row"]["flags"] == {
        "outside_broad_capture_region": "false",
        "outside_ukb_capture_region": "false",
        "outside_broad_calling_region": "false",
        "outside_ukb_calling_region": "false",
    }
    assert entries["genome"]["row"]["flags"] == {}
    data = result["data"]
    assert data["request"]["normalized_position"] == "chr1:55039909"
    assert data["request"]["release"] == "4.1"
    assert data["request"]["dataset"] == "gnomad_r4"
    assert data["request"]["reference_genome"] == "GRCh38"
    assert data["queried_at"].endswith("+00:00")
    assert [o["observation_id"] for o in data["observations"]] == [
        entries["exome"]["observation_id"],
        entries["genome"]["observation_id"],
    ]
    assert (
        load_frequency_observation(entries["exome"]["observation_id"])["an"] == 1413216
    )


def test_chr_prefix_and_variant_id_resolve_the_same_locus(configured):
    by_chrom = _by_callset(_tool().run({"chrom": "chr1", "pos": "55039909"}))
    by_variant = _by_callset(
        _tool([_Response(_variant_payload())]).run({"variant_id": "1-55039909-T-G"})
    )

    assert by_chrom["exome"]["an"] == by_variant["exome"]["an"] == 1413216
    assert by_chrom["genome"]["an"] == by_variant["genome"]["an"]
    # The variant-bound receipt is a different fact (it also binds the allele).
    assert by_chrom["exome"]["observation_id"] != by_variant["exome"]["observation_id"]


def test_explicit_zero_row_is_a_no_call_not_a_zero_frequency(configured):
    entries = _by_callset(_tool().run({"chrom": "1", "pos": 11719}))

    assert entries["exome"]["an"] == 0
    assert entries["exome"]["status"] == "zero_denominator"
    assert entries["exome"]["an_status"] == "zero"
    assert entries["exome"]["row"]["flags"]["outside_broad_calling_region"] == "false"
    assert entries["genome"]["status"] == "no_row"
    assert entries["genome"]["an"] is None
    for entry in entries.values():
        assert "af" not in entry
        assert "frequency" not in entry


def test_no_row_is_documented_no_calls_not_unknown(configured):
    entries = _by_callset(_tool().run({"chrom": "1", "pos": 12345}))

    for entry in entries.values():
        assert entry["status"] == "no_row"
        assert entry["an_status"] == "no_row"
        assert entry["an"] is None
        assert entry["row"] is None
        assert (
            "zero gnomAD samples had any kind of genotype call"
            in entry["semantic_note"]
        )
    receipt = load_frequency_observation(entries["exome"]["observation_id"])
    assert receipt["an"] is None and receipt["an_status"] == "no_row"


def test_lookup_reads_rows_that_straddle_block_boundaries(configured):
    source = load_all_sites_source(
        configured, release="4.1", dataset="gnomad_r4", reference_genome="GRCh38"
    )
    index = source.callset("exome")

    assert len(index.voffsets) >= 6  # several BGZF blocks
    assert any(v & 0xFFFF for v in index.voffsets)  # rows starting mid-block
    expected = {}
    for line in fixture_lines("exome")[1:]:
        locus, an, *_flags = line.split("\t")
        label, pos = locus.rsplit(":", 1)
        expected[(label, int(pos))] = int(an)
    for (label, pos), an in expected.items():
        assert index.lookup(label, pos)["an"] == an
    for label, pos in (
        ("chr1", 1),
        ("chr1", 11721),
        ("chrX", 10001 - 1),
        ("chrM", 751),
    ):
        assert index.lookup(label, pos) is None


def test_chrom_label_missing_from_the_source_is_unavailable_not_no_row(configured):
    entries = _by_callset(_tool().run({"chrom": "GL000009.2", "pos": 100}))

    for entry in entries.values():
        assert entry["status"] == "unavailable"
        assert entry["reason"] == "chrom_label_not_in_source"
        assert "chrM" in entry["chrom_labels"]
    assert "M" in {normalize_chrom(label) for label in entries["exome"]["chrom_labels"]}


# --- unavailable / mismatch / source errors ----------------------------------


def test_unconfigured_source_is_unavailable_not_no_row(monkeypatch, tmp_path):
    monkeypatch.delenv(ALL_SITES_ENV, raising=False)
    result = _tool([_Response(_variant_payload())]).run(
        {"variant_id": "1-55039909-T-G"}
    )
    entries = _by_callset(result)

    for entry in entries.values():
        assert entry["status"] == "unavailable"
        assert entry["reason"] == "source_not_configured"
        assert entry["an"] is None
    assert result["data"]["observations"] == []
    assert result["data"]["variant_lookup"]["callsets"]["exome"] == {
        "ac": None,
        "an": None,
    }
    monkeypatch.setenv(ALL_SITES_ENV, str(tmp_path / "missing"))
    entries = _by_callset(_tool().run({"chrom": "1", "pos": 55039909}))
    assert entries["exome"]["reason"] == "source_not_configured"


def test_release_dataset_and_assembly_mismatch(configured):
    # A release with no all-sites resource is never filled from another one.
    entries = _by_callset(
        _tool().run({"chrom": "1", "pos": 55039909, "release": "4.0"})
    )
    for entry in entries.values():
        assert entry["status"] == "mismatch"
        assert entry["reason"] == "release_not_supported"
        assert entry["supported_releases"] == ["4.1"]
    assert (
        _by_callset(
            _tool().run({"chrom": "1", "pos": 55039909, "dataset": "gnomad_r4_non_ukb"})
        )["exome"]["reason"]
        == "dataset_version_mismatch"
    )
    assert (
        _by_callset(
            _tool().run({"chrom": "1", "pos": 55039909, "reference_genome": "GRCh37"})
        )["exome"]["reason"]
        == "assembly_mismatch"
    )
    # A mismatch is decided before any request or source read.
    tool = _tool([_Response(NOT_FOUND)])
    _by_callset(tool.run({"variant_id": "1-55039909-T-G", "release": "2.1.1"}))
    assert tool.calls == []


def test_manifest_for_another_release_or_provider_is_mismatch(configured):
    manifest_path = configured / "manifest.json"
    original = manifest_path.read_text()

    manifest = json.loads(original)
    manifest["release"] = "4.0"
    manifest_path.write_text(json.dumps(manifest))
    try:
        entries = _by_callset(_tool().run({"chrom": "1", "pos": 55039909}))
        assert entries["exome"]["reason"] == "dataset_release_mismatch"
        assert entries["exome"]["status"] == "mismatch"

        manifest["release"] = "4.1"
        manifest["provider"] = "someone-else"
        manifest_path.write_text(json.dumps(manifest))
        assert (
            _by_callset(_tool().run({"chrom": "1", "pos": 55039909}))["genome"][
                "reason"
            ]
            == "provider_mismatch"
        )

        manifest["provider"] = "gnomAD"
        manifest["callsets"]["genome"]["source_url"] = "https://example.org/an.tsv.bgz"
        manifest_path.write_text(json.dumps(manifest))
        assert (
            _by_callset(_tool().run({"chrom": "1", "pos": 55039909}))["exome"]["an"]
            == 1413216
        )  # the untouched callset still answers
        assert (
            _by_callset(_tool().run({"chrom": "1", "pos": 55039909}))["genome"][
                "reason"
            ]
            == "source_url_mismatch"
        )
    finally:
        manifest_path.write_text(original)


def test_tampered_files_are_source_errors(configured):
    data_path = configured / EXOME_FILE
    original = data_path.read_bytes()

    # A byte appended: the size no longer matches the manifest.
    data_path.write_bytes(original + b"\x00")
    try:
        entries = _by_callset(_tool().run({"chrom": "1", "pos": 55039909}))
        assert entries["exome"]["status"] == "source_error"
        assert entries["exome"]["reason"] == "data_size_mismatch"
        assert entries["genome"]["an"] == 152174
        assert entries["exome"]["observation_id"] is None
    finally:
        data_path.write_bytes(original)

    # Index bound to a different data digest than the manifest declares.
    index_path = configured / (EXOME_FILE + ".tui.tsv")
    original_index = index_path.read_text()
    try:
        index_path.write_text(
            original_index.replace("# data_sha256\t", "# data_sha256\t0")
        )
        entries = _by_callset(_tool().run({"chrom": "1", "pos": 55039909}))
        assert entries["exome"]["reason"] == "index_digest_mismatch"
    finally:
        index_path.write_text(original_index)

    # Head/tail digest of the data no longer matches the index.
    try:
        index_path.write_text(
            original_index.replace("# data_head_sha256\t", "# data_head_sha256\t0")
        )
        assert (
            _by_callset(_tool().run({"chrom": "1", "pos": 55039909}))["exome"]["reason"]
            == "data_digest_mismatch"
        )
    finally:
        index_path.write_text(original_index)

    # Truncated index: fewer checkpoints than the header promises.
    try:
        lines = original_index.splitlines(keepends=True)
        index_path.write_text("".join(lines[:-3]))
        assert (
            _by_callset(_tool().run({"chrom": "1", "pos": 55039909}))["exome"]["reason"]
            == "index_truncated"
        )
    finally:
        index_path.write_text(original_index)


def test_symlinked_source_file_is_refused(configured):
    data_path = configured / EXOME_FILE
    real = configured / "real.bgz"
    os.rename(data_path, real)
    try:
        data_path.symlink_to(real)
        entries = _by_callset(_tool().run({"chrom": "1", "pos": 55039909}))
        assert entries["exome"]["status"] == "source_error"
        assert entries["exome"]["reason"] == "symlink_not_allowed"
    finally:
        data_path.unlink()
        os.rename(real, data_path)


def test_official_kind_requires_the_official_size(tmp_path, monkeypatch):
    directory = build_fixture_directory(tmp_path / "claimed", kind="official")
    monkeypatch.setenv(ALL_SITES_ENV, str(directory))

    entries = _by_callset(_tool().run({"chrom": "1", "pos": 55039909}))

    assert entries["exome"]["status"] == "source_error"
    assert entries["exome"]["reason"] == "official_size_mismatch"
    assert entries["genome"]["status"] == "source_error"


def test_source_errors_never_become_receipts(configured):
    data_path = configured / EXOME_FILE
    original = data_path.read_bytes()
    data_path.write_bytes(original + b"\x00")
    try:
        result = _tool([_Response(_variant_payload())]).run(
            {"variant_id": "1-55039909-T-G"}
        )
        assert [o["callset"] for o in result["data"]["observations"]] == ["genome"]
    finally:
        data_path.write_bytes(original)


# --- variant binding and the "no alternate" distinction ---------------------


def test_covered_no_alternate_needs_a_positive_an_and_a_verified_absence(configured):
    # The variant is absent from the release at a locus both callsets called.
    entries = _by_callset(
        _tool([_Response(NOT_FOUND)]).run({"variant_id": "1-55039909-T-G"})
    )
    for entry in entries.values():
        assert entry["status"] == "covered_no_alternate"
        assert entry["alternate"]["status"] == "not_found"
        assert entry["alternate"]["ac"] is None
    # Seen in exomes, never in genomes: an explicit AC=0 record and a null block.
    payload = _variant_payload(exome={"ac": 5, "an": 1413216}, genome=None)
    entries = _by_callset(
        _tool([_Response(payload)]).run({"variant_id": "1-55039909-T-G"})
    )
    assert entries["exome"]["status"] == "alternate_observed"
    assert entries["exome"]["alternate"] == {
        "status": "observed",
        "ac": 5,
        "an": 1413216,
    }
    assert entries["genome"]["status"] == "covered_no_alternate"
    assert entries["genome"]["alternate"] == {
        "status": "absent_from_callset",
        "ac": None,
        "an": None,
    }
    payload = _variant_payload(
        exome={"ac": 5, "an": 1413216}, genome={"ac": 0, "an": 152174}
    )
    entries = _by_callset(
        _tool([_Response(payload)]).run({"variant_id": "1-55039909-T-G"})
    )
    assert entries["genome"]["status"] == "covered_no_alternate"
    assert entries["genome"]["alternate"] == {
        "status": "ac_zero",
        "ac": 0,
        "an": 152174,
    }
    # A locus nobody called cannot make absence meaningful.
    entries = _by_callset(
        _tool([_Response(NOT_FOUND)]).run({"variant_id": "1-12345-A-G"})
    )
    for entry in entries.values():
        assert entry["status"] == "no_row"
        assert entry["alternate"]["status"] == "not_found"


def test_present_block_with_null_count_is_unknown_not_zero(configured):
    # A callset block can be present with null fields; a null count is unknown.
    payload = _variant_payload(
        exome={"ac": None, "an": 1413216}, genome={"ac": 0, "an": 152174}
    )
    entries = _by_callset(
        _tool([_Response(payload)]).run({"variant_id": "1-55039909-T-G"})
    )

    assert entries["exome"]["an"] == 1413216
    assert entries["exome"]["alternate"] == {
        "status": "unavailable",
        "ac": None,
        "an": 1413216,
        "reason": "alternate_count_missing",
    }
    assert (
        entries["exome"]["status"] == "verified_positive_an"
    )  # not a verified absence
    assert entries["genome"]["status"] == "covered_no_alternate"


def test_variant_graphql_rate_limit_keeps_an_and_never_claims_absence(
    configured, monkeypatch
):
    tool = _tool([_Response({}, 429)], monkeypatch)
    result = tool.run({"variant_id": "1-55039909-T-G"})

    assert len(tool.calls) == 3
    lookup = result["data"]["variant_lookup"]
    assert lookup["status"] == "error"
    assert lookup["error_code"] == "rate_limited"
    assert lookup["retryable"] is True
    entries = _by_callset(result)
    assert entries["exome"]["an"] == 1413216  # the local AN is intact
    assert entries["exome"]["status"] == "verified_positive_an"
    assert entries["exome"]["alternate"]["status"] == "transport_error"
    assert "covered_no_alternate" not in {e["status"] for e in entries.values()}


def test_variant_network_failure_then_success(configured, monkeypatch):
    tool = _tool(
        [
            requests.exceptions.ConnectionError("reset"),
            _Response(_variant_payload(exome={"ac": 1, "an": 10})),
        ],
        monkeypatch,
    )
    entries = _by_callset(tool.run({"variant_id": "1-55039909-T-G"}))

    assert len(tool.calls) == 2
    assert entries["exome"]["status"] == "alternate_observed"
    assert entries["exome"]["alternate"] == {"status": "observed", "ac": 1, "an": 10}


def test_variant_locus_mismatch_is_never_substituted(configured):
    # The requested locus and the variant id disagree: no lookup at all.
    tool = _tool([_Response(_variant_payload())])
    entries = _by_callset(
        tool.run({"chrom": "1", "pos": 55039910, "variant_id": "1-55039909-T-G"})
    )
    assert tool.calls == []
    for entry in entries.values():
        assert entry["status"] == "mismatch"
        assert entry["reason"] == "variant_locus_mismatch"
        assert entry["observation_id"] is None

    # gnomAD answered about a different position than the id asked for.
    tool = _tool([_Response(_variant_payload(pos=55039910))])
    entries = _by_callset(tool.run({"variant_id": "1-55039909-T-G"}))
    assert entries["exome"]["status"] == "mismatch"
    assert entries["exome"]["reason"] == "variant_response_mismatch"

    # A GRCh37 answer cannot bind a GRCh38 locus.
    tool = _tool([_Response(_variant_payload(reference_genome="GRCh37"))])
    assert _by_callset(tool.run({"variant_id": "1-55039909-T-G"}))["exome"][
        "reason"
    ] == ("variant_assembly_mismatch")


def test_indel_site_an_does_not_claim_detectability(configured):
    payload = _variant_payload(
        "1-55051215-G-GA",
        pos=55051215,
        ref="G",
        alt="GA",
        exome={"ac": 0, "an": 1413216},
    )
    entries = _by_callset(
        _tool([_Response(payload)]).run({"variant_id": "1-55051215-G-GA"})
    )

    for entry in entries.values():
        assert entry["an"] in (1413216, 152170)
        assert entry["detectability"]["status"] == "uncertain"
        assert (
            entry["detectability"]["reason"]
            == "indel_site_an_does_not_establish_indel_callability"
        )
        # Site AN is reported, but "covered, allele not seen" is not claimed.
        assert entry["status"] == "verified_positive_an"
        assert entry["alternate"]["status"] in {"ac_zero", "absent_from_callset"}
    assert (
        entries["exome"]["alternate"]["status"] == "ac_zero"
    )  # an explicit AC=0 record
    assert (
        entries["genome"]["alternate"]["status"] == "absent_from_callset"
    )  # a null block
    snv = _by_callset(
        _tool([_Response(_variant_payload())]).run({"variant_id": "1-55039909-T-G"})
    )
    assert snv["exome"]["detectability"]["status"] == "snv_site"
    locus_only = _by_callset(_tool().run({"chrom": "1", "pos": 55039909}))
    assert locus_only["exome"]["detectability"]["status"] == "not_assessed"


# --- receipts ----------------------------------------------------------------


def test_receipt_binding_is_exact_and_reusable(configured):
    tool = _tool([_Response(NOT_FOUND), _Response(NOT_FOUND)])
    first = _by_callset(tool.run({"variant_id": "1-55039909-T-G"}))
    second = _by_callset(tool.run({"variant_id": "1-55039909-T-G"}))
    observation_id = first["exome"]["observation_id"]

    assert observation_id == second["exome"]["observation_id"]  # content-addressed
    receipt = load_frequency_observation(observation_id)
    assert receipt["observation_kind"] == "allele_number"
    assert receipt["variant_id"] == "1-55039909-T-G"
    assert receipt["locus"] == "chr1:55039909"
    assert receipt["callset"] == "exome"
    assert receipt["dataset_release"] == "4.1"
    assert receipt["status"] == "covered_no_alternate"
    assert receipt["source"]["manifest_kind"] == "fixture"
    assert "queried_at" not in receipt  # lookup time is not part of the fact

    expect = {
        "dataset": "gnomad_r4",
        "dataset_release": "4.1",
        "reference_genome": "GRCh38",
        "callset": "exome",
    }
    assert evaluate_allele_number_observation(expect, receipt)["status"] == "verified"
    assert evaluate_allele_number_observation(expect, receipt)["an"] == 1413216
    for change, reason in (
        ({"callset": "genome"}, "callset_mismatch"),
        ({"callset": "joint"}, "callset_mismatch"),
        ({"dataset_release": "4.0"}, "dataset_release_mismatch"),
        ({"dataset": "gnomad_r2_1"}, "dataset_version_mismatch"),
        ({"reference_genome": "GRCh37"}, "assembly_mismatch"),
        ({"variant_id": "1-55039909-T-A"}, "variant_mismatch"),
        ({"locus": "chr1:55039910"}, "locus_mismatch"),
    ):
        outcome = evaluate_allele_number_observation({**expect, **change}, receipt)
        assert outcome["status"] == "mismatch"
        assert outcome["reason"] == reason


def test_an_receipt_is_not_a_frequency_measure():
    # Even a hand-built receipt that claims a frequency is never scored as one.
    observation = {
        "observation_kind": "allele_number",
        "dataset": "gnomad_r4",
        "dataset_release": "4.1",
        "reference_genome": "GRCh38",
        "callset": "joint",
        "af": 0.0,
    }
    rule = parse_frequency_rule(
        "PM2", "Supporting", "AF <= 0.0001 in gnomAD v4.1 joint", "synthetic:kind"
    )

    assert rule["resolution_status"] == "resolved"
    outcome = evaluate_frequency_rule(rule, observation)
    assert outcome["status"] == "unresolved"
    assert outcome["reason"] == "observation_kind_mismatch"


def test_status_is_not_automatic_pm2(configured):
    result = _tool([_Response(NOT_FOUND)]).run({"variant_id": "1-55039909-T-G"})
    data = result["data"]

    for forbidden in ("pm2", "PM2", "evidence", "classification", "criteria"):
        assert forbidden not in data
    assert "not PM2 evidence" in data["pm2_note"]


# --- request validation and the catalog --------------------------------------


def test_invalid_requests_are_errors(configured):
    tool = _tool()
    for arguments in (
        {},
        {"chrom": "1"},
        {"pos": 100},
        {"chrom": "1", "pos": 0},
        {"chrom": "1", "pos": -5},
        {"variant_id": "rs123"},
        {"chrom": "1", "pos": 55039909, "callsets": ["joint"]},
        {"chrom": "1", "pos": 55039909, "callsets": ["exome", "joint"]},
    ):
        result = tool.run(arguments)
        assert result["status"] == "error", arguments
        assert result["error_code"] == "invalid_request"
        assert result["data"] is None
    assert tool.calls == []


def test_callsets_can_be_requested_separately(configured):
    entries = _by_callset(
        _tool().run({"chrom": "X", "pos": 1000000, "callsets": ["genome"]})
    )

    assert list(entries) == ["genome"]
    assert entries["genome"]["an"] == 74148


def test_catalog_entry_and_sdk_wrapper_are_in_sync():
    import importlib

    catalog = json.loads(
        (
            Path(__file__).parents[2] / "src/tooluniverse/data/gnomad_tools.json"
        ).read_text()
    )
    entry = next(e for e in catalog if e["name"] == "gnomad_get_site_allele_number")
    assert entry["type"] == "gnomADGetSiteAlleleNumber"
    assert set(entry["parameter"]["properties"]) >= {
        "chrom",
        "pos",
        "variant_id",
        "release",
        "dataset",
        "reference_genome",
        "callsets",
        "include_observation",
    }
    assert "TOOLUNIVERSE_GNOMAD_ALL_SITES_DIR" in entry["description"]
    wrapper = importlib.import_module(
        "tooluniverse.tools.gnomad_get_site_allele_number"
    )
    assert callable(wrapper.gnomad_get_site_allele_number)


def test_existing_frequency_receipts_are_unchanged_by_the_an_adapter(monkeypatch):
    # The populations tool still issues the same AF/FAF receipts as before.
    payload = {
        "data": {
            "variant": {
                "variant_id": "1-100-A-G",
                "reference_genome": "GRCh38",
                "chrom": "1",
                "pos": 100,
                "ref": "A",
                "alt": "G",
                "joint": {
                    "ac": 0,
                    "an": 0,
                    "faf95": {"popmax": 0.0, "popmax_population": "nfe"},
                },
            }
        }
    }
    tool = gnomADGetVariantPopulations(
        {"name": "gnomad_get_variant_populations", "fields": {}}
    )
    tool.session.post = lambda *_a, **_k: _Response(payload)
    result = tool.run({"variant_id": "1-100-A-G", "include_frequency_evidence": True})

    observation = result["data"]["frequency_evidence"][0]
    assert "observation_kind" not in observation
    assert observation["an"] == 0 and observation["af"] is None
    assert observation["observation_id"].startswith("gnomad_")


def test_prepare_index_rejects_a_non_bgzf_file(tmp_path):
    plain = tmp_path / "plain.tsv"
    plain.write_text("locus\tAN\nchr1:1\t2\n")

    with pytest.raises(AlleleNumberSourceError):
        prepare_all_sites_index(plain, tmp_path / "idx.tsv", callset="exome")


def test_prepare_script_refuses_unofficial_data_and_labels_fixtures(tmp_path):
    import sys

    script = Path(__file__).parents[2] / "scripts" / "gnomad_prepare_all_sites_index.py"
    download = tmp_path / "dl"
    download.mkdir()
    write_bgzf(fixture_lines("exome"), download / EXOME_FILE)

    # Without --fixture a file that is not the official object writes no manifest.
    refused = subprocess.run(
        [
            sys.executable,
            str(script),
            "--callset",
            "exome",
            "--file",
            str(download / EXOME_FILE),
            "--out-dir",
            str(tmp_path / "out"),
        ],
        capture_output=True,
        text=True,
    )
    assert refused.returncode == 3
    assert "md5 MISMATCH" in refused.stderr
    assert not (tmp_path / "out" / "manifest.json").exists()
    # The download is put back and nothing half-prepared is left behind.
    assert (download / EXOME_FILE).is_file()
    assert not (tmp_path / "out" / EXOME_FILE).exists()
    assert not (tmp_path / "out" / (EXOME_FILE + ".tui.tsv")).exists()

    labelled = subprocess.run(
        [
            sys.executable,
            str(script),
            "--callset",
            "exome",
            "--file",
            str(download / EXOME_FILE),
            "--out-dir",
            str(tmp_path / "out"),
            "--fixture",
        ],
        capture_output=True,
        text=True,
    )
    assert labelled.returncode == 0, labelled.stderr
    assert not (download / EXOME_FILE).exists()  # moved into the source directory
    manifest = json.loads((tmp_path / "out" / "manifest.json").read_text())
    assert manifest["kind"] == "fixture"
    assert manifest["callsets"]["exome"]["official_md5_base64"] is None
    assert manifest["callsets"]["exome"]["source_url"] == EXOME_URL
    source = load_all_sites_source(
        tmp_path / "out", release="4.1", dataset="gnomad_r4", reference_genome="GRCh38"
    )
    assert source.callset("exome").lookup("chr1", 55039909)["an"] == 1413216
    assert "TOOLUNIVERSE_GNOMAD_ALL_SITES_DIR" in labelled.stdout


def test_prepare_index_binds_release_and_callset(tmp_path):
    data = tmp_path / "ex.bgz"
    write_bgzf(fixture_lines("exome"), data)
    stats = prepare_all_sites_index(
        data,
        tmp_path / "ex.tui.tsv",
        callset="exome",
        prepared_at="2026-12-01T00:00:00Z",
    )
    header = (tmp_path / "ex.tui.tsv").read_text().splitlines()
    assert stats["rows"] == len(fixture_lines("exome")) - 1
    assert "# release\t4.1" in header and "# callset\texome" in header
    assert f"# data_sha256\t{stats['data_sha256']}" in header
    with pytest.raises(AlleleNumberSourceError):
        prepare_all_sites_index(
            data, tmp_path / "g.tui.tsv", callset="genome"
        )  # wrong columns
