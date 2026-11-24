"""Offline contract tests for ClinGen_resolve_cspec.

All specifications are synthetic public-rule fixtures. No patient data or
external case attachment is used, and no test reaches the network.
"""

import json
from pathlib import Path

import pytest
import requests

from tooluniverse.clingen_tool import ClinGenTool
from tooluniverse.cspec_runtime import _official_material, _select_entries

pytestmark = pytest.mark.unit


def _record(
    spec_id="GN094",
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


def _detail(spec_id="GN094", version="2.1", rule_set_id="635003681", genes=None):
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
    def __init__(self, payload, url, etag=None, modified=None, text=""):
        self.payload = payload
        self.url = url
        self.text = text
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


def _scene_args(**extra):
    arguments = {
        "gene": "MYOC",
        "mondo_id": "MONDO:0005338",
        "inheritance_id": "AD",
    }
    arguments.update(extra)
    return arguments


def _patch(monkeypatch, records, details=None, index_error=None, pages=None):
    calls = []
    details = details or {}
    pages = pages or {}

    def fake_get(url, **_kwargs):
        calls.append(url)
        if url.endswith("/cspec/api/svis"):
            if index_error:
                raise index_error
            return _Response({"data": records}, url, etag='"current"', modified="today")
        if url in pages:
            return _Response(None, url, text=pages[url])
        spec_id = url.rstrip("/").rsplit("/", 1)[-1]
        payload = details.get(spec_id, _detail(spec_id=spec_id))
        if isinstance(payload, Exception):
            raise payload
        return _Response(payload, url)

    monkeypatch.setattr("tooluniverse.clingen_tool.requests.get", fake_get)
    return calls


def test_resolve_ad_scene_freezes_public_snapshot(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    _patch(
        monkeypatch,
        [_record()],
        pages=_official_pages(version="2.1"),
    )

    result = _tool().run(_scene_args(gene="myoc", criterion="PM2"))

    data = result["data"]
    assert data["resolution_status"] == "resolved"
    assert data["resolution_id"].startswith("cspec_")
    assert data["historical"] is False
    assert data["spec_id"] == "GN094"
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
        spec_id="GN094",
        version="1.0",
        inheritance="Autosomal recessive inheritance",
        disease="MONDO:0009999",
    )
    _patch(
        monkeypatch,
        [_record(), ar],
        {"GN094": _detail("GN094", "1.0")},
        pages=_official_pages(
            version="1.0",
            disease="MONDO:0009999",
            inheritance="Autosomal recessive inheritance",
        ),
    )

    result = _tool().run(
        {
            "gene": "MYOC",
            "mondo_id": "MONDO:0009999",
            "inheritance_id": "HP:0000007",
        }
    )

    assert result["data"]["resolution_status"] == "resolved"
    assert result["data"]["spec_id"] == "GN094"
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
    calls = _patch(monkeypatch, [_record()], pages=_official_pages(version="2.1"))
    tool = _tool()

    first = tool.run(_scene_args())["data"]
    second = tool.run(_scene_args())["data"]

    assert first["resolution_id"] == second["resolution_id"]
    assert calls.count("https://cspec.genome.network/cspec/api/svis") == 2
    assert second["snapshot_reused"] is True


def test_released_version_change_creates_new_resolution(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    calls = _patch(monkeypatch, [_record()], pages=_official_pages(version="2.1"))
    tool = _tool()
    first = tool.run(_scene_args())["data"]
    calls[:] = []
    _patch(
        monkeypatch,
        [_record(version="2.2")],
        {"GN094": _detail("GN094", "2.2")},
        pages=_official_pages(version="2.2"),
    )
    second = tool.run(_scene_args())["data"]

    assert first["resolution_id"] != second["resolution_id"]
    assert second["version"] == "2.2"


def test_explicit_snapshot_id_replays_historical_offline(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    _patch(monkeypatch, [_record()], pages=_official_pages(version="2.1"))
    current = _tool().run(_scene_args())["data"]

    def no_network(_url, **_kwargs):
        raise AssertionError("historical replay must not fetch")

    monkeypatch.setattr("tooluniverse.clingen_tool.requests.get", no_network)
    current_path = tmp_path / f"{current['resolution_id']}.json"
    current_bytes = current_path.read_bytes()
    replay = _tool().run(_scene_args(snapshot_id=current["resolution_id"]))

    assert replay["data"]["historical"] is True
    assert replay["data"]["current_index_reconfirmed"] is False
    assert replay["data"]["resolution_status"] == "resolved"
    assert replay["data"]["resolution_id"] != current["resolution_id"]
    assert replay["data"]["replayed_from"] == current["resolution_id"]
    assert current_path.read_bytes() == current_bytes
    assert (tmp_path / f"{replay['data']['resolution_id']}.json").is_file()


def test_unbound_released_generic_rule_set_does_not_resolve_by_uniqueness(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    generic = _record(spec_id="GN094", version="1.0", bound=False)
    _patch(monkeypatch, [generic], {"GN094": _detail("GN094", "1.0", genes=[])})

    result = _tool().run({"gene": "MYOC"})

    assert result["data"]["resolution_status"] == "unresolved"
    assert result["data"]["candidates"][0]["specification_id"] == "GN094"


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
    mitochondrial = _tool().run(_scene_args(gene="MT-ND1"))

    assert mitochondrial["data"]["resolution_status"] == "unresolved"
    assert (
        mitochondrial["data"]["candidates"][0]["rule_sets"][0]["rule_set_id"]
        == "135641398"
    )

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
    _patch(monkeypatch, [_record()], pages=_official_pages(version="2.1"))

    result = _tool().run(_scene_args())
    assert "criteria" not in result["data"]
    assert result["data"]["criterion_count"] == 1

    missing = _tool().run({"gene": "MYOC", "snapshot_id": "cspec_missing"})
    assert missing["data"]["resolution_status"] == "lookup_failed"


def _official_pages(
    spec_id="GN094",
    version="1.0",
    rule_set_id="635003681",
    gene="MYOC",
    disease="MONDO:0005338",
    inheritance="Autosomal dominant inheritance",
):
    page_url = (
        f"https://cspec.genome.network/cspec/ui/svi/doc/{spec_id}?version={version}"
    )
    assertion_url = "https://cspec.example/public/assertion-method"
    identity = (
        f"{spec_id} version {version} rule set {rule_set_id}\n"
        f"Version : {version}\n"
        f"gene {gene} disease {disease} inheritance {inheritance}\n"
    )
    fixture = (
        Path(__file__).resolve().parents[1]
        / "fixtures"
        / "cspec"
        / f"{spec_id}_page_fragment.txt"
    ).read_text()
    chapter_start = fixture.index("Rules for Combining Criteria")
    chapter_end = fixture.index("Files & Images") + len("Files & Images\n")
    chapter = fixture[chapter_start:chapter_end]
    return {
        page_url: identity + chapter,
        assertion_url: identity + "Synthetic public assertion method",
    }


def test_scene_matching_never_crosses_disease_bindings():
    entry = {
        "rule_sets": [
            {
                "rule_set_id": "target",
                "genes": [
                    {
                        "diseases": [
                            {
                                "mondo_id": "MONDO:A",
                                "inheritance": ["autosomal dominant inheritance"],
                            },
                            {
                                "mondo_id": "MONDO:B",
                                "inheritance": ["autosomal recessive inheritance"],
                            },
                        ]
                    }
                ],
            }
        ]
    }

    assert _select_entries([entry], "MONDO:A", "HP:0000007") == []
    selected = _select_entries([entry], "MONDO:B", "HP:0000007")
    assert [(item[1]["rule_set_id"]) for item in selected] == ["target"]


def test_unbound_candidate_needs_official_scope_and_material(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    generic = _record(spec_id="GN094", version="1.0", bound=False)
    detail = _detail("GN094", "1.0", genes=[])
    _patch(monkeypatch, [generic], {"GN094": detail})

    result = _tool().run(
        {
            "gene": "MYOC",
            "mondo_id": "MONDO:0005338",
            "inheritance_id": "AD",
        }
    )

    assert result["data"]["resolution_status"] == "unresolved"
    assert result["data"]["candidates"][0]["specification_id"] == "GN094"


def test_unbound_candidate_with_verified_material_freezes_sources(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    generic = _record(spec_id="GN094", version="1.0", bound=False)
    detail = _detail("GN094", "1.0", genes=[])
    pages = _official_pages()
    _patch(monkeypatch, [generic], {"GN094": detail}, pages=pages)

    result = _tool().run(
        {
            "gene": "MYOC",
            "mondo_id": "MONDO:0005338",
            "inheritance_id": "AD",
        }
    )

    data = result["data"]
    assert data["resolution_status"] == "resolved"
    snapshot = json.loads((tmp_path / f"{data['resolution_id']}.json").read_text())
    material = snapshot["public_material"]
    assert material["official_page"]["text"] == next(iter(pages.values()))
    assert material["combination"]["rule_set_id"] == "635003681"
    assert material["combination"]["source_location"].endswith("#combination-rules")


def test_unverified_candidate_is_not_masked_by_explicit_match(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    explicit = _record(spec_id="GN094", version="1.0")
    candidate = _record(spec_id="GN003", version="1.0", bound=False)
    details = {
        "GN094": _detail("GN094", "1.0"),
        "GN003": _detail("GN003", "1.0", genes=[]),
    }
    _patch(
        monkeypatch,
        [explicit, candidate],
        details,
        pages=_official_pages(),
    )

    result = _tool().run(
        {
            "gene": "MYOC",
            "mondo_id": "MONDO:0005338",
            "inheritance_id": "AD",
        }
    )

    assert result["data"]["resolution_status"] == "unresolved"
    assert any(
        item["specification_id"] == "GN003" for item in result["data"]["candidates"]
    )


def test_original_http_html_produces_verifiable_resolver_receipt(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    record = _record(
        spec_id="GN094",
        gene="LZTR1",
        version="1.3",
        rule_set_id="1532496151",
        disease="MONDO:0021060",
        inheritance="Autosomal recessive inheritance",
    )
    detail = _detail(
        "GN094", "1.3", "1532496151", genes=[{"@type": "Gene", "label": "LZTR1"}]
    )
    page = (
        Path(__file__).resolve().parents[1] / "fixtures" / "cspec" / "GN094-1.3.html"
    ).read_text()
    page_url = "https://cspec.genome.network/cspec/ui/svi/doc/GN094?version=1.3"
    assertion = (
        Path(__file__).resolve().parents[1]
        / "fixtures"
        / "cspec"
        / "GN094-assertion.json"
    ).read_text()
    pages = {
        page_url: page,
        "https://cspec.example/public/assertion-method": assertion,
    }
    _patch(monkeypatch, [record], {"GN094": detail}, pages=pages)

    result = _tool().run(
        _scene_args(
            gene="LZTR1",
            mondo_id="MONDO:0021060",
            inheritance_id="AR",
        )
    )

    data = result["data"]
    assert data["resolution_status"] == "resolved", data
    assert data["rule_set_id"] == "1532496151"
    snapshot = json.loads((tmp_path / f"{data['resolution_id']}.json").read_text())
    assert snapshot["public_material"]["official_page"]["text"] == page
    assert len(snapshot["public_material"]["combination"]["rows"]) == 20


@pytest.mark.parametrize(
    "spec_id,version,rule_set_id",
    [("GN094", "1.3", "1532496151"), ("GN003", "3.2", "135640513")],
)
def test_real_assertion_json_binds_same_version_official_material(
    monkeypatch, spec_id, version, rule_set_id
):
    fixture_dir = Path(__file__).resolve().parents[1] / "fixtures" / "cspec"
    page = (fixture_dir / f"{spec_id}-{version}.html").read_text()
    assertion = (fixture_dir / f"{spec_id}-assertion.json").read_text()
    page_url = (
        f"https://cspec.genome.network/cspec/ui/svi/doc/{spec_id}?version={version}"
    )
    assertion_url = "https://cspec.example/public/assertion-method"
    monkeypatch.setattr(
        "tooluniverse.cspec_runtime.requests.get",
        lambda url, **_kwargs: _Response(
            None, url, text={page_url: page, assertion_url: assertion}[url]
        ),
    )
    entry = {
        "specification_id": spec_id,
        "version": version,
        "url": page_url.split("?")[0],
        "assertion_method_url": assertion_url,
        "specification": {},
    }
    scene = {
        "gene": "LZTR1" if spec_id == "GN094" else "PTEN",
        "mondo_id": "MONDO:0021060" if spec_id == "GN094" else "MONDO:0017623",
        "inheritance_id": "HP:0000007" if spec_id == "GN094" else "HP:0000006",
        "criterion": None,
    }

    material, error = _official_material(
        _tool(), entry, {"rule_set_id": rule_set_id}, scene, verify_scope=False
    )

    assert error is None
    assert material["assertion_method"]["text"] == assertion
    assert len(material["combination"]["rows"]) == 20


@pytest.mark.parametrize("mutation", ["version", "namespace"])
def test_wrong_assertion_version_or_specification_is_rejected(monkeypatch, mutation):
    fixture_dir = Path(__file__).resolve().parents[1] / "fixtures" / "cspec"
    page = (fixture_dir / "GN094-1.3.html").read_text()
    assertion_payload = json.loads((fixture_dir / "GN094-assertion.json").read_text())
    if mutation == "version":
        assertion_payload["data"]["entContent"]["version"] = "1.2"
    else:
        assertion_payload["data"]["entContent"]["namespace"] = "GN003"
        assertion_payload["data"]["entId"] = "GN003"
    page_url = "https://cspec.genome.network/cspec/ui/svi/doc/GN094?version=1.3"
    assertion_url = "https://cspec.example/public/assertion-method"
    monkeypatch.setattr(
        "tooluniverse.cspec_runtime.requests.get",
        lambda url, **_kwargs: _Response(
            None,
            url,
            text={page_url: page, assertion_url: json.dumps(assertion_payload)}[url],
        ),
    )
    entry = {
        "specification_id": "GN094",
        "version": "1.3",
        "url": page_url.split("?")[0],
        "assertion_method_url": assertion_url,
        "specification": {},
    }
    scene = {
        "gene": "LZTR1",
        "mondo_id": "MONDO:0021060",
        "inheritance_id": "HP:0000007",
        "criterion": None,
    }

    material, error = _official_material(
        _tool(), entry, {"rule_set_id": "1532496151"}, scene, verify_scope=False
    )

    assert material is None
    assert ("version" if mutation == "version" else "specification") in error
