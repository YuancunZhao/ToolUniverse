"""Offline contract tests for ClinGen_resolve_cspec.

All specifications are public-rule documents: synthetic fixtures plus a few
pages of the public ClinGen registry captured on 2026-12-01. No patient data
or external case attachment is used, and no test reaches the network.
"""

import hashlib
import json
from pathlib import Path

import pytest
import requests
from helpers.cspec_fixtures import FileResponse, serve_page_material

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


def _patch(
    monkeypatch, records, details=None, index_error=None, pages=None, files=None
):
    calls = []
    details = details or {}
    pages = pages or {}
    files = files or {}

    def fake_get(url, **_kwargs):
        calls.append(url)
        if url.endswith("/cspec/api/svis"):
            if index_error:
                raise index_error
            return _Response({"data": records}, url, etag='"current"', modified="today")
        if url in files:
            served = files[url]
            if isinstance(served, Exception):
                raise served
            if isinstance(served, FileResponse):
                return served
            return FileResponse(served, url)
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
    # A real page is HTML with a version container and a rule-set container;
    # the fragment supplies the chapter the combination table is read from.
    page = _rule_set_page(
        spec_id, version, rule_set_id, f"Rules for {gene}", body=identity + chapter
    )
    return {
        page_url: page,
        assertion_url: f"{spec_id} version {version}\nSynthetic public assertion method",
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
    _patch(
        monkeypatch,
        [record],
        {"GN094": detail},
        pages=pages,
        files=serve_page_material(page, "1532496151", page_url, "1.3"),
    )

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
    files = serve_page_material(page, rule_set_id, page_url, version)
    monkeypatch.setattr(
        "tooluniverse.cspec_runtime.requests.get",
        lambda url, **_kwargs: (
            files[url]
            if url in files
            else _Response(
                None, url, text={page_url: page, assertion_url: assertion}[url]
            )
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
    files = serve_page_material(page, "1532496151", page_url, "1.3")
    monkeypatch.setattr(
        "tooluniverse.cspec_runtime.requests.get",
        lambda url, **_kwargs: (
            files[url]
            if url in files
            else _Response(
                None,
                url,
                text={page_url: page, assertion_url: json.dumps(assertion_payload)}[
                    url
                ],
            )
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


# --------------------------------------------------------------------------- #
# P0 (2026-12-01): scope of rule sets that carry no index-level gene binding.
#
# Live evidence of that day: the Released index holds exactly one such record,
# GN015 / "1.0" / rule set 135641398, whose version-bound page titles the rule
# set "Rules for Mitochondrial Genes". Its sibling GN014 (nuclear genes such as
# POLG) carries the identical VCEP label and also says "mitochondrial", so the
# scope signal must be the rule set's own title on the version-bound page --
# never a label, a keyword or an unversioned page.
# --------------------------------------------------------------------------- #
GN015_PAGE = "https://cspec.genome.network/cspec/ui/svi/doc/GN015?version=1.0"
GN015_PAGE_1_0_0 = "https://cspec.genome.network/cspec/ui/svi/doc/GN015?version=1.0.0"
MTDNA_TITLE = "Rules for Mitochondrial Genes"


def _rule_set_page(
    spec_id, version, rule_set_id, title, displayed_version=None, body=""
):
    """Minimal page mirroring the provider DOM the runtime binds to: one
    version container and one rule-set container whose panel title is the
    rule set's scope statement."""
    shown = version if displayed_version is None else displayed_version
    content = body or "Criteria &amp; Strength Specifications PVS1 PS1"
    return (
        '<html><body><div class="row prop-values">'
        '<span class="prop-value version col-xs-12">'
        '<span class="prop">Version</span> : '
        f'<span class="value">{shown}</span></span></div>'
        f'<div id="ruleSet-{rule_set_id}" class="panel panel-default ruleset">'
        '<div class="panel-heading"><h4 class="panel-title">'
        f'<a data-toggle="collapse" data-parent="#ruleSet-{rule_set_id}" '
        f'href="#panel-{rule_set_id}" data-cspec-ruleset="{rule_set_id}">'
        f'<span class="search-date-title title-text">{title} </span></a>'
        "</h4></div>"
        f'<div class="panel-collapse" id="panel-{rule_set_id}"><div class="panel-body">'
        f"{content}</div></div></div>"
        f'<div id="lhs-{spec_id}"></div></body></html>'
    )


def _gn015(version="1.0", rule_set_id="135641398"):
    return _record(
        spec_id="GN015",
        version=version,
        rule_set_id=rule_set_id,
        bound=False,
    )


def _gn003_pten():
    return _record(
        spec_id="GN003",
        gene="PTEN",
        version="3.2",
        rule_set_id="135640513",
        disease="MONDO:0017623",
    )


def _pten_pages():
    return _official_pages(
        spec_id="GN003",
        version="3.2",
        rule_set_id="135640513",
        gene="PTEN",
        disease="MONDO:0017623",
    )


def _pten_args(**extra):
    arguments = {"gene": "PTEN", "mondo_id": "MONDO:0017623", "inheritance_id": "AD"}
    arguments.update(extra)
    return arguments


def test_nuclear_gene_resolves_under_its_own_spec_and_records_verified_exclusion(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    pages = _pten_pages()
    pages[GN015_PAGE] = _rule_set_page("GN015", "1.0", "135641398", MTDNA_TITLE)
    details = {"GN003": _detail("GN003", "3.2", "135640513")}
    calls = _patch(monkeypatch, [_gn003_pten(), _gn015()], details, pages=pages)

    result = _tool().run(_pten_args())

    data = result["data"]
    assert data["resolution_status"] == "resolved", data
    assert (data["spec_id"], data["version"], data["rule_set_id"]) == (
        "GN003",
        "3.2",
        "135640513",
    )
    # The mtDNA-only rule set is accounted for, not applicable and not pending.
    assert data["candidates"] == []
    exclusion = data["scope_exclusions"][0]
    assert len(data["scope_exclusions"]) == 1
    assert exclusion["specification_id"] == "GN015"
    assert exclusion["version"] == "1.0"
    assert exclusion["rule_set_id"] == "135641398"
    assert exclusion["scope"] == "mitochondrial_reference_genome_genes"
    assert exclusion["scope_statement"] == MTDNA_TITLE
    assert exclusion["reason"] == "gene_not_in_rule_set_scope"
    verification = exclusion["verification"]
    assert verification["status"] == "verified"
    assert verification["page_url"] == GN015_PAGE
    assert verification["displayed_version"] == "1.0"
    assert len(verification["page_sha256"]) == 64
    assert calls.count(GN015_PAGE) == 1
    # The exclusion is part of the frozen, replayable material.
    snapshot = json.loads((tmp_path / f"{data['resolution_id']}.json").read_text())
    assert snapshot["public_material"]["scope_exclusions"] == data["scope_exclusions"]


def test_nuclear_gene_without_specification_is_generic_after_verified_exclusion(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    pages = {GN015_PAGE: _rule_set_page("GN015", "1.0", "135641398", MTDNA_TITLE)}
    _patch(monkeypatch, [_gn015()], pages=pages)

    result = _tool().run({"gene": "POLG"})

    data = result["data"]
    assert data["resolution_status"] == "no_applicable_spec", data
    assert data["combination_method"] == "tavtigian2020"
    assert [item["specification_id"] for item in data["scope_exclusions"]] == ["GN015"]
    assert data["scope_exclusions"][0]["verification"]["status"] == "verified"


@pytest.mark.parametrize(
    "index_version, detail_version, page_url, displayed",
    [
        ("1.0.0", "1.0.0", GN015_PAGE_1_0_0, "1.0.0"),
        (1.0, "1.0", GN015_PAGE, "1.0"),
    ],
    ids=["alternate-spelling", "numeric-index-version"],
)
def test_other_gn015_shapes_are_excluded_only_through_official_binding(
    monkeypatch, tmp_path, index_version, detail_version, page_url, displayed
):
    # Search leaves these shapes as candidates (the local pin is exact). The
    # resolver may still exclude them for a nuclear gene, but only after the
    # version-bound page displays that version and titles the rule set with
    # the registered scope statement.
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    pages = _pten_pages()
    pages[page_url] = _rule_set_page("GN015", displayed, "135641398", MTDNA_TITLE)
    gn015 = _gn015(version=index_version)
    details = {
        "GN003": _detail("GN003", "3.2", "135640513"),
        "GN015": _detail("GN015", detail_version, "135641398", genes=[]),
    }
    _patch(monkeypatch, [_gn003_pten(), gn015], details, pages=pages)

    result = _tool().run(_pten_args())

    data = result["data"]
    assert data["resolution_status"] == "resolved", data
    assert data["spec_id"] == "GN003"
    exclusion = data["scope_exclusions"][0]
    assert exclusion["version"] == displayed
    assert exclusion["verification"]["page_url"] == page_url
    assert exclusion["verification"]["displayed_version"] == displayed


def test_unregistered_scope_title_leaves_the_candidate_unresolved(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    pages = _pten_pages()
    pages[GN015_PAGE_1_0_0] = _rule_set_page(
        "GN015", "1.0.0", "135641398", "Rules for Mitochondrial and Nuclear Genes"
    )
    details = {
        "GN003": _detail("GN003", "3.2", "135640513"),
        "GN015": _detail("GN015", "1.0.0", "135641398", genes=[]),
    }
    _patch(monkeypatch, [_gn003_pten(), _gn015("1.0.0")], details, pages=pages)

    result = _tool().run(_pten_args())

    data = result["data"]
    assert data["resolution_status"] == "unresolved"
    assert "GN015" in data["reason"]
    assert "scope" in data["reason"]
    assert [item["specification_id"] for item in data["candidates"]] == ["GN015"]
    assert data.get("scope_exclusions", []) == []


def test_page_version_must_equal_the_requested_version(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    pages = _pten_pages()
    # The 1.0.0 address answers with a page that displays 1.0: not bound.
    pages[GN015_PAGE_1_0_0] = _rule_set_page(
        "GN015", "1.0.0", "135641398", MTDNA_TITLE, displayed_version="1.0"
    )
    details = {
        "GN003": _detail("GN003", "3.2", "135640513"),
        "GN015": _detail("GN015", "1.0.0", "135641398", genes=[]),
    }
    _patch(monkeypatch, [_gn003_pten(), _gn015("1.0.0")], details, pages=pages)

    result = _tool().run(_pten_args())

    data = result["data"]
    assert data["resolution_status"] == "unresolved"
    assert "version" in data["reason"]
    assert data.get("scope_exclusions", []) == []


def test_mt_dna_gene_keeps_gn015_as_an_in_scope_candidate(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    pages = {GN015_PAGE: _rule_set_page("GN015", "1.0", "135641398", MTDNA_TITLE)}
    detail = _detail("GN015", "1.0", "135641398", genes=[])
    _patch(monkeypatch, [_gn015()], {"GN015": detail}, pages=pages)

    result = _tool().run(
        {"gene": "MT-ND1", "mondo_id": "MONDO:0005338", "inheritance_id": "AD"}
    )

    data = result["data"]
    assert data["resolution_status"] == "unresolved"
    assert data.get("scope_exclusions", []) == []
    candidate = data["candidates"][0]
    assert candidate["specification_id"] == "GN015"
    assert candidate["rule_set_scope"] == {
        "scope": "mitochondrial_reference_genome_genes",
        "scope_statement": MTDNA_TITLE,
        "page_url": GN015_PAGE,
    }


def test_pinned_exclusion_contradicted_by_the_version_bound_page_fails_closed(
    monkeypatch, tmp_path
):
    # The local pin still filtered GN015 at search time, but the page bound to
    # version 1.0 no longer carries the registered title: the pin is stale and
    # the gene may not fall back to generic rules on it.
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    pages = {
        GN015_PAGE: _rule_set_page("GN015", "1.0", "135641398", "Rules for All Genes")
    }
    _patch(monkeypatch, [_gn015()], pages=pages)

    result = _tool().run({"gene": "MYOC"})

    data = result["data"]
    assert data["resolution_status"] == "unresolved"
    assert "GN015" in data["reason"]
    assert data.get("scope_exclusions", []) == []


def test_pinned_exclusion_with_unreachable_page_is_disclosed_not_hidden(
    monkeypatch, tmp_path
):
    # The exact pinned identity was verified against frozen evidence; a page
    # that cannot be fetched now is disclosed on the exclusion instead of
    # silently passing as freshly verified.
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    calls = []

    def routed(url, **_kwargs):
        calls.append(url)
        if url == GN015_PAGE:
            raise requests.exceptions.Timeout("scope page timeout")
        return _Response({"data": [_gn015()]}, url, etag='"current"')

    monkeypatch.setattr("tooluniverse.clingen_tool.requests.get", routed)

    result = _tool().run({"gene": "MYOC"})

    data = result["data"]
    assert data["resolution_status"] == "no_applicable_spec", data
    exclusion = data["scope_exclusions"][0]
    assert exclusion["verification"]["status"] == "page_unavailable"
    assert "Timeout" in exclusion["verification"]["error"]
    assert calls.count(GN015_PAGE) == 1


def test_non_pinned_shape_with_unreachable_page_stays_unresolved(monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    detail = _detail("GN015", "1.0.0", "135641398", genes=[])

    def routed(url, **_kwargs):
        if url == GN015_PAGE_1_0_0:
            raise requests.exceptions.Timeout("scope page timeout")
        if url.endswith("/cspec/api/svis"):
            return _Response({"data": [_gn015("1.0.0")]}, url)
        return _Response(detail, url)

    monkeypatch.setattr("tooluniverse.clingen_tool.requests.get", routed)

    result = _tool().run({"gene": "MYOC"})

    data = result["data"]
    assert data["resolution_status"] == "unresolved"
    assert "GN015" in data["reason"]
    assert data.get("scope_exclusions", []) == []


def test_nuclear_sibling_document_is_not_mitochondrial_scope(monkeypatch, tmp_path):
    # GN014 shares GN015's VCEP label and mentions mitochondria, but its POLG
    # rule set is titled "Rules for POLG" and is a nuclear document. POLG keeps
    # GN014 as its own candidate; GN015 is excluded.
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    gn014 = _record(
        spec_id="GN014",
        gene="POLG",
        version="1.0",
        rule_set_id="135641175",
        disease="MONDO:0044970",
        bound=False,
    )
    gn014["ruleSets"][0]["genes"] = [
        {"@type": "Gene", "label": "POLG", "diseases": [{"label": "MONDO:0044970"}]}
    ]
    gn014_page = "https://cspec.genome.network/cspec/ui/svi/doc/GN014?version=1.0"
    pages = {
        GN015_PAGE: _rule_set_page("GN015", "1.0", "135641398", MTDNA_TITLE),
        gn014_page: _rule_set_page("GN014", "1.0", "135641175", "Rules for POLG"),
    }
    details = {
        "GN014": _detail("GN014", "1.0", "135641175", genes=[]),
    }
    _patch(monkeypatch, [gn014, _gn015()], details, pages=pages)

    result = _tool().run(
        {"gene": "POLG", "mondo_id": "MONDO:0044970", "inheritance_id": "AR"}
    )

    data = result["data"]
    assert data["resolution_status"] == "unresolved"
    assert [item["specification_id"] for item in data["candidates"]] == ["GN014"]
    assert data["reason"]
    assert "scene" not in data["reason"]
    assert [item["specification_id"] for item in data["scope_exclusions"]] == ["GN015"]


def test_gene_bound_to_another_disease_or_mode_reports_the_bound_scenes(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    details = {"GN003": _detail("GN003", "3.2", "135640513")}
    _patch(monkeypatch, [_gn003_pten()], details, pages=_pten_pages())

    other_disease = _tool().run(
        _pten_args(mondo_id="MONDO:0000001", inheritance_id="HP:0000007")
    )["data"]
    assert other_disease["resolution_status"] == "unresolved"
    assert "different disease or mode" in other_disease["reason"]
    assert other_disease["reason"].endswith("(MONDO:0000001, inheritance HP:0000007)")
    bound = other_disease["bound_scenes"][0]
    assert bound["specification_id"] == "GN003"
    assert bound["diseases"] == [
        {"mondo_id": "MONDO:0017623", "inheritance": ["Autosomal dominant inheritance"]}
    ]

    wrong_mode = _tool().run(_pten_args(inheritance_id="AR"))["data"]
    assert wrong_mode["resolution_status"] == "unresolved"
    assert "different disease or mode" in wrong_mode["reason"]


# --------------------------------------------------------------------------- #
# Real provider bytes: the scope reading is bound to the markup the registry
# actually serves, not only to the synthetic page above.
# --------------------------------------------------------------------------- #
_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "cspec"


def _fixture(name):
    return (_FIXTURES / name).read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# P0 (2026-12-01): the combination method follows the official panel the
# rule set's page carries, not the specification's name. GN019's verified
# point material is still built by its pinned builder.
# --------------------------------------------------------------------------- #
GN019_PAGE_URL = "https://cspec.genome.network/cspec/ui/svi/doc/GN019?version=2.1"


def _official_material_for(monkeypatch, spec_id, version, rule_set_id, page, page_url):
    assertion_url = "https://cspec.example/public/assertion-method"
    assertion = _fixture("GN019-assertion.json")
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
        "gene": "MYOC",
        "mondo_id": "MONDO:0005338",
        "inheritance_id": "HP:0000006",
        "criterion": None,
    }
    return _official_material(
        _tool(),
        entry,
        {"rule_set_id": rule_set_id},
        scene,
        verify_scope=False,
        page_text=page,
    )


def test_official_panel_is_read_from_the_rule_set_container():
    from tooluniverse.cspec_combination import official_combination_panel

    assert (
        official_combination_panel(_fixture("GN019-2.1.html"), "635003681") == "points"
    )
    assert (
        official_combination_panel(_fixture("GN003-3.2.html"), "135640513") == "table"
    )
    assert (
        official_combination_panel(_fixture("GN094-1.3.html"), "1532496151") == "table"
    )
    assert official_combination_panel(_fixture("GN015-1.0.html"), "135641398") is None
    assert (
        official_combination_panel(_fixture("GN003_page_fragment.txt"), "135640513")
        is None
    )
    # Another rule set's panel is not this rule set's.
    assert official_combination_panel(_fixture("GN019-2.1.html"), "135640513") is None


def test_gn019_point_method_is_selected_because_its_page_carries_the_point_panel(
    monkeypatch,
):
    material, error = _official_material_for(
        monkeypatch,
        "GN019",
        "2.1",
        "635003681",
        _fixture("GN019-2.1.html"),
        GN019_PAGE_URL,
    )

    assert error is None, error
    assert material["combination"]["method"] == "gn019_point_v1"
    assert material["combination"]["rule_set_id"] == "635003681"


def test_a_point_panel_under_another_identity_is_refused_not_scored_generically(
    monkeypatch,
):
    # The same point table relabelled as another specification: the panel
    # selects the point method, whose verified builder refuses the identity.
    # It is never handed to the generic combination-table reader.
    page = (
        _fixture("GN019-2.1.html")
        .replace("GN019", "GN778")
        .replace("635003681", "777001")
        .replace('<span class="value">2.1</span>', '<span class="value">7.7</span>')
    )
    url = "https://cspec.genome.network/cspec/ui/svi/doc/GN778?version=7.7"
    assertion = json.loads(_fixture("GN019-assertion.json"))
    assertion["data"]["entContent"]["version"] = "7.7"
    assertion["data"]["entContent"]["namespace"] = "GN778"
    assertion["data"]["entId"] = "GN778"
    assertion_url = "https://cspec.example/public/assertion-method"
    monkeypatch.setattr(
        "tooluniverse.cspec_runtime.requests.get",
        lambda u, **_kwargs: _Response(
            None, u, text={url: page, assertion_url: json.dumps(assertion)}[u]
        ),
    )
    entry = {
        "specification_id": "GN778",
        "version": "7.7",
        "url": url.split("?")[0],
        "assertion_method_url": assertion_url,
        "specification": {},
    }
    scene = {
        "gene": "MYOC",
        "mondo_id": "MONDO:0005338",
        "inheritance_id": "HP:0000006",
        "criterion": None,
    }

    material, error = _official_material(
        _tool(),
        entry,
        {"rule_set_id": "777001"},
        scene,
        verify_scope=False,
        page_text=page,
    )

    assert material is None
    assert "official point method is pinned to GN019/2.1/635003681" in error


def test_a_rule_set_with_both_panels_cannot_select_a_method():
    from tooluniverse.cspec_combination import official_combination_panel

    page = (
        '<html><body><div id="ruleSet-777001">'
        '<div id="point-rules-panel-777001"></div>'
        '<div id="rules-combinations-panel-777001"></div>'
        "</div></body></html>"
    )

    assert official_combination_panel(page, "777001") == "both"


# --------------------------------------------------------------------------- #
# Found by the live check of 2026-12-01.
# --------------------------------------------------------------------------- #
def test_unresolved_receipt_names_candidates_without_embedding_their_detail(
    monkeypatch, tmp_path
):
    # GN014's API detail is ~220 KB (four rule sets x 28 criteria). A receipt
    # that has to say "this specification cannot yet be executed" should name
    # the specification and its rule sets, not carry its whole detail.
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    gn014 = _record(
        spec_id="GN014",
        gene="POLG",
        version="1.0",
        rule_set_id="135641175",
        disease="MONDO:0044970",
    )
    del gn014["ruleSets"][0]["genes"][0]["diseases"][0]["modeOfInheritance"]
    detail = _detail("GN014", "1.0", "135641175")
    detail["label"] = "Synthetic nuclear specification"
    detail["lastUpdated"] = "2020-04-30"
    detail["ruleSets"][0]["genes"] = [
        {"@type": "Gene", "label": "POLG", "diseases": [{"label": "MONDO:0044970"}]}
    ]
    _patch(monkeypatch, [gn014], {"GN014": detail})

    data = _tool().run(
        {"gene": "POLG", "mondo_id": "MONDO:0044970", "inheritance_id": "AR"}
    )["data"]

    assert data["resolution_status"] == "unresolved"
    candidate = data["candidates"][0]
    assert candidate["specification_id"] == "GN014"
    assert candidate["rule_sets"] == [{"rule_set_id": "135641175", "genes": ["POLG"]}]
    assert candidate["criterion_count"] == 1  # the synthetic detail defines PM2 only
    assert candidate["specification"] == {
        "label": "Synthetic nuclear specification",
        "cspecStatus": "Released",
        "lastUpdated": "2020-04-30",
    }
    assert "criterion_modifications" not in candidate
    assert len(json.dumps(data)) < 4000


def test_rule_set_with_criteria_but_no_official_combination_panel_says_so(
    monkeypatch, tmp_path
):
    # GN014 and GN015 (2020) publish criterion specifications and no table
    # for combining them. The reason must name that gap, not a missing
    # chapter the page never claimed to have.
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    gn014 = _record(
        spec_id="GN014",
        gene="POLG",
        version="1.0",
        rule_set_id="135641175",
        disease="MONDO:0044970",
        inheritance="Autosomal recessive inheritance",
    )
    page_url = "https://cspec.genome.network/cspec/ui/svi/doc/GN014?version=1.0"
    page = _rule_set_page(
        "GN014",
        "1.0",
        "135641175",
        "Rules for POLG",
        body=(
            "<table><tr class='criteria-code child' data-cspec-cc-label='PVS1'>"
            "<td><div class='cc-item instructions-to-use'>VCEP Specifications: "
            "Applied per PVS1 flowsheet.</div></td></tr></table>"
        ),
    )
    _patch(
        monkeypatch,
        [gn014],
        {"GN014": _detail("GN014", "1.0", "135641175")},
        pages={
            page_url: page,
            "https://cspec.example/public/assertion-method": (
                "GN014 version 1.0\nSynthetic public assertion method"
            ),
        },
    )

    data = _tool().run(
        {"gene": "POLG", "mondo_id": "MONDO:0044970", "inheritance_id": "AR"}
    )["data"]

    assert data["resolution_status"] == "unresolved"
    assert (
        "neither a Rules for Combining Criteria chapter nor a point table"
        in data["reason"]
    )
    assert "no combination method can be derived" in data["reason"]


@pytest.mark.parametrize(
    "arguments, expected",
    [
        (
            {"gene": "MYOC", "disease": "MONDO:0005338", "inheritance": "AD"},
            [
                "pass disease as mondo_id (an exact MONDO id)",
                "pass inheritance as inheritance_id",
            ],
        ),
        (
            {"gene": "MYOC", "disease_id": "MONDO:0005338", "moi": "AD"},
            [
                "pass disease_id as mondo_id (an exact MONDO id)",
                "pass moi as inheritance_id",
            ],
        ),
        (
            {"gene": "MYOC", "variant_context": {"disease": "MONDO:0005338"}},
            ["pass variant_context as gene, mondo_id and inheritance_id"],
        ),
    ],
)
def test_misnamed_scene_arguments_are_reported_instead_of_dropped(
    monkeypatch, tmp_path, arguments, expected
):
    """A dropped `disease` would resolve a gene-only scene whose receipt cannot
    bind the calculator; the request is refused before anything is read."""
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    calls = _patch(monkeypatch, [_record()], pages=_official_pages(version="2.1"))

    result = _tool().run(arguments)

    assert result["status"] == "error"
    assert "ClinGen_resolve_cspec has no argument" in result["error"]
    for fragment in expected:
        assert fragment in result["error"]
    assert (
        "gene, mondo_id, inheritance_id, criterion and snapshot_id" in result["error"]
    )
    assert calls == []


def test_the_same_scene_under_the_resolvers_own_names_still_resolves(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    _patch(monkeypatch, [_record()], pages=_official_pages(version="2.1"))

    result = _tool().run(
        {"gene": "MYOC", "mondo_id": "MONDO:0005338", "inheritance_id": "AD"}
    )

    assert result["data"]["resolution_status"] == "resolved"
