"""End-to-end ACMG/AMP P0 replay over the installed stdio MCP server (offline).

One real stdio session with the installed ``tooluniverse-smcp-stdio`` entry
script (``--compact-mode``, the project's prescribed MCP integration) walks
the whole classification workflow from a normalized variant identity through:

* scoped ClinGen CSpec discovery and version-bound material receipts
  (``ClinGen_resolve_cspec`` / ``ClinGen_search_cspec``), including the
  nuclear-negative / mtDNA-positive GN015 scope cases, a gene whose disease
  does not match its specification, and a non-CSpec gene;
* a mixed six-submission ClinVar record (``ClinVar_get_submitted_records``);
* gnomAD dataset identity, per-callset allele number, a persistent HTTP 429
  and a lookup miss (``gnomad_get_variant_populations``);
* the 28-record handoff to ``ACMG_calculate_classification`` with the
  official combination table, the numeric fallback it must NOT be replaced
  by, and every review path for missing, mismatched or unknown material.

No network is involved. A short bootstrap installs
``acmg_p0_replay.offline_transport`` in the server subprocess before the
installed entry script runs: every provider call is answered from the
revision-bound fixtures under ``tests/integration/fixtures/acmg_p0_replay``
(real official rule material fetched 2026-12-01 + clearly synthetic
provider data), unrouted URLs raise as a dead network would, and a socket
guard plus a route log prove zero connection attempts. Live provider checks
are recorded separately and are not asserted here.

What is a fixture and what is evidence: the CSpec index records, the GN003
3.2 / GN019 2.1 / GN015 1.0 official pages, assertion methods, detail JSON
and the PVS1 decision-tree attachment are REAL public rule material bound by
SHA-256 in ``manifest.json``. The variant, the ClinVar VCV, the PubMed
titles and every gnomAD answer are SYNTHETIC and assert contract behaviour
only. Nothing here is a patient variant and nothing here is a diagnosis.
PTEN/GN003 appears in this acceptance material only; it is not a skill or
runtime default (``tests/unit/test_acmg_runtime_skill.py`` guards the skill).
"""

import asyncio
import hashlib
import json
import os
import sys
import tempfile
import textwrap
from urllib.parse import urlsplit
from collections import Counter
from pathlib import Path

import pytest

from acmg_p0_replay.offline_transport import (
    CSPEC,
    CSPEC_API,
    GNOMAD as GNOMAD_API,
    INDEX_FETCHED_AT,
    INDEX_SHA256,
    NCBI,
    SYNTHETIC_VARIANT,
    SYNTHETIC_VARIANT_429,
    SYNTHETIC_VARIANT_ABSENT,
    SYNTHETIC_VCV,
)

pytestmark = [pytest.mark.integration, pytest.mark.mcp, pytest.mark.timeout(600)]

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "integration" / "fixtures" / "acmg_p0_replay"
TRACKED_CSPEC = ROOT / "tests" / "fixtures" / "cspec"
TESTS_INTEGRATION = ROOT / "tests" / "integration"
SERVER = Path(sys.prefix) / "bin" / "tooluniverse-smcp-stdio"
MANIFEST = json.loads((FIXTURES / "manifest.json").read_text(encoding="utf-8"))

RESOLVER = "ClinGen_resolve_cspec"
SEARCH = "ClinGen_search_cspec"
CLINVAR = "ClinVar_get_submitted_records"
GNOMAD = "gnomad_get_variant_populations"
CALCULATOR = "ACMG_calculate_classification"
REPLAY_TOOLS = (RESOLVER, SEARCH, CLINVAR, GNOMAD, CALCULATOR)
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

BOOTSTRAP = textwrap.dedent(
    """
    import runpy, sys
    state_dir, fixtures_dir, tracked_dir, server = sys.argv[1:5]
    sys.path.insert(0, sys.argv[5])
    from acmg_p0_replay.offline_transport import install
    install(state_dir, fixtures_dir, tracked_dir)
    sys.argv = [server] + sys.argv[6:]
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
    record.update(extra)
    return record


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
    preview plus `_full_result_file`. The replay records the disclosure and
    asserts on the full receipt the file holds.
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
                    return _parse(await client.call_tool(name, arguments))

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
        ("POLG", {"gene": "POLG"}),
        ("TSC2", TSC2_SCENE),
        ("MYOC", MYOC_SCENE),
        (
            "PTEN_other_disease",
            {"gene": "PTEN", "mondo_id": "MONDO:0005338", "inheritance_id": "AD"},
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

    # ---- 2. gnomAD: dataset identity, per-callset AN, 429, lookup miss ----
    gnomad_arguments = {"dataset": "gnomad_r4", "include_frequency_evidence": True}
    out["gnomad"] = {
        "an": await execute(
            GNOMAD, dict(gnomad_arguments, variant_id=SYNTHETIC_VARIANT)
        ),
        "rate_limited": await execute(
            GNOMAD, dict(gnomad_arguments, variant_id=SYNTHETIC_VARIANT_429)
        ),
        "absent": await execute(
            GNOMAD, dict(gnomad_arguments, variant_id=SYNTHETIC_VARIANT_ABSENT)
        ),
        "other_dataset": await execute(
            GNOMAD,
            {
                "variant_id": SYNTHETIC_VARIANT,
                "dataset": "gnomad_r2_1",
                "include_frequency_evidence": True,
            },
        ),
    }
    observations = {
        item["callset"]: item
        for item in out["gnomad"]["an"]["data"]["frequency_evidence"]
    }
    joint = observations["joint"]["observation_id"]

    # ---- 3. ClinVar mixed six submissions (versioned VCV) -----------------
    out["clinvar"] = {
        "versioned": await execute(CLINVAR, {"variant_id": f"{SYNTHETIC_VCV}.3"}),
        "wrong_version": await execute(CLINVAR, {"variant_id": f"{SYNTHETIC_VCV}.4"}),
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
    pm2 = _met(
        "PM2", "Supporting", "gnomad-joint-fixture", frequency_observation_ids=[joint]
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
        CALCULATOR, _arguments(PTEN_CONTEXT, _generic_rule_context(), two_strong)
    )
    calc["official_vs_plus_moderate"] = await execute(
        CALCULATOR, _arguments(PTEN_CONTEXT, pten_rule, vs_plus_moderate)
    )
    calc["numeric_vs_plus_moderate"] = await execute(
        CALCULATOR, _arguments(PTEN_CONTEXT, _generic_rule_context(), vs_plus_moderate)
    )
    calc["official_full"] = await execute(
        CALCULATOR, _arguments(PTEN_CONTEXT, pten_rule, two_strong, mode="full")
    )
    calc["official_ps4_pp4_exclusion"] = await execute(
        CALCULATOR, _arguments(PTEN_CONTEXT, pten_rule, ps4_pp4)
    )
    calc["official_pm2_with_observation"] = await execute(
        CALCULATOR, _arguments(PTEN_CONTEXT, pten_rule, _evidence(pm2))
    )
    calc["self_declared_tavtigian_on_cspec_scene"] = await execute(
        CALCULATOR,
        _arguments(
            PTEN_CONTEXT,
            dict(pten_rule, combination_method="tavtigian2020"),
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
    calc["generic_with_cspec_receipt"] = await execute(
        CALCULATOR,
        _arguments(
            PTEN_CONTEXT,
            _generic_rule_context(resolution_id=pten["data"]["resolution_id"]),
            two_strong,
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
    calc["observation_variant_mismatch"] = await execute(
        CALCULATOR,
        _arguments(
            PTEN_CONTEXT,
            pten_rule,
            _evidence(
                _met(
                    "PM2",
                    "Supporting",
                    "gnomad-exome-fixture",
                    frequency_observation_ids=[observations["exome"]["observation_id"]],
                )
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


def test_compact_mode_exposes_the_replay_tools_through_get_tool_info():
    replay = _replay()
    assert set(replay["listed"]) == _COMPACT_TOOLS
    for name, info in replay["info"].items():
        assert info.get("name") == name, (name, info)
        assert info.get("description"), name
        schema = info["parameter"]
        assert schema["type"] == "object", name
    assert set(replay["info"][RESOLVER]["parameter"]["required"]) == {"gene"}
    assert set(replay["info"][CALCULATOR]["parameter"]["required"]) == {
        "variant_context",
        "rule_context",
        "evidence",
        "blocking_issues",
    }


def test_replay_is_offline_and_every_provider_call_is_routed():
    _replay()
    log = _route_log()
    assert log, "the replay never reached a provider route"
    assert [entry for entry in log if entry["route"] is None] == []
    hosts = {urlsplit(entry["url"]).netloc for entry in log}
    assert hosts <= {urlsplit(u).netloc for u in (CSPEC, NCBI, GNOMAD_API)}, hosts
    assert all(entry["url"].startswith("https://") for entry in log), [
        entry["url"] for entry in log if not entry["url"].startswith("https://")
    ]
    hits = Counter(entry["route"] for entry in log)
    # 7 resolves + 4 searches read the index; nothing but the 429 probe repeats.
    assert hits["cspec.index"] == 11
    assert hits["cspec.page.GN003@3.2"] == 2  # PTEN and its repeat
    assert hits["cspec.assertion.GN003"] == 2
    assert hits["cspec.page.GN019@2.1"] == 1
    assert hits["cspec.detail.GN015"] == 1
    assert (
        hits["cspec.page.GN015@1.0"] == 0
    )  # the mtDNA candidate pauses before material
    assert hits["cspec.attachment.GN003.PVS1_DecisionTree"] == 0  # baseline gap (P0-1)
    assert 1 <= hits["gnomad.variant.429"] <= 3  # baseline retry is bounded
    assert hits["gnomad.variant.synthetic-an"] == 2
    assert hits["gnomad.variant.null"] == 1
    assert hits["clinvar.vcv.synthetic-six"] == 2
    assert hits["clinvar.pubmed_esummary.synthetic"] == 1


def test_compact_mode_discloses_truncation_with_a_readable_full_result():
    """A receipt above the server's size limit arrives as preview + file handle.

    POLG's unresolved receipts embed the full GN014 candidate detail (221 KB),
    so over compact stdio they cannot reach the client in one message. The
    disclosure names the limit and the full result is recoverable verbatim.
    """
    replay = _replay()
    disclosures = replay["truncated"]
    assert disclosures, "expected the POLG receipts to be truncated"
    for item in disclosures:
        assert item["total_chars"] > 100_000
        assert "exceeded the 100,000 character limit" in item["note"]
    polg = replay["resolve"]["POLG"]
    assert "_truncated" not in polg and polg["status"] == "success"
    assert replay["search"]["POLG"]["status"] == "success"


async def _direct_script(client, call, execute, listed):
    """Direct (non-compact) mode: the replay tools are registered by name."""
    schemas = {tool.name: tool.inputSchema for tool in listed.tools}
    pten = await call(RESOLVER, PTEN_SCENE)
    two_strong = _evidence(
        _met("PS1", "Strong", "ps1-fixture"), _met("PS3", "Strong", "ps3-fixture")
    )
    receipt = await call(
        CALCULATOR,
        _arguments(PTEN_CONTEXT, _cspec_rule_context(pten, PTEN_PANEL), two_strong),
    )
    return {
        "names": sorted(schemas),
        "schemas": schemas,
        "resolve": pten,
        "calc": receipt,
    }


_DIRECT = None


def _direct():
    global _DIRECT
    if _DIRECT is None:
        state = Path(tempfile.mkdtemp(prefix="acmg-p0-replay-direct-"))
        _DIRECT = _drive(["--include-tools", *REPLAY_TOOLS], _direct_script, state)
    return _DIRECT


def test_direct_mode_registers_the_replay_tools_and_runs_the_same_handoff():
    """With --include-tools the five replay tools are listed and callable by name."""
    direct = _direct()
    assert set(REPLAY_TOOLS) <= set(direct["names"]), direct["names"]
    for name in REPLAY_TOOLS:
        schema = direct["schemas"][name]
        assert schema["type"] == "object", name
        assert schema.get("additionalProperties") is False, name
    assert "gene" in direct["schemas"][RESOLVER]["properties"]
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


# --------------------------------------------------------------------------- #
# Scoped CSpec discovery, material receipts and GN015 scope
# --------------------------------------------------------------------------- #


def test_pten_scene_resolves_the_version_bound_released_cspec():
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
    assert data["candidates"] == []
    assert data["resolution_id"] == "cspec_" + data["material_sha256"]
    assert data["sources"] == {
        "index": f"{CSPEC_API}/svis",
        "api": f"{CSPEC_API}/SequenceVariantInterpretation/id/GN003",
        "official_page": f"{CSPEC}/cspec/ui/svi/doc/GN003?version=3.2",
        "assertion_method": f"{CSPEC}/cspec/SequenceVariantInterpretation/id/135637575",
    }
    assert data["index_provenance"]["etag"] == '"acmg-p0-replay-20261201"'
    assert data["snapshot_reused"] is False


def test_resolved_receipt_is_reproducible_and_reuses_its_snapshot():
    first = _replay()["resolve"]["PTEN"]["data"]
    repeat = _replay()["resolve"]["PTEN_repeat"]["data"]
    assert repeat["snapshot_reused"] is True
    assert repeat["resolution_id"] == first["resolution_id"]
    assert repeat["material_sha256"] == first["material_sha256"]


def test_nuclear_genes_never_see_gn015_but_mtdna_discovers_it():
    replay = _replay()
    # POLG: a nuclear-encoded mitochondrial-disease gene with its own Released
    # specification (GN014). GN015 is filtered before candidates exist.
    polg = replay["resolve"]["POLG"]["data"]
    assert polg["resolution_status"] == "unresolved"
    assert [c["specification_id"] for c in polg["candidates"]] == ["GN014"]
    assert "GN015" not in json.dumps(polg)
    assert "135641398" not in json.dumps(polg)
    # PTEN: bound to GN003; no unbound candidate survives the scope filter.
    assert "GN015" not in json.dumps(replay["resolve"]["PTEN"]["data"])
    for gene in ("PTEN", "POLG"):
        search = replay["search"][gene]
        assert search["status"] == "success", search
        assert search["unresolved_scope_specs"] == [], (
            gene,
            search["unresolved_scope_specs"],
        )
        assert "GN015" not in json.dumps(search)
        assert [entry["specification_id"] for entry in search["data"]] == (
            ["GN003"] if gene == "PTEN" else ["GN014"]
        )
    # MT-ND1: an rCRS gene still discovers the pinned mtDNA rule set as a
    # candidate, and the resolver pauses on it rather than going generic.
    mtdna = replay["resolve"]["MTND1"]["data"]
    assert mtdna["resolution_status"] == "unresolved"
    assert mtdna["reason"] == "a complete MONDO and inheritance scene is required"
    assert [
        (c["specification_id"], [rs["rule_set_id"] for rs in c["rule_sets"]])
        for c in mtdna["candidates"]
    ] == [("GN015", ["135641398"])]
    assert mtdna["candidates"][0]["version"] == "1.0"
    assert "resolution_id" not in mtdna
    mt_search = replay["search"]["MT-ND1"]
    assert mt_search["data"] == []
    assert [
        (c["specification_id"], c["version"], c["rule_set_ids"], c["scope_reason"])
        for c in mt_search["unresolved_scope_specs"]
    ] == [("GN015", "1.0", ["135641398"], "gene_binding_unavailable")]
    assert "do not default to generic rules" in mt_search["note"]


def test_gene_match_with_a_different_disease_never_falls_back_to_generic():
    data = _replay()["resolve"]["PTEN_other_disease"]["data"]
    assert data["resolution_status"] == "unresolved"
    assert data["reason"] == "no rule set matches the requested scene"
    assert [c["specification_id"] for c in data["candidates"]] == ["GN003"]
    assert "resolution_id" not in data


def test_non_cspec_gene_gets_a_generic_receipt_bound_to_its_scene():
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


# --------------------------------------------------------------------------- #
# ClinVar mixed submissions
# --------------------------------------------------------------------------- #


def test_clinvar_mixed_six_submissions_keep_their_types_separate():
    receipt = _replay()["clinvar"]["versioned"]
    assert receipt["status"] == "success", receipt
    data = receipt["data"]
    assert data["vcv_accession"] == SYNTHETIC_VCV
    assert data["total_submissions"] == 6
    assert len(data["submissions"]) == 6
    types = Counter(item["classification_type"] for item in data["submissions"])
    assert types == {"germline": 3, "somatic_clinical_impact": 2, "oncogenicity": 1}
    assert (
        sum(
            1
            for item in data["submissions"]
            if item["contributes_to_aggregate_classification"]
        )
        == 3
    )
    germline = [
        item
        for item in data["submissions"]
        if item["classification_type"] == "germline"
    ]
    assert sorted(item["classification"] for item in germline) == [
        "Likely benign",
        "Pathogenic",
        "Pathogenic",
    ]
    assert {item["scv_accession"] for item in germline} == {
        "SCV99000001.2",
        "SCV99000002.1",
        "SCV99000003.4",
    }
    assert {tuple(item["origins"]) for item in germline} == {
        ("germline",),
        ("de novo",),
    }
    somatic = [
        item
        for item in data["submissions"]
        if item["classification_type"] != "germline"
    ]
    assert all(item["origins"] == ["somatic"] for item in somatic)
    assert (
        data["aggregate_classification"]
        == "Conflicting classifications of pathogenicity"
    )
    assert data["citations_complete"] is True
    assert data["submissions"][0]["citations"] == ["99990002"]  # legacy PMID strings
    assert data["submissions"][0]["citation_details"][0]["title"].startswith(
        "Synthetic"
    )


def test_clinvar_versioned_request_never_falls_back_to_another_version():
    receipt = _replay()["clinvar"]["wrong_version"]
    assert receipt["status"] == "error", receipt
    assert (
        "version mismatch" in receipt["error"]
        and "no fallback was attempted" in receipt["error"]
    )
    assert "data" not in receipt


# --------------------------------------------------------------------------- #
# gnomAD dataset / AN / 429 / no-call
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
    assert by_callset["joint"]["faf95"]["popmax"] == 2e-06
    assert by_callset["genome"]["faf95"]["popmax"] == 0.0
    assert by_callset["genome"]["af"] == 0.0  # covered (AN > 0), no alternate observed
    assert len({item["observation_id"] for item in data["frequency_evidence"]}) == 3


def test_gnomad_persistent_429_is_a_bounded_explicit_failure_never_an_empty_answer():
    receipt = _replay()["gnomad"]["rate_limited"]
    assert receipt["status"] == "error", receipt
    assert receipt["status_code"] == 429
    assert "429" in receipt["error"]
    assert receipt["data"] is None
    assert "frequency_evidence" not in receipt
    attempts = [
        entry for entry in _route_log() if entry["route"] == "gnomad.variant.429"
    ]
    assert 1 <= len(attempts) <= 3


def test_gnomad_lookup_miss_is_not_reported_as_zero():
    receipt = _replay()["gnomad"]["absent"]
    assert receipt["status"] == "error", receipt
    assert receipt["data"] is None
    assert "frequency_evidence" not in receipt


def test_gnomad_other_dataset_is_not_relabelled_as_v4_1():
    receipt = _replay()["gnomad"]["other_dataset"]
    assert receipt["status"] == "success", receipt
    for item in receipt["data"]["frequency_evidence"]:
        assert item["dataset"] == "gnomad_r2_1"
        assert (
            item["dataset_release"] is None
        )  # explicit unknown at baseline, never "4.1"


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
    assert "total_score" not in data  # the table classifies; it issues no points
    assert "point_contributions" not in data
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
    assert numeric["method"]["strength_points"] == {
        "Supporting": 1,
        "Moderate": 2,
        "Strong": 4,
        "VeryStrong": 8,
    }
    assert numeric["method"]["thresholds"]["likely_pathogenic"] == "6 to 9"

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

    # The same evidence, two combination methods, two different answers:
    # the official table is stronger for two Strong and weaker for
    # Very Strong + Moderate. A numeric fallback is not equivalent.
    assert {data["classification"], numeric["classification"]} == {
        "Pathogenic",
        "Likely Pathogenic",
    }
    assert {official_lp["classification"], numeric_p["classification"]} == {
        "Pathogenic",
        "Likely Pathogenic",
    }
    assert data["classification"] == numeric_p["classification"]
    assert official_lp["classification"] == numeric["classification"]


def test_self_declared_numeric_method_on_a_cspec_scene_is_refused():
    receipt = _replay()["calc"]["self_declared_tavtigian_on_cspec_scene"]
    data = receipt["data"]
    assert data["classification_status"] == "needs_review"
    assert data["classification"] is None
    assert _reasons(receipt) == ["unsupported_combination_method"]
    assert "total_score" not in data


def test_generic_method_cannot_be_attached_to_a_resolved_cspec_receipt():
    receipt = _replay()["calc"]["generic_with_cspec_receipt"]
    assert receipt["data"]["classification_status"] == "needs_review"
    assert _reasons(receipt) == ["unsupported_combination_method"]


def test_official_mutual_exclusion_pauses_instead_of_scoring():
    receipt = _replay()["calc"]["official_ps4_pp4_exclusion"]
    data = receipt["data"]
    assert data["classification_status"] == "needs_review"
    assert data["classification"] is None
    assert _reasons(receipt) == ["mutually_exclusive_criteria"]
    assert data["review_reasons"][0]["source_url"].endswith("#criterion-PS4")
    assert "total_score" not in data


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
        assert receipt["status"] == "success", receipt
        data = receipt["data"]
        assert data["classification_status"] == "needs_review", key
        assert data["classification"] is None, key
        assert "total_score" not in data, key
        return _reasons(receipt)

    assert paused("released_without_resolution") == ["cspec_resolution_missing"]
    assert paused("unknown_resolution") == ["cspec_resolution_unavailable"]
    assert paused("incomplete_material") == ["incomplete_specification_material"]
    assert paused("unresolved_scope") == ["cspec_applicability_unresolved"]
    # Baseline gap (CSpec P0-1): the frequency rule text is not yet extracted
    # from the official material, so a met PM2 under GN003 pauses instead of
    # being scored. Re-bound to a verified rule evaluation once that lands.
    assert paused("official_pm2_with_observation") == ["frequency_rule_unresolved"]


def test_mismatched_material_pauses_with_a_named_reason():
    calc = _replay()["calc"]

    def paused(key):
        data = calc[key]["data"]
        assert data["classification_status"] == "needs_review", key
        assert data["classification"] is None, key
        return _reasons(calc[key])

    # Page URL spelling "3.2.0" is not the index/API version "3.2".
    assert paused("specification_version_mismatch") == [
        "cspec_resolution_binding_mismatch"
    ]
    assert paused("scene_binding_mismatch") == ["cspec_scene_binding_mismatch"]
    # Baseline ordering (CSpec P0-1): the frequency RULE is resolved before any
    # observation is looked at, so a wrong-variant observation also pauses here
    # as frequency_rule_unresolved. Re-bound once rule material is extracted.
    assert paused("observation_variant_mismatch") == ["frequency_rule_unresolved"]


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
    receipt = calc["generic_tsc2_with_receipt"]
    data = receipt["data"]
    assert (
        data["classification_status"],
        data["classification"],
        data["total_score"],
    ) == (
        "computed",
        "VUS",
        5.99,
    )
    assert data["method"]["name"] == "tavtigian2020"
    assert data["resolution"]["resolution_status"] == "no_applicable_spec"
    assert data["resolution"]["combination_method"] == "tavtigian2020"
    assert data["resolution"]["spec_id"] is None
    assert data["resolution"]["current_index_reconfirmed"] is True
    assert data["resolution"]["sources"]["index"] == f"{CSPEC_API}/svis"
    legacy = calc["generic_without_receipt"]["data"]
    assert legacy["classification"] == "VUS" and legacy["total_score"] == 1
    assert "resolution" not in legacy


# --------------------------------------------------------------------------- #
# Output shape: summary with traceable provenance
# --------------------------------------------------------------------------- #


def test_summary_leads_with_outcome_method_version_and_keeps_provenance():
    calc = _replay()["calc"]
    summary = calc["official_two_strong"]["data"]
    full = calc["official_full"]["data"]
    for key, value in summary.items():
        assert full[key] == value, key
    assert set(summary) == {
        "classification_status",
        "classification",
        "method",
        "resolution",
        "combination_matches",
        "strength_overrides",
        "frequency_validations",
    }
    assert summary["frequency_validations"] == []  # no met BA1/BS1/PM2 in this handoff
    assert set(full) >= set(summary) | {"variant_context", "rule_context", "evidence"}
    assert len(full["evidence"]) == 28
    assert full["rule_context"]["response_mode"] == "full"
    assert "response_mode" not in summary["resolution"]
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
    assert (
        resolution["sources"]["official_page"]
        == f"{CSPEC}/cspec/ui/svi/doc/GN003?version=3.2"
    )
    assert (
        resolution["historical"] is False
        and resolution["current_index_reconfirmed"] is True
    )
    generic_summary = calc["generic_tsc2_with_receipt"]["data"]
    generic_full = calc["generic_tsc2_full"]["data"]
    for key, value in generic_summary.items():
        assert generic_full[key] == value, key
    assert set(generic_summary) == {
        "classification_status",
        "classification",
        "method",
        "resolution",
        "total_score",
        "pathogenic_points",
        "benign_points",
        "ba1_standalone",
    }
    assert (
        generic_summary["pathogenic_points"] == 5.99
        and generic_summary["benign_points"] == 0
    )
    assert "evidence" not in generic_summary and len(generic_full["evidence"]) == 28
