"""A resolution receipt travels between processes, and is never trusted for
what it says about itself.

P1-8/9/10 (2026-12-14). A ``resolution_id`` is content-addressed but only
meaningful to a process that can read the snapshot directory it was written
to (measured 2026-12-11: ``cspec_resolution_unavailable: unknown CSpec
snapshot_id`` for an id another process had just produced).
``ClinGen_resolve_cspec(include_receipt=true)`` therefore returns the stored
snapshot as portable JSON under ``data.resolution_receipt``, and
``cspec_runtime.import_cspec_receipt(receipt)`` hands a calculator back a
snapshot of the same shape ``load_cspec_snapshot`` returns.

A receipt proves integrity, not origin: whoever holds one can recompute its
hash. Import verifies the hash, scene, identity, version and method, then
confirms the receipt through a trusted source and returns that source's
snapshot, never the imported object:

* a snapshot already in the local directory under the same content id;
* otherwise the scene is resolved again against the current index and the
  two content ids are compared.

A receipt that is damaged, historical, forged, superseded by a change to the
specification or the index, or that cannot be confirmed right now, is refused
with a named reason. No test reaches the network.
"""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import jsonschema
import pytest

from helpers.cspec_resolver_scene import (
    SCENE,
    Scene,
    certificate_expired,
    index_record,
    tls_eof,
)
from tooluniverse import cspec_runtime as runtime
from tooluniverse.clingen_tool import ClinGenTool
from tooluniverse.cspec_runtime import load_cspec_snapshot

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
CATALOG = ROOT / "src" / "tooluniverse" / "data" / "clingen_tools.json"
FORMAT = "tooluniverse.cspec.resolution_receipt"
SETTINGS = (
    "TOOLUNIVERSE_CSPEC_RUNTIME_DIR",
    "TOOLUNIVERSE_CACHE_DIR",
    "XDG_CACHE_HOME",
)
SNAPSHOT_KEYS = (
    "resolution_id",
    "material_sha256",
    "scene",
    "response",
    "public_material",
)


def _tool():
    return ClinGenTool(
        {"name": "ClinGen_resolve_cspec", "fields": {"operation": "resolve_cspec"}}
    )


@pytest.fixture
def clock(monkeypatch):
    """Replace the retry policy's sleep and jitter; yields the waits made."""
    from tooluniverse import cspec_failures

    waits = []
    monkeypatch.setattr(cspec_failures, "sleep", waits.append)
    monkeypatch.setattr(cspec_failures, "_jitter", lambda: 0.0)
    return waits


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _resolve(monkeypatch, directory, scene=None, **extra):
    """Resolve the scene into ``directory``; returns (result, receipt, scene).

    The receipt is ``None`` unless the resolver returned one.
    """
    scene = scene or Scene()
    for name in SETTINGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(directory))
    monkeypatch.setattr("requests.get", scene.get)
    result = _tool().run(dict(SCENE, **extra))
    return result, result.get("data", {}).get("resolution_receipt"), scene


def _use(monkeypatch, directory, scene):
    """Point this process at ``directory`` and serve ``scene``."""
    for name in SETTINGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(directory))
    monkeypatch.setattr("requests.get", scene.get)
    directory.mkdir(parents=True, exist_ok=True)


def _reader(tmp_path, monkeypatch, scene):
    """An empty second directory that shares nothing with the writer."""
    reader = tmp_path / "reader"
    _use(monkeypatch, reader, scene)
    return reader


def _refuse(receipt, **options):
    """Import a receipt that must be refused; returns the error."""
    with pytest.raises(ValueError) as caught:
        runtime.import_cspec_receipt(receipt, **options)
    error = caught.value
    assert isinstance(error, runtime.CspecReceiptError)
    assert not isinstance(error, OSError)
    assert error.degraded is True
    assert error.code
    return error


def _rebind(receipt, mutate):
    """Change the rule material and recompute the hash and id to match.

    This is what a forgery looks like: a receipt whose hash is correct for the
    content it carries, so the hash alone cannot tell it from the real one.
    """
    forged = json.loads(json.dumps(receipt))
    mutate(forged["public_material"])
    digest = hashlib.sha256(
        _canonical(forged["public_material"]).encode("utf-8")
    ).hexdigest()
    forged["material_sha256"] = digest
    forged["resolution_id"] = f"cspec_{digest}"
    forged["response"]["resolution_id"] = forged["resolution_id"]
    forged["response"]["material_sha256"] = digest
    return forged


# --------------------------------------------------------------------------- #
# Export
# --------------------------------------------------------------------------- #
def test_without_the_flag_a_response_carries_no_receipt(monkeypatch, tmp_path):
    result, receipt, _scene = _resolve(monkeypatch, tmp_path)

    assert result["data"]["resolution_status"] == "resolved"
    assert receipt is None
    assert "resolution_receipt" not in result["data"]
    assert "degraded" not in result["data"]


def test_include_receipt_adds_the_stored_snapshot_and_changes_nothing_else(
    monkeypatch, tmp_path
):
    plain, _receipt, _scene = _resolve(monkeypatch, tmp_path)
    with_receipt, receipt, _scene = _resolve(
        monkeypatch, tmp_path, include_receipt=True
    )

    data = with_receipt["data"]
    assert data["resolution_id"] == plain["data"]["resolution_id"]
    assert set(data) - set(plain["data"]) == {"resolution_receipt"}
    skip = {"resolution_receipt", "snapshot_reused"}
    assert {k: v for k, v in data.items() if k not in skip} == {
        k: v for k, v in plain["data"].items() if k not in skip
    }
    # The receipt is the snapshot exactly as the directory holds it.
    stored = json.loads((tmp_path / f"{data['resolution_id']}.json").read_text())
    assert receipt == {
        "receipt_format": FORMAT,
        "receipt_version": 1,
        **stored,
    }
    assert receipt["resolution_id"] == data["resolution_id"]
    assert receipt["material_sha256"] == data["material_sha256"]
    assert set(receipt) == {"receipt_format", "receipt_version", *SNAPSHOT_KEYS}
    assert "patient" not in json.dumps(receipt)
    # Portable: indistinguishable after any JSON round trip.
    assert json.loads(json.dumps(receipt)) == receipt
    assert runtime.export_cspec_receipt(data["resolution_id"]) == receipt


@pytest.mark.parametrize(
    "value",
    ["yes", "1", 1, 0, [], {}],
    ids=["yes", "1-text", "1", "0", "list", "object"],
)
def test_include_receipt_refuses_anything_but_true_or_false(
    monkeypatch, tmp_path, value
):
    scene = Scene()
    for name in SETTINGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr("requests.get", scene.get)

    result = _tool().run(dict(SCENE, include_receipt=value))

    assert result["status"] == "error"
    assert "include_receipt" in result["error"]
    assert "data" not in result
    assert scene.calls == []


@pytest.mark.parametrize("value", [False, None, "false", "FALSE"])
def test_include_receipt_off_leaves_the_response_as_it_was(
    monkeypatch, tmp_path, value
):
    result, receipt, _scene = _resolve(monkeypatch, tmp_path, include_receipt=value)

    assert result["data"]["resolution_status"] == "resolved"
    assert receipt is None
    assert "resolution_receipt" not in result["data"]


@pytest.mark.parametrize("value", [True, "true", " True "])
def test_include_receipt_accepts_the_boolean_and_its_json_spelling(
    monkeypatch, tmp_path, value
):
    result, receipt, _scene = _resolve(monkeypatch, tmp_path, include_receipt=value)

    assert result["data"]["resolution_status"] == "resolved"
    assert isinstance(receipt, dict)
    assert receipt["receipt_format"] == FORMAT


def test_a_receipt_exported_from_a_reused_snapshot_is_the_same_receipt(
    monkeypatch, tmp_path
):
    _first, first, _scene = _resolve(monkeypatch, tmp_path, include_receipt=True)
    second, again, _scene = _resolve(monkeypatch, tmp_path, include_receipt=True)

    assert second["data"]["snapshot_reused"] is True
    assert again == first
    assert runtime.import_cspec_receipt(again, tool=_tool()) == load_cspec_snapshot(
        again["resolution_id"]
    )


def test_an_expanded_criterion_receipt_is_its_own_resolution(monkeypatch, tmp_path):
    _short, short, _scene = _resolve(monkeypatch, tmp_path, include_receipt=True)
    expanded, receipt, _scene = _resolve(
        monkeypatch, tmp_path, include_receipt=True, criterion="PM2"
    )

    assert expanded["data"]["criteria"][0]["criterion"] == "PM2"
    assert receipt["resolution_id"] != short["resolution_id"]
    snapshot = runtime.import_cspec_receipt(receipt, tool=_tool())
    assert snapshot["scene"]["criterion"] == "PM2"
    assert snapshot["response"]["criteria"][0]["criterion"] == "PM2"


def test_a_no_applicable_spec_receipt_is_exported_and_imported_the_same_way(
    monkeypatch, tmp_path
):
    other_gene = index_record(spec_id="GNBRCA")
    other_gene["ruleSets"][0]["genes"][0]["label"] = "BRCA1"
    scene = Scene(records=[other_gene])
    result, receipt, _scene = _resolve(
        monkeypatch, tmp_path / "writer", scene=scene, include_receipt=True
    )
    assert result["data"]["resolution_status"] == "no_applicable_spec"
    assert receipt["response"]["resolution_status"] == "no_applicable_spec"

    reader = _reader(tmp_path, monkeypatch, Scene(records=[other_gene]))
    snapshot = runtime.import_cspec_receipt(json.dumps(receipt), tool=_tool())

    assert snapshot["response"]["resolution_status"] == "no_applicable_spec"
    assert snapshot["response"]["combination_method"] == "tavtigian2020"
    assert (reader / f"{receipt['resolution_id']}.json").is_file()


def test_a_historical_replay_exports_no_receipt(monkeypatch, tmp_path):
    _current, receipt, _scene = _resolve(monkeypatch, tmp_path, include_receipt=True)

    replay, historical_receipt, _scene = _resolve(
        monkeypatch,
        tmp_path,
        include_receipt=True,
        snapshot_id=receipt["resolution_id"],
    )

    data = replay["data"]
    assert data["historical"] is True
    assert data["resolution_status"] == "resolved"
    assert historical_receipt is None
    assert data["resolution_receipt"] is None


# --------------------------------------------------------------------------- #
# Import: what is returned
# --------------------------------------------------------------------------- #
def test_an_imported_receipt_is_replaced_by_the_trusted_snapshot(monkeypatch, tmp_path):
    """The returned object is the local one, even in fields the hash skips."""
    _result, receipt, _scene = _resolve(monkeypatch, tmp_path, include_receipt=True)
    handed_over = json.loads(json.dumps(receipt))
    # `response` fields the content hash does not cover, altered on the way in.
    handed_over["response"]["criteria"] = [{"criterion": "PVS1", "text": "forged"}]
    handed_over["response"]["criterion_count"] = 99

    snapshot = runtime.import_cspec_receipt(handed_over, tool=_tool())

    trusted = load_cspec_snapshot(receipt["resolution_id"])
    assert snapshot == trusted
    assert snapshot is not handed_over
    assert "criteria" not in snapshot["response"]
    assert snapshot["response"]["criterion_count"] == 1
    assert snapshot["public_material"] == trusted["public_material"]
    assert snapshot["public_material"] is not handed_over["public_material"]
    assert set(snapshot) == set(SNAPSHOT_KEYS)


def test_a_receipt_this_process_never_stored_is_reconfirmed_against_the_index(
    monkeypatch, tmp_path
):
    scene = Scene()
    _result, receipt, _scene = _resolve(
        monkeypatch, tmp_path / "writer", scene=scene, include_receipt=True
    )
    reader = _reader(tmp_path, monkeypatch, scene)
    with pytest.raises(FileNotFoundError):
        load_cspec_snapshot(receipt["resolution_id"])
    scene.calls.clear()

    snapshot = runtime.import_cspec_receipt(receipt, tool=_tool())

    assert snapshot == json.loads(
        (reader / f"{receipt['resolution_id']}.json").read_text()
    )
    assert snapshot["resolution_id"] == receipt["resolution_id"]
    assert load_cspec_snapshot(receipt["resolution_id"]) == snapshot
    # The scene was resolved again from the index, over HTTPS only.
    assert len(scene.index_calls()) == 1
    assert all(url.startswith("https://") for url, _kwargs in scene.calls)


def test_a_local_copy_means_no_request_at_all(monkeypatch, tmp_path):
    _result, receipt, scene = _resolve(monkeypatch, tmp_path, include_receipt=True)
    scene.calls.clear()

    snapshot = runtime.import_cspec_receipt(json.dumps(receipt), tool=_tool())

    assert snapshot["resolution_id"] == receipt["resolution_id"]
    assert scene.calls == []


# --------------------------------------------------------------------------- #
# Import: refused
# --------------------------------------------------------------------------- #
DAMAGED = [
    (
        "rule-text",
        lambda r: r["public_material"]["scene"].__setitem__("gene", "BRCA1"),
        "material_sha256",
    ),
    (
        "declared-hash",
        lambda r: r.__setitem__("material_sha256", "0" * 64),
        "material_sha256",
    ),
    ("scene", lambda r: r["scene"].__setitem__("gene", "BRCA1"), "scene"),
    (
        "response-scene",
        lambda r: r["response"]["scene"].__setitem__("mondo_id", "MONDO:0000001"),
        "scene",
    ),
    ("version", lambda r: r["response"].__setitem__("version", "9.9"), "identity"),
    (
        "specification-id",
        lambda r: r["response"].__setitem__("spec_id", "GN003"),
        "identity",
    ),
    (
        "rule-set-id",
        lambda r: r["response"].__setitem__("rule_set_id", "1"),
        "identity",
    ),
    (
        "method",
        lambda r: r["response"].__setitem__("combination_method", "tavtigian2020"),
        "combination_method",
    ),
    (
        "status",
        lambda r: r["response"].__setitem__("resolution_status", "no_applicable_spec"),
        "resolution_status",
    ),
    (
        "resolution-id",
        lambda r: r.__setitem__("resolution_id", "cspec_" + "0" * 64),
        "resolution_id",
    ),
    (
        "historical-label",
        lambda r: r["response"].__setitem__("historical", True),
        "historical",
    ),
    (
        "replay-origin",
        lambda r: r["response"].__setitem__("replayed_from", "cspec_" + "1" * 64),
        "historical",
    ),
]


@pytest.mark.parametrize(
    "mutate, fragment", [row[1:] for row in DAMAGED], ids=[row[0] for row in DAMAGED]
)
def test_a_damaged_receipt_is_refused_before_anything_is_trusted(
    monkeypatch, tmp_path, mutate, fragment
):
    _result, receipt, scene = _resolve(
        monkeypatch, tmp_path / "writer", scene=Scene(), include_receipt=True
    )
    mutate(receipt)
    reader = _reader(tmp_path, monkeypatch, scene)
    scene.calls.clear()

    error = _refuse(receipt, tool=_tool())

    assert error.code == "receipt_tampered"
    assert fragment in str(error)
    # Integrity is checked on the receipt alone: no request, nothing stored.
    assert scene.calls == []
    assert list(reader.iterdir()) == []


MALFORMED = [
    ("not-json", "{not json"),
    ("not-an-object", [1, 2, 3]),
    ("null", None),
    ("a-number", 7),
    ("other-format", lambda r: r.__setitem__("receipt_format", "something.else")),
    ("a-bare-snapshot", lambda r: r.pop("receipt_format")),
    ("future-version", lambda r: r.__setitem__("receipt_version", 2)),
    ("no-version", lambda r: r.pop("receipt_version")),
    ("no-material", lambda r: r.pop("public_material")),
    ("no-response", lambda r: r.pop("response")),
    ("unknown-field", lambda r: r.__setitem__("note", "added on the way")),
]


@pytest.mark.parametrize(
    "damage", [row[1] for row in MALFORMED], ids=[row[0] for row in MALFORMED]
)
def test_a_receipt_that_is_not_a_receipt_is_refused(monkeypatch, tmp_path, damage):
    _result, receipt, scene = _resolve(
        monkeypatch, tmp_path / "writer", scene=Scene(), include_receipt=True
    )
    handed_over = damage(receipt) if callable(damage) else damage
    reader = _reader(tmp_path, monkeypatch, scene)
    scene.calls.clear()

    error = _refuse(handed_over, tool=_tool())

    assert error.code == "receipt_malformed"
    assert scene.calls == []
    assert list(reader.iterdir()) == []


def test_a_forged_receipt_with_a_correct_hash_for_its_own_content_is_refused(
    monkeypatch, tmp_path
):
    scene = Scene()
    _result, receipt, _scene = _resolve(
        monkeypatch, tmp_path / "writer", scene=scene, include_receipt=True
    )
    forged = _rebind(
        receipt,
        lambda material: material["specification"]["ruleSets"][0]["criteriaCodes"][
            0
        ].__setitem__("description", "Forged rule text"),
    )
    # Self-consistent: the hash is right for what it carries.
    assert (
        forged["resolution_id"]
        == "cspec_"
        + hashlib.sha256(
            _canonical(forged["public_material"]).encode("utf-8")
        ).hexdigest()
    )
    reader = _reader(tmp_path, monkeypatch, scene)
    scene.calls.clear()

    error = _refuse(forged, tool=_tool())

    assert error.code == "receipt_superseded"
    assert error.detail["current_resolution_id"] == receipt["resolution_id"]
    assert receipt["resolution_id"] in str(error)
    assert forged["resolution_id"] in str(error)
    assert "forged" in str(error).lower()
    # The forged material never reaches the trusted directory.
    assert not (reader / f"{forged['resolution_id']}.json").exists()
    assert [item.name for item in reader.iterdir()] == [
        f"{receipt['resolution_id']}.json"
    ]
    assert len(scene.index_calls()) == 1


def test_a_receipt_the_index_has_moved_past_is_refused_and_the_current_one_named(
    monkeypatch, tmp_path
):
    scene = Scene()
    _result, receipt, _scene = _resolve(
        monkeypatch, tmp_path / "writer", scene=scene, include_receipt=True
    )
    moved = Scene(version="2.2")
    _result, current, _scene = _resolve(
        monkeypatch, tmp_path / "current", scene=moved, include_receipt=True
    )
    assert current["response"]["version"] == "2.2"
    reader = _reader(tmp_path, monkeypatch, moved)

    error = _refuse(receipt, tool=_tool())

    assert error.code == "receipt_superseded"
    assert error.detail["current_resolution_id"] == current["resolution_id"]
    assert error.detail["current_resolution_status"] == "resolved"
    assert error.detail["current_version"] == "2.2"
    assert "2.2" in str(error)
    assert not (reader / f"{receipt['resolution_id']}.json").exists()


def test_a_scene_the_index_no_longer_resolves_refuses_the_receipt(
    monkeypatch, tmp_path
):
    scene = Scene()
    _result, receipt, _scene = _resolve(
        monkeypatch, tmp_path / "writer", scene=scene, include_receipt=True
    )
    # A second specification now binds the same scene: the resolver stops.
    ambiguous = Scene(records=[index_record(), index_record(spec_id="GNOTHER")])
    reader = _reader(tmp_path, monkeypatch, ambiguous)

    error = _refuse(receipt, tool=_tool())

    assert error.code == "receipt_superseded"
    assert error.detail["current_resolution_status"] == "unresolved"
    assert "multiple rule sets" in error.detail["reason"]
    assert list(reader.iterdir()) == []


def test_a_historical_replay_receipt_is_refused(monkeypatch, tmp_path):
    directory = tmp_path / "writer"
    _result, receipt, _scene = _resolve(
        monkeypatch, directory, scene=Scene(), include_receipt=True
    )
    replay, _none, _scene = _resolve(
        monkeypatch, directory, scene=Scene(), snapshot_id=receipt["resolution_id"]
    )
    historical_id = replay["data"]["resolution_id"]
    assert replay["data"]["historical"] is True
    # The resolver exports no receipt for a replay, so this one is made by hand
    # from the replay snapshot the directory holds.
    historical = json.loads((directory / f"{historical_id}.json").read_text())
    assert historical["response"]["historical"] is True
    assert "historical_replay" in historical["public_material"]
    handed_over = {"receipt_format": FORMAT, "receipt_version": 1, **historical}

    error = _refuse(handed_over)

    assert error.code == "receipt_historical"
    assert "historical" in str(error).lower()
    assert "formal classification" in str(error)


# --------------------------------------------------------------------------- #
# Import: cannot be confirmed right now
# --------------------------------------------------------------------------- #
def _unavailable(receipt, **options):
    """Import a receipt that cannot be confirmed; returns the error."""
    with pytest.raises(OSError) as caught:
        runtime.import_cspec_receipt(receipt, **options)
    error = caught.value
    assert isinstance(error, runtime.CspecReceiptUnavailable)
    assert not isinstance(error, ValueError)
    assert error.degraded is True
    assert error.code
    return error


def test_an_index_that_cannot_be_reached_leaves_the_receipt_unavailable(
    monkeypatch, tmp_path, clock
):
    scene = Scene()
    _result, receipt, _scene = _resolve(
        monkeypatch, tmp_path / "writer", scene=scene, include_receipt=True
    )
    scene.index_replies = [tls_eof()] * 10
    reader = _reader(tmp_path, monkeypatch, scene)

    error = _unavailable(receipt, tool=_tool())

    assert error.code == "tls_eof"
    assert error.retryable is True
    assert error.retry == {
        "attempted": 3,
        "max_attempts": 3,
        "exhausted": True,
        "waited_seconds": 1.5,
        "backoff_seconds": [0.5, 1.0],
        "retry_after_seconds": 2.0,
    }
    assert "UNEXPECTED_EOF_WHILE_READING" in str(error)
    assert clock == [0.5, 1.0]
    assert list(reader.iterdir()) == []


def test_a_certificate_failure_leaves_the_receipt_unavailable_and_not_retryable(
    monkeypatch, tmp_path
):
    scene = Scene()
    _result, receipt, _scene = _resolve(
        monkeypatch, tmp_path / "writer", scene=scene, include_receipt=True
    )
    scene.index_replies = [certificate_expired()] * 10
    reader = _reader(tmp_path, monkeypatch, scene)
    scene.calls.clear()

    error = _unavailable(receipt, tool=_tool())

    assert error.code == "tls_error"
    assert error.retryable is False
    assert "CERTIFICATE_VERIFY_FAILED" in str(error)
    assert len(scene.index_calls()) == 1
    assert list(reader.iterdir()) == []


def test_a_store_that_cannot_be_written_leaves_the_receipt_unavailable(
    monkeypatch, tmp_path
):
    scene = Scene()
    _result, receipt, _scene = _resolve(
        monkeypatch, tmp_path / "writer", scene=scene, include_receipt=True
    )
    root = tmp_path / "cache"
    root.write_text("a file where the cache root should be")
    for name in SETTINGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TOOLUNIVERSE_CACHE_DIR", str(root))
    monkeypatch.setattr("requests.get", scene.get)

    error = _unavailable(receipt, tool=_tool())

    assert error.code == "cspec_cache_unwritable"
    assert error.retryable is False
    assert error.detail["path"] == str(root / "cspec_runtime")
    assert "TOOLUNIVERSE_CSPEC_RUNTIME_DIR" in str(error)


def test_a_local_snapshot_that_does_not_verify_is_unavailable_not_bypassed(
    monkeypatch, tmp_path
):
    directory = tmp_path / "writer"
    _result, receipt, _scene = _resolve(
        monkeypatch, directory, scene=Scene(), include_receipt=True
    )
    # The trusted directory holds a damaged file under this id.
    path = directory / f"{receipt['resolution_id']}.json"
    damaged = json.loads(path.read_text())
    damaged["public_material"]["scene"]["gene"] = "BRCA1"
    path.write_text(json.dumps(damaged))

    error = _unavailable(receipt, tool=_tool())

    assert error.code == "snapshot_unusable"
    assert "material_sha256" in str(error)


# --------------------------------------------------------------------------- #
# Two processes, two directories
# --------------------------------------------------------------------------- #
def _process(action, state, snapshot_dir, *index_failures):
    """One resolver step in a fresh interpreter with its own snapshot dir."""
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "src"), str(ROOT / "tests")])
    env["TOOLUNIVERSE_LIGHT_IMPORT"] = "1"
    env["TOOLUNIVERSE_CSPEC_RUNTIME_DIR"] = str(snapshot_dir)
    for name in ("TOOLUNIVERSE_CACHE_DIR", "XDG_CACHE_HOME"):
        env.pop(name, None)
    command = [sys.executable, "-m", "helpers.cspec_resolver_scene", action, str(state)]
    for name in index_failures:
        command += ["--index-failure", name]
    completed = subprocess.run(
        command, cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120
    )
    outcome = next(
        (
            json.loads(line)
            for line in reversed(completed.stdout.splitlines())
            if line[:1] == "{"
        ),
        None,
    )
    return completed, outcome


def test_two_processes_share_a_resolution_through_the_receipt(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    writer, reader = tmp_path / "first-process", tmp_path / "second-process"

    resolved, outcome = _process("resolve", state, writer)
    assert resolved.returncode == 0, resolved.stderr + resolved.stdout
    assert outcome["resolution_status"] == "resolved"
    assert outcome["has_receipt"] is True
    assert json.loads((state / "receipt.json").read_text())["receipt_format"] == FORMAT
    # The id alone is unknown to a process with another directory.
    loaded, alone = _process("load", state, reader)
    assert loaded.returncode == 1
    assert alone == {
        "action": "load",
        "loaded": False,
        "exception": "FileNotFoundError",
        "message": alone["message"],
    }
    assert str(reader) in alone["message"]

    imported, outcome = _process("import", state, reader)

    assert imported.returncode == 0, imported.stderr + imported.stdout
    assert outcome == {
        "action": "import",
        "imported": True,
        "resolution_id": outcome["resolution_id"],
        "spec_id": "GN094",
        "version": "2.1",
        "index_calls": 1,
    }
    assert (reader / f"{outcome['resolution_id']}.json").is_file()
    # From here on the second process uses the id alone, like any local one.
    reloaded, outcome = _process("load", state, reader)
    assert reloaded.returncode == 0, reloaded.stderr + reloaded.stdout
    assert outcome["loaded"] is True


def test_a_second_process_offline_cannot_import_a_receipt_it_never_stored(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    writer, reader = tmp_path / "first-process", tmp_path / "second-process"
    resolved, _outcome = _process("resolve", state, writer)
    assert resolved.returncode == 0, resolved.stderr + resolved.stdout

    refused, outcome = _process(
        "import", state, reader, "tls_eof", "tls_eof", "tls_eof"
    )

    assert refused.returncode == 2
    assert outcome["imported"] is False
    assert outcome["is_oserror"] is True
    assert outcome["is_valueerror"] is False
    assert outcome["code"] == "tls_eof"
    assert outcome["retryable"] is True
    assert not reader.exists() or list(reader.iterdir()) == []


def test_a_receipt_missing_combination_method_or_unnormalized_scene_is_refused(
    monkeypatch, tmp_path
):
    _result, receipt, scene = _resolve(
        monkeypatch, tmp_path / "writer", scene=Scene(), include_receipt=True
    )
    reader = _reader(tmp_path, monkeypatch, scene)
    scene.calls.clear()

    missing_method = json.loads(json.dumps(receipt))
    del missing_method["response"]["combination_method"]
    err_method = _refuse(missing_method, tool=_tool())
    assert err_method.code == "receipt_tampered"
    assert "combination_method" in str(err_method)

    unnormalized = _rebind(
        receipt,
        lambda material: material["scene"].__setitem__("gene", "myoc"),
    )
    unnormalized["scene"]["gene"] = "myoc"
    unnormalized["response"]["scene"]["gene"] = "myoc"
    err_scene = _refuse(unnormalized, tool=_tool())
    assert err_scene.code == "receipt_tampered"
    assert "scene" in str(err_scene)
    assert scene.calls == []
    assert list(reader.iterdir()) == []


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root writes into a read-only directory",
)
def test_a_read_only_directory_during_import_reconfirm_raises_cache_unwritable(
    monkeypatch, tmp_path
):
    scene = Scene()
    _result, receipt, _scene = _resolve(
        monkeypatch, tmp_path / "writer", scene=scene, include_receipt=True
    )
    readonly = tmp_path / "readonly"
    readonly.mkdir()
    readonly.chmod(0o500)
    try:
        _use(monkeypatch, readonly, scene)
        error = _unavailable(receipt, tool=_tool())
    finally:
        readonly.chmod(0o700)

    assert error.code == "cspec_cache_unwritable"
    assert error.retryable is False
    assert error.detail["path"] == str(readonly)
    assert error.detail["operation"] == "write"


# --------------------------------------------------------------------------- #
# The catalog says what the tool does
# --------------------------------------------------------------------------- #
def _entry():
    return next(
        item
        for item in json.loads(CATALOG.read_text())
        if item["name"] == "ClinGen_resolve_cspec"
    )


def test_the_catalog_declares_the_argument_and_every_new_field():
    from tooluniverse import cspec_failures

    entry = _entry()
    assert entry["parameter"]["properties"]["include_receipt"]["type"] == [
        "boolean",
        "null",
    ]
    assert entry["parameter"]["required"] == ["gene"]
    assert set(entry["parameter"]["properties"]) == {
        "gene",
        "mondo_id",
        "inheritance_id",
        "criterion",
        "snapshot_id",
        "include_receipt",
    }
    properties = entry["return_schema"]["properties"]
    assert {
        "resolution_receipt",
        "degraded",
        "retryable",
        "error_code",
        "retry",
        "guidance",
    } <= set(properties)
    # Every kind a lookup can fail with is one the catalog names.
    assert set(properties["error_code"]["enum"]) == set(cspec_failures.KINDS)
    assert "include_receipt" in entry["description"]
    for setting in SETTINGS:
        assert setting in entry["description"]
    assert "degraded" in entry["description"]


def test_every_payload_the_resolver_can_return_matches_its_declared_schema(
    monkeypatch, tmp_path, clock
):
    from helpers.cspec_resolver_scene import http_status

    schema = _entry()["return_schema"]
    # Two Released specifications bind the scene: the resolver stops.
    ambiguous = Scene(records=[index_record(), index_record(spec_id="GNOTHER")])
    unresolved, _receipt, _scene = _resolve(
        monkeypatch, tmp_path / "a", scene=ambiguous
    )
    rate_limited, _receipt, _scene = _resolve(
        monkeypatch, tmp_path / "b", scene=Scene(index_replies=[http_status(429)])
    )
    resolved, receipt, _scene = _resolve(
        monkeypatch, tmp_path / "c", scene=Scene(), include_receipt=True
    )
    replay, _none, _scene = _resolve(
        monkeypatch,
        tmp_path / "c",
        scene=Scene(),
        include_receipt=True,
        snapshot_id=receipt["resolution_id"],
    )
    payloads = [
        unresolved["data"],
        rate_limited["data"],
        resolved["data"],
        replay["data"],
    ]

    assert [payload["resolution_status"] for payload in payloads] == [
        "unresolved",
        "lookup_failed",
        "resolved",
        "resolved",
    ]
    assert payloads[2]["resolution_receipt"] == receipt
    assert replay["data"]["resolution_receipt"] is None

    for payload in payloads:
        jsonschema.validate(payload, schema)
