"""Referenced rule material (Files & Images) of a CSpec rule set, offline.

Pages and the decision tree are real public registry bytes (ClinGen CSpec,
captured 2026-12-01 and earlier); every other document is synthetic. No test
reaches the network.
"""

import hashlib
import json
from pathlib import Path

import pytest
import requests

from tooluniverse.clingen_tool import (
    _MTDNA_ONLY_SCOPE,
    _MTDNA_REFERENCE_GENOME_GENES,
    ClinGenTool,
)
from tooluniverse.cspec_material import (
    MAX_ATTACHMENT_BYTES,
    attachment_material_status,
    attachment_report,
    describe_document,
    discover_attachments,
    fetch_attachment,
    resolve_attachments,
    sniff_media,
    trusted_file_url,
    _pdf_date,
)
from tooluniverse.cspec_runtime import _cache_dir, load_cspec_snapshot, resolve_cspec

from helpers.cspec_fixtures import (
    FIXTURE_DIR,
    FileResponse,
    api_detail,
    attachment_block,
    index_record,
    router,
    serve_page_material,
    tiny_pdf,
    tiny_png,
)

pytestmark = pytest.mark.unit

GN003_PAGE_URL = "https://cspec.genome.network/cspec/ui/svi/doc/GN003?version=3.2"
PDF_URL = (
    "https://cspec.genome.network/cspec/File/id/"
    "def954a2-8224-4670-a67a-270b191af1d5/data"
)
GN003_PDF_SHA256 = "534f526de8d90be2dc1fbe3317f11c4c214387b42c51bcdb2a79f825ab052a21"
ASSERTION_URL = "https://cspec.example/public/assertion-method"
SCENE = {"gene": "PTEN", "mondo_id": "MONDO:0017623", "inheritance_id": "AD"}


def _page(name):
    return (FIXTURE_DIR / name).read_text(encoding="utf-8")


def _real_pdf():
    return (FIXTURE_DIR / "PVS1_DecisionTree_PTEN.pdf").read_bytes()


def _tool():
    return ClinGenTool(
        {"name": "ClinGen_resolve_cspec", "fields": {"operation": "resolve_cspec"}}
    )


def _gn003_pages(page=None, assertion=None):
    return {
        GN003_PAGE_URL: page if page is not None else _page("GN003-3.2.html"),
        ASSERTION_URL: assertion
        if assertion is not None
        else _page("GN003-assertion.json"),
    }


def _real_files(**overrides):
    files = serve_page_material(
        _page("GN003-3.2.html"), "135640513", GN003_PAGE_URL, "3.2"
    )
    files[PDF_URL] = FileResponse(
        _real_pdf(), PDF_URL, filename="PVS1_DecisionTree_PTEN.pdf"
    )
    files.update(overrides)
    return files


def _resolve(monkeypatch, tmp_path, files, records=None, details=None, pages=None):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    calls = []
    monkeypatch.setattr(
        "requests.get",
        router(
            records or [index_record()],
            details or {"GN003": api_detail("GN003", "3.2", "135640513")},
            pages or _gn003_pages(),
            files,
            calls,
        ),
    )
    return _tool().run(SCENE), calls


# --------------------------------------------------------------------------- #
# Discovery on real pages
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "name, rule_set_id, files, images",
    [
        (
            "GN003-3.2.html",
            "135640513",
            ["PVS1_DecisionTree"],
            [
                "RULES FOR COMBINING CRITERIA FOR CLASSIFICATION",
                "PTEN Phenotype Scoring for Pediatric Patients",
                "Cleveland Clinic score",
                "BLOSUM matrix",
            ],
        ),
        (
            "GN094-1.3.html",
            "1532496151",
            [
                "Approved Functional Studies",
                "Pilot Variants",
                "Case Level Inheritance Flowchart",
            ],
            [
                "PS4 Scoring",
                "PVS1 Decision Tree",
                "BS2 Scoring",
                "BP5/BP2 Scoring",
                "PS2/PM6 Scoring",
            ],
        ),
        ("GN019-2.1.html", "635003681", [], ["Table 3"]),
        ("GN015-1.0.html", "135641398", [], []),
    ],
)
def test_real_pages_reference_material_under_their_own_rule_set(
    name, rule_set_id, files, images
):
    items, error = discover_attachments(
        _page(name), rule_set_id, "https://cspec.genome.network/x", "1.0"
    )

    assert error is None
    assert [item["label"] for item in items if item["kind"] == "file"] == files
    assert [item["label"] for item in items if item["kind"] == "image"] == images
    for item in items:
        assert item["required"] is (item["kind"] == "file")
        assert trusted_file_url(item["url"]) is None


def _with_panel(body, rule_set_id="135640513"):
    return (
        "<html><body>"
        f'<div id="ruleSet-{rule_set_id}"><div class="panel-title">'
        '<span class="title-text">Rules for PTEN</span></div></div>'
        f'<a href="#files-panel-{rule_set_id}" data-cspec-ruleset="{rule_set_id}">'
        "Files &amp; Images</a>"
        f'<div id="files-panel-{rule_set_id}"><div id="files">{body}</div></div>'
        "</body></html>"
    )


def _item(label, url, image=False):
    if image:
        return f'<div class="image-file-item"><span class="file-label">{label}</span><img src="{url}"/></div>'
    return (
        f'<div class="image-file-item"><span class="file-label">{label}:</span>'
        f'<a class="ref-link" href="{url}">download</a></div>'
    )


def test_rule_set_without_a_files_panel_references_nothing():
    page = (
        '<html><body><div id="ruleSet-135640513"><div class="panel-title">'
        '<span class="title-text">Rules for PTEN</span></div></div></body></html>'
    )
    items, error = discover_attachments(page, "135640513", "https://x", "3.2")

    assert (items, error) == ([], None)


@pytest.mark.parametrize(
    "page, token",
    [
        ("Rules for PTEN\nVersion : 3.2", "no markup"),
        ("<html><body></body></html>", "no single rule-set container"),
        (
            "<html><body>"
            '<div id="ruleSet-135640513"><div class="panel-title">'
            '<span class="title-text">Rules for PTEN</span></div></div>'
            '<div id="files-panel-135640513"></div>'
            '<div id="files-panel-135640513"></div>'
            "</body></html>",
            "duplicate Files & Images panels",
        ),
        (
            _with_panel(
                _item("Tree", "https://files.example.org/cspec/File/id/a/data")
            ),
            "official ClinGen CSpec host",
        ),
        (
            _with_panel(
                _item("Tree", "http://cspec.genome.network/cspec/File/id/a/data")
            ),
            "HTTPS",
        ),
        (
            _with_panel(_item("Tree", "https://cspec.genome.network/other/id/a/data")),
            "outside the CSpec file area",
        ),
        (
            '<html><body><a href="#files-panel-135640513" data-cspec-ruleset="135640513">'
            'Files</a><div id="ruleSet-135640513"></div></body></html>',
            "no panel to read",
        ),
        (
            _with_panel(
                '<div class="image-file-item"><span class="file-label">X</span></div>'
            ),
            "links nothing",
        ),
        (
            _with_panel(
                '<div class="image-file-item"><a class="ref-link" href="'
                + PDF_URL
                + '"></a></div>'
            ),
            "no label",
        ),
    ],
)
def test_discovery_refuses_pages_that_cannot_show_what_is_referenced(page, token):
    items, error = discover_attachments(page, "135640513", GN003_PAGE_URL, "3.2")

    assert items is None
    assert token in error


def test_one_rule_sets_panel_does_not_expose_another_rule_sets_files():
    page = _with_panel(_item("Tree", PDF_URL), rule_set_id="111")
    page += _with_panel(
        _item("Other", PDF_URL.replace("def954a2", "aaaa1111")), rule_set_id="222"
    )

    items, error = discover_attachments(page, "111", GN003_PAGE_URL, "3.2")

    assert error is None
    assert [item["label"] for item in items] == ["Tree"]


# --------------------------------------------------------------------------- #
# Describing bytes
# --------------------------------------------------------------------------- #
def test_real_decision_tree_is_described_by_content_apart_from_its_page():
    item = {
        "label": "PVS1_DecisionTree",
        "kind": "file",
        "required": True,
        "url": PDF_URL,
        "status": "linked_not_fetched",
        "page_version": "3.2",
        "linked_from": GN003_PAGE_URL,
    }

    record, error = describe_document(
        item, _real_pdf(), "application/octet-stream", "PVS1_DecisionTree_PTEN.pdf", 200
    )

    assert error is None
    assert record["status"] == "verified"
    assert record["media_type"] == "application/pdf"
    assert record["bytes"] == 122417
    assert record["sha256"] == GN003_PDF_SHA256
    assert record["filename"] == "PVS1_DecisionTree_PTEN.pdf"
    # The page's version and the document's own version are two reports.
    assert record["page_version"] == "3.2"
    assert record["linked_from"] == GN003_PAGE_URL
    assert record["document_version"] is None
    assert record["document_version_status"] == "unstated_in_document"
    assert record["document_metadata"]["creation_date"] == "2023-03-15T20:48:01Z"
    assert record["text_status"] == "extracted"
    assert "p.D375 (c.1121)" in record["text"]


@pytest.mark.parametrize(
    "data, declared, token",
    [
        (b"", "application/pdf", "empty"),
        (b"<html>maintenance</html>", "application/pdf", "not a recognised PDF"),
        (tiny_pdf(), "image/png", "does not match the document bytes"),
    ],
)
def test_bytes_that_are_not_the_declared_document_are_refused(data, declared, token):
    item = {"label": "doc", "kind": "file", "required": True, "url": PDF_URL}

    record, error = describe_document(item, data, declared)

    assert record is None
    assert token in error


def test_damaged_pdf_keeps_its_hash_and_reports_that_it_was_not_parsed():
    data = tiny_pdf()[:120]
    item = {"label": "doc", "kind": "file", "required": True, "url": PDF_URL}

    record, error = describe_document(item, data, "application/octet-stream")

    assert error is None
    assert record["sha256"] == hashlib.sha256(data).hexdigest()
    assert record["text_status"] == "unparsed"
    assert "parse_error" in record


def test_text_is_bounded_in_the_snapshot_record():
    item = {"label": "img", "kind": "image", "required": False, "url": PDF_URL}
    record, _ = describe_document(item, tiny_png(), "image/png")

    assert record["media_type"] == "image/png"
    assert record["text_status"] == "not_text"
    assert "text" not in record


@pytest.mark.parametrize(
    "value, expected",
    [
        ("D:20230315204801Z00'00'", "2023-03-15T20:48:01Z"),
        ("D:20230316044801+08'00'", "2023-03-15T20:48:01Z"),
        ("D:20230315204801-05'00'", "2023-03-15T20:48:01Z".replace("20:48", "…")),
        ("D:20230315204801", "2023-03-15T20:48:01Z"),
        ("not a date", None),
        ("D:20231340999999", None),
        (None, None),
    ],
)
def test_pdf_dates_become_utc_instants_or_nothing(value, expected):
    if expected == "2023-03-15T…:01Z":
        expected = "2023-03-16T01:48:01Z"
    assert _pdf_date(value) == expected


def test_media_is_read_from_bytes_not_from_names():
    assert sniff_media(b"%PDF-1.7\n%") == "application/pdf"
    assert sniff_media(tiny_png()) == "image/png"
    assert sniff_media(b"\xff\xd8\xff\xe0") == "image/jpeg"
    assert sniff_media(b"PK\x03\x04") is None


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #
def _fake_get(response=None, error=None, final_url=None):
    calls = []

    def get(url, **kwargs):
        calls.append((url, kwargs))
        if error is not None:
            raise error
        if final_url is not None:
            response.url = final_url
        return response

    return get, calls


def test_fetch_streams_bounded_bytes_and_records_the_provider_headers(monkeypatch):
    data = tiny_pdf()
    response = FileResponse(data, PDF_URL, filename="doc.pdf")
    get, calls = _fake_get(response)
    monkeypatch.setattr("requests.get", get)
    item = {"label": "doc", "kind": "file", "required": True, "url": PDF_URL}

    record, error = fetch_attachment(_tool(), item)

    assert error is None
    assert record["sha256"] == hashlib.sha256(data).hexdigest()
    assert record["filename"] == "doc.pdf"
    assert record["http_status"] == 200
    url, kwargs = calls[0]
    assert url == PDF_URL
    assert kwargs["stream"] is True
    assert kwargs["timeout"] == _tool().timeout


@pytest.mark.parametrize(
    "response, error, final_url, token",
    [
        (None, requests.exceptions.Timeout("slow"), None, "Timeout"),
        (
            FileResponse(b"x", PDF_URL, declared_length=MAX_ATTACHMENT_BYTES + 1),
            None,
            None,
            "byte bound",
        ),
        (
            FileResponse(b"%PDF-" + b"0" * 100, PDF_URL),
            None,
            "https://evil.example/cspec/File/id/a/data",
            "redirect left the official provider",
        ),
        (FileResponse(b"", PDF_URL), None, None, "empty"),
    ],
)
def test_fetch_refuses_what_is_not_a_bounded_official_document(
    monkeypatch, response, error, final_url, token
):
    get, _calls = _fake_get(response, error, final_url)
    monkeypatch.setattr("requests.get", get)
    item = {"label": "doc", "kind": "file", "required": True, "url": PDF_URL}

    record, fetch_error = fetch_attachment(_tool(), item)

    assert record is None
    assert token in fetch_error


def test_fetch_stops_reading_once_the_byte_bound_is_exceeded(monkeypatch):
    class Oversized(FileResponse):
        def iter_content(self, chunk_size):
            for _ in range(4):
                yield b"%PDF-" + b"0" * 1000

    get, _calls = _fake_get(Oversized(b"", PDF_URL))
    monkeypatch.setattr("requests.get", get)
    item = {"label": "doc", "kind": "file", "required": True, "url": PDF_URL}

    record, error = fetch_attachment(_tool(), item, max_bytes=2000)

    assert record is None
    assert "exceeds" in error


def test_trusted_file_addresses():
    assert trusted_file_url(PDF_URL) is None
    assert (
        trusted_file_url("https://cspec.clinicalgenome.org/cspec/File/id/a/data")
        is None
    )
    assert trusted_file_url("https://user:pw@cspec.genome.network/cspec/File/id/a/data")
    assert trusted_file_url("") and trusted_file_url(None) and trusted_file_url(7)


# --------------------------------------------------------------------------- #
# Resolver: material is verified before a rule set is frozen
# --------------------------------------------------------------------------- #
def test_resolver_freezes_verified_attachments_and_replays_them(monkeypatch, tmp_path):
    result, calls = _resolve(monkeypatch, tmp_path, _real_files())
    data = result["data"]

    assert data["resolution_status"] == "resolved", data
    document = next(a for a in data["attachments"] if a["kind"] == "file")
    assert document["label"] == "PVS1_DecisionTree"
    assert document["sha256"] == GN003_PDF_SHA256
    assert document["page_version"] == "3.2"
    assert document["document_version"] is None
    assert "text" not in document  # the short receipt stays short
    images = [a for a in data["attachments"] if a["kind"] == "image"]
    assert len(images) == 4
    assert all(image["status"] == "verified" for image in images)
    assert data["attachment_material"] == {
        "version": 1,
        "rule_set_id": "135640513",
        "coverage": "files_panel",
        "referenced": 5,
        "required": 1,
        "verified": 5,
        "unavailable_images": 0,
    }
    assert calls.count(PDF_URL) == 1

    snapshot = load_cspec_snapshot(data["resolution_id"], tmp_path)
    stored = snapshot["public_material"]["attachments"][0]
    assert stored["sha256"] == GN003_PDF_SHA256
    assert "p.D375 (c.1121)" in stored["text"]
    assert (
        snapshot["public_material"]["attachment_material"]
        == data["attachment_material"]
    )
    assert attachment_material_status(snapshot["public_material"]) == ("verified", None)

    # Historical replay is offline and carries the same material.
    def no_network(_url, **_kwargs):
        raise AssertionError("replay must be offline")

    monkeypatch.setattr("requests.get", no_network)
    replay = _tool().run(dict(SCENE, snapshot_id=data["resolution_id"]))["data"]
    assert replay["historical"] is True
    assert replay["attachments"] == data["attachments"]
    replayed = load_cspec_snapshot(replay["resolution_id"], tmp_path)
    assert replayed["public_material"]["attachments"] == stored or (
        replayed["public_material"]["attachments"][0]["sha256"] == GN003_PDF_SHA256
    )


def test_api_declared_attachments_are_fetched_through_the_same_bounded_path(
    monkeypatch, tmp_path
):
    detail = api_detail("GN003", "3.2", "135640513")
    detail["attachments"] = [PDF_URL.replace("def954a2", "bbbb2222")]
    extra = PDF_URL.replace("def954a2", "bbbb2222")
    files = _real_files(**{extra: tiny_pdf()})

    result, calls = _resolve(monkeypatch, tmp_path, files, details={"GN003": detail})

    data = result["data"]
    assert data["resolution_status"] == "resolved", data
    assert calls.count(extra) == 1
    assert any(a["label"] == "API attachment" for a in data["attachments"])


@pytest.mark.parametrize(
    "failure, token",
    [
        ("transport", "Timeout"),
        ("http", "HTTPError"),
        ("wrong_media", "not a recognised PDF"),
        ("declared_mismatch", "does not match the document bytes"),
        ("declared_oversize", "byte bound"),
        ("empty", "empty"),
        ("redirect", "redirect left the official provider"),
    ],
)
def test_unavailable_required_document_leaves_the_resolution_unresolved(
    monkeypatch, tmp_path, failure, token
):
    if failure == "transport":
        bad = requests.exceptions.Timeout("file timeout")
    elif failure == "http":
        bad = requests.exceptions.HTTPError("HTTPError 503")
    elif failure == "wrong_media":
        bad = FileResponse(b"<html>maintenance</html>", PDF_URL, "application/pdf")
    elif failure == "declared_mismatch":
        bad = FileResponse(tiny_pdf(), PDF_URL, "image/png")
    elif failure == "declared_oversize":
        bad = FileResponse(b"%PDF-", PDF_URL, declared_length=MAX_ATTACHMENT_BYTES + 1)
    elif failure == "empty":
        bad = FileResponse(b"", PDF_URL)
    else:
        bad = FileResponse(tiny_pdf(), "https://evil.example/cspec/File/id/a/data")

    result, _calls = _resolve(monkeypatch, tmp_path, _real_files(**{PDF_URL: bad}))

    data = result["data"]
    assert data["resolution_status"] == "unresolved"
    assert "PVS1_DecisionTree" in data["reason"]
    assert token in data["reason"]
    # Nothing was frozen for a rule set whose material could not be verified.
    assert list(tmp_path.iterdir()) == []


def test_reference_outside_the_provider_is_refused_before_any_request(
    monkeypatch, tmp_path
):
    page = _page("GN003-3.2.html").replace(
        "https://cspec.genome.network/cspec/File/id/",
        "https://files.example.org/cspec/File/id/",
    )

    result, calls = _resolve(monkeypatch, tmp_path, {}, pages=_gn003_pages(page))

    data = result["data"]
    assert data["resolution_status"] == "unresolved"
    assert "official ClinGen CSpec host" in data["reason"]
    assert not any("files.example.org" in url for url in calls)


def test_an_image_that_cannot_be_fetched_is_disclosed_and_never_blocks(
    monkeypatch, tmp_path
):
    page = _page("GN003-3.2.html")
    image_urls = [
        item["url"]
        for item in discover_attachments(page, "135640513", GN003_PAGE_URL, "3.2")[0]
        if item["kind"] == "image"
    ]
    overrides = {
        url: requests.exceptions.Timeout("image timeout") for url in image_urls
    }

    result, _calls = _resolve(monkeypatch, tmp_path, _real_files(**overrides))

    data = result["data"]
    assert data["resolution_status"] == "resolved", data
    assert data["attachment_material"]["unavailable_images"] == 4
    images = [a for a in data["attachments"] if a["kind"] == "image"]
    assert all(image["status"] == "unavailable" for image in images)
    assert all("Timeout" in image["error"] for image in images)


def test_the_same_document_linked_from_another_page_version_keeps_both_versions(
    monkeypatch, tmp_path
):
    # The provider links the same decision tree from the 3.1.0 page. It is
    # reported under the page that links it and is never relabelled "3.1.0".
    page = _page("GN003-3.2.html").replace(
        '<span class="value">3.2</span>', '<span class="value">3.1.0</span>'
    )
    assertion = json.loads(_page("GN003-assertion.json"))
    assertion["data"]["entContent"]["version"] = "3.1.0"
    url_31 = GN003_PAGE_URL.replace("version=3.2", "version=3.1.0")
    record = index_record(version="3.1.0")
    files = serve_page_material(page, "135640513", url_31, "3.1.0")
    files[PDF_URL] = FileResponse(_real_pdf(), PDF_URL)

    result, _calls = _resolve(
        monkeypatch,
        tmp_path,
        files,
        records=[record],
        details={"GN003": api_detail("GN003", "3.1.0", "135640513")},
        pages={url_31: page, ASSERTION_URL: json.dumps(assertion)},
    )

    data = result["data"]
    assert data["resolution_status"] == "resolved", data
    assert data["version"] == "3.1.0"
    document = next(a for a in data["attachments"] if a["kind"] == "file")
    assert document["page_version"] == "3.1.0"
    assert document["sha256"] == GN003_PDF_SHA256
    assert document["document_version"] is None
    assert document["document_metadata"]["creation_date"] == "2023-03-15T20:48:01Z"


def test_a_text_rendering_cannot_show_what_is_referenced(monkeypatch, tmp_path):
    # The text rendering is what a page reader returns for the same page: the
    # combination table is still readable, the Files & Images panel is not.
    result, _calls = _resolve(
        monkeypatch,
        tmp_path,
        {},
        pages=_gn003_pages(_page("GN003_page_fragment.txt")),
    )

    data = result["data"]
    assert data["resolution_status"] == "unresolved"
    assert "referenced rule material cannot be verified" in data["reason"]
    assert "no markup" in data["reason"]


def test_attachment_status_of_a_snapshot():
    assert attachment_material_status({})[0] == "absent"
    verified = attachment_block(
        _page("GN003-3.2.html"), "135640513", GN003_PAGE_URL, "3.2"
    )
    material = dict(verified, attachments=verified["attachments"])
    assert attachment_material_status(material) == ("verified", None)

    broken = json.loads(json.dumps(material))
    broken["attachments"][0]["status"] = "linked_not_fetched"
    status, detail = attachment_material_status(broken)
    assert status == "unverified"
    assert "PVS1_DecisionTree" in detail


def test_report_counts_required_verified_and_unavailable_material():
    report = attachment_report(
        "rs",
        [
            {"required": True, "status": "verified"},
            {"required": False, "status": "verified"},
            {"required": False, "status": "unavailable"},
        ],
    )

    assert (report["referenced"], report["required"], report["verified"]) == (3, 1, 2)
    assert report["unavailable_images"] == 1


def test_scope_helper_still_sees_the_mtdna_pin():
    # Guards the resolver's contract with the search-time pin while the
    # material work proceeds around it.
    assert _MTDNA_ONLY_SCOPE["scope_statement"] == "Rules for Mitochondrial Genes"
    assert "MT-ND1" in _MTDNA_REFERENCE_GENOME_GENES
    assert callable(resolve_cspec) and callable(_cache_dir)


# --------------------------------------------------------------------------- #
# Found by the live check of 2026-12-01: the registry declares a JPEG as
# "image/jpg", a common alias of "image/jpeg".
# --------------------------------------------------------------------------- #
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64


@pytest.mark.parametrize(
    "declared, media",
    [
        ("image/jpg", "image/jpeg"),
        ("image/jpeg", "image/jpeg"),
        ("image/pjpeg", "image/jpeg"),
        ("application/x-pdf", "application/pdf"),
        ("binary/octet-stream", "application/pdf"),
    ],
)
def test_declared_media_aliases_are_not_mismatches(declared, media):
    data = JPEG if media == "image/jpeg" else tiny_pdf()
    record, error = describe_document(
        {"label": "doc", "kind": "file", "required": True, "url": PDF_URL},
        data,
        declared,
    )

    assert error is None, error
    assert record["media_type"] == media


@pytest.mark.parametrize(
    "declared, data",
    [("image/png", JPEG), ("application/pdf", JPEG), ("image/jpeg", tiny_png())],
)
def test_a_real_media_mismatch_is_still_refused(declared, data):
    record, error = describe_document(
        {"label": "doc", "kind": "file", "required": True, "url": PDF_URL},
        data,
        declared,
    )

    assert record is None
    assert "does not match the document bytes" in error
