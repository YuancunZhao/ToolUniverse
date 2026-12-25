"""Verified-CSpec combination execution and runtime receipt validation."""

import hashlib
import json
import re
from pathlib import Path

import pytest
from helpers.acmg_sources import (
    source_record,
    bind_test_request,
    isolated_receipts as isolated_receipts,
)
from helpers.cspec_fixtures import attachment_block, serve_page_material

from tooluniverse.clingen_tool import ClinGenTool
from tooluniverse.clinical_calculators_tool import ClinicalCalculatorTool
from tooluniverse.cspec_combination import build_combination_material
from tooluniverse.cspec_runtime import _inheritance, _mondo
from tooluniverse.frequency_evidence import store_frequency_observation

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("isolated_receipts")]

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


def _ev(criterion, status="not_assessed", strength=None, **extra):
    record = {
        "criterion": criterion,
        "status": status,
        "strength": strength,
        "rationale": "synthetic public rule fact" if status == "met" else "",
        "source_refs": ["synthetic:public"] if status == "met" else [],
        "rule_refs": ["synthetic:rule"] if status == "met" else [],
        "evidence_ids": [f"fact-{criterion}"] if status == "met" else [],
    }
    record.update(extra)
    return source_record(record)


def _variant_context(spec_id=None):
    if spec_id == "GN019":
        return {
            "variant": "NM_000261.2:c.1000C>T",
            "genomic_id": "1-100-A-G",
            "reference_genome": "GRCh38",
            "gene": "MYOC",
            "disease": "MONDO:0005338",
            "inheritance_mode": "Autosomal dominant inheritance",
        }
    if spec_id == "GN094":
        return {
            "variant": "NM_006767.4:c.1000C>T",
            "genomic_id": "1-100-A-G",
            "reference_genome": "GRCh38",
            "gene": "LZTR1",
            "disease": "MONDO:0021060",
            "inheritance_mode": "Autosomal recessive inheritance",
        }
    if spec_id == "GN003":
        return {
            "variant": "NM_000314.8:c.1000C>T",
            "genomic_id": "1-100-A-G",
            "reference_genome": "GRCh38",
            "gene": "PTEN",
            "disease": "MONDO:0017623",
            "inheritance_mode": "Autosomal dominant inheritance",
        }
    return {
        "variant": "NM_999999.1:c.1000C>T",
        "gene": "TESTGENE",
        "disease": "MONDO:0000001",
        "inheritance_mode": "Autosomal dominant inheritance",
    }


def _arguments(
    spec_id=None,
    combination_method=None,
    evidence=None,
    resolution_id=None,
    response_mode="full",
    blocking_issues=None,
    variant_context=None,
    applicable_rules_complete=True,
):
    resolved = spec_id is not None
    rule_context = {
        "cspec_lookup_status": "released_spec_found"
        if resolved
        else "no_released_spec",
        "specification": {
            "id": spec_id,
            "version": {"GN019": "2.1", "GN094": "1.3", "GN003": "3.2"}.get(
                spec_id, "1.0"
            ),
            "source_url": f"https://cspec.example/{spec_id}",
            "vcep": "Synthetic public VCEP",
        }
        if resolved
        else None,
        "applicable_rules_complete": applicable_rules_complete,
        "combination_method": combination_method
        or (
            "gn019_point_v1"
            if spec_id == "GN019"
            else "cspec_combination_v1"
            if resolved
            else "tavtigian2020"
        ),
        "response_mode": response_mode,
    }
    if resolution_id:
        rule_context["resolution_id"] = resolution_id
    # Bind positive synthetic cases to the same version and rule set as their fixtures.
    ids = {"GN019": "635003681", "GN094": "1532496151", "GN003": "135640513"}
    if spec_id in ids and evidence:
        version = rule_context["specification"]["version"]
        url = (
            f"https://cspec.genome.network/cspec/ui/svi/doc/{spec_id}?version={version}"
        )
        evidence = [
            dict(row, rule_refs=[f"{url}#ruleSet-{ids[spec_id]}-{row['criterion']}"])
            if row.get("rule_refs") == ["synthetic:rule"]
            else row
            for row in evidence
        ]
    return {
        "variant_context": variant_context or _variant_context(spec_id),
        "rule_context": rule_context,
        "evidence": evidence or [_ev(code) for code in CRITERIA],
        "blocking_issues": blocking_issues or [],
    }


def _tool():
    return ClinicalCalculatorTool(
        {
            "name": "ACMG_calculate_classification",
            "fields": {"calculator": "acmg_classification"},
        }
    )


def real_decision_tree():
    """The real GN003 PVS1 decision tree (public ClinGen file, 122,417 bytes)."""
    return (
        Path(__file__).resolve().parents[1]
        / "fixtures"
        / "cspec"
        / "PVS1_DecisionTree_PTEN.pdf"
    ).read_bytes()


def rewrite_snapshot(tmp_path, resolution_id, mutate):
    """Rewrite a frozen snapshot with `mutate(material)` and re-seal it.

    The content address, the response copy and the file name are recomputed,
    so the result is as valid a snapshot as the runtime would accept.
    """
    path = tmp_path / f"{resolution_id}.json"
    snapshot = json.loads(path.read_text())
    material = snapshot["public_material"]
    mutate(material)
    canonical = json.dumps(
        material, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    new_id = f"cspec_{digest}"
    snapshot["public_material"] = material
    snapshot["material_sha256"] = digest
    snapshot["resolution_id"] = new_id
    response = snapshot["response"]
    response.update(resolution_id=new_id, material_sha256=digest)
    (tmp_path / f"{new_id}.json").write_text(json.dumps(snapshot))
    return new_id


def _snapshot(
    tmp_path, spec_id, status="resolved", rule_set_id=None, legacy_material=False
):
    """Write a snapshot for `spec_id` and return its resolution id.

    The page is the real registry page. `legacy_material=True` writes what the
    runtime froze before attachments were verified: a text rendering of the
    page and no attachment records.
    """
    version = {"GN019": "2.1", "GN094": "1.3", "GN003": "3.2"}.get(spec_id, "1.0")
    rule_set_id = rule_set_id or {
        "GN094": "1532496151",
        "GN003": "135640513",
    }.get(spec_id, "official-rules")
    context = _variant_context(spec_id)
    scene = {
        "gene": context["gene"],
        "mondo_id": context["disease"],
        "inheritance_id": "HP:0000007" if spec_id == "GN094" else "HP:0000006",
        "criterion": None,
    }
    identity = {"spec_id": spec_id, "version": version, "rule_set_id": rule_set_id}
    if status == "no_applicable_spec":
        identity = {"spec_id": None, "version": None, "rule_set_id": None}
    material = {"identity": identity, "scene": scene, "resolution_status": status}
    official_url = None
    if status == "resolved":
        filename = (
            f"{spec_id}_page_fragment.txt"
            if legacy_material
            else f"{spec_id}-{version}.html"
        )
        page = (
            Path(__file__).resolve().parents[1] / "fixtures" / "cspec" / filename
        ).read_text()
        official_url = (
            f"https://cspec.clinicalgenome.org/cspec/ui/svi/doc/{spec_id}"
            f"?version={version}"
        )
        combination, error = build_combination_material(
            spec_id, version, rule_set_id, official_url, page
        )
        assert error is None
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
            attachments=[],
            combination=combination,
        )
        if not legacy_material:
            real = {GN003_PDF_URL: real_decision_tree()} if spec_id == "GN003" else None
            material.update(
                attachment_block(page, rule_set_id, official_url, version, real)
            )
        if spec_id == "GN003":
            texts = {
                "BA1": "Joint Grpmax FAF95 > 0.00056 in gnomAD v4.1",
                "BS1": "Joint Grpmax FAF95 >= 0.000043 and <= 0.00056 in gnomAD v4.1",
                "PM2": "Joint Grpmax FAF95 < 0.00001 in gnomAD v4.1",
            }
            material["frequency_rules"] = {
                criterion: dict(
                    identity,
                    text=text,
                    source_location=f"https://cspec.example/{spec_id}#{criterion}",
                    sha256=hashlib.sha256(text.encode()).hexdigest(),
                )
                for criterion, text in texts.items()
            }
    canonical = json.dumps(
        material, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    digest = hashlib.sha256(canonical.encode()).hexdigest()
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
        "sources": {"official_page": official_url},
        "material_sha256": digest,
    }
    snapshot = {
        "resolution_id": resolution_id,
        "material_sha256": digest,
        "scene": scene,
        "response": response,
        "public_material": material,
    }
    path = tmp_path / f"{resolution_id}.json"
    path.write_text(json.dumps(snapshot))
    return resolution_id


def _run_with_snapshot(tmp_path, monkeypatch, spec_id, legacy_material=False, **kwargs):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    snapshot_id = _snapshot(tmp_path, spec_id, legacy_material=legacy_material)
    if spec_id in {"GN094", "GN003"}:
        kwargs["resolution_id"] = snapshot_id
    return _tool().run(_arguments(spec_id=spec_id, **kwargs))


def test_gn094_single_supporting_benign_does_not_overclassify(tmp_path, monkeypatch):
    evidence = [_ev(code) for code in CRITERIA]
    evidence[CRITERIA.index("BP4")] = _ev("BP4", "met", "Supporting")

    result = _run_with_snapshot(tmp_path, monkeypatch, "GN094", evidence=evidence)

    assert result["data"]["classification_status"] == "needs_review"
    assert result["data"]["classification"] is None
    assert "total_score" not in result["data"]


def test_gn094_two_supporting_benign_rows_hit_official_rule(tmp_path, monkeypatch):
    evidence = [_ev(code) for code in CRITERIA]
    for code in ("BP4", "BP7"):
        evidence[CRITERIA.index(code)] = _ev(code, "met", "Supporting")

    result = _run_with_snapshot(tmp_path, monkeypatch, "GN094", evidence=evidence)

    data = result["data"]
    assert data["classification_status"] == "computed"
    assert data["classification"] == "Likely Benign"
    assert data["combination_matches"][0]["classification"] == "Likely Benign"
    assert data["combination_matches"][0]["source_url"].endswith("GN094?version=1.3")
    assert "total_score" not in data


def test_opposite_combination_results_require_review(tmp_path, monkeypatch):
    evidence = [_ev(code) for code in CRITERIA]
    for code in ("PS1", "PS3", "PS4", "BP4", "BP7"):
        evidence[CRITERIA.index(code)] = _ev(
            code, "met", "Strong" if code == "PS1" else "Supporting"
        )

    result = _run_with_snapshot(tmp_path, monkeypatch, "GN094", evidence=evidence)

    assert result["data"]["classification_status"] == "needs_review"
    assert result["data"]["classification"] is None


def test_pten_standalone_ba1_and_supporting_combination(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))
    observation_id = store_frequency_observation(
        {
            "variant_id": "1-100-A-G",
            "reference_genome": "GRCh38",
            "dataset": "gnomad_r4",
            "dataset_release": "4.1",
            "callset": "joint",
            "faf95": {"popmax": 0.00057},
        }
    )
    ba1_evidence = [_ev(code) for code in CRITERIA]
    ba1_evidence[CRITERIA.index("BA1")] = _ev(
        "BA1", "met", "StandAlone", frequency_observation_ids=[observation_id]
    )
    ba1 = _run_with_snapshot(tmp_path, monkeypatch, "GN003", evidence=ba1_evidence)
    assert ba1["data"]["classification"] == "Benign"

    supporting = [_ev(code) for code in CRITERIA]
    bs1_observation = store_frequency_observation(
        {
            "variant_id": "1-100-A-G",
            "reference_genome": "GRCh38",
            "dataset": "gnomad_r4",
            "dataset_release": "4.1",
            "callset": "joint",
            "faf95": {"popmax": 0.0001},
        }
    )
    supporting[CRITERIA.index("BS1")] = _ev(
        "BS1", "met", "Supporting", frequency_observation_ids=[bs1_observation]
    )
    supporting[CRITERIA.index("BS2")] = _ev("BS2", "met", "Supporting")
    likely = _run_with_snapshot(tmp_path, monkeypatch, "GN003", evidence=supporting)
    assert likely["data"]["classification"] == "Likely Benign"


def test_missing_resolution_receipt_pauses_instead_of_generic_fallback(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))

    result = _tool().run(_arguments(spec_id="GN094", resolution_id="cspec_missing"))

    assert result["data"]["classification_status"] == "needs_review"
    assert result["data"]["classification"] is None


def test_no_applicable_receipt_protects_generic_points(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    snapshot_id = _snapshot(tmp_path, "GENERIC", status="no_applicable_spec")
    evidence = [_ev(code) for code in CRITERIA]
    evidence[CRITERIA.index("PVS1")] = _ev("PVS1", "met", "VeryStrong")
    evidence[CRITERIA.index("PM2")] = _ev("PM2", "met", "Supporting")

    result = _tool().run(
        bind_test_request(_arguments(resolution_id=snapshot_id, evidence=evidence))
    )

    assert result["data"]["classification"] == "Likely Pathogenic"
    assert result["data"]["total_score"] == 9


@pytest.mark.parametrize("field", ["gene", "disease", "inheritance_mode"])
def test_no_applicable_receipt_cannot_be_borrowed_across_scenes(
    tmp_path, monkeypatch, field
):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    snapshot_id = _snapshot(tmp_path, "GENERIC", status="no_applicable_spec")
    context = _variant_context()
    context[field] = {
        "gene": "OTHERGENE",
        "disease": "MONDO:0000002",
        "inheritance_mode": "Autosomal recessive inheritance",
    }[field]
    evidence = [_ev(code) for code in CRITERIA]
    evidence[CRITERIA.index("PVS1")] = _ev("PVS1", "met", "VeryStrong")
    evidence[CRITERIA.index("PM2")] = _ev("PM2", "met", "Supporting")

    result = _tool().run(
        _arguments(
            resolution_id=snapshot_id,
            evidence=evidence,
            variant_context=context,
        )
    )

    assert result["data"]["classification_status"] == "needs_review"
    assert any(
        reason["reason"] == "cspec_scene_binding_mismatch"
        for reason in result["data"]["review_reasons"]
    )


def test_legacy_case3_and_fractional_boundary_are_unchanged():
    evidence = [_ev(code) for code in CRITERIA]
    evidence[CRITERIA.index("PVS1")] = _ev("PVS1", "met", "VeryStrong")
    evidence[CRITERIA.index("PM2")] = _ev("PM2", "met", "Supporting")
    req = _arguments(evidence=evidence)
    assert _tool().run(req)["data"]["classification"] is None
    result = _tool().run(bind_test_request(req))
    assert result["data"]["total_score"] == 9
    assert result["data"]["resolution"]["resolution_status"] == "no_applicable_spec"

    fractional = [_ev(code) for code in CRITERIA]
    fractional[CRITERIA.index("PM2")] = _ev("PM2", "met", "Supporting")
    fractional[CRITERIA.index("PP3")] = _ev("PP3", "met", "Moderate")
    fractional[CRITERIA.index("PP4")] = _ev("PP4", "met", "Moderate", svi_points=2.99)
    bounded = _tool().run(bind_test_request(_arguments(evidence=fractional)))
    assert bounded["data"]["classification"] == "VUS"
    assert bounded["data"]["total_score"] == 5.99


def test_summary_omits_evidence_and_leads_with_outcome(tmp_path, monkeypatch):
    evidence = [_ev(code) for code in CRITERIA]
    for code in ("BP4", "BP7"):
        evidence[CRITERIA.index(code)] = _ev(code, "met", "Supporting")

    result = _run_with_snapshot(
        tmp_path, monkeypatch, "GN094", evidence=evidence, response_mode="summary"
    )

    data = result["data"]
    assert "evidence" not in data
    assert "combination_matches" in data
    assert list(data)[:4] == [
        "classification_status",
        "classification",
        "method",
        "resolution",
    ]


def test_met_frequency_item_requires_matching_observation(tmp_path, monkeypatch):
    evidence = [_ev(code) for code in CRITERIA]
    evidence[CRITERIA.index("PM2")] = _ev("PM2", "met", "Supporting")

    result = _run_with_snapshot(tmp_path, monkeypatch, "GN003", evidence=evidence)

    assert result["data"]["classification_status"] == "needs_review"
    assert any(
        reason["reason"] == "frequency_observation_missing"
        for reason in result["data"]["review_reasons"]
    )


def test_valid_frequency_observation_supports_verified_rule(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))
    observation = {
        "variant_id": "1-100-A-G",
        "reference_genome": "GRCh38",
        "dataset": "gnomad_r4",
        "dataset_release": "4.1",
        "callset": "joint",
        "faf95": {"popmax": 0.0},
    }
    observation_id = store_frequency_observation(observation)
    evidence = [_ev(code) for code in CRITERIA]
    evidence[CRITERIA.index("PM2")] = _ev(
        "PM2", "met", "Supporting", frequency_observation_ids=[observation_id]
    )
    evidence[CRITERIA.index("PS1")] = _ev("PS1", "met", "Strong")
    evidence[CRITERIA.index("PP3")] = _ev("PP3", "met", "Supporting")

    result = _run_with_snapshot(tmp_path, monkeypatch, "GN003", evidence=evidence)

    assert result["data"]["classification"] == "Likely Pathogenic"
    assert (
        result["data"]["frequency_validations"][0]["observation_id"] == observation_id
    )


def test_frequency_observation_wrong_layer_pauses(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))
    observation = {
        "variant_id": "1-100-A-G",
        "reference_genome": "GRCh38",
        "dataset": "gnomad_r4",
        "dataset_release": "4.1",
        "callset": "exome",
        "faf95": {"popmax": 0.0},
    }
    observation_id = store_frequency_observation(observation)
    evidence = [_ev(code) for code in CRITERIA]
    evidence[CRITERIA.index("PM2")] = _ev(
        "PM2", "met", "Supporting", frequency_observation_ids=[observation_id]
    )

    result = _run_with_snapshot(tmp_path, monkeypatch, "GN003", evidence=evidence)

    assert result["data"]["classification_status"] == "needs_review"
    assert any(
        reason["reason"] == "frequency_observation_mismatch"
        for reason in result["data"]["review_reasons"]
    )


def test_self_declared_tavtigian_does_not_replace_official_combination(
    tmp_path, monkeypatch
):
    result = _run_with_snapshot(
        tmp_path, monkeypatch, "GN094", combination_method="tavtigian2020"
    )

    assert result["data"]["classification_status"] == "needs_review"
    assert any(
        reason["reason"] == "unsupported_combination_method"
        for reason in result["data"]["review_reasons"]
    )


def _real_resolver_current(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    fixture_dir = Path(__file__).resolve().parents[1] / "fixtures" / "cspec"
    page = (fixture_dir / "GN094-1.3.html").read_text()
    assertion = (fixture_dir / "GN094-assertion.json").read_text()
    index_url = "https://cspec.genome.network/cspec/api/svis"
    detail_url = (
        "https://cspec.genome.network/cspec/api/SequenceVariantInterpretation/id/GN094"
    )
    page_url = "https://cspec.genome.network/cspec/ui/svi/doc/GN094?version=1.3"
    assertion_url = "https://cspec.example/public/assertion-method"
    record = {
        "@id": detail_url,
        "affiliation": {"label": "RASopathy VCEP"},
        "ruleSets": [
            {
                "@id": "https://cspec.genome.network/cspec/api/RuleSet/id/1532496151",
                "genes": [
                    {
                        "@type": "Gene",
                        "label": "LZTR1",
                        "diseases": [
                            {
                                "label": "MONDO:0021060",
                                "modeOfInheritance": [
                                    {"@label": "Autosomal recessive inheritance"}
                                ],
                            }
                        ],
                    }
                ],
            }
        ],
        "status": "Released",
        "url": page_url.split("?")[0],
        "version": "1.3",
    }
    detail = {
        "@id": detail_url,
        "version": "1.3",
        "cspecStatus": "Released",
        "ruleSets": [
            {
                "@id": "https://cspec.genome.network/cspec/api/RuleSet/id/1532496151",
                "genes": [{"@type": "Gene", "label": "LZTR1"}],
                "criteriaCodes": [
                    {
                        "@id": "https://cspec.example/criterion/PM2",
                        "label": "PM2",
                        "evidenceStrengths": [
                            {"label": "Supporting", "applicability": "Applicable"}
                        ],
                    }
                ],
            }
        ],
        "assertionMethod": {"url": assertion_url},
    }

    class Response:
        def __init__(self, url, payload=None, text=""):
            self.url = url
            self.payload = payload
            self.text = text
            self.headers = {"ETag": '"current"'}

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    files = serve_page_material(page, "1532496151", page_url, "1.3")

    def get(url, **_kwargs):
        if url == index_url:
            return Response(url, {"data": [record]})
        if url == detail_url:
            return Response(url, detail)
        if url in files:
            return files[url]
        return Response(url, text={page_url: page, assertion_url: assertion}[url])

    monkeypatch.setattr("tooluniverse.clingen_tool.requests.get", get)
    resolver = ClinGenTool(
        {"name": "ClinGen_resolve_cspec", "fields": {"operation": "resolve_cspec"}}
    )
    scene = {
        "gene": "LZTR1",
        "mondo_id": "MONDO:0021060",
        "inheritance_id": "AR",
    }
    current = resolver.run(scene)["data"]
    assert current["resolution_status"] == "resolved"

    def no_network(_url, **_kwargs):
        raise AssertionError("historical replay and calculation must be offline")

    monkeypatch.setattr("tooluniverse.clingen_tool.requests.get", no_network)
    return resolver, scene, current


def _calculate_gn094(resolution_id):
    return _tool().run(
        _arguments(
            spec_id="GN094",
            resolution_id=resolution_id,
            evidence=_bp4_bp7_evidence(),
        )
    )["data"]


def test_real_current_and_historical_receipts_remain_distinct_when_interleaved(
    tmp_path, monkeypatch
):
    resolver, scene, current = _real_resolver_current(monkeypatch, tmp_path)
    current_path = tmp_path / f"{current['resolution_id']}.json"
    current_bytes = current_path.read_bytes()

    first_current = _calculate_gn094(current["resolution_id"])
    historical = resolver.run(dict(scene, snapshot_id=current["resolution_id"]))["data"]
    historical_result = _calculate_gn094(historical["resolution_id"])
    second_current = _calculate_gn094(current["resolution_id"])

    assert historical["resolution_id"] != current["resolution_id"]
    assert historical["replayed_from"] == current["resolution_id"]
    assert historical["historical"] is True
    assert historical["current_index_reconfirmed"] is False
    for result in (first_current, second_current):
        assert result["classification"] == "Likely Benign"
        assert result["resolution"]["historical"] is False
        assert result["resolution"]["current_index_reconfirmed"] is True
        assert "replayed_from" not in result["resolution"]
    assert historical_result["classification"] is None and historical_result["degraded"]
    assert historical_result["resolution"]["historical"] is True
    assert historical_result["resolution"]["current_index_reconfirmed"] is False
    assert historical_result["resolution"]["replayed_from"] == current["resolution_id"]
    assert current_path.read_bytes() == current_bytes

    replayed_again = resolver.run(dict(scene, snapshot_id=historical["resolution_id"]))[
        "data"
    ]
    assert replayed_again["resolution_id"] == historical["resolution_id"]
    assert replayed_again["historical"] is True
    assert current_path.read_bytes() == current_bytes


def test_real_empty_current_and_historical_receipts_label_generic_summary(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    index_url = "https://cspec.genome.network/cspec/api/svis"

    class Response:
        url = index_url
        headers = {"ETag": '"current"'}
        text = ""

        def raise_for_status(self):
            return None

        def json(self):
            return {"data": []}

    monkeypatch.setattr(
        "tooluniverse.clingen_tool.requests.get", lambda *_args, **_kwargs: Response()
    )
    resolver = ClinGenTool(
        {"name": "ClinGen_resolve_cspec", "fields": {"operation": "resolve_cspec"}}
    )
    scene = {
        "gene": "TESTGENE",
        "mondo_id": "MONDO:0000001",
        "inheritance_id": "AD",
    }
    current = resolver.run(scene)["data"]
    assert current["resolution_status"] == "no_applicable_spec"
    current_path = tmp_path / f"{current['resolution_id']}.json"
    current_bytes = current_path.read_bytes()

    def no_network(_url, **_kwargs):
        raise AssertionError("empty historical replay must be offline")

    monkeypatch.setattr("tooluniverse.clingen_tool.requests.get", no_network)
    historical = resolver.run(dict(scene, snapshot_id=current["resolution_id"]))["data"]
    evidence = [_ev(code) for code in CRITERIA]
    evidence[CRITERIA.index("PVS1")] = _ev("PVS1", "met", "VeryStrong")
    evidence[CRITERIA.index("PM2")] = _ev("PM2", "met", "Supporting")

    def score(receipt):
        args = _arguments(
            resolution_id=receipt["resolution_id"],
            response_mode="summary",
            evidence=evidence,
        )
        return _tool().run(bind_test_request(args))["data"]

    current_result = score(current)
    historical_result = score(historical)
    assert current_result["classification"] == "Likely Pathogenic"
    assert current_result["total_score"] == 9
    assert historical_result["classification"] is None and historical_result["degraded"]
    assert "total_score" not in historical_result
    for result in (current_result, historical_result):
        assert "evidence" not in result
    assert current_result["resolution"]["historical"] is False
    assert current_result["resolution"]["current_index_reconfirmed"] is True
    assert historical_result["resolution"]["historical"] is True
    assert historical_result["resolution"]["current_index_reconfirmed"] is False
    assert historical_result["resolution"]["replayed_from"] == current["resolution_id"]
    assert current_path.read_bytes() == current_bytes


def test_real_historical_replay_preserves_scene_binding(tmp_path, monkeypatch):
    resolver, scene, current = _real_resolver_current(monkeypatch, tmp_path)
    historical = resolver.run(dict(scene, snapshot_id=current["resolution_id"]))["data"]

    wrong_scene = resolver.run(
        dict(
            scene,
            mondo_id="MONDO:0000002",
            snapshot_id=current["resolution_id"],
        )
    )["data"]
    assert wrong_scene["resolution_status"] == "lookup_failed"

    arguments = _arguments(
        spec_id="GN094",
        resolution_id=historical["resolution_id"],
        evidence=_bp4_bp7_evidence(),
    )
    arguments["variant_context"]["disease"] = "MONDO:0000002"
    result = _tool().run(arguments)["data"]
    assert result["classification_status"] == "needs_review"
    assert any(
        reason["reason"] == "cspec_scene_binding_mismatch"
        for reason in result["review_reasons"]
    )


def _bp4_bp7_evidence(shared_fact=False):
    evidence = [_ev(code) for code in CRITERIA]
    for code in ("BP4", "BP7"):
        evidence_ids = ["shared-benign-fact"] if shared_fact else None
        extra = {"evidence_ids": evidence_ids} if evidence_ids else {}
        evidence[CRITERIA.index(code)] = _ev(code, "met", "Supporting", **extra)
    return evidence


@pytest.mark.parametrize("guard", ["blocking", "duplicate", "gene", "incomplete"])
def test_common_guards_precede_cspec_combination(tmp_path, monkeypatch, guard):
    kwargs = {"evidence": _bp4_bp7_evidence(shared_fact=guard == "duplicate")}
    if guard == "blocking":
        kwargs["blocking_issues"] = ["synthetic unresolved identity"]
    elif guard == "gene":
        kwargs["variant_context"] = {
            "variant": "NM_999999.1:c.1000C>T",
            "gene": "OTHERGENE",
            "disease": "MONDO:0000001",
            "inheritance_mode": "Autosomal dominant inheritance",
        }
    elif guard == "incomplete":
        kwargs["applicable_rules_complete"] = False

    result = _run_with_snapshot(tmp_path, monkeypatch, "GN094", **kwargs)

    assert result["data"]["classification_status"] == "needs_review"
    assert result["data"]["classification"] is None
    assert "combination_matches" not in result["data"]


def test_released_cspec_without_resolution_cannot_self_declare_generic_method(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    result = _tool().run(
        _arguments(
            spec_id="GN094",
            combination_method="tavtigian2020",
            evidence=_bp4_bp7_evidence(),
        )
    )

    assert result["data"]["classification_status"] == "needs_review"
    assert any(
        reason["reason"] == "cspec_resolution_missing"
        for reason in result["data"]["review_reasons"]
    )


@pytest.mark.parametrize("field", ["disease", "inheritance_mode"])
def test_resolution_scene_must_match_variant_context(tmp_path, monkeypatch, field):
    context = {
        "variant": "NM_999999.1:c.1000C>T",
        "gene": "TESTGENE",
        "disease": "MONDO:0000001",
        "inheritance_mode": "Autosomal dominant inheritance",
    }
    context[field] = (
        "MONDO:0000002" if field == "disease" else "Autosomal recessive inheritance"
    )

    result = _run_with_snapshot(
        tmp_path,
        monkeypatch,
        "GN094",
        evidence=_bp4_bp7_evidence(),
        variant_context=context,
    )

    assert result["data"]["classification_status"] == "needs_review"
    assert any(
        reason["reason"] == "cspec_scene_binding_mismatch"
        for reason in result["data"]["review_reasons"]
    )


def test_original_http_html_receipt_executes_in_calculator(tmp_path, monkeypatch):
    result = _run_with_snapshot(
        tmp_path,
        monkeypatch,
        "GN094",
        evidence=_bp4_bp7_evidence(),
    )

    data = result["data"]
    assert data["classification_status"] == "computed"
    assert data["classification"] == "Likely Benign"
    assert len(data["combination_matches"][0]["terms"]) == 1
    assert data["combination_matches"][0]["source_location"].endswith(
        "rules-combinations-panel-1532496151/Rule19"
    )


def test_frequency_observation_must_match_variant_identity(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))
    observation_id = store_frequency_observation(
        {
            "variant_id": "1-999-C-T",
            "reference_genome": "GRCh38",
            "dataset": "gnomad_r4",
            "dataset_release": "4.1",
            "callset": "joint",
            "faf95": {"popmax": 0.0},
        }
    )
    evidence = [_ev(code) for code in CRITERIA]
    evidence[CRITERIA.index("PM2")] = _ev(
        "PM2", "met", "Supporting", frequency_observation_ids=[observation_id]
    )
    evidence[CRITERIA.index("PS1")] = _ev("PS1", "met", "Strong")
    evidence[CRITERIA.index("PP3")] = _ev("PP3", "met", "Supporting")

    result = _run_with_snapshot(tmp_path, monkeypatch, "GN003", evidence=evidence)

    assert result["data"]["classification_status"] == "needs_review"
    assert any(
        reason["reason"] == "frequency_observation_variant_mismatch"
        for reason in result["data"]["review_reasons"]
    )


def test_frequency_observation_same_id_on_other_assembly_is_rejected(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))
    observation_id = store_frequency_observation(
        {
            "variant_id": "1-100-A-G",
            "reference_genome": "GRCh37",
            "dataset": "gnomad_r2_1",
            "dataset_release": "2.1",
            "callset": "joint",
            "faf95": {"popmax": 0.0},
        }
    )
    evidence = [_ev(code) for code in CRITERIA]
    evidence[CRITERIA.index("PM2")] = _ev(
        "PM2", "met", "Supporting", frequency_observation_ids=[observation_id]
    )
    evidence[CRITERIA.index("PS1")] = _ev("PS1", "met", "Strong")
    evidence[CRITERIA.index("PP3")] = _ev("PP3", "met", "Supporting")

    result = _run_with_snapshot(tmp_path, monkeypatch, "GN003", evidence=evidence)

    assert result["data"]["classification_status"] == "needs_review"
    assert any(
        reason["reason"] == "frequency_observation_assembly_mismatch"
        for reason in result["data"]["review_reasons"]
    )


def test_frequency_path_requires_explicit_genomic_identity_contract(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))
    observation_id = store_frequency_observation(
        {
            "variant_id": "1-100-A-G",
            "reference_genome": "GRCh38",
            "dataset": "gnomad_r4",
            "dataset_release": "4.1",
            "callset": "joint",
            "faf95": {"popmax": 0.0},
        }
    )
    context = _variant_context("GN003")
    del context["genomic_id"]
    del context["reference_genome"]
    evidence = [_ev(code) for code in CRITERIA]
    evidence[CRITERIA.index("PM2")] = _ev(
        "PM2", "met", "Supporting", frequency_observation_ids=[observation_id]
    )

    result = _run_with_snapshot(
        tmp_path,
        monkeypatch,
        "GN003",
        evidence=evidence,
        variant_context=context,
    )

    assert result["data"]["classification_status"] == "needs_review"
    assert any(
        reason["reason"] == "frequency_variant_binding_missing"
        for reason in result["data"]["review_reasons"]
    )


def _real_gn019_current(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    fixture_dir = Path(__file__).resolve().parents[1] / "fixtures" / "cspec"
    page = (fixture_dir / "GN019-2.1.html").read_text()
    assertion = (fixture_dir / "GN019-assertion.json").read_text()
    index_url = "https://cspec.genome.network/cspec/api/svis"
    detail_url = (
        "https://cspec.genome.network/cspec/api/SequenceVariantInterpretation/id/GN019"
    )
    page_url = "https://cspec.genome.network/cspec/ui/svi/doc/GN019?version=2.1"
    assertion_url = (
        "https://cspec.genome.network/cspec/SequenceVariantInterpretation/id/635003679"
    )
    record = {
        "@id": detail_url,
        "affiliation": {"label": "Glaucoma VCEP"},
        "ruleSets": [
            {
                "@id": "https://cspec.genome.network/cspec/api/RuleSet/id/635003681",
                "genes": [
                    {
                        "@type": "Gene",
                        "label": "MYOC",
                        "diseases": [
                            {
                                "label": "MONDO:0005338",
                                "modeOfInheritance": [
                                    {"@label": "Autosomal dominant inheritance"}
                                ],
                            }
                        ],
                    }
                ],
            }
        ],
        "status": "Released",
        "url": page_url.split("?")[0],
        "version": "2.1",
    }
    detail = {
        "@id": detail_url,
        "version": "2.1",
        "cspecStatus": "Released",
        "ruleSets": [
            {
                "@id": "https://cspec.genome.network/cspec/api/RuleSet/id/635003681",
                "genes": [{"@type": "Gene", "label": "MYOC"}],
                "criteriaCodes": [
                    {
                        "@id": "https://cspec.example/criterion/PM2",
                        "label": "PM2",
                        "evidenceStrengths": [
                            {"label": "Supporting", "applicability": "Applicable"}
                        ],
                    }
                ],
            }
        ],
        "assertionMethod": {"url": assertion_url},
    }

    class Response:
        def __init__(self, url, payload=None, text=""):
            self.url = url
            self.payload = payload
            self.text = text
            self.headers = {"ETag": '"current"'}

        def raise_for_status(self):
            return None

        def json(self):
            return self.payload

    files = serve_page_material(page, "635003681", page_url, "2.1")

    def get(url, **_kwargs):
        if url == index_url:
            return Response(url, {"data": [record]})
        if url == detail_url:
            return Response(url, detail)
        if url in files:
            return files[url]
        return Response(url, text={page_url: page, assertion_url: assertion}[url])

    monkeypatch.setattr("tooluniverse.clingen_tool.requests.get", get)
    resolver = ClinGenTool(
        {"name": "ClinGen_resolve_cspec", "fields": {"operation": "resolve_cspec"}}
    )
    scene = {
        "gene": "MYOC",
        "mondo_id": "MONDO:0005338",
        "inheritance_id": "AD",
    }
    current = resolver.run(scene)["data"]
    assert current["resolution_status"] == "resolved"
    assert current["combination_method"] == "gn019_point_v1"

    def no_network(_url, **_kwargs):
        raise AssertionError("GN019 replay and calculation must be offline")

    monkeypatch.setattr("tooluniverse.clingen_tool.requests.get", no_network)
    return resolver, scene, current


def _gn019_evidence(*met):
    evidence = [_ev(code) for code in CRITERIA]
    for criterion, strength in met:
        evidence[CRITERIA.index(criterion)] = _ev(criterion, "met", strength)
    return evidence


def _calculate_gn019(current, evidence, **kwargs):
    return _tool().run(
        _arguments(
            spec_id="GN019",
            resolution_id=current["resolution_id"],
            evidence=evidence,
            **kwargs,
        )
    )["data"]


@pytest.mark.parametrize(
    "met,expected_classification,expected_score",
    [
        (("BP7:Supporting",), "VUS", -1),
        (("BS3:Moderate",), "Likely Benign", -2),
        (("PM4:Moderate",), "VUS", 2),
        (("PS3:Strong", "PM4:Supporting"), "VUS", 5),
        (("PS1:Strong", "PM4:Moderate"), "Likely Pathogenic", 6),
        (("PS3:Strong", "PP1:Strong", "PM4:Supporting"), "Likely Pathogenic", 9),
        (("PS3:Strong", "PP1:Strong", "PM4:Moderate"), "Pathogenic", 10),
        (
            ("PS1:Strong", "PM4:Moderate", "PS3:Moderate", "PS2:Strong"),
            "Pathogenic",
            12,
        ),
        (("BP4:Strong", "BP7:Supporting"), "Likely Benign", -5),
        (("BP4:Strong", "BS3:Moderate", "BP7:Supporting"), "Benign", -7),
    ],
)
def test_gn019_official_points_and_classification_boundaries(
    tmp_path, monkeypatch, met, expected_classification, expected_score
):
    _, _, current = _real_gn019_current(monkeypatch, tmp_path)
    evidence = _gn019_evidence(
        *((item.split(":")[0], item.split(":")[1]) for item in met)
    )
    if any(item.startswith("PP1:") for item in met):
        for criterion in ("BA1", "BS1"):
            evidence[CRITERIA.index(criterion)] = _ev(criterion, "not_met")
    data = _calculate_gn019(current, evidence)

    assert data["classification_status"] == "computed"
    assert data["classification"] == expected_classification
    assert data["total_score"] == expected_score
    assert data["method"]["name"] == "gn019_point_v1"
    assert data["method"]["point_ranges"]["Pathogenic"]["minimum"] == 10
    assert data["method"]["point_ranges"]["Benign"]["maximum"] == -7


@pytest.mark.parametrize(
    "criterion,strength",
    [
        ("PS3", "VeryStrong"),
        ("PS4", "VeryStrong"),
        ("PM4", "Strong"),
        ("PVS1", "VeryStrong"),
    ],
)
def test_gn019_hidden_strength_point_values_are_not_scored(
    tmp_path, monkeypatch, criterion, strength
):
    _, _, current = _real_gn019_current(monkeypatch, tmp_path)

    data = _calculate_gn019(current, _gn019_evidence((criterion, strength)))

    assert data["classification_status"] == "needs_review"
    assert data["classification"] is None
    assert any(
        reason["reason"] == "unsupported_criterion_strength"
        for reason in data["review_reasons"]
    )


@pytest.mark.parametrize(
    "met,reason",
    [
        (("PS1:Strong", "PP3:Strong"), "pp3_ps1_cap_exceeded"),
        (("PM5:Strong", "PP3:Strong"), "pp3_pm5_cap_exceeded"),
        (("PM5:Supporting",), "pm5_pp3_prerequisite_not_met"),
        (("PS4:Strong",), "ps4_pm2_prerequisite_not_met"),
        (("PS2:Supporting", "PM6:Supporting"), "ps2_pm6_combined"),
    ],
)
def test_gn019_official_constraints_pause_instead_of_inventing_rules(
    tmp_path, monkeypatch, met, reason
):
    _, _, current = _real_gn019_current(monkeypatch, tmp_path)
    evidence = _gn019_evidence(
        *((item.split(":")[0], item.split(":")[1]) for item in met)
    )

    data = _calculate_gn019(current, evidence)

    assert data["classification_status"] == "needs_review"
    assert data["classification"] is None
    assert any(item["reason"] == reason for item in data["review_reasons"]), data


@pytest.mark.parametrize(
    "criterion,status",
    [
        ("BA1", "not_assessed"),
        ("BS1", "not_assessed"),
        ("BS1", "needs_review"),
        ("BA1", "not_applicable"),
    ],
)
def test_gn019_pp1_requires_assessed_frequency_exclusions(
    tmp_path, monkeypatch, criterion, status
):
    """An unresolved BA1 or BS1 blocks otherwise scorable PP1 evidence."""
    _, _, current = _real_gn019_current(monkeypatch, tmp_path)
    evidence = _gn019_evidence(
        ("PS3", "Strong"), ("PP1", "Strong"), ("PM4", "Moderate")
    )
    for frequency_criterion in ("BA1", "BS1"):
        evidence[CRITERIA.index(frequency_criterion)] = _ev(
            frequency_criterion,
            status if frequency_criterion == criterion else "not_met",
        )

    data = _calculate_gn019(current, evidence)

    assert data["classification_status"] == "needs_review"
    assert data["classification"] is None
    reason = next(
        item
        for item in data["review_reasons"]
        if item["reason"] == "pp1_frequency_exclusion_unresolved"
    )
    assert reason["detail"]["unresolved_statuses"] == {criterion: status}
    assert reason["source_location"].endswith("#ruleSet-635003681-PP1")


def test_gn019_ba1_or_unverified_frequency_pauses(tmp_path, monkeypatch):
    _, _, current = _real_gn019_current(monkeypatch, tmp_path)

    data = _calculate_gn019(current, _gn019_evidence(("BA1", "StandAlone")))

    assert data["classification_status"] == "needs_review"
    assert data["classification"] is None


@pytest.mark.parametrize(
    "met,reason,source_criterion",
    [
        (("PS3:Strong", "BS3:Moderate"), "ps3_bs3_validation_conflict", "BS3"),
        (("PP3:Strong", "BP4:Strong"), "pp3_bp4_predictor_conflict", "PP3"),
    ],
)
def test_gn019_unresolved_functional_or_predictor_conflict_pauses(
    tmp_path, monkeypatch, met, reason, source_criterion
):
    _, _, current = _real_gn019_current(monkeypatch, tmp_path)
    evidence = _gn019_evidence(
        *((item.split(":")[0], item.split(":")[1]) for item in met)
    )

    data = _calculate_gn019(current, evidence)

    assert data["classification_status"] == "needs_review"
    matched = next(item for item in data["review_reasons"] if item["reason"] == reason)
    assert matched["source_location"].endswith(f"ruleSet-635003681-{source_criterion}")


def test_gn019_generic_svi_points_cannot_override_official_values(
    tmp_path, monkeypatch
):
    _, _, current = _real_gn019_current(monkeypatch, tmp_path)
    evidence = _gn019_evidence(("PP1", "Strong"))
    evidence[CRITERIA.index("PP1")]["svi_points"] = 8

    data = _calculate_gn019(current, evidence)

    assert data["classification_status"] == "needs_review"
    assert any(
        item["reason"] == "svi_points_not_supported" for item in data["review_reasons"]
    )


def test_gn019_duplicate_facts_wrong_scene_and_method_pause(tmp_path, monkeypatch):
    _, _, current = _real_gn019_current(monkeypatch, tmp_path)
    evidence = _gn019_evidence(("PS1", "Strong"), ("PM4", "Moderate"))
    for criterion in ("PS1", "PM4"):
        evidence[CRITERIA.index(criterion)]["evidence_ids"] = ["shared-fact"]

    duplicate = _calculate_gn019(current, evidence)
    assert duplicate["classification_status"] == "needs_review"

    wrong_scene = _calculate_gn019(
        current,
        _gn019_evidence(("PS1", "Strong"), ("PM4", "Moderate")),
        variant_context=dict(_variant_context("GN019"), gene="LZTR1"),
    )
    assert wrong_scene["classification_status"] == "needs_review"

    wrong_method = _calculate_gn019(
        current,
        _gn019_evidence(("PS1", "Strong"), ("PM4", "Moderate")),
        combination_method="tavtigian2020",
    )
    assert wrong_method["classification_status"] == "needs_review"
    assert any(
        item["reason"] == "unsupported_combination_method"
        for item in wrong_method["review_reasons"]
    )


def test_gn019_historical_replay_preserves_method_and_labels(tmp_path, monkeypatch):
    resolver, scene, current = _real_gn019_current(monkeypatch, tmp_path)
    historical = resolver.run(dict(scene, snapshot_id=current["resolution_id"]))["data"]
    evidence = _gn019_evidence(("PS1", "Strong"), ("PM4", "Moderate"))

    data = _calculate_gn019(historical, evidence)

    assert data["classification"] is None and data["degraded"]
    assert "total_score" not in data
    assert data["resolution"]["combination_method"] == "gn019_point_v1"
    assert data["resolution"]["historical"] is True
    assert data["resolution"]["current_index_reconfirmed"] is False
    assert data["resolution"]["replayed_from"] == current["resolution_id"]


@pytest.mark.parametrize("response_mode", ["full", "summary"])
def test_gn019_historical_frequency_review_preserves_verified_resolution(
    tmp_path, monkeypatch, response_mode
):
    """A frequency review result still identifies the verified historical receipt."""
    resolver, scene, current = _real_gn019_current(monkeypatch, tmp_path)
    historical = resolver.run(dict(scene, snapshot_id=current["resolution_id"]))["data"]

    data = _calculate_gn019(
        historical,
        _gn019_evidence(("BA1", "StandAlone")),
        response_mode=response_mode,
    )

    assert data["classification_status"] == "needs_review"
    assert data["classification"] is None
    assert data["review_reasons"][0]["reason"] == "historical_snapshot"
    assert data["resolution"]["combination_method"] == "gn019_point_v1"
    assert data["resolution"]["resolution_id"] == historical["resolution_id"]
    assert data["resolution"]["historical"] is True
    assert data["resolution"]["current_index_reconfirmed"] is False
    assert data["resolution"]["replayed_from"] == current["resolution_id"]


# --------------------------------------------------------------------------- #
# Referenced rule material must be verified before a snapshot executes.
# --------------------------------------------------------------------------- #
def _strip_attachment_verification(material):
    for key in ("attachment_material", "attachments"):
        material.pop(key, None)


def _review_reason(result):
    reasons = result["data"]["review_reasons"]
    assert len(reasons) == 1, reasons
    return reasons[0]


def test_legacy_snapshot_whose_page_references_a_document_pauses_for_re_resolution(
    tmp_path, monkeypatch
):
    # A snapshot frozen before attachments were verified carries the page but
    # not the decision tree that page references. Executing it would silently
    # classify without that material, so it pauses and names what is missing.
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    current = _snapshot(tmp_path, "GN003")
    legacy = rewrite_snapshot(tmp_path, current, _strip_attachment_verification)

    result = _tool().run(
        _arguments(spec_id="GN003", resolution_id=legacy, evidence=_bp4_bp7_evidence())
    )

    reason = _review_reason(result)
    assert reason["reason"] == "attachments_unverified"
    assert reason["detail"]["snapshot"] == "predates attachment verification"
    assert reason["detail"]["referenced_documents"] == ["PVS1_DecisionTree"]
    assert reason["detail"]["page_version"] == "3.2"
    assert "re-resolve" in reason["detail"]["action"]
    assert reason["source_url"].endswith("GN003?version=3.2")
    assert "total_score" not in result["data"]
    assert result["data"]["resolution"]["resolution_id"] == legacy


def test_legacy_snapshot_from_a_text_rendering_cannot_prove_its_material(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    legacy = _snapshot(tmp_path, "GN003", legacy_material=True)

    result = _tool().run(
        _arguments(spec_id="GN003", resolution_id=legacy, evidence=_bp4_bp7_evidence())
    )

    reason = _review_reason(result)
    assert reason["reason"] == "attachments_unverified"
    assert reason["detail"]["referenced_documents"] is None
    assert "no markup" in reason["detail"]["discovery"]


def test_legacy_snapshot_whose_page_references_no_document_still_executes(
    tmp_path, monkeypatch
):
    # GN019's page links one image and no document, so an older snapshot of it
    # provably skipped nothing and keeps executing.
    _resolver, _scene, current = _real_gn019_current(monkeypatch, tmp_path)
    legacy = rewrite_snapshot(
        tmp_path, current["resolution_id"], _strip_attachment_verification
    )

    data = _calculate_gn019(
        {"resolution_id": legacy}, _gn019_evidence(("BP7", "Supporting"))
    )

    assert data["classification_status"] == "computed"
    assert data["classification"] == "VUS"
    assert data["total_score"] == -1


def test_snapshot_with_an_unverified_required_document_pauses(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    current = _snapshot(tmp_path, "GN003")

    def unverify(material):
        material["attachments"][0]["status"] = "linked_not_fetched"

    broken = rewrite_snapshot(tmp_path, current, unverify)
    result = _tool().run(
        _arguments(spec_id="GN003", resolution_id=broken, evidence=_bp4_bp7_evidence())
    )

    reason = _review_reason(result)
    assert reason["reason"] == "rule_material_unverified"
    assert "PVS1_DecisionTree" in reason["detail"]


def test_verified_attachments_leave_the_official_combination_unchanged(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))
    observation = store_frequency_observation(
        {
            "variant_id": "1-100-A-G",
            "reference_genome": "GRCh38",
            "dataset": "gnomad_r4",
            "dataset_release": "4.1",
            "callset": "joint",
            "faf95": {"popmax": 0.00057},
        }
    )
    evidence = [_ev(code) for code in CRITERIA]
    evidence[CRITERIA.index("BA1")] = _ev(
        "BA1", "met", "StandAlone", frequency_observation_ids=[observation]
    )
    snapshot = json.loads(
        (tmp_path / f"{_snapshot(tmp_path, 'GN003')}.json").read_text()
    )
    document = snapshot["public_material"]["attachments"][0]

    result = _tool().run(
        _arguments(
            spec_id="GN003", resolution_id=snapshot["resolution_id"], evidence=evidence
        )
    )

    assert result["data"]["classification_status"] == "computed"
    assert result["data"]["classification"] == "Benign"
    assert document["sha256"] == (
        "534f526de8d90be2dc1fbe3317f11c4c214387b42c51bcdb2a79f825ab052a21"
    )
    assert "attachments" not in result["data"]


# --------------------------------------------------------------------------- #
# P0 (2026-12-01): cross-criterion rules are executed from versioned rule
# material, by grammar, with no branch keyed on a specification or gene name.
# --------------------------------------------------------------------------- #
GN003_PAGE = "https://cspec.clinicalgenome.org/cspec/ui/svi/doc/GN003?version=3.2"
GN094_PAGE = "https://cspec.clinicalgenome.org/cspec/ui/svi/doc/GN094?version=1.3"


def _met_evidence(*pairs):
    evidence = [_ev(code) for code in CRITERIA]
    for code, strength in pairs:
        evidence[CRITERIA.index(code)] = _ev(code, "met", strength)
    return evidence


def _bs1_evidence(tmp_path, *others):
    """BS1 at Supporting backed by a verified observation, plus `others`."""
    observation = store_frequency_observation(
        {
            "variant_id": "1-100-A-G",
            "reference_genome": "GRCh38",
            "dataset": "gnomad_r4",
            "dataset_release": "4.1",
            "callset": "joint",
            "faf95": {"popmax": 0.0001},
        }
    )
    evidence = _met_evidence(*others)
    evidence[CRITERIA.index("BS1")] = _ev(
        "BS1", "met", "Supporting", frequency_observation_ids=[observation]
    )
    return evidence


def _reasons(result):
    return [reason["reason"] for reason in result["data"]["review_reasons"]]


def test_mutual_exclusion_is_executed_from_versioned_rule_material(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    result = _run_with_snapshot(
        tmp_path,
        monkeypatch,
        "GN003",
        evidence=_met_evidence(("PS4", "Supporting"), ("PP4", "Supporting")),
    )

    data = result["data"]
    assert data["classification_status"] == "needs_review"
    reason = data["review_reasons"][0]
    assert reason["reason"] == "mutually_exclusive_criteria"
    assert (reason["detail"]["criterion"], reason["detail"]["other"]) == ("PS4", "PP4")
    assert reason["detail"]["rule_type"] == "mutual_exclusion"
    assert (
        reason["detail"]["official_text"]
        == "However, this criterion may not be applied in combination with PP4."
    )
    assert reason["source_location"] == f"{GN003_PAGE}#ruleSet-135640513-PS4"
    assert reason["source_url"] == GN003_PAGE
    assert "total_score" not in data


def test_conditional_exclusion_pauses_only_when_its_condition_is_met(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))

    alone = _run_with_snapshot(
        tmp_path, monkeypatch, "GN003", evidence=_met_evidence(("PS4", "Supporting"))
    )
    with_bs1 = _run_with_snapshot(
        tmp_path,
        monkeypatch,
        "GN003",
        evidence=_bs1_evidence(tmp_path, ("PS4", "Supporting")),
    )

    assert "mutually_exclusive_criteria" not in _reasons(alone)
    assert _reasons(with_bs1) == ["mutually_exclusive_criteria"]
    detail = with_bs1["data"]["review_reasons"][0]["detail"]
    assert (detail["criterion"], detail["other"]) == ("PS4", "BS1")
    assert detail["official_text"] == (
        "PTEN EP Specifications: This criterion may not be applied if BS1 applies."
    )


def test_strength_override_is_applied_and_traced_to_its_sentence(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))

    result = _run_with_snapshot(
        tmp_path,
        monkeypatch,
        "GN003",
        evidence=_bs1_evidence(tmp_path, ("BS2", "Strong")),
    )

    data = result["data"]
    assert data["classification_status"] == "computed", data
    # BS2 at Strong with BS1 at Supporting satisfies no official row; at the
    # Supporting level the page prescribes, the two-Supporting benign row does.
    assert data["classification"] == "Likely Benign"
    assert data["strength_overrides"] == [
        {
            "criterion": "BS2",
            "applied_strength": "Supporting",
            "when": {"criterion": "BS1", "status": "met"},
            "official_text": data["strength_overrides"][0]["official_text"],
            "source_location": f"{GN003_PAGE}#ruleSet-135640513-BS2",
            "source_url": GN003_PAGE,
        }
    ]
    assert data["strength_overrides"][0]["official_text"].startswith(
        "If BS1 is also applied, this criteria will be applied at the "
        "supporting evidence level"
    )
    assert "total_score" not in data


def test_override_does_not_apply_when_its_condition_is_not_met(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    result = _run_with_snapshot(
        tmp_path, monkeypatch, "GN003", evidence=_met_evidence(("BS2", "Strong"))
    )

    assert result["data"].get("strength_overrides", []) == []


def test_gn094_conditional_exclusion_comes_from_its_own_material(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))

    strong = _run_with_snapshot(
        tmp_path,
        monkeypatch,
        "GN094",
        evidence=_met_evidence(("PM5", "Strong"), ("PM1", "Moderate")),
    )
    moderate = _run_with_snapshot(
        tmp_path,
        monkeypatch,
        "GN094",
        evidence=_met_evidence(("PM5", "Moderate"), ("PM1", "Moderate")),
    )

    assert _reasons(strong) == ["mutually_exclusive_criteria"]
    detail = strong["data"]["review_reasons"][0]["detail"]
    assert (detail["criterion"], detail["other"], detail["other_strength"]) == (
        "PM1",
        "PM5",
        "Strong",
    )
    assert detail["official_text"].endswith(
        "PM1 may not be applied if PM5_Strong is applied to avoid overweighting."
    )
    assert strong["data"]["review_reasons"][0]["source_location"].endswith(
        "#ruleSet-1532496151-PM5"
    )
    # PM5 at Moderate is not the condition the sentence names.
    assert "mutually_exclusive_criteria" not in _reasons(moderate)


def test_unparsed_constraint_pauses_when_the_regulated_criterion_is_met(
    tmp_path, monkeypatch
):
    # "only PS4 OR PM3 can be applied to a single case" has no supported
    # grammar. It is not guessed: with both met the classification pauses and
    # quotes the sentence; with PM3 not met it cannot change the outcome.
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    both = _run_with_snapshot(
        tmp_path,
        monkeypatch,
        "GN094",
        evidence=_met_evidence(("PS4", "Supporting"), ("PM3", "Moderate")),
    )
    one = _run_with_snapshot(
        tmp_path, monkeypatch, "GN094", evidence=_met_evidence(("PS4", "Supporting"))
    )

    assert _reasons(both) == ["criterion_rule_unresolved"]
    detail = both["data"]["review_reasons"][0]["detail"]
    assert detail["criterion"] == "PS4"
    assert detail["regulates"] == ["PM3"]
    assert "only PS4 OR PM3 can be applied to a single case" in detail["official_text"]
    assert both["data"]["review_reasons"][0]["source_location"].endswith(
        "#ruleSet-1532496151-PS4"
    )
    assert "criterion_rule_unresolved" not in _reasons(one)


def test_unparsed_double_counting_condition_pauses_for_gn003(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    result = _run_with_snapshot(
        tmp_path,
        monkeypatch,
        "GN003",
        evidence=_met_evidence(("PM6", "Strong"), ("PS4", "Supporting")),
    )

    assert _reasons(result) == ["criterion_rule_unresolved"]
    assert (
        "will not be counted towards PS4"
        in (result["data"]["review_reasons"][0]["detail"]["official_text"])
    )


def test_one_specifications_rules_never_apply_under_another(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    result = _run_with_snapshot(
        tmp_path,
        monkeypatch,
        "GN094",
        evidence=_met_evidence(("PS4", "Supporting"), ("PP4", "Supporting")),
    )

    # GN094's page carries no PS4/PP4 exclusion; GN003's never leaks in.
    assert "mutually_exclusive_criteria" not in _reasons(result)


def test_the_same_grammar_under_another_identity_is_handled_identically(
    tmp_path, monkeypatch
):
    # The real GN003 bytes relabelled as GN777 / 9.9 / rule set 777000: the
    # executor must treat them exactly as it treats GN003, because nothing in
    # it knows a specification's name.
    page = (
        (Path(__file__).resolve().parents[1] / "fixtures" / "cspec" / "GN003-3.2.html")
        .read_text()
        .replace("GN003", "GN777")
        .replace("135640513", "777000")
        .replace('<span class="value">3.2</span>', '<span class="value">9.9</span>')
    )
    page_url = "https://cspec.clinicalgenome.org/cspec/ui/svi/doc/GN777?version=9.9"
    combination, error = build_combination_material(
        "GN777", "9.9", "777000", page_url, page
    )
    assert error is None
    context = _variant_context("GN777")
    scene = {
        "gene": context["gene"],
        "mondo_id": context["disease"],
        "inheritance_id": "HP:0000006",
        "criterion": None,
    }
    identity = {"spec_id": "GN777", "version": "9.9", "rule_set_id": "777000"}
    material = {
        "identity": identity,
        "scene": scene,
        "resolution_status": "resolved",
        "official_page": {
            "url": page_url,
            "text": page,
            "sha256": hashlib.sha256(page.encode()).hexdigest(),
        },
        "assertion_method": {"url": "https://cspec.example/assertion", "text": "x"},
        "combination": combination,
    }
    material.update(
        attachment_block(
            page, "777000", page_url, "9.9", {GN003_PDF_URL: real_decision_tree()}
        )
    )
    canonical = json.dumps(
        material, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    resolution_id = f"cspec_{digest}"
    (tmp_path / f"{resolution_id}.json").write_text(
        json.dumps(
            {
                "resolution_id": resolution_id,
                "material_sha256": digest,
                "scene": scene,
                "response": {
                    **identity,
                    "resolution_status": "resolved",
                    "resolution_id": resolution_id,
                    "combination_method": "cspec_combination_v1",
                    "historical": False,
                    "current_index_reconfirmed": True,
                    "scene": scene,
                    "sources": {"official_page": page_url},
                    "material_sha256": digest,
                },
                "public_material": material,
            }
        )
    )
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    arguments = _arguments(
        spec_id="GN777",
        resolution_id=resolution_id,
        variant_context=context,
        evidence=_met_evidence(("PS4", "Supporting"), ("PP4", "Supporting")),
    )
    arguments["rule_context"]["specification"]["version"] = "9.9"
    excluded = _tool().run(arguments)

    reason = excluded["data"]["review_reasons"][0]
    assert reason["reason"] == "mutually_exclusive_criteria"
    assert reason["source_location"] == f"{page_url}#ruleSet-777000-PS4"
    assert (
        "may not be applied in combination with PP4"
        in reason["detail"]["official_text"]
    )


def test_legacy_text_snapshot_never_executes_without_its_material_checks(
    tmp_path, monkeypatch
):
    # A snapshot frozen from a text rendering predates both the attachment
    # and the rule checks the current runtime performs. It pauses and asks
    # for a re-resolution instead of executing without either.
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    result = _run_with_snapshot(
        tmp_path,
        monkeypatch,
        "GN003",
        legacy_material=True,
        evidence=_met_evidence(("PS4", "Supporting"), ("PP4", "Supporting")),
    )

    assert _reasons(result) == ["attachments_unverified"]
    assert "total_score" not in result["data"]


def test_rule_guard_on_a_page_without_criterion_text():
    # The executor's own guard, reached on its own: a page that has the
    # combination table but not the criterion text cannot show that no
    # cross-criterion rule applies, so two met criteria are not executed.
    from tooluniverse.cspec_combination import execute_combination_rules

    page = (
        Path(__file__).resolve().parents[1]
        / "fixtures"
        / "cspec"
        / "GN003_page_fragment.txt"
    ).read_text()
    combination, error = build_combination_material(
        "GN003", "3.2", "135640513", GN003_PAGE, page
    )
    assert error is None
    snapshot = {
        "response": {
            "spec_id": "GN003",
            "version": "3.2",
            "rule_set_id": "135640513",
            "sources": {"official_page": GN003_PAGE},
        },
        "public_material": {
            "official_page": {"url": GN003_PAGE, "text": page},
            "combination": combination,
        },
    }

    def run(pairs):
        records = {record["criterion"]: record for record in _met_evidence(*pairs)}
        return execute_combination_rules(records, snapshot)

    both = run((("PS4", "Supporting"), ("PP4", "Supporting")))
    one = run((("PS4", "Supporting"),))

    assert both["review_reasons"][0]["reason"] == "criterion_rules_unverified"
    assert both["review_reasons"][0]["detail"]["met_criteria"] == ["PP4", "PS4"]
    assert "re-resolve" in both["review_reasons"][0]["detail"]["action"]
    assert both["review_reasons"][0]["source_url"] == GN003_PAGE
    assert one["review_reasons"][0]["reason"] != "criterion_rules_unverified"


def test_legacy_html_snapshot_keeps_verifying_the_rules(tmp_path, monkeypatch):
    # A snapshot frozen before rule material was stored still carries the
    # page; the rules are read again from it, so a previously active rule
    # is not silently skipped.
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    current = _snapshot(tmp_path, "GN003")

    def drop_rules(material):
        del material["combination"]["criterion_rules"]

    legacy = rewrite_snapshot(tmp_path, current, drop_rules)
    result = _tool().run(
        _arguments(
            spec_id="GN003",
            resolution_id=legacy,
            evidence=_met_evidence(("PS4", "Supporting"), ("PP4", "Supporting")),
        )
    )

    assert _reasons(result) == ["mutually_exclusive_criteria"]
    assert result["data"]["review_reasons"][0]["source_location"].endswith(
        "#ruleSet-135640513-PS4"
    )


def test_rule_material_that_disagrees_with_its_page_pauses(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    current = _snapshot(tmp_path, "GN003")

    def tamper(material):
        material["combination"]["criterion_rules"]["rules"] = []

    damaged = rewrite_snapshot(tmp_path, current, tamper)
    result = _tool().run(
        _arguments(
            spec_id="GN003",
            resolution_id=damaged,
            evidence=_met_evidence(("PS4", "Supporting"), ("PP4", "Supporting")),
        )
    )

    assert _reasons(result) == ["criterion_rules_mismatch"]


def test_summary_output_keeps_rule_pauses_and_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))
    paused = _run_with_snapshot(
        tmp_path,
        monkeypatch,
        "GN003",
        response_mode="summary",
        evidence=_met_evidence(("PS4", "Supporting"), ("PP4", "Supporting")),
    )
    overridden = _run_with_snapshot(
        tmp_path,
        monkeypatch,
        "GN003",
        response_mode="summary",
        evidence=_bs1_evidence(tmp_path, ("BS2", "Strong")),
    )

    assert paused["data"]["review_reasons"][0]["source_location"].endswith(
        "#ruleSet-135640513-PS4"
    )
    assert "evidence" not in paused["data"]
    assert overridden["data"]["strength_overrides"][0]["source_location"].endswith(
        "#ruleSet-135640513-BS2"
    )


# --------------------------------------------------------------------------- #
# Scene binding (2026-12-07): a field that is not an exact identifier is a
# request error that names the resolver fields to copy; a different exact
# identifier is still the cspec_scene_binding_mismatch review pause.
# --------------------------------------------------------------------------- #
_COMPOSITE_DISEASE = "Hypogonadotropic hypogonadism 15 (MONDO:0013946; OMIM:614880)"
_GN094_SCENE = {
    "gene": "LZTR1",
    "mondo_id": "MONDO:0021060",
    "inheritance_id": "HP:0000007",
}


def _bound_arguments(resolution_id, **context_changes):
    changes = dict(_variant_context("GN094"))
    changes.update(context_changes)
    return _arguments(
        spec_id="GN094",
        resolution_id=resolution_id,
        evidence=_bp4_bp7_evidence(),
        variant_context=changes,
    )


def _rescene(
    tmp_path, monkeypatch, spec_id, status, response_changes=None, **scene_changes
):
    """Write a snapshot whose scene is `scene_changes` over the default one.

    A real receipt carries the resolver's own normalization of what it was
    called with (cspec_runtime._request_scene), so the same normalizers write
    the scene here: a disease name is frozen upper-cased, not as typed.
    `response_changes` adds receipt fields the base fixture leaves out.
    """
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    resolution_id = _snapshot(tmp_path, spec_id, status=status)
    snapshot = json.loads((tmp_path / f"{resolution_id}.json").read_text())
    normalizers = {"mondo_id": _mondo, "inheritance_id": _inheritance}
    scene = dict(
        snapshot["scene"],
        **{
            key: normalizers[key](value) if key in normalizers else value
            for key, value in scene_changes.items()
        },
    )
    material = snapshot["public_material"]
    material["scene"] = scene
    digest = hashlib.sha256(
        json.dumps(
            material, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()
    rescened = f"cspec_{digest}"
    snapshot.update(
        public_material=material,
        material_sha256=digest,
        resolution_id=rescened,
        scene=scene,
    )
    snapshot["response"].update(
        scene=scene,
        resolution_id=rescened,
        material_sha256=digest,
        **(response_changes or {}),
    )
    (tmp_path / f"{rescened}.json").write_text(json.dumps(snapshot))
    return rescened


def test_composite_disease_string_is_a_request_error_naming_the_scene_fields(
    tmp_path, monkeypatch
):
    resolution_id = _rescene(tmp_path, monkeypatch, "GN094", "resolved")

    result = _tool().run(_bound_arguments(resolution_id, disease=_COMPOSITE_DISEASE))

    # Not a classification pause: the request itself cannot be compared.
    assert result["status"] == "error"
    message = result["error"]
    assert message.startswith(
        "ACMG_calculate_classification: variant_context.disease = "
    )
    assert _COMPOSITE_DISEASE in message
    assert "not the exact MONDO identifier of the verified resolution scene" in message
    assert "none is extracted from surrounding text" in message
    # The three resolver fields to copy, with this receipt's own values.
    for line in (
        "variant_context.gene = data.scene.gene ('LZTR1')",
        "variant_context.disease = data.scene.mondo_id ('MONDO:0021060')",
        "variant_context.inheritance_mode = data.scene.inheritance_id ('HP:0000007')",
    ):
        assert line in message, line
    assert "Accepted exact forms for mondo_id" in message
    assert "MONDO_0021060" in message and "0021060" in message
    assert "re-run ClinGen_resolve_cspec with the intended identifiers" in message


def test_a_format_error_also_names_the_receipt_and_method_fields_to_copy(
    tmp_path, monkeypatch
):
    """A caller who copied a display string copied the rest wrong too."""
    resolution_id = _rescene(
        tmp_path,
        monkeypatch,
        "GN094",
        "resolved",
        response_changes={"combination_method": "cspec_combination_v1"},
    )

    message = _tool().run(_bound_arguments(resolution_id, disease="HH15"))["error"]

    for line in (
        f"rule_context.resolution_id = data.resolution_id ('{resolution_id}')",
        (
            "rule_context.combination_method = data.combination_method "
            "('cspec_combination_v1')"
        ),
        "rule_context.specification.id = data.spec_id ('GN094')",
        "rule_context.specification.version = data.version ('1.3')",
        (
            "rule_context.specification.source_url = data.sources.official_page ("
            "'https://cspec.clinicalgenome.org/cspec/ui/svi/doc/GN094?version=1.3')"
        ),
    ):
        assert line in message, line
    # The scene fields come first; the receipt fields never displace them.
    assert message.index("variant_context.gene = data.scene.gene") < message.index(
        "rule_context.resolution_id = data.resolution_id"
    )


def test_a_generic_format_error_lists_only_the_receipt_fields_that_exist(
    tmp_path, monkeypatch
):
    resolution_id = _rescene(
        tmp_path,
        monkeypatch,
        "GENERIC",
        "no_applicable_spec",
        response_changes={"combination_method": "tavtigian2020"},
    )
    variant_context = dict(_variant_context("GENERIC"), disease=_COMPOSITE_DISEASE)

    message = _tool().run(
        _arguments(
            resolution_id=resolution_id,
            evidence=_bp4_bp7_evidence(),
            variant_context=variant_context,
        )
    )["error"]

    for line in (
        f"rule_context.resolution_id = data.resolution_id ('{resolution_id}')",
        "rule_context.combination_method = data.combination_method ('tavtigian2020')",
    ):
        assert line in message, line
    # A generic receipt carries no specification: nothing empty is offered to copy.
    assert "rule_context.specification" not in message
    assert "(None)" not in message


@pytest.mark.parametrize(
    "field, value, resolver_field",
    [
        ("disease", "LZTR1-related schwannomatosis", "mondo_id"),  # a name
        ("disease", "OMIM:162091", "mondo_id"),  # another ontology's id
        ("disease", "HH15", "mondo_id"),  # an abbreviation
        ("disease", "MONDO:0021060 ( schwannomatosis )", "mondo_id"),
        ("inheritance_mode", "Autosomal recessive (HP:0000007)", "inheritance_id"),
        ("inheritance_mode", "AR or AD", "inheritance_id"),
        ("gene", "LZTR1 (HGNC:20369)", "gene"),
    ],
)
def test_every_non_identifier_scene_value_is_a_format_error_naming_its_field(
    tmp_path, monkeypatch, field, value, resolver_field
):
    resolution_id = _rescene(tmp_path, monkeypatch, "GN094", "resolved")

    result = _tool().run(_bound_arguments(resolution_id, **{field: value}))

    assert result["status"] == "error"
    assert f"variant_context.{field} = {value!r}" in result["error"]
    assert f"variant_context.{field} = data.scene.{resolver_field}" in result["error"]


def test_a_different_exact_identifier_is_still_the_review_pause(tmp_path, monkeypatch):
    resolution_id = _rescene(tmp_path, monkeypatch, "GN094", "resolved")

    result = _tool().run(_bound_arguments(resolution_id, disease="MONDO:0000002"))

    assert result["status"] == "success"
    data = result["data"]
    assert data["classification_status"] == "needs_review"
    assert data["classification"] is None
    assert "combination_matches" not in data
    reason = data["review_reasons"][0]
    assert reason["reason"] == "cspec_scene_binding_mismatch"
    assert reason["field"] == "mondo_id"
    assert reason["received"] == "MONDO:0000002"
    assert reason["expected"] == "MONDO:0021060"
    assert reason["resolution_scene"] == _GN094_SCENE
    # The pause says which scene the receipt binds and what to do about it.
    assert resolution_id in reason["detail"]
    assert "A receipt binds exactly one scene" in reason["detail"]
    assert "copy data.scene verbatim" in reason["detail"]
    assert (
        "re-run ClinGen_resolve_cspec with the intended identifiers" in reason["detail"]
    )


def test_summary_mode_keeps_the_scene_pause_and_its_received_and_expected(
    tmp_path, monkeypatch
):
    resolution_id = _rescene(tmp_path, monkeypatch, "GN094", "resolved")
    arguments = _bound_arguments(resolution_id, inheritance_mode="HP:0000006")
    arguments["rule_context"]["response_mode"] = "summary"

    result = _tool().run(arguments)

    reason = result["data"]["review_reasons"][0]
    assert reason["reason"] == "cspec_scene_binding_mismatch"
    assert (reason["field"], reason["received"], reason["expected"]) == (
        "inheritance_id",
        "HP:0000006",
        "HP:0000007",
    )
    assert "evidence" not in result["data"]


def test_a_gene_only_receipt_pause_names_the_scene_field_to_resolve_again(
    tmp_path, monkeypatch
):
    # The resolver can be called without a disease or mode; such a receipt has
    # no scene to compare, which is a property of the receipt, not a bad field.
    resolution_id = _rescene(
        tmp_path,
        monkeypatch,
        "GENERIC",
        "no_applicable_spec",
        mondo_id=None,
        inheritance_id=None,
    )
    evidence = [_ev(code) for code in CRITERIA]
    evidence[CRITERIA.index("PVS1")] = _ev("PVS1", "met", "VeryStrong")

    result = _tool().run(_arguments(resolution_id=resolution_id, evidence=evidence))

    reason = result["data"]["review_reasons"][0]
    assert result["data"]["classification_status"] == "needs_review"
    assert reason["reason"] == "cspec_scene_binding_mismatch"
    assert reason["field"] == "mondo_id"
    assert reason["expected"] is None
    assert (
        "Re-run ClinGen_resolve_cspec with gene, mondo_id and inheritance_id"
        in reason["detail"]
    )


@pytest.mark.parametrize(
    "disease",
    [
        "MONDO:0021060",
        "mondo:0021060",
        "MONDO_0021060",
        "0021060",
        "MONDO:0021060/",
        "http://purl.obolibrary.org/obo/MONDO_0021060",
    ],
)
def test_every_previously_accepted_disease_form_still_binds(
    tmp_path, monkeypatch, disease
):
    resolution_id = _rescene(tmp_path, monkeypatch, "GN094", "resolved")

    result = _tool().run(_bound_arguments(resolution_id, disease=disease))

    assert result["data"]["classification"] == "Likely Benign"


@pytest.mark.parametrize(
    "inheritance",
    ["HP:0000007", "hp:0000007", "AR", "ar", "Autosomal recessive inheritance"],
)
def test_every_previously_accepted_inheritance_form_still_binds(
    tmp_path, monkeypatch, inheritance
):
    resolution_id = _rescene(tmp_path, monkeypatch, "GN094", "resolved")

    result = _tool().run(_bound_arguments(resolution_id, inheritance_mode=inheritance))

    assert result["data"]["classification"] == "Likely Benign"


def test_identical_text_in_a_name_resolved_receipt_still_binds(tmp_path, monkeypatch):
    # A resolver called with a disease name freezes that name as its scene.
    # The same text still binds as before; another label is a format error, not
    # a mismatch invented by comparing two names.
    named = "LZTR1-related schwannomatosis"
    resolution_id = _rescene(tmp_path, monkeypatch, "GN094", "resolved", mondo_id=named)
    assert json.loads((tmp_path / f"{resolution_id}.json").read_text())["scene"] == {
        **_GN094_SCENE,
        "criterion": None,
        "mondo_id": "LZTR1-RELATED SCHWANNOMATOSIS",
    }

    same = _tool().run(_bound_arguments(resolution_id, disease=named))
    other = _tool().run(_bound_arguments(resolution_id, disease="schwannomatosis"))

    assert same["data"]["classification"] == "Likely Benign"
    assert other["status"] == "error"
    assert "not the exact MONDO identifier" in other["error"]
    # The receipt's scene is the only accepted spelling of a frozen name.
    assert (
        "Accepted exact forms for mondo_id: copy data.scene.mondo_id verbatim"
        in other["error"]
    )


def _accepted_spellings(message: str, key: str) -> list:
    """The quoted spellings a format error lists as accepted for ``key``."""
    offered = message.split(f"Accepted exact forms for {key}: ", 1)[1]
    return re.findall(r"'([^']+)'", offered.split(". If ", 1)[0])


def test_every_form_a_format_error_lists_as_accepted_does_bind(tmp_path, monkeypatch):
    # The diagnostic must not offer a spelling the calculator then refuses.
    for inheritance_id in ("HP:0000006", "HP:0000007"):
        resolution_id = _rescene(
            tmp_path, monkeypatch, "GN094", "resolved", inheritance_id=inheritance_id
        )
        refused_disease = _tool().run(_bound_arguments(resolution_id, disease="HH15"))
        refused_inheritance = _tool().run(
            _bound_arguments(resolution_id, inheritance_mode="AR or AD")
        )

        mondo_forms = _accepted_spellings(refused_disease["error"], "mondo_id")
        inheritance_forms = _accepted_spellings(
            refused_inheritance["error"], "inheritance_id"
        )
        # The id itself, then every alias cspec_runtime._inheritance reads as it.
        assert len(mondo_forms) == 3 and len(inheritance_forms) == 3
        assert inheritance_forms[0] == inheritance_id
        spellings = [("disease", form) for form in mondo_forms]
        spellings.append(
            ("disease", f"http://purl.obolibrary.org/obo/MONDO_{mondo_forms[2]}")
        )
        spellings += [("inheritance_mode", form) for form in inheritance_forms]

        # Every other scene field stays bound to this receipt while one varies.
        for field, value in spellings:
            changes = {"inheritance_mode": inheritance_id, field: value}
            result = _tool().run(_bound_arguments(resolution_id, **changes))
            assert result["data"]["classification"] == "Likely Benign", (value, result)


def test_a_lowercased_unaliased_inheritance_id_is_a_mismatch_not_a_format_error(
    tmp_path, monkeypatch
):
    # cspec_runtime._inheritance has aliases only for HP:0000006/HP:0000007;
    # any other id is compared as typed. The value is still an exact identifier,
    # so a case difference is reported against the receipt, not as malformed.
    resolution_id = _rescene(
        tmp_path, monkeypatch, "GN094", "resolved", inheritance_id="HP:0001417"
    )

    result = _tool().run(_bound_arguments(resolution_id, inheritance_mode="hp:0001417"))

    reason = result["data"]["review_reasons"][0]
    assert reason["reason"] == "cspec_scene_binding_mismatch"
    assert (reason["field"], reason["received"], reason["expected"]) == (
        "inheritance_id",
        "hp:0001417",
        "HP:0001417",
    )
    assert (
        "variant_context.inheritance_mode = data.scene.inheritance_id ('HP:0001417')"
        in reason["detail"]
    )


def test_misfiled_scene_names_are_refused_with_a_pointer_to_the_right_field(
    tmp_path, monkeypatch
):
    resolution_id = _rescene(tmp_path, monkeypatch, "GN094", "resolved")

    misfiled = _bound_arguments(resolution_id)
    misfiled["rule_context"]["mondo_id"] = "MONDO:0021060"
    in_rule_context = _tool().run(misfiled)
    top_level = _arguments(spec_id="GN094")
    top_level["tool_name"] = "ACMG_calculate_classification"
    unnamed = _arguments(spec_id="GN094")
    unnamed["score"] = 10

    assert in_rule_context["status"] == "error"
    assert "unexpected rule_context field(s): mondo_id" in in_rule_context["error"]
    assert (
        "'mondo_id' is a ClinGen_resolve_cspec argument; here it is "
        "variant_context.disease (copy data.scene.mondo_id)" in in_rule_context["error"]
    )
    top_level = _tool().run(top_level)
    assert top_level["status"] == "error"
    assert "unexpected field(s): tool_name" in top_level["error"]
    assert "'tool_name' is the compact-mode execute_tool argument" in top_level["error"]
    # A name with no counterpart in this workflow keeps the plain refusal.
    unnamed = _tool().run(unnamed)
    assert unnamed["status"] == "error"
    assert "unexpected field(s): score" in unnamed["error"]
    assert "Field names in this workflow" not in unnamed["error"]
