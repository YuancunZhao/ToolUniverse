"""Dedicated offline unit tests for Task dsh1214-b.

Uses real temporary CSpec/frequency snapshots and mocked
``cspec_runtime.import_cspec_receipt``; nothing touches the network.
"""

import hashlib
import json
from pathlib import Path

import jsonschema
import pytest
from helpers.cspec_fixtures import attachment_block

from tooluniverse import cspec_runtime
from tooluniverse.acmg_semantic_validation import (
    normalize_source_fact,
    source_fact_id,
)
from tooluniverse.clinical_calculators_tool import ClinicalCalculatorTool
from tooluniverse.cspec_combination import build_combination_material
from tooluniverse.frequency_evidence import store_frequency_observation
from tooluniverse.gnomad_allele_number import OFFICIAL_ALL_SITES_RELEASES
from tooluniverse.gnomad_tool import GNOMAD_SELF_TEST_CACHE, gnomADGetVariantPopulations

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parents[2]
CATALOG_PATH = (
    REPO_ROOT / "src" / "tooluniverse" / "data" / "clinical_calculators_tools.json"
)
CSPEC_FIXTURES = REPO_ROOT / "tests" / "fixtures" / "cspec"
GN003_PDF_URL = (
    "https://cspec.genome.network/cspec/File/id/"
    "def954a2-8224-4670-a67a-270b191af1d5/data"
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
assert len(CRITERIA) == 28


def _catalog():
    return {item["name"]: item for item in json.loads(CATALOG_PATH.read_text())}


def _calc_tool():
    return ClinicalCalculatorTool(
        {
            "name": "ACMG_calculate_classification",
            "fields": {"calculator": "acmg_classification"},
        }
    )


def _recalc_tool():
    return ClinicalCalculatorTool(
        {
            "name": "ACMG_recalculate_classification",
            "fields": {"calculator": "acmg_recalculate_classification"},
        }
    )


def _fact(
    criterion,
    *,
    source_id="PMID:1000001",
    subject_id="synthetic:proband-1",
    observation_type="clinical_observation",
    observation_id=None,
):
    return {
        "source_id": source_id,
        "subject_id": subject_id,
        "observation_type": observation_type,
        "observation_id": observation_id or f"obs-{criterion}",
    }


def _ev(criterion, status="not_assessed", strength=None, **extra):
    record = {
        "criterion": criterion,
        "status": status,
        "strength": strength,
        "rationale": f"synthetic {criterion} rationale" if status == "met" else "",
        "source_refs": [f"synthetic:src-{criterion}"] if status == "met" else [],
        "rule_refs": [f"synthetic:rule-{criterion}"] if status == "met" else [],
        "evidence_ids": [f"ev-{criterion}"] if status == "met" else [],
    }
    if status == "met":
        record["source_facts"] = [_fact(criterion)]
        if criterion in ("PS3", "BS3") and "assay_type" not in extra:
            record["assay_type"] = "protein_function"
    record.update(extra)
    return record


def _evidence(*met_items, overrides=None):
    records = {code: _ev(code) for code in CRITERIA}
    for item in met_items:
        records[item["criterion"]] = item
    for code, kwargs in (overrides or {}).items():
        records[code] = _ev(code, **kwargs)
    return [records[code] for code in CRITERIA]


def _variant_context(scene="GENERIC", **overrides):
    presets = {
        "GENERIC": {
            "variant": "NM_999999.1:c.1000C>T",
            "genomic_id": "1-100-A-G",
            "reference_genome": "GRCh38",
            "gene": "TESTGENE",
            "disease": "MONDO:0000001",
            "inheritance_mode": "HP:0000006",
        },
        "GN094": {
            "variant": "NM_006767.4:c.1000C>T",
            "genomic_id": "1-100-A-G",
            "reference_genome": "GRCh38",
            "gene": "LZTR1",
            "disease": "MONDO:0021060",
            "inheritance_mode": "HP:0000007",
        },
        "GN003": {
            "variant": "NM_000314.8:c.1000C>T",
            "genomic_id": "1-100-A-G",
            "reference_genome": "GRCh38",
            "gene": "PTEN",
            "disease": "MONDO:0017623",
            "inheritance_mode": "HP:0000006",
        },
    }
    ctx = dict(presets[scene])
    ctx.update(overrides)
    return ctx


def _write_snapshot(
    tmp_path,
    *,
    scene_name="GENERIC",
    status="no_applicable_spec",
    historical=False,
):
    """Write a real content-addressed snapshot (current or historical replay)."""
    spec_id = None if status == "no_applicable_spec" else scene_name
    version = {"GN094": "1.3", "GN003": "3.2"}.get(spec_id)
    rule_set_id = {"GN094": "1532496151", "GN003": "135640513"}.get(spec_id)
    ctx = _variant_context(scene_name)
    scene = {
        "gene": ctx["gene"],
        "mondo_id": ctx["disease"],
        "inheritance_id": ctx["inheritance_mode"],
        "criterion": None,
    }
    identity = {
        "spec_id": spec_id,
        "version": version,
        "rule_set_id": rule_set_id,
    }
    material = {
        "identity": identity,
        "scene": scene,
        "resolution_status": status,
    }
    official_url = None
    if status == "resolved":
        page = (CSPEC_FIXTURES / f"{spec_id}-{version}.html").read_text()
        official_url = (
            f"https://cspec.clinicalgenome.org/cspec/ui/svi/doc/{spec_id}"
            f"?version={version}"
        )
        combination, error = build_combination_material(
            spec_id, version, rule_set_id, official_url, page
        )
        assert error is None
        real = (
            {
                GN003_PDF_URL: (
                    CSPEC_FIXTURES / "PVS1_DecisionTree_PTEN.pdf"
                ).read_bytes()
            }
            if spec_id == "GN003"
            else None
        )
        material.update(
            official_page={
                "url": official_url,
                "text": page,
                "sha256": hashlib.sha256(page.encode()).hexdigest(),
            },
            assertion_method={
                "url": "https://cspec.example/assertion",
                "text": "synthetic public assertion method",
            },
            combination=combination,
            **attachment_block(page, rule_set_id, official_url, version, real),
        )
        if spec_id == "GN003":
            texts = {
                "BA1": "Joint Grpmax FAF95 > 0.00056 in gnomAD v4.1",
                "BS1": "Joint Grpmax FAF95 >= 0.000043 and <= 0.00056 in gnomAD v4.1",
                "PM2": "Joint Grpmax FAF95 < 0.00001 in gnomAD v4.1",
            }
            material["frequency_rules"] = {
                code: dict(
                    identity,
                    text=text,
                    source_location=f"https://cspec.example/{spec_id}#{code}",
                    sha256=hashlib.sha256(text.encode()).hexdigest(),
                )
                for code, text in texts.items()
            }

    def _seal(mat, resp):
        canonical = json.dumps(
            mat, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        res_id = f"cspec_{digest}"
        resp["resolution_id"] = res_id
        resp["material_sha256"] = digest
        snap = {
            "resolution_id": res_id,
            "material_sha256": digest,
            "scene": scene,
            "response": resp,
            "public_material": mat,
        }
        (tmp_path / f"{res_id}.json").write_text(json.dumps(snap))
        return res_id, snap

    base_response = {
        "resolution_status": status,
        "spec_id": spec_id,
        "version": version,
        "rule_set_id": rule_set_id,
        "combination_method": (
            "cspec_combination_v1" if status == "resolved" else "tavtigian2020"
        ),
        "historical": False,
        "current_index_reconfirmed": True,
        "scene": scene,
        "sources": {"official_page": official_url},
    }
    current_id, current_snap = _seal(material, dict(base_response))
    if not historical:
        return current_id, current_snap

    replay_material = dict(material)
    replay_material["historical_replay"] = {
        "resolution_id": current_id,
        "material_sha256": current_snap["material_sha256"],
    }
    replay_response = dict(base_response)
    replay_response.update(
        historical=True,
        current_index_reconfirmed=False,
        replayed_from=current_id,
    )
    return _seal(replay_material, replay_response)


def _request(
    *,
    scene_name="GENERIC",
    spec_id=None,
    evidence=None,
    resolution_id=None,
    resolution_receipt=None,
    blocking_issues=None,
    variant_context=None,
    combination_method=None,
    response_mode="full",
    cspec_lookup_status=None,
):
    resolved = spec_id is not None
    rule_context = {
        "cspec_lookup_status": cspec_lookup_status
        or ("released_spec_found" if resolved else "no_released_spec"),
        "specification": (
            {
                "id": spec_id,
                "version": {"GN094": "1.3", "GN003": "3.2"}.get(spec_id, "1.0"),
                "source_url": f"https://cspec.example/{spec_id}",
                "vcep": "Synthetic public VCEP",
            }
            if resolved
            else None
        ),
        "applicable_rules_complete": True,
        "combination_method": combination_method
        or ("cspec_combination_v1" if resolved else "tavtigian2020"),
        "response_mode": response_mode,
    }
    if resolution_id is not None:
        rule_context["resolution_id"] = resolution_id
    if resolution_receipt is not None:
        rule_context["resolution_receipt"] = resolution_receipt
    ids = {"GN094": "1532496151", "GN003": "135640513"}
    if spec_id in ids and evidence:
        version = rule_context["specification"]["version"]
        url = (
            f"https://cspec.genome.network/cspec/ui/svi/doc/{spec_id}?version={version}"
        )
        evidence = [
            dict(row, rule_refs=[f"{url}#ruleSet-{ids[spec_id]}-{row['criterion']}"])
            if row.get("rule_refs") == [f"synthetic:rule-{row['criterion']}"]
            else row
            for row in evidence
        ]
    return {
        "variant_context": variant_context or _variant_context(scene_name),
        "rule_context": rule_context,
        "evidence": evidence if evidence is not None else _evidence(),
        "blocking_issues": [] if blocking_issues is None else blocking_issues,
    }


def _store_freq(tmp_path, monkeypatch, **overrides):
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))
    obs = {
        "variant_id": "1-100-A-G",
        "reference_genome": "GRCh38",
        "dataset": "gnomad_r4",
        "dataset_release": "4.1",
        "callset": "joint",
        "ac": 0,
        "an": 1600000,
        "af": 0.0,
        "faf95": {"popmax": 0.0},
        "source": {"api_url": "https://gnomad.broadinstitute.org/api"},
    }
    obs.update(overrides)
    return store_frequency_observation(obs)


def _official_site_source(callset="exome", release="4.1"):
    """The `source` block gnomad_get_site_allele_number writes for a callset read
    from an official all-sites copy (AllSitesSource.source_block)."""
    official = OFFICIAL_ALL_SITES_RELEASES[release]["callsets"][callset]
    return {
        "kind": "preindexed_all_sites",
        "provider": "gnomAD",
        "provider_url": "https://gnomad.broadinstitute.org",
        "manifest_kind": "official",
        "release": release,
        "dataset": "gnomad_r4",
        "callset": callset,
        "reference_genome": "GRCh38",
        "source_url": official["source_url"],
        "file": official["file"],
        "official_md5_base64": official["official_md5_base64"],
        "official_size_bytes": official["official_size_bytes"],
    }


def _store_site_an(
    tmp_path,
    monkeypatch,
    *,
    allele_specific=True,
    status=None,
    callset="exome",
    source="official",
    **overrides,
):
    """A site-AN receipt as the site-AN tool stores it: from the official
    all-sites release unless ``source`` says otherwise (``None`` for no
    source block at all, or a block to write verbatim)."""
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))
    obs = {
        "observation_kind": "allele_number",
        "variant_id": "1-100-A-G",
        "reference_genome": "GRCh38",
        "dataset": "gnomad_r4",
        "dataset_release": "4.1",
        "callset": callset,
        "an": 150000,
        "an_status": "positive",
        "alternate_status": "not_found",
        "detectability": {"allele_specific": allele_specific},
        "status": status
        if status is not None
        else ("covered_no_alternate" if allele_specific else "verified_positive_an"),
    }
    if source == "official":
        obs["source"] = _official_site_source(callset)
    elif source is not None:
        obs["source"] = source
    obs.update(overrides)
    return store_frequency_observation(obs)


# =========================================================================== #
# Receipt gate, historical rejection, resolution_receipt, and scene binding
# =========================================================================== #
def test_generic_without_receipt_returns_needs_review_no_legacy_fallback(
    tmp_path, monkeypatch
):
    """Generic calculation without a receipt pauses instead of legacy scoring."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    evidence = _evidence(
        _ev("PVS1", "met", "VeryStrong"), _ev("PS2", "met", "Supporting")
    )

    result = _calc_tool().run(_request(evidence=evidence))

    assert result["status"] == "success"
    data = result["data"]
    assert data["classification_status"] == "needs_review"
    assert data["classification"] is None
    assert "total_score" not in data
    assert any(
        r["reason"] == "cspec_resolution_missing" for r in data["review_reasons"]
    )


@pytest.mark.parametrize("bad_id", ["", "   ", "cspec_not_a_real_hash", 12345])
def test_missing_or_invalid_resolution_id_returns_needs_review(
    tmp_path, monkeypatch, bad_id
):
    """Blank, unknown, or non-string resolution_id pauses with classification null."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    evidence = _evidence(_ev("PVS1", "met", "VeryStrong"))

    result = _calc_tool().run(_request(evidence=evidence, resolution_id=bad_id))

    assert result["status"] == "success"
    data = result["data"]
    assert data["classification_status"] == "needs_review"
    assert data["classification"] is None
    reasons = {r["reason"] for r in data["review_reasons"]}
    assert reasons & {"cspec_resolution_missing", "cspec_resolution_unavailable"}


def test_recalc_without_receipt_never_scores(tmp_path, monkeypatch):
    """Recalculation without a receipt pauses on both before and after."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    original = _request(evidence=_evidence(_ev("PS2", "met", "Supporting")))
    replacement = _ev("PS2", "met", "Moderate")

    result = _recalc_tool().run(
        {"original_request": original, "replacements": [replacement]}
    )

    assert result["status"] == "success"
    data = result["data"]
    assert data["before"]["classification_status"] == "needs_review"
    assert data["before"]["classification"] is None
    assert data["after"]["classification_status"] == "needs_review"
    assert data["after"]["classification"] is None
    assert data["point_delta"] is None


@pytest.mark.parametrize("response_mode", ["full", "summary"])
def test_historical_generic_snapshot_rejected_for_formal_classification(
    tmp_path, monkeypatch, response_mode
):
    """Historical generic replay snapshot is rejected in full and summary modes."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    hist_id, hist_snap = _write_snapshot(tmp_path, historical=True)
    evidence = _evidence(
        _ev("PVS1", "met", "VeryStrong"), _ev("PS2", "met", "Supporting")
    )

    result = _calc_tool().run(
        _request(
            evidence=evidence,
            resolution_id=hist_id,
            response_mode=response_mode,
        )
    )

    assert result["status"] == "success"
    data = result["data"]
    assert data["classification_status"] == "needs_review"
    assert data["classification"] is None
    assert data["historical"] is True
    assert data["degraded"] is True
    assert data["resolution"]["historical"] is True
    assert data["resolution"]["current_index_reconfirmed"] is False
    assert data["resolution"]["replayed_from"] == hist_snap["response"]["replayed_from"]
    assert any(r["reason"] == "historical_snapshot" for r in data["review_reasons"])


@pytest.mark.parametrize("response_mode", ["full", "summary"])
def test_lookup_failed_marks_degraded_true(tmp_path, monkeypatch, response_mode):
    """cspec_lookup_status='failed' returns needs_review with degraded=True."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    data = _calc_tool().run(
        _request(
            cspec_lookup_status="failed",
            evidence=_evidence(_ev("PVS1", "met", "VeryStrong")),
            response_mode=response_mode,
        )
    )["data"]
    assert data["classification_status"] == "needs_review"
    assert data["classification"] is None
    assert data["degraded"] is True
    assert any(
        r["reason"] == "cspec_applicability_unresolved" for r in data["review_reasons"]
    )


def test_historical_cspec_and_recalc_snapshots_rejected(tmp_path, monkeypatch):
    """Historical CSpec snapshot is rejected on both calculate and recalculate."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    hist_id, _ = _write_snapshot(
        tmp_path, scene_name="GN094", status="resolved", historical=True
    )
    evidence = _evidence(
        _ev("BP4", "met", "Supporting"), _ev("BP7", "met", "Supporting")
    )
    req = _request(
        scene_name="GN094",
        spec_id="GN094",
        evidence=evidence,
        resolution_id=hist_id,
    )

    calc = _calc_tool().run(req)["data"]
    assert calc["classification_status"] == "needs_review"
    assert calc["classification"] is None
    assert any(r["reason"] == "historical_snapshot" for r in calc["review_reasons"])

    recalc = _recalc_tool().run(
        {"original_request": req, "replacements": [_ev("BP4", "met", "Supporting")]}
    )["data"]
    assert recalc["before"]["classification_status"] == "needs_review"
    assert recalc["before"]["classification"] is None
    assert recalc["after"]["classification_status"] == "needs_review"
    assert recalc["point_delta"] is None


def test_resolution_receipt_imported_for_generic_cspec_and_recalc(
    tmp_path, monkeypatch
):
    """rule_context.resolution_receipt imports via cspec_runtime across all paths."""
    # Separate dir with no snapshots on disk proves import_cspec_receipt drives it.
    empty_dir = tmp_path / "empty_cache"
    empty_dir.mkdir()
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(empty_dir))

    snap_dir = tmp_path / "producer_cache"
    snap_dir.mkdir()
    gen_id, gen_snap = _write_snapshot(snap_dir)
    gn094_id, gn094_snap = _write_snapshot(
        snap_dir, scene_name="GN094", status="resolved"
    )
    receipts = {"generic-receipt": gen_snap, "gn094-receipt": gn094_snap}
    seen_receipts = []

    def fake_import(receipt):
        seen_receipts.append(receipt)
        key = receipt.get("token") if isinstance(receipt, dict) else None
        if key not in receipts:
            raise ValueError("untrusted receipt payload")
        return receipts[key]

    monkeypatch.setattr(
        cspec_runtime, "import_cspec_receipt", fake_import, raising=False
    )

    # 1. Generic with resolution_receipt only
    gen_ev = _evidence(
        _ev("PVS1", "met", "VeryStrong"), _ev("PS2", "met", "Supporting")
    )
    gen_res = _calc_tool().run(
        _request(evidence=gen_ev, resolution_receipt={"token": "generic-receipt"})
    )
    assert gen_res["status"] == "success"
    assert gen_res["data"]["classification_status"] == "computed"
    assert gen_res["data"]["classification"] == "Likely Pathogenic"
    assert gen_res["data"]["total_score"] == 9
    assert gen_res["data"]["resolution"]["resolution_id"] == gen_id

    # 2. CSpec with matching resolution_id + resolution_receipt
    cspec_ev = _evidence(
        _ev("BP4", "met", "Supporting"), _ev("BP7", "met", "Supporting")
    )
    cspec_res = _calc_tool().run(
        _request(
            scene_name="GN094",
            spec_id="GN094",
            evidence=cspec_ev,
            resolution_id=gn094_id,
            resolution_receipt={"token": "gn094-receipt"},
        )
    )
    assert cspec_res["status"] == "success"
    assert cspec_res["data"]["classification_status"] == "computed"
    assert cspec_res["data"]["classification"] == "Likely Benign"

    # 3. Recalc with resolution_receipt
    recalc_res = _recalc_tool().run(
        {
            "original_request": _request(
                evidence=_evidence(_ev("PS2", "met", "Supporting")),
                resolution_receipt={"token": "generic-receipt"},
            ),
            "replacements": [_ev("PS2", "met", "Moderate")],
        }
    )
    assert recalc_res["status"] == "success"
    assert recalc_res["data"]["before"]["total_score"] == 1
    assert recalc_res["data"]["after"]["total_score"] == 2
    assert recalc_res["data"]["point_delta"] == 1
    assert len(seen_receipts) == 4


def test_resolution_receipt_id_mismatch_and_import_errors_return_needs_review(
    tmp_path, monkeypatch
):
    """Mismatched resolution_id and ValueError/OSError from import return needs_review."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    gen_id, gen_snap = _write_snapshot(tmp_path)

    def fake_import(receipt):
        if receipt == {"kind": "oserror"}:
            raise OSError("cache dir unreadable")
        if receipt == {"kind": "valueerror"}:
            raise ValueError("tampered receipt hash")
        return gen_snap

    monkeypatch.setattr(
        cspec_runtime, "import_cspec_receipt", fake_import, raising=False
    )
    ev = _evidence(_ev("PVS1", "met", "VeryStrong"))

    mismatch = _calc_tool().run(
        _request(
            evidence=ev,
            resolution_id="cspec_" + "0" * 64,
            resolution_receipt={"kind": "ok"},
        )
    )["data"]
    assert mismatch["classification_status"] == "needs_review"
    assert mismatch["classification"] is None
    reason = mismatch["review_reasons"][0]
    assert reason["reason"] == "cspec_receipt_resolution_mismatch"
    assert reason["expected"] == gen_id
    assert reason["received"] == "cspec_" + "0" * 64

    for kind in ("valueerror", "oserror"):
        failed = _calc_tool().run(
            _request(evidence=ev, resolution_receipt={"kind": kind})
        )["data"]
        assert failed["classification_status"] == "needs_review"
        assert failed["classification"] is None
        assert failed["review_reasons"][0]["reason"] == "cspec_receipt_invalid"


def test_scene_binding_format_error_preserves_structured_details(tmp_path, monkeypatch):
    """Scene binding format errors preserve field, expected, received, resolution_scene."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path, scene_name="GN094", status="resolved")
    bad_ctx = _variant_context("GN094", disease="LZTR1-related schwannomatosis")

    result = _calc_tool().run(
        _request(
            scene_name="GN094",
            spec_id="GN094",
            resolution_id=res_id,
            variant_context=bad_ctx,
            evidence=_evidence(
                _ev("BP4", "met", "Supporting"), _ev("BP7", "met", "Supporting")
            ),
        )
    )

    assert result["status"] == "error"
    assert result["error_code"] == "cspec_scene_binding_mismatch"
    details = result["error_details"]
    assert details["reason"] == "cspec_scene_binding_mismatch"
    assert details["kind"] == "format"
    assert details["field"] == "mondo_id"
    assert details["expected"] == "MONDO:0021060"
    assert details["received"] == "LZTR1-related schwannomatosis"
    assert details["resolution_scene"] == {
        "gene": "LZTR1",
        "mondo_id": "MONDO:0021060",
        "inheritance_id": "HP:0000007",
    }


# =========================================================================== #
# Structured source_facts & criterion-independent SHA-256 fact_id deduplication
# =========================================================================== #
def test_met_criterion_requires_nonempty_structured_source_facts(tmp_path, monkeypatch):
    """Missing source_facts on legacy met pauses; malformed objects error."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)

    missing_record = _ev("PS2", "met", "Supporting")
    del missing_record["source_facts"]
    res_missing = _calc_tool().run(
        _request(resolution_id=res_id, evidence=_evidence(missing_record))
    )
    assert res_missing["status"] == "success"
    assert res_missing["data"]["classification_status"] == "needs_review"
    assert res_missing["data"]["classification"] is None
    assert any(
        r["reason"] == "missing_source_facts" and r["affected_criteria"] == ["PS2"]
        for r in res_missing["data"]["review_reasons"]
    )

    empty_record = _ev("PS2", "met", "Supporting", source_facts=[])
    res_empty = _calc_tool().run(
        _request(resolution_id=res_id, evidence=_evidence(empty_record))
    )
    assert res_empty["status"] == "success"
    assert res_empty["data"]["classification_status"] == "needs_review"
    assert res_empty["data"]["classification"] is None

    blank_field = _ev(
        "PS2",
        "met",
        "Supporting",
        source_facts=[
            {
                "source_id": "PMID:1",
                "subject_id": "   ",
                "observation_type": "de_novo",
                "observation_id": "obs-1",
            }
        ],
    )
    res_blank = _calc_tool().run(
        _request(resolution_id=res_id, evidence=_evidence(blank_field))
    )
    assert res_blank["status"] == "error"


def test_source_fact_id_independent_of_criterion_wording_strength_evidence_ids():
    """Normalized source_fact_id collapses spacing/case in source/type only."""
    f1 = normalize_source_fact(
        {
            "source_id": "  PMID:12345  ",
            "subject_id": "proband_A",
            "observation_type": "RNA-Splicing",
            "observation_id": "rt_pcr_1",
        }
    )
    f2 = normalize_source_fact(
        {
            "source_id": "pmid:12345",
            "subject_id": "proband_A",
            "observation_type": "rna  splicing",
            "observation_id": " rt_pcr_1 ",
        }
    )
    assert source_fact_id(f1) == source_fact_id(f2)

    # Distinct observation_id or case-sensitive HGVS subject_id stay distinct
    f3 = normalize_source_fact(
        {
            "source_id": "pmid:12345",
            "subject_id": "proband_A",
            "observation_type": "rna_splicing",
            "observation_id": "rt_pcr_2",
        }
    )
    assert source_fact_id(f1) != source_fact_id(f3)


def test_cross_met_source_fact_reuse_blocks_even_with_distinct_evidence_ids(
    tmp_path, monkeypatch
):
    """Reusing one source_fact across met criteria triggers duplicate_scoring_facts."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)
    shared = {
        "source_id": "PMID:99999",
        "subject_id": "family_1",
        "observation_type": "proband_case",
        "observation_id": "case_42",
    }
    pvs_other = _ev(
        "PS4",
        "met",
        "Moderate",
        rationale="PS4 rationale wording A",
        evidence_ids=["CASE:PS4"],
        source_facts=[shared],
    )
    pp4 = _ev(
        "PP4",
        "met",
        "Supporting",
        rationale="Completely different PP4 wording B",
        evidence_ids=["CASE:PP4"],
        source_facts=[
            {
                "source_id": "  pmid:99999 ",
                "subject_id": "family_1",
                "observation_type": "Proband Case",
                "observation_id": "case_42",
            }
        ],
    )

    result = _calc_tool().run(
        _request(resolution_id=res_id, evidence=_evidence(pvs_other, pp4))
    )

    assert result["status"] == "success"
    data = result["data"]
    assert data["classification_status"] == "needs_review"
    assert data["classification"] is None
    dup = next(
        r for r in data["review_reasons"] if r["reason"] == "duplicate_scoring_facts"
    )
    expected_id = source_fact_id(normalize_source_fact(shared))
    assert dup["detail"]["shared_fact_ids"] == {expected_id: ["PP4", "PS4"]}


def test_retained_evidence_ids_dedup_and_intra_record_repeat_allowed(
    tmp_path, monkeypatch
):
    """evidence_ids dedup remains enforced while intra-criterion repeats stay legal."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)

    # Distinct source_facts but shared evidence_ids -> still blocked
    shared_ev_res = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(
                _ev("PS2", "met", "Supporting", evidence_ids=["shared-id"]),
                _ev("PM6", "met", "Supporting", evidence_ids=["shared-id"]),
            ),
        )
    )["data"]
    assert shared_ev_res["classification_status"] == "needs_review"
    dup = next(
        r
        for r in shared_ev_res["review_reasons"]
        if r["reason"] == "duplicate_scoring_facts"
    )
    assert dup["detail"]["shared_evidence_ids"] == {"shared-id": ["PM6", "PS2"]}

    # Repeated source_fact inside ONE criterion -> allowed (not cross-met reuse)
    same_fact = _fact("PS2")
    intra_res = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(
                _ev(
                    "PS2",
                    "met",
                    "Strong",
                    source_facts=[same_fact, dict(same_fact)],
                )
            ),
        )
    )["data"]
    assert intra_res["classification_status"] == "computed"
    assert intra_res["total_score"] == 4


# =========================================================================== #
# assay_type, RNA splicing rejection, PVS1/BP7 + PP3/BP4, functional-only PVS1
# =========================================================================== #
@pytest.mark.parametrize("criterion", ["PS3", "BS3"])
def test_met_ps3_bs3_requires_valid_assay_type(tmp_path, monkeypatch, criterion):
    """Met PS3 and BS3 require one of the four accepted assay_type values."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)

    rec = _ev(criterion, "met", "Supporting")
    del rec["assay_type"]
    missing = _calc_tool().run(_request(resolution_id=res_id, evidence=_evidence(rec)))
    assert missing["status"] == "error"
    assert "assay_type" in missing["error"]

    bad = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(
                _ev(criterion, "met", "Supporting", assay_type="in_silico")
            ),
        )
    )
    assert bad["status"] == "error"


@pytest.mark.parametrize(
    "assay_type", ["protein_function", "expression", "functional_assay"]
)
def test_non_rna_assay_types_score_on_ps3_and_bs3(tmp_path, monkeypatch, assay_type):
    """Non-RNA functional assay_types compute normally on PS3 and BS3."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)

    ps3 = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(_ev("PS3", "met", "Strong", assay_type=assay_type)),
        )
    )["data"]
    assert ps3["classification_status"] == "computed"
    assert ps3["total_score"] == 4

    bs3 = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(_ev("BS3", "met", "Strong", assay_type=assay_type)),
        )
    )["data"]
    assert bs3["classification_status"] == "computed"
    assert bs3["total_score"] == -4


@pytest.mark.parametrize("criterion,redirect", [("PS3", "PVS1"), ("BS3", "BP7")])
@pytest.mark.parametrize(
    "assay_type,obs_type",
    [
        ("rna_splicing", "clinical_observation"),
        ("functional_assay", "rna_splicing"),
        ("protein_function", "intron_retention"),
        ("expression", "Intron-Retention"),
    ],
)
def test_rna_splicing_rejected_on_ps3_bs3_with_walker_2023_diagnostic(
    tmp_path, monkeypatch, criterion, redirect, assay_type, obs_type
):
    """RNA splicing on PS3/BS3 returns invalid_assay_criterion naming PVS1/BP7."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)
    rec = _ev(
        criterion,
        "met",
        "Strong",
        assay_type=assay_type,
        source_facts=[_fact(criterion, observation_type=obs_type)],
    )

    result = _calc_tool().run(_request(resolution_id=res_id, evidence=_evidence(rec)))

    assert result["status"] == "success"
    data = result["data"]
    assert data["classification_status"] == "needs_review"
    assert data["classification"] is None
    diag = next(
        r for r in data["review_reasons"] if r["reason"] == "invalid_assay_criterion"
    )
    assert diag["criterion"] == criterion
    assert redirect in diag["recommended_criteria"]
    assert "PVS1" in diag["alternative_criteria"]
    assert "BP7" in diag["alternative_criteria"]
    assert "Walker et al. 2023" in diag["reference"]


@pytest.mark.parametrize("criterion", ["PS3", "BS3"])
def test_rna_on_ps3_bs3_rejected_even_when_source_facts_missing(
    tmp_path, monkeypatch, criterion
):
    """RNA splicing on PS3/BS3 emits invalid_assay_criterion even without source_facts."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)
    rec = _ev(criterion, "met", "Strong", assay_type="rna_splicing")
    del rec["source_facts"]

    data = _calc_tool().run(_request(resolution_id=res_id, evidence=_evidence(rec)))[
        "data"
    ]
    assert data["classification_status"] == "needs_review"
    assert data["classification"] is None
    reasons = {r["reason"]: r for r in data["review_reasons"]}
    assert "invalid_assay_criterion" in reasons
    assert "PVS1" in reasons["invalid_assay_criterion"]["alternative_criteria"]
    assert "BP7" in reasons["invalid_assay_criterion"]["alternative_criteria"]
    assert "Walker et al. 2023" in reasons["invalid_assay_criterion"]["reference"]
    assert "missing_source_facts" in reasons


@pytest.mark.parametrize(
    "rna_code,pred_code,rna_kwargs",
    [
        ("PVS1", "PP3", {"assay_type": "rna_splicing"}),
        ("PVS1", "BP4", {"assay_type": "rna_splicing"}),
        (
            "PVS1",
            "PP3",
            {"source_facts": [_fact("PVS1", observation_type="intron_retention")]},
        ),
        ("BP7", "BP4", {"assay_type": "rna_splicing"}),
        ("BP7", "PP3", {"assay_type": "rna_splicing"}),
        (
            "BP7",
            "BP4",
            {"source_facts": [_fact("BP7", observation_type="rna_splicing")]},
        ),
    ],
)
def test_rna_confirmed_pvs1_bp7_blocked_with_splice_pp3_or_bp4_any_direction(
    tmp_path, monkeypatch, rna_code, pred_code, rna_kwargs
):
    """RNA-confirmed PVS1/BP7 blocks with splice PP3 or BP4 regardless of direction."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)
    rna_strength = "VeryStrong" if rna_code == "PVS1" else "Supporting"
    ev = _evidence(
        _ev(rna_code, "met", rna_strength, **rna_kwargs),
        _ev(
            pred_code,
            "met",
            "Supporting",
            source_facts=[_fact(pred_code, observation_type="splice_prediction")],
        ),
    )

    data = _calc_tool().run(_request(resolution_id=res_id, evidence=ev))["data"]

    assert data["classification_status"] == "needs_review"
    assert data["classification"] is None
    overlap = next(
        r
        for r in data["review_reasons"]
        if r["reason"] == "rna_splice_predictor_overlap"
    )
    assert overlap["affected_criteria"] == [rna_code, pred_code]
    assert "Walker et al. 2023" in overlap["reference"]


def test_independent_non_splicing_prediction_exempt_from_rna_overlap(
    tmp_path, monkeypatch
):
    """PP3/BP4 declaring non-splicing observation_type is not blocked by RNA PVS1."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)
    ev = _evidence(
        _ev("PVS1", "met", "VeryStrong", assay_type="rna_splicing"),
        _ev(
            "PP3",
            "met",
            "Supporting",
            source_facts=[_fact("PP3", observation_type="missense_prediction")],
        ),
    )

    data = _calc_tool().run(_request(resolution_id=res_id, evidence=ev))["data"]
    assert data["classification_status"] == "computed"
    assert data["total_score"] == 9


@pytest.mark.parametrize("response_mode", ["full", "summary"])
def test_functional_only_pvs1_blocks_and_warns_without_auto_changing_strength(
    tmp_path, monkeypatch, response_mode
):
    """Functional-only PVS1 blocks with needs_review AND warns without changing strength."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)
    ev = _evidence(
        _ev("PVS1", "met", "VeryStrong", assay_type="protein_function"),
        _ev("PS2", "met", "Moderate"),
    )

    data = _calc_tool().run(
        _request(resolution_id=res_id, evidence=ev, response_mode=response_mode)
    )["data"]

    assert data["classification_status"] == "needs_review"
    assert data["classification"] is None
    assert any(
        r["reason"] == "functional_only_pvs1_requires_lof_evidence"
        for r in data["review_reasons"]
    )
    assert any(
        w["code"] == "functional_only_pvs1_requires_lof_evidence"
        and w["severity"] == "informational"
        for w in data["warnings"]
    )
    if response_mode == "full":
        pvs1_rec = next(
            item for item in data["evidence"] if item["criterion"] == "PVS1"
        )
        assert pvs1_rec["strength"] == "VeryStrong"

    # PVS1 carrying LoF evidence alongside functional assay_type is not functional-only
    with_lof = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(
                _ev(
                    "PVS1",
                    "met",
                    "VeryStrong",
                    assay_type="protein_function",
                    source_facts=[_fact("PVS1", observation_type="frameshift")],
                ),
                _ev("PS2", "met", "Moderate"),
            ),
        )
    )["data"]
    assert with_lof["classification_status"] == "computed"
    assert with_lof["total_score"] == 10
    assert "warnings" not in with_lof


# =========================================================================== #
# Generic frequency observation validation & CSpec preservation
# =========================================================================== #
@pytest.mark.parametrize(
    "criterion,strength",
    [("PM2", "Supporting"), ("BS1", "Strong"), ("BA1", "StandAlone")],
)
def test_generic_frequency_criteria_require_validated_observations(
    tmp_path, monkeypatch, criterion, strength
):
    """Generic met PM2/BA1/BS1 require genomic binding and validated observations."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)

    # Missing genomic_id / reference_genome
    no_binding_ctx = _variant_context("GENERIC")
    del no_binding_ctx["genomic_id"]
    del no_binding_ctx["reference_genome"]
    no_binding = _calc_tool().run(
        _request(
            resolution_id=res_id,
            variant_context=no_binding_ctx,
            evidence=_evidence(_ev(criterion, "met", strength)),
        )
    )["data"]
    assert no_binding["classification_status"] == "needs_review"
    assert no_binding["classification"] is None
    assert any(
        r["reason"] == "frequency_variant_binding_missing"
        for r in no_binding["review_reasons"]
    )

    # Missing frequency_observation_ids
    no_obs = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(_ev(criterion, "met", strength)),
        )
    )["data"]
    assert no_obs["classification_status"] == "needs_review"
    assert no_obs["classification"] is None
    assert any(
        r["reason"] == "frequency_observation_missing" for r in no_obs["review_reasons"]
    )

    # Valid observation matching genomic_id and reference_genome -> computes
    obs_id = _store_freq(tmp_path, monkeypatch)
    valid = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(
                _ev(criterion, "met", strength, frequency_observation_ids=[obs_id])
            ),
        )
    )["data"]
    assert valid["classification_status"] == "computed"
    if criterion == "BA1":
        assert valid["classification"] == "Benign"
        assert valid["ba1_standalone"] is True


def test_generic_frequency_rejects_mismatches_and_invalid_sources(
    tmp_path, monkeypatch
):
    """Generic frequency gate rejects unknown ids, mismatches, and invalid sources."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)

    # Unknown observation id
    unknown = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(
                _ev(
                    "PM2",
                    "met",
                    "Supporting",
                    frequency_observation_ids=["gnomad_" + "a" * 64],
                )
            ),
        )
    )["data"]
    assert unknown["classification_status"] == "needs_review"
    assert unknown["review_reasons"][0]["reason"] == "frequency_observation_missing"

    # Variant mismatch
    wrong_var = _store_freq(tmp_path, monkeypatch, variant_id="1-999-C-T")
    res_var = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(
                _ev("PM2", "met", "Supporting", frequency_observation_ids=[wrong_var])
            ),
        )
    )["data"]
    assert res_var["classification_status"] == "needs_review"
    assert (
        res_var["review_reasons"][0]["reason"]
        == "frequency_observation_variant_mismatch"
    )

    # Assembly mismatch
    wrong_asm = _store_freq(
        tmp_path, monkeypatch, reference_genome="GRCh37", dataset="gnomad_r2_1"
    )
    res_asm = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(
                _ev("PM2", "met", "Supporting", frequency_observation_ids=[wrong_asm])
            ),
        )
    )["data"]
    assert res_asm["classification_status"] == "needs_review"
    assert (
        res_asm["review_reasons"][0]["reason"]
        == "frequency_observation_assembly_mismatch"
    )

    # Any allele_number receipt alone (even covered_no_alternate) -> rejected
    an_only = _store_site_an(tmp_path, monkeypatch, allele_specific=True)
    res_an_only = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(
                _ev("PM2", "met", "Supporting", frequency_observation_ids=[an_only])
            ),
        )
    )["data"]
    assert res_an_only["classification_status"] == "needs_review"
    assert (
        res_an_only["review_reasons"][0]["reason"] == "frequency_observation_mismatch"
    )

    # Bare not_found on PM2 without verified coverage -> rejected
    bare_nf = _store_freq(
        tmp_path,
        monkeypatch,
        lookup_status="not_found",
        ac=None,
        an=None,
        af=None,
        faf95=None,
    )
    res_bare_nf = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(
                _ev("PM2", "met", "Supporting", frequency_observation_ids=[bare_nf])
            ),
        )
    )["data"]
    assert res_bare_nf["classification_status"] == "needs_review"
    assert (
        res_bare_nf["review_reasons"][0]["reason"]
        == "frequency_observation_unverified_absence"
    )

    # not_found paired with uncertain indel site-AN (verified_positive_an) -> rejected
    indel_an = _store_site_an(tmp_path, monkeypatch, allele_specific=False)
    res_indel = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(
                _ev(
                    "PM2",
                    "met",
                    "Supporting",
                    frequency_observation_ids=[bare_nf, indel_an],
                )
            ),
        )
    )["data"]
    assert res_indel["classification_status"] == "needs_review"
    assert (
        res_indel["review_reasons"][0]["reason"]
        == "frequency_observation_uncertain_detectability"
    )

    # not_found paired with covered_no_alternate site-AN of ANOTHER callset ->
    # a joint miss is verified by no receipt (no joint all-sites file exists),
    # and an exome receipt does not fill in.
    res_cross = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(
                _ev(
                    "PM2",
                    "met",
                    "Supporting",
                    frequency_observation_ids=[bare_nf, an_only],
                )
            ),
        )
    )["data"]
    assert res_cross["classification_status"] == "needs_review"
    assert (
        res_cross["review_reasons"][0]["reason"]
        == "frequency_observation_unverified_absence"
    )

    # An exome miss paired with the exome covered_no_alternate site-AN, both
    # from the official source -> verified absence accepted.
    exome_nf = _store_freq(
        tmp_path,
        monkeypatch,
        lookup_status="not_found",
        ac=None,
        an=None,
        af=None,
        faf95=None,
        callset="exome",
    )
    res_covered = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(
                _ev(
                    "PM2",
                    "met",
                    "Supporting",
                    frequency_observation_ids=[exome_nf, an_only],
                )
            ),
        )
    )["data"]
    assert res_covered["classification_status"] == "computed"
    assert res_covered["total_score"] == 1

    # The same pair with a site-AN receipt of no recorded source, a fixture
    # source, or a positive status over a zero AN -> refused, never scored.
    untrusted = _store_site_an(tmp_path, monkeypatch, source=None)
    res_untrusted = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(
                _ev(
                    "PM2",
                    "met",
                    "Supporting",
                    frequency_observation_ids=[exome_nf, untrusted],
                )
            ),
        )
    )["data"]
    assert res_untrusted["classification_status"] == "needs_review"
    assert (
        res_untrusted["review_reasons"][0]["reason"] == "frequency_observation_mismatch"
    )
    assert "official gnomAD all-sites" in res_untrusted["review_reasons"][0]["detail"]
    fixture = _store_site_an(
        tmp_path,
        monkeypatch,
        source=dict(_official_site_source("exome"), manifest_kind="fixture"),
    )
    res_fixture = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(
                _ev(
                    "PM2",
                    "met",
                    "Supporting",
                    frequency_observation_ids=[exome_nf, fixture],
                )
            ),
        )
    )["data"]
    assert res_fixture["classification_status"] == "needs_review"
    zero_an = _store_site_an(tmp_path, monkeypatch, an=0)
    res_zero = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(
                _ev(
                    "PM2",
                    "met",
                    "Supporting",
                    frequency_observation_ids=[exome_nf, zero_an],
                )
            ),
        )
    )["data"]
    assert res_zero["classification_status"] == "needs_review"
    assert res_zero["review_reasons"][0]["reason"] == "frequency_observation_mismatch"

    # A FAF-only legacy record has no verified count, denominator or source.
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))
    old_obs = store_frequency_observation(
        {
            "variant_id": "1-100-A-G",
            "reference_genome": "GRCh38",
            "dataset": "gnomad_r4",
            "dataset_release": "4.1",
            "callset": "joint",
            "faf95": {"popmax": 0.0},
        }
    )
    res_old = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(
                _ev("PM2", "met", "Supporting", frequency_observation_ids=[old_obs])
            ),
        )
    )["data"]
    assert res_old["classification_status"] == "needs_review"
    assert res_old["classification"] is None
    assert (
        res_old["review_reasons"][0]["reason"] == "frequency_observation_invalid_source"
    )

    # Failed lookup_status -> rejected
    for status_name in ("service_error", "rate_limited", "invalid_query"):
        failed_obs = _store_freq(tmp_path, monkeypatch, lookup_status=status_name)
        res_failed = _calc_tool().run(
            _request(
                resolution_id=res_id,
                evidence=_evidence(
                    _ev(
                        "PM2",
                        "met",
                        "Supporting",
                        frequency_observation_ids=[failed_obs],
                    )
                ),
            )
        )["data"]
        assert res_failed["classification_status"] == "needs_review"
        assert (
            res_failed["review_reasons"][0]["reason"]
            == "frequency_observation_mismatch"
        )


def test_cspec_preserves_existing_frequency_rule_validation(tmp_path, monkeypatch):
    """CSpec resolved path keeps its existing versioned frequency rule evaluation."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path, scene_name="GN003", status="resolved")

    # Matches GN003 BA1 (> 0.00056 in gnomAD v4.1 joint Grpmax FAF95)
    ba1_obs = _store_freq(tmp_path, monkeypatch, faf95={"popmax": 0.0006})
    ba1_ok = _calc_tool().run(
        _request(
            scene_name="GN003",
            spec_id="GN003",
            resolution_id=res_id,
            evidence=_evidence(
                _ev("BA1", "met", "StandAlone", frequency_observation_ids=[ba1_obs])
            ),
        )
    )["data"]
    assert ba1_ok["classification_status"] == "computed"
    assert ba1_ok["classification"] == "Benign"

    # Fails GN003 PM2 threshold (< 0.00001)
    pm2_high = _store_freq(tmp_path, monkeypatch, faf95={"popmax": 0.001})
    pm2_fail = _calc_tool().run(
        _request(
            scene_name="GN003",
            spec_id="GN003",
            resolution_id=res_id,
            evidence=_evidence(
                _ev("PM2", "met", "Supporting", frequency_observation_ids=[pm2_high])
            ),
        )
    )["data"]
    assert pm2_fail["classification_status"] == "needs_review"
    assert pm2_fail["review_reasons"][0]["reason"] == "frequency_observation_mismatch"


# =========================================================================== #
# blocking_issues: string (material) vs structured material | informational
# =========================================================================== #
@pytest.mark.parametrize("response_mode", ["full", "summary"])
def test_blocking_issues_informational_warns_without_blocking(
    tmp_path, monkeypatch, response_mode
):
    """Informational blocking_issues do not block and appear in warnings."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)
    info_issue = {
        "code": "low_cohort_n",
        "severity": "informational",
        "message": "Control cohort size note for reviewer",
        "affected_criteria": ["PS4"],
    }

    data = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(
                _ev("PVS1", "met", "VeryStrong"), _ev("PS2", "met", "Supporting")
            ),
            blocking_issues=[info_issue],
            response_mode=response_mode,
        )
    )["data"]

    assert data["classification_status"] == "computed"
    assert data["classification"] == "Likely Pathogenic"
    assert data["total_score"] == 9
    assert data["warnings"] == [info_issue]


def test_blocking_issues_material_blocks_and_mixed_keeps_info_warning(
    tmp_path, monkeypatch
):
    """Strings and material objects block while informational entries stay warnings."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)
    mat_obj = {
        "code": "transcript_ambiguity",
        "severity": "material",
        "message": "MANE transcript unconfirmed",
        "affected_criteria": ["PVS1"],
    }
    info_obj = {
        "code": "literature_note",
        "severity": "informational",
        "message": "Preprint noted for follow-up",
    }

    # Legacy string blocks
    str_res = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(_ev("PVS1", "met", "VeryStrong")),
            blocking_issues=["unresolved gene-disease match"],
        )
    )["data"]
    assert str_res["classification_status"] == "needs_review"
    assert str_res["review_reasons"][0]["reason"] == "blocking_issues_present"

    # Mixed material + informational blocks on material only and preserves warning
    mixed = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(_ev("PVS1", "met", "VeryStrong")),
            blocking_issues=["legacy blocker", mat_obj, info_obj],
        )
    )["data"]
    assert mixed["classification_status"] == "needs_review"
    assert mixed["classification"] is None
    blocking_reason = next(
        r for r in mixed["review_reasons"] if r["reason"] == "blocking_issues_present"
    )
    assert blocking_reason["detail"] == ["legacy blocker", mat_obj]
    assert mixed["warnings"] == [info_obj]

    # Invalid severity rejected
    bad_sev = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(_ev("PVS1", "met", "VeryStrong")),
            blocking_issues=[
                {"code": "x", "severity": "warning", "message": "not a valid level"}
            ],
        )
    )
    assert bad_sev["status"] == "error"


# =========================================================================== #
# Conditional strength JSON Schema & aggregated offending fields
# =========================================================================== #
def test_runtime_aggregates_all_offending_strength_fields_at_once(
    tmp_path, monkeypatch
):
    """Runtime validation aggregates every offending strength field in one error."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)
    ev = _evidence(
        overrides={
            "PS1": {"status": "not_met", "strength": "Strong"},
            "PS4": {"status": "not_assessed", "strength": "Moderate"},
            "PM1": {"status": "met", "strength": None},
            "BA1": {"status": "met", "strength": "Strong"},
        }
    )

    result = _calc_tool().run(_request(resolution_id=res_id, evidence=ev))

    assert result["status"] == "error"
    assert result["error_code"] == "invalid_evidence_strength"
    violations = result["error_details"]["violations"]
    assert len(violations) == 4
    fields = {v["field"] for v in violations}
    assert fields == {
        f"evidence[{CRITERIA.index('PS1')}].strength",
        f"evidence[{CRITERIA.index('PS4')}].strength",
        f"evidence[{CRITERIA.index('PM1')}].strength",
        f"evidence[{CRITERIA.index('BA1')}].strength",
    }
    for path in fields:
        assert path in result["error"]


def test_catalog_schema_enforces_conditional_strength_and_new_inputs():
    """Catalog JSON Schema enforces conditional strength and new required inputs."""
    calc_schema = _catalog()["ACMG_calculate_classification"]["parameter"]
    recalc_schema = _catalog()["ACMG_recalculate_classification"]["parameter"]

    # Valid payload with new inputs passes schema
    valid = _request(
        resolution_receipt={"version": 1},
        evidence=_evidence(
            _ev("PS3", "met", "Supporting", assay_type="rna_splicing"),
            _ev("BA1", "met", "StandAlone"),
        ),
        blocking_issues=[
            "material string",
            {
                "code": "note_1",
                "severity": "informational",
                "message": "FYI only",
                "affected_criteria": ["PS3"],
            },
        ],
    )
    jsonschema.validate(valid, calc_schema)

    # Non-met with non-null strength rejected by conditional schema
    bad_nonmet = _request(
        evidence=_evidence(
            overrides={"PS1": {"status": "not_met", "strength": "Strong"}}
        )
    )
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(bad_nonmet, calc_schema)

    # Met non-BA1 with null strength rejected by conditional schema
    bad_met_null = _request(
        evidence=_evidence(overrides={"PS1": {"status": "met", "strength": None}})
    )
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(bad_met_null, calc_schema)

    # Met BA1 with Strong rejected; met BA1 with null accepted
    bad_ba1 = _request(
        evidence=_evidence(overrides={"BA1": {"status": "met", "strength": "Strong"}})
    )
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(bad_ba1, calc_schema)
    ok_ba1_null = _request(
        evidence=_evidence(overrides={"BA1": {"status": "met", "strength": None}})
    )
    jsonschema.validate(ok_ba1_null, calc_schema)

    # Legacy met without source_facts passes schema (pauses as needs_review at runtime),
    # while malformed source_facts objects are rejected by schema.
    no_facts = _ev("PS2", "met", "Supporting")
    del no_facts["source_facts"]
    jsonschema.validate(_request(evidence=_evidence(no_facts)), calc_schema)

    malformed_fact = _ev(
        "PS2",
        "met",
        "Supporting",
        source_facts=[
            {
                "source_id": "PMID:1",
                "subject_id": "   ",
                "observation_type": "de_novo",
                "observation_id": "obs-1",
            }
        ],
    )
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(_request(evidence=_evidence(malformed_fact)), calc_schema)

    # Met PS3 without assay_type rejected
    no_assay = _ev("PS3", "met", "Supporting")
    del no_assay["assay_type"]
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(_request(evidence=_evidence(no_assay)), calc_schema)

    # Recalc schema also enforces conditional non-met strength on replacements
    recalc_bad = {
        "original_request": _request(
            evidence=_evidence(_ev("PS2", "met", "Supporting"))
        ),
        "replacements": [_ev("PS1", "not_met", "Strong")],
    }
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(recalc_bad, recalc_schema)


# =========================================================================== #
# Scoring invariance & additional cross-path edge cases
# =========================================================================== #
def test_tavtigian_points_and_svi_caps_unchanged_with_valid_receipt(
    tmp_path, monkeypatch
):
    """Tavtigian 2020 point totals and 5.99 svi_points boundary remain unchanged."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)

    lp = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(
                _ev("PVS1", "met", "VeryStrong"), _ev("PS2", "met", "Supporting")
            ),
        )
    )["data"]
    assert lp["classification"] == "Likely Pathogenic"
    assert lp["total_score"] == 9

    vus_599 = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(
                _ev("PS2", "met", "Supporting"),
                _ev("PM3", "met", "Moderate"),
                _ev("PP1", "met", "Moderate", svi_points=2.99),
            ),
        )
    )["data"]
    assert vus_599["classification"] == "VUS"
    assert vus_599["total_score"] == 5.99


def test_resolution_receipt_without_importer_returns_needs_review(
    tmp_path, monkeypatch
):
    """Passing resolution_receipt before C's importer exists returns needs_review."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    monkeypatch.delattr(cspec_runtime, "import_cspec_receipt", raising=False)

    data = _calc_tool().run(
        _request(
            evidence=_evidence(_ev("PVS1", "met", "VeryStrong")),
            resolution_receipt={"version": 1},
        )
    )["data"]
    assert data["classification_status"] == "needs_review"
    assert data["classification"] is None
    assert data["review_reasons"][0]["reason"] == "cspec_receipt_import_unavailable"


def test_imported_historical_receipt_is_rejected(tmp_path, monkeypatch):
    """A historical snapshot returned by import_cspec_receipt is also rejected."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    _, hist_snap = _write_snapshot(tmp_path, historical=True)
    monkeypatch.setattr(
        cspec_runtime, "import_cspec_receipt", lambda _r: hist_snap, raising=False
    )

    data = _calc_tool().run(
        _request(
            evidence=_evidence(_ev("PVS1", "met", "VeryStrong")),
            resolution_receipt={"kind": "hist"},
        )
    )["data"]
    assert data["classification_status"] == "needs_review"
    assert data["classification"] is None
    assert data["historical"] is True
    assert data["degraded"] is True
    assert data["review_reasons"][0]["reason"] == "historical_snapshot"


def test_ba1_and_bs1_shared_source_fact_blocked(tmp_path, monkeypatch):
    """Cross-met source_facts deduplication includes stand-alone BA1."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)
    obs_id = _store_freq(tmp_path, monkeypatch, af=0.06)
    shared = _fact("FREQ", observation_type="allele_frequency", observation_id=obs_id)

    data = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(
                _ev(
                    "BA1",
                    "met",
                    "StandAlone",
                    frequency_observation_ids=[obs_id],
                    source_facts=[shared],
                ),
                _ev(
                    "BS1",
                    "met",
                    "Strong",
                    frequency_observation_ids=[obs_id],
                    source_facts=[shared],
                ),
            ),
        )
    )["data"]
    assert data["classification_status"] == "needs_review"
    assert data["classification"] is None
    dup = next(
        r for r in data["review_reasons"] if r["reason"] == "duplicate_scoring_facts"
    )
    expected_id = source_fact_id(normalize_source_fact(shared))
    assert dup["detail"]["shared_fact_ids"] == {expected_id: ["BA1", "BS1"]}


def test_non_rna_pvs1_with_pp3_allowed_and_rna_pvs1_has_no_functional_warning(
    tmp_path, monkeypatch
):
    """Non-RNA PVS1+PP3 scores normally, and RNA-confirmed PVS1 emits no functional warning."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)

    non_rna = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(
                _ev("PVS1", "met", "VeryStrong"),
                _ev("PP3", "met", "Supporting"),
            ),
        )
    )["data"]
    assert non_rna["classification_status"] == "computed"
    assert non_rna["total_score"] == 9
    assert "warnings" not in non_rna

    rna_only = _calc_tool().run(
        _request(
            resolution_id=res_id,
            evidence=_evidence(
                _ev("PVS1", "met", "VeryStrong", assay_type="rna_splicing"),
            ),
        )
    )["data"]
    assert rna_only["classification_status"] == "computed"
    assert rna_only["total_score"] == 8
    assert "warnings" not in rna_only


def test_recalc_blocks_duplicate_source_fact_and_rna_ps3_replacement(
    tmp_path, monkeypatch
):
    """Recalculation pauses after replacement introducing duplicate facts or RNA PS3."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)
    pvs1 = _ev("PVS1", "met", "VeryStrong")
    original = _request(resolution_id=res_id, evidence=_evidence(pvs1))

    dup_recalc = _recalc_tool().run(
        {
            "original_request": original,
            "replacements": [
                _ev(
                    "PS2",
                    "met",
                    "Supporting",
                    source_facts=list(pvs1["source_facts"]),
                )
            ],
        }
    )["data"]
    assert dup_recalc["before"]["classification_status"] == "computed"
    assert dup_recalc["after"]["classification_status"] == "needs_review"
    assert dup_recalc["point_delta"] is None
    assert any(
        r["reason"] == "duplicate_scoring_facts"
        for r in dup_recalc["after"]["review_reasons"]
    )

    rna_recalc = _recalc_tool().run(
        {
            "original_request": original,
            "replacements": [_ev("PS3", "met", "Strong", assay_type="rna_splicing")],
        }
    )["data"]
    assert rna_recalc["after"]["classification_status"] == "needs_review"
    assert any(
        r["reason"] == "invalid_assay_criterion"
        for r in rna_recalc["after"]["review_reasons"]
    )


def test_cspec_blocks_rna_ps3_and_keeps_informational_warning_in_summary(
    tmp_path, monkeypatch
):
    """CSpec path blocks RNA PS3 and preserves informational warnings in summary mode."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path, scene_name="GN094", status="resolved")
    info_issue = {
        "code": "curation_note",
        "severity": "informational",
        "message": "FYI note preserved on CSpec summary",
    }

    ok_summary = _calc_tool().run(
        _request(
            scene_name="GN094",
            spec_id="GN094",
            resolution_id=res_id,
            evidence=_evidence(
                _ev("BP4", "met", "Supporting"), _ev("BP7", "met", "Supporting")
            ),
            blocking_issues=[info_issue],
            response_mode="summary",
        )
    )["data"]
    assert ok_summary["classification_status"] == "computed"
    assert ok_summary["classification"] == "Likely Benign"
    assert ok_summary["warnings"] == [info_issue]

    bad_ps3 = _calc_tool().run(
        _request(
            scene_name="GN094",
            spec_id="GN094",
            resolution_id=res_id,
            evidence=_evidence(_ev("PS3", "met", "Strong", assay_type="rna_splicing")),
        )
    )["data"]
    assert bad_ps3["classification_status"] == "needs_review"
    assert bad_ps3["classification"] is None
    assert any(
        r["reason"] == "invalid_assay_criterion" for r in bad_ps3["review_reasons"]
    )


def test_scene_binding_mismatch_pause_and_generic_format_error_details(
    tmp_path, monkeypatch
):
    """Exact scene mismatch pauses with fields; generic format error preserves details."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)

    mismatch = _calc_tool().run(
        _request(
            resolution_id=res_id,
            variant_context=_variant_context("GENERIC", disease="MONDO:0000002"),
            evidence=_evidence(_ev("PVS1", "met", "VeryStrong")),
        )
    )["data"]
    assert mismatch["classification_status"] == "needs_review"
    reason = mismatch["review_reasons"][0]
    assert reason["reason"] == "cspec_scene_binding_mismatch"
    assert reason["field"] == "mondo_id"
    assert reason["expected"] == "MONDO:0000001"
    assert reason["received"] == "MONDO:0000002"
    assert reason["resolution_scene"] == {
        "gene": "TESTGENE",
        "mondo_id": "MONDO:0000001",
        "inheritance_id": "HP:0000006",
    }

    fmt_err = _calc_tool().run(
        _request(
            resolution_id=res_id,
            variant_context=_variant_context("GENERIC", inheritance_mode="AD or AR"),
            evidence=_evidence(_ev("PVS1", "met", "VeryStrong")),
        )
    )
    assert fmt_err["status"] == "error"
    assert fmt_err["error_code"] == "cspec_scene_binding_mismatch"
    assert fmt_err["error_details"] == {
        "reason": "cspec_scene_binding_mismatch",
        "kind": "format",
        "field": "inheritance_id",
        "expected": "HP:0000006",
        "received": "AD or AR",
        "resolution_scene": {
            "gene": "TESTGENE",
            "mondo_id": "MONDO:0000001",
            "inheritance_id": "HP:0000006",
        },
    }


# =========================================================================== #
# Miss receipts from the public tool, through validate, recalculate, calculate
# =========================================================================== #
#
# `gnomad_get_variant_populations(include_frequency_evidence=true)` writes a
# typed `not_found` observation per applicable callset on a verified miss. The
# tests below cite those receipts exactly as the public tool writes them --
# through its `run`, with HTTP scripted -- at the three public entry points
# that share the generic gate, so producer and consumer are held together by
# one regression. Pairing is strict and per observation: a miss is verified
# only by a site receipt of the same allele, dataset, release, assembly and
# callset, from the official all-sites source.

ENDPOINT = "https://gnomad.broadinstitute.org/api"
MISS_BODY = {"errors": [{"message": "Variant not found"}], "data": {"variant": None}}


class _Reply:
    def __init__(self, payload, status_code=200):
        self.payload = payload
        self.status_code = status_code
        self.url = ENDPOINT
        self.text = ""
        self.headers = {}

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


def _validate_tool():
    return ClinicalCalculatorTool(
        {
            "name": "ACMG_validate_evidence",
            "fields": {"calculator": "acmg_validate_evidence"},
        }
    )


@pytest.fixture(autouse=True)
def _control_cache():
    """The miss receipts below are written by the real populations tool, whose
    positive-control cache is module level; keep its state out of other tests."""
    GNOMAD_SELF_TEST_CACHE.clear()
    yield
    GNOMAD_SELF_TEST_CACHE.clear()


def _tool_miss_receipts(variant="1-100-A-G", callset=None, body=MISS_BODY):
    """The miss receipts `gnomad_get_variant_populations` writes, by callset,
    into whatever store this test has pointed the observation directory at."""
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
    # business call.
    GNOMAD_SELF_TEST_CACHE.store((ENDPOINT, "gnomad_r4", "GRCh38"), {"passed": True})
    reply = _Reply(body)
    tool.session.post = lambda *_args, **_kwargs: reply
    tool.session.request = lambda *_args, **_kwargs: reply
    arguments = {"variant_id": variant, "include_frequency_evidence": True}
    if callset is not None:
        arguments["callset"] = callset
    return tool.run(arguments)


def _pm2_request(res_id, ids, **context):
    return _request(
        resolution_id=res_id,
        variant_context=_variant_context("GENERIC", **context),
        evidence=_evidence(
            _ev("PM2", "met", "Supporting", frequency_observation_ids=list(ids))
        ),
    )


def _reason_codes(data):
    return [reason["reason"] for reason in data["review_reasons"]]


@pytest.mark.parametrize("callset, other", [("exome", "genome"), ("genome", "exome")])
def test_validate_accepts_a_tool_written_miss_only_beside_its_own_callsets_receipt(
    tmp_path, monkeypatch, callset, other
):
    """ACMG_validate_evidence: the miss receipt and the site receipt of the same
    callset pass; the other callset's receipt, in either direction, does not."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)
    result = _tool_miss_receipts(callset=callset)
    assert result["lookup_status"] == "not_found"
    miss = result["frequency_evidence"][0]["observation_id"]
    same = _store_site_an(tmp_path, monkeypatch, callset=callset)
    elsewhere = _store_site_an(tmp_path, monkeypatch, callset=other)

    paired = _validate_tool().run({"request": _pm2_request(res_id, [miss, same])})[
        "data"
    ]
    assert paired["ready"] is True, paired["review_reasons"]
    assert paired["classification"] is None

    crossed = _validate_tool().run(
        {"request": _pm2_request(res_id, [miss, elsewhere])}
    )["data"]
    assert crossed["ready"] is False
    assert _reason_codes(crossed) == ["frequency_observation_unverified_absence"]

    # The other direction: the other callset's miss is not verified by this
    # callset's receipt either.
    other_miss = _tool_miss_receipts(callset=other)["frequency_evidence"][0][
        "observation_id"
    ]
    reversed_ = _validate_tool().run(
        {"request": _pm2_request(res_id, [other_miss, same])}
    )["data"]
    assert reversed_["ready"] is False
    assert _reason_codes(reversed_) == ["frequency_observation_unverified_absence"]


def test_validate_refuses_a_tool_written_joint_miss_beside_both_site_receipts(
    tmp_path, monkeypatch
):
    """The joint callset has no all-sites file: an exome and a genome receipt
    together still do not verify its miss."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)
    receipts = {
        o["callset"]: o["observation_id"]
        for o in _tool_miss_receipts()["frequency_evidence"]
    }
    assert sorted(receipts) == ["exome", "genome", "joint"]
    exome = _store_site_an(tmp_path, monkeypatch, callset="exome")
    genome = _store_site_an(tmp_path, monkeypatch, callset="genome")

    data = _validate_tool().run(
        {"request": _pm2_request(res_id, [receipts["joint"], exome, genome])}
    )["data"]

    assert data["ready"] is False
    assert _reason_codes(data) == ["frequency_observation_unverified_absence"]


def test_calculate_and_recalculate_pair_a_tool_written_miss_per_observation(
    tmp_path, monkeypatch
):
    """ACMG_calculate_classification scores the paired miss one point;
    ACMG_recalculate_classification, given the cross-callset pair instead,
    pauses after the replacement and reports the point withdrawn."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)
    miss = _tool_miss_receipts(callset="exome")["frequency_evidence"][0][
        "observation_id"
    ]
    same = _store_site_an(tmp_path, monkeypatch, callset="exome")
    elsewhere = _store_site_an(tmp_path, monkeypatch, callset="genome")

    computed = _calc_tool().run(_pm2_request(res_id, [miss, same]))["data"]
    assert computed["classification_status"] == "computed"
    assert computed["total_score"] == 1

    recalc = _recalc_tool().run(
        {
            "original_request": _pm2_request(res_id, [miss, same]),
            "replacements": [
                _ev(
                    "PM2",
                    "met",
                    "Supporting",
                    frequency_observation_ids=[miss, elsewhere],
                )
            ],
        }
    )["data"]

    assert recalc["before"]["classification_status"] == "computed"
    assert recalc["before"]["total_score"] == 1
    assert recalc["after"]["classification_status"] == "needs_review"
    assert recalc["after"]["classification"] is None
    # A paused classification reports no total, so no delta either; the
    # pause names the pair that was not verified.
    assert recalc["point_delta"] is None
    assert recalc["after"]["total_score"] is None
    assert _reason_codes(recalc["after"]) == [
        "frequency_observation_unverified_absence"
    ]
    change = recalc["changes"][0]
    assert change["criterion"] == "PM2" and change["changed"] is True
    assert change["before_contribution"]["points"] == 1


def test_validate_refuses_a_tool_written_indel_miss_even_beside_an_indel_receipt(
    tmp_path, monkeypatch
):
    """The miss receipt carries the tool's own detectability; a per-base allele
    number cannot show an indel was callable, so nothing verifies it."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)
    indel = "1-100-A-AG"
    miss = _tool_miss_receipts(variant=indel)["frequency_evidence"][0]["observation_id"]
    receipt = _store_site_an(
        tmp_path, monkeypatch, allele_specific=False, variant_id=indel
    )

    bare = _validate_tool().run(
        {"request": _pm2_request(res_id, [miss], genomic_id=indel)}
    )["data"]
    assert bare["ready"] is False
    assert _reason_codes(bare) == ["frequency_observation_uncertain_detectability"]

    paired = _validate_tool().run(
        {"request": _pm2_request(res_id, [miss, receipt], genomic_id=indel)}
    )["data"]
    assert paired["ready"] is False
    assert "frequency_observation_uncertain_detectability" in _reason_codes(paired)


def test_validate_refuses_site_receipts_of_an_untrusted_or_mismatched_origin(
    tmp_path, monkeypatch
):
    """No source, a fixture source, another release, another dataset or
    another allele: each is refused by name and never read as coverage."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))
    res_id, _ = _write_snapshot(tmp_path)
    miss = _tool_miss_receipts(callset="exome")["frequency_evidence"][0][
        "observation_id"
    ]

    def codes(**kwargs):
        receipt = _store_site_an(tmp_path, monkeypatch, callset="exome", **kwargs)
        return _reason_codes(
            _validate_tool().run({"request": _pm2_request(res_id, [miss, receipt])})[
                "data"
            ]
        )

    # No source at all.
    assert codes(source=None) == ["frequency_observation_mismatch"]
    # A fixture file: labelled so on every receipt it produces.
    assert codes(
        source=dict(_official_site_source("exome"), manifest_kind="fixture")
    ) == ["frequency_observation_mismatch"]
    # A fabricated object url.
    assert codes(
        source=dict(
            _official_site_source("exome"),
            source_url="https://example.invalid/sites.tsv.bgz",
        )
    ) == ["frequency_observation_mismatch"]
    # A record of a release with no official all-sites file, even one whose
    # source agrees with it.
    assert codes(
        dataset_release="4.0",
        source=dict(_official_site_source("exome"), release="4.0"),
    ) == ["frequency_observation_mismatch"]
    # Another dataset, with a source that agrees with the record.
    assert codes(
        dataset="gnomad_r3",
        source=dict(_official_site_source("exome"), dataset="gnomad_r3"),
    ) == ["frequency_observation_mismatch"]
    # Another allele is not evidence for this variant at all, so it is named
    # as such before any pairing is attempted.
    assert codes(variant_id="1-999-C-T") == ["frequency_observation_variant_mismatch"]
    # A positive status over a zero AN, and a receipt that is merely a
    # positive AN without a verified absence.
    assert codes(an=0) == ["frequency_observation_mismatch"]
    assert codes(an=None) == ["frequency_observation_mismatch"]
    assert codes(alternate_status="unavailable") == ["frequency_observation_mismatch"]
