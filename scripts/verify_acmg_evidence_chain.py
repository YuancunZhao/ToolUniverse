"""Release checks for the ACMG evidence chain. Fixtures are synthetic, never clinical."""

import argparse
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

CASES = [
    (
        "FLNA",
        "NM_001456.4:c.666del",
        "X-154367694-TA-T",
        "MONDO:0020341",
        "HP:0001410",
        "VeryStrong",
        9,
        "Likely Pathogenic",
    ),
    (
        "ARID1B",
        "NM_020732.3:c.6149del",
        "6-157207289-GA-G",
        "MONDO:0007617",
        "HP:0000006",
        "Supporting",
        2,
        "VUS",
    ),
    (
        "ATP1A3",
        "NM_152296.4:c.2542+1G>C",
        "19-41970184-C-G",
        "MONDO:0013900",
        "HP:0000006",
        "VeryStrong",
        9,
        "Likely Pathogenic",
    ),
]
RESOLVE = "ClinGen_resolve_cspec"
CALC = "ACMG_calculate_classification"
GNOMAD = "gnomad_get_variant_populations"
MYVARIANT = "MyVariant_query_variants"
PUBMED = "PubMed_search_articles"
DOSAGE = "ClinGen_search_dosage_sensitivity"
QUERY = "ATP1A3 truncating variant loss-of-function phenotype"
REQUIRED = {
    CALC,
    RESOLVE,
    GNOMAD,
    MYVARIANT,
    PUBMED,
    DOSAGE,
    "ACMG_recalculate_classification",
    "gnomad_get_site_allele_number",
    "ClinVar_search_variants",
}


def check(ok, detail):
    if not ok:
        raise RuntimeError(str(detail)[:1400])


def isolate(root):
    for key, folder in (
        ("CACHE_DIR", "cache"),
        ("CSPEC_RUNTIME_DIR", "cspec"),
        ("FREQUENCY_OBSERVATION_DIR", "freq"),
    ):
        os.environ["TOOLUNIVERSE_" + key] = str(Path(root) / folder)


def run(tu, name, **args):
    return tu.run_one_function({"name": name, "arguments": args})


def receipt(tu, case):
    gene, _, _, mondo, hp, *_ = case
    r = run(
        tu, RESOLVE, gene=gene, mondo_id=mondo, inheritance_id=hp, include_receipt=True
    )
    d = r.get("data") or {}
    check(
        d.get("resolution_status") in ("no_applicable_spec", "resolved")
        and d.get("current_index_reconfirmed")
        and d.get("resolution_receipt"),
        r,
    )
    check(
        (gene, mondo, hp)
        == tuple(d["scene"][k] for k in ("gene", "mondo_id", "inheritance_id")),
        "scene changed",
    )
    return d


def synthetic_request(case, resolution):
    from tooluniverse.clinical_calculators_tool import _ACMG_CRITERIA
    from tooluniverse.frequency_evidence import store_frequency_observation

    gene, hgvs, genomic, mondo, hp, strength, *_ = case
    check(
        resolution["resolution_status"] == "no_applicable_spec",
        "unexpected rule set in fixture",
    )
    records = {
        c: dict(
            criterion=c,
            status="not_assessed",
            strength=None,
            rationale="",
            source_refs=[],
            rule_refs=[],
            evidence_ids=[],
        )
        for c in sorted(_ACMG_CRITERIA)
    }
    oid = store_frequency_observation(
        dict(
            variant_id=genomic,
            reference_genome="GRCh38",
            dataset="gnomad_r4",
            dataset_release="4.1",
            callset="joint",
            ac=0,
            an=100000,
            af=0.0,
            filters=[],
            source={"api_url": "https://fixture.invalid/", "synthetic": True},
        )
    )
    for code, level, kind, obs in [
        (
            "PVS1",
            strength,
            "intron_retention" if gene == "ATP1A3" else "frameshift",
            "fixture-lof-" + gene,
        ),
        ("PM2", "Supporting", "frequency", oid),
    ]:
        records[code].update(
            status="met",
            strength=level,
            rationale="Synthetic regression assumption only",
            source_refs=["fixture:" + kind],
            rule_refs=["SVI"],
            evidence_ids=[obs],
            source_facts=[
                dict(
                    source_id="fixture:" + kind,
                    subject_id="fixture:" + gene,
                    observation_type=kind,
                    observation_id=obs,
                )
            ],
        )
    records["PM2"]["frequency_observation_ids"] = [oid]
    if gene == "ATP1A3":
        records["PVS1"]["assay_type"] = "rna_splicing"
        records["PS3"].update(
            status="not_met", rationale="No independent protein assay"
        )
    return dict(
        variant_context=dict(
            gene=gene,
            variant=hgvs,
            genomic_id=genomic,
            reference_genome="GRCh38",
            disease=mondo,
            inheritance_mode=hp,
        ),
        rule_context=dict(
            cspec_lookup_status="no_released_spec",
            specification=None,
            applicable_rules_complete=True,
            combination_method=resolution["combination_method"],
            resolution_id=resolution["resolution_id"],
            response_mode="summary",
        ),
        evidence=list(records.values()),
        blocking_issues=[],
    )


def score(tu, req, case):
    result = run(tu, CALC, **req)
    d = result.get("data") or {}
    check(
        d.get("classification_status") == "computed"
        and (d.get("total_score"), d.get("classification")) == case[-2:],
        result,
    )
    check(
        not any(x.get("criterion") == "PS3" for x in d.get("point_contributions", [])),
        d,
    )
    return dict(
        gene=case[0], score=d["total_score"], classification=d["classification"]
    )


def negative(tu, req, marker):
    r = run(tu, CALC, **req)
    d = r.get("data") or {}
    check(
        d.get("classification") is None
        and d.get("total_score") is None
        and marker.lower() in json.dumps(r).lower(),
        r,
    )
    return marker


def offline(tu, selected, child):
    from tooluniverse.clingen_tool import ClinGenTool

    # Mock only the public index, exercise the registered resolver and calculator.
    with (
        patch.object(
            ClinGenTool,
            "_search_cspec",
            return_value={
                "status": "success",
                "data": [],
                "index_provenance": {"fixture": True},
            },
        ),
        patch(
            "requests.sessions.Session.request",
            side_effect=AssertionError("offline run attempted HTTP"),
        ),
    ):
        if child:
            inbound = json.load(sys.stdin)
            return [score(tu, p, c) for p, c in zip(inbound, CASES, strict=True)]
        out = {"synthetic": True}
        if not selected.intersection("ABCD"):
            return out
        pairs = [(case, receipt(tu, case)) for case in CASES]
        requests = [synthetic_request(*pair) for pair in pairs]
        if "A" in selected:
            out["A"] = [score(tu, p, c) for p, c in zip(requests, CASES, strict=True)]
            for portable in (False, True):
                payload = copy.deepcopy(requests)
                env = os.environ.copy()
                if portable:
                    env["TOOLUNIVERSE_CSPEC_RUNTIME_DIR"] += "-independent"
                    for p, (_, d) in zip(payload, pairs, strict=True):
                        p["rule_context"].pop("resolution_id")
                        p["rule_context"]["resolution_receipt"] = d[
                            "resolution_receipt"
                        ]
                proc = subprocess.run(
                    [sys.executable, __file__, "--child"],
                    input=json.dumps(payload),
                    text=True,
                    capture_output=True,
                    env=env,
                    timeout=120,
                )
                check(proc.returncode == 0, proc.stderr[-1400:] or proc.stdout)
                check(
                    json.loads(proc.stdout.strip().splitlines()[-1]) == out["A"],
                    proc.stdout,
                )
                out["portable" if portable else "shared"] = "passed"
        for key, criterion, marker in [
            ("B", "PS3", "invalid_assay_criterion"),
            ("C", "PM4", "duplicate_scoring_facts"),
        ]:
            if key in selected:
                bad = copy.deepcopy(requests[-1 if key == "B" else 0])
                records = {e["criterion"]: e for e in bad["evidence"]}
                records[criterion].update(
                    dict(
                        records["PVS1"],
                        criterion=criterion,
                        strength="Supporting",
                        evidence_ids=["different-id"],
                    )
                )
                out[key] = negative(tu, bad, marker)
        if "D" in selected:
            bad = copy.deepcopy(requests[0])
            bad["rule_context"]["resolution_id"] = None
            out["D"] = negative(tu, bad, "cspec_resolution_missing")
            with patch.object(
                ClinGenTool,
                "_search_cspec",
                return_value={
                    "status": "error",
                    "error": "SSL: UNEXPECTED_EOF_WHILE_READING",
                },
            ):
                failure = run(
                    tu,
                    RESOLVE,
                    gene="FLNA",
                    mondo_id=CASES[0][3],
                    inheritance_id=CASES[0][4],
                )
                check(
                    failure.get("data", {}).get("resolution_status") == "lookup_failed"
                    and failure["data"].get("degraded") is True
                    and failure["data"].get("classification") is None,
                    failure,
                )
            with patch.dict(
                os.environ,
                {
                    "TOOLUNIVERSE_CSPEC_RUNTIME_DIR": str(
                        Path(__file__).resolve() / "unwritable"
                    )
                },
            ):
                failure = run(
                    tu,
                    RESOLVE,
                    gene="FLNA",
                    mondo_id=CASES[0][3],
                    inheritance_id=CASES[0][4],
                )
                check(
                    failure.get("error_code") == "cspec_cache_unwritable"
                    and failure.get("degraded") is True
                    and failure.get("classification") is None,
                    failure,
                )
        return out


def entrypoints(tu):
    import asyncio
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from tooluniverse.cli import _tool_contract_sha256

    cli = os.environ.get("VERIFY_TU_CLI", str(Path(sys.executable).parent / "tu"))
    server = os.environ.get(
        "VERIFY_TU_MCP", str(Path(sys.executable).parent / "tooluniverse-smcp-stdio")
    )
    proc = subprocess.run(
        [cli, "tools", "--json"], capture_output=True, text=True, timeout=120
    )
    check(proc.returncode == 0, proc.stderr)
    manifest = json.loads(proc.stdout)
    registered = {item["name"]: item["contract_sha256"] for item in manifest["tools"]}
    local = {k: _tool_contract_sha256(v) for k, v in tu.all_tool_dict.items()}
    check(
        registered == local,
        {
            "different_cli_tools": [
                k
                for k in registered.keys() | local.keys()
                if registered.get(k) != local.get(k)
            ][:25]
        },
    )

    async def compact():
        params = StdioServerParameters(
            command=server,
            args=["--compact-mode"],
            env={
                k: v
                for k, v in os.environ.items()
                if k.startswith("TOOLUNIVERSE_") or k in ("PATH", "PYTHONPATH")
            },
        )
        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as client,
        ):
            await client.initialize()
            for name in sorted(REQUIRED):
                result = await client.call_tool(
                    "get_tool_info", {"tool_names": name, "detail_level": "full"}
                )
                data = json.loads(result.content[0].text)
                if data.get("_truncated"):
                    data = json.loads(Path(data["_full_result_file"]).read_text())
                schema = data.get("parameter", {})
                for key, prop in schema.get("properties", {}).items():
                    if isinstance(prop, dict) and isinstance(
                        prop.get("required"), bool
                    ):
                        check(
                            prop.pop("required") == (key in schema.get("required", [])),
                            (name, key),
                        )
                check(
                    data.get("name") == name
                    and _tool_contract_sha256(data) == local[name],
                    {"mcp_mismatch": name, "keys": list(data)},
                )

    asyncio.run(asyncio.wait_for(compact(), 120))
    return dict(
        runtime=manifest["runtime"]["tooluniverse_version"],
        module_file=manifest["runtime"]["module_file"],
        cli=cli,
        server=server,
        tools=len(local),
        manifest_sha256=manifest["manifest_sha256"],
        mcp_verified=sorted(REQUIRED),
    )


def run_tests(key):
    root = Path(__file__).resolve().parents[1]
    patterns = {
        "E": ["test_*lookup_reliability*.py", "test_dsh_frequency_integrity.py"],
        "F": ["test_pubmed_query_mode_and_overconstraint.py"],
        "G": [
            "test_clingen_dosage_curation_status.py",
            "test_cli_tool_manifest.py",
            "test_acmg_dsh_reliability.py",
            "test_cspec_runtime_cache_dir.py",
            "test_cspec_runtime_lookup_retry.py",
            "test_cspec_runtime_receipt.py",
        ],
    }
    files = []
    for pattern in patterns[key]:
        matches = sorted((root / "tests/unit").glob(pattern))
        check(matches, f"Missing test {pattern}")
        files.extend(matches)
    subprocess.run(
        [
            os.environ.get("TU_TEST_PYTHON", sys.executable),
            "-m",
            "pytest",
            "-o",
            "addopts=",
            "-q",
            *map(str, files),
        ],
        cwd=root,
        stdout=sys.stderr,
        check=True,
    )


def live(tu, selected):
    out = {"live": True}
    if "A" in selected:
        out["CSpec"] = {
            case[0]: receipt(tu, case)["resolution_status"] for case in CASES
        }
    if "E" in selected:
        g = run(tu, GNOMAD, variant_id="1-169549811-C-T", dataset="gnomad_r4")
        check(
            (g.get("data") or {}).get("variant_id") == "1-169549811-C-T"
            and g.get("lookup_status") == "found"
            and (g.get("self_test") or {}).get("passed") is True,
            g,
        )
        m = run(
            tu,
            MYVARIANT,
            query="dbsnp.rsid:rs1801133",
            assembly="hg38",
            size=10,
            fields="dbsnp.rsid",
        )
        check(
            any(
                h.get("_id") == "chr1:g.11796321G>A"
                for h in (m.get("data") or {}).get("hits", [])
            ),
            m,
        )
        check(
            m.get("lookup_status") == "found"
            and (m.get("self_test") or {}).get("passed") is True,
            m,
        )
        out["E"] = {"gnomAD": "rs6025", "MyVariant": "chr1:g.11796321G>A"}
    if "F" in selected:
        p = run(tu, PUBMED, query=QUERY, limit=1)
        md = p.get("metadata") or {}
        check(
            p.get("status") == "success"
            and "executed_query" in md
            and (md.get("total", 0) > 0 or md.get("possible_overconstraint")),
            p,
        )
        out["F"] = md
    if "G" in selected:
        d = run(tu, DOSAGE, gene="ATP1A3")
        check(d.get("curation_status") in ("has_entry", "no_entry"), d)
        out["dosage"] = d["curation_status"]
    return out


def timed_429():
    """Use the real backoff clock with a local HTTP 429 fixture."""
    import time

    from requests import Response
    from tooluniverse.gnomad_tool import gnomADGetVariantPopulations

    tool = gnomADGetVariantPopulations({"name": GNOMAD, "fields": {}})

    def limited(*args, **kwargs):
        response = Response()
        response.status_code = 429
        response._content = b"Too Many Requests"
        response.url = "https://fixture.invalid"
        return response

    start = time.monotonic()
    with patch.object(tool, "_post", side_effect=limited):
        result = tool.run({"variant_id": "1-100-A-T", "dataset": "gnomad_r4"})
    elapsed = time.monotonic() - start
    check(
        result.get("lookup_status") == "rate_limited"
        and result["retry"]["waited_seconds"] >= 30
        and elapsed >= 30,
        result,
    )
    return dict(elapsed=elapsed, status=result["lookup_status"], retry=result["retry"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--offline", action="store_true")
    mode.add_argument("--live", action="store_true")
    mode.add_argument("--entrypoints", action="store_true")
    mode.add_argument("--timed-429", action="store_true", help="Real clock, mock HTTP")
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--json", action="store_true", help="Output is always JSON")
    choose = parser.add_mutually_exclusive_group()
    choose.add_argument("--all", action="store_true")
    choose.add_argument("--case", help="Comma-separated case letters")
    args = parser.parse_args()
    selected = (
        set(args.case.upper().split(","))
        if args.case
        else set("AEFG" if args.live else "ABCDEFG")
    )
    check(selected <= set("AEFG" if args.live else "ABCDEFG"), "Invalid case for mode")
    with tempfile.TemporaryDirectory(prefix="tu-evidence-") as root:
        if not args.child:
            isolate(root)
        if args.timed_429:
            print(json.dumps(timed_429()))
            return
        from tooluniverse import ToolUniverse
        from tooluniverse.logging_config import setup_logging

        # The constructor can load a local workspace profile before load_tools().
        setup_logging("WARNING")
        tu = ToolUniverse()
        tu.load_tools()
        check(REQUIRED <= set(tu.all_tool_dict), str(REQUIRED - set(tu.all_tool_dict)))
        if args.entrypoints:
            out = entrypoints(tu)
        elif args.live:
            out = live(tu, selected)
        else:
            out = offline(tu, selected, args.child)
            if not args.child:
                for key in sorted(selected & set("EFG")):
                    run_tests(key)
                    out[key] = "passed"
        print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
