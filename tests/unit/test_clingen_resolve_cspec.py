"""Offline contract tests for ClinGen_resolve_cspec.

All specifications are synthetic public-rule fixtures. No patient data or
external case attachment is used, and no test reaches the network.
"""

import json

import pytest
import requests

from tooluniverse.clingen_tool import ClinGenTool

pytestmark = pytest.mark.unit


def _record(
    spec_id="GN019",
    gene="MYOC",
    version="2.1",
    rule_set_id="635003681",
    disease="MONDO:0005338",
    inheritance="Autosomal dominant inheritance",
    bound=True,
):
    genes = []
    if bound:
        genes = [
            {
                "@type": "Gene",
                "label": gene,
                "diseases": [
                    {
                        "label": disease,
                        "modeOfInheritance": [{"@label": inheritance}],
                    }
                ],
            }
        ]
    return {
        "@id": (
            "https://cspec.genome.network/cspec/api/"
            f"SequenceVariantInterpretation/id/{spec_id}"
        ),
        "affiliation": {"label": "Synthetic public VCEP"},
        "ruleSets": [
            {
                "@id": (
                    f"https://cspec.genome.network/cspec/api/RuleSet/id/{rule_set_id}"
                ),
                "genes": genes,
            }
        ],
        "status": "Released",
        "url": f"https://cspec.genome.network/cspec/ui/svi/doc/{spec_id}",
        "version": version,
    }


def _detail(spec_id="GN019", version="2.1", rule_set_id="635003681", genes=None):
    if genes is None:
        genes = [{"@type": "Gene", "label": "MYOC"}]
    return {
        "@id": (
            "https://cspec.genome.network/cspec/api/"
            f"SequenceVariantInterpretation/id/{spec_id}"
        ),
        "version": version,
        "cspecStatus": "Released",
        "ruleSets": [
            {
                "@id": (
                    f"https://cspec.genome.network/cspec/api/RuleSet/id/{rule_set_id}"
                ),
                "genes": genes,
                "criteriaCodes": [
                    {
                        "@id": "https://cspec.example/criterion/PM2",
                        "label": "PM2",
                        "description": "Synthetic public rarity rule",
                        "evidenceStrengths": [
                            {
                                "label": "Supporting",
                                "applicability": "Applicable",
                                "description": "Synthetic public threshold",
                            }
                        ],
                    }
                ],
            }
        ],
        "assertionMethod": {"url": "https://cspec.example/public/assertion-method"},
    }


class _Response:
    def __init__(self, payload, url, etag=None, modified=None):
        self.payload = payload
        self.url = url
        self.headers = {}
        if etag:
            self.headers["ETag"] = etag
        if modified:
            self.headers["Last-Modified"] = modified

    def raise_for_status(self):
        return None

    def json(self):
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


def _tool():
    return ClinGenTool(
        {"name": "ClinGen_resolve_cspec", "fields": {"operation": "resolve_cspec"}}
    )


def _patch(monkeypatch, records, details=None, index_error=None):
    calls = []
    details = details or {}

    def fake_get(url, **_kwargs):
        calls.append(url)
        if url.endswith("/cspec/api/svis"):
            if index_error:
                raise index_error
            return _Response({"data": records}, url, etag='"current"', modified="today")
        spec_id = url.rstrip("/").rsplit("/", 1)[-1]
        payload = details.get(spec_id, _detail(spec_id=spec_id))
        if isinstance(payload, Exception):
            raise payload
        return _Response(payload, url)

    monkeypatch.setattr("tooluniverse.clingen_tool.requests.get", fake_get)
    return calls


def test_resolve_ad_scene_freezes_public_snapshot(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    _patch(monkeypatch, [_record()])

    result = _tool().run(
        {
            "gene": "myoc",
            "mondo_id": "MONDO:0005338",
            "inheritance_id": "AD",
            "criterion": "PM2",
        }
    )

    data = result["data"]
    assert data["resolution_status"] == "resolved"
    assert data["resolution_id"].startswith("cspec_")
    assert data["historical"] is False
    assert data["spec_id"] == "GN019"
    assert data["version"] == "2.1"
    assert data["rule_set_id"] == "635003681"
    assert data["scene"]["inheritance_id"] == "HP:0000006"
    assert data["criteria"][0]["criterion"] == "PM2"
    assert data["index_provenance"]["etag"] == '"current"'
    assert "?version=2.1" in data["sources"]["official_page"]
    snapshot = json.loads((tmp_path / f"{data['resolution_id']}.json").read_text())
    assert snapshot["material_sha256"] in data["resolution_id"]
    assert "patient" not in snapshot


def test_resolve_ar_uses_rule_set_disease_and_inheritance(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    ar = _record(
        spec_id="GNAR",
        version="1.0",
        inheritance="Autosomal recessive inheritance",
        disease="MONDO:0009999",
    )
    _patch(
        monkeypatch,
        [_record(), ar],
        {"GNAR": _detail("GNAR", "1.0")},
    )

    result = _tool().run(
        {
            "gene": "MYOC",
            "mondo_id": "MONDO:0009999",
            "inheritance_id": "HP:0000007",
        }
    )

    assert result["data"]["resolution_status"] == "resolved"
    assert result["data"]["spec_id"] == "GNAR"
    assert result["data"]["scene"]["inheritance_id"] == "HP:0000007"


def test_multiple_matching_scenes_require_disambiguation(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    other = _record(spec_id="GNOTHER", version="1.0", disease="MONDO:0009999")
    _patch(monkeypatch, [_record(), other])

    result = _tool().run({"gene": "MYOC"})

    assert result["data"]["resolution_status"] == "unresolved"
    assert "scene" in result["data"]["reason"]


def test_unreadable_candidate_cannot_be_excluded(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    candidate = _record(spec_id="GNUNKNOWN", version="1.0", bound=False)
    error = requests.exceptions.Timeout("candidate timeout")
    _patch(monkeypatch, [candidate], {"GNUNKNOWN": error})

    result = _tool().run({"gene": "MYOC"})

    assert result["data"]["resolution_status"] == "unresolved"
    assert result["data"]["candidates"][0]["specification_id"] == "GNUNKNOWN"


def test_confirmed_empty_has_verifiable_no_applicable_receipt(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    _patch(monkeypatch, [_record(gene="BRCA1", spec_id="GNBRCA")])

    result = _tool().run({"gene": "MYOC"})

    data = result["data"]
    assert data["resolution_status"] == "no_applicable_spec"
    assert data["resolution_id"].startswith("cspec_")
    assert data["candidates"] == []


def test_index_timeout_is_lookup_failed_not_empty(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    _patch(
        monkeypatch,
        [],
        index_error=requests.exceptions.Timeout("index timeout"),
    )

    result = _tool().run({"gene": "MYOC"})

    assert result["data"]["resolution_status"] == "lookup_failed"
    assert "Timeout" in result["data"]["reason"]


def test_current_reconfirmation_reuses_content_snapshot_not_stale_claim(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    calls = _patch(monkeypatch, [_record()])
    tool = _tool()

    first = tool.run({"gene": "MYOC"})["data"]
    second = tool.run({"gene": "MYOC"})["data"]

    assert first["resolution_id"] == second["resolution_id"]
    assert calls.count("https://cspec.genome.network/cspec/api/svis") == 2
    assert second["snapshot_reused"] is True


def test_released_version_change_creates_new_resolution(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    calls = _patch(monkeypatch, [_record()])
    tool = _tool()
    first = tool.run({"gene": "MYOC"})["data"]
    calls[:] = []
    _patch(
        monkeypatch,
        [_record(version="2.2")],
        {"GN019": _detail("GN019", "2.2")},
    )
    second = tool.run({"gene": "MYOC"})["data"]

    assert first["resolution_id"] != second["resolution_id"]
    assert second["version"] == "2.2"


def test_explicit_snapshot_id_replays_historical_offline(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    _patch(monkeypatch, [_record()])
    current = _tool().run({"gene": "MYOC"})["data"]

    def no_network(_url, **_kwargs):
        raise AssertionError("historical replay must not fetch")

    monkeypatch.setattr("tooluniverse.clingen_tool.requests.get", no_network)
    replay = _tool().run({"gene": "MYOC", "snapshot_id": current["resolution_id"]})

    assert replay["data"]["historical"] is True
    assert replay["data"]["resolution_status"] == "resolved"
    assert replay["data"]["resolution_id"] == current["resolution_id"]


def test_unbound_released_generic_rule_set_resolves(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    generic = _record(spec_id="GN094", version="1.0", bound=False)
    _patch(monkeypatch, [generic], {"GN094": _detail("GN094", "1.0", genes=[])})

    result = _tool().run({"gene": "MYOC"})

    assert result["data"]["resolution_status"] == "resolved"
    assert result["data"]["spec_id"] == "GN094"
    assert result["data"]["scope_basis"] == "released_rule_set_without_gene_binding"


def test_gn015_stays_pinned_to_37_gene_scope(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    gn015 = _record(
        spec_id="GN015",
        gene="MT-ND1",
        version="1.0",
        rule_set_id="135641398",
        bound=False,
    )
    detail = _detail("GN015", "1.0", "135641398", genes=[])
    _patch(monkeypatch, [gn015], {"GN015": detail})
    mitochondrial = _tool().run({"gene": "MT-ND1"})

    assert mitochondrial["data"]["resolution_status"] == "resolved"
    assert mitochondrial["data"]["rule_set_id"] == "135641398"

    _patch(monkeypatch, [gn015], {"GN015": detail})
    nuclear = _tool().run({"gene": "MYOC"})
    assert nuclear["data"]["resolution_status"] == "no_applicable_spec"


def test_gn015_contradictory_binding_fails_before_detail(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    conflict = _record(
        spec_id="GN015",
        gene="MYOC",
        version="1.0",
        rule_set_id="135641398",
    )
    calls = _patch(monkeypatch, [conflict])

    result = _tool().run({"gene": "MYOC"})

    assert result["data"]["resolution_status"] == "lookup_failed"
    assert calls == ["https://cspec.genome.network/cspec/api/svis"]


def test_default_response_is_short_and_historical_unknown_is_lookup_failed(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    _patch(monkeypatch, [_record()])

    result = _tool().run({"gene": "MYOC"})
    assert "criteria" not in result["data"]
    assert result["data"]["criterion_count"] == 1

    missing = _tool().run({"gene": "MYOC", "snapshot_id": "cspec_missing"})
    assert missing["data"]["resolution_status"] == "lookup_failed"
