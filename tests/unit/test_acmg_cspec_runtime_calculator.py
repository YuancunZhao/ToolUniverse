"""Verified-CSpec combination execution and runtime receipt validation."""

import hashlib
import json
from pathlib import Path

import pytest

from tooluniverse.clinical_calculators_tool import ClinicalCalculatorTool
from tooluniverse.clingen_tool import ClinGenTool
from tooluniverse.cspec_combination import build_combination_material
from tooluniverse.frequency_evidence import store_frequency_observation

pytestmark = pytest.mark.unit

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
    return record


def _variant_context(spec_id=None):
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
            "version": {"GN094": "1.3", "GN003": "3.2"}.get(spec_id, "1.0"),
            "source_url": f"https://cspec.example/{spec_id}",
            "vcep": "Synthetic public VCEP",
        }
        if resolved
        else None,
        "applicable_rules_complete": applicable_rules_complete,
        "combination_method": combination_method
        or ("cspec_combination_v1" if resolved else "tavtigian2020"),
        "response_mode": response_mode,
    }
    if resolution_id:
        rule_context["resolution_id"] = resolution_id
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


def _snapshot(tmp_path, spec_id, status="resolved", rule_set_id=None, raw_html=False):
    version = {"GN094": "1.3", "GN003": "3.2"}.get(spec_id, "1.0")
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
            f"{spec_id}-{version}.html" if raw_html else f"{spec_id}_page_fragment.txt"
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


def _run_with_snapshot(tmp_path, monkeypatch, spec_id, raw_html=False, **kwargs):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    snapshot_id = _snapshot(tmp_path, spec_id, raw_html=raw_html)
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

    result = _tool().run(_arguments(resolution_id=snapshot_id, evidence=evidence))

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
    result = _tool().run(_arguments(evidence=evidence))
    assert result["data"]["total_score"] == 9
    assert "resolution" not in result["data"]

    fractional = [_ev(code) for code in CRITERIA]
    fractional[CRITERIA.index("PM2")] = _ev("PM2", "met", "Supporting")
    fractional[CRITERIA.index("PP3")] = _ev("PP3", "met", "Moderate")
    fractional[CRITERIA.index("PP4")] = _ev("PP4", "met", "Moderate", svi_points=2.99)
    bounded = _tool().run(_arguments(evidence=fractional))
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

    def get(url, **_kwargs):
        if url == index_url:
            return Response(url, {"data": [record]})
        if url == detail_url:
            return Response(url, detail)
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
    assert historical_result["classification"] == "Likely Benign"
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

    current_result = _tool().run(
        _arguments(
            resolution_id=current["resolution_id"],
            response_mode="summary",
            evidence=evidence,
        )
    )["data"]
    historical_result = _tool().run(
        _arguments(
            resolution_id=historical["resolution_id"],
            response_mode="summary",
            evidence=evidence,
        )
    )["data"]

    for result in (current_result, historical_result):
        assert result["classification"] == "Likely Pathogenic"
        assert result["total_score"] == 9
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
        raw_html=True,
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
