"""Release checks for the ACMG evidence chain. Fixtures are synthetic, never clinical."""

import argparse
import copy
import json
import os
from pathlib import Path
import re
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
WORKFLOW_INFO = "ACMG_get_workflow_info"
PREPARE = "ACMG_prepare_evidence"
VALIDATE = "ACMG_validate_evidence"
ASSESS = "ACMG_assess_population_frequency"
DSH3_TOOLS = {WORKFLOW_INFO, PREPARE, VALIDATE, ASSESS}
DSH3_CONTRACT = 3
DSH3_CAPABILITIES = {
    "population_frequency_receipt_v1",
    "evidence_prepare_v1",
    "evidence_preflight_v1",
    "summary_point_contributions",
}
# The synthetic scene that tests/unit/test_acmg_dsh3_workflow.py also uses.
RELA = (
    "RELA",
    "NM_021975.4:c.1515_1516del",
    "11-65431321-TCG-T",
    "MONDO:0032659",
    "HP:0000006",
)
RETIRED = {"PP5", "BP6"}
ACMG_CODES = [
    f"{prefix}{number}"
    for prefix, count in (
        ("PVS", 1),
        ("PS", 4),
        ("PM", 6),
        ("PP", 5),
        ("BA", 1),
        ("BS", 4),
        ("BP", 7),
    )
    for number in range(1, count + 1)
]
# Bundled draft policies speak only in simulation mode. Each row is the PM2
# outcome, its strength, and the score that explicit synthetic evidence earns.
DRAFTS = {
    "lab.ad.strict": ("not_met", None, 5, "VUS"),
    "lab.ad.reduced_penetrance": ("met", "Supporting", 6, "Likely Pathogenic"),
}
LEGACY = ("met", "Supporting", 6, "Likely Pathogenic")
TEST_GROUPS = {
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
    "I": ["test_acmg_dsh3*.py"],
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


def skipped(reason):
    return "skipped: " + reason


def gated(info, action):
    """Run a contract-3 case, or record why the serving backend cannot."""
    if not info["dsh3"]:
        return skipped(info["reason"])
    return action()


def offline_env():
    """Environment for child processes: no route off this machine.

    The in-process HTTP block does not reach the CLI and MCP servers, so their
    traffic goes to a closed local port instead. Loopback stays direct for
    tests that start a fixture server of their own.
    """
    env = os.environ.copy()
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        env[key] = "http://127.0.0.1:9"
    env["NO_PROXY"] = env["no_proxy"] = "localhost,127.0.0.1,::1"
    return env


def project_version(text):
    """[project].version of a pyproject document."""
    try:
        import tomllib
    except ImportError:
        table = re.search(r"(?ms)^\[project\]\s*\n(.*?)(?=^\[|\Z)", text)
        found = re.search(r"""(?m)^\s*version\s*=\s*["']([^"']+)["']""", table[1])
        return found[1]
    return tomllib.loads(text)["project"]["version"]


def checkout_version():
    """Version declared by the checkout this script was run from."""
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    check(pyproject.is_file(), f"{pyproject} is missing; pass --expect-version")
    return project_version(pyproject.read_text(encoding="utf-8"))


def selected_cases(case, live, sensitivity):
    letters = "AEFG" if live else "ABCDEFGHIS"
    selected = (
        set(case.upper().split(",")) if case else set("AEFG" if live else "ABCDEFGHI")
    )
    chosen = selected | ({"S"} if sensitivity else set())
    check(chosen <= set(letters), "Invalid case for mode")
    return chosen


def contract(tu, expected):
    """What the serving backend declares about itself via ACMG_get_workflow_info."""
    import tooluniverse

    info = {
        "tooluniverse_version": tooluniverse.__version__,
        "expected_version": expected,
        "module_file": tooluniverse.__file__,
        "workflow_contract": None,
        "dsh3": False,
        "reason": (
            f"{WORKFLOW_INFO} is not registered: the backend predates workflow "
            f"contract {DSH3_CONTRACT}"
        ),
    }
    if WORKFLOW_INFO not in tu.all_tool_dict:
        return info
    r = run(tu, WORKFLOW_INFO)
    d = r.get("data") or {}
    check(
        r.get("status") == "success" and d.get("workflow_contract") == DSH3_CONTRACT,
        {"workflow_info": r, "expected_contract": DSH3_CONTRACT},
    )
    check(
        d.get("tooluniverse_version") == tooluniverse.__version__ == expected,
        {
            "reported": d.get("tooluniverse_version"),
            "running": tooluniverse.__version__,
            "expected": expected,
        },
    )
    return dict(
        info,
        workflow_contract=d["workflow_contract"],
        dsh3=True,
        capabilities=d.get("capabilities") or [],
        reason=None,
    )


def require_dsh3(info):
    """Under --require-dsh3 an older backend is a failure, not a skip."""
    check(info["dsh3"], info.get("reason"))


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
            # A synthetic rare detection exercises scoring without inferring
            # indel callability from a zero. Absence has its own paired tests.
            ac=1,
            an=1600000,
            af=1 / 1600000,
            filters=[],
            source={
                "api_url": "https://gnomad.broadinstitute.org/api",
                "synthetic": True,
            },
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


def dsh3_tools(tu, info):
    """Registered contract of the four workflow tools."""
    local = tu.all_tool_dict
    check(DSH3_TOOLS <= set(local), f"Unregistered: {sorted(DSH3_TOOLS - set(local))}")
    check(
        DSH3_CAPABILITIES <= set(info["capabilities"]),
        f"Undeclared: {sorted(DSH3_CAPABILITIES - set(info['capabilities']))}",
    )
    schema = {name: local[name]["parameter"] for name in DSH3_TOOLS}
    props = {name: set(p.get("properties") or {}) for name, p in schema.items()}
    required = {name: set(p.get("required") or []) for name, p in schema.items()}
    # Either a stored snapshot or a portable receipt must satisfy the binding.
    binding = {
        name: [
            {k for k in option.get("required") or []} for option in p.get("anyOf") or []
        ]
        for name, p in schema.items()
        if name != WORKFLOW_INFO
    }
    check(
        not required[WORKFLOW_INFO] and not props[WORKFLOW_INFO], schema[WORKFLOW_INFO]
    )
    check(
        {"variant"} <= required[PREPARE]
        and {
            "variant",
            "genomic_id",
            "reference_genome",
            "resolution_id",
            "resolution_receipt",
        }
        <= props[PREPARE]
        and all(
            option in binding[PREPARE]
            for option in ({"resolution_id"}, {"resolution_receipt"})
        ),
        schema[PREPARE],
    )
    check(
        not required[VALIDATE]
        and {
            "request",
            "variant_context",
            "rule_context",
            "evidence",
            "blocking_issues",
        }
        <= props[VALIDATE],
        schema[VALIDATE],
    )
    check(
        {"variant_context", "frequency_observation_ids"} <= required[ASSESS]
        and {
            "variant_context",
            "resolution_id",
            "resolution_receipt",
            "frequency_observation_ids",
            "criteria",
            "policy_ref",
            "mode",
        }
        <= props[ASSESS]
        and all(
            option in binding[ASSESS]
            for option in ({"resolution_id"}, {"resolution_receipt"})
        ),
        schema[ASSESS],
    )
    p = schema[ASSESS]["properties"]
    check(
        p["policy_ref"].get("required") == ["policy_id", "version"]
        and set(p["policy_ref"].get("properties") or {}) == {"policy_id", "version"}
        and p["mode"].get("default") == "formal"
        and set(p["mode"].get("enum") or []) == {"formal", "simulation"}
        and p["criteria"].get("default") == ["PM2"]
        and set(p["criteria"]["items"].get("enum") or []) == {"PM2", "BA1", "BS1"}
        and {
            "variant",
            "gene",
            "disease",
            "inheritance_mode",
            "genomic_id",
            "reference_genome",
        }
        <= set(p["variant_context"].get("required") or []),
        p,
    )
    return dict(
        capabilities=info["capabilities"],
        assess={k: p[k] for k in ("criteria", "mode", "policy_ref")},
    )


def worksheet(tu, resolution, **binding):
    """The blank 28-criterion worksheet ACMG_prepare_evidence builds for RELA."""
    r = run(
        tu,
        PREPARE,
        variant=RELA[1],
        genomic_id=RELA[2],
        reference_genome="GRCh38",
        **binding,
    )
    d = r.get("data") or {}
    check(
        r.get("status") == "success"
        and d.get("classification") is None
        and "request" in d,
        r,
    )
    return d["request"]


def met(request, code, strength, observation_id=None):
    """Explicit synthetic evidence for one criterion. Never a policy receipt."""
    row = next(r for r in request["evidence"] if r["criterion"] == code)
    row.update(
        status="met",
        strength=strength,
        rationale=f"Synthetic evidence for {code}",
        source_refs=["synthetic:fixture"],
        rule_refs=["synthetic:rule"],
        evidence_ids=[f"obs:{code}"],
        source_facts=[
            dict(
                source_id="synthetic:fixture",
                subject_id="synthetic:subject",
                observation_type="fixture",
                observation_id=f"observation:{code}",
            )
        ],
    )
    if observation_id:
        row["frequency_observation_ids"] = [observation_id]


def preflight(tu, request):
    """ACMG_validate_evidence answers without ever issuing points or a class."""
    r = run(tu, VALIDATE, request=request)
    d = r.get("data") or {}
    check(
        r.get("status") == "success"
        and d.get("classification") is None
        and "point_contributions" not in d,
        r,
    )
    return d


def dsh3_workflow(tu, resolution):
    """Template, preflight and calculator agree on one synthetic scene."""
    gene, hgvs, genomic, mondo, hp = RELA
    rid = resolution["resolution_id"]
    template = worksheet(tu, resolution, resolution_id=rid)
    portable = copy.deepcopy(
        worksheet(tu, resolution, resolution_receipt=resolution["resolution_receipt"])
    )
    check(
        portable["rule_context"].pop("resolution_receipt")
        == resolution["resolution_receipt"],
        portable,
    )
    check(portable == template, "receipt-bound template differs from snapshot-bound")
    vc, rc = template["variant_context"], template["rule_context"]
    check(
        vc.get("variant") == hgvs
        and vc.get("genomic_id") == genomic
        and vc.get("reference_genome") == "GRCh38"
        and {k: vc.get(k) for k in ("gene", "disease", "inheritance_mode")}
        == {"gene": gene, "disease": mondo, "inheritance_mode": hp},
        {"variant_context": vc},
    )
    check(
        rc.get("cspec_lookup_status") == "no_released_spec"
        and rc.get("specification") is None
        and rc.get("applicable_rules_complete") is False
        and rc.get("combination_method") == resolution["combination_method"]
        and rc.get("resolution_id") == rid
        and rc.get("response_mode") == "summary",
        rc,
    )
    rows = template["evidence"]
    check(
        len(rows) == 28
        and {row["criterion"] for row in rows} == set(ACMG_CODES)
        and template.get("blocking_issues") == []
        and all(
            row.get("strength") is None
            and row.get("status")
            == ("deprecated" if row["criterion"] in RETIRED else "not_assessed")
            and not row.get("evidence_ids")
            for row in rows
        ),
        rows,
    )

    fresh = preflight(tu, template)
    check(
        fresh.get("ready") is False
        and fresh.get("errors") == []
        and fresh.get("review_reasons"),
        fresh,
    )
    filled = copy.deepcopy(template)
    filled["rule_context"]["applicable_rules_complete"] = True
    met(filled, "PVS1", "Strong")
    met(filled, "PS2", "Supporting")
    ready = preflight(tu, filled)
    check(
        ready.get("ready") is True
        and ready.get("errors") == []
        and ready.get("review_reasons") == [],
        ready,
    )
    computed = run(tu, CALC, **filled).get("data") or {}
    check(
        computed.get("classification_status") == "computed"
        and (computed.get("total_score"), computed.get("classification")) == (5, "VUS"),
        computed,
    )

    wrong = copy.deepcopy(filled)
    wrong["variant_context"]["disease"] = "AIFBL3"
    d = preflight(tu, wrong)
    check(
        d.get("ready") is False
        and any(
            e.get("path") == "variant_context.disease" and e.get("expected") == mondo
            for e in d.get("errors") or []
        ),
        d,
    )
    broken = copy.deepcopy(filled)
    broken["variant_context"]["reference_genome"] = "wrong"
    broken["rule_context"]["combination_method"] = 4
    paths = {e.get("path") for e in preflight(tu, broken).get("errors") or []}
    check(
        {"variant_context.reference_genome", "rule_context.combination_method"}
        <= paths,
        sorted(paths),
    )
    return dict(
        scene={"gene": gene, "disease": mondo, "inheritance_mode": hp},
        template={"criteria": 28, "deprecated": sorted(RETIRED)},
        preflight={"empty": "not ready", "filled": "ready"},
        calculator={"score": 5, "classification": "VUS"},
        scene_error="variant_context.disease",
        schema_errors=sorted(paths),
    )


def schema_error_request():
    """A worksheet with two schema faults; it fails before any snapshot is read."""
    return dict(
        variant_context=dict(
            variant=RELA[1],
            gene=RELA[0],
            disease=RELA[3],
            inheritance_mode=RELA[4],
            genomic_id=RELA[2],
            reference_genome="wrong",
        ),
        rule_context=dict(
            cspec_lookup_status="no_released_spec",
            specification=None,
            applicable_rules_complete=True,
            combination_method=4,
            resolution_id="cspec_" + "0" * 64,
            response_mode="summary",
        ),
        evidence=[
            dict(
                criterion=c,
                status="not_assessed",
                strength=None,
                rationale="",
                source_refs=[],
                rule_refs=[],
                evidence_ids=[],
            )
            for c in ACMG_CODES
        ],
        blocking_issues=[],
    )


def observation(request):
    """Store a gnomAD-shaped observation that was never fetched: fixture counts."""
    from tooluniverse.frequency_evidence import store_frequency_observation

    return store_frequency_observation(
        dict(
            source={"api_url": "https://gnomad.broadinstitute.org/api"},
            variant_id=request["variant_context"]["genomic_id"],
            reference_genome="GRCh38",
            dataset="gnomad_r4",
            dataset_release="4.1",
            callset="joint",
            ac=10,
            an=1605300,
            af=10 / 1605300,
            filters=[],
            faf95={"popmax": 4.3e-6},
            homozygote_count=0,
        )
    )


def sensitivity(tu, resolution):
    """RELA policy sensitivity on synthetic evidence. No simulation receipt is scored."""
    template = worksheet(tu, resolution, resolution_id=resolution["resolution_id"])
    base = copy.deepcopy(template)
    base["rule_context"]["applicable_rules_complete"] = True
    met(base, "PVS1", "Strong")
    met(base, "PS2", "Supporting")
    oid = observation(base)
    arguments = dict(
        variant_context=base["variant_context"],
        resolution_id=resolution["resolution_id"],
        frequency_observation_ids=[oid],
    )

    def scored(request, expect):
        """Score explicit synthetic evidence: nothing attached, no policy cited."""
        check("population_frequency_receipt" not in request["rule_context"], request)
        d = run(tu, CALC, **request).get("data") or {}
        check(
            d.get("classification_status") == "computed"
            and (d.get("total_score"), d.get("classification")) == expect,
            d,
        )
        return dict(
            score=d["total_score"],
            classification=d["classification"],
            authority=(d.get("population_frequency") or {}).get("authority"),
        )

    scenarios, refusals, withheld = {}, [], None
    for name, (status, strength, *expect) in DRAFTS.items():
        ref = {"policy_id": name, "version": "1.0"}
        d = (
            run(tu, ASSESS, mode="simulation", policy_ref=ref, **arguments).get("data")
            or {}
        )
        receipt_, authority = d.get("receipt") or {}, d.get("authority") or {}
        check(
            d.get("assessment_status") == "assessed"
            and d.get("mode") == "simulation"
            and [
                (row["criterion"], row["status"], row["strength"])
                for row in d.get("evaluation") or []
            ]
            == [("PM2", status, strength)]
            and receipt_.get("mode") == "simulation"
            and receipt_.get("policy_ref") == ref
            and authority.get("id") == name
            and "draft" in str(authority.get("type", "")).casefold(),
            d,
        )
        # A draft is not an approved policy: formal mode must hand back no receipt.
        formal = run(tu, ASSESS, policy_ref=ref, **arguments).get("data") or {}
        check(
            formal.get("assessment_status") == "needs_review"
            and formal.get("mode") == "formal"
            and "receipt" not in formal
            and [r.get("reason") for r in formal.get("review_reasons") or []]
            == ["frequency_policy_scope_mismatch"],
            formal,
        )
        # The calculator must refuse the simulation receipt by its own check.
        attached = copy.deepcopy(base)
        met(attached, "PM2", strength or "Supporting", oid)
        attached["rule_context"]["population_frequency_receipt"] = receipt_
        withheld = attached
        data = run(tu, CALC, **attached).get("data") or {}
        reasons = data.get("review_reasons") or []
        check(
            data.get("classification_status") == "needs_review"
            and data.get("classification") is None
            and data.get("total_score") is None
            and [r.get("reason") for r in reasons] == ["frequency_receipt_invalid"]
            and "formal" in str(reasons[0].get("detail", "")).casefold(),
            data,
        )
        check(preflight(tu, attached).get("review_reasons") == reasons, attached)
        refusals.append({"policy": name, **reasons[0]})

        explicit = copy.deepcopy(base)
        if status == "met":
            met(explicit, "PM2", strength, oid)
        else:
            next(r for r in explicit["evidence"] if r["criterion"] == "PM2").update(
                status="not_met", rationale="Synthetic: the allele count is not zero"
            )
        # The draft only signals. The score is what explicit evidence earns
        # once the reviewer adopts that signal, so the receipt stays out of it.
        outcome = scored(explicit, tuple(expect))
        del outcome["authority"]
        scenarios[f"{name}@1.0"] = dict(
            outcome,
            draft=True,
            mode="simulation",
            pm2=status,
            strength=strength,
            signal_only=True,
            scored_from="explicit synthetic evidence",
        )

    legacy = copy.deepcopy(base)
    met(legacy, "PM2", LEGACY[1], oid)
    scenarios["legacy"] = dict(
        scored(legacy, LEGACY[2:]), pm2=LEGACY[0], strength=LEGACY[1]
    )
    check(scenarios["legacy"]["authority"] == {"type": "manual"}, scenarios["legacy"])
    # The refused worksheet and the scored legacy one differ by the receipt only.
    check(
        {k: v for k, v in withheld.items() if k != "rule_context"}
        == {k: v for k, v in legacy.items() if k != "rule_context"}
        and {
            k: v
            for k, v in withheld["rule_context"].items()
            if k != "population_frequency_receipt"
        }
        == legacy["rule_context"],
        "the refused and the legacy worksheet differ by more than the receipt",
    )
    check(
        len({(s["score"], s["classification"]) for s in scenarios.values()}) > 1,
        "the policies no longer disagree; this case has become vacuous",
    )
    return dict(
        scene={
            k: base["variant_context"][k]
            for k in ("gene", "disease", "inheritance_mode")
        },
        observation={"ac": 10, "an": 1605300, "synthetic": True},
        scenarios=scenarios,
        classification_sensitive_to_policy=True,
        draft_in_formal_mode="frequency_policy_scope_mismatch",
        simulation_receipt_refused=refusals,
        note=(
            "Synthetic policy-sensitivity test only. Drafts give signals; every "
            "score comes from explicit synthetic evidence and no simulation "
            "receipt was scored."
        ),
    )


def offline(tu, selected, child, info):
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
        scenes = []

        def resolve():
            if not scenes:
                scenes.append(receipt(tu, RELA))
            return scenes[0]

        cases = {
            "H": lambda: dict(dsh3_tools(tu, info), **dsh3_workflow(tu, resolve())),
            "S": lambda: sensitivity(tu, resolve()),
        }
        # H and S need contract 3; an older backend says so instead of failing.
        dsh3 = {key: gated(info, cases[key]) for key in sorted(selected & set("HS"))}
        if not selected.intersection("ABCD"):
            return dict(out, **dsh3)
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
        return dict(out, **dsh3)


def cli_run(cli, name, arguments):
    """One tool through the real CLI; --raw keeps stdout a single JSON document."""
    proc = subprocess.run(
        [cli, "run", name, "--raw", json.dumps(arguments)],
        capture_output=True,
        text=True,
        timeout=120,
        env=offline_env(),
    )
    try:
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        check(False, proc.stderr[-1400:] or proc.stdout)


def mcp_session(server, local, names, calls):
    """One real compact stdio session: the contract of ``names``, then ``calls``."""
    import asyncio
    from time import perf_counter

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from tooluniverse.cli import _tool_contract_sha256

    async def session():
        guard = offline_env()
        params = StdioServerParameters(
            command=server,
            args=["--compact-mode"],
            env={
                k: v
                for k, v in os.environ.items()
                if k.startswith("TOOLUNIVERSE_") or k in ("PATH", "PYTHONPATH")
            }
            | {
                k: guard[k]
                for k in (
                    "HTTP_PROXY",
                    "HTTPS_PROXY",
                    "http_proxy",
                    "https_proxy",
                    "NO_PROXY",
                    "no_proxy",
                )
            },
        )
        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as client,
        ):
            await client.initialize()
            for name in names:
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
            results = {}
            for label, (tool, arguments) in calls:
                started = perf_counter()
                call = await client.call_tool(
                    "execute_tool", {"tool_name": tool, "arguments": arguments}
                )
                text = call.content[0].text if call.content else ""
                check(text and not call.isError, (label, str(call)[:1400]))
                data = json.loads(text)
                if isinstance(data, dict) and data.get("_truncated"):
                    data = json.loads(Path(data["_full_result_file"]).read_text())
                if label == "offline_scene":
                    scene = data.get("data") or data
                    sources = scene.get("sources", {})
                    check(scene.get("status") == "unverified", data)
                    results[label] = {
                        "mcp_seconds": round(perf_counter() - started, 4),
                        **{
                            f"{k}_seconds": sources[k]["elapsed_seconds"]
                            for k in ("gencc", "clingen_gene_validity")
                        },
                    }
                else:
                    results[label] = data
            return results

    return asyncio.run(asyncio.wait_for(session(), 120))


def entrypoints(tu, info):
    # Each entry point must serve its own install. PYTHONPATH would redirect
    # this process and the servers to one source tree and hide a wrong one.
    check(
        not os.environ.get("PYTHONPATH"),
        "unset PYTHONPATH first: it redirects every entry point to one source tree",
    )
    from tooluniverse.cli import _tool_contract_sha256

    cli = os.environ.get("VERIFY_TU_CLI", str(Path(sys.executable).parent / "tu"))
    server = os.environ.get(
        "VERIFY_TU_MCP", str(Path(sys.executable).parent / "tooluniverse-smcp-stdio")
    )
    proc = subprocess.run(
        [cli, "tools", "--json"],
        capture_output=True,
        text=True,
        timeout=120,
        env=offline_env(),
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

    names = sorted(REQUIRED)
    calls = []
    if info["dsh3"]:
        check(
            DSH3_TOOLS <= set(local), f"Unregistered: {sorted(DSH3_TOOLS - set(local))}"
        )
        names = sorted(REQUIRED | DSH3_TOOLS)
        # These are offline by construction: one reads package metadata, the
        # others fail schema validation before any resolution is loaded.
        calls = [
            ("workflow_info", (WORKFLOW_INFO, {})),
            ("validate_evidence", (VALIDATE, {"request": schema_error_request()})),
            ("validate_direct", (VALIDATE, schema_error_request())),
        ]
    literature = "ACMG_search_variant_literature"
    if literature in local:
        names.append(literature)
        for name in (VALIDATE, CALC):
            check("reported_literature" in tu.all_tool_dict[name]["parameter"]["properties"], name)
    scene = "ACMG_check_gene_disease_scene"
    probes = calls.copy()
    if scene in local:
        names.append(scene)
        probes.append(
            (
                "offline_scene",
                (
                    scene,
                    {
                        "gene": "RYR2",
                        "mondo_id": "MONDO:0000001",
                        "inheritance_id": "AD",
                    },
                ),
            )
        )
    remote = mcp_session(server, local, names, probes)
    out = dict(
        runtime=manifest["runtime"]["tooluniverse_version"],
        module_file=manifest["runtime"]["module_file"],
        cli=cli,
        server=server,
        tools=len(local),
        manifest_sha256=manifest["manifest_sha256"],
        mcp_verified=names,
    )
    if "offline_scene" in remote:
        out["offline_scene"] = remote["offline_scene"]
    for label, (tool, arguments) in calls:
        sdk = run(tu, tool, **arguments)
        check(remote[label] == sdk, {"mcp_differs_from_sdk": label, "sdk": sdk})
        through_cli = cli_run(cli, tool, arguments)
        check(through_cli == sdk, {"cli_differs_from_sdk": label, "sdk": sdk})
    if calls:
        check(
            remote["validate_direct"] == remote["validate_evidence"],
            "preflight forms differ",
        )
        declared = remote["workflow_info"]["data"]
        runtime = manifest["runtime"]
        check(
            declared["tooluniverse_version"]
            == runtime["tooluniverse_version"]
            == info["expected_version"]
            and runtime.get("pyproject_version") in (None, info["expected_version"])
            and declared["workflow_contract"] == DSH3_CONTRACT,
            {"workflow_info": declared, "cli_runtime": runtime},
        )
        paths = {
            e.get("path")
            for e in remote["validate_evidence"]["data"].get("errors") or []
        }
        check(
            {"variant_context.reference_genome", "rule_context.combination_method"}
            <= paths,
            sorted(paths),
        )
        out["workflow"] = {
            "workflow_contract": declared["workflow_contract"],
            "tooluniverse_version": declared["tooluniverse_version"],
            "expected_version": info["expected_version"],
            "same_answer_from": ["sdk", "cli", "mcp"],
            "nested_error_paths": sorted(paths),
        }
    else:
        out["dsh3"] = skipped(info["reason"])
    return out


def run_tests(key):
    root = Path(__file__).resolve().parents[1]
    files = []
    for pattern in TEST_GROUPS[key]:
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
    parser.add_argument(
        "--sensitivity",
        action="store_true",
        help="Also run case S: the synthetic RELA policy-sensitivity test (contract 3 only)",
    )
    parser.add_argument(
        "--require-dsh3",
        action="store_true",
        help="Fail instead of skipping H, I and S when the backend lacks workflow contract 3",
    )
    parser.add_argument(
        "--expect-version",
        help="Version ACMG_get_workflow_info must report (default: this checkout's pyproject.toml)",
    )
    args = parser.parse_args()
    selected = selected_cases(args.case, args.live, args.sensitivity)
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
        info = (
            None
            if args.child
            else contract(tu, args.expect_version or checkout_version())
        )
        if info is not None and args.require_dsh3:
            require_dsh3(info)

        def tested():
            run_tests("I")
            return "passed"

        if args.entrypoints:
            out = entrypoints(tu, info)
        elif args.live:
            out = live(tu, selected)
        else:
            out = offline(tu, selected, args.child, info)
            if not args.child:
                for key in sorted(selected & set("EFG")):
                    run_tests(key)
                    out[key] = "passed"
                if "I" in selected:
                    out["I"] = gated(info, tested)
        if info is not None and not args.live:
            out["contract"] = info
        print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()
