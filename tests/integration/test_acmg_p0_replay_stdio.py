"""End-to-end ACMG/AMP P0 replay over the installed stdio MCP server (offline).

Integrated revision (ClinVar + CSpec + gnomAD P0 series on the accepted
consolidation). One real stdio session with the installed
``tooluniverse-smcp-stdio`` entry script (``--compact-mode``, the project's
prescribed MCP integration) walks the whole classification workflow from a
normalized variant identity through:

* scoped ClinGen CSpec discovery with version-bound material receipts
  (``ClinGen_resolve_cspec`` / ``ClinGen_search_cspec``): a verified GN015
  exclusion for nuclear genes, an in-scope mtDNA candidate that pauses when no
  combination method can be derived, a wrong disease or mode for a gene that
  has a specification, a non-CSpec gene whose complete scene gets the generic
  receipt, and the GN003 decision-tree attachment verified by its raw bytes;
* a mixed six-submission ClinVar record with its snapshot provenance
  (``ClinVar_get_submitted_records``);
* gnomAD dataset identity, per-callset allele number, bounded 429 retries,
  a lookup miss and the all-sites allele-number tool
  (``gnomad_get_variant_populations``, ``gnomad_get_site_allele_number``);
* the 28-record handoff to ``ACMG_calculate_classification`` with the
  official combination table, the numeric fallback it must NOT be replaced
  by, and every review path for missing, mismatched or unknown material.

No network is involved. A short bootstrap installs
``acmg_p0_replay.offline_transport`` in the server subprocess before the
installed entry script runs: every provider call is answered from
revision-bound fixtures, unrouted URLs raise as a dead network would, a socket
guard plus a route log prove zero connection attempts, and streaming
consumers receive the fixture bytes. Live provider checks are recorded
separately and are not asserted here.

What is a fixture and what is evidence: the CSpec index records, detail JSON,
official pages, assertion methods and the PVS1 decision-tree attachment are
REAL public rule material bound by SHA-256 in ``manifest.json``. The variant,
the gnomAD answers and the PubMed titles for synthetic PMIDs are SYNTHETIC and
assert contract behaviour only; the six-submission ClinVar record is the
ClinVar owner's synthetic behaviour fixture. Nothing here is a patient variant
and nothing here is a diagnosis. PTEN/GN003 appears in this acceptance
material only; it is not a skill or runtime default
(``tests/unit/test_acmg_runtime_skill.py`` guards the skill).
"""

import asyncio
import hashlib
import json
import os
import sys
import tempfile
import textwrap
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from acmg_p0_replay.offline_transport import (
    CLINVAR_SIX_VCV,
    CSPEC,
    CSPEC_API,
    GN015_PAGE_SHA256,
    GNOMAD as GNOMAD_API,
    INDEX_FETCHED_AT,
    INDEX_SHA256,
    NCBI,
    PUBLIC_VARIANT_AN,
    PUBLIC_VARIANT_MISSED,
    PVS1_PDF_BYTES,
    PVS1_PDF_SHA256,
    SYNTHETIC_VARIANT,
    SYNTHETIC_VARIANT_429,
    SYNTHETIC_VARIANT_429_RETRY_AFTER,
    SYNTHETIC_VARIANT_429_THEN_OK,
    SYNTHETIC_VARIANT_EMPTY,
)

pytestmark = [pytest.mark.integration, pytest.mark.mcp, pytest.mark.timeout(900)]

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "integration" / "fixtures" / "acmg_p0_replay"
TRACKED_CSPEC = ROOT / "tests" / "fixtures" / "cspec"
TRACKED_CLINVAR = ROOT / "tests" / "fixtures" / "clinvar"
ALL_SITES = ROOT / "tests" / "fixtures" / "gnomad" / "all_sites_v4_1"
TESTS_INTEGRATION = ROOT / "tests" / "integration"
SERVER = Path(sys.prefix) / "bin" / "tooluniverse-smcp-stdio"
MANIFEST = json.loads((FIXTURES / "manifest.json").read_text(encoding="utf-8"))

RESOLVER = "ClinGen_resolve_cspec"
SEARCH = "ClinGen_search_cspec"
CLINVAR = "ClinVar_get_submitted_records"
GNOMAD = "gnomad_get_variant_populations"
GNOMAD_AN = "gnomad_get_site_allele_number"
CALCULATOR = "ACMG_calculate_classification"
REPLAY_TOOLS = (RESOLVER, SEARCH, CLINVAR, GNOMAD, GNOMAD_AN, CALCULATOR)
_COMPACT_TOOLS = {
    "find_tools",
    "list_tools",
    "grep_tools",
    "get_tool_info",
    "execute_tool",
}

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

# Synthetic normalized identity for the PTEN scene. The transcript change is
# deliberately unassigned: the original report's HGVS cannot be linked from
# public material, and its c.332G>A is only a PS1 comparison anchor, never the
# target. Only the genomic identity (gnomAD id + assembly) is normalized here.
PTEN_PANEL = (
    "PTEN Variant Curation Expert Panel"  # index affiliation.label (2026-12-01)
)
MYOC_PANEL = (
    "Glaucoma Variant Curation Expert Panel"  # index affiliation.label (2026-12-01)
)
PTEN_SCENE = {"gene": "PTEN", "mondo_id": "MONDO:0017623", "inheritance_id": "AD"}
TSC2_SCENE = {
    "gene": "TSC2",
    "mondo_id": "MONDO:0001734",
    "inheritance_id": "AD",
}  # tuberous sclerosis (OLS 2026-12-01)
MYOC_SCENE = {"gene": "MYOC", "mondo_id": "MONDO:0005338", "inheritance_id": "AD"}
PTEN_CONTEXT = {
    "variant": "SYNTHETIC-REPLAY PTEN NM_000314.8:c.[synthetic]; GRCh38 "
    + SYNTHETIC_VARIANT,
    "gene": "PTEN",
    "disease": "MONDO:0017623",
    "inheritance_mode": "Autosomal dominant inheritance",
    "genomic_id": SYNTHETIC_VARIANT,
    "reference_genome": "GRCh38",
}
TSC2_CONTEXT = {
    "variant": "SYNTHETIC-REPLAY TSC2 NM_000548.5:c.[synthetic]",
    "gene": "TSC2",
    "disease": "MONDO:0001734",
    "inheritance_mode": "Autosomal dominant inheritance",
    "genomic_id": SYNTHETIC_VARIANT,
    "reference_genome": "GRCh38",
}
MYOC_CONTEXT = {
    "variant": "SYNTHETIC-REPLAY MYOC NM_000261.4:c.[synthetic]",
    "gene": "MYOC",
    "disease": "MONDO:0005338",
    "inheritance_mode": "Autosomal dominant inheritance",
}
GN015_EXCLUSION = {
    "specification_id": "GN015",
    "version": "1.0",
    "rule_set_id": "135641398",
    "scope": "mitochondrial_reference_genome_genes",
    "scope_statement": "Rules for Mitochondrial Genes",
    "reason": "gene_not_in_rule_set_scope",
}
GN015_VERIFICATION = {
    "basis": "official_rule_set_title",
    "status": "verified",
    "page_url": f"{CSPEC}/cspec/ui/svi/doc/GN015?version=1.0",
    "displayed_version": "1.0",
    "page_sha256": GN015_PAGE_SHA256,
    "rule_set_id": "135641398",
    "error": None,
}
GN003_PAGE = f"{CSPEC}/cspec/ui/svi/doc/GN003?version=3.2"
GN003_PDF_URL = f"{CSPEC}/cspec/File/id/def954a2-8224-4670-a67a-270b191af1d5/data"
# Image files the GN003 and GN019 pages reference. They are deliberately not
# fixture routes: the resolver must disclose them as unavailable, never block.
GN003_IMAGE_URLS = {
    f"{CSPEC}/cspec/File/id/{uuid}/data"
    for uuid in (
        "3c668c70-71e8-45c9-b1c2-b2befe41d177",
        "07f6e43c-7a6a-4a97-a21e-95d3afdfb087",
        "dcdbc030-0fe8-4e8d-a4db-2046800850ca",
        "3deedec8-cd5d-46b1-85f2-1d648bcafd8a",
    )
}
GN019_IMAGE_URLS = {f"{CSPEC}/cspec/File/id/8aaae29c-1f5b-4e3b-b116-877e7818b93f/data"}
GN014_PAGE_URL = f"{CSPEC}/cspec/ui/svi/doc/GN014?version=1.0"

BOOTSTRAP = textwrap.dedent(
    """
    import runpy, sys
    state_dir, fixtures_dir, tracked_cspec, tracked_clinvar, all_sites, server = sys.argv[1:7]
    sys.path.insert(0, sys.argv[7])
    from acmg_p0_replay.offline_transport import install
    install(state_dir, fixtures_dir, tracked_cspec, tracked_clinvar, all_sites)
    sys.argv = [server] + sys.argv[8:]
    runpy.run_path(server, run_name="__main__")
    """
)


def _server_parameters(state_dir, *server_args):
    return {
        "command": sys.executable,
        "args": [
            "-c",
            BOOTSTRAP,
            str(state_dir),
            str(FIXTURES),
            str(TRACKED_CSPEC),
            str(TRACKED_CLINVAR),
            str(ALL_SITES),
            str(SERVER),
            str(TESTS_INTEGRATION),
            *server_args,
        ],
        "env": {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONUNBUFFERED": "1",
            "TOOLUNIVERSE_LIGHT_IMPORT": "1",
        },
    }


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _legacy_snapshot(state_dir, resolution_id):
    """Write an old-style copy of a frozen snapshot (no attachment verification).

    Snapshots frozen before the P0 attachment verification exist in users'
    caches; the calculator must refuse to execute them and ask for
    re-resolution instead of silently skipping the documents they reference.
    """
    path = Path(state_dir) / "cspec" / f"{resolution_id}.json"
    snapshot = json.loads(path.read_text(encoding="utf-8"))
    material = snapshot["public_material"]
    material.pop("attachments", None)
    material.pop("attachment_material", None)
    digest = hashlib.sha256(_canonical(material).encode("utf-8")).hexdigest()
    legacy_id = f"cspec_{digest}"
    snapshot["public_material"] = material
    snapshot["resolution_id"] = legacy_id
    snapshot["material_sha256"] = digest
    snapshot["response"]["resolution_id"] = legacy_id
    snapshot["response"]["material_sha256"] = digest
    (path.parent / f"{legacy_id}.json").write_text(
        _canonical(snapshot) + "\n", encoding="utf-8"
    )
    return legacy_id


def _ev(
    criterion,
    status="not_assessed",
    strength=None,
    rationale="",
    source_refs=None,
    rule_refs=None,
    evidence_ids=None,
    **extra,
):
    record = {
        "criterion": criterion,
        "status": status,
        "strength": strength,
        "rationale": rationale,
        "source_refs": source_refs or [],
        "rule_refs": rule_refs or [],
        "evidence_ids": evidence_ids or [],
    }
    from helpers.acmg_sources import source_record

    record.update(extra)
    return source_record(record)


def _met(criterion, strength, fact, **extra):
    return _ev(
        criterion,
        "met",
        strength=strength,
        rationale=f"Synthetic replay: {criterion} {strength} (fixture assertion, not evidence)",
        source_refs=["synthetic fixture source"],
        rule_refs=["synthetic fixture rule"],
        evidence_ids=[fact],
        **extra,
    )


def _evidence(*records):
    by_criterion = {record["criterion"]: record for record in records}
    return [by_criterion.get(code, _ev(code)) for code in CRITERIA]


def _arguments(context, rule_context, evidence, blocking_issues=None, mode="summary"):
    spec = rule_context.get("specification")
    if spec:
        fixture_sets = {"GN003": "135640513", "GN019": "635003681"}
        prefix = f"{spec['source_url']}#ruleSet-{fixture_sets[spec['id']]}-"
        evidence = [
            dict(row, rule_refs=[prefix + row["criterion"]])
            if row["status"] == "met" else row
            for row in evidence
        ]
    return {
        "variant_context": dict(context),
        "rule_context": dict(rule_context, response_mode=mode),
        "evidence": evidence,
        "blocking_issues": list(blocking_issues or []),
    }


def _generic_rule_context(**extra):
    context = {
        "cspec_lookup_status": "no_released_spec",
        "combination_method": "tavtigian2020",
        "specification": None,
        "applicable_rules_complete": True,
    }
    context.update(extra)
    return context


def _cspec_rule_context(receipt, vcep, **extra):
    """Translate a `resolved` resolver receipt into calculator input (skill step 2)."""
    data = receipt["data"]
    context = {
        "cspec_lookup_status": "released_spec_found",
        "specification": {
            "id": data["spec_id"],
            "version": data["version"],
            "source_url": data["sources"]["official_page"],
            "vcep": vcep,
        },
        "applicable_rules_complete": True,
        "combination_method": data["combination_method"],
        "resolution_id": data["resolution_id"],
    }
    context.update(extra)
    return context


def _without(mapping, key):
    return {name: value for name, value in mapping.items() if name != key}


def _reasons(receipt):
    return [item["reason"] for item in receipt["data"].get("review_reasons", [])]


def _parse(call):
    try:
        return json.loads(call.content[0].text)
    except (ValueError, AttributeError, IndexError):
        return {"isError": True, "raw": str(call)}


_TRUNCATED = []


def _untruncate(receipt):
    """Follow the compact-mode truncation handle and keep the disclosure.

    A tool answer above the server's 100,000-character limit is delivered as a
    preview plus `_full_result_file`. At the integrated revision no replay
    receipt is truncated (the resolver now projects unresolved candidates
    compactly); this stays as the safety net that would surface it.
    """
    if not receipt.get("_truncated"):
        return receipt
    _TRUNCATED.append(
        {
            "total_chars": receipt["_total_chars"],
            "note": receipt["_note"],
            "file": receipt["_full_result_file"],
        }
    )
    path = Path(receipt["_full_result_file"])
    assert path.is_file(), receipt["_full_result_note"]
    full = json.loads(path.read_text(encoding="utf-8"))
    path.unlink()
    return full


def _drive(server_args, script, state_dir):
    """Run one offline stdio session; returns what `script` collected."""

    async def session():
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        params = StdioServerParameters(**_server_parameters(state_dir, *server_args))
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as client:
                await client.initialize()

                async def call(name, arguments):
                    return _untruncate(_parse(await client.call_tool(name, arguments)))

                async def execute(tool_name, arguments):
                    return _untruncate(
                        _parse(
                            await client.call_tool(
                                "execute_tool",
                                {"tool_name": tool_name, "arguments": arguments},
                            )
                        )
                    )

                listed = await client.list_tools()
                result = await script(client, call, execute, listed)
                result["truncated"] = list(_TRUNCATED)
                return result

    return asyncio.run(session())


async def _replay_script(client, call, execute, listed):
    """The replay itself: every step goes through the real MCP tool-call path."""
    out = {"listed": sorted(tool.name for tool in listed.tools)}

    # ---- 0. Catalog contracts through get_tool_info -----------------------
    out["info"] = {
        name: _parse(await client.call_tool("get_tool_info", {"tool_names": name}))
        for name in REPLAY_TOOLS
    }

    # ---- 1. Scoped CSpec discovery and material receipts ------------------
    out["resolve"] = {}
    for key, arguments in (
        ("PTEN", PTEN_SCENE),
        ("PTEN_repeat", PTEN_SCENE),
        ("MTND1", {"gene": "MT-ND1"}),
        (
            "MTND1_scene",
            {"gene": "MT-ND1", "mondo_id": "MONDO:0001734", "inheritance_id": "AD"},
        ),
        ("POLG", {"gene": "POLG"}),
        (
            "POLG_scene",
            {"gene": "POLG", "mondo_id": "MONDO:0044970", "inheritance_id": "AD"},
        ),
        ("TSC2", TSC2_SCENE),
        ("MYOC", MYOC_SCENE),
        (
            "PTEN_other_disease",
            {"gene": "PTEN", "mondo_id": "MONDO:0000001", "inheritance_id": "AD"},
        ),
        (
            "PTEN_other_mode",
            {"gene": "PTEN", "mondo_id": "MONDO:0017623", "inheritance_id": "AR"},
        ),
    ):
        out["resolve"][key] = await execute(RESOLVER, arguments)
    out["search"] = {
        gene: await execute(SEARCH, {"gene": gene})
        for gene in ("PTEN", "POLG", "MT-ND1", "TSC2")
    }

    pten = out["resolve"]["PTEN"]
    tsc2 = out["resolve"]["TSC2"]
    myoc = out["resolve"]["MYOC"]
    pten_rule = _cspec_rule_context(pten, PTEN_PANEL)
    tsc2_rule = _generic_rule_context(resolution_id=tsc2["data"]["resolution_id"])
    legacy_id = _legacy_snapshot(_STATE, pten["data"]["resolution_id"])

    # ---- 2. gnomAD: dataset identity, per-callset AN, retries, misses -----
    gnomad_arguments = {"dataset": "gnomad_r4", "include_frequency_evidence": True}
    out["gnomad"] = {
        key: await execute(GNOMAD, dict(gnomad_arguments, variant_id=variant))
        for key, variant in (
            ("an", SYNTHETIC_VARIANT),
            ("rate_limited", SYNTHETIC_VARIANT_429),
            ("rate_limited_retry_after", SYNTHETIC_VARIANT_429_RETRY_AFTER),
            ("rate_limited_then_success", SYNTHETIC_VARIANT_429_THEN_OK),
            ("empty", SYNTHETIC_VARIANT_EMPTY),
            ("not_found", PUBLIC_VARIANT_MISSED),
        )
    }
    out["gnomad"]["other_dataset"] = await execute(
        GNOMAD,
        {
            "variant_id": SYNTHETIC_VARIANT,
            "dataset": "gnomad_r2_1",
            "include_frequency_evidence": True,
        },
    )
    observations = {
        item["callset"]: item
        for item in out["gnomad"]["an"]["data"]["frequency_evidence"]
    }
    joint = observations["joint"]["observation_id"]
    out["site_an"] = {
        key: await execute(GNOMAD_AN, arguments)
        for key, arguments in (
            ("public_locus", {"variant_id": PUBLIC_VARIANT_AN}),
            ("zero_denominator", {"chrom": "chr1", "pos": 11719}),
            ("no_row", {"chrom": "1", "pos": 12345}),
            ("indel", {"variant_id": "1-55051215-G-GA"}),
            ("rate_limited", {"variant_id": SYNTHETIC_VARIANT_429}),
        )
    }
    an_receipts = [
        item["observation_id"]
        for item in out["site_an"]["public_locus"]["data"]["observations"]
    ]

    # ---- 3. ClinVar mixed six submissions (versioned VCV) -----------------
    out["clinvar"] = {
        "versioned": await execute(CLINVAR, {"variant_id": f"{CLINVAR_SIX_VCV}.7"}),
        "wrong_version": await execute(CLINVAR, {"variant_id": f"{CLINVAR_SIX_VCV}.8"}),
    }

    # ---- 4. Calculator handoffs -------------------------------------------
    out["calc"] = {}
    two_strong = _evidence(
        _met("PS1", "Strong", "ps1-fixture"), _met("PS3", "Strong", "ps3-fixture")
    )
    vs_plus_moderate = _evidence(
        _met("PVS1", "VeryStrong", "pvs1-fixture"),
        _met("PM1", "Moderate", "pm1-fixture"),
    )
    ps4_pp4 = _evidence(
        _met("PS4", "Strong", "ps4-fixture"), _met("PP4", "Supporting", "pp4-fixture")
    )
    generic_tsc2 = _evidence(
        _met(
            "PM2",
            "Supporting",
            "tsc2-gnomad-fixture",
            frequency_observation_ids=[joint],
        ),
        _met("PP3", "Moderate", "tsc2-pp3-fixture"),
        dict(_met("PP4", "Moderate", "tsc2-pp4-fixture"), svi_points=2.99),
    )
    calc = out["calc"]
    calc["official_two_strong"] = await execute(
        CALCULATOR, _arguments(PTEN_CONTEXT, pten_rule, two_strong)
    )
    calc["numeric_two_strong"] = await execute(
        CALCULATOR, _arguments(TSC2_CONTEXT, tsc2_rule, two_strong)
    )
    calc["official_vs_plus_moderate"] = await execute(
        CALCULATOR, _arguments(PTEN_CONTEXT, pten_rule, vs_plus_moderate)
    )
    calc["numeric_vs_plus_moderate"] = await execute(
        CALCULATOR, _arguments(TSC2_CONTEXT, tsc2_rule, vs_plus_moderate)
    )
    calc["official_full"] = await execute(
        CALCULATOR, _arguments(PTEN_CONTEXT, pten_rule, two_strong, mode="full")
    )
    calc["official_ps4_pp4_exclusion"] = await execute(
        CALCULATOR, _arguments(PTEN_CONTEXT, pten_rule, ps4_pp4)
    )
    calc["official_pm2_with_observation"] = await execute(
        CALCULATOR,
        _arguments(
            PTEN_CONTEXT,
            pten_rule,
            _evidence(
                _met("PM2", "Supporting", "f", frequency_observation_ids=[joint])
            ),
        ),
    )
    calc["official_pm2_with_site_an_receipt"] = await execute(
        CALCULATOR,
        _arguments(
            PTEN_CONTEXT,
            pten_rule,
            _evidence(
                _met(
                    "PM2", "Supporting", "f", frequency_observation_ids=an_receipts[:1]
                )
            ),
        ),
    )
    calc["legacy_snapshot"] = await execute(
        CALCULATOR,
        _arguments(PTEN_CONTEXT, dict(pten_rule, resolution_id=legacy_id), two_strong),
    )
    calc["self_declared_tavtigian_on_cspec_scene"] = await execute(
        CALCULATOR,
        _arguments(
            PTEN_CONTEXT,
            dict(pten_rule, combination_method="tavtigian2020"),
            two_strong,
        ),
    )
    calc["generic_with_cspec_receipt"] = await execute(
        CALCULATOR,
        _arguments(
            PTEN_CONTEXT,
            _generic_rule_context(resolution_id=pten["data"]["resolution_id"]),
            two_strong,
        ),
    )
    calc["specification_version_mismatch"] = await execute(
        CALCULATOR,
        _arguments(
            PTEN_CONTEXT,
            dict(
                pten_rule,
                specification=dict(pten_rule["specification"], version="3.2.0"),
            ),
            two_strong,
        ),
    )
    calc["scene_binding_mismatch"] = await execute(
        CALCULATOR, _arguments(TSC2_CONTEXT, pten_rule, two_strong)
    )
    calc["released_without_resolution"] = await execute(
        CALCULATOR,
        _arguments(PTEN_CONTEXT, _without(pten_rule, "resolution_id"), two_strong),
    )
    calc["incomplete_material"] = await execute(
        CALCULATOR,
        _arguments(
            PTEN_CONTEXT, dict(pten_rule, applicable_rules_complete=False), two_strong
        ),
    )
    calc["unknown_resolution"] = await execute(
        CALCULATOR,
        _arguments(
            PTEN_CONTEXT, dict(pten_rule, resolution_id="cspec_" + "0" * 64), two_strong
        ),
    )
    calc["unresolved_scope"] = await execute(
        CALCULATOR,
        _arguments(
            PTEN_CONTEXT,
            _generic_rule_context(cspec_lookup_status="unresolved"),
            two_strong,
        ),
    )
    calc["generic_tsc2_with_receipt"] = await execute(
        CALCULATOR, _arguments(TSC2_CONTEXT, tsc2_rule, generic_tsc2)
    )
    calc["generic_tsc2_full"] = await execute(
        CALCULATOR, _arguments(TSC2_CONTEXT, tsc2_rule, generic_tsc2, mode="full")
    )
    calc["generic_without_receipt"] = await execute(
        CALCULATOR,
        _arguments(
            TSC2_CONTEXT,
            _generic_rule_context(),
            _evidence(_met("PM2", "Supporting", "x")),
        ),
    )
    calc["generic_pm2_with_site_an_receipt"] = await execute(
        CALCULATOR,
        _arguments(
            TSC2_CONTEXT,
            tsc2_rule,
            _evidence(
                _met(
                    "PM2", "Supporting", "f", frequency_observation_ids=an_receipts[:1]
                )
            ),
        ),
    )
    calc["generic_pm2_with_unknown_observation"] = await execute(
        CALCULATOR,
        _arguments(
            TSC2_CONTEXT,
            tsc2_rule,
            _evidence(
                _met(
                    "PM2",
                    "Supporting",
                    "f",
                    frequency_observation_ids=["gnomad_" + "f" * 64],
                )
            ),
        ),
    )
    calc["unknown_evidence_blocking_issue"] = await execute(
        CALCULATOR,
        _arguments(
            TSC2_CONTEXT,
            tsc2_rule,
            _evidence(
                _met("PP3", "Moderate", "tsc2-pp3-fixture"),
                _ev(
                    "PM2",
                    "needs_review",
                    rationale="gnomAD returned HTTP 429; no observation",
                ),
            ),
            blocking_issues=[
                "PM2: gnomAD frequency unavailable (HTTP 429, retries exhausted)"
            ],
        ),
    )
    calc["myoc_gn019_point_method"] = await execute(
        CALCULATOR,
        _arguments(
            MYOC_CONTEXT,
            _cspec_rule_context(myoc, MYOC_PANEL),
            _evidence(
                _met("PS1", "Strong", "myoc-ps1-fixture"),
                _met("PS3", "Strong", "myoc-ps3-fixture"),
            ),
        ),
    )
    return out


_STATE = None
_REPLAY = None


def _replay():
    """One server for every test below; a stdio start costs several seconds."""
    global _REPLAY, _STATE
    if _REPLAY is None:
        _STATE = Path(tempfile.mkdtemp(prefix="acmg-p0-replay-"))
        _REPLAY = _drive(["--compact-mode"], _replay_script, _STATE)
    return _REPLAY


def _route_log():
    lines = (_STATE / "route_log.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


async def _direct_script(client, call, execute, listed):
    """Direct (non-compact) mode: the replay tools are registered by name."""
    schemas = {
        tool.name: getattr(tool, "inputSchema", None) or tool.input_schema
        for tool in listed.tools
    }
    pten = await call(RESOLVER, PTEN_SCENE)
    two_strong = _evidence(
        _met("PS1", "Strong", "ps1-fixture"), _met("PS3", "Strong", "ps3-fixture")
    )
    receipt = await call(
        CALCULATOR,
        _arguments(PTEN_CONTEXT, _cspec_rule_context(pten, PTEN_PANEL), two_strong),
    )
    site = await call(GNOMAD_AN, {"variant_id": PUBLIC_VARIANT_AN})
    return {
        "names": sorted(schemas),
        "schemas": schemas,
        "resolve": pten,
        "calc": receipt,
        "site_an": site,
    }


_DIRECT = None


def _direct():
    global _DIRECT
    if _DIRECT is None:
        state = Path(tempfile.mkdtemp(prefix="acmg-p0-replay-direct-"))
        _DIRECT = _drive(["--include-tools", *REPLAY_TOOLS], _direct_script, state)
    return _DIRECT


# --------------------------------------------------------------------------- #
# Environment and revision binding
# --------------------------------------------------------------------------- #


def test_server_entry_comes_from_this_environment():
    assert SERVER.exists(), (
        f"tooluniverse-smcp-stdio entry point is missing from the current test "
        f"environment ({SERVER}); run tests with the worktree venv"
    )


def test_fixture_manifest_is_revision_bound():
    """Every replay fixture matches its recorded SHA-256 (revision binding)."""
    for relative, entry in MANIFEST["files"].items():
        path = ROOT / relative
        assert path.is_file(), relative
        assert hashlib.sha256(path.read_bytes()).hexdigest() == entry["sha256"], (
            relative
        )
        assert path.stat().st_size == entry["size"], relative
        assert entry["kind"] in {"evidence", "fixture"}, relative
    assert MANIFEST["cspec_index_source"]["fetched_at"] == INDEX_FETCHED_AT
    assert MANIFEST["cspec_index_source"]["sha256"] == INDEX_SHA256
    trim = json.loads(
        (FIXTURES / "cspec" / "index-trim-20261201.json").read_text(encoding="utf-8")
    )
    ids = [record["@id"].rsplit("/", 1)[-1] for record in trim["data"]]
    assert ids == ["GN003", "GN014", "GN015", "GN019"]
    provider_owned = {
        "tests/fixtures/cspec/GN015-1.0.html",
        "tests/fixtures/cspec/PVS1_DecisionTree_PTEN.pdf",
        "tests/fixtures/clinvar/synthetic_vcv_six_mixed_submissions.xml",
    }
    assert provider_owned <= set(MANIFEST["files"])
    # The all-sites fixture binds its own bytes: its manifest, each prepared
    # index header, this manifest and the bytes on disk must name ONE digest
    # per callset. Before 0d6f6a77 the fixture manifest recorded a digest of
    # the .tsv.bgz read twice while this manifest recorded the physical one,
    # and nothing compared the two.
    all_sites = json.loads((ALL_SITES / "manifest.json").read_text(encoding="utf-8"))
    prefix = "tests/fixtures/gnomad/all_sites_v4_1/"
    for callset, entry in all_sites["callsets"].items():
        data_entry = MANIFEST["files"][prefix + entry["file"]]
        index_path = ALL_SITES / entry["index"]
        assert prefix + entry["index"] in MANIFEST["files"], callset
        header = dict(
            line[2:].split("\t", 1)
            for line in index_path.read_text(encoding="utf-8").splitlines()
            if line.startswith("# ") and "\t" in line
        )
        physical = hashlib.sha256((ALL_SITES / entry["file"]).read_bytes()).hexdigest()
        assert header["callset"] == callset
        assert (
            entry["sha256"] == data_entry["sha256"] == header["data_sha256"] == physical
        ), callset
        assert entry["size_bytes"] == data_entry["size"] == int(header["data_size"]), (
            callset
        )


def test_compact_mode_exposes_the_replay_tools_through_get_tool_info():
    replay = _replay()
    assert set(replay["listed"]) == _COMPACT_TOOLS
    for name, info in replay["info"].items():
        assert info.get("name") == name, (name, info)
        assert info.get("description"), name
        schema = info["parameter"]
        assert schema["type"] == "object", name
    # Only the calculator closes its parameter object; the five provider
    # entries do not declare `additionalProperties` either way -- recorded,
    # not changed (their catalogs are provider-owned).
    assert replay["info"][CALCULATOR]["parameter"]["additionalProperties"] is False
    for name in (RESOLVER, SEARCH, CLINVAR, GNOMAD, GNOMAD_AN):
        assert replay["info"][name]["parameter"].get("additionalProperties") is None, (
            name
        )
    assert set(replay["info"][RESOLVER]["parameter"]["required"]) == {"gene"}
    assert set(replay["info"][CALCULATOR]["parameter"]["required"]) == {
        "variant_context",
        "rule_context",
        "evidence",
        "blocking_issues",
    }
    an_schema = replay["info"][GNOMAD_AN]["parameter"]["properties"]
    assert an_schema["release"]["enum"] == ["4.1"]
    assert an_schema["dataset"]["enum"] == ["gnomad_r4"]
    assert an_schema["reference_genome"]["enum"] == ["GRCh38"]
    assert (
        "TOOLUNIVERSE_GNOMAD_ALL_SITES_DIR" in replay["info"][GNOMAD_AN]["description"]
    )


def test_replay_is_offline_and_every_provider_call_is_routed_or_disclosed():
    _replay()
    log = _route_log()
    assert log, "the replay never reached a provider route"
    hosts = {urlsplit(entry["url"]).netloc for entry in log}
    assert hosts <= {urlsplit(u).netloc for u in (CSPEC, NCBI, GNOMAD_API)}, hosts
    assert all(entry["url"].startswith("https://") for entry in log)
    unrouted = {entry["url"] for entry in log if entry["route"] is None}
    # Exactly the two kinds of URL this fixture set withholds on purpose: the
    # page images (disclosed as `unavailable` attachments, never blocking) and
    # POLG's own GN014 page (disclosed as a transport failure, never generic).
    assert unrouted == GN003_IMAGE_URLS | GN019_IMAGE_URLS | {GN014_PAGE_URL}, unrouted
    hits = Counter(entry["route"] for entry in log)
    # 10 resolves + 4 searches read the index; each nuclear/in-scope scene
    # re-reads the version-bound GN015 page to decide its scope.
    assert hits["cspec.index"] == 14
    assert hits["cspec.page.GN015@1.0"] == 10
    assert hits["cspec.page.GN003@3.2"] == 2  # PTEN and its repeat
    assert (
        hits["cspec.attachment.GN003.PVS1_DecisionTree"] == 2
    )  # byte-correct PDF, twice
    assert hits["cspec.page.GN019@2.1"] == 1
    assert hits["cspec.assertion.GN015"] == 1  # the mtDNA scene with a complete scene
    assert hits["gnomad.control.GRCh38"] == 1
    assert hits["gnomad.control.GRCh37"] == 1
    assert hits["gnomad.variant.429"] == 5 + 3  # populations + site-AN lookup
    assert hits["gnomad.variant.429-retry-after"] == 5
    assert hits["gnomad.variant.429-then-success"] == 2  # 429, then 200
    assert hits["gnomad.variant.synthetic-an"] == 2
    assert hits["gnomad.variant.empty"] == 1
    assert hits["gnomad.variant.not-found"] == 2  # public miss + the indel probe
    assert hits["clinvar.vcv.synthetic-six"] == 2
    assert hits["clinvar.pubmed_esummary.mixed"] == 1


def test_resolver_receipts_fit_the_size_limit_but_search_still_truncates():
    """Unresolved RESOLVER receipts are projected compactly at this revision.

    Before the CSpec series the POLG resolve receipt embedded the whole GN014
    detail (198 K chars) and arrived as a truncated preview; it now fits. The
    public ``ClinGen_search_cspec`` output is unchanged and still embeds the
    whole detail, so for a large specification it still exceeds the compact
    limit and arrives as a preview plus ``_full_result_file`` -- a remaining,
    user-facing gap recorded in the integrated checkpoint.
    """
    replay = _replay()
    for key, receipt in replay["resolve"].items():
        assert "_truncated" not in receipt, key
        assert len(json.dumps(receipt)) < 100_000, key
    assert len(json.dumps(replay["resolve"]["POLG"])) < 20_000
    assert len(json.dumps(replay["resolve"]["POLG_scene"])) < 20_000
    disclosures = replay["truncated"]
    assert len(disclosures) == 1
    assert disclosures[0]["total_chars"] > 100_000
    assert "exceeded the 100,000 character limit" in disclosures[0]["note"]
    # The full search result was recovered through the handle and is what the
    # search assertions read.
    assert replay["search"]["POLG"]["status"] == "success"
    assert replay["search"]["POLG"]["data"][0]["specification_id"] == "GN014"
    for key in ("PTEN", "MT-ND1", "TSC2"):
        assert "_truncated" not in replay["search"][key], key


def test_direct_mode_registers_the_replay_tools_and_runs_the_same_handoff():
    """With --include-tools the six replay tools are listed and callable by name."""
    direct = _direct()
    assert set(REPLAY_TOOLS) <= set(direct["names"]), direct["names"]
    for name in REPLAY_TOOLS:
        schema = direct["schemas"][name]
        assert (
            schema["type"] == "object" and schema.get("additionalProperties") is False
        ), name
    assert "snapshot_id" in direct["schemas"][RESOLVER]["properties"]
    assert "include_frequency_evidence" in direct["schemas"][GNOMAD]["properties"]
    data = direct["calc"]["data"]
    assert data["classification"] == "Pathogenic"
    assert (
        data["resolution"]["resolution_id"]
        == direct["resolve"]["data"]["resolution_id"]
    )
    # Same material, same digest as the compact session: the receipt is a
    # function of the fixtures, not of the transport mode.
    assert (
        data["resolution"]["resolution_id"]
        == _replay()["resolve"]["PTEN"]["data"]["resolution_id"]
    )
    assert direct["site_an"]["data"]["callsets"][0]["an"] == 1413216


# --------------------------------------------------------------------------- #
# Scoped CSpec discovery, material receipts and GN015 scope
# --------------------------------------------------------------------------- #


def test_pten_scene_resolves_the_version_bound_released_cspec_with_verified_material():
    data = _replay()["resolve"]["PTEN"]["data"]
    assert data["resolution_status"] == "resolved"
    assert data["historical"] is False
    assert data["current_index_reconfirmed"] is True
    assert (data["spec_id"], data["version"], data["rule_set_id"]) == (
        "GN003",
        "3.2",
        "135640513",
    )
    assert data["combination_method"] == "cspec_combination_v1"
    assert data["scope_basis"] == "released_index_gene_binding"
    assert data["scene"] == {
        "gene": "PTEN",
        "mondo_id": "MONDO:0017623",
        "inheritance_id": "HP:0000006",
        "criterion": None,
    }
    assert data["resolution_id"] == "cspec_" + data["material_sha256"]
    assert data["sources"] == {
        "index": f"{CSPEC_API}/svis",
        "api": f"{CSPEC_API}/SequenceVariantInterpretation/id/GN003",
        "official_page": GN003_PAGE,
        "assertion_method": f"{CSPEC}/cspec/SequenceVariantInterpretation/id/135637575",
    }
    assert data["index_provenance"]["etag"] == '"acmg-p0-replay-20261201"'
    assert data["snapshot_reused"] is False
    assert data["criterion_count"] == 31


def test_gn015_is_excluded_for_nuclear_genes_with_version_bound_evidence():
    replay = _replay()
    for key, gene in (
        ("PTEN", "PTEN"),
        ("PTEN_other_disease", "PTEN"),
        ("POLG", "POLG"),
        ("TSC2", "TSC2"),
        ("MYOC", "MYOC"),
    ):
        exclusions = replay["resolve"][key]["data"]["scope_exclusions"]
        assert len(exclusions) == 1, key
        exclusion = exclusions[0]
        assert {k: exclusion[k] for k in GN015_EXCLUSION} == GN015_EXCLUSION
        assert exclusion["gene"] == gene
        assert exclusion["verification"] == GN015_VERIFICATION
    # The exclusion is a positive, evidenced statement -- not an omission.
    assert "GN015" not in json.dumps(_replay()["search"]["PTEN"])
    assert "GN015" not in json.dumps(_replay()["search"]["POLG"])


def test_resolved_receipt_is_reproducible_and_reuses_its_snapshot():
    first = _replay()["resolve"]["PTEN"]["data"]
    repeat = _replay()["resolve"]["PTEN_repeat"]["data"]
    assert repeat["snapshot_reused"] is True
    assert repeat["resolution_id"] == first["resolution_id"]
    assert repeat["material_sha256"] == first["material_sha256"]
    assert repeat["attachments"] == first["attachments"]


def test_gn003_attachment_is_verified_by_its_raw_bytes_and_bound_to_the_rule_set():
    """The PVS1 decision tree is fetched byte-correct and hashed; scope is the rule set's."""
    data = _replay()["resolve"]["PTEN"]["data"]
    assert data["attachment_material"] == {
        "version": 1,
        "rule_set_id": "135640513",
        "coverage": "files_panel",
        "referenced": 5,
        "required": 1,
        "verified": 1,
        "unavailable_images": 4,
    }
    by_label = {item["label"]: item for item in data["attachments"]}
    tree = by_label["PVS1_DecisionTree"]
    assert tree["kind"] == "file" and tree["required"] is True
    assert tree["status"] == "verified"
    assert tree["http_status"] == 200
    assert tree["url"] == GN003_PDF_URL
    assert tree["content_type"] == "application/octet-stream"
    assert tree["media_type"] == "application/pdf"
    assert tree["bytes"] == PVS1_PDF_BYTES == 122417
    assert tree["sha256"] == PVS1_PDF_SHA256
    assert tree["filename"] == "PVS1_DecisionTree_PTEN.pdf"
    assert tree["page_version"] == "3.2" and tree["linked_from"] == GN003_PAGE
    # The document states no version of its own: it is not 3.2 provenance.
    assert tree["document_version"] is None
    assert tree["document_version_status"] == "unstated_in_document"
    assert tree["text_status"] == "extracted"
    assert "text" not in tree  # the extracted text stays in the snapshot
    images = [item for label, item in by_label.items() if label != "PVS1_DecisionTree"]
    assert len(images) == 4
    for image in images:
        assert image["kind"] == "image" and image["required"] is False
        assert image["status"] == "unavailable"
        assert image["url"] in GN003_IMAGE_URLS
        assert "no fixture route" in image["error"]
    # The route log proves the PDF was fetched twice with status 200.
    pdf_attempts = [
        e
        for e in _route_log()
        if e["route"] == "cspec.attachment.GN003.PVS1_DecisionTree"
    ]
    assert [e["status"] for e in pdf_attempts] == [200, 200]


def test_in_scope_mtdna_candidate_pauses_when_no_combiner_can_be_verified():
    """MT-ND1 keeps GN015 in scope; the review names the exact missing method."""
    replay = _replay()
    gene_only = replay["resolve"]["MTND1"]["data"]
    assert gene_only["resolution_status"] == "unresolved"
    assert "scope_exclusions" not in gene_only
    assert (
        gene_only["reason"]
        == "candidate GN015 (version 1.0, rule set 135641398): a complete MONDO and inheritance scene is required"
    )
    candidate = gene_only["candidates"][0]
    assert (
        candidate["specification_id"] == "GN015" and candidate["criterion_count"] == 28
    )
    assert candidate["rule_set_scope"] == {
        "scope": "mitochondrial_reference_genome_genes",
        "scope_statement": "Rules for Mitochondrial Genes",
        "page_url": f"{CSPEC}/cspec/ui/svi/doc/GN015?version=1.0",
    }
    assert (
        "specification" not in json.dumps(gene_only)
        or candidate["specification"]["cspecStatus"] == "Released"
    )
    scene = replay["resolve"]["MTND1_scene"]["data"]
    assert scene["resolution_status"] == "unresolved"
    assert scene["reason"] == (
        "candidate GN015 (version 1.0, rule set 135641398): official page carries the rule set's "
        "criterion specifications but neither a Rules for Combining Criteria chapter nor a point table; "
        "no combination method can be derived from this material"
    )
    assert "scope_exclusions" not in scene
    assert "resolution_id" not in scene
    # A nuclear gene with its own specification: GN015 excluded, GN014 the
    # candidate, never generic even when GN014's page cannot be fetched.
    polg = replay["resolve"]["POLG"]["data"]
    assert polg["resolution_status"] == "unresolved"
    assert polg["scope_exclusions"][0]["gene"] == "POLG"
    assert [c["specification_id"] for c in polg["candidates"]] == ["GN014"]
    polg_scene = replay["resolve"]["POLG_scene"]["data"]
    assert polg_scene["resolution_status"] == "unresolved"
    assert polg_scene["reason"].startswith(
        "selected specification GN014 (version 1.0, rule set 135641175): ConnectionError"
    )
    assert polg_scene["scope_exclusions"][0]["verification"]["status"] == "verified"
    mt_search = replay["search"]["MT-ND1"]
    assert mt_search["data"] == []
    assert [
        (c["specification_id"], c["version"], c["rule_set_ids"])
        for c in mt_search["unresolved_scope_specs"]
    ] == [("GN015", "1.0", ["135641398"])]


def test_positively_excluded_disease_or_mode_still_blocks_the_generic_route():
    """Explicit check: a complete, exhausted scene whose only Released
    specification binds a different disease or mode does NOT reach the generic
    route. The resolver pauses and names the bound scenes; this is the CSpec
    owner's deliberate conservative gate, recorded here as such."""
    replay = _replay()
    for key, mondo, inheritance in (
        ("PTEN_other_disease", "MONDO:0000001", "HP:0000006"),
        ("PTEN_other_mode", "MONDO:0017623", "HP:0000007"),
    ):
        data = replay["resolve"][key]["data"]
        assert data["resolution_status"] == "unresolved", key
        assert data["reason"] == (
            f"Released specification(s) for PTEN bind a different disease or mode than the requested "
            f"scene ({mondo}, inheritance {inheritance})"
        ), key
        assert data["bound_scenes"] == [
            {
                "specification_id": "GN003",
                "version": "3.2",
                "rule_set_id": "135640513",
                "diseases": [
                    {
                        "mondo_id": "MONDO:0017623",
                        "inheritance": ["Autosomal dominant inheritance"],
                    }
                ],
            }
        ], key
        # GN015 is still excluded with evidence; that part is not what blocks.
        assert data["scope_exclusions"][0]["verification"]["status"] == "verified", key
        assert "resolution_id" not in data, key
    # ...and the calculator honours the pause: no generic scoring on an
    # unresolved applicability.
    calc = replay["calc"]["unresolved_scope"]["data"]
    assert calc["classification_status"] == "needs_review"
    assert _reasons(replay["calc"]["unresolved_scope"]) == [
        "cspec_applicability_unresolved",
        "cspec_resolution_missing",
    ]


def test_non_cspec_gene_gets_a_generic_receipt_for_its_complete_scene():
    data = _replay()["resolve"]["TSC2"]["data"]
    assert data["resolution_status"] == "no_applicable_spec"
    assert data["scope_basis"] == "current_index_exhausted"
    assert data["combination_method"] == "tavtigian2020"
    assert (data["spec_id"], data["version"], data["rule_set_id"]) == (None, None, None)
    assert data["scene"] == {
        "gene": "TSC2",
        "mondo_id": "MONDO:0001734",
        "inheritance_id": "HP:0000006",
        "criterion": None,
    }
    assert data["sources"]["official_page"] is None
    assert data["resolution_id"] == "cspec_" + data["material_sha256"]
    assert "attachments" not in data and "attachment_material" not in data
    search = _replay()["search"]["TSC2"]
    assert search["data"] == [] and search["unresolved_scope_specs"] == []
    assert "valid empty result, not a lookup failure" in search["note"]


def test_selected_applicable_cspec_only_myoc_resolves_to_its_own_method():
    data = _replay()["resolve"]["MYOC"]["data"]
    assert data["resolution_status"] == "resolved"
    assert (data["spec_id"], data["version"], data["rule_set_id"]) == (
        "GN019",
        "2.1",
        "635003681",
    )
    assert data["combination_method"] == "gn019_point_v1"
    assert (
        data["sources"]["official_page"]
        == f"{CSPEC}/cspec/ui/svi/doc/GN019?version=2.1"
    )
    # Its single referenced image is unreachable in the replay and disclosed;
    # an unavailable image never blocks a resolution.
    assert data["attachment_material"] == {
        "version": 1,
        "rule_set_id": "635003681",
        "coverage": "files_panel",
        "referenced": 1,
        "required": 0,
        "verified": 0,
        "unavailable_images": 1,
    }
    assert data["attachments"][0]["status"] == "unavailable"
    assert data["attachments"][0]["url"] in GN019_IMAGE_URLS


# --------------------------------------------------------------------------- #
# ClinVar mixed submissions with snapshot provenance
# --------------------------------------------------------------------------- #


def test_clinvar_mixed_six_submissions_keep_types_and_snapshot_provenance():
    receipt = _replay()["clinvar"]["versioned"]
    assert receipt["status"] == "success", receipt
    data = receipt["data"]
    assert data["vcv_accession"] == CLINVAR_SIX_VCV  # legacy: no version
    assert data["vcv_version"] == "7"
    assert data["vcv_accession_versioned"] == f"{CLINVAR_SIX_VCV}.7"
    assert data["record_type"] == "classified" and data["record_status"] == "current"
    snapshot = data["snapshot"]
    assert snapshot["requested_id"] == f"{CLINVAR_SIX_VCV}.7"
    assert snapshot["requested_version"] == "7"
    assert snapshot["version_verified"] is True
    assert snapshot["vcv_accession_versioned"] == f"{CLINVAR_SIX_VCV}.7"
    assert (
        snapshot["content_sha256"]
        == hashlib.sha256(
            (TRACKED_CLINVAR / "synthetic_vcv_six_mixed_submissions.xml").read_bytes()
        ).hexdigest()
    )
    assert snapshot["retrieved_at"].endswith(
        "+00:00"
    )  # wall clock, excluded from diffs
    assert data["independent_acmg_evidence"] is False
    assert data["total_submissions"] == 6
    counts = data["classification_type_counts"]
    assert {k: v["submissions"] for k, v in counts.items()} == {
        "germline": 3,
        "somatic_clinical_impact": 2,
        "oncogenicity": 1,
        "unknown": 0,
    }
    assert {k: v["contributes_to_aggregate"] for k, v in counts.items()} == {
        "germline": 2,
        "somatic_clinical_impact": 1,
        "oncogenicity": 1,
        "unknown": 0,
    }
    assert (
        sum(v["submissions"] for v in counts.values())
        == data["total_submissions"]
        != counts["germline"]["submissions"]
    )
    assert data["aggregate_classification"] == "Pathogenic/Likely pathogenic"
    assert data["aggregate_classification_type"] == "germline"
    assert [
        (b["classification_type"], b["description"])
        for b in data["aggregate_classifications"]
    ] == [
        ("germline", "Pathogenic/Likely pathogenic"),
        ("somatic_clinical_impact", "Tier I - Strong"),
        ("oncogenicity", "Oncogenic"),
    ]
    by_scv = {s["scv_accession"]: s for s in data["submissions"]}
    # Origin never types: a germline classification on a somatic-origin sample.
    assert by_scv["SCV000000003.3"]["classification_type"] == "germline"
    assert by_scv["SCV000000003.3"]["origins"] == ["somatic"]
    assert by_scv["SCV000000003.3"]["assertion_type"] == "variation to included disease"
    assert by_scv["SCV000000003.3"]["contributes_to_aggregate_classification"] is False
    assert by_scv["SCV000000002.1"]["is_de_novo"] is True
    assert by_scv["SCV000000002.1"]["origin_pattern"] == "de_novo"
    assert by_scv["SCV000000004.1"]["somatic_impact_assertion_type"] == "diagnostic"
    assert by_scv["SCV000000005.1"]["somatic_impact_assertion_type"] == "therapeutic"
    assert by_scv["SCV000000006.2"]["classification_type"] == "oncogenicity"
    assert all(
        s["record_status"] == "current" and s["record_is_current"] is True
        for s in data["submissions"]
    )
    assert all(s["assertion_flags"] == [] for s in data["submissions"])
    # The DOI citation is disclosed, never dropped silently.
    assert data["citations_complete"] is False
    assert any("DOI" in w and "not PubMed" in w for w in data["citation_warnings"])


def test_clinvar_versioned_request_never_falls_back_to_another_version():
    receipt = _replay()["clinvar"]["wrong_version"]
    assert receipt["status"] == "error", receipt
    assert (
        "version mismatch" in receipt["error"]
        and "no fallback was attempted" in receipt["error"]
    )
    assert "data" not in receipt


# --------------------------------------------------------------------------- #
# gnomAD dataset / AN / retries / misses / all-sites allele number
# --------------------------------------------------------------------------- #


def test_gnomad_observation_carries_dataset_release_assembly_and_per_callset_an():
    receipt = _replay()["gnomad"]["an"]
    assert receipt["status"] == "success", receipt
    data = receipt["data"]
    assert (
        data["variant_id"],
        data["chrom"],
        data["pos"],
        data["ref"],
        data["alt"],
    ) == (
        SYNTHETIC_VARIANT,
        "10",
        87900000,
        "C",
        "T",
    )
    assert data["dataset"] == "gnomad_r4" and data["reference_genome"] == "GRCh38"
    by_callset = {item["callset"]: item for item in data["frequency_evidence"]}
    assert set(by_callset) == {"joint", "genome", "exome"}
    for callset, an, ac in (
        ("exome", 1000000, 1),
        ("genome", 150000, 0),
        ("joint", 1150000, 1),
    ):
        item = by_callset[callset]
        assert (item["an"], item["ac"]) == (an, ac), callset
        assert item["dataset"] == "gnomad_r4"
        assert item["dataset_release"] == "4.1"
        assert item["reference_genome"] == "GRCh38"
        assert item["variant_id"] == SYNTHETIC_VARIANT
        assert (
            item["observation_id"].startswith("gnomad_")
            and len(item["observation_id"]) == 71
        )
    assert by_callset["exome"]["faf95"]["popmax"] == 2e-06
    assert by_callset["genome"]["af"] == 0.0  # covered (AN > 0), no alternate observed
    assert "retry" not in receipt  # untried success: byte-identical to the old shape


def test_gnomad_persistent_429_is_a_bounded_structured_rate_limit():
    replay = _replay()
    for key, retry_after_seconds, retry_after_format in (
        ("rate_limited", None, None),
        ("rate_limited_retry_after", 1.0, "seconds"),
    ):
        receipt = replay["gnomad"][key]
        assert receipt["status"] == "error", key
        assert (
            receipt["error"] == "gnomAD API returned HTTP 429"
        )  # legacy text verbatim
        assert receipt["status_code"] == 429 and receipt["data"] is None
        assert receipt["error_code"] == "rate_limited"
        assert receipt["retryable"] is True
        retry = receipt["retry"]
        assert retry["exhausted"] and retry["attempts"] == retry["max_attempts"] == 5
        assert retry["status_codes"] == [429] * 5
        assert retry["retry_after_seconds"] == retry_after_seconds
        assert retry["retry_after_format"] == retry_after_format
        assert not retry.get("retry_after_capped", False)
        assert len(retry["wait_history"]) == 4
        assert retry["waited_seconds"] >= (30 if retry_after_seconds is None else 4)
        assert "frequency_evidence" not in receipt
    # A 429 is transient, not a not-found: the retry clears and the success
    # carries its retry block beside the data, never inside it.
    cleared = replay["gnomad"]["rate_limited_then_success"]
    assert cleared["status"] == "success"
    assert cleared["retry"]["exhausted"] is False
    assert cleared["retry"]["status_codes"] == [429, 200]
    assert cleared["retry"]["attempts"] == 2
    assert "retry" not in cleared["data"]
    assert cleared["data"]["variant_id"] == SYNTHETIC_VARIANT_429_THEN_OK


# Every count a miss receipt carries is null, so nothing downstream can read it
# as AC=0, AN=0 or AF=0 -- the fields tests/unit/test_gnomad_miss_receipt.py
# pins for the same receipt written in-process.
MISS_COUNTS = (
    "ac",
    "an",
    "af",
    "faf95",
    "faf99",
    "fafmax",
    "homozygote_count",
    "filters",
    "populations",
)


def _assert_typed_miss(receipt, variant_id):
    """A verified miss as the real MCP path delivers it: an error, receipted.

    The positive control passed and gnomAD's own answer was exactly "Variant
    not found", so the miss is written up as one typed `not_found`
    observation per callset at the top level of the envelope, beside
    `absence` (its `data` is null like every error's). Each observation is
    bound like a found one and carries no number at all.
    """
    assert (receipt["status"], receipt["error_code"], receipt["lookup_status"]) == (
        "error",
        "not_found",
        "not_found",
    )
    assert receipt["data"] is None
    assert receipt["diagnostics"]["positive_control"]["passed"] is True
    # Receipted, and still not an absence.
    assert receipt["absence"]["status"] == "not_verified"
    assert receipt["absence"]["reason"] == "lookup_miss_is_not_a_verified_absence"
    observations = receipt["frequency_evidence"]
    assert [observation["callset"] for observation in observations] == [
        "joint",
        "genome",
        "exome",
    ]
    for observation in observations:
        assert observation["lookup_status"] == "not_found"
        for key in MISS_COUNTS:
            assert observation[key] is None, key
        # Bound like any observation, so a consumer can pair it exactly.
        assert observation["variant_id"] == variant_id
        assert (
            observation["dataset"],
            observation["dataset_release"],
            observation["reference_genome"],
        ) == ("gnomad_r4", "4.1", "GRCh38")
        assert observation["observation_id"].startswith("gnomad_")
        assert observation["detectability"]["status"] == "snv_site"


def test_gnomad_lookup_misses_are_explicit_errors_never_zero():
    replay = _replay()
    not_found = replay["gnomad"]["not_found"]
    assert (not_found["status"], not_found["error_code"], not_found["retryable"]) == (
        "error",
        "not_found",
        False,
    )
    assert not_found["error"] == "Variant not found"
    assert not_found["status_code"] == 200 and not_found["data"] is None
    empty = replay["gnomad"]["empty"]
    assert (empty["status"], empty["error_code"], empty["status_code"]) == (
        "error",
        "empty_response",
        200,
    )
    assert empty["data"] is None
    # An empty answer is a service error, not a miss: it establishes nothing
    # about the allele, so it carries no observation and no absence block.
    assert empty["lookup_status"] == "service_error"
    for key in ("frequency_evidence", "absence"):
        assert key not in empty
    # A verified miss is still an error and still not a zero. What it adds is
    # the receipt of the lookup: typed `not_found` observations whose counts
    # are all null.
    _assert_typed_miss(not_found, PUBLIC_VARIANT_MISSED)


def test_gnomad_other_dataset_is_not_relabelled_as_v4_1():
    receipt = _replay()["gnomad"]["other_dataset"]
    assert receipt["status"] == "success", receipt
    for item in receipt["data"]["frequency_evidence"]:
        assert item["dataset"] == "gnomad_r2_1"
        assert item["dataset_release"] is None  # explicit unknown, never "4.1"


def test_site_allele_number_reports_per_callset_states_without_becoming_frequency():
    replay = _replay()
    public = replay["site_an"]["public_locus"]["data"]
    assert public["request"] == {
        "chrom": "1",
        "pos": 55039909,
        "normalized_position": "chr1:55039909",
        "ref": "TC",
        "alt": "T",
        "variant_id": PUBLIC_VARIANT_AN,
        "release": "4.1",
        "dataset": "gnomad_r4",
        "reference_genome": "GRCh38",
        "callsets": ["exome", "genome"],
    }
    assert public["source"]["kind"] == "preindexed_all_sites"
    assert public["source"]["manifest_kind"] == "fixture"
    assert (
        public["source"]["release"],
        public["source"]["dataset"],
        public["source"]["reference_genome"],
    ) == (
        "4.1",
        "gnomad_r4",
        "GRCh38",
    )
    assert public["variant_lookup"]["callsets"] == {
        "exome": {"ac": 5, "an": 1413216},
        "genome": {"ac": None, "an": None},
    }
    by_callset = {c["callset"]: c for c in public["callsets"]}
    assert (
        by_callset["exome"]["status"],
        by_callset["exome"]["an"],
        by_callset["exome"]["an_status"],
    ) == (
        "alternate_observed",
        1413216,
        "positive",
    )
    assert by_callset["exome"]["alternate"] == {
        "status": "observed",
        "ac": 5,
        "an": 1413216,
    }
    assert (
        by_callset["genome"]["status"],
        by_callset["genome"]["an"],
        by_callset["genome"]["alternate"]["status"],
    ) == (
        "verified_positive_an",
        152174,
        "absent_from_callset",
    )
    # TC>T is an indel: site AN never establishes this allele's callability.
    for callset in by_callset.values():
        assert callset["detectability"]["status"] == "uncertain"
        assert (
            callset["detectability"]["reason"]
            == "indel_site_an_does_not_establish_indel_callability"
        )
        assert callset["source"]["source_url"].endswith(".tsv.bgz")
        assert callset["source"]["sha256"] and callset["source"]["integrity"]
    receipts = public["observations"]
    assert len(receipts) == 2
    for item in receipts:
        assert item["observation_kind"] == "allele_number"
        assert item["observation_id"].startswith("gnomad_")
        assert (item["dataset_release"], item["reference_genome"]) == ("4.1", "GRCh38")
    assert public["pm2_note"].startswith(
        "Allele-number status is not PM2 evidence by itself."
    )
    assert "queried_at" in public and "queried_at" not in receipts[0]

    zero = {
        c["callset"]: c
        for c in replay["site_an"]["zero_denominator"]["data"]["callsets"]
    }
    assert (
        zero["exome"]["status"],
        zero["exome"]["an"],
        zero["exome"]["an_status"],
    ) == ("zero_denominator", 0, "zero")
    assert (
        zero["genome"]["status"],
        zero["genome"]["an"],
        zero["genome"]["an_status"],
    ) == ("no_row", None, "no_row")
    no_row = {c["callset"]: c for c in replay["site_an"]["no_row"]["data"]["callsets"]}
    assert all(c["status"] == "no_row" and c["an"] is None for c in no_row.values())
    assert all(c["alternate"]["status"] == "not_requested" for c in no_row.values())
    indel = {c["callset"]: c for c in replay["site_an"]["indel"]["data"]["callsets"]}
    assert all(c["status"] == "verified_positive_an" for c in indel.values())
    assert all(c["detectability"]["status"] == "uncertain" for c in indel.values())
    assert all(c["alternate"]["status"] == "not_found" for c in indel.values())
    # A rate-limited lookup yields no allele number and stores no receipt.
    limited = replay["site_an"]["rate_limited"]["data"]
    assert limited["variant_lookup"]["error_code"] == "rate_limited"
    assert all(
        c["status"] == "unavailable" and c["an"] is None for c in limited["callsets"]
    )
    assert all(
        c["alternate"]["status"] == "transport_error" for c in limited["callsets"]
    )
    assert limited["observations"] == []


# --------------------------------------------------------------------------- #
# Calculator handoff: official composition vs numeric fallback
# --------------------------------------------------------------------------- #


def test_official_combination_and_numeric_fallback_disagree_in_both_directions():
    calc = _replay()["calc"]
    official = calc["official_two_strong"]
    assert official["status"] == "success", official
    data = official["data"]
    assert data["classification_status"] == "computed"
    assert data["classification"] == "Pathogenic"
    assert data["method"] == {"name": "cspec_combination_v1"}
    assert "total_score" not in data and "point_contributions" not in data
    assert len(data["combination_matches"]) == 1
    row = data["combination_matches"][0]
    assert (
        row["text"]
        == "≥ 2 Strong (PVS1_Strong, PS1, PS2, PS3, PS4, PM6_Strong, PP1_Strong)"
    )
    assert (row["spec_id"], row["version"], row["rule_set_id"]) == (
        "GN003",
        "3.2",
        "135640513",
    )
    assert row["source_location"].endswith("#rules-combinations-panel-135640513/Rule5")
    assert data["strength_overrides"] == []
    numeric = calc["numeric_two_strong"]["data"]
    assert (
        numeric["classification_status"],
        numeric["classification"],
        numeric["total_score"],
    ) == (
        "computed",
        "Likely Pathogenic",
        8,
    )
    assert numeric["method"]["name"] == "tavtigian2020"
    official_lp = calc["official_vs_plus_moderate"]["data"]
    assert (official_lp["classification_status"], official_lp["classification"]) == (
        "computed",
        "Likely Pathogenic",
    )
    assert official_lp["combination_matches"][0]["text"].startswith(
        "1 Very Strong (PVS1"
    )
    numeric_p = calc["numeric_vs_plus_moderate"]["data"]
    assert (numeric_p["classification"], numeric_p["total_score"]) == ("Pathogenic", 10)
    # The same evidence, two combination methods, two different answers.
    assert {data["classification"], numeric["classification"]} == {
        "Pathogenic",
        "Likely Pathogenic",
    }
    assert {official_lp["classification"], numeric_p["classification"]} == {
        "Pathogenic",
        "Likely Pathogenic",
    }


def test_official_mutual_exclusion_is_read_from_versioned_rule_material():
    receipt = _replay()["calc"]["official_ps4_pp4_exclusion"]
    data = receipt["data"]
    assert data["classification_status"] == "needs_review"
    assert data["classification"] is None
    assert _reasons(receipt) == ["mutually_exclusive_criteria"]
    reason = data["review_reasons"][0]
    assert reason["detail"]["criterion"] == "PS4"
    assert reason["detail"]["other"] == "PP4"
    assert reason["detail"]["rule_type"] == "mutual_exclusion"
    assert (
        reason["detail"]["official_text"]
        == "However, this criterion may not be applied in combination with PP4."
    )
    assert reason["source_url"] == GN003_PAGE
    assert reason["source_location"] == f"{GN003_PAGE}#ruleSet-135640513-PS4"
    assert "total_score" not in data


def test_numeric_method_is_refused_on_a_cspec_scene():
    calc = _replay()["calc"]
    for key in ("self_declared_tavtigian_on_cspec_scene", "generic_with_cspec_receipt"):
        data = calc[key]["data"]
        assert data["classification_status"] == "needs_review", key
        assert data["classification"] is None and "total_score" not in data, key
        assert _reasons(calc[key]) == ["unsupported_combination_method"], key


def test_myoc_scene_executes_the_gn019_point_method_not_the_gn003_table():
    receipt = _replay()["calc"]["myoc_gn019_point_method"]
    data = receipt["data"]
    assert data["method"]["name"] == "gn019_point_v1"
    assert data["method"]["point_ranges"]["Likely Pathogenic"]["minimum"] == 6
    assert data["method"]["point_ranges"]["Likely Pathogenic"][
        "source_location"
    ].endswith("#point-rules-panel-635003681")
    assert data["resolution"]["spec_id"] == "GN019"
    assert data["resolution"]["rule_set_id"] == "635003681"
    assert "combination_matches" not in data
    assert data["classification_status"] == "computed"
    assert data["classification"] == "Likely Pathogenic" and data["total_score"] == 8


# --------------------------------------------------------------------------- #
# Review on missing / mismatched / unknown material
# --------------------------------------------------------------------------- #


def test_missing_cspec_material_pauses_with_a_named_reason():
    calc = _replay()["calc"]

    def paused(key):
        receipt = calc[key]
        assert receipt["status"] == "success", key
        data = receipt["data"]
        assert data["classification_status"] == "needs_review", key
        assert data["classification"] is None, key
        assert "total_score" not in data, key
        return _reasons(receipt)

    assert paused("released_without_resolution") == ["cspec_resolution_missing"]
    assert paused("unknown_resolution") == ["cspec_resolution_unavailable"]
    assert paused("incomplete_material") == ["incomplete_specification_material"]
    # A snapshot frozen before attachment verification must be re-resolved,
    # never executed with its referenced documents silently skipped.
    assert paused("legacy_snapshot") == ["attachments_unverified"]
    detail = calc["legacy_snapshot"]["data"]["review_reasons"][0]["detail"]
    assert detail == {
        "snapshot": "predates attachment verification",
        "page_version": "3.2",
        "referenced_documents": ["PVS1_DecisionTree"],
        "discovery": None,
        "action": "re-resolve the scene with ClinGen_resolve_cspec",
    }


def test_mismatched_material_pauses_with_a_named_reason():
    calc = _replay()["calc"]

    def paused(key):
        data = calc[key]["data"]
        assert data["classification_status"] == "needs_review", key
        assert data["classification"] is None, key
        return _reasons(calc[key])

    assert paused("specification_version_mismatch") == [
        "cspec_resolution_binding_mismatch"
    ]
    assert paused("scene_binding_mismatch") == ["cspec_scene_binding_mismatch"]


def test_version_bound_pten_frequency_observation_cannot_yet_be_scored():
    """Explicit check: a valid, version-bound PTEN frequency observation is
    NOT usable by the calculator at this revision. Any met BA1/BS1/PM2 under a
    resolved CSpec pauses as `frequency_rule_unresolved` because the snapshot
    carries no extracted frequency rule; the pause is accurate as a gate (PM2
    is never scored from it) but its source_url is still the legacy unversioned
    table, and the pause fires before observations are consulted."""
    calc = _replay()["calc"]
    for key in ("official_pm2_with_observation", "official_pm2_with_site_an_receipt"):
        receipt = calc[key]
        assert receipt["data"]["classification_status"] == "needs_review", key
        assert _reasons(receipt) == ["frequency_rule_unresolved"], key
        assert receipt["data"]["review_reasons"][0]["detail"] == "PM2", key
        assert "total_score" not in receipt["data"], key
    # Site allele number alone never makes PM2 met under the CSpec.
    assert calc["official_pm2_with_site_an_receipt"]["data"]["classification"] is None


def test_generic_path_requires_verified_frequency_observations():
    calc = _replay()["calc"]
    for key in (
        "generic_pm2_with_site_an_receipt",
        "generic_pm2_with_unknown_observation",
    ):
        data = calc[key]["data"]
        assert data["classification_status"] == "needs_review"
        assert data["classification"] is None and "total_score" not in data
        assert any("frequency" in r for r in _reasons(calc[key]))


def test_unknown_evidence_is_carried_as_a_blocking_issue_not_scored():
    receipt = _replay()["calc"]["unknown_evidence_blocking_issue"]
    data = receipt["data"]
    assert data["classification_status"] == "needs_review"
    assert data["classification"] is None
    assert _reasons(receipt) == ["blocking_issues_present"]
    assert data["review_reasons"][0]["detail"] == [
        "PM2: gnomAD frequency unavailable (HTTP 429, retries exhausted)"
    ]
    assert "total_score" not in data and "pathogenic_points" not in data


def test_generic_non_cspec_scene_scores_with_its_verified_receipt():
    calc = _replay()["calc"]
    data = calc["generic_tsc2_with_receipt"]["data"]
    assert (
        data["classification_status"],
        data["classification"],
        data["total_score"],
    ) == ("computed", "VUS", 5.99)
    assert data["method"]["name"] == "tavtigian2020"
    assert data["resolution"]["resolution_status"] == "no_applicable_spec"
    assert data["resolution"]["combination_method"] == "tavtigian2020"
    assert data["resolution"]["spec_id"] is None
    assert data["resolution"]["current_index_reconfirmed"] is True
    assert data["resolution"]["sources"]["index"] == f"{CSPEC_API}/svis"
    legacy = calc["generic_without_receipt"]["data"]
    assert legacy["classification"] is None and "total_score" not in legacy
    assert "cspec_resolution_missing" in _reasons(calc["generic_without_receipt"])
    assert "resolution" not in legacy


# --------------------------------------------------------------------------- #
# Output shape: summary with traceable provenance, full with 28 rows
# --------------------------------------------------------------------------- #


def _assert_summary_of(summary, full):
    """A summary is a compact of the full receipt: nothing recomputed or reworded.

    Every key is byte-identical to the full output but `point_contributions`,
    which is the full rows projected onto criterion, strength and points -- the
    projection tests/unit/test_acmg_dsh3_workflow.py pins. The full rows carry
    `direction` (and PP4 its `svi_points`); the summary rows carry neither.
    """
    assert set(summary) <= set(full)
    # These fixture sources carry no publication identifiers.
    assert summary["reported_literature_status"] == "derived_from_evidence"
    assert summary["reported_literature"] == []
    for key, value in summary.items():
        if key != "point_contributions":
            assert full[key] == value, key
    if "point_contributions" not in summary:
        assert "point_contributions" not in full
        return
    assert summary["point_contributions"] == [
        {k: row[k] for k in ("criterion", "strength", "points") if k in row}
        for row in full["point_contributions"]
    ]
    assert full["point_contributions"]
    assert all("direction" in row for row in full["point_contributions"])
    assert all("direction" not in row for row in summary["point_contributions"])


def test_summary_leads_with_outcome_method_version_and_keeps_provenance():
    calc = _replay()["calc"]
    summary = calc["official_two_strong"]["data"]
    full = calc["official_full"]["data"]
    _assert_summary_of(summary, full)
    assert set(summary) == {
        "classification_status",
        "classification",
        "method",
        "resolution",
        "combination_matches",
        "strength_overrides",
        "frequency_validations",
        "reported_literature",
        "reported_literature_status",
    }
    assert summary["frequency_validations"] == []
    assert set(full) >= set(summary) | {"variant_context", "rule_context", "evidence"}
    assert len(full["evidence"]) == 28
    assert [item["criterion"] for item in full["evidence"]] == CRITERIA
    assert full["rule_context"]["response_mode"] == "full"
    resolution = summary["resolution"]
    assert (
        resolution["resolution_id"]
        == _replay()["resolve"]["PTEN"]["data"]["resolution_id"]
    )
    assert resolution["combination_method"] == "cspec_combination_v1"
    assert (
        resolution["spec_id"],
        resolution["version"],
        resolution["rule_set_id"],
    ) == ("GN003", "3.2", "135640513")
    assert resolution["sources"]["official_page"] == GN003_PAGE
    assert (
        resolution["historical"] is False
        and resolution["current_index_reconfirmed"] is True
    )
    generic_summary = calc["generic_tsc2_with_receipt"]["data"]
    generic_full = calc["generic_tsc2_full"]["data"]
    _assert_summary_of(generic_summary, generic_full)
    assert set(generic_summary) == {
        "classification_status",
        "classification",
        "method",
        "resolution",
        "total_score",
        "pathogenic_points",
        "benign_points",
        "ba1_standalone",
        "population_frequency",
        "point_contributions",
        "reported_literature",
        "reported_literature_status",
    }
    assert (
        generic_summary["pathogenic_points"] == 5.99
        and generic_summary["benign_points"] == 0
    )
    # The contributions are the arithmetic behind the points: PM2 Supporting,
    # PP3 Moderate and PP4 Moderate at its 2.99 SVI points, nothing benign.
    assert [
        (row["criterion"], row["strength"], row["points"])
        for row in generic_summary["point_contributions"]
    ] == [("PM2", "Supporting", 1), ("PP3", "Moderate", 2), ("PP4", "Moderate", 2.99)]
    assert sum(row["points"] for row in generic_summary["point_contributions"]) == 5.99
    # PM2's points rest on the joint observation the earlier lookup receipted,
    # by id; the authority is the evidence as supplied, not a formal receipt.
    looked_up = _replay()["gnomad"]["an"]["data"]["frequency_evidence"]
    joint = next(o["observation_id"] for o in looked_up if o["callset"] == "joint")
    assert generic_summary["population_frequency"]["authority"] == {"type": "manual"}
    assert generic_summary["population_frequency"]["evaluation"] == [
        {"criterion": "PM2", "frequency_observation_ids": [joint]}
    ]
    assert "evidence" not in generic_summary and len(generic_full["evidence"]) == 28
    assert generic_full["rule_context"]["response_mode"] == "full"
