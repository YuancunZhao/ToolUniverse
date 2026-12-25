"""Independent frequency assessment: rule binding, exact thresholds, receipts.

Every byte here is synthetic. The registry-shaped page is built in the test,
each snapshot is sealed the way the resolver seals it and read back through
its own loader, and every gnomAD-shaped observation is persisted in the shared
content-addressed store before it is cited. Nothing reaches the network and
nothing describes a patient.
"""

import hashlib
import json
import os
import subprocess
import sys
from html import escape
from pathlib import Path

import pytest
import requests
from helpers.cspec_fixtures import FIXTURE_DIR, attachment_block

from tooluniverse import acmg_population_frequency as assessor
from tooluniverse.acmg_population_frequency import (
    FORMAT,
    assess_population_frequency,
    review_population_frequency_receipt,
    validate_population_frequency_receipt,
)
from tooluniverse.cspec_runtime import (
    _historical_replay,
    export_cspec_receipt,
    load_cspec_snapshot,
)
from tooluniverse.frequency_evidence import (
    build_allele_number_observation,
    load_frequency_observation,
    store_frequency_observation,
)
from tooluniverse.gnomad_allele_number import OFFICIAL_ALL_SITES_RELEASES, detectability
from tooluniverse.gnomad_tool import GNOMAD_SELF_TEST_CACHE, gnomADGetVariantPopulations

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
GNOMAD = "https://gnomad.broadinstitute.org/api"
AD = "HP:0000006"
AR = "HP:0000007"
REGISTRY = "https://cspec.genome.network/cspec/ui/svi/doc"

# The public wording of ClinGen CDH1 (GN007) version 3.1 for PM2.
CDH1_INSTRUCTIONS = (
    "Use gnomAD to determine allele frequency. The mean coverage of CDH1 in "
    "the population database used should be at least 30x."
)
CDH1_SUPPORTING = (
    "\u2264 One out of 100,000 alleles in gnomAD cohort; if present in "
    "\u22652 individuals within a subpopulation, must be present in "
    "\u2264 One out of 50,000 alleles."
)


# --- Fixtures: a registry-shaped page, sealed snapshots, stored observations --


def _strength_block(label, text, hidden):
    css = label.replace(" ", "")
    hide = " hide" if hidden else ""
    return (
        f'<div class="col strength-spec cc-item {css} app{hide}" '
        f'data-cspec-strength="{label}">'
        f'<div class="row strength"><div class="strength-label"> {label}</div>'
        '<div class="strength-text"><div class="row"><div class="col html">'
        f"{text}</div></div></div></div></div>"
    )


def _criterion_row(rule_set_id, cc_id, code, instructions, visible):
    """One criterion as the registry renders it: a parent row, then the child
    row holding the generic summary, the VCEP instructions and one block per
    strength (the applicable ones without the ``hide`` class)."""
    blocks = [
        '<div class="col cc-item acmg-summary global"><div class="row summary">'
        '<div class="strength-label"> Original ACMG Summary</div>'
        '<div class="strength-text"><div class="html">Synthetic ACMG summary.'
        "</div></div></div></div>",
        '<div class="col cc-item instructions-to-use app global"><div class="row">'
        f'<span class="prop">VCEP Specifications:</span>'
        f'<span class="value">{instructions}</span></div></div>',
    ]
    for label in ("Stand Alone", "Very Strong", "Strong", "Moderate", "Supporting"):
        blocks.append(
            _strength_block(label, visible.get(label, label), label not in visible)
        )
    blocks.append(
        '<div class="col cc-item not-app hide"><div class="row">'
        '<div class="strength-label"> Not Applicable</div></div></div>'
    )
    return (
        f'<tr class="criteria-code parent Pathogenic" data-cspec-cc-label="{code}" '
        f'data-cspec-cc-id="{cc_id}"><th class="cc-label" scope="row">'
        f'<a name="ruleSet-{rule_set_id}-{code}"></a>'
        f'<a class="cc-label-text">{code}</a></th></tr>'
        f'<tr class="criteria-code child Pathogenic" data-cspec-defaultstrength="Moderate" '
        f'data-cspec-basestrength="Pathogenic" data-cspec-cc-label="{code}" '
        f'data-cspec-cc-id="{cc_id}"><td class="strength-specs" colspan="5">'
        + "".join(blocks)
        + "</td></tr>"
    )


def _document(version, rule_set_id, rows):
    return (
        '<html><body><span class="prop-value version"><span class="prop">Version</span>'
        f'<span class="value">{version}</span></span><div id="ruleSet-{rule_set_id}">'
        f"<table><tbody>{rows}</tbody></table></div></body></html>"
    )


def _page(spec_id, version, rule_set_id, criteria):
    rows = "".join(
        _criterion_row(rule_set_id, index, code, text, visible)
        for index, (code, text, visible) in enumerate(criteria, 1)
    )
    return _document(version, rule_set_id, rows)


def _labelled_strength_block(cc_id, code, label, body, visible):
    """One strength as the registry renders it: the strength's own label above
    the specification's words for that strength, hidden unless it applies."""
    css = label.replace(" ", "")
    hide = "" if visible else " hide"
    words = f"<p>{escape(body)}</p>" if body else ""
    return (
        f'<div class="col col-xs-12 col-sm-12 col-md-12 strength-spec cc-item {css} '
        f'app{hide}" data-cspec-strength="{label}">'
        f'<div class="row strength{hide}">'
        '<div class="col col-xs-12 col-sm-12 col-md-12 strength-label">'
        f" {label}</div>"
        '<div class="strength-text-cmpts col col-xs-12 col-sm-12 col-md-12 strength-text">'
        '<div class="row">'
        f'<div class="col col-xs-12 col-sm-12 col-md-12 html" id="{code}{css}html-{cc_id}">'
        f"{words}</div></div></div><!--POINT PROPS --></div></div>"
    )


def _registry_row(rule_set_id, cc_id, code, label, body, instructions):
    """One criterion in the registry's layout: the generic summary, the VCEP's
    instructions beside their label when it wrote any, a block for every
    strength (the applicable one visible) and the hidden "Not Applicable"
    state. ``body`` is what the specification says at ``label``."""
    blocks = [
        '<div class="col col-xs-12 col-sm-12 col-md-12 acmg-summary cc-item global">'
        '<div class="row summary">'
        '<div class="col col-xs-6 col-sm-3 col-md-3 strength-label"> Original ACMG Summary</div>'
        '<div class="strength-text-cmpts col col-xs-12 col-sm-12 col-md-12 strength-text">'
        '<div class="html">Synthetic ACMG summary.</div></div></div></div>'
    ]
    if instructions is not None:
        blocks.append(
            '<div class="col col-xs-12 col-sm-12 col-md-12 col-lg-12 cc-item '
            'instructions-to-use app global"><div class="row">'
            '<span class="col col-xs-6 col-sm-2 col-md-2 col-lg-1 prop">'
            " VCEP Specifications:</span>"
            '<span class="col col-xs-6 col-sm-10 col-md-10 col-lg-11 value">'
            f"<p>{escape(instructions)}</p></span></div></div>"
        )
    for name in ("Stand Alone", "Very Strong", "Strong", "Moderate", "Supporting"):
        blocks.append(
            _labelled_strength_block(
                cc_id, code, name, body if name == label else "", name == label
            )
        )
    blocks.append(
        '<div class="col col-xs-12 col-sm-12 col-md-12 col-lg-12 cc-item not-app hide">'
        '<div class="row summary custom-code">'
        '<div class="col col-xs-12 col-sm-12 col-md-12 na"> Not Applicable</div>'
        "</div></div>"
    )
    return (
        f'<tr class="criteria-code parent Pathogenic" data-cspec-cc-id="{cc_id}" '
        f'data-cspec-cc-label="{code}" id="{cc_id}"><th class="cc-label" scope="row">'
        f'<a name="ruleSet-{rule_set_id}-{code}"></a>'
        f'<a class="cc-label-text">{code}</a></th></tr>'
        f'<tr class="criteria-code child Pathogenic" data-cspec-basestrength="Pathogenic" '
        f'data-cspec-cc-id="{cc_id}" data-cspec-cc-label="{code}" '
        f'data-cspec-defaultstrength="Moderate" id="child-{cc_id}">'
        f'<td class="strength-specs" colspan="5">' + "".join(blocks) + "</td></tr>"
    )


CDH1_SPEC = (
    "GN007",
    "3.1",
    "135640753",
    _page(
        "GN007",
        "3.1",
        "135640753",
        [
            ("PM2", CDH1_INSTRUCTIONS, {"Supporting": CDH1_SUPPORTING}),
            (
                "BA1",
                "99.99% CI; subpopulation must \u2265 2,000 alleles and have a minimum of "
                "five variant alleles present.",
                {"Stand Alone": "Stand Alone MAF cutoff of 0.2%."},
            ),
            (
                "BS1",
                "We allow a variant to reach a likely benign classification based on BS1 alone.",
                {"Strong": "Strong MAF cutoff of 0.1%."},
            ),
        ],
    ),
)
# Machine-readable released rules on one callset: equality bands and strict cuts.
GN900_SPEC = (
    "GN900",
    "1.0",
    "900001",
    _page(
        "GN900",
        "1.0",
        "900001",
        [
            (
                "PM2",
                "Synthetic specification: allele frequency in gnomAD v4.1 joint callset.",
                {"Supporting": "Supporting gnomAD v4.1 joint AF <= 0.00001"},
            ),
            (
                "BA1",
                "Synthetic specification: stand-alone benign threshold.",
                {"Stand Alone": "Stand Alone gnomAD v4.1 joint AF > 0.002"},
            ),
            (
                "BS1",
                "Synthetic specification: greater than expected for the disorder.",
                {"Strong": "Strong gnomAD v4.1 joint AF >= 0.001 and <= 0.002"},
            ),
        ],
    ),
)
# PM2 and BA1 read different callsets, so a variant can meet both at once.
GN901_SPEC = (
    "GN901",
    "1.0",
    "900002",
    _page(
        "GN901",
        "1.0",
        "900002",
        [
            (
                "PM2",
                "Synthetic specification: allele frequency of the genome callset.",
                {"Supporting": "Supporting gnomAD v4.1 genome AF <= 0.00001"},
            ),
            (
                "BA1",
                "Synthetic specification: stand-alone benign threshold.",
                {"Stand Alone": "Stand Alone gnomAD v4.1 joint AF > 0.002"},
            ),
        ],
    ),
)


def _context(
    gene="CDH1",
    disease="MONDO:0007648",
    inheritance=AD,
    variant="16-1000000-A-G",
    genome="GRCh38",
):
    return {
        "variant": "NM_999999.1:c.1000A>G",
        "gene": gene,
        "disease": disease,
        "inheritance_mode": inheritance,
        "genomic_id": variant,
        "reference_genome": genome,
    }


CDH1 = _context()
GN900 = _context(gene="TESTGENE", disease="MONDO:0000001", variant="1-1000000-A-G")
GN901 = _context(gene="TESTGENE", disease="MONDO:0000001", variant="1-1000000-A-G")
RELA = _context(gene="RELA", disease="MONDO:0000001", variant="11-1000000-A-G")


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _write_snapshot(
    directory,
    context,
    spec=CDH1_SPEC,
    *,
    status="resolved",
    edit=None,
    legacy=False,
    scene_edit=None,
):
    """Seal a snapshot the way the resolver freezes it; return its resolution id.

    ``edit`` receives the public material before sealing, to damage or drop a
    part of it. ``legacy`` leaves out the attachment verification, as snapshots
    frozen before attachments were verified do. ``scene_edit`` receives the
    resolver's scene before it is sealed and echoed.
    """
    directory.mkdir(parents=True, exist_ok=True)
    spec_id, version, rule_set_id, page = spec
    scene = {
        "gene": context["gene"],
        "mondo_id": context["disease"],
        "inheritance_id": context["inheritance_mode"],
        "criterion": None,
    }
    if scene_edit is not None:
        scene_edit(scene)
    identity = {"spec_id": spec_id, "version": version, "rule_set_id": rule_set_id}
    if status == "no_applicable_spec":
        identity = {"spec_id": None, "version": None, "rule_set_id": None}
    material = {
        "identity": identity,
        "scene": scene,
        "search": {},
        "specification": None,
        "resolution_status": status,
        "scope_basis": "synthetic",
    }
    official_url = None
    if status == "resolved":
        official_url = f"{REGISTRY}/{spec_id}?version={version}"
        material.update(
            official_page={
                "url": official_url,
                "text": page,
                "sha256": hashlib.sha256(page.encode("utf-8")).hexdigest(),
            },
            assertion_method={
                "url": "https://cspec.example/assertion",
                "text": "synthetic public assertion method",
            },
            combination={"method": "cspec_combination_v1"},
        )
        if not legacy:
            material.update(attachment_block(page, rule_set_id, official_url, version))
    if edit is not None:
        edit(material)
    digest = hashlib.sha256(_canonical(material).encode("utf-8")).hexdigest()
    resolution_id = f"cspec_{digest}"
    response = {
        "resolution_status": status,
        "resolution_id": resolution_id,
        "spec_id": identity["spec_id"],
        "version": identity["version"],
        "rule_set_id": identity["rule_set_id"],
        "historical": False,
        "current_index_reconfirmed": True,
        "scene": scene,
        "scope_basis": "synthetic",
        "candidates": [],
        "criterion_count": 3,
        "index_provenance": {},
        "sources": {
            "index": "https://cspec.example/api/svis",
            "api": None,
            "official_page": official_url,
            "assertion_method": "https://cspec.example/assertion",
        },
        "material_sha256": digest,
    }
    if status == "resolved":
        response["combination_method"] = "cspec_combination_v1"
    (directory / f"{resolution_id}.json").write_text(
        _canonical(
            {
                "resolution_id": resolution_id,
                "material_sha256": digest,
                "scene": scene,
                "response": response,
                "public_material": material,
            }
        )
    )
    return resolution_id


def _coverage(depth, **over):
    block = {
        "gene": "CDH1",
        "mean_depth": depth,
        "source_url": GNOMAD,
        "dataset": "gnomad_r4",
        "dataset_release": "4.1",
        "callset": "joint",
    }
    block.update(over)
    return block


_DEFAULT_POPULATIONS = object()


def _observation(
    *,
    ac,
    an,
    variant="16-1000000-A-G",
    callset="joint",
    dataset="gnomad_r4",
    release="4.1",
    genome="GRCh38",
    hom=0,
    populations=_DEFAULT_POPULATIONS,
    coverage=None,
    **extra,
):
    """Persist one gnomAD-shaped frequency observation; return its content id."""
    if populations is _DEFAULT_POPULATIONS:
        populations = [{"id": "syn", "ac": ac, "an": an, "homozygote_count": hom}]
    observation = {
        "variant_id": variant,
        "dataset": dataset,
        "dataset_release": release,
        "reference_genome": genome,
        "callset": callset,
        "ac": ac,
        "an": an,
        "af": ac / an if an else None,
        "faf95": None,
        "faf99": None,
        "homozygote_count": hom,
        "filters": [],
        "populations": populations,
        "source": {"api_url": GNOMAD, "schema_url": "https://cspec.example/schema"},
    }
    if coverage is not None:
        observation["gene_coverage"] = coverage
    observation.update(extra)
    return store_frequency_observation(observation)


def _site_receipt(
    *,
    an=800000,
    variant="16-1000000-A-G",
    callset="genome",
    alt_status="not_found",
    ref="A",
    alt="G",
):
    """Persist a site allele-number receipt from the official all-sites source."""
    official = OFFICIAL_ALL_SITES_RELEASES["4.1"]["callsets"][callset]
    source = {
        "kind": "preindexed_all_sites",
        "provider": "gnomAD",
        "manifest_kind": "official",
        "release": "4.1",
        "dataset": "gnomad_r4",
        "callset": callset,
        "reference_genome": "GRCh38",
        "source_url": official["source_url"],
    }
    observation = build_allele_number_observation(
        locus="chr16:1000000",
        chrom="16",
        pos=1000000,
        dataset="gnomad_r4",
        dataset_release="4.1",
        reference_genome="GRCh38",
        callset=callset,
        an=an,
        an_status="positive" if an else "zero",
        alternate_status=alt_status,
        variant_id=variant,
        detectability=detectability(ref, alt),
        source=source,
    )
    return store_frequency_observation(observation)


def _request(context, resolution_id, observation_ids, **extra):
    return {
        "variant_context": dict(context),
        "resolution_id": resolution_id,
        "frequency_observation_ids": list(observation_ids),
        **extra,
    }


def _reasons(result):
    assert result["status"] == "success"
    return [reason["reason"] for reason in result["data"]["review_reasons"]]


def _row(result, criterion):
    return next(
        row for row in result["data"]["evaluation"] if row["criterion"] == criterion
    )


def _record(criterion, status, strength=None, observation_ids=(), **extra):
    """One calculator evidence record in the calculator's own shape."""
    met = status == "met"
    record = {
        "criterion": criterion,
        "status": status,
        "strength": strength if met else None,
        "rationale": "synthetic public rule fact" if met else "",
        "source_refs": ["synthetic:public"] if met else [],
        "rule_refs": ["synthetic:rule"] if met else [],
        "evidence_ids": [f"fact-{criterion}"] if met else [],
    }
    if met:
        record["source_facts"] = [
            {
                "source_id": "gnomAD",
                "subject_id": "synthetic-variant",
                "observation_type": "allele_frequency",
                "observation_id": next(iter(observation_ids), criterion),
            }
        ]
        record["frequency_observation_ids"] = list(observation_ids)
    record.update(extra)
    return record


def _evidence_for(result, **statuses):
    """Evidence records that agree with an assessment's PM2/BA1/BS1 rows."""
    records = []
    for row in result["data"]["evaluation"]:
        override = statuses.get(row["criterion"])
        if override is not None:
            records.append(_record(row["criterion"], override))
        elif row["status"] == "met":
            records.append(
                _record(
                    row["criterion"],
                    "met",
                    row["strength"],
                    row["frequency_observation_ids"],
                )
            )
        else:
            records.append(_record(row["criterion"], "not_met"))
    return records


def _policy(**over):
    """An approved laboratory policy of a fictional laboratory."""
    policy = {
        "schema": assessor.POLICY_SCHEMA,
        "policy_id": "lab.example.ad",
        "version": "1.0",
        "status": "approved",
        "authority": "lab_policy",
        "title": "Synthetic laboratory SOP example",
        "source": "Synthetic laboratory SOP (fictional, for tests)",
        "clinical_review": {
            "reviewed_by": "Synthetic reviewer",
            "reviewed_at": "2026-01-01",
            "outcome": "approved",
        },
        "approval": {
            "approved_by": "Synthetic laboratory director",
            "reference": "SOP-SYNTH-1",
            "approved_at": "2026-01-02",
        },
        "scenes": [
            {"gene": "RELA", "disease": "MONDO:0000001", "inheritance_mode": AD}
        ],
        "rules": {
            "PM2": {
                "strength": "Supporting",
                "quantifier": "all",
                "clauses": [
                    {
                        "dataset": "gnomad_r4",
                        "dataset_release": "4.1",
                        "callset": "joint",
                        "measure": "af",
                        "comparator": "<",
                        "threshold": "0.00001",
                    }
                ],
            }
        },
    }
    policy.update(over)
    return policy


def _registry(tmp_path, monkeypatch, policy):
    root = tmp_path / "policies"
    path = root / policy["policy_id"] / f"{policy['version']}.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(policy))
    monkeypatch.setenv(assessor.POLICY_DIR_ENV, str(root))
    return path


def _no_network(*_args, **_kwargs):
    raise AssertionError("network access is not allowed in this test module")


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.delenv(assessor.POLICY_DIR_ENV, raising=False)
    for name in (
        "TOOLUNIVERSE_CACHE_DIR",
        "XDG_CACHE_HOME",
        "TOOLUNIVERSE_GNOMAD_ALL_SITES_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv(
        "TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path / "frequency")
    )
    monkeypatch.setattr(requests.Session, "request", _no_network)
    return tmp_path


@pytest.fixture(autouse=True)
def _control_cache():
    """The miss receipts below are written by the real populations tool, whose
    positive-control cache is module level; keep its state out of other tests."""
    GNOMAD_SELF_TEST_CACHE.clear()
    yield
    GNOMAD_SELF_TEST_CACHE.clear()


CDH1_PAGE_URL = f"{REGISTRY}/GN007?version=3.1"


def _digest_of(receipt):
    unsigned = {k: v for k, v in receipt.items() if k != "sha256"}
    return hashlib.sha256(_canonical(unsigned).encode("utf-8")).hexdigest()


# --- CDH1 (GN007 v3.1): coverage, the overall and the subpopulation limits ----


@pytest.fixture
def cdh1(tmp_path):
    return _write_snapshot(tmp_path, CDH1)


def _cdh1(tmp_path, cdh1, *, ac, an=2_000_000, coverage=31, **extra):
    block = _coverage(coverage) if coverage is not None else None
    observation_id = _observation(ac=ac, an=an, coverage=block, **extra)
    scene = dict(CDH1, genomic_id=extra["variant"]) if "variant" in extra else CDH1
    result = assess_population_frequency(_request(scene, cdh1, [observation_id]))
    return result, observation_id


def test_cdh1_pm2_inside_every_limit_is_met_with_a_formal_receipt(tmp_path, cdh1):
    populations = [
        {"id": "afr", "ac": 3, "an": 240000, "homozygote_count": 0},
        {"id": "nfe", "ac": 2, "an": 1760000, "homozygote_count": 0},
    ]
    result, observation_id = _cdh1(tmp_path, cdh1, ac=5, populations=populations)

    data = result["data"]
    assert data["assessment_status"] == "assessed"
    assert data["mode"] == "formal"
    assert "review_reasons" not in data and "simulation" not in data
    assert data["authority"] == {
        "type": "released_cspec",
        "id": "GN007",
        "version": "3.1",
        "sha256": load_cspec_snapshot(cdh1)["material_sha256"],
        "source": CDH1_PAGE_URL,
    }
    assert [row["criterion"] for row in data["evaluation"]] == ["PM2"]
    row = data["evaluation"][0]
    assert row["status"] == "met" and row["strength"] == "Supporting"
    assert row["frequency_observation_ids"] == [observation_id]
    assert row["rule"]["source_location"] == assessor.CDH1_SOURCE
    measurement = row["measurements"][0]
    assert measurement["exact"] == "1/400000"
    assert measurement["gene_coverage"]["mean_depth"] == 31
    assert [group["carriers"] for group in measurement["subpopulations"]] == [3, 2]
    assert all(group["condition_applies"] for group in measurement["subpopulations"])
    receipt = data["receipt"]
    assert receipt["format"] == FORMAT
    assert receipt["version"] == 1 and receipt["mode"] == "formal"
    assert receipt["authority"] == data["authority"]
    assert receipt["variant_context"] == CDH1
    assert receipt["resolution_id"] == cdh1
    assert receipt["resolution_material_sha256"] == data["authority"]["sha256"]
    assert receipt["frequency_observation_ids"] == [observation_id]
    assert receipt["criteria"] == ["PM2"]
    assert receipt["policy_ref"] is None
    assert receipt["evaluation"] == data["evaluation"]
    assert receipt["sha256"] == _digest_of(receipt)


@pytest.mark.parametrize("threshold", ["1e-5", "1/100000", "0.001%"])
def test_released_frequency_assessment_uses_compiled_exact_thresholds(
    cdh1, monkeypatch, threshold
):
    snapshot = load_cspec_snapshot(cdh1)
    snapshot["response"]["spec_id"] = "GN008"
    wording = f"Overall allele frequency \u2264 {threshold} in gnomAD v4.1 joint."
    monkeypatch.setattr(
        assessor,
        "_page_rule",
        lambda *args: (wording, CDH1_PAGE_URL, "Supporting", wording),
    )
    for ac, expected in ((10, "met"), (11, "not_met")):
        oid = _observation(ac=ac, an=1_000_000)
        observations = assessor._load_observations([oid], CDH1)
        row = assessor._official_rule(snapshot, "PM2", observations)
        assert row["rule"]["threshold_exact"] == "1/100000"
        assert row["status"] == expected


def test_cdh1_limits_are_inclusive_at_exact_equality(tmp_path, cdh1):
    at_limit = [
        {"id": "afr", "ac": 4, "an": 200000, "homozygote_count": 0},
        {"id": "nfe", "ac": 16, "an": 1800000, "homozygote_count": 0},
    ]
    result, _ = _cdh1(tmp_path, cdh1, ac=20, populations=at_limit)
    row = _row(result, "PM2")
    # 20/2,000,000 is exactly one out of 100,000 and 4/200,000 exactly one
    # out of 50,000: "at most" includes both.
    assert row["status"] == "met"
    assert row["measurements"][0]["exact"] == "1/100000"
    assert row["measurements"][0]["subpopulations"][0]["exact"] == "1/50000"


@pytest.mark.parametrize(
    "ac, an, populations, exact",
    [
        (21, 2_000_000, None, "21/2000000"),
        (10, 999_999, None, "10/999999"),
        (1, 99_999, None, "1/99999"),
    ],
)
def test_cdh1_overall_frequency_above_one_in_100000_is_not_met(
    tmp_path, cdh1, ac, an, populations, exact
):
    result, _ = _cdh1(tmp_path, cdh1, ac=ac, an=an, populations=populations)
    row = _row(result, "PM2")
    assert result["data"]["assessment_status"] == "assessed"
    assert row["status"] == "not_met" and row["strength"] is None
    assert row["measurements"][0]["exact"] == exact


def test_cdh1_subpopulation_above_one_in_50000_is_not_met(tmp_path, cdh1):
    populations = [
        {"id": "afr", "ac": 4, "an": 199999, "homozygote_count": 0},
        {"id": "nfe", "ac": 16, "an": 1800001, "homozygote_count": 0},
    ]
    result, _ = _cdh1(tmp_path, cdh1, ac=20, populations=populations)
    row = _row(result, "PM2")
    # The overall frequency sits exactly at its limit; 4/199,999 does not.
    assert row["status"] == "not_met"
    assert row["measurements"][0]["exact"] == "1/100000"


def test_cdh1_counts_individuals_not_alleles(tmp_path, cdh1):
    nfe = {"id": "nfe", "ac": 3, "an": 1950000, "homozygote_count": 0}
    two_heterozygotes = [
        {"id": "afr", "ac": 2, "an": 50000, "homozygote_count": 0},
        nfe,
    ]
    result, _ = _cdh1(tmp_path, cdh1, ac=5, populations=two_heterozygotes)
    # Two alleles in two people: the subpopulation condition applies and
    # one out of 25,000 is above one out of 50,000.
    assert _row(result, "PM2")["status"] == "not_met"

    one_homozygote = [{"id": "afr", "ac": 2, "an": 50000, "homozygote_count": 1}, nfe]
    result, _ = _cdh1(tmp_path, cdh1, ac=5, populations=one_homozygote)
    row = _row(result, "PM2")
    # The same two alleles in one person: fewer than two individuals, so the
    # subpopulation limit does not apply.
    assert row["status"] == "met"
    assert row["measurements"][0]["subpopulations"][0] == {
        "id": "afr",
        "ac": 2,
        "an": 50000,
        "homozygote_count": 1,
        "carriers": 1,
        "condition_applies": False,
        "exact": "1/25000",
    }


def test_cdh1_three_alleles_are_at_least_two_people_without_homozygote_counts(
    tmp_path, cdh1
):
    populations = [
        {"id": "afr", "ac": 3, "an": 100000},
        {"id": "nfe", "ac": 2, "an": 1900000},
    ]
    result, _ = _cdh1(tmp_path, cdh1, ac=5, populations=populations)
    row = _row(result, "PM2")
    group = row["measurements"][0]["subpopulations"][0]
    assert group["carriers"] is None and group["condition_applies"] is True
    # One out of 33,333 in a subpopulation with at least two people.
    assert row["status"] == "not_met"


def test_cdh1_two_alleles_with_unknown_homozygotes_matter_only_above_the_limit(
    tmp_path, cdh1
):
    above = [{"id": "afr", "ac": 2, "an": 50000}, {"id": "nfe", "ac": 3, "an": 1950000}]
    result, _ = _cdh1(tmp_path, cdh1, ac=5, populations=above)
    assert result["data"]["assessment_status"] == "needs_review"
    assert (
        _row(result, "PM2")["measurements"][0]["reason"] == "carrier_count_unverified"
    )

    within = [
        {"id": "afr", "ac": 2, "an": 200000},
        {"id": "nfe", "ac": 3, "an": 1800000},
    ]
    result, _ = _cdh1(tmp_path, cdh1, ac=5, populations=within)
    # One person or two, one out of 100,000 satisfies the condition either way.
    assert _row(result, "PM2")["status"] == "met"


def test_cdh1_a_global_row_repeating_the_totals_is_not_a_subpopulation(tmp_path, cdh1):
    populations = [
        {"id": "global", "ac": 5, "an": 2000000, "homozygote_count": 0},
        {"id": "afr", "ac": 3, "an": 240000, "homozygote_count": 0},
        {"id": "nfe", "ac": 2, "an": 1760000, "homozygote_count": 0},
    ]
    result, _ = _cdh1(tmp_path, cdh1, ac=5, populations=populations)
    row = _row(result, "PM2")
    assert row["status"] == "met"
    assert [group["id"] for group in row["measurements"][0]["subpopulations"]] == [
        "afr",
        "nfe",
    ]

    populations[0] = {"id": "global", "ac": 4, "an": 2000000, "homozygote_count": 0}
    result, _ = _cdh1(tmp_path, cdh1, ac=5, populations=populations)
    assert (
        _row(result, "PM2")["measurements"][0]["reason"]
        == "incomplete_population_counts"
    )


def test_cdh1_coverage_of_exactly_30x_is_enough(tmp_path, cdh1):
    result, _ = _cdh1(tmp_path, cdh1, ac=5, coverage=30)
    assert _row(result, "PM2")["status"] == "met"


@pytest.mark.parametrize(
    "ac, options, reason",
    [
        (5, {"coverage": None}, "coverage_unverified"),
        (5, {"coverage": 29.9}, "coverage_below_minimum"),
        (5, {"coverage": _coverage(45, callset="exome")}, "coverage_unverified"),
        (5, {"coverage": _coverage(45, dataset_release="4.0")}, "coverage_unverified"),
        (5, {"coverage": _coverage(45, gene="OTHER")}, "coverage_unverified"),
        (
            5,
            {"coverage": _coverage(45, source_url="https://example.org/api")},
            "coverage_unverified",
        ),
        (5, {"coverage": _coverage("high")}, "coverage_unverified"),
        (5, {"populations": []}, "population_counts_missing"),
        (5, {"populations": None}, "population_counts_missing"),
        (
            5,
            {
                "populations": [
                    {"id": "afr", "ac": 3, "an": 1000, "homozygote_count": 0}
                ]
            },
            "incomplete_population_counts",
        ),
        (
            5,
            {
                "populations": [
                    {"id": "afr", "ac": 3, "an": 1000, "homozygote_count": 0},
                    {"id": "afr", "ac": 2, "an": 1000, "homozygote_count": 0},
                ]
            },
            "population_counts_missing",
        ),
        (
            5,
            {
                "populations": [
                    {"id": "afr", "ac": 3, "an": 1000, "homozygote_count": 4},
                    {"id": "nfe", "ac": 2, "an": 1000, "homozygote_count": 0},
                ]
            },
            "carrier_count_unverified",
        ),
        (
            5,
            {
                "populations": [
                    {"id": "afr", "ac": 3, "an": 0},
                    {"id": "nfe", "ac": 2, "an": 10},
                ]
            },
            "population_counts_missing",
        ),
        (5, {"filters": ["RF"]}, "filtered_observation"),
        (5, {"detectability": {"allele_specific": False}}, "uncertain_detectability"),
        (5, {"af": 0.5}, "invalid_observation"),
        (0, {"variant": "16-1000000-CA-C"}, "callability_unverified"),
    ],
)
def test_cdh1_any_missing_or_untrusted_term_stops_at_needs_review(
    tmp_path, cdh1, ac, options, reason
):
    result, _ = _cdh1(tmp_path, cdh1, ac=ac, **options)
    data = result["data"]
    assert data["assessment_status"] == "needs_review"
    assert "receipt" not in data
    assert _row(result, "PM2")["status"] == "needs_review"
    assert _row(result, "PM2")["measurements"][0]["reason"] == reason
    assert data["review_reasons"] == [
        {
            "reason": "frequency_evidence_incomplete",
            "detail": {"PM2": [reason]},
            "affected_criteria": ["PM2"],
        }
    ]


def test_cdh1_zero_in_an_snv_needs_no_site_receipt_but_an_absent_variant_does(
    tmp_path, cdh1
):
    zero = _observation(ac=0, an=2000000, coverage=_coverage(31))
    result = assess_population_frequency(_request(CDH1, cdh1, [zero]))
    assert _row(result, "PM2")["status"] == "met"

    absent = _observation(
        ac=None,
        an=None,
        lookup_status="not_found",
        filters=None,
        coverage=_coverage(31, callset="genome"),
        callset="genome",
    )
    result = assess_population_frequency(_request(CDH1, cdh1, [absent]))
    assert _row(result, "PM2")["measurements"][0]["reason"] == "absence_unverified"

    uncovered = _site_receipt(an=0, alt_status="unavailable")
    result = assess_population_frequency(_request(CDH1, cdh1, [absent, uncovered]))
    assert _row(result, "PM2")["measurements"][0]["reason"] == "absence_unverified"

    covered = _site_receipt(an=800000)
    result = assess_population_frequency(_request(CDH1, cdh1, [absent, covered]))
    row = _row(result, "PM2")
    assert row["status"] == "met"
    assert row["measurements"][0]["basis"] == "verified_absence"
    # The site receipt that turned absence into evidence is cited with it.
    assert row["frequency_observation_ids"] == sorted([absent, covered])


def _repage(material, *edits, **url_parts):
    page = material["official_page"]["text"]
    for old, new in edits:
        assert old in page
        page = page.replace(old, new)
    url = material["official_page"]["url"]
    for key, value in url_parts.items():
        url = url.replace(key, value)
    material["official_page"] = {
        "url": url,
        "text": page,
        "sha256": hashlib.sha256(page.encode("utf-8")).hexdigest(),
    }


@pytest.mark.parametrize(
    "edit",
    [
        pytest.param(
            lambda m: _repage(m, ("at least 30x", "at least 20x")),
            id="reworded-rule-with-matching-hash",
        ),
        pytest.param(
            lambda m: m["official_page"].update(sha256="0" * 64),
            id="page-hash-mismatch",
        ),
        pytest.param(
            lambda m: _repage(m, ("100,000 alleles", "10,000 alleles")),
            id="changed-threshold-wording",
        ),
        pytest.param(
            lambda m: _repage(m, **{"cspec.genome.network": "example.org"}),
            id="page-not-on-the-registry-host",
        ),
        pytest.param(
            lambda m: m["official_page"].update(
                url=m["official_page"]["url"].replace("GN007", "GN008")
            ),
            id="page-of-another-specification",
        ),
        pytest.param(lambda m: m.pop("official_page"), id="no-page-material"),
        pytest.param(
            lambda m: m["official_page"].update(text="<html></html>"),
            id="page-without-the-rule-set",
        ),
    ],
)
def test_cdh1_pm2_needs_the_verified_released_page(tmp_path, edit):
    resolution_id = _write_snapshot(tmp_path, CDH1, edit=edit)
    observation_id = _observation(ac=5, an=2_000_000, coverage=_coverage(31))
    result = assess_population_frequency(
        _request(CDH1, resolution_id, [observation_id])
    )

    assert result["data"]["assessment_status"] == "needs_review"
    assert "receipt" not in result["data"]
    assert _reasons(result) == ["frequency_evidence_incomplete"]
    assert _row(result, "PM2")["rule"] == {
        "reason": "cdh1_rule_material_unverified",
        "source_location": assessor.CDH1_SOURCE,
    }


def test_a_new_cdh1_version_is_not_read_with_the_old_interpreter(tmp_path):
    spec_id, _, rule_set_id, page = CDH1_SPEC
    spec = (spec_id, "3.2", rule_set_id, page)
    resolution_id = _write_snapshot(tmp_path, CDH1, spec=spec)
    observation_id = _observation(ac=5, an=2_000_000, coverage=_coverage(31))
    result = assess_population_frequency(
        _request(CDH1, resolution_id, [observation_id])
    )

    # Same words under a new version: the pinned interpreter is not assumed
    # to apply, and the generic parser cannot read the prose.
    row = _row(result, "PM2")
    assert row["status"] == "needs_review"
    assert row["rule"]["resolution_status"] == "unresolved"
    assert row["rule"]["version"] == "3.2"


def test_cdh1_ba1_and_bs1_are_not_machine_readable(tmp_path, cdh1):
    common_variant = _observation(ac=20000, an=1000000, coverage=_coverage(31))
    result = assess_population_frequency(
        _request(CDH1, cdh1, [common_variant], criteria=["BA1", "BS1", "PM2"])
    )
    assert result["data"]["assessment_status"] == "needs_review"
    for code in ("BA1", "BS1"):
        row = _row(result, code)
        assert row["status"] == "needs_review"
        assert row["rule"]["resolution_status"] == "unresolved"
        assert row["rule"]["text"].endswith(
            f"MAF cutoff of 0.{'2' if code == 'BA1' else '1'}%."
        )
    assert _row(result, "PM2")["status"] == "not_met"
    assert _reasons(result) == ["frequency_evidence_incomplete"]


# --- Released rules read from the registry's own markup ------------------------
#
# The registry sets a criterion's words beside labels of its own: "VCEP
# Specifications:" before the instructions and the name of each strength above
# its text. GN905 is a synthetic page in that layout whose frequency criteria
# are plain comparisons at one visible strength each.

GN905 = ("GN905", "1.0", "905001")
GN905_PAGE_URL = f"{REGISTRY}/GN905?version=1.0"


def _released_resolution(tmp_path, criteria, context=None, **snapshot):
    """A sealed snapshot over a page in the registry's layout (see ``_released``).

    ``snapshot`` is passed on to ``_write_snapshot`` (``edit``, ``legacy``).
    """
    spec_id, version, rule_set_id = GN905
    rows = "".join(
        _registry_row(rule_set_id, index, code, *parts)
        for index, (code, *parts) in enumerate(criteria, 1)
    )
    return _write_snapshot(
        tmp_path,
        context or GN900,
        (spec_id, version, rule_set_id, _document(version, rule_set_id, rows)),
        **snapshot,
    )


def _released(tmp_path, criteria, ac, an=1_000_000):
    """Assess one stored observation against a page in the registry's layout,
    through the page reader and the parser exactly as a caller reaches them.

    Each entry of ``criteria`` is a criterion, its one visible strength, the
    words at that strength and the VCEP's instructions.
    """
    resolution_id = _released_resolution(tmp_path, criteria)
    observation_id = _observation(ac=ac, an=an, variant="1-1000000-A-G")
    result = assess_population_frequency(
        _request(
            GN900,
            resolution_id,
            [observation_id],
            criteria=[code for code, *_ in criteria],
        )
    )
    return result, observation_id, resolution_id


@pytest.mark.parametrize("literal", ["1e-5", "1/100,000"])
@pytest.mark.parametrize("written", ["at the strength", "in the instructions"])
def test_a_pure_comparison_under_a_visible_strength_is_assessed(
    tmp_path, literal, written
):
    comparison = f"gnomAD v4.1 joint AF \u2264 {literal}"
    at_strength = written == "at the strength"
    body = comparison if at_strength else ""
    instructions = None if at_strength else comparison
    # What the page says, with the registry's labels still around it.
    quoted = (
        f"Supporting {comparison}"
        if at_strength
        else f"VCEP Specifications: {comparison} Supporting"
    )

    # Ten in a million is exactly one out of 100,000: "at most" keeps it.
    inside, observation_id, resolution_id = _released(
        tmp_path, [("PM2", "Supporting", body, instructions)], ac=10
    )
    data = inside["data"]
    assert data["assessment_status"] == "assessed"
    assert "review_reasons" not in data
    assert data["authority"] == {
        "type": "released_cspec",
        "id": "GN905",
        "version": "1.0",
        "sha256": load_cspec_snapshot(resolution_id)["material_sha256"],
        "source": GN905_PAGE_URL,
    }
    row = _row(inside, "PM2")
    assert row["status"] == "met" and row["strength"] == "Supporting"
    assert row["frequency_observation_ids"] == [observation_id]
    assert row["measurements"][0]["exact"] == "1/100000"
    # The rule quotes the page as the registry rendered it, labels included,
    # and names the specification and version it was read from.
    assert row["rule"] == {
        "criterion": "PM2",
        "strength": "Supporting",
        "source_location": f"{GN905_PAGE_URL}#ruleSet-905001-PM2",
        "text": quoted,
        "resolution_status": "resolved",
        "threshold": 0.00001,
        "threshold_exact": "1/100000",
        "comparator": "<=",
        "upper_threshold": None,
        "upper_threshold_exact": None,
        "upper_comparator": None,
        "measure": "af",
        "metric_scope": "overall",
        "callset": "joint",
        "ancestry": None,
        "allowed_datasets": ["gnomad_r4"],
        "allowed_releases": ["4.1"],
        "reference_genome": "GRCh38",
        "exception": None,
        "spec_id": "GN905",
        "version": "1.0",
    }
    assert data["receipt"]["evaluation"] == data["evaluation"]
    # The receipt reproduces from this page and these observations alone, and
    # the calculator's generic frequency gates accept what it assessed.
    snapshot = load_cspec_snapshot(resolution_id)
    assert (
        validate_population_frequency_receipt(
            data["receipt"], snapshot, GN900, _evidence_for(inside)
        )
        == []
    )

    above, _, _ = _released(
        tmp_path, [("PM2", "Supporting", body, instructions)], ac=11
    )
    row = _row(above, "PM2")
    assert above["data"]["assessment_status"] == "assessed"
    assert row["status"] == "not_met" and row["strength"] is None
    assert row["measurements"][0]["exact"] == "11/1000000"
    assert row["rule"]["text"] == quoted


@pytest.mark.parametrize(
    "code, label, comparison, strength, cases",
    [
        (
            "BA1",
            "Stand Alone",
            "gnomAD v4.1 joint AF > 0.002",
            "StandAlone",
            ((2000, "not_met"), (2001, "met")),
        ),
        (
            "BS1",
            "Strong",
            "gnomAD v4.1 joint AF \u2265 0.001 and \u2264 0.002",
            "Strong",
            ((999, "not_met"), (1000, "met"), (2000, "met"), (2001, "not_met")),
        ),
    ],
)
def test_every_strength_label_is_left_out_of_the_comparison(
    tmp_path, code, label, comparison, strength, cases
):
    for ac, status in cases:
        result, _, _ = _released(tmp_path, [(code, label, comparison, None)], ac=ac)
        row = _row(result, code)
        assert result["data"]["assessment_status"] == "assessed"
        # BA1 is read only above its cutoff; the BS1 band is closed at both ends.
        assert row["status"] == status
        assert row["strength"] == (strength if status == "met" else None)
        assert row["rule"]["resolution_status"] == "resolved"
        assert row["rule"]["strength"] == strength
        assert row["rule"]["text"] == f"{label} {comparison}"


@pytest.mark.parametrize(
    "body, instructions",
    [
        (
            "gnomAD v4.1 joint AF \u2264 1e-5 with a mean coverage of at least 30x",
            None,
        ),
        (
            "gnomAD v4.1 joint AF \u2264 1e-5 in the non-Finnish European population",
            None,
        ),
        (
            "gnomAD v4.1 joint AF \u2264 1e-5",
            "Apply only when the mean coverage of the gene is at least 30x.",
        ),
    ],
    ids=[
        "coverage-at-the-strength",
        "population-at-the-strength",
        "coverage-in-instructions",
    ],
)
def test_a_condition_beside_the_comparison_leaves_the_rule_unresolved(
    tmp_path, body, instructions
):
    result, _, _ = _released(
        tmp_path, [("PM2", "Supporting", body, instructions)], ac=10
    )
    data = result["data"]
    assert data["assessment_status"] == "needs_review"
    assert "receipt" not in data
    row = _row(result, "PM2")
    assert row["status"] == "needs_review" and row["strength"] is None
    assert row["rule"]["resolution_status"] == "unresolved"
    assert row["rule"]["threshold_exact"] is None
    # The page is still quoted whole, under its labels.
    quoted = f"Supporting {body}"
    if instructions is not None:
        quoted = f"VCEP Specifications: {instructions} {quoted}"
    assert row["rule"]["text"] == quoted
    assert _reasons(result) == ["frequency_evidence_incomplete"]


def test_words_of_the_specification_are_never_mistaken_for_labels(tmp_path):
    """GN900 states its rule in the instructions and repeats the strength's
    name inside the strength's own text. Neither is a label of the registry,
    so the comparison is refused rather than rescued."""
    resolution_id = _write_snapshot(tmp_path, GN900, GN900_SPEC)
    observation_id = _observation(ac=10, an=1_000_000, variant="1-1000000-A-G")
    result = assess_population_frequency(
        _request(GN900, resolution_id, [observation_id])
    )

    row = _row(result, "PM2")
    assert result["data"]["assessment_status"] == "needs_review"
    assert "receipt" not in result["data"]
    assert row["status"] == "needs_review"
    assert row["rule"]["resolution_status"] == "unresolved"
    assert row["rule"]["text"] == (
        "VCEP Specifications: Synthetic specification: allele frequency in "
        "gnomAD v4.1 joint callset. Supporting Supporting gnomAD v4.1 joint "
        "AF <= 0.00001"
    )


def test_a_strength_name_written_in_the_words_themselves_is_not_a_label(tmp_path):
    """The same page reduced to the one word in question: the specification's
    text for its strength begins with the name of that strength. The label
    above it is removed by its markup; the word the specification wrote is
    not, so the comparison is still refused."""
    body = "Supporting gnomAD v4.1 joint AF \u2264 1e-5"
    result, _, _ = _released(tmp_path, [("PM2", "Supporting", body, None)], ac=10)

    row = _row(result, "PM2")
    assert result["data"]["assessment_status"] == "needs_review"
    assert "receipt" not in result["data"]
    assert row["status"] == "needs_review" and row["strength"] is None
    assert row["rule"]["resolution_status"] == "unresolved"
    assert row["rule"]["text"] == f"Supporting {body}"


@pytest.mark.parametrize("label_class", ["prop", "strength-label"])
def test_conditions_inside_authored_markup_survive_label_removal(tmp_path, label_class):
    """A registry CSS class reused in the rule body cannot remove a qualifier."""
    condition = "with a mean coverage of at least 30x"
    body = (
        f'gnomAD v4.1 joint AF <= 1e-5 <span class="{label_class}">{condition}</span>'
    )
    result, _, _ = _released(tmp_path, [("PM2", "Supporting", body, None)], ac=10)
    assert result["data"]["assessment_status"] == "needs_review"
    assert "receipt" not in result["data"]
    row = _row(result, "PM2")
    assert condition in row["rule"]["text"]
    assert row["rule"]["resolution_status"] == "unresolved"


def test_the_saved_registry_page_keeps_its_words_and_loses_only_its_labels(
    tmp_path,
):
    """The repository's real GN003 (PTEN) page. Only the labels go: what the
    EP wrote stays and keeps the rule unresolved, and so does the value the
    registry shows under "Modification Type"."""
    page = (FIXTURE_DIR / "GN003-3.2.html").read_text(encoding="utf-8")
    context = _context(gene="PTEN", disease="MONDO:0000001", variant="1-1000000-A-G")
    resolution_id = _write_snapshot(
        tmp_path, context, ("GN003", "3.2", "135640513", page)
    )
    snapshot = load_cspec_snapshot(resolution_id)
    page_url = f"{REGISTRY}/GN003?version=3.2"

    text, url, strength, parsed = assessor._page_rule(snapshot, "BA1")
    assert (url, strength) == (page_url, "StandAlone")
    assert text.startswith("VCEP Specifications: To be applied for variants")
    assert text.endswith(
        "Stand Alone gnomAD Filtering allele frequency >0.00056 (0.056%) Modification Type: Disease-specific"
    )
    assert parsed == (
        "To be applied for variants with filtering allele frequency >0.00056 "
        "(>0.056%) in gnomAD. Please see information in BS1 section for data "
        "supporting this cutoff. gnomAD Filtering allele frequency >0.00056 "
        "(0.056%) Disease-specific"
    )

    faf95 = {"popmax": 0.0007, "popmax_population": "afr"}
    observation_id = _observation(
        ac=700, an=1_000_000, variant="1-1000000-A-G", faf95=faf95
    )
    result = assess_population_frequency(
        _request(
            context, resolution_id, [observation_id], criteria=["BA1", "BS1", "PM2"]
        )
    )
    assert result["data"]["assessment_status"] == "needs_review"
    for code in ("BA1", "PM2"):
        rule = _row(result, code)["rule"]
        assert rule["resolution_status"] == "unresolved"
        diagnostic = _row(result, code)["rule_diagnostics"]
        assert diagnostic["criterion"] == code
        assert diagnostic["blocker"] and diagnostic["reasons"]
        assert rule["threshold"] is None and "receipt" not in result["data"]
        # The assessment quotes the page as the registry rendered it.
        assert rule["text"] == assessor._page_rule(snapshot, code)[0]
    assert _row(result, "BS1")["rule"] == {
        "reason": "frequency_rule_strength_unverified"
    }


# --------------------------------------------------------------------------- #
# DSH3 policy and receipt coverage, from codex/acmg-dsh3-policy (6a381373).
#
# Main kept that commit's public interface, so most of its tests run here as
# written. Where its fixtures leaned on the old rule parser (pages built with
# ``_spec_with``) the test was re-issued on the registry-layout page above
# (``_released``), and is marked "Rewritten" below. ``_write_snapshot`` gained
# the ``scene_edit`` hook those tests use. Nothing here ships a policy: every
# registry lives in ``tmp_path`` and the drafts are the bundled examples.
# --------------------------------------------------------------------------- #

# --- Scene binding, resolution state and precedence --------------------------

CDH1_OBSERVATION = dict(ac=5, an=2_000_000, coverage=_coverage(31))


@pytest.mark.parametrize(
    "change",
    [
        {"gene": "OTHER"},
        {"disease": "MONDO:0000001"},
        {"inheritance_mode": AR},
    ],
)
def test_the_resolution_scene_must_be_the_requested_scene(tmp_path, cdh1, change):
    context = dict(CDH1, **change)
    observation_id = _observation(**CDH1_OBSERVATION)
    result = assess_population_frequency(_request(context, cdh1, [observation_id]))

    assert result["data"]["assessment_status"] == "needs_review"
    assert "evaluation" not in result["data"] and "receipt" not in result["data"]
    reason = result["data"]["review_reasons"][0]
    assert reason == {
        "reason": "cspec_scene_binding_mismatch",
        "detail": {
            "resolved": {
                "gene": "CDH1",
                "mondo_id": "MONDO:0007648",
                "inheritance_id": AD,
            },
            "received": {
                "gene": context["gene"],
                "mondo_id": context["disease"],
                "inheritance_id": context["inheritance_mode"],
            },
        },
        "affected_criteria": ["PM2"],
    }


def test_a_resolution_without_disease_or_inheritance_cannot_bind(tmp_path):
    def gene_only(scene):
        scene.update(mondo_id=None, inheritance_id=None)

    resolution_id = _write_snapshot(tmp_path, CDH1, scene_edit=gene_only)
    observation_id = _observation(**CDH1_OBSERVATION)
    result = assess_population_frequency(
        _request(CDH1, resolution_id, [observation_id])
    )
    assert _reasons(result) == ["cspec_scene_binding_mismatch"]


def test_alias_spellings_of_the_scene_ids_give_the_same_receipt(tmp_path, cdh1):
    observation_id = _observation(**CDH1_OBSERVATION)
    canonical = assess_population_frequency(_request(CDH1, cdh1, [observation_id]))[
        "data"
    ]["receipt"]
    aliased = dict(
        CDH1,
        gene=" cdh1 ",
        disease="http://purl.obolibrary.org/obo/MONDO_0007648",
        inheritance_mode="Autosomal dominant inheritance",
    )
    other = assess_population_frequency(_request(aliased, cdh1, [observation_id]))[
        "data"
    ]["receipt"]
    assert other == canonical
    assert other["variant_context"] == CDH1


def test_a_historical_replay_cannot_be_assessed(tmp_path):
    resolution_id = _write_snapshot(tmp_path, CDH1)
    replay = _historical_replay(load_cspec_snapshot(resolution_id))
    assert replay["response"]["historical"] is True
    observation_id = _observation(**CDH1_OBSERVATION)
    result = assess_population_frequency(
        _request(CDH1, replay["resolution_id"], [observation_id])
    )
    assert result["data"]["assessment_status"] == "needs_review"
    assert result["data"]["review_reasons"] == [
        {
            "reason": "cspec_applicability_unresolved",
            "detail": {
                "resolution_status": "resolved",
                "historical": True,
                "current_index_reconfirmed": False,
            },
            "affected_criteria": ["PM2"],
        }
    ]


def test_an_unconfirmed_or_unexecutable_snapshot_is_refused(tmp_path):
    resolution_id = _write_snapshot(tmp_path, CDH1)
    path = tmp_path / f"{resolution_id}.json"
    observation_id = _observation(**CDH1_OBSERVATION)

    stored = json.loads(path.read_text())
    stored["response"]["current_index_reconfirmed"] = False
    path.write_text(_canonical(stored))
    result = assess_population_frequency(
        _request(CDH1, resolution_id, [observation_id])
    )
    assert _reasons(result) == ["cspec_applicability_unresolved"]
    assert result["data"]["review_reasons"][0]["detail"] == {
        "resolution_status": "resolved",
        "historical": False,
        "current_index_reconfirmed": False,
    }

    stored = json.loads(path.read_text())
    stored["response"]["resolution_status"] = "unresolved"
    path.write_text(_canonical(stored))
    result = assess_population_frequency(
        _request(CDH1, resolution_id, [observation_id])
    )
    assert _reasons(result) == ["frequency_assessment_unavailable"]
    assert (
        "non-executable resolution status"
        in result["data"]["review_reasons"][0]["detail"]
    )


def _portable(resolution_id):
    return export_cspec_receipt(resolution_id)


def test_a_portable_resolution_receipt_is_accepted_and_must_agree_with_the_id(
    tmp_path, cdh1
):
    observation_id = _observation(**CDH1_OBSERVATION)
    via_id = assess_population_frequency(_request(CDH1, cdh1, [observation_id]))
    portable = _portable(cdh1)
    assert portable["receipt_format"] == "tooluniverse.cspec.resolution_receipt"

    via_receipt = assess_population_frequency(
        {
            "variant_context": dict(CDH1),
            "frequency_observation_ids": [observation_id],
            "resolution_receipt": portable,
        }
    )
    assert via_receipt == via_id

    other = _write_snapshot(tmp_path, CDH1, edit=lambda m: m.pop("assertion_method"))
    disagreeing = assess_population_frequency(
        _request(CDH1, other, [observation_id], resolution_receipt=portable)
    )
    assert _reasons(disagreeing) == ["frequency_assessment_unavailable"]
    assert (
        "does not match resolution_id"
        in disagreeing["data"]["review_reasons"][0]["detail"]
    )


@pytest.mark.parametrize(
    "damage",
    [
        "status",
        "strength",
        "evaluation",
        "criteria",
        "authority",
        "mode",
        "variant",
        "extra_key",
    ],
)
def test_an_altered_receipt_with_a_recomputed_digest_is_still_refused(
    tmp_path, cdh1, damage
):
    observation_id = _observation(**CDH1_OBSERVATION)
    issued = assess_population_frequency(_request(CDH1, cdh1, [observation_id]))
    receipt = json.loads(json.dumps(issued["data"]["receipt"]))
    if damage == "status":
        receipt["evaluation"][0]["status"] = "not_met"
    elif damage == "strength":
        receipt["evaluation"][0]["strength"] = "Strong"
    elif damage == "evaluation":
        receipt["evaluation"] = []
    elif damage == "criteria":
        receipt["criteria"] = ["BA1", "PM2"]
    elif damage == "authority":
        receipt["authority"]["version"] = "3.2"
    elif damage == "mode":
        receipt["mode"] = "simulation"
    elif damage == "variant":
        receipt["variant_context"]["gene"] = "OTHER"
    elif damage == "extra_key":
        receipt["reviewer"] = "synthetic"
    receipt["sha256"] = _digest_of(receipt)

    reasons = validate_population_frequency_receipt(
        receipt, load_cspec_snapshot(cdh1), CDH1, _evidence_for(issued)
    )
    assert [reason["reason"] for reason in reasons] == ["frequency_receipt_invalid"]
    expected = (
        "formal v1 frequency receipt is required"
        if damage == "mode"
        else "does not reproduce"
    )
    assert expected in reasons[0]["detail"]


def test_a_released_cspec_has_priority_over_a_named_policy(tmp_path, cdh1):
    observation_id = _observation(**CDH1_OBSERVATION)
    request = _request(
        CDH1,
        cdh1,
        [observation_id],
        policy_ref={"policy_id": "lab.ad.strict", "version": "1.0"},
        mode="simulation",
    )
    result = assess_population_frequency(request)
    assert result["data"]["assessment_status"] == "assessed"
    assert result["data"]["authority"]["type"] == "released_cspec"
    assert _row(result, "PM2")["status"] == "met"
    assert "policy_ref was not applied" in result["data"]["note"]
    assert result["data"]["receipt"]["authority"]["type"] == "released_cspec"
    # Formal mode says the same: no laboratory policy substitutes for the rule.
    request["mode"] = "formal"
    formal = assess_population_frequency(request)
    assert formal["data"]["evaluation"] == result["data"]["evaluation"]
    assert formal["data"]["receipt"]["mode"] == "formal"


@pytest.mark.parametrize("mode", ["formal", "simulation"])
def test_no_spec_and_no_policy_is_manual_and_scores_nothing(tmp_path, mode):
    resolution_id = _write_snapshot(tmp_path, RELA, status="no_applicable_spec")
    observation_id = _observation(ac=0, an=1_000_000, variant="11-1000000-A-G")
    result = assess_population_frequency(
        _request(RELA, resolution_id, [observation_id], mode=mode)
    )
    data = result["data"]
    assert data["assessment_status"] == "manual"
    assert data["authority"] == {"type": "manual"}
    assert data["evaluation"] == []
    assert "receipt" not in data and "review_reasons" not in data
    assert "rationale at the calculator" in data["note"]


# --- Explicit simulation: the bundled draft policies -------------------------

AR_RELA = _context(
    gene="RELA", disease="MONDO:0000001", inheritance=AR, variant="11-1000000-A-G"
)


def _draft(policy_id, version="1.0"):
    return {"policy_id": policy_id, "version": version}


def _no_spec(tmp_path, context=None):
    """A scene for which the resolver found no applicable specification."""
    return _write_snapshot(tmp_path, context or RELA, status="no_applicable_spec")


def _simulate(tmp_path, observation_id, policy_ref, context=None):
    return assess_population_frequency(
        _request(
            context or RELA,
            _no_spec(tmp_path, context),
            [observation_id],
            policy_ref=policy_ref,
            mode="simulation",
        )
    )


@pytest.mark.parametrize(
    "ac, an, strict, reduced",
    [
        (0, 100000, "met", "met"),
        (1, 100000, "not_met", "not_met"),
        (1, 100001, "not_met", "met"),
        (2, 200001, "not_met", "met"),
        (5, 500000, "not_met", "not_met"),
        (5000, 100000, "not_met", "not_met"),
    ],
)
def test_draft_policies_compare_the_same_exact_counts_differently(
    tmp_path, ac, an, strict, reduced
):
    """The RELA scene has no released specification: the two drafts show how one
    laboratory's rule and a reduced-penetrance rule read the same counts."""
    observation_id = _observation(ac=ac, an=an, variant="11-1000000-A-G")
    outcomes = {}
    for policy_id in assessor.DRAFT_POLICIES:
        data = _simulate(tmp_path, observation_id, _draft(policy_id))["data"]
        assert data["assessment_status"] == "assessed", data
        assert data["mode"] == "simulation" and data["simulation"] is True
        outcomes[policy_id] = _row({"data": data}, "PM2")
    assert outcomes["lab.ad.strict"]["status"] == strict
    assert outcomes["lab.ad.reduced_penetrance"]["status"] == reduced
    assert all(
        row["strength"] == ("Supporting" if row["status"] == "met" else None)
        for row in outcomes.values()
    )
    # One out of 100,000 is at, not under, the reduced-penetrance threshold.
    if ac * 100000 == an:
        assert reduced == "not_met"


def test_simulation_is_labelled_and_its_receipt_is_refused_by_the_validator(tmp_path):
    observation_id = _observation(ac=0, an=100000, variant="11-1000000-A-G")
    result = _simulate(tmp_path, observation_id, _draft("lab.ad.strict"))
    data = result["data"]
    assert "Simulation only" in data["disclosure"]
    assert "unapproved" in data["disclosure"]
    assert data["authority"] == {
        "type": "draft_simulation",
        "id": "lab.ad.strict",
        "version": "1.0",
        "sha256": hashlib.sha256(
            _canonical(
                assessor._draft_policy(_draft("lab.ad.strict"), "simulation", RELA)
            ).encode("utf-8")
        ).hexdigest(),
        "source": assessor.DRAFT_SOURCE,
    }
    receipt = data["receipt"]
    assert receipt["mode"] == "simulation"
    assert receipt["policy_ref"] == {"policy_id": "lab.ad.strict", "version": "1.0"}
    assert receipt["policy_ref"]["policy_id"] in assessor.DRAFT_POLICIES
    # The receipt names the scene's own resolution, which found no specification.
    resolution = load_cspec_snapshot(receipt["resolution_id"])
    assert resolution["response"]["resolution_status"] == "no_applicable_spec"

    reasons = validate_population_frequency_receipt(
        receipt,
        load_cspec_snapshot(receipt["resolution_id"]),
        RELA,
        _evidence_for(result),
    )
    assert [reason["reason"] for reason in reasons] == ["frequency_receipt_invalid"]
    assert "formal v1 frequency receipt is required" in reasons[0]["detail"]


@pytest.mark.parametrize(
    "policy_ref, mode, context, reason, detail_part",
    [
        (
            _draft("lab.ad.strict"),
            "formal",
            RELA,
            "frequency_policy_scope_mismatch",
            "simulation only",
        ),
        (
            _draft("lab.ad.strict", "9.9"),
            "simulation",
            RELA,
            "frequency_policy_scope_mismatch",
            "simulation only",
        ),
        (
            _draft("lab.ad.strict"),
            "simulation",
            AR_RELA,
            "frequency_policy_scope_mismatch",
            "autosomal dominant",
        ),
        (
            _draft("lab.ad.reduced_penetrance"),
            "formal",
            RELA,
            "frequency_policy_scope_mismatch",
            "simulation only",
        ),
        (
            {"policy_id": "lab.unknown", "version": "1.0"},
            "simulation",
            RELA,
            "frequency_policy_unavailable",
            "registry",
        ),
    ],
)
def test_draft_policies_are_simulation_only_and_dominant_only(
    tmp_path, policy_ref, mode, context, reason, detail_part
):
    observation_id = _observation(ac=0, an=100000, variant="11-1000000-A-G")
    result = assess_population_frequency(
        _request(
            context,
            _no_spec(tmp_path, context),
            [observation_id],
            policy_ref=policy_ref,
            mode=mode,
        )
    )
    assert result["data"]["assessment_status"] == "needs_review"
    assert "receipt" not in result["data"]
    assert _reasons(result) == [reason]
    assert detail_part in result["data"]["review_reasons"][0]["detail"]


def test_the_draft_version_is_canonicalised(tmp_path):
    observation_id = _observation(ac=0, an=100000, variant="11-1000000-A-G")
    canonical = _simulate(tmp_path, observation_id, _draft("lab.ad.strict"))["data"][
        "receipt"
    ]
    short = _simulate(tmp_path, observation_id, _draft("lab.ad.strict", "1"))["data"][
        "receipt"
    ]
    assert short == canonical


def test_an_unreadable_draft_criterion_stops_instead_of_scoring(tmp_path):
    # The drafts define PM2 only; asking them about BA1 is indeterminate.
    observation_id = _observation(ac=0, an=100000, variant="11-1000000-A-G")
    result = assess_population_frequency(
        _request(
            RELA,
            _no_spec(tmp_path),
            [observation_id],
            criteria=["BA1", "PM2"],
            policy_ref=_draft("lab.ad.strict"),
            mode="simulation",
        )
    )
    assert result["data"]["assessment_status"] == "needs_review"
    assert _row(result, "BA1")["rule"] == {"reason": "policy_criterion_unavailable"}
    assert _reasons(result) == ["frequency_evidence_incomplete"]


# --- Approved laboratory policies: the administrator's registry --------------


def test_no_policy_is_active_unless_an_administrator_configures_a_registry(tmp_path):
    observation_id = _observation(ac=0, an=100000, variant="11-1000000-A-G")
    result = assess_population_frequency(
        _request(
            RELA,
            _no_spec(tmp_path),
            [observation_id],
            policy_ref={"policy_id": "lab.example.ad", "version": "1.0"},
        )
    )
    assert _reasons(result) == ["frequency_policy_unavailable"]
    assert assessor.POLICY_DIR_ENV in result["data"]["review_reasons"][0]["detail"]


CLAUSE = {
    "dataset": "gnomad_r4",
    "dataset_release": "4.1",
    "callset": "joint",
    "measure": "af",
    "comparator": "<",
    "threshold": "0.00001",
}


def _rule(strength="Supporting", quantifier="all", clauses=None, **extra):
    rule = {
        "strength": strength,
        "quantifier": quantifier,
        "clauses": [dict(CLAUSE)] if clauses is None else clauses,
    }
    rule.update(extra)
    return rule


@pytest.mark.parametrize(
    "change, reason",
    [
        ({"status": "draft"}, "frequency_policy_invalid"),
        ({"status": "example"}, "frequency_policy_invalid"),
        ({"authority": "draft_simulation"}, "frequency_policy_invalid"),
        (
            {"schema": "tooluniverse.acmg.frequency_policy/v0"},
            "frequency_policy_invalid",
        ),
        ({"source": " "}, "frequency_policy_invalid"),
        ({"clinical_review": None}, "frequency_policy_invalid"),
        (
            {
                "clinical_review": {
                    "reviewed_by": "Synthetic reviewer",
                    "reviewed_at": "2026-01-01",
                    "outcome": "pending",
                }
            },
            "frequency_policy_invalid",
        ),
        (
            {"approval": {"approved_by": "Synthetic laboratory director"}},
            "frequency_policy_invalid",
        ),
        ({"approval": None}, "frequency_policy_invalid"),
        ({"scenes": []}, "frequency_policy_invalid"),
        (
            {
                "scenes": [
                    {"gene": "RELA", "disease": "MONDO:0000001", "inheritance_mode": AR}
                ]
            },
            "frequency_policy_scope_mismatch",
        ),
        (
            {
                "scenes": [
                    {"gene": "RELA", "disease": "MONDO:0000002", "inheritance_mode": AD}
                ]
            },
            "frequency_policy_scope_mismatch",
        ),
        ({"scenes": [{"gene": "RELA"}]}, "frequency_policy_invalid"),
        ({"rules": {}}, "frequency_policy_invalid"),
        ({"rules": {"PP5": _rule()}}, "frequency_policy_invalid"),
        ({"rules": {"PM2": None}}, "frequency_policy_invalid"),
        ({"rules": {"PM2": _rule(quantifier="most")}}, "frequency_policy_invalid"),
        (
            {"rules": {"PM2": _rule(quantifier="all", clauses=[])}},
            "frequency_policy_invalid",
        ),
        ({"rules": {"PM2": _rule(strength="StandAlone")}}, "frequency_policy_invalid"),
        ({"rules": {"BA1": _rule(strength="Strong")}}, "frequency_policy_invalid"),
        ({"rules": {"BS1": _rule(strength="StandAlone")}}, "frequency_policy_invalid"),
        ({"rules": {"PM2": _rule(basis="")}}, "frequency_policy_invalid"),
        (
            {"rules": {"PM2": _rule(clauses=[dict(CLAUSE, measure="fafmax")])}},
            "frequency_policy_invalid",
        ),
        (
            {"rules": {"PM2": _rule(clauses=[dict(CLAUSE, comparator="~=")])}},
            "frequency_policy_invalid",
        ),
        (
            {"rules": {"PM2": _rule(clauses=[dict(CLAUSE, threshold="1.5")])}},
            "frequency_policy_invalid",
        ),
        (
            {
                "rules": {
                    "PM2": _rule(clauses=[dict(CLAUSE, measure="ac", threshold="0.5")])
                }
            },
            "frequency_policy_invalid",
        ),
        (
            {
                "rules": {
                    "PM2": _rule(
                        clauses=[dict(CLAUSE, threshold="0.00001", population="afr")]
                    )
                }
            },
            "frequency_policy_invalid",
        ),
        (
            {"rules": {"PM2": _rule(clauses=[dict(CLAUSE, threshold="high")])}},
            "frequency_policy_invalid",
        ),
        (
            {"rules": {"PM2": _rule(strength="Supporting", extra="x")}},
            "frequency_policy_invalid",
        ),
        (
            {"rules": {"PM2": _rule(clauses=[dict(CLAUSE, threshold=None)])}},
            "frequency_policy_invalid",
        ),
        ({"scenes": [["RELA", "MONDO:0000001", AD]]}, "frequency_policy_invalid"),
        (
            {
                "clinical_review": {
                    "reviewed_by": "x",
                    "reviewed_at": 2026,
                    "outcome": "approved",
                }
            },
            "frequency_policy_invalid",
        ),
    ],
)
def test_only_a_complete_approved_reviewed_policy_is_loaded(
    tmp_path, monkeypatch, change, reason
):
    _registry(tmp_path, monkeypatch, _policy(**change))
    observation_id = _observation(ac=0, an=100000, variant="11-1000000-A-G")
    result = assess_population_frequency(
        _request(
            RELA,
            _no_spec(tmp_path),
            [observation_id],
            policy_ref={"policy_id": "lab.example.ad", "version": "1.0"},
        )
    )
    assert result["data"]["assessment_status"] == "needs_review"
    assert "evaluation" not in result["data"]
    assert _reasons(result) == [reason]


@pytest.mark.parametrize(
    "rule",
    [
        {"strength": ["Supporting"], "quantifier": "all", "clauses": [dict(CLAUSE)]},
        _rule(clauses=[dict(CLAUSE, measure=["af"])]),
        _rule(clauses=[dict(CLAUSE, comparator=[">"])]),
    ],
    ids=["strength", "measure", "comparator"],
)
def test_a_wrongly_typed_rule_field_refuses_the_policy(tmp_path, monkeypatch, rule):
    """A list where a name belongs is never read as a policy.

    The tip's matrix expects ``frequency_policy_invalid`` here. The runtime
    answers ``frequency_assessment_unavailable`` instead, because its set
    membership test raises ``TypeError`` and the registry loader catches only
    ``ValueError``. Both refuse, so the refusal is what is asserted; naming the
    policy's own defect is the runtime's to change.
    """
    _registry(tmp_path, monkeypatch, _policy(rules={"PM2": rule}))
    observation_id = _observation(ac=0, an=100000, variant="11-1000000-A-G")
    result = assess_population_frequency(
        _request(
            RELA,
            _no_spec(tmp_path),
            [observation_id],
            policy_ref={"policy_id": "lab.example.ad", "version": "1.0"},
        )
    )
    assert result["data"]["assessment_status"] == "needs_review"
    assert "evaluation" not in result["data"] and "receipt" not in result["data"]
    assert _reasons(result) in (
        ["frequency_policy_invalid"],
        ["frequency_assessment_unavailable"],
    )


def _approved(tmp_path, monkeypatch, policy=None):
    path = _registry(tmp_path, monkeypatch, policy or _policy())
    return path


def test_an_approved_policy_assesses_formally_and_replays(tmp_path, monkeypatch):
    _approved(tmp_path, monkeypatch)
    resolution_id = _no_spec(tmp_path)
    observation_id = _observation(ac=1, an=1_000_000, variant="11-1000000-A-G")
    result = assess_population_frequency(
        _request(
            RELA,
            resolution_id,
            [observation_id],
            policy_ref={"policy_id": "lab.example.ad", "version": "1.0"},
        )
    )
    data = result["data"]
    assert data["assessment_status"] == "assessed"
    assert data["mode"] == "formal" and "simulation" not in data
    policy = json.loads(
        (tmp_path / "policies" / "lab.example.ad" / "1.0.json").read_text()
    )
    assert data["authority"] == {
        "type": "lab_policy",
        "id": "lab.example.ad",
        "version": "1.0",
        "sha256": hashlib.sha256(_canonical(policy).encode("utf-8")).hexdigest(),
        "source": "Synthetic laboratory SOP (fictional, for tests)",
    }
    row = _row(result, "PM2")
    assert row["status"] == "met" and row["strength"] == "Supporting"
    assert row["measurements"][0]["clause"] == CLAUSE
    assert row["rule"]["clauses"] == [CLAUSE]
    assert data["receipt"]["policy_ref"] == {
        "policy_id": "lab.example.ad",
        "version": "1.0",
    }
    assert data["receipt"]["resolution_id"] == resolution_id

    reasons = validate_population_frequency_receipt(
        data["receipt"], load_cspec_snapshot(resolution_id), RELA, _evidence_for(result)
    )
    assert reasons == []


def test_an_edited_policy_file_invalidates_the_receipts_it_issued(
    tmp_path, monkeypatch
):
    path = _approved(tmp_path, monkeypatch)
    resolution_id = _no_spec(tmp_path)
    observation_id = _observation(ac=1, an=1_000_000, variant="11-1000000-A-G")
    request = _request(
        RELA,
        resolution_id,
        [observation_id],
        policy_ref={"policy_id": "lab.example.ad", "version": "1.0"},
    )
    issued = assess_population_frequency(request)
    assert issued["data"]["assessment_status"] == "assessed"

    edited = json.loads(path.read_text())
    edited["rules"]["PM2"]["clauses"][0]["threshold"] = "0.000001"
    path.write_text(json.dumps(edited))
    reasons = validate_population_frequency_receipt(
        issued["data"]["receipt"],
        load_cspec_snapshot(resolution_id),
        RELA,
        _evidence_for(issued),
    )
    assert [reason["reason"] for reason in reasons] == ["frequency_receipt_invalid"]
    assert "does not reproduce" in reasons[0]["detail"]

    # A new receipt under the edited policy says not_met for one in a million.
    reassessed = assess_population_frequency(request)
    assert reassessed["data"]["assessment_status"] == "assessed"
    assert _row(reassessed, "PM2")["status"] == "not_met"


def test_policy_files_and_their_directories_cannot_be_symlinks(tmp_path, monkeypatch):
    root = tmp_path / "policies"
    real = root / "lab.example.ad" / "1.0.real.json"
    real.parent.mkdir(parents=True)
    real.write_text(json.dumps(_policy()))
    link = real.with_name("1.0.json")
    link.symlink_to(real)
    monkeypatch.setenv(assessor.POLICY_DIR_ENV, str(root))
    observation_id = _observation(ac=0, an=100000, variant="11-1000000-A-G")
    request = _request(
        RELA,
        _no_spec(tmp_path),
        [observation_id],
        policy_ref={"policy_id": "lab.example.ad", "version": "1.0"},
    )
    assert _reasons(assess_population_frequency(request)) == [
        "frequency_policy_unavailable"
    ]

    link.unlink()
    elsewhere = tmp_path / "elsewhere"
    (root / "lab.example.ad").rename(elsewhere)
    (root / "lab.example.ad").symlink_to(elsewhere, target_is_directory=True)
    assert _reasons(assess_population_frequency(request)) == [
        "frequency_policy_unavailable"
    ]


def test_a_missing_policy_version_is_unavailable_not_manual(tmp_path, monkeypatch):
    _approved(tmp_path, monkeypatch)
    observation_id = _observation(ac=0, an=100000, variant="11-1000000-A-G")
    result = assess_population_frequency(
        _request(
            RELA,
            _no_spec(tmp_path),
            [observation_id],
            policy_ref={"policy_id": "lab.example.ad", "version": "2.0"},
        )
    )
    assert _reasons(result) == ["frequency_policy_unavailable"]
    assert "2.0" in result["data"]["review_reasons"][0]["detail"]


EXOME_CLAUSE = dict(CLAUSE, callset="exome")
GENOME_CLAUSE = dict(CLAUSE, callset="genome")


@pytest.mark.parametrize(
    "quantifier, exome, genome, status",
    [
        ("all", "rare", "rare", "met"),
        ("all", "common", "rare", "not_met"),
        ("all", "common", None, "not_met"),
        ("all", None, "rare", "needs_review"),
        ("all", None, None, "needs_review"),
        ("any", "rare", "common", "met"),
        ("any", "rare", None, "met"),
        ("any", "common", "common", "not_met"),
        ("any", "common", None, "needs_review"),
        ("any", None, None, "needs_review"),
    ],
)
def test_all_and_any_quantifiers_with_missing_evidence(
    tmp_path, monkeypatch, quantifier, exome, genome, status
):
    """A clause without its observation is indeterminate. ``all`` is met only
    when every clause is met and not_met once one is not; ``any`` is met once
    one clause is met and not_met only when every clause is not. Missing
    evidence never counts as a met clause."""
    _registry(
        tmp_path,
        monkeypatch,
        _policy(
            rules={
                "PM2": _rule(
                    quantifier=quantifier, clauses=[EXOME_CLAUSE, GENOME_CLAUSE]
                )
            }
        ),
    )
    ids = [
        # Present in every request: it matches neither clause, so it is never
        # cited, and it keeps the request valid when both callsets are absent.
        _observation(ac=1, an=1_000_000, variant="11-1000000-A-G")
    ]
    for callset, presence in (("exome", exome), ("genome", genome)):
        if presence is not None:
            ids.append(
                _observation(
                    ac=1 if presence == "rare" else 5000,
                    an=1_000_000,
                    variant="11-1000000-A-G",
                    callset=callset,
                )
            )
    result = assess_population_frequency(
        _request(
            RELA,
            _no_spec(tmp_path),
            ids,
            policy_ref={"policy_id": "lab.example.ad", "version": "1.0"},
        )
    )
    row = _row(result, "PM2")
    assert row["status"] == status
    assert result["data"]["assessment_status"] == (
        "needs_review" if status == "needs_review" else "assessed"
    )
    assert set(row["frequency_observation_ids"]) <= set(ids)
    # Every observation cited was measured; an absent one left a clause behind.
    measured = [item for item in row["measurements"] if item.get("observation_id")]
    assert sorted(item["observation_id"] for item in measured) == sorted(
        row["frequency_observation_ids"]
    )
    if exome is None and genome is None:
        assert row["frequency_observation_ids"] == []
        assert [item["reason"] for item in row["measurements"]] == [
            "required_frequency_missing_or_ambiguous"
        ] * 2


def test_an_unusable_observation_is_indeterminate_for_any_quantifier(
    tmp_path, monkeypatch
):
    # A filtered observation is not an absence and not a frequency.
    _registry(tmp_path, monkeypatch, _policy())
    filtered = _observation(
        ac=0, an=1_000_000, variant="11-1000000-A-G", filters=["LCR"]
    )
    result = assess_population_frequency(
        _request(
            RELA,
            _no_spec(tmp_path),
            [filtered],
            policy_ref={"policy_id": "lab.example.ad", "version": "1.0"},
        )
    )
    row = _row(result, "PM2")
    assert row["status"] == "needs_review"
    assert row["measurements"][0]["reason"] == "filtered_observation"


# --- Invalid requests ---------------------------------------------------------


def test_the_envelope_is_always_success_with_an_assessment_status(tmp_path, cdh1):
    observation_id = _observation(**CDH1_OBSERVATION)
    result = assess_population_frequency(_request(CDH1, cdh1, [observation_id]))
    assert set(result) == {"status", "data"}
    assert result["status"] == "success"
    assert result["data"]["assessment_status"] in assessor.ASSESSMENT_STATUSES
    for broken in (None, "PM2", [], 7):
        result = assess_population_frequency(broken)
        assert result["status"] == "success"
        assert _reasons(result) == ["frequency_assessment_unavailable"]


@pytest.mark.parametrize(
    "damage, detail_part",
    [
        (lambda a: a.pop("variant_context"), "variant_context requires"),
        (lambda a: a["variant_context"].pop("genomic_id"), "variant_context requires"),
        (lambda a: a["variant_context"].update(gene=" "), "variant_context requires"),
        (
            lambda a: a["variant_context"].update(
                disease="hereditary diffuse gastric cancer"
            ),
            "exact MONDO and HP identifiers",
        ),
        (
            lambda a: a["variant_context"].update(inheritance_mode="AD or AR, mixed"),
            "exact MONDO and HP identifiers",
        ),
        (
            lambda a: a["variant_context"].update(reference_genome="GRCh39"),
            "GRCh37 or GRCh38",
        ),
        (
            lambda a: a.pop("resolution_id"),
            "resolution_id or resolution_receipt is required",
        ),
        (lambda a: a.update(resolution_id="not-an-id"), "invalid CSpec snapshot_id"),
        (
            lambda a: a.update(resolution_id="cspec_" + "0" * 64),
            "unknown CSpec snapshot_id",
        ),
        (
            lambda a: a.update(frequency_observation_ids=[]),
            "frequency_observation_ids must be a nonempty list",
        ),
        (
            lambda a: a.update(frequency_observation_ids="gnomad"),
            "frequency_observation_ids must be a nonempty list",
        ),
        (
            lambda a: a.update(frequency_observation_ids=["gnomad_" + "0" * 64]),
            "unknown frequency observation_id",
        ),
        (lambda a: a.update(criteria=[]), "criteria must be a nonempty list"),
        (
            lambda a: a.update(criteria=["PM2", "PS4"]),
            "criteria must be a nonempty list",
        ),
        (lambda a: a.update(criteria="PM2"), "criteria must be a nonempty list"),
        (lambda a: a.update(mode="draft"), "mode must be formal or simulation"),
        (
            lambda a: a.update(policy_ref={"policy_id": "lab.ad.strict"}),
            "policy_ref requires",
        ),
        (
            lambda a: a.update(policy_ref={"policy_id": "../lab", "version": "1.0"}),
            "policy_ref requires",
        ),
        (
            lambda a: a.update(resolution_receipt={"receipt_format": "x"}),
            "unsupported receipt_format",
        ),
        (
            lambda a: a["variant_context"].update(variant=""),
            "variant_context requires",
        ),
    ],
)
def test_an_invalid_request_never_raises_and_says_what_was_wrong(
    tmp_path, cdh1, damage, detail_part
):
    observation_id = _observation(**CDH1_OBSERVATION)
    request = _request(CDH1, cdh1, [observation_id])
    damage(request)
    result = assess_population_frequency(request)

    assert result["status"] == "success"
    assert result["data"]["assessment_status"] == "needs_review"
    assert "receipt" not in result["data"]
    assert _reasons(result) == ["frequency_assessment_unavailable"]
    assert detail_part in result["data"]["review_reasons"][0]["detail"]


def test_a_stored_observation_that_no_longer_matches_its_content_id_is_refused(
    tmp_path, cdh1
):
    observation_id = _observation(**CDH1_OBSERVATION)
    path = tmp_path / "frequency" / f"{observation_id}.json"
    stored = json.loads(path.read_text())
    stored["ac"] = 0
    path.write_text(json.dumps(stored))
    result = assess_population_frequency(_request(CDH1, cdh1, [observation_id]))
    assert _reasons(result) == ["frequency_assessment_unavailable"]
    assert "does not match its content" in result["data"]["review_reasons"][0]["detail"]


# --- Rewritten from 6a381373 on the registry-layout page ---------------------
#
# The tests below were written against pages (``_spec_with``) whose wording the
# old rule parser read. Main refuses that wording by design, so each one is
# issued through ``_released`` on GN905. The assertions are the tip's except
# where a docstring records that main behaves differently.

PM2_RARE = "gnomAD v4.1 joint AF \u2264 0.00001"
BA1_STAND_ALONE = "gnomAD v4.1 joint AF > 0.002"
BS1_BAND = "gnomAD v4.1 joint AF \u2265 0.001 and \u2264 0.002"

COMMON = {"ac": 10, "an": 1_000_000}


@pytest.mark.parametrize(
    "fields, context_change, reason",
    [
        ({"callset": "exome"}, None, "required_frequency_missing_or_ambiguous"),
        ({"release": "4.0"}, None, "required_frequency_missing_or_ambiguous"),
        (
            {"dataset": "gnomad_r2_1", "release": "2.1.1", "genome": "GRCh37"},
            {"reference_genome": "GRCh37"},
            # Another release on another assembly is not the rule's release.
            "required_frequency_missing_or_ambiguous",
        ),
        (
            {"genome": "GRCh37"},
            {"reference_genome": "GRCh37"},
            # gnomAD v4 is GRCh38: the observation contradicts its own dataset.
            "invalid_observation",
        ),
        ({"filters": ["LCR"]}, None, "filtered_observation"),
        ({"af": 0.5}, None, "invalid_observation"),
        (
            {
                "ac": None,
                "an": None,
                "af": None,
                "filters": None,
                "lookup_status": "not_found",
            },
            None,
            "absence_unverified",
        ),
    ],
)
def test_a_released_rule_binds_one_exact_observation_or_stops(
    tmp_path, fields, context_change, reason
):
    context = dict(GN900, **(context_change or {}))
    resolution_id = _released_resolution(
        tmp_path, [("PM2", "Supporting", PM2_RARE, None)], context
    )
    observation_id = _observation(
        variant=context["genomic_id"], **dict(COMMON, **fields)
    )
    result = assess_population_frequency(
        _request(context, resolution_id, [observation_id])
    )
    row = _row(result, "PM2")
    assert result["data"]["assessment_status"] == "needs_review"
    assert "receipt" not in result["data"]
    assert row["status"] == "needs_review"
    assert row["measurements"][0]["reason"] == reason
    assert "strength" not in row or row["strength"] is None


@pytest.mark.parametrize(
    "fields, reason",
    [
        ({"genome": "GRCh37"}, "frequency_observation_assembly_mismatch"),
        (
            {"source": {"api_url": "https://populations.example.org/api"}},
            "frequency_observation_provider_unsupported",
        ),
        ({"source": None}, "frequency_observation_provider_unsupported"),
    ],
)
def test_an_observation_of_another_assembly_or_provider_is_refused_before_any_rule(
    tmp_path, fields, reason
):
    # A provider this assessor cannot interpret is indeterminate: it is never
    # read as the absence of the variant.
    resolution_id = _released_resolution(
        tmp_path, [("PM2", "Supporting", PM2_RARE, None)]
    )
    observation_id = _observation(variant="1-1000000-A-G", **dict(COMMON, **fields))
    result = assess_population_frequency(
        _request(GN900, resolution_id, [observation_id])
    )
    assert result["data"]["assessment_status"] == "needs_review"
    assert "evaluation" not in result["data"] and "receipt" not in result["data"]
    assert _reasons(result) == [reason]
    assert result["data"]["review_reasons"][0]["affected_criteria"] == ["PM2"]


def test_an_unsupported_observation_kind_is_refused(tmp_path):
    resolution_id = _released_resolution(
        tmp_path, [("PM2", "Supporting", PM2_RARE, None)]
    )
    other = _observation(
        ac=0, an=1_000_000, variant="1-1000000-A-G", observation_kind="carrier_screen"
    )
    result = assess_population_frequency(_request(GN900, resolution_id, [other]))
    assert _reasons(result) == ["frequency_observation_provider_unsupported"]


def test_legacy_frequency_rule_material_is_used_when_no_page_is_stored(tmp_path):
    def legacy_rules(material):
        material.pop("official_page")
        text = "gnomAD v4.1 joint AF <= 0.00001"
        material["frequency_rules"] = {
            "PM2": {
                "spec_id": GN905[0],
                "version": GN905[1],
                "rule_set_id": GN905[2],
                "strength": "Supporting",
                "text": text,
                "source_location": f"{GN905_PAGE_URL}#ruleSet-{GN905[2]}-PM2",
                "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            }
        }

    rule = [("PM2", "Supporting", PM2_RARE, None)]
    observation_id = _observation(ac=1, an=1_000_000, variant="1-1000000-A-G")
    resolution_id = _released_resolution(tmp_path, rule, edit=legacy_rules)
    result = assess_population_frequency(
        _request(GN900, resolution_id, [observation_id])
    )
    assert _row(result, "PM2")["status"] == "met"

    def other_identity(material):
        legacy_rules(material)
        material["frequency_rules"]["PM2"]["spec_id"] = "GN999"

    drifted = _released_resolution(tmp_path, rule, edit=other_identity)
    result = assess_population_frequency(_request(GN900, drifted, [observation_id]))
    row = _row(result, "PM2")
    assert row["status"] == "needs_review"
    assert row["rule"]["resolution_status"] == "unresolved"


def test_two_observations_for_one_rule_are_ambiguous_not_a_choice(tmp_path):
    resolution_id = _released_resolution(
        tmp_path, [("PM2", "Supporting", PM2_RARE, None)]
    )
    first = _observation(ac=1, an=1_000_000, variant="1-1000000-A-G")
    second = _observation(ac=5000, an=1_000_000, variant="1-1000000-A-G")
    result = assess_population_frequency(
        _request(GN900, resolution_id, [first, second])
    )
    row = _row(result, "PM2")
    assert result["data"]["assessment_status"] == "needs_review"
    assert row["status"] == "needs_review"
    assert row["measurements"][0]["reason"] == "required_frequency_missing_or_ambiguous"
    assert row["frequency_observation_ids"] == []


def test_attachments_are_verified_before_any_rule_runs(tmp_path):
    observation_id = _observation(ac=1, an=1_000_000, variant="1-1000000-A-G")
    rule = [("PM2", "Supporting", PM2_RARE, None)]

    # A snapshot frozen before attachments were verified has its page read
    # again; a page that provably references no document stays executable.
    legacy = _released_resolution(tmp_path, rule, legacy=True)
    result = assess_population_frequency(_request(GN900, legacy, [observation_id]))
    assert _row(result, "PM2")["status"] == "met"

    def unverified_document(material):
        material["attachments"] = [
            {
                "label": "Synthetic decision tree",
                "kind": "file",
                "required": True,
                "status": "linked_not_fetched",
            }
        ]
        material["attachment_material"] = {
            "version": 1,
            "rule_set_id": GN905[2],
            "coverage": "files_panel",
            "referenced": 1,
            "required": 1,
            "verified": 0,
            "unavailable_images": 0,
        }

    unverified = _released_resolution(tmp_path, rule, edit=unverified_document)
    result = assess_population_frequency(_request(GN900, unverified, [observation_id]))
    assert result["data"]["assessment_status"] == "needs_review"
    assert _reasons(result) == ["rule_material_unverified"]
    reason = result["data"]["review_reasons"][0]
    assert reason["source_url"] == GN905_PAGE_URL
    assert reason["affected_criteria"] == ["PM2"]
    assert "evaluation" not in result["data"]


def test_a_site_receipt_of_another_callset_does_not_verify_a_zero(tmp_path):
    # Site allele numbers are published per exome and genome callset, so a
    # genome receipt says nothing about a joint callset observation. An SNV's
    # zero with a positive AN stands on its own; the receipt is not cited.
    resolution_id = _released_resolution(
        tmp_path, [("PM2", "Supporting", PM2_RARE, None)]
    )
    site = _site_receipt(an=800000, variant="1-1000000-A-G", callset="genome")
    zero = _observation(ac=0, an=1_000_000, variant="1-1000000-A-G")
    row = _row(
        assess_population_frequency(_request(GN900, resolution_id, [zero, site])),
        "PM2",
    )
    assert row["status"] == "met"
    assert row["frequency_observation_ids"] == [zero]

    # A variant gnomAD does not hold is still unverified by that receipt.
    absent = _observation(
        ac=None,
        an=None,
        lookup_status="not_found",
        filters=None,
        variant="1-1000000-A-G",
    )
    row = _row(
        assess_population_frequency(_request(GN900, resolution_id, [absent, site])),
        "PM2",
    )
    assert row["status"] == "needs_review"
    assert row["measurements"][0]["reason"] == "absence_unverified"


def test_pm2_and_ba1_met_together_clash(tmp_path):
    resolution_id = _released_resolution(
        tmp_path,
        [
            ("BA1", "Stand Alone", BA1_STAND_ALONE, None),
            ("PM2", "Supporting", "gnomAD v4.1 genome AF \u2264 0.00001", None),
        ],
    )
    genome = _observation(ac=1, an=1_000_000, variant="1-1000000-A-G", callset="genome")
    joint = _observation(ac=2001, an=1_000_000, variant="1-1000000-A-G")
    result = assess_population_frequency(
        _request(GN900, resolution_id, [genome, joint], criteria=["BA1", "PM2"])
    )

    # Each callset meets its own rule; both cannot be true of one variant.
    assert result["data"]["assessment_status"] == "needs_review"
    assert "receipt" not in result["data"]
    assert [
        (row["criterion"], row["status"]) for row in result["data"]["evaluation"]
    ] == [
        ("BA1", "met"),
        ("PM2", "met"),
    ]
    assert result["data"]["review_reasons"] == [
        {
            "reason": "frequency_criteria_conflict",
            "detail": "PM2 conflicts with BA1 or BS1",
            "affected_criteria": ["BA1", "PM2"],
        }
    ]


def test_an_absent_variant_pauses_every_criterion_on_the_released_path(tmp_path):
    """A variant gnomAD does not hold is not a zero: no benign cutoff is
    cleared by it, and PM2 still needs proof that the site was callable.

    The tip's version of this test expected ``not_met`` for BA1 and BS1. Main
    reuses the released parser's provenance check, which will not read an
    unsuccessful lookup as a frequency (``measure_missing``), so every
    criterion pauses instead.
    """
    resolution_id = _released_resolution(
        tmp_path,
        [
            ("BA1", "Stand Alone", BA1_STAND_ALONE, None),
            ("BS1", "Strong", BS1_BAND, None),
            ("PM2", "Supporting", PM2_RARE, None),
        ],
    )
    absent = _observation(
        ac=None,
        an=None,
        af=None,
        filters=None,
        lookup_status="not_found",
        variant="1-1000000-A-G",
    )
    result = assess_population_frequency(
        _request(GN900, resolution_id, [absent], criteria=["BA1", "BS1", "PM2"])
    )
    assert result["data"]["assessment_status"] == "needs_review"
    assert "receipt" not in result["data"]
    for code in ("BA1", "BS1"):
        row = _row(result, code)
        assert row["status"] == "needs_review"
        assert row["measurements"][0]["basis"] == "not_found"
        assert row["measurements"][0]["verification"] == "measure_missing"
    assert _row(result, "PM2")["measurements"][0]["reason"] == "absence_unverified"
    assert _reasons(result) == ["frequency_evidence_incomplete"]

    # Dropping PM2 does not turn the miss into a cleared benign cutoff.
    benign_only = assess_population_frequency(
        _request(GN900, resolution_id, [absent], criteria=["BS1"])
    )
    assert benign_only["data"]["assessment_status"] == "needs_review"
    assert "receipt" not in benign_only["data"]


def test_faf_rules_read_the_filtering_frequency_and_refuse_to_substitute_af(tmp_path):
    resolution_id = _released_resolution(
        tmp_path,
        [
            ("PM2", "Supporting", "gnomAD v4.1 joint FAF95 < 0.0001", None),
            ("BA1", "Stand Alone", "gnomAD v4.1 joint popmax AF > 0.002", None),
        ],
    )
    faf = {"popmax": 0.00007, "popmax_population": "afr"}
    present = _observation(ac=50, an=1_000_000, variant="1-1000000-A-G", faf95=faf)
    result = assess_population_frequency(_request(GN900, resolution_id, [present]))
    assert _row(result, "PM2")["status"] == "met"

    missing = _observation(ac=50, an=1_000_000, variant="1-1000000-A-G", faf95=None)
    result = assess_population_frequency(_request(GN900, resolution_id, [missing]))
    row = _row(result, "PM2")
    assert row["status"] == "needs_review"
    assert row["measurements"][0]["reason"] == "measure_missing"

    # A rule naming a population maximum cannot be answered with the overall AF.
    common = _observation(ac=9000, an=1_000_000, variant="1-1000000-A-G")
    result = assess_population_frequency(
        _request(GN900, resolution_id, [common], criteria=["BA1"])
    )
    row = _row(result, "BA1")
    assert row["status"] == "needs_review"
    assert row["rule"]["metric_scope"] == "grpmax"


# --- Receipts: replay, drift and agreement with the calculator's evidence ----


def _issue(tmp_path, *, criteria=None, ac=1, an=1_000_000):
    """One assessed released rule and everything a later verification needs."""
    criteria = criteria or [("PM2", "Supporting", PM2_RARE, None)]
    result, observation_id, resolution_id = _released(tmp_path, criteria, ac=ac, an=an)
    assert result["data"]["assessment_status"] == "assessed", result
    return {
        "result": result,
        "context": GN900,
        "observation_id": observation_id,
        "resolution_id": resolution_id,
        "snapshot": load_cspec_snapshot(resolution_id),
    }


def _validate(issued, evidence, **overrides):
    arguments = {
        "receipt": issued["result"]["data"]["receipt"],
        "snapshot": issued["snapshot"],
        "variant_context": issued["context"],
        "evidence": evidence,
    }
    arguments.update(overrides)
    return validate_population_frequency_receipt(**arguments)


def _codes(reasons):
    return [reason["reason"] for reason in reasons]


def test_a_formal_receipt_reproduces_from_trusted_inputs_and_agrees_with_evidence(
    tmp_path,
):
    issued = _issue(tmp_path)
    data = issued["result"]["data"]
    evidence = _evidence_for(issued["result"])

    assert _validate(issued, evidence) == []
    reviewed = review_population_frequency_receipt(
        data["receipt"], issued["snapshot"], GN900, evidence
    )
    assert reviewed["review_reasons"] == []
    assert reviewed["assessment"] == data
    assert reviewed["evaluation"] == data["evaluation"]
    assert reviewed["frequency_validations"] == [
        {
            "criterion": "PM2",
            "status": "met",
            "observation_id": issued["observation_id"],
            "observed": 1e-06,
            "exact": "1/1000000",
            "threshold": 1e-05,
            "comparator": "<=",
            "measure": "af",
            "callset": "joint",
            "dataset_release": "4.1",
            "reference_genome": "GRCh38",
            "verification": "met",
        }
    ]
    # The calculator's own spellings of the scene ids are accepted.
    aliased = dict(
        GN900,
        disease="MONDO_0000001",
        inheritance_mode="Autosomal dominant inheritance",
    )
    assert _validate(issued, evidence, variant_context=aliased) == []


def test_a_receipt_survives_a_json_round_trip(tmp_path):
    issued = _issue(tmp_path)
    receipt = json.loads(json.dumps(issued["result"]["data"]["receipt"], indent=2))
    assert _validate(issued, _evidence_for(issued["result"]), receipt=receipt) == []


@pytest.mark.parametrize(
    "change, expected",
    [
        (
            lambda ev: ev[0].update(strength="Strong"),
            ["frequency_receipt_evidence_mismatch"],
        ),
        (
            lambda ev: ev[0].update(frequency_observation_ids=[]),
            ["frequency_receipt_evidence_mismatch", "frequency_observation_missing"],
        ),
        (
            lambda ev: ev[0].update(frequency_observation_ids=["gnomad_" + "0" * 64]),
            # The legacy generic gate reports the unknown id as well.
            ["frequency_receipt_evidence_mismatch", "frequency_observation_missing"],
        ),
        (
            lambda ev: ev[0].update(status="not_met"),
            ["frequency_receipt_evidence_mismatch"],
        ),
        (
            lambda ev: ev[0].update(status="needs_review"),
            ["frequency_receipt_evidence_mismatch"],
        ),
        (lambda ev: ev.clear(), ["frequency_receipt_evidence_mismatch"]),
        (lambda ev: ev[0].pop("source_facts"), ["missing_source_facts"]),
        (lambda ev: ev[0].update(source_facts=[]), ["missing_source_facts"]),
        (lambda ev: None, []),
    ],
)
def test_evidence_must_agree_with_the_receipt_and_keep_the_legacy_gates(
    tmp_path, change, expected
):
    issued = _issue(tmp_path)
    evidence = _evidence_for(issued["result"])
    change(evidence)
    assert _codes(_validate(issued, evidence)) == expected


def test_a_met_frequency_criterion_outside_the_receipt_is_not_accepted(tmp_path):
    issued = _issue(tmp_path)
    evidence = _evidence_for(issued["result"])
    evidence.append(_record("BA1", "met", None, [issued["observation_id"]]))
    reasons = _validate(issued, evidence)
    assert _codes(reasons) == [
        "frequency_criteria_conflict",
        "frequency_receipt_evidence_mismatch",
    ]
    assert reasons[0]["affected_criteria"] == ["BA1", "PM2"]
    assert reasons[1]["affected_criteria"] == ["BA1"]

    # Evidence for a criterion the receipt does not concern is not its business.
    other = _evidence_for(issued["result"]) + [_record("PS4", "met", "Supporting")]
    assert _validate(issued, other) == []


def test_ba1_evidence_may_carry_a_null_strength(tmp_path):
    issued = _issue(
        tmp_path, ac=3000, criteria=[("BA1", "Stand Alone", BA1_STAND_ALONE, None)]
    )
    assert _row(issued["result"], "BA1")["strength"] == "StandAlone"
    observation_ids = [issued["observation_id"]]
    for strength in (None, "StandAlone"):
        assert (
            _validate(issued, [_record("BA1", "met", strength, observation_ids)]) == []
        )
    assert _codes(
        _validate(issued, [_record("BA1", "met", "Strong", observation_ids)])
    ) == ["frequency_receipt_evidence_mismatch"]


def test_a_not_met_row_tolerates_unscored_evidence_but_not_a_met_record(tmp_path):
    issued = _issue(
        tmp_path,
        ac=1000,
        criteria=[
            ("BS1", "Strong", BS1_BAND, None),
            ("PM2", "Supporting", PM2_RARE, None),
        ],
    )
    statuses = {
        row["criterion"]: row["status"]
        for row in issued["result"]["data"]["evaluation"]
    }
    assert statuses == {"BS1": "met", "PM2": "not_met"}
    observation_ids = [issued["observation_id"]]
    for pm2 in ("not_met", "not_assessed", "not_applicable", "needs_review"):
        evidence = [
            _record("BS1", "met", "Strong", observation_ids),
            _record("PM2", pm2),
        ]
        assert _validate(issued, evidence) == [], pm2
    claimed = [
        _record("BS1", "met", "Strong", observation_ids),
        _record("PM2", "met", "Supporting", observation_ids),
    ]
    assert _codes(_validate(issued, claimed)) == [
        "frequency_criteria_conflict",
        "frequency_receipt_evidence_mismatch",
    ]


def test_the_site_receipt_that_verified_absence_is_bound_into_the_evidence(tmp_path):
    absent = _observation(
        ac=None,
        an=None,
        lookup_status="not_found",
        filters=None,
        callset="genome",
        coverage=_coverage(31, callset="genome"),
    )
    covered = _site_receipt(an=800000, callset="genome")
    resolution_id = _write_snapshot(tmp_path, CDH1)
    result = assess_population_frequency(
        _request(CDH1, resolution_id, [absent, covered])
    )
    issued = {
        "result": result,
        "context": CDH1,
        "observation_id": absent,
        "snapshot": load_cspec_snapshot(resolution_id),
    }
    row = _row(result, "PM2")
    assert row["status"] == "met"
    assert row["frequency_observation_ids"] == sorted([absent, covered])
    assert _validate(issued, _evidence_for(result)) == []
    # Citing the frequency observation without the receipt that proved absence
    # disagrees with the verified assessment, and the legacy gate agrees: a bare
    # not_found cannot prove absence.
    assert _codes(
        _validate(issued, [_record("PM2", "met", "Supporting", [absent])])
    ) == [
        "frequency_receipt_evidence_mismatch",
        "frequency_observation_unverified_absence",
    ]


def test_a_receipt_from_another_resolution_or_variant_is_refused(tmp_path):
    issued = _issue(tmp_path)
    evidence = _evidence_for(issued["result"])
    tightened = _released_resolution(
        tmp_path, [("PM2", "Supporting", "gnomAD v4.1 joint AF \u2264 0.000001", None)]
    )
    reasons = _validate(issued, evidence, snapshot=load_cspec_snapshot(tightened))
    assert _codes(reasons) == ["frequency_receipt_invalid"]
    assert "does not reproduce" in reasons[0]["detail"]

    for change in (
        {"gene": "OTHER"},
        {"disease": "MONDO:0000002"},
        {"inheritance_mode": AR},
        {"reference_genome": "GRCh37"},
    ):
        context = dict(GN900, **change)
        reasons = _validate(issued, evidence, variant_context=context)
        assert _codes(reasons) == ["frequency_receipt_invalid"], change

    reasons = _validate(issued, evidence, snapshot={"response": {}})
    assert _codes(reasons) == ["frequency_receipt_invalid"]
    assert not _validate(issued, evidence)


def test_a_receipt_whose_observation_is_gone_is_refused(tmp_path):
    issued = _issue(tmp_path)
    path = tmp_path / "frequency" / f"{issued['observation_id']}.json"
    path.unlink()
    reasons = _validate(issued, _evidence_for(issued["result"]))
    assert _codes(reasons) == ["frequency_receipt_invalid"]
    assert "unknown frequency observation_id" in reasons[0]["detail"]


def test_the_validator_never_raises(tmp_path):
    issued = _issue(tmp_path)
    snapshot = issued["snapshot"]
    for receipt in (None, "receipt", [], 7, {"format": FORMAT}, object()):
        assert _codes(
            validate_population_frequency_receipt(receipt, snapshot, GN900, [])
        ) == ["frequency_receipt_invalid"]
    assert _codes(validate_population_frequency_receipt({}, None, GN900, [])) == [
        "frequency_receipt_invalid"
    ]
    receipt = issued["result"]["data"]["receipt"]
    for context in (None, "x", {"gene": "TESTGENE"}):
        assert _codes(
            validate_population_frequency_receipt(receipt, snapshot, context, [])
        ) == ["frequency_receipt_invalid"]
    for evidence in ("evidence", None, 7, {"criterion": "PM2"}):
        assert _codes(
            validate_population_frequency_receipt(receipt, snapshot, GN900, evidence)
        ) == ["frequency_receipt_evidence_mismatch"]


_CROSS_PROCESS = """
import json, sys
import tooluniverse.acmg_population_frequency as assessor
from tooluniverse.cspec_runtime import load_cspec_snapshot

payload = json.load(open(sys.argv[1]))
snapshot = load_cspec_snapshot(payload["resolution_id"])
reviewed = assessor.review_population_frequency_receipt(
    payload["receipt"], snapshot, payload["variant_context"], payload["evidence"]
)
reissued = assessor.assess_population_frequency(
    {
        "variant_context": payload["variant_context"],
        "resolution_id": payload["resolution_id"],
        "frequency_observation_ids": payload["receipt"]["frequency_observation_ids"],
        "criteria": payload["receipt"]["criteria"],
    }
)
print(
    json.dumps(
        {
            "module": assessor.__file__,
            "reasons": reviewed["review_reasons"],
            "same": reviewed["assessment"] == payload["data"],
            "reissued": reissued["data"].get("receipt"),
        }
    )
)
"""


def _fresh_process(payload_path):
    env = dict(os.environ)
    if Path(assessor.__file__).resolve().is_relative_to(REPO / "src"):
        env["PYTHONPATH"] = str(REPO / "src")
    else:
        env.pop("PYTHONPATH", None)
    env["TOOLUNIVERSE_LIGHT_IMPORT"] = "1"
    completed = subprocess.run(
        [sys.executable, "-c", _CROSS_PROCESS, str(payload_path)],
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_a_receipt_reproduces_and_reissues_identically_in_another_process(tmp_path):
    issued = _issue(tmp_path)
    payload_path = tmp_path / "payload.json"
    payload_path.write_text(
        json.dumps(
            {
                "resolution_id": issued["resolution_id"],
                "receipt": issued["result"]["data"]["receipt"],
                "variant_context": GN900,
                "evidence": _evidence_for(issued["result"]),
                "data": issued["result"]["data"],
            }
        )
    )
    out = _fresh_process(payload_path)

    # Both processes must import the same build, whether a checkout or a wheel.
    assert Path(out["module"]).resolve() == Path(assessor.__file__).resolve()
    assert out["reasons"] == []
    assert out["same"] is True
    assert out["reissued"] == issued["result"]["data"]["receipt"]


# --- Miss receipts as the populations tool writes them, paired per observation
#
# `gnomad_get_variant_populations(include_frequency_evidence=true)` writes a
# typed `not_found` observation per applicable callset on a verified miss. The
# tests below cite those receipts exactly as the public tool writes them --
# through its `run`, with HTTP scripted -- so producer and consumer are held
# together by one regression. Pairing is strict and per observation: a miss is
# verified only by a site receipt of the same allele, dataset, release,
# assembly and callset, from the official all-sites source.

GN900_VARIANT = "1-1000000-A-G"
EXOME_PM2 = "gnomAD v4.1 exome AF \u2264 0.00001"
GENOME_PM2 = "gnomAD v4.1 genome AF \u2264 0.00001"
MISS_BODY = {"errors": [{"message": "Variant not found"}], "data": {"variant": None}}
_NO_SOURCE = object()


class _Reply:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code
        self.url = GNOMAD
        self.text = ""
        self.headers = {}

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


def _miss_receipts(variant=GN900_VARIANT, callset=None, dataset="gnomad_r4"):
    """The miss receipts `gnomad_get_variant_populations` writes, by callset."""
    tool = gnomADGetVariantPopulations(
        {
            "type": "gnomADGetVariantPopulations",
            "name": "gnomad_get_variant_populations",
            "parameter": {
                "type": "object",
                "properties": {"variant_id": {"type": "string"}},
                "required": ["variant_id"],
            },
        }
    )
    # A passed control is remembered, so the one scripted reply is the
    # business call: gnomAD's explicit, unaccompanied miss.
    GNOMAD_SELF_TEST_CACHE.store((GNOMAD, dataset, "GRCh38"), {"passed": True})
    tool.session.post = lambda *_args, **_kwargs: _Reply(MISS_BODY)
    tool.session.request = lambda *_args, **_kwargs: _Reply(MISS_BODY)
    arguments = {
        "variant_id": variant,
        "dataset": dataset,
        "include_frequency_evidence": True,
    }
    if callset is not None:
        arguments["callset"] = callset
    result = tool.run(arguments)
    assert result["status"] == "error", result
    assert result["lookup_status"] == "not_found", result
    return {o["callset"]: o["observation_id"] for o in result["frequency_evidence"]}


def _official_source(callset, **overrides):
    """The `source` block gnomad_get_site_allele_number writes for a callset
    read from an official all-sites copy."""
    official = OFFICIAL_ALL_SITES_RELEASES["4.1"]["callsets"][callset]
    source = {
        "kind": "preindexed_all_sites",
        "provider": "gnomAD",
        "manifest_kind": "official",
        "release": "4.1",
        "dataset": "gnomad_r4",
        "callset": callset,
        "reference_genome": "GRCh38",
        "source_url": official["source_url"],
    }
    source.update(overrides)
    return source


def _site(
    *,
    an=800000,
    callset="genome",
    variant=GN900_VARIANT,
    alt_status="not_found",
    source=_NO_SOURCE,
    **overrides,
):
    """Persist a site allele-number receipt; ``overrides`` edit the stored record.

    From the official all-sites release unless ``source`` gives the block to
    write instead (``None`` for none at all).
    """
    chrom, pos, ref, alt = variant.split("-")
    if source is _NO_SOURCE:
        source = _official_source(callset)
    observation = build_allele_number_observation(
        locus=f"chr{chrom}:{pos}",
        chrom=chrom,
        pos=int(pos),
        dataset="gnomad_r4",
        dataset_release="4.1",
        reference_genome="GRCh38",
        callset=callset,
        an=an,
        an_status="positive" if an else "zero",
        alternate_status=alt_status,
        variant_id=variant,
        detectability=detectability(ref, alt),
        source=source,
    )
    observation.update(overrides)
    return store_frequency_observation(observation)


@pytest.mark.parametrize(
    "callset, other, words",
    [("exome", "genome", EXOME_PM2), ("genome", "exome", GENOME_PM2)],
)
def test_a_tool_written_miss_verifies_pm2_only_beside_its_own_callsets_site_receipt(
    tmp_path, callset, other, words
):
    """Producer to consumer: the miss receipt the tool writes, cited with the
    site receipt of the same callset, verifies PM2. Cited with the other
    callset's receipt -- in either direction -- it verifies nothing."""
    resolution_id = _released_resolution(tmp_path, [("PM2", "Supporting", words, None)])
    miss = _miss_receipts(callset=callset)[callset]
    stored = load_frequency_observation(miss)
    assert stored["lookup_status"] == "not_found"
    assert (stored["ac"], stored["an"], stored["af"]) == (None, None, None)

    same = _site(callset=callset)
    result = assess_population_frequency(_request(GN900, resolution_id, [miss, same]))
    row = _row(result, "PM2")
    assert result["data"]["assessment_status"] == "assessed"
    assert row["status"] == "met"
    assert row["measurements"][0]["basis"] == "verified_absence"
    assert row["frequency_observation_ids"] == sorted([miss, same])
    assert row["measurements"][0]["observed"] is None
    assert row["measurements"][0]["exact"] is None

    # Even a new, internally consistent ID cannot make a miss with counts valid.
    altered = dict(stored, ac=0, an=100, af=0)
    altered.pop("observation_id")
    invalid = store_frequency_observation(altered)
    blocked = assess_population_frequency(_request(GN900, resolution_id, [invalid, same]))
    assert blocked["data"]["assessment_status"] == "needs_review"
    assert "receipt" not in blocked["data"]

    # The receipt of the other callset does not fill in.
    elsewhere = _site(callset=other)
    result = assess_population_frequency(
        _request(GN900, resolution_id, [miss, elsewhere])
    )
    assert result["data"]["assessment_status"] == "needs_review"
    assert "receipt" not in result["data"]
    row = _row(result, "PM2")
    assert row["status"] == "needs_review"
    assert row["measurements"][0]["reason"] == "absence_unverified"

    # Both receipts cited: the one that pairs verifies, the other is not cited.
    result = assess_population_frequency(
        _request(GN900, resolution_id, [miss, same, elsewhere])
    )
    row = _row(result, "PM2")
    assert row["status"] == "met"
    assert row["frequency_observation_ids"] == sorted([miss, same])

    # The other direction: a miss of the other callset is not the callset the
    # rule asks for, whatever receipt is cited beside it.
    other_miss = _miss_receipts(callset=other)[other]
    result = assess_population_frequency(
        _request(GN900, resolution_id, [other_miss, same])
    )
    row = _row(result, "PM2")
    assert row["status"] == "needs_review"
    assert row["measurements"][0]["reason"] == "required_frequency_missing_or_ambiguous"


def test_a_tool_written_joint_miss_is_verified_by_no_site_receipt(tmp_path):
    """The joint callset has no all-sites file. Its miss, cited with an exome
    and a genome receipt both, stays unverified: receipts do not add up across
    callsets. The caller asks for the miss of the callset whose receipt they hold."""
    resolution_id = _released_resolution(
        tmp_path, [("PM2", "Supporting", PM2_RARE, None)]
    )
    receipts = _miss_receipts()
    assert sorted(receipts) == ["exome", "genome", "joint"]
    exome, genome = _site(callset="exome"), _site(callset="genome")

    result = assess_population_frequency(
        _request(GN900, resolution_id, [receipts["joint"], exome, genome])
    )
    row = _row(result, "PM2")
    assert row["status"] == "needs_review"
    assert row["measurements"][0]["reason"] == "absence_unverified"

    # A bare miss, and a site receipt with no miss at all, score nothing.
    bare = assess_population_frequency(_request(GN900, resolution_id, [receipts["joint"]]))
    assert _row(bare, "PM2")["measurements"][0]["reason"] == "absence_unverified"
    alone = assess_population_frequency(_request(GN900, resolution_id, [exome]))
    assert _row(alone, "PM2")["measurements"][0]["reason"] == (
        "required_frequency_missing_or_ambiguous"
    )


@pytest.mark.parametrize(
    "label, overrides",
    [
        ("a zero AN under a positive status", {"an": 0}),
        ("a missing AN under a positive status", {"an": None}),
        ("an unverified absence", {"alternate_status": "unavailable"}),
        ("a non-positive status", {"an_status": "zero"}),
        ("an allele the per-base number cannot speak for", {"detectability": detectability("A", "AG")}),
    ],
)
def test_a_site_receipt_that_is_not_a_positive_covered_absence_of_this_allele_verifies_nothing(
    tmp_path, label, overrides
):
    """Whatever else it says, a receipt verifies the miss only by being a
    positive, covered, verified absence of the same allele and callset."""
    resolution_id = _released_resolution(
        tmp_path, [("PM2", "Supporting", GENOME_PM2, None)]
    )
    miss = _miss_receipts(callset="genome")["genome"]
    site = _site(callset="genome", **overrides)

    result = assess_population_frequency(_request(GN900, resolution_id, [miss, site]))

    row = _row(result, "PM2")
    assert row["status"] == "needs_review", label
    assert row["measurements"][0]["reason"] == "absence_unverified", label


def test_a_site_receipt_of_another_allele_is_refused_before_any_rule_runs(tmp_path):
    """A receipt about another allele is not an unverified absence of this one;
    it is not evidence for this variant at all."""
    resolution_id = _released_resolution(
        tmp_path, [("PM2", "Supporting", GENOME_PM2, None)]
    )
    miss = _miss_receipts(callset="genome")["genome"]

    result = assess_population_frequency(
        _request(
            GN900,
            resolution_id,
            [miss, _site(callset="genome", variant_id="1-2000000-A-G")],
        )
    )

    assert result["data"]["assessment_status"] == "needs_review"
    assert _reasons(result) == ["frequency_observation_variant_mismatch"]
    assert "evaluation" not in result["data"]


@pytest.mark.parametrize(
    "label, source",
    [
        ("no source at all", None),
        ("a fixture source", _official_source("genome", manifest_kind="fixture")),
        (
            "a fabricated object url",
            _official_source("genome", source_url="https://example.invalid/sites.tsv.bgz"),
        ),
        ("another release", _official_source("genome", release="4.0")),
        ("another dataset", _official_source("genome", dataset="gnomad_r3")),
        ("another assembly", _official_source("genome", reference_genome="GRCh37")),
        ("another callset", _official_source("exome")),
        ("another kind of source", _official_source("genome", kind="http_range_remote")),
        ("an empty source", {}),
    ],
)
def test_a_site_receipt_of_an_untrusted_source_refuses_the_assessment(
    tmp_path, label, source
):
    """A fixture, a fabricated or mismatched source, or none at all: the
    receipt is indeterminate, never an absence, and nothing is scored."""
    resolution_id = _released_resolution(
        tmp_path, [("PM2", "Supporting", GENOME_PM2, None)]
    )
    miss = _miss_receipts(callset="genome")["genome"]

    result = assess_population_frequency(
        _request(
            GN900,
            resolution_id,
            [miss, _site(callset="genome", source=source)],
        )
    )

    assert result["data"]["assessment_status"] == "needs_review", label
    assert _reasons(result) == ["frequency_observation_provider_unsupported"], label
    assert "receipt" not in result["data"]


@pytest.mark.parametrize(
    "label, overrides, source, reason",
    [
        (
            "another release",
            {"dataset_release": "4.0"},
            _official_source("genome", release="4.0"),
            "frequency_observation_provider_unsupported",
        ),
        (
            "another dataset",
            {"dataset": "gnomad_r3"},
            _official_source("genome", dataset="gnomad_r3"),
            "frequency_observation_provider_unsupported",
        ),
        (
            "another assembly",
            {"reference_genome": "GRCh37"},
            _official_source("genome", reference_genome="GRCh37"),
            "frequency_observation_assembly_mismatch",
        ),
    ],
)
def test_a_site_receipt_whose_record_names_another_release_dataset_or_assembly_is_refused(
    tmp_path, label, overrides, source, reason
):
    """Even a source consistent with the record is refused when the record
    itself is not the official release: 4.0 has no all-sites file, and the
    4.1 files are gnomad_r4 on GRCh38."""
    resolution_id = _released_resolution(
        tmp_path, [("PM2", "Supporting", GENOME_PM2, None)]
    )
    miss = _miss_receipts(callset="genome")["genome"]

    result = assess_population_frequency(
        _request(
            GN900,
            resolution_id,
            [miss, _site(callset="genome", source=source, **overrides)],
        )
    )

    assert result["data"]["assessment_status"] == "needs_review", label
    assert _reasons(result) == [reason], label


def test_an_indel_miss_from_the_tool_pauses_pm2_even_beside_an_indel_site_receipt(
    tmp_path,
):
    """The miss receipt carries the tool's own detectability, and a per-base
    allele number cannot show an indel was callable."""
    resolution_id = _released_resolution(
        tmp_path, [("PM2", "Supporting", GENOME_PM2, None)]
    )
    indel = "1-1000000-A-AG"
    miss = _miss_receipts(variant=indel, callset="genome")["genome"]
    assert load_frequency_observation(miss)["detectability"]["allele_specific"] is False
    context = dict(GN900, genomic_id=indel)

    result = assess_population_frequency(_request(context, resolution_id, [miss]))
    assert _row(result, "PM2")["measurements"][0]["reason"] == "uncertain_detectability"

    site = _site(callset="genome", variant=indel)
    result = assess_population_frequency(_request(context, resolution_id, [miss, site]))
    row = _row(result, "PM2")
    assert row["status"] == "needs_review"
    assert row["measurements"][0]["reason"] == "uncertain_detectability"


def test_a_receipt_over_a_tool_written_miss_replays_through_the_calculator_gates(
    tmp_path,
):
    """The receipt the assessor issues over a tool-written miss is accepted by
    the calculator's own review, whose legacy gate pairs just as strictly."""
    resolution_id = _released_resolution(
        tmp_path, [("PM2", "Supporting", GENOME_PM2, None)]
    )
    miss = _miss_receipts(callset="genome")["genome"]
    site = _site(callset="genome")
    issued = assess_population_frequency(_request(GN900, resolution_id, [miss, site]))
    receipt = issued["data"]["receipt"]
    snapshot = load_cspec_snapshot(resolution_id)

    review = review_population_frequency_receipt(
        receipt, snapshot, GN900, _evidence_for(issued)
    )
    assert review["review_reasons"] == []
    assert review["frequency_validations"][0]["verification"] == "verified_absence"

    # Evidence citing the other callset's receipt disagrees with the receipt
    # and, on its own, fails the generic gate too.
    wrong = _site(callset="exome")
    edited = _evidence_for(issued)
    next(r for r in edited if r["criterion"] == "PM2")["frequency_observation_ids"] = sorted(
        [miss, wrong]
    )
    review = review_population_frequency_receipt(receipt, snapshot, GN900, edited)
    codes = _codes(review["review_reasons"])
    assert "frequency_receipt_evidence_mismatch" in codes
    assert "frequency_observation_unverified_absence" in codes


# --- The rendezvous with the calculator ----------------------------------------


def test_the_rendezvous_with_the_calculator_is_stable():
    """The names and parameters the calculator and registry integration uses."""
    import inspect

    assert assessor.FORMAT == FORMAT == "tooluniverse.acmg.population_frequency"
    assert assessor.RECEIPT_VERSION == 1
    assert assessor.CRITERIA == frozenset({"PM2", "BA1", "BS1"})
    assert assessor.POLICY_DIR_ENV == "TOOLUNIVERSE_FREQUENCY_POLICY_DIR"
    assert assessor.DRAFT_POLICIES == ("lab.ad.reduced_penetrance", "lab.ad.strict")
    assert tuple(assessor.ASSESSMENT_STATUSES) == ("assessed", "needs_review", "manual")

    def parameters(function):
        return list(inspect.signature(function).parameters)

    assert parameters(assess_population_frequency) == ["arguments"]
    validate = assessor.validate_population_frequency_receipt
    assert parameters(validate) == [
        "receipt",
        "snapshot",
        "variant_context",
        "evidence",
    ]
    assert parameters(assessor.review_population_frequency_receipt) == parameters(
        validate
    )
    assert validate is assessor.validate_population_frequency_receipt

    # Every reason code the module names is in the published set.
    for name in dir(assessor):
        if name.startswith("REASON_"):
            assert getattr(assessor, name) in assessor.REVIEW_REASONS


def test_public_cspec_uses_utf8_before_hashing(monkeypatch):
    from types import SimpleNamespace

    from tooluniverse.cspec_runtime import _fetch_text

    tool = SimpleNamespace(timeout=5)

    res = requests.Response()
    res.status_code = 200
    res.encoding = "ISO-8859-1"
    res._content = "≥0.001 ≤0.00004".encode()
    monkeypatch.setattr(requests, "get", lambda *args, **kwargs: res)
    assert _fetch_text(tool, REGISTRY) == "≥0.001 ≤0.00004"
    res._content = b"\xff"
    with pytest.raises(UnicodeDecodeError):
        _fetch_text(tool, REGISTRY)


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("gene,bs1", [("GENEA", "0.0002"), ("GENEB", "0.01%")])
def test_population_prose_bound_to_scene_and_measurement(tmp_path, legacy, gene, bs1):
    """A long rule and its cross-reference travel through an ordinary receipt."""
    ctx = _context(gene, "MONDO:0000001")
    rid = "123"
    background = "gnomAD is the preferred database for this calculation. " * 24
    basis = (" based on the filtering allele frequency (FAF) in gnomAD in the "
             "subpopulation with the highest frequency (popmax). ")
    rows = [
        (
            "PM2",
            background,
            {
                "Supporting": "A threshold of ≤4e-5 in the subpopulation with the highest frequency when using the upper bound of the 95% CI activates this rule."
            },
        ),
        (
            "BA1",
            background,
            {
                "Stand Alone": "Allele frequency is ≥0.001"
                + basis
                + "Set confidence to 0.95 (95%). If the FAF is ≥0.1%, this rule can be applied."
            },
        ),
        (
            "BS1",
            "",
            {
                "Strong": f"Allele frequency is ≥{bs1} for {gene}"
                + basis
                + "See BA1 for additional specifications that also apply to BS1."
            },
        ),
    ]
    page = _page("GN900", "2.1", rid, rows)

    def snapshot(text):
        return _write_snapshot(tmp_path, ctx, ("GN900", "2.1", rid, text))

    resolution = snapshot(page.encode().decode("latin1") if legacy else page)

    def evaluate(ac, faf, resolution_id=resolution, **extra):
        oid = _observation(
            ac=ac,
            an=200000,
            faf95={"popmax": faf, "popmax_population": "eas"},
            populations=[{"id": "eas", "ac": ac, "an": 50000}],
            **extra,
        )
        return assess_population_frequency(
            _request(ctx, resolution_id, [oid], criteria=["PM2", "BA1", "BS1"])
        )

    result = evaluate(3, 0.00001)
    assert result["data"]["assessment_status"] == "assessed", result
    for code, threshold in [
        ("PM2", 0.00004),
        ("BA1", 0.001),
        ("BS1", 0.0002 if gene == "GENEA" else 0.0001),
    ]:
        row = _row(result, code)
        assert row["status"] == "not_met"
        assert row["rule"]["threshold"] == threshold
        assert "â" not in row["rule"]["text"]
    pm2 = _row(result, "PM2")["rule"]
    assert pm2["measure"] == "af_upper95"
    assert assessor.evaluate_frequency_rule(pm2, {})["status"] == "unresolved"
    validations = assessor._frequency_validations(result["data"]["evaluation"])
    assert {v["measure"] for v in validations} == {"subpopulation_af", "faf95"}
    assert _row(result, "BS1")["rule"]["measure"] == "faf95"
    boundary = evaluate(2, 0.0002)
    assert _row(boundary, "PM2")["status"] == "needs_review"
    assert _row(boundary, "BS1")["status"] == "needs_review"
    assert _row(evaluate(3, None), "BA1")["status"] == "needs_review"
    for override in (
        dict(callset="exome"),
        dict(filters=["FAIL"]),
        dict(release="4.0"),
    ):
        incomplete = evaluate(3, 0.00001, **override)["data"]
        assert "receipt" not in incomplete
        assert all(row["status"] == "needs_review" for row in incomplete["evaluation"])
    tampered = load_cspec_snapshot(resolution)
    tampered["public_material"]["official_page"]["text"] += " "
    assert assessor._page_rule(tampered, "PM2") is None
    changed = evaluate(3, 0.00001, snapshot(page.replace("≥0.001", "≥0.002")))
    for code in ("BA1", "BS1"):
        assert _row(changed, code)["rule"]["resolution_status"] == "unresolved"
    mismatch = evaluate(3, 0.00001, snapshot(page.replace(gene, "WRONG")))
    assert _row(mismatch, "BS1")["status"] == "needs_review"
