"""Black-box failover checks on independent callsets."""

import pytest
import requests
from tooluniverse import gnomad_range as remote
import test_gnomad_range as ranges

catalog = ranges.catalog
query = ranges.query

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("missing", [("genome",), ("exome",), ("genome", "exome")])
def test_bisection_only_for_affected_callsets(catalog, tmp_path, missing):
    expected = query(catalog)
    for cs in missing:
        (tmp_path / remote.index_name(cs)).unlink()
    data = query(catalog)
    for item, ref in zip(data["callsets"], expected["callsets"]):
        cs = item["callset"]
        assert item["row"] == ref["row"]
        assert item["observation_id"]
        attempt = data["source"]["attempts"][cs]
        if cs in missing:
            assert (
                attempt["path"] == "C" and attempt["fallback_reason"] == "index_missing"
            )
            assert item["source"]["method"] == "bgzf_bisection"
        else:
            assert attempt["path"] == "A"


@pytest.mark.parametrize("pos,an", [(1, None), (11719, 0), (55039909, 1413216)])
def test_temporary_index_unavailability(catalog, tmp_path, monkeypatch, pos, an):
    from pathlib import Path

    normal = Path.open

    def slow(path, *a, **kw):
        if path.name == remote.index_name("exome"):
            raise TimeoutError("unavailable")
        return normal(path, *a, **kw)

    monkeypatch.setattr(Path, "open", slow)
    data = query(catalog, pos=pos, callsets=["exome"])
    assert data["callsets"][0]["an"] == an
    trace = data["source"]["attempts"]["exome"]
    assert trace["fallback_reason"] == "index_timeout"
    assert trace.get("needs_review", False) is (not an)


@pytest.mark.parametrize(
    "error", ["generation", "range", "status", "truncation", "crc", "timeout", "limit"]
)
def test_fallback_errors_are_not_misses(catalog, tmp_path, monkeypatch, error):
    (tmp_path / remote.index_name("exome")).unlink()
    get = catalog.session.get

    def bad(*args, **kwargs):
        response = get(*args, **kwargs)
        if error == "generation":
            response.headers["x-goog-generation"] = "0"
        elif error == "range":
            response.headers["Content-Range"] = "bytes 0-1/2"
        elif error == "status":
            response.status_code = 200
        elif error == "limit":
            response.status_code = 429
        elif error == "truncation":
            response.body = response.body[:-1]
        elif error == "crc":
            response.body = response.body[:-36] + b"xxxx" + response.body[-32:]
        else:
            raise requests.Timeout()
        return response

    monkeypatch.setattr(catalog.session, "get", bad)
    entry = query(catalog, callsets=["exome"])["callsets"][0]
    assert entry["status"] in {"source_error", "transport_error"}
    assert entry["an"] is None and not entry["observation_id"]
