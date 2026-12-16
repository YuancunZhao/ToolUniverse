"""Independent frequency assessment: rule binding, exact thresholds, receipts.

Every byte here is synthetic. The registry-shaped page is built in the test,
each snapshot is sealed the way the resolver seals it and read back through
its own loader, and every gnomAD-shaped observation is persisted in the shared
content-addressed store before it is cited. Nothing reaches the network and
nothing describes a patient.
"""

import hashlib
import json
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
from tooluniverse.cspec_runtime import _historical_replay, load_cspec_snapshot
from tooluniverse.frequency_evidence import (
    build_allele_number_observation,
    store_frequency_observation,
)
from tooluniverse.gnomad_allele_number import OFFICIAL_ALL_SITES_RELEASES, detectability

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
):
    """Seal a snapshot the way the resolver freezes it; return its resolution id.

    ``edit`` receives the public material before sealing, to damage or drop a
    part of it. ``legacy`` leaves out the attachment verification, as snapshots
    frozen before attachments were verified do.
    """
    directory.mkdir(parents=True, exist_ok=True)
    spec_id, version, rule_set_id, page = spec
    scene = {
        "gene": context["gene"],
        "mondo_id": context["disease"],
        "inheritance_id": context["inheritance_mode"],
        "criterion": None,
    }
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


def _released(tmp_path, criteria, ac, an=1_000_000):
    """Assess one stored observation against a page in the registry's layout,
    through the page reader and the parser exactly as a caller reaches them.

    Each entry of ``criteria`` is a criterion, its one visible strength, the
    words at that strength and the VCEP's instructions.
    """
    spec_id, version, rule_set_id = GN905
    rows = "".join(
        _registry_row(rule_set_id, index, code, *parts)
        for index, (code, *parts) in enumerate(criteria, 1)
    )
    resolution_id = _write_snapshot(
        tmp_path,
        GN900,
        (spec_id, version, rule_set_id, _document(version, rule_set_id, rows)),
    )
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
    body = f'gnomAD v4.1 joint AF <= 1e-5 <span class="{label_class}">{condition}</span>'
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
        # The assessment quotes the page as the registry rendered it.
        assert rule["text"] == assessor._page_rule(snapshot, code)[0]
    assert _row(result, "BS1")["rule"] == {
        "reason": "frequency_rule_strength_unverified"
    }
