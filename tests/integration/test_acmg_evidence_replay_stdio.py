"""Cross-tool ACMG evidence replay over the installed stdio MCP server (offline).

Integrated base: C 247733e8, already carrying final A a0c9da27 and final B
0612ebce, plus the separately reviewed scene-preflight fixes. One real stdio
session per MCP mode with the installed ``tooluniverse-smcp-stdio`` entry
script walks the handoffs the
three evidence workstreams built, tool to tool, with nothing substituted
between one tool's answer and the next tool's input:

* MCR source -> assessor -> calculator -> recalculation
  (``gnomad_get_regional_missense_constraint`` ->
  ``ACMG_assess_regional_missense_constraint`` ->
  ``ACMG_calculate_classification`` ->
  ``ACMG_recalculate_classification``): the ``oe`` and ``oe_source`` the source
  returns are what the assessor is given, the assessor's record is what the
  calculator is given, and the calculator's request is what the recalculation
  is given;
* scene preflight -> calculator (``ACMG_check_gene_disease_scene``): an
  explicit conflict of the exact scene is the one thing that becomes a
  blocking issue; an unverified scene, an unknown inheritance and a provider
  that could not be read never do;
* ``gnomad_get_variant``: every receipt states which variant was asked in
  which dataset, so a miss is never read as absence from another assembly.

Both modes the project prescribes are exercised with the same calls:
``--include-tools`` registers the six tools by name, and ``--compact-mode``
exposes only the five discovery tools, so each tool is reached through
``get_tool_info`` and ``execute_tool``. A compact listing that omits the six
is therefore not a failure, and the direct listing is not the only mode tested.

No network is involved. A short bootstrap installs
``acmg_evidence_replay.offline_sources`` in the server subprocess before the
installed entry script runs: every provider call is answered from
manifest-bound fixtures, unrouted URLs raise as a dead network would, a socket
guard plus a route log prove zero connection attempts. The server's package is
the installed one; the test asserts where the server loaded it from.

What is a fixture and what is evidence: every provider answer here is
SYNTHETIC and asserts contract behaviour only -- the MCR rows, the gene
documents, the GenCC and ClinGen rows, the gene and its diseases belong to no
real gene, disease or record. ``MONDO:0030534`` (curated gene TCF12) is a real
entry of the bundled subtype map, which the replay pairs with the synthetic
gene. The gnomAD variant answers are the P0 replay's fixtures, bound by its
manifest. The source tool's inspected-table fingerprint is re-pinned to the
synthetic tables, as B's unit suite does; ``manifest.json`` declares that and
the one other scripted sequence (a ClinGen outage). Nothing here is a patient
variant and nothing here is a diagnosis.
"""

import asyncio
import hashlib
import json
import os
import sys
import tempfile
import textwrap
from collections import Counter
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from acmg_evidence_replay.offline_sources import (
    ALL_URL,
    CLINGEN_GENE_VALIDITY_URL,
    GENCC_TSV_URL,
    GNOMAD,
    MANE_GTF_URL,
    MANE_SUMMARY_URL,
    NON_OUTLIER_URL,
)

pytestmark = [pytest.mark.integration, pytest.mark.mcp, pytest.mark.timeout(600)]

ROOT = Path(__file__).resolve().parents[2]
SERVER = Path(sys.prefix) / "bin" / "tooluniverse-smcp-stdio"
FIXTURES = ROOT / "tests" / "integration" / "fixtures" / "acmg_evidence_replay"
MANIFEST = json.loads((FIXTURES / "manifest.json").read_text(encoding="utf-8"))
P0_MANIFEST = json.loads(
    (
        ROOT / "tests" / "integration" / "fixtures" / "acmg_p0_replay" / "manifest.json"
    ).read_text(encoding="utf-8")
)

MCR_SOURCE = "gnomad_get_regional_missense_constraint"
ASSESSOR = "ACMG_assess_regional_missense_constraint"
CALCULATOR = "ACMG_calculate_classification"
RECALCULATOR = "ACMG_recalculate_classification"
PREFLIGHT = "ACMG_check_gene_disease_scene"
VARIANT = "gnomad_get_variant"
REPLAY_TOOLS = (MCR_SOURCE, ASSESSOR, CALCULATOR, RECALCULATOR, PREFLIGHT, VARIANT)
_COMPACT_TOOLS = {
    "find_tools",
    "list_tools",
    "grep_tools",
    "get_tool_info",
    "execute_tool",
}

# Synthetic identities, as the manifest records them.
GENE = "TESTGENE"
TRANSCRIPT = "ENST00000123456.2"
OBSERVATION = "gnomad_mcr_observation:ENST00000123456"
REGION_2 = 52452122  # coding base of the transcript's second published region
REGION_3 = 52453808  # coding base of its third region, flagged low coverage
V2_REGION_2 = 52488008  # coding base of the v2 record's second region
ESTABLISHED = "MONDO:9000001"
REFUTED = "MONDO:9000002"
NO_RELATIONSHIP = "MONDO:9000003"
AD = "HP:0000006"
CURATED_SUBTYPE = "MONDO:0030534"  # the bundled map's own entry: TCF12
CURATED_SUBTYPE_GENE = "TCF12"
OUTAGE_GENE = "SECONDGENE"
OUTAGE_DISEASE = "MONDO:9000004"
GENE_PAGE_R2 = (
    "https://gnomad.broadinstitute.org/gene/ENSG00000123456?dataset=gnomad_r2_1"
)
P0_SYNTHETIC_VARIANT = "10-87900000-C-T"
P0_PUBLIC_MISS = "1-55039910-A-G"

# Manifest keys of the two fixtures a receipt is compared with byte for byte.
NON_OUTLIER_ENTRY = (
    "tests/integration/fixtures/acmg_evidence_replay/gnomad/"
    "gnomad_v4.1.1_non_outlier_mcrs.tsv"
)
GENCC_ENTRY = (
    "tests/integration/fixtures/acmg_evidence_replay/gencc/"
    "submissions-export-synthetic.tsv"
)
MANE_SUMMARY_ENTRY = (
    "tests/integration/fixtures/acmg_evidence_replay/mane/"
    "MANE.GRCh38.v0.95.summary.txt.gz"
)
MANE_GTF_ENTRY = (
    "tests/integration/fixtures/acmg_evidence_replay/mane/"
    "MANE.GRCh38.v0.95.select_ensembl_genomic.gtf.gz"
)

PATHOGENIC = [
    "PVS1",
    "PS1",
    "PS2",
    "PS3",
    "PS4",
    "PM1",
    "PM2",
    "PM3",
    "PM4",
    "PM5",
    "PM6",
    "PP1",
    "PP2",
    "PP3",
    "PP4",
    "PP5",
]
BENIGN = [
    "BA1",
    "BS1",
    "BS2",
    "BS3",
    "BS4",
    "BP1",
    "BP2",
    "BP3",
    "BP4",
    "BP5",
    "BP6",
    "BP7",
]
CRITERIA = PATHOGENIC + BENIGN

BOOTSTRAP = textwrap.dedent(
    """
    import runpy, sys
    state_dir, root, server = sys.argv[1:4]
    # Only the test helper directory is added, and the working directory is
    # dropped: the package the server loads can then only be the installed one.
    sys.path[:] = [part for part in sys.path if part not in ("", ".", root)]
    sys.path.insert(0, root + "/tests/integration")
    from acmg_evidence_replay.offline_sources import install
    install(state_dir, root)
    sys.argv = [server] + sys.argv[4:]
    runpy.run_path(server, run_name="__main__")
    """
)


# --------------------------------------------------------------------------- #
# Calculator requests
# --------------------------------------------------------------------------- #


def _ev(criterion, status="not_assessed", **fields):
    record = {
        "criterion": criterion,
        "status": status,
        "strength": None,
        "rationale": "",
        "source_refs": [],
        "rule_refs": [],
        "evidence_ids": [],
    }
    from helpers.acmg_sources import source_record

    record.update(fields)
    return source_record(record)


def _request(*records, blocking_issues=()):
    """The calculator's four-key request: one record per criterion, 28 in all."""
    from helpers.acmg_sources import bind_test_request

    by_criterion = {record["criterion"]: record for record in records}
    return bind_test_request(
        {
            "variant_context": {
                "variant": "SYNTHETIC-REPLAY TESTGENE NM_999999.1:c.1000C>T",
                "gene": GENE,
                "disease": ESTABLISHED,
                "inheritance_mode": "Autosomal dominant inheritance",
            },
            "rule_context": {
                "cspec_lookup_status": "no_released_spec",
                "combination_method": "tavtigian2020",
                "specification": None,
                "applicable_rules_complete": True,
                "response_mode": "summary",
            },
            "evidence": [by_criterion.get(code, _ev(code)) for code in CRITERIA],
            "blocking_issues": list(blocking_issues),
        }
    )


def _source_query(**changes):
    query = {
        "release": "4.1.1",
        "reference_genome": "GRCh38",
        "gene": GENE,
        "transcript": TRANSCRIPT,
        "chrom": "chr3",
        "position": REGION_2,
    }
    query.update(changes)
    return query


def _assessor_arguments(source, **changes):
    """The assessor's input, built from the source tool's own answer."""
    data = source["data"]
    (row,) = data["rows"]
    # Each release prints its own chi-square column; the caller cites the row.
    p_value = row.get("region_oe_chisq_p") or row.get("p_value")
    arguments = {
        "gene": GENE,
        "transcript": TRANSCRIPT,
        "consequence": "missense_variant",
        "variant_position": {
            "chrom": data["query"]["chrom"],
            "position": data["query"]["position"],
            "reference_genome": data["query"]["reference_genome"],
        },
        "missense_mechanism": "common",
        "cspec": {
            "status": "no_released_spec",
            "pm1_defined": False,
            "calibration_allowed": True,
        },
        # Passed through untouched: these two are the handoff under test.
        "oe": data["oe"],
        "oe_source": data["oe_source"],
        "depletion_evidence": {
            "supported": True,
            "source": (
                f"{source['url']} (published region row, chi-square p {p_value})"
            ),
        },
    }
    arguments.update(changes)
    return arguments


# --------------------------------------------------------------------------- #
# Session plumbing
# --------------------------------------------------------------------------- #


def _parse(call):
    try:
        return json.loads(call.content[0].text)
    except (ValueError, AttributeError, IndexError):
        return {"isError": True, "raw": str(call)}


_TRUNCATED = []


def _untruncate(receipt):
    """Follow the compact-mode truncation handle and keep the disclosure.

    A tool answer above the server's 100,000-character limit is delivered as a
    preview plus ``_full_result_file``. No receipt here is expected to reach
    it; the list of disclosures is asserted empty so a regression that grows
    one is seen rather than read from a preview.
    """
    if not isinstance(receipt, dict) or not receipt.get("_truncated"):
        return receipt
    _TRUNCATED.append(
        {
            "total_chars": receipt["_total_chars"],
            "note": receipt["_note"],
            "file": receipt["_full_result_file"],
        }
    )
    path = Path(receipt["_full_result_file"])
    full = json.loads(path.read_text(encoding="utf-8"))
    path.unlink()
    return full


async def _workflow(call):
    """The replay itself: every step goes through the real MCP tool-call path."""
    out = {}

    # ---- 1. MCR source: two positions of one transcript, then the v2 record
    out["source_v4"] = await call(MCR_SOURCE, _source_query())
    out["source_v4_second"] = await call(MCR_SOURCE, _source_query(position=REGION_3))
    out["source_v2"] = await call(
        MCR_SOURCE,
        _source_query(release="2.1.1", reference_genome="GRCh37", position=V2_REGION_2),
    )
    # Refused before anything is sent.
    out["source_mismatched_assembly"] = await call(
        MCR_SOURCE, _source_query(reference_genome="GRCh37")
    )

    # ---- 2. Assessor: the source's payload, unchanged
    out["assessed_pp2"] = await call(ASSESSOR, _assessor_arguments(out["source_v4"]))
    out["assessed_release_mismatch"] = await call(
        ASSESSOR, _assessor_arguments(out["source_v4"], calibration="2024_pm1")
    )
    out["assessed_pm1"] = await call(
        ASSESSOR,
        _assessor_arguments(
            out["source_v2"],
            calibration="2024_pm1",
            hotspot_or_critical_domain_evidence={
                "fact_id": "synthetic-hotspot",
                "source": "synthetic independent hotspot result",
                "max_strength": "Moderate",
            },
        ),
    )

    # ---- 3. Calculator: one observation under two codes
    pp2 = out["assessed_pp2"]["evidence_record"]
    pm1 = out["assessed_pm1"]["evidence_record"]
    # The same criterion on a fact of its own: no shared id with the PP2 record.
    independent_pm1 = _ev(
        "PM1",
        "met",
        strength="Moderate",
        rationale="Synthetic PM1 on an independent domain fact; no regional OE",
        source_refs=["synthetic independent hotspot result"],
        rule_refs=["synthetic:rule"],
        evidence_ids=["synthetic-hotspot"],
    )
    out["calc_pp2"] = await call(CALCULATOR, _request(pp2))
    out["calc_one_observation"] = await call(CALCULATOR, _request(pp2, pm1))
    out["calc_independent_pm1"] = await call(CALCULATOR, _request(pp2, independent_pm1))

    # ---- 4. Recalculation: a retry, a revision, and a withheld one
    out["recalc_retry"] = await call(
        RECALCULATOR,
        {"original_request": _request(pp2), "replacements": [pp2]},
    )
    out["recalc_revision"] = await call(
        RECALCULATOR,
        {"original_request": _request(pp2), "replacements": [independent_pm1]},
    )
    out["recalc_same_observation"] = await call(
        RECALCULATOR, {"original_request": _request(pp2), "replacements": [pm1]}
    )
    # A replacement is one criterion record; it cannot carry request-level keys.
    out["recalc_smuggled_blockers"] = await call(
        RECALCULATOR,
        {
            "original_request": _request(pp2),
            "replacements": [dict(independent_pm1, blocking_issues=[])],
        },
    )

    # ---- 5. Scene preflight: the exact scene, then what is not a conflict
    out["scene_established"] = await call(
        PREFLIGHT, {"gene": GENE, "mondo_id": ESTABLISHED, "inheritance_id": AD}
    )
    out["scene_refuted"] = await call(
        PREFLIGHT, {"gene": GENE, "mondo_id": REFUTED, "inheritance_id": AD}
    )
    out["scene_unknown_inheritance"] = await call(
        PREFLIGHT, {"gene": GENE, "mondo_id": REFUTED, "inheritance_id": None}
    )
    out["scene_no_relationship"] = await call(
        PREFLIGHT, {"gene": GENE, "mondo_id": NO_RELATIONSHIP, "inheritance_id": AD}
    )
    out["scene_subtype_mismatch"] = await call(
        PREFLIGHT, {"gene": GENE, "mondo_id": CURATED_SUBTYPE, "inheritance_id": AD}
    )
    # The ClinGen route has answered once by now; this read meets the outage.
    out["scene_provider_outage"] = await call(
        PREFLIGHT,
        {"gene": OUTAGE_GENE, "mondo_id": OUTAGE_DISEASE, "inheritance_id": AD},
    )
    out["scene_blank_provider"] = await call(
        PREFLIGHT,
        {"gene": OUTAGE_GENE, "mondo_id": OUTAGE_DISEASE, "inheritance_id": AD},
    )

    # ---- 6. Calculator: only an explicit conflict blocks
    out["calc_blocked_by_conflict"] = await call(
        CALCULATOR,
        _request(pp2, blocking_issues=[out["scene_refuted"]["message"]]),
    )

    # ---- 7. gnomAD variant lookup: what was asked, on every receipt
    out["variant_default_dataset"] = await call(
        VARIANT, {"variant_id": P0_SYNTHETIC_VARIANT}
    )
    out["variant_explicit_r4"] = await call(
        VARIANT, {"variant_id": P0_SYNTHETIC_VARIANT, "dataset": "gnomad_r4"}
    )
    out["variant_missed_on_grch37"] = await call(
        VARIANT, {"variant_id": P0_PUBLIC_MISS, "dataset": "gnomad_r2_1"}
    )
    return out


def _drive(mode, state_dir):
    """Run one offline stdio session in `mode`; returns what the workflow collected."""
    server_args = (
        ["--include-tools", *REPLAY_TOOLS] if mode == "direct" else ["--compact-mode"]
    )

    async def session():
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-c",
                BOOTSTRAP,
                str(state_dir),
                str(ROOT),
                str(SERVER),
                *server_args,
            ],
            env={
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "PYTHONHASHSEED": "1" if mode == "direct" else "2",
                "PYTHONUNBUFFERED": "1",
                "TOOLUNIVERSE_LIGHT_IMPORT": "1",
            },
        )

        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as client,
        ):
            await client.initialize()
            listed = await client.list_tools()
            schemas = {
                tool.name: getattr(tool, "inputSchema", None) or tool.input_schema
                for tool in listed.tools
            }

            if mode == "direct":
                # Registered by name.
                async def call(name, arguments):
                    return _untruncate(_parse(await client.call_tool(name, arguments)))

            else:
                # Compact: the catalog stays loaded behind execute_tool.
                async def call(name, arguments):
                    return _untruncate(
                        _parse(
                            await client.call_tool(
                                "execute_tool",
                                {"tool_name": name, "arguments": arguments},
                            )
                        )
                    )

            _TRUNCATED.clear()
            out = await _workflow(call)
            out["truncated"] = list(_TRUNCATED)
            out["listed"] = sorted(schemas)
            out["schemas"] = schemas
            if mode == "compact":
                out["info"] = {}
                for name in REPLAY_TOOLS:
                    out["info"][name] = _parse(
                        await client.call_tool("get_tool_info", {"tool_names": name})
                    )
            return out

    from unittest.mock import patch

    with patch.dict(
        os.environ, {"TOOLUNIVERSE_CSPEC_RUNTIME_DIR": str(state_dir / "cspec")}
    ):
        return asyncio.run(session())


_RUNS = {}
_STATES = {}


def _run(mode):
    """One server per mode; a stdio start costs several seconds."""
    if mode not in _RUNS:
        _STATES[mode] = Path(tempfile.mkdtemp(prefix=f"acmg-evidence-replay-{mode}-"))
        _RUNS[mode] = _drive(mode, _STATES[mode])
    return _RUNS[mode]


def _receipts(mode):
    """The workflow's answers only: what must be identical in both modes."""
    return {
        key: value
        for key, value in _run(mode).items()
        if key not in ("listed", "schemas", "info")
    }


def _route_log(mode):
    lines = (_STATES[mode] / "route_log.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def _reasons(receipt):
    return [item["reason"] for item in receipt["data"].get("review_reasons", [])]


def _codes(receipt):
    return [item["code"] for item in receipt["reasons"]]


def _walk(value):
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _walk(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk(item)


def _stable(value):
    """A copy without the fields that measure the call rather than describe it:
    when it was made (``retrieved_at``) and how long each source's read took
    (``elapsed_seconds``). Both differ between two runs of the same call."""
    copy = deepcopy(value)
    for item in _walk(copy):
        item.pop("retrieved_at", None)
        item.pop("elapsed_seconds", None)
    return copy


# --------------------------------------------------------------------------- #
# Environment and revision binding
# --------------------------------------------------------------------------- #


def test_server_entry_comes_from_this_environment():
    assert SERVER.exists(), (
        f"tooluniverse-smcp-stdio entry point is missing from the current test "
        f"environment ({SERVER}); run tests with the environment the wheel is "
        "installed in"
    )


def test_fixture_manifest_is_revision_bound():
    """Every replay fixture matches its recorded SHA-256, and the routes name
    the URLs the tools themselves call."""
    for relative, entry in MANIFEST["files"].items():
        path = ROOT / relative
        assert path.is_file(), relative
        body = path.read_bytes()
        assert hashlib.sha256(body).hexdigest() == entry["sha256"], relative
        assert len(body) == entry["size"], relative
        assert (entry["kind"], entry["label"]) == ("fixture", "SYNTHETIC"), relative

    from tooluniverse import acmg_scene_preflight as preflight
    from tooluniverse import clingen_tool, gencc_tool
    from tooluniverse import gnomad_regional_missense_constraint as source

    tables = source.MCR_TABLES
    assert (NON_OUTLIER_URL, ALL_URL) == (tables["non_outlier"], tables["all"])
    assert source.GNOMAD_API_URL == GNOMAD
    assert source.MANE_SOURCES == {
        "summary": MANE_SUMMARY_URL,
        "gtf": MANE_GTF_URL,
    }
    assert gencc_tool.GENCC_TSV_URL == GENCC_TSV_URL
    assert preflight.CLINGEN_GENE_VALIDITY_URL == CLINGEN_GENE_VALIDITY_URL
    assert clingen_tool.CLINGEN_BASE_URL + "/kb/gene-validity/download" == (
        CLINGEN_GENE_VALIDITY_URL
    )
    # The fingerprint the tool ships is the real table's. The synthetic table
    # does not match it, which is exactly why the replay declares the re-pin.
    assert (
        MANIFEST["files"][NON_OUTLIER_ENTRY]["size"]
        < source.INSPECTED_SNAPSHOTS[NON_OUTLIER_URL]["size"]
    )

    for relative, bound_by in MANIFEST["reused_fixtures_bound_elsewhere"].items():
        entry = P0_MANIFEST["files"][relative]
        assert (
            hashlib.sha256((ROOT / relative).read_bytes()).hexdigest()
            == entry["sha256"]
        ), relative
        assert bound_by == "tests/integration/fixtures/acmg_p0_replay/manifest.json"

    # The subtype rule is the bundled map's own real entry, not a fixture row.
    bundled = json.loads(preflight.SUBTYPE_MAP_FILE.read_text(encoding="utf-8"))
    entry = next(
        item for item in bundled["entries"] if item["mondo_id"] == CURATED_SUBTYPE
    )
    assert entry["gene_symbol"] == CURATED_SUBTYPE_GENE


@pytest.mark.parametrize("mode", ["direct", "compact"])
def test_server_runs_the_installed_package(mode):
    """The subprocess loaded the wheel installed in this environment, not a
    checkout: passing tests are not by themselves proof of that."""
    _run(mode)
    origin = json.loads(
        (_STATES[mode] / "server_origin.json").read_text(encoding="utf-8")
    )
    package = Path(origin["tooluniverse_file"]).resolve()
    assert package.is_relative_to(Path(sys.prefix).resolve()), origin
    assert "site-packages" in package.parts, origin
    assert not package.is_relative_to(ROOT), origin
    assert Path(origin["source_module"]).resolve().parent == package.parent, origin
    assert origin["prefix"] == sys.prefix, origin


@pytest.mark.parametrize("mode", ["direct", "compact"])
def test_each_mode_reaches_the_six_tools(mode):
    run = _run(mode)
    if mode == "direct":
        assert run["listed"] == sorted((*REPLAY_TOOLS, "find_tools"))
        schemas = run["schemas"]
    else:
        # Only the five discovery tools are listed; that is not a failure.
        assert run["listed"] == sorted(_COMPACT_TOOLS)
        for name, info in run["info"].items():
            assert info.get("name") == name, (name, info)
            assert info.get("description"), name
        schemas = {name: info["parameter"] for name, info in run["info"].items()}
        assert run["info"][MCR_SOURCE]["type"] == "GnomADRegionalMissenseConstraintTool"

    assert set(schemas[MCR_SOURCE]["required"]) == {
        "release",
        "reference_genome",
        "gene",
        "transcript",
        "chrom",
        "position",
    }
    assert schemas[MCR_SOURCE]["additionalProperties"] is False
    assert schemas[PREFLIGHT]["additionalProperties"] is False
    assert set(schemas[PREFLIGHT]["required"]) == {"gene", "mondo_id", "inheritance_id"}
    assert set(schemas[CALCULATOR]["required"]) == {
        "variant_context",
        "rule_context",
        "evidence",
        "blocking_issues",
    }


# --------------------------------------------------------------------------- #
# MCR source -> assessor
# --------------------------------------------------------------------------- #


def _table_digest(name):
    body = (
        ROOT / "tests/integration/fixtures/acmg_evidence_replay/gnomad" / name
    ).read_bytes()
    return hashlib.md5(body).hexdigest(), hashlib.sha256(body).hexdigest()


@pytest.mark.parametrize("mode", ["direct", "compact"])
def test_mcr_source_hands_a_verified_payload_to_the_assessor(mode):
    out = _receipts(mode)
    first = out["source_v4"]
    assert first["status"] == "success", first
    data = first["data"]
    assert (data["query_status"], data["reason"], data["eligible"]) == (
        "matched",
        "region_matched",
        True,
    )
    assert first["url"] == NON_OUTLIER_URL
    # The published ratio, as a number and as the text the source printed.
    assert (data["oe"], data["oe_raw"]) == (0.054907, "5.4907e-02")
    assert data["oe_source"] == {
        "dataset": "gnomad_mcr",
        "version": "4.1.1",
        "metric": "regional_missense_oe",
        "region_id": "gnomad_v4.1.1_non_outlier_mcrs:ENST00000123456:chr3:52451820-52453000",
        "url": NON_OUTLIER_URL,
        # The table publishes the stable ID without a version; none is added.
        "transcript": "ENST00000123456",
        "assembly": "GRCh38",
        "chrom": "chr3",
        "start": 52451820,
        "end": 52453000,
        "region_count": 3,
    }
    # Eligibility rests on a table that is the inspected one, byte for byte.
    md5, sha256 = _table_digest("gnomad_v4.1.1_non_outlier_mcrs.tsv")
    assert data["provenance"]["source"] == {
        "kind": "object_table",
        "url": NON_OUTLIER_URL,
        "api_url": None,
        "table": "non_outlier",
        "field_path": None,
        "schema_url": None,
        "generation": MANIFEST["files"][NON_OUTLIER_ENTRY]["generation"],
        "md5": md5,
        "sha256": sha256,
        "size": 896,
        "integrity": "verified",
        "matches_inspected_snapshot": True,
    }
    assert data["provenance"]["cache"] == {
        "table": "miss",
        "mane": "miss",
        "gene": "miss",
    }
    # Every comparison the mapping rests on passed, each with both values.
    checks = {item["name"]: item for item in data["mapping"]["checks"]}
    assert set(checks) == {
        "gene_symbol",
        "transcript_version",
        "mane_status",
        "transcript_chrom",
        "position_in_transcript",
        "region_chrom",
        "position_in_region",
        "cds_model",
        "gtf_gene",
        "coding_position",
        "region_within_transcript",
    }
    assert all(item["passed"] for item in checks.values()), checks
    assert data["mapping"]["status"] == "verified"
    assert checks["transcript_version"]["expected"] == "2"
    assert checks["transcript_version"]["received"] == "2"
    assert checks["transcript_version"]["source"].startswith(MANE_SUMMARY_URL)
    assert checks["coding_position"]["source"].startswith(MANE_GTF_URL)
    assert not any(
        "gnomad.broadinstitute.org" in item["source"] for item in checks.values()
    )

    historical = data["mapping"]["historical"]
    assert historical["name"] == "NCBI MANE Select v0.95"
    assert historical["ensembl_nuc"] == TRANSCRIPT
    assert historical["mane_status"] == "MANE Select"
    assert historical["summary"] == {
        "url": MANE_SUMMARY_URL,
        "sha256": MANIFEST["files"][MANE_SUMMARY_ENTRY]["sha256"],
        "bytes": MANIFEST["files"][MANE_SUMMARY_ENTRY]["size"],
    }
    assert historical["gtf"] == {
        "url": MANE_GTF_URL,
        "sha256": MANIFEST["files"][MANE_GTF_ENTRY]["sha256"],
        "bytes": MANIFEST["files"][MANE_GTF_ENTRY]["size"],
    }
    current = data["mapping"]["current_model"]
    assert current["status"] == "agrees"
    assert current["provider"]["gene_symbol"] == GENE
    assert all(item["passed"] for item in current["checks"])

    # The second position of the same transcript: the table and the gene
    # document are the ones already verified, and the row's own quality flag
    # is repeated where the OE is read.
    second = out["source_v4_second"]["data"]
    assert (second["oe"], second["provenance"]["cache"]) == (
        0.084369,
        {"table": "hit", "mane": "miss", "gene": "hit"},
    )
    assert second["oe_source"]["region_id"].endswith("chr3:52453001-52454015")
    assert second["oe_source"]["transcript"] == "ENST00000123456"
    assert second["warnings"] == [
        "The published row is flagged is_high_coverage=false in the table."
    ]

    # The v2 record is gene-level and is bound to the gene's canonical transcript.
    v2 = out["source_v2"]["data"]
    assert v2["oe"] == 0.05490660136841332
    assert v2["oe_source"] == {
        "dataset": "gnomad_mcr",
        "version": "2.1.1",
        "metric": "regional_missense_oe",
        "region_id": "gnomad_v2_regional_missense_constraint:ENSG00000123456:chr3:52486123-52488031",
        "url": GENE_PAGE_R2,
        "transcript": "ENST00000123456",
        "assembly": "GRCh37",
        "chrom": "chr3",
        "start": 52486123,
        "end": 52488031,
        "region_count": 2,
    }
    assert v2["provenance"]["source"]["kind"] == "graphql"
    assert v2["provenance"]["cache"] == {
        "table": "not_used",
        "mane": "not_used",
        "gene": "miss",
    }
    assert v2["mapping"]["historical"] is None
    assert v2["mapping"]["current_model"] is None
    v2_checks = {item["name"] for item in v2["mapping"]["checks"]}
    assert {"rmc_transcript", "coding_position", "position_in_region"} <= v2_checks
    assert v2["mapping"]["status"] == "verified"

    # The assessor is given exactly what the source returned, and scores it.
    assessed = out["assessed_pp2"]
    assert (assessed["status"], assessed["criterion"], assessed["strength"]) == (
        "met",
        "PP2",
        "Moderate",
    ), assessed
    assert assessed["calibration"] == "2026_v3"
    fact_id = "gnomad_mcr:4.1.1:ENST00000123456:GRCh38:chr3:52451820-52453000"
    assert assessed["fact_id"] == fact_id
    record = assessed["evidence_record"]
    assert set(record) == set(_ev("PP2")) | {"source_facts"}
    assert record["evidence_ids"] == [fact_id, OBSERVATION]
    assert record["source_refs"][0] == NON_OUTLIER_URL
    assert record["source_refs"][1].startswith(NON_OUTLIER_URL)
    assert "1.0705e-08" in record["source_refs"][1], "the row's own statistic is cited"

    pm1 = out["assessed_pm1"]
    assert (pm1["status"], pm1["criterion"], pm1["strength"]) == (
        "met",
        "PM1",
        "Moderate",
    ), pm1
    assert pm1["calibration"] == "2024_pm1"
    assert "superseded_by_v3" in pm1["warnings"]
    assert pm1["evidence_record"]["evidence_ids"] == [
        "gnomad_mcr:2.1.1:ENST00000123456:GRCh37:chr3:52486123-52488031",
        OBSERVATION,
        "synthetic-hotspot",
    ]


@pytest.mark.parametrize("mode", ["direct", "compact"])
def test_release_and_assembly_are_bound_across_source_and_assessor(mode):
    """Neither tool lifts over, substitutes or scores across a release."""
    out = _receipts(mode)
    refused = out["source_mismatched_assembly"]
    assert (refused["status"], refused["reason"]) == (
        "error",
        "release_assembly_mismatch",
    ), refused
    assert (refused["expected"], refused["received"]) == ("GRCh38", "GRCh37")
    assert refused["data"] is None
    # Nothing was sent for it: the table and the gene document were each asked
    # for once, in the lookups above.
    log = _route_log(mode)
    assert all(entry["route"] is not None for entry in log)

    mismatch = out["assessed_release_mismatch"]
    assert (mismatch["status"], mismatch["reason"]) == (
        "needs_review",
        "source_release_mismatch",
    ), mismatch
    assert mismatch["evidence_record"] is None
    assert mismatch["fact_id"] is None
    assert (
        "(expected)" in mismatch["rationale"] and "(received" in mismatch["rationale"]
    )


# --------------------------------------------------------------------------- #
# Assessor -> calculator -> recalculation
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("mode", ["direct", "compact"])
def test_calculator_pauses_on_one_observation_under_two_codes(mode):
    out = _receipts(mode)
    pp2 = out["assessed_pp2"]["evidence_record"]
    fact_id = out["assessed_pp2"]["fact_id"]

    alone = out["calc_pp2"]
    assert alone["status"] == "success", alone
    assert (
        alone["data"]["classification_status"],
        alone["data"]["total_score"],
        alone["data"]["classification"],
    ) == ("computed", 2, "VUS"), alone
    assert "review_reasons" not in alone["data"]

    # PP2 from 4.1.1 and PM1 from 2.1.1 are two releases of one observation of
    # one transcript. Each is eligible on its own; together they are one fact.
    both = out["calc_one_observation"]
    assert both["status"] == "success", both
    data = both["data"]
    assert (data["classification_status"], data["classification"]) == (
        "needs_review",
        None,
    ), both
    assert "total_score" not in data, "no fabricated score on a pause"
    assert _reasons(both) == ["duplicate_scoring_facts"]
    (reason,) = data["review_reasons"]
    assert reason["detail"]["shared_evidence_ids"] == {OBSERVATION: ["PM1", "PP2"]}
    assert list(reason["detail"]["shared_fact_ids"].values()) == [["PM1", "PP2"]]
    assert fact_id not in reason["detail"]["shared_evidence_ids"]

    # A PM1 on a fact of its own is a second observation and scores.
    independent = out["calc_independent_pm1"]
    assert (
        independent["data"]["classification_status"],
        independent["data"]["total_score"],
        independent["data"]["classification"],
    ) == ("computed", 4, "VUS"), independent
    assert "review_reasons" not in independent["data"]
    assert pp2["criterion"] == "PP2"  # the same PP2 record in all three requests


@pytest.mark.parametrize("mode", ["direct", "compact"])
def test_recalculation_tells_a_retry_from_a_revision(mode):
    out = _receipts(mode)
    pp2 = out["assessed_pp2"]["evidence_record"]
    computed_two = {
        "classification_status": "computed",
        "classification": "VUS",
        "total_score": 2,
    }

    # The same record again is an exact retry: nothing changed, nothing moved.
    retry = out["recalc_retry"]
    assert retry["status"] == "success", retry
    data = retry["data"]
    assert (data["before"], data["after"], data["point_delta"]) == (
        computed_two,
        computed_two,
        0,
    ), retry
    (change,) = data["changes"]
    assert (change["criterion"], change["changed"]) == ("PP2", False)
    assert change["after_record"] == pp2, "the assessor's ids survive the round trip"
    assert change["before_contribution"] == change["after_contribution"]
    assert change["after_contribution"]["points"] == 2
    assert data["affected_contributions"] == []

    # New evidence is a revision: the calculator's own points move.
    revision = out["recalc_revision"]
    data = revision["data"]
    (change,) = data["changes"]
    assert (change["criterion"], change["changed"]) == ("PM1", True)
    assert change["before_record"]["status"] == "not_assessed"
    assert change["before_contribution"] is None
    assert change["after_contribution"]["points"] == 2
    assert (data["after"]["total_score"], data["point_delta"]) == (4, 2)
    assert data["affected_contributions"] == [], "PP2's own contribution is untouched"

    # A withheld outcome is reported as what it is, not as a score of zero.
    same = out["recalc_same_observation"]
    data = same["data"]
    assert (data["changes"][0]["criterion"], data["changes"][0]["changed"]) == (
        "PM1",
        True,
    )
    assert data["after"]["classification_status"] == "needs_review"
    assert data["after"]["total_score"] is None
    assert [item["reason"] for item in data["after"]["review_reasons"]] == [
        "duplicate_scoring_facts"
    ]
    assert data["point_delta"] is None
    assert data["before"] == computed_two

    # A criterion record is all a replacement can be.
    assert out["recalc_smuggled_blockers"]["status"] == "error", out[
        "recalc_smuggled_blockers"
    ]


# --------------------------------------------------------------------------- #
# Scene preflight -> calculator
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("mode", ["direct", "compact"])
def test_exact_scene_conflict_blocks_and_unverified_does_not(mode):
    out = _receipts(mode)

    established = out["scene_established"]
    assert (established["status"], established["rule"]) == ("consistent", None), (
        established
    )
    assert established["scene"] == {
        "gene": GENE,
        "mondo_id": ESTABLISHED,
        "inheritance_id": AD,
    }
    assert established["exact_scene_total"] == 2
    assert {item["source"] for item in established["exact_scene_records"]} == {
        "gencc",
        "clingen_gene_validity",
    }
    # The same disease under another gene is disclosed and decides nothing.
    assert (established["other_gene"]["total"], established["other_gene"]["genes"]) == (
        1,
        ["OTHERSYNTHGENE"],
    )
    assert established["sources"]["gencc"]["status"] == "ok"
    assert (
        established["sources"]["gencc"]["sha256"]
        == MANIFEST["files"][GENCC_ENTRY]["sha256"]
    )

    # An explicit Refuted verdict for the exact gene, disease and inheritance.
    refuted = out["scene_refuted"]
    assert (refuted["status"], refuted["rule"]) == ("conflict", "scene_refuted"), (
        refuted
    )
    assert _codes(refuted) == ["scene_refuted"]
    assert refuted["message"].startswith(
        "ACMG_check_gene_disease_scene [scene_refuted]: "
    ), refuted["message"]
    assert REFUTED in refuted["message"] and "Refuted" in refuted["message"]
    assert refuted["exact_scene_total"] == 2
    decisive = [
        record
        for record in refuted["exact_scene_records"]
        if record["stance"] == "refutes"
    ]
    assert len(decisive) == 2
    gencc = next(record for record in decisive if record["source"] == "gencc")
    assert gencc["citation"]["submission_id"] == "synthetic-0001"
    assert gencc["citation"]["public_report_url"] == "https://panelapp.example"
    clingen = next(
        record for record in decisive if record["source"] == "clingen_gene_validity"
    )
    assert clingen["citation"]["gcep"] == "Synthetic Gene Curation Expert Panel"
    assert clingen["citation"]["url"].endswith("/testgene")

    # Only that message becomes a blocking issue, and the calculator pauses on
    # it by name: the reviewer can trace the pause to its source and rule.
    blocked = out["calc_blocked_by_conflict"]
    assert blocked["status"] == "success", blocked
    data = blocked["data"]
    assert (data["classification_status"], data["classification"]) == (
        "needs_review",
        None,
    ), blocked
    assert "total_score" not in data
    assert data["review_reasons"] == [
        {"reason": "blocking_issues_present", "detail": [refuted["message"]]}
    ]

    # "No Known Disease Relationship" is an insufficiency. It leaves the scene
    # unverified, says so, and puts nothing in front of the calculator.
    no_relationship = out["scene_no_relationship"]
    assert (no_relationship["status"], no_relationship["rule"]) == ("unverified", None)
    # Nothing supports the pair, the relationship is stated as unestablished,
    # and the best classification on record establishes nothing.
    assert _codes(no_relationship) == [
        "no_known_disease_relationship",
        "inheritance_not_established",
        "inconclusive_validity_classification",
    ]
    assert "It is not a refutation" in no_relationship["reasons"][0]["message"]
    assert "not in conflict" in no_relationship["message"]
    # ... and the same PP2 record that scored alone still scores: nothing from
    # an unverified receipt reached blocking_issues.
    assert out["calc_pp2"]["data"]["classification_status"] == "computed"

    # The curated subtype rule: the exact MONDO disease is a real entry of the
    # bundled map and names another gene.
    subtype = out["scene_subtype_mismatch"]
    assert (subtype["status"], subtype["rule"]) == (
        "conflict",
        "curated_subtype_gene_mismatch",
    ), subtype
    assert subtype["curated_subtype"]["gene_symbol"] == CURATED_SUBTYPE_GENE
    assert subtype["curated_subtype"]["gene_matches_request"] is False
    assert subtype["exact_scene_total"] == 0
    assert CURATED_SUBTYPE_GENE in subtype["message"] and GENE in subtype["message"]


@pytest.mark.parametrize("mode", ["direct", "compact"])
def test_unknown_inheritance_applies_no_conflict_rule(mode):
    out = _receipts(mode)
    unknown = out["scene_unknown_inheritance"]
    # The same gene and disease that conflict under AD, asked with no
    # inheritance: the refuted records are still there, and still not a conflict.
    assert (unknown["status"], unknown["rule"]) == ("unverified", None), unknown
    assert unknown["scene"] == {
        "gene": GENE,
        "mondo_id": REFUTED,
        "inheritance_id": None,
    }
    assert _codes(unknown) == ["inheritance_unknown"]
    assert unknown["exact_scene_total"] == 2
    pending = {item["rule"]: item["message"] for item in unknown["pending_conflicts"]}
    assert set(pending) == {"scene_refuted"}
    assert pending["scene_refuted"].startswith("Not a conflict on this call")
    assert "not in conflict" in unknown["message"]
    # Nothing to carry into blocking_issues, so there is nothing to assert a
    # pause on: the receipt's own word is the contract.


@pytest.mark.parametrize("mode", ["direct", "compact"])
def test_provider_outage_leaves_the_scene_unverified(mode):
    out = _receipts(mode)
    outage = out["scene_provider_outage"]
    assert (outage["status"], outage["rule"]) == ("unverified", None), outage
    # GenCC was read and names the scene; ClinGen could not be.
    assert outage["sources"]["gencc"]["status"] == "ok"
    clingen = outage["sources"]["clingen_gene_validity"]
    assert clingen["status"] == "unavailable"
    assert "503" in clingen["error"]
    assert outage["exact_scene_total"] == 1
    assert outage["exact_scene_records"][0]["classification"] == "Strong"
    # A supporting record from one source does not establish a scene while a
    # configured source is unread; an unread source is not a conflict either.
    assert _codes(outage) == ["provider_unavailable"]
    assert "never yields a conflict" in outage["reasons"][0]["message"]
    assert "not in conflict" in outage["message"]


@pytest.mark.parametrize("mode", ["direct", "compact"])
def test_blank_http_200_leaves_otherwise_supported_scene_unverified(mode):
    blank = _receipts(mode)["scene_blank_provider"]
    assert (blank["status"], blank["rule"]) == ("unverified", None), blank
    assert blank["sources"]["gencc"]["status"] == "ok"
    clingen = blank["sources"]["clingen_gene_validity"]
    assert clingen["status"] == "unavailable"
    assert "positive curated-gene total" in clingen["error"]
    assert blank["exact_scene_total"] == 1
    assert blank["exact_scene_records"][0]["classification"] == "Strong"
    assert _codes(blank) == ["provider_unavailable"]


@pytest.mark.parametrize("mode", ["direct", "compact"])
def test_gnomad_variant_receipt_states_what_was_asked(mode):
    out = _receipts(mode)
    keys = {"variant_id", "dataset", "reference_genome", "dataset_release"}

    default = out["variant_default_dataset"]
    assert default["status"] == "success", default
    assert set(default["query"]) == keys
    # The dataset actually sent, including when it is this tool's own default.
    assert default["query"]["variant_id"] == P0_SYNTHETIC_VARIANT
    assert default["query"]["dataset"] == "gnomad_r3"
    assert default["query"]["reference_genome"] == "GRCh38"
    assert default["query"]["dataset_release"] is None
    assert default["data"]["variant"]["variant_id"] == P0_SYNTHETIC_VARIANT

    explicit = out["variant_explicit_r4"]["query"]
    assert (explicit["dataset"], explicit["reference_genome"]) == (
        "gnomad_r4",
        "GRCh38",
    )

    # A miss carries its frame: the same receipt shape says which assembly was
    # asked, so it cannot be read as absence from another one.
    missed = out["variant_missed_on_grch37"]
    assert (missed["status"], missed["error_code"]) == ("error", "not_found"), missed
    assert missed["data"] is None, "a miss is never a zero"
    assert set(missed["query"]) == keys
    assert missed["query"] == {
        "variant_id": P0_PUBLIC_MISS,
        "dataset": "gnomad_r2_1",
        "reference_genome": "GRCh37",
        "dataset_release": None,
    }


# --------------------------------------------------------------------------- #
# Across modes, and the offline guarantee
# --------------------------------------------------------------------------- #


def test_both_modes_deliver_the_same_receipts():
    """Compact execute_tool and a direct call are the same tool call."""
    assert _stable(_receipts("direct")) == _stable(_receipts("compact"))


def test_no_receipt_is_truncated_or_near_the_limit():
    sizes = {}
    for mode in ("direct", "compact"):
        out = _run(mode)
        assert out["truncated"] == [], out["truncated"]
        for key, receipt in _receipts(mode).items():
            assert not any("_truncated" in item for item in _walk(receipt)), key
            sizes[key] = len(json.dumps(receipt))
    assert sizes, "no receipt was collected"
    # The compact limit is 100,000 characters; the largest receipt here is the
    # calculator's 28-record answer, and every routine receipt is far below it.
    assert max(sizes.values()) < 25_000, sizes
    assert sizes["scene_refuted"] < 6_000, sizes


def test_replay_is_offline_and_every_provider_call_is_routed():
    hosts = {
        urlsplit(url).netloc
        for url in (
            GNOMAD,
            NON_OUTLIER_URL,
            ALL_URL,
            MANE_SUMMARY_URL,
            MANE_GTF_URL,
            GENCC_TSV_URL,
            CLINGEN_GENE_VALIDITY_URL,
        )
    }
    for mode in ("direct", "compact"):
        _run(mode)
        log = _route_log(mode)
        assert log, "the replay never reached a provider route"
        assert not [entry for entry in log if entry.get("event")], (
            "the socket guard fired: a provider call bypassed the transport"
        )
        unrouted = {entry["url"] for entry in log if entry["route"] is None}
        assert unrouted == set(), unrouted
        assert {urlsplit(entry["url"]).netloc for entry in log} <= hosts
        assert all(entry["url"].startswith("https://") for entry in log)
        hits = Counter(entry["route"] for entry in log)
        assert hits == Counter(
            {
                # Downloaded and verified once; revalidated, not re-downloaded.
                "mcr.table.non_outlier": 2,
                "mane.v0_95.summary": 1,
                "mane.v0_95.gtf": 1,
                "gnomad.mcr.gene.TESTGENE.GRCh38": 1,
                "gnomad.mcr.gene.TESTGENE.GRCh37": 1,
                "gencc.export.synthetic": 1,
                "clingen.gene_validity.synthetic": 3,
                "gnomad.variant.synthetic-an": 2,
                "gnomad.variant.not-found": 1,
            }
        ), hits

        table = [entry for entry in log if entry["route"] == "mcr.table.non_outlier"]
        (download, revalidation) = table
        assert (download["status"], download["if_none_match"]) == (200, None)
        assert revalidation["status"] == 304
        md5, _ = _table_digest("gnomad_v4.1.1_non_outlier_mcrs.tsv")
        assert revalidation["if_none_match"] == f'"{md5}"'

        # The copy the source tool keeps of a verified table stays in the
        # replay's state directory and is the table it verified, named with the
        # generation and checksum it verified.
        kept = sorted((_STATES[mode] / "mcr").rglob("*.tsv"))
        md5, _ = _table_digest("gnomad_v4.1.1_non_outlier_mcrs.tsv")
        assert [path.name for path in kept] == [
            "gnomad_v4.1.1_non_outlier_mcrs."
            + MANIFEST["files"][NON_OUTLIER_ENTRY]["generation"]
            + "."
            + md5
            + ".tsv"
        ], kept
        assert kept[0].read_bytes() == (ROOT / NON_OUTLIER_ENTRY).read_bytes()
