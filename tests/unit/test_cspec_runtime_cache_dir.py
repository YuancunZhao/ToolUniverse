"""Where CSpec snapshots live, and what a caller is told when that fails.

P1-8 (2026-12-14). The snapshot directory used to be
``~/.tooluniverse/cspec_runtime`` unless ``TOOLUNIVERSE_CSPEC_RUNTIME_DIR``
was set. Two defects followed (measured 2026-12-11):

* a venv or CLI sandbox that refuses writes to the home directory failed
  with a bare ``PermissionError`` out of ``ClinGen_resolve_cspec`` -- no
  ``status``, no path, no repair hint;
* a second entry point that resolved a different directory could not read
  the snapshot the first one had just written
  (``cspec_resolution_unavailable: unknown CSpec snapshot_id``).

The directory now follows one order in every entry point --
``TOOLUNIVERSE_CSPEC_RUNTIME_DIR``, ``TOOLUNIVERSE_CACHE_DIR/cspec_runtime``,
``XDG_CACHE_HOME/tooluniverse/cspec_runtime``, then
``~/.tooluniverse/cspec_runtime`` -- and a directory that cannot be used is
a structured failure. All tests are offline.
"""

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from helpers.cspec_resolver_scene import INDEX_URL, SCENE, Scene
from tooluniverse import cspec_runtime
from tooluniverse.clingen_tool import ClinGenTool
from tooluniverse.cspec_runtime import _cache_dir, load_cspec_snapshot

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
SETTINGS = (
    "TOOLUNIVERSE_CSPEC_RUNTIME_DIR",
    "TOOLUNIVERSE_CACHE_DIR",
    "XDG_CACHE_HOME",
)
# Where each setting places the snapshots, relative to the value it is given.
PLACEMENT = {
    "TOOLUNIVERSE_CSPEC_RUNTIME_DIR": "",
    "TOOLUNIVERSE_CACHE_DIR": "cspec_runtime",
    "XDG_CACHE_HOME": "tooluniverse/cspec_runtime",
}


def _tool():
    return ClinGenTool(
        {"name": "ClinGen_resolve_cspec", "fields": {"operation": "resolve_cspec"}}
    )


@pytest.fixture(autouse=True)
def home(monkeypatch, tmp_path):
    """No snapshot setting at all and a private HOME: the last default."""
    for name in SETTINGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return tmp_path / "home"


@pytest.fixture
def resolve(monkeypatch):
    """Serve the synthetic scene and run the resolver against it."""

    def run(**extra):
        scene = Scene()
        monkeypatch.setattr("requests.get", scene.get)
        return _tool().run(dict(SCENE, **extra)), scene

    return run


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


# --------------------------------------------------------------------------- #
# The order of precedence
# --------------------------------------------------------------------------- #
def test_with_nothing_set_the_snapshots_go_under_the_home_directory(home):
    directory, source = cspec_runtime._cache_location()

    assert directory == home / ".tooluniverse" / "cspec_runtime"
    assert source == "default"
    assert _cache_dir() == directory


@pytest.mark.parametrize(
    "layers, expected_source",
    [
        (["XDG_CACHE_HOME"], "XDG_CACHE_HOME"),
        (["TOOLUNIVERSE_CACHE_DIR"], "TOOLUNIVERSE_CACHE_DIR"),
        (["TOOLUNIVERSE_CSPEC_RUNTIME_DIR"], "TOOLUNIVERSE_CSPEC_RUNTIME_DIR"),
        (["XDG_CACHE_HOME", "TOOLUNIVERSE_CACHE_DIR"], "TOOLUNIVERSE_CACHE_DIR"),
        (
            [
                "XDG_CACHE_HOME",
                "TOOLUNIVERSE_CACHE_DIR",
                "TOOLUNIVERSE_CSPEC_RUNTIME_DIR",
            ],
            "TOOLUNIVERSE_CSPEC_RUNTIME_DIR",
        ),
        (
            ["TOOLUNIVERSE_CSPEC_RUNTIME_DIR", "XDG_CACHE_HOME"],
            "TOOLUNIVERSE_CSPEC_RUNTIME_DIR",
        ),
    ],
    ids=[
        "xdg-only",
        "cache-only",
        "cspec-only",
        "cache-over-xdg",
        "cspec-over-both",
        "cspec-set-first-still-wins",
    ],
)
def test_the_first_setting_in_the_order_decides(
    home, monkeypatch, tmp_path, layers, expected_source
):
    """Each setting is given its own root; only the winner's path is used."""
    for name in layers:
        monkeypatch.setenv(name, str(tmp_path / name.lower()))

    directory, source = cspec_runtime._cache_location()

    assert source == expected_source
    root = tmp_path / expected_source.lower()
    expected = root / PLACEMENT[expected_source] if PLACEMENT[expected_source] else root
    assert directory == expected


def test_a_blank_setting_is_not_a_directory(home, monkeypatch, tmp_path):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", "   ")
    monkeypatch.setenv("TOOLUNIVERSE_CACHE_DIR", "")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))

    assert _cache_dir() == tmp_path / "xdg" / "tooluniverse" / "cspec_runtime"


def test_a_user_relative_setting_is_expanded(home, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", "~/snapshots")

    assert _cache_dir() == tmp_path / "snapshots"


# --------------------------------------------------------------------------- #
# One snapshot directory per process is how the receipt was lost
# --------------------------------------------------------------------------- #
def test_a_snapshot_written_in_one_directory_is_unknown_in_another(
    monkeypatch, tmp_path, resolve
):
    writer, reader = tmp_path / "writer", tmp_path / "reader"
    reader.mkdir()
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(writer))
    resolution_id = resolve()[0]["data"]["resolution_id"]

    assert load_cspec_snapshot(resolution_id, writer)["resolution_id"] == resolution_id
    with pytest.raises(FileNotFoundError) as caught:
        load_cspec_snapshot(resolution_id, reader)
    message = str(caught.value)
    assert "unknown CSpec snapshot_id" in message
    # It names the directory that was actually read and how to recover.
    assert str(reader) in message
    assert "TOOLUNIVERSE_CSPEC_RUNTIME_DIR" in message
    assert "ClinGen_resolve_cspec" in message


def test_a_directory_selected_through_the_cache_root_resolves_a_scene(
    monkeypatch, tmp_path, resolve
):
    monkeypatch.setenv("TOOLUNIVERSE_CACHE_DIR", str(tmp_path / "cache"))

    result, scene = resolve()

    data = result["data"]
    assert data["resolution_status"] == "resolved"
    snapshot_dir = tmp_path / "cache" / "cspec_runtime"
    assert (snapshot_dir / f"{data['resolution_id']}.json").is_file()
    assert (
        load_cspec_snapshot(data["resolution_id"])["resolution_id"]
        == (data["resolution_id"])
    )
    assert len(scene.index_calls()) == 1


# --------------------------------------------------------------------------- #
# A directory that cannot be used is a structured failure
# --------------------------------------------------------------------------- #
def _blocked_root(tmp_path):
    root = tmp_path / "cache"
    root.write_text("a file where the cache root should be")
    return root


def test_a_directory_that_cannot_be_created_is_a_structured_failure(
    monkeypatch, tmp_path, resolve
):
    for name in SETTINGS:
        monkeypatch.delenv(name, raising=False)
    root = _blocked_root(tmp_path)
    monkeypatch.setenv("TOOLUNIVERSE_CACHE_DIR", str(root))

    result, _scene = resolve()

    assert result["status"] == "error"
    assert result["error_code"] == "cspec_cache_unwritable"
    assert result["degraded"] is True
    assert result["retryable"] is False
    assert result["operation"] == "write"
    assert result["path"] == str(root / "cspec_runtime")
    assert result["path_source"] == "TOOLUNIVERSE_CACHE_DIR"
    assert str(root / "cspec_runtime") in result["error"]
    assert "TOOLUNIVERSE_CSPEC_RUNTIME_DIR" in result["error"]
    assert result["guidance"]
    assert all(isinstance(step, str) and step for step in result["guidance"])
    # Nothing a caller could read as a resolution.
    assert "data" not in result
    assert "resolution_id" not in result


def test_a_replay_through_an_unusable_directory_is_the_same_failure(
    monkeypatch, tmp_path, resolve
):
    for name in SETTINGS:
        monkeypatch.delenv(name, raising=False)
    root = _blocked_root(tmp_path)
    monkeypatch.setenv("TOOLUNIVERSE_CACHE_DIR", str(root))

    result, scene = resolve(snapshot_id="cspec_" + "0" * 64)

    assert result["status"] == "error"
    assert result["error_code"] == "cspec_cache_unwritable"
    assert result["operation"] == "read"
    assert result["path"] == str(root / "cspec_runtime")
    # A replay is offline: nothing was fetched.
    assert scene.calls == []


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root writes into a read-only directory",
)
def test_a_read_only_directory_is_reported_with_its_real_path(
    monkeypatch, tmp_path, resolve
):
    directory = tmp_path / "snapshots"
    directory.mkdir()
    directory.chmod(0o500)
    try:
        monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(directory))
        result, _scene = resolve()
    finally:
        directory.chmod(0o700)

    assert result["status"] == "error"
    assert result["error_code"] == "cspec_cache_unwritable"
    assert result["operation"] == "write"
    assert result["path"] == str(directory)
    assert result["degraded"] is True
    assert "Permission denied" in result["error"]
    assert list(directory.iterdir()) == []


def test_the_engine_returns_the_cache_failure_as_the_resolver_built_it(
    monkeypatch, tmp_path
):
    from tooluniverse import ToolUniverse

    for name in SETTINGS:
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "cache"
    root.mkdir()
    (root / "cspec_runtime").write_text("a file blocking the snapshot dir")
    monkeypatch.setenv("TOOLUNIVERSE_CACHE_DIR", str(root))
    monkeypatch.setattr("requests.get", Scene().get)
    universe = ToolUniverse()
    universe.load_tools(include_tools=["ClinGen_resolve_cspec"])

    result = universe.run(
        {"name": "ClinGen_resolve_cspec", "arguments": dict(SCENE)}, verbose=False
    )

    assert result["status"] == "error"
    assert result["error_code"] == "cspec_cache_unwritable"
    assert result["degraded"] is True
    assert result["path"] == str(root / "cspec_runtime")
    assert "TOOLUNIVERSE_CSPEC_RUNTIME_DIR" in result["error"]
    assert result.get("data") in (None, {})


# --------------------------------------------------------------------------- #
# How a snapshot is published
# --------------------------------------------------------------------------- #
def test_a_snapshot_is_published_once_and_never_left_half_written(
    monkeypatch, tmp_path, resolve
):
    directory = tmp_path / "snapshots"
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(directory))

    first, _scene = resolve()
    second, _scene = resolve()

    resolution_id = first["data"]["resolution_id"]
    assert second["data"]["resolution_id"] == resolution_id
    assert second["data"]["snapshot_reused"] is True
    # The snapshot and nothing else: no temporary file survives.
    assert [item.name for item in directory.iterdir()] == [f"{resolution_id}.json"]
    stored = json.loads((directory / f"{resolution_id}.json").read_text())
    assert stored["resolution_id"] == resolution_id
    assert stored["material_sha256"] == first["data"]["material_sha256"]
    assert "patient" not in stored


def test_a_published_snapshot_stays_readable_by_the_mode_a_plain_write_gave(
    monkeypatch, tmp_path, resolve
):
    """The publish step must not tighten the file to owner-only.

    A temporary file is created 0600; ``Path.write_text`` created 0644 under
    the usual umask. A resolver and a calculator running under different
    accounts share one snapshot directory, so the mode is part of the fix.
    """
    directory = tmp_path / "snapshots"
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(directory))
    previous = os.umask(0o022)
    try:
        result, _scene = resolve()
    finally:
        os.umask(previous)

    path = directory / f"{result['data']['resolution_id']}.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


def test_a_snapshot_path_that_is_a_symlink_is_never_written_through(
    monkeypatch, tmp_path, resolve
):
    directory = tmp_path / "snapshots"
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(directory))
    resolution_id = resolve()[0]["data"]["resolution_id"]
    path = directory / f"{resolution_id}.json"
    path.unlink()
    outside = tmp_path / "outside.json"
    outside.write_text("{}")
    path.symlink_to(outside)

    result, _scene = resolve()

    data = result["data"]
    assert data["resolution_status"] == "lookup_failed"
    assert data["error_code"] == "snapshot_invalid"
    assert data["degraded"] is True
    assert data["retryable"] is False
    assert "symlink" in data["reason"]
    assert outside.read_text() == "{}"
    assert path.is_symlink()


def test_a_filesystem_without_hard_links_still_publishes_atomically(
    monkeypatch, tmp_path, resolve
):
    """exFAT and some SMB mounts reject os.link with EOPNOTSUPP; publishing falls back to os.replace."""
    import errno

    directory = tmp_path / "snapshots"
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(directory))

    def no_hard_links(_src, _dst):
        raise OSError(errno.EOPNOTSUPP, "Operation not supported")

    monkeypatch.setattr(os, "link", no_hard_links)

    result, _scene = resolve()

    data = result["data"]
    assert data["resolution_status"] == "resolved"
    assert [item.name for item in directory.iterdir()] == [
        f"{data['resolution_id']}.json"
    ]
    assert (
        load_cspec_snapshot(data["resolution_id"])["resolution_id"]
        == (data["resolution_id"])
    )


# --------------------------------------------------------------------------- #
# Two processes, one directory: the id alone is enough (control)
# --------------------------------------------------------------------------- #
def test_two_processes_sharing_one_directory_use_the_id_alone(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    shared = tmp_path / "shared"

    first, resolved = _process("resolve", state, shared)
    assert first.returncode == 0, first.stderr + first.stdout
    assert resolved["resolution_status"] == "resolved"
    second, loaded = _process("load", state, shared)

    assert second.returncode == 0, second.stderr + second.stdout
    assert loaded["loaded"] is True
    assert loaded["resolution_id"] == resolved["resolution_id"]
    assert INDEX_URL  # the scene the helper serves is the index every test uses
