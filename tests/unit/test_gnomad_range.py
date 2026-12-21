"""Exercise the public Range path with fixture bytes, never a live endpoint."""

import hashlib
import io
import json
import re
from pathlib import Path

import jsonschema
import pytest
import requests

from helpers.gnomad_all_sites_fixture import fixture_lines, write_bgzf
from tooluniverse import gnomad_range as remote
from tooluniverse.gnomad_allele_number import gnomADGetSiteAlleleNumber

pytestmark = pytest.mark.unit


class Response:
    def __init__(self, callset, data, start, stop):
        self.status_code = 206
        self.headers = {
            "Content-Length": str(stop - start),
            "Content-Range": f"bytes {start}-{stop - 1}/{len(data)}",
            "x-goog-generation": remote.GENERATIONS[callset],
            "ETag": '"' + remote.OBJECTS[callset]["official_md5_hex"] + '"',
        }
        self.body = data[start:stop]

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def iter_content(self, _):
        assert self.status_code == 206, "must reject a full response before reading"
        yield self.body


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    monkeypatch.delenv("TOOLUNIVERSE_GNOMAD_ALL_SITES_DIR", raising=False)
    monkeypatch.setenv("TOOLUNIVERSE_GNOMAD_RANGE_INDEX_DIR", str(tmp_path))
    monkeypatch.setenv("TOOLUNIVERSE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path / "obs"))
    data = {}
    for cs, spec in remote.OBJECTS.items():
        raw = write_bgzf(fixture_lines(cs), tmp_path / spec["file"])
        monkeypatch.setitem(spec, "official_size_bytes", len(raw))
        monkeypatch.setitem(
            spec,
            "official_md5_hex",
            hashlib.md5(raw, usedforsecurity=False).hexdigest(),
        )
        index, sha = remote.build_index(io.BytesIO(raw), spec)
        assert sha == hashlib.sha256(raw).hexdigest()
        monkeypatch.setitem(remote.INDEX_DIGESTS, cs, hashlib.sha256(index).hexdigest())
        (tmp_path / remote.index_name(cs)).write_bytes(index)
        data[cs] = raw
    tool = gnomADGetSiteAlleleNumber({"name": "gnomad_get_site_allele_number"})

    def get(url, params, headers, **kwargs):
        cs = "exome" if "/exomes/" in url else "genome"
        assert params == {"generation": remote.GENERATIONS[cs]}
        assert kwargs["stream"] and not kwargs["allow_redirects"]
        start, end = map(
            int, re.fullmatch(r"bytes=(\d+)-(\d+)", headers["Range"]).groups()
        )
        return Response(cs, data[cs], start, end + 1)

    monkeypatch.setattr(tool.session, "get", get)
    return tool


def query(tool, **kw):
    return tool.run({"chrom": "1", "pos": 55039909, **kw})["data"]


def test_installed_index_identity():
    assert set(remote.INDEX_DIGESTS) == {"exome", "genome"}
    for cs, sha in remote.INDEX_DIGESTS.items():
        path = remote.INDEX_DIR / remote.index_name(cs)
        assert hashlib.sha256(path.read_bytes()).hexdigest() == sha


def test_cold_warm_and_refresh(catalog):
    data = query(catalog)
    assert [e["an"] for e in data["callsets"]] == [1413216, 152174]
    assert data["source"]["requests"] == 2
    warm = query(catalog)
    assert warm["source"]["requests"] == 0 and warm["source"]["cache_hits"] == 2
    for cs in ("exome", "genome"):
        assert data["source"]["attempts"][cs]["network_status"] == "received"
        assert warm["source"]["attempts"][cs]["network_status"] == "not_requested"
        assert warm["source"]["attempts"][cs]["cache_hits"] == 1
    assert data["observations"] == warm["observations"]
    assert query(catalog, refresh=True)["source"]["requests"] == 2
    config = json.loads(
        (Path(remote.__file__).parent / "data" / "gnomad_tools.json").read_text()
    )
    schema = next(
        x["return_schema"]
        for x in config
        if x["name"] == "gnomad_get_site_allele_number"
    )
    jsonschema.validate(data, schema)


@pytest.mark.parametrize(
    "failure",
    [
        "200",
        "429",
        "generation",
        "size",
        "etag",
        "range",
        "truncated",
        "corrupt",
        "timeout",
        "index",
        "cache",
    ],
)
def test_fault_does_not_fall_back_or_affect_other_callset(
    catalog, tmp_path, monkeypatch, failure
):
    get = catalog.session.get

    def broken(url, **kwargs):
        r = get(url, **kwargs)
        if "/exomes/" not in url:
            return r
        if failure in ("200", "429"):
            r.status_code = int(failure)
        if failure == "generation":
            r.headers["x-goog-generation"] = "changed"
        if failure == "size":
            r.headers["Content-Length"] = "100"
        if failure == "etag":
            r.headers["ETag"] = "unknown"
        if failure == "range":
            r.headers["Content-Range"] = "bytes 0-0/1"
        if failure == "truncated":
            r.body = r.body[:-1]
        if failure == "corrupt":
            r.body = b"x" + r.body[1:]
        if failure == "timeout":
            raise requests.Timeout()
        return r

    if failure == "index":
        (tmp_path / remote.index_name("exome")).write_bytes(b"tampered")
    if failure == "cache":
        query(catalog, callsets=["exome"])
        next((tmp_path / "cache").glob("**/exome/*/*")).write_bytes(b"not trusted")
    monkeypatch.setattr(catalog.session, "get", broken)
    data = query(catalog)
    a, b = data["callsets"]
    assert a["status"] in {"source_error", "transport_error"}
    assert a["an"] is None and a["observation_id"] is None
    assert b["an"] == 152174 and b["observation_id"]
    assert data["source"]["attempts"]["exome"]["path"] == "A"
    if failure == "429":
        assert a["reason"] == "rate_limited"


def test_builder_and_boundary_rows(tmp_path):
    lines = ["locus\tAN"] + [f"chr1:{i}\t{i % 17}" for i in range(1, 100001)]
    raw = write_bgzf(lines, tmp_path / "full", block_bytes=8000)
    spec = {
        **remote.OBJECTS["genome"],
        "official_size_bytes": len(raw),
        "official_md5_hex": hashlib.md5(raw, usedforsecurity=False).hexdigest(),
    }
    idx, _ = remote.build_index(io.BytesIO(raw), spec, group_bytes=16384)
    assert len(idx) > remote.RECORD.size

    def read(start, stop, digest):
        assert hashlib.sha256(raw[start:stop]).hexdigest() == digest
        return raw[start:stop]

    for _, pos, _, _ in remote.RECORD.iter_unpack(idx):
        for p in (pos - 1, pos, pos + 1, 100000, 100001):
            row = remote._indexed_row(read, idx, len(raw), spec["columns"], "chr1", p)
            assert (row["an"] if row else None) == (p % 17 if 0 < p <= 100000 else None)
    with pytest.raises(remote.AlleleNumberSourceError):
        remote.build_index(io.BytesIO(raw + b"junk"), spec)


def test_range_limits_no_false_miss(catalog, monkeypatch):
    monkeypatch.setattr(remote.RangeSource, "MAX_BYTES", 1)
    result = query(catalog)
    assert result["source"]["requests"] == 0
    assert all(
        e["reason"] == "range_budget_exhausted" and not e["observation_id"]
        for e in result["callsets"]
    )


def test_bound_remote_provenance(catalog):
    """Recompute identity against the actual catalog, not caller-supplied URLs."""
    from tooluniverse.gnomad_tool import GNOMAD_SELF_TEST_CACHE
    from test_gnomad_allele_number import NOT_FOUND, _Response

    key = (catalog.endpoint_url, "gnomad_r4", "GRCh38")
    GNOMAD_SELF_TEST_CACHE.store(key, {"passed": True})
    try:
        catalog.session.post = lambda *args, **kw: _Response(NOT_FOUND)
        obs = query(catalog, variant_id="1-55039909-T-C", callsets=["exome"])[
            "observations"
        ][0]
    finally:
        GNOMAD_SELF_TEST_CACHE.clear()
    assert remote.valid_remote_receipt(obs)
    for key in (
        "method",
        "generation",
        "source_url",
        "official_md5_hex",
        "size_bytes",
        "index_sha256",
        "provider",
    ):
        assert not remote.valid_remote_receipt(
            dict(obs, source={**obs["source"], key: "invalid"})
        )
    for key, value in [
        ("an", 42),
        ("chrom", "X"),
        ("pos", 1),
        ("locus", "chr1:1"),
        ("variant_id", "1-55039909-T-TA"),
    ]:
        assert not remote.valid_remote_receipt({**obs, key: value})


@pytest.mark.parametrize(
    "detail,retry",
    [("UNEXPECTED_EOF_WHILE_READING", True), ("CERTIFICATE_VERIFY_FAILED", False)],
)
def test_range_ssl_failure_is_bounded(catalog, monkeypatch, detail, retry):
    get = catalog.session.get

    def fail_once(*args, **kw):
        monkeypatch.setattr(catalog.session, "get", get)
        raise requests.exceptions.SSLError(detail)

    monkeypatch.setattr(catalog.session, "get", fail_once)
    monkeypatch.setattr(remote.time, "sleep", lambda _: None)
    data = query(catalog, callsets=["exome"])
    entry = data["callsets"][0]
    assert data["source"]["requests"] == (2 if retry else 1)
    assert entry["status"] == ("verified_positive_an" if retry else "transport_error")
