"""A cache that cannot persist is a notice about the cache, never a tool failure.

`TOOLUNIVERSE_CACHE_DIR` on read-only shared data -- or any directory the
process cannot write to -- is a normal deployment. What followed was a warning
on stderr that read like the tool call had failed (measured 2026-12-21 on
``2a954637``, ``tu run ACMG_get_workflow_info``, exit 0 and a valid success
envelope on stdout):

    ⚠️  Failed to initialize persistent cache; using memory only: unable to open database file

It named neither the file nor the repair, and nothing said the result was fine.
Every persistence warning now carries the same notice after the words it always
started with (which tests and log readers match on): the path, that tool results
are unaffected, and how to repair or silence it. The default cache, when nothing
was configured, stays silent as before.
"""

import json
import logging
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tooluniverse.cache import result_cache_manager as rcm
from tooluniverse.cache.result_cache_manager import ResultCacheManager

pytestmark = pytest.mark.unit

_SRC = str(Path(__file__).resolve().parents[2] / "src")
NOTICE = "Result cache notice, not a tool error"
PATH = "/shared/read-only/cache.sqlite"


@pytest.fixture
def warnings(caplog):
    caplog.set_level(logging.WARNING, logger="tooluniverse")
    return caplog


def _manager(path=PATH, *, warn=True, async_persist=False):
    manager = ResultCacheManager(
        memory_size=4,
        persistent_path=path,
        enabled=True,
        persistence_enabled=True,
        singleflight=False,
        async_persist=async_persist,
        warn_on_persistence_error=warn,
    )
    return manager


# --- the notice --------------------------------------------------------------------


def test_an_unusable_cache_is_a_notice_with_the_path_the_effect_and_the_repair(
    monkeypatch, warnings
):
    """At base: "unable to open database file", and nothing else."""
    monkeypatch.setattr(
        rcm,
        "PersistentCache",
        lambda *_a, **_k: (_ for _ in ()).throw(
            sqlite3.OperationalError("unable to open database file")
        ),
    )

    manager = _manager()

    try:
        assert manager.persistent is None
        text = warnings.text
        # The words it always started with are still there, for whoever reads them.
        assert "Failed to initialize persistent cache; using memory only" in text
        assert NOTICE in text
        assert PATH in text
        assert "tool results are unaffected" in text
        assert "TOOLUNIVERSE_CACHE_DIR" in text and "TOOLUNIVERSE_CACHE_PATH" in text
        assert "TOOLUNIVERSE_CACHE_PERSIST=false" in text
        assert "unable to open database file" in text
    finally:
        manager.close()


def test_a_write_refused_by_a_read_only_database_is_the_same_notice(tmp_path, warnings):
    """A file that opens but cannot be written fails later, at the write."""
    path = str(tmp_path / "cache.sqlite")
    manager = _manager(path, async_persist=False)
    try:
        manager.persistent.set = lambda *_a, **_k: (_ for _ in ()).throw(
            sqlite3.OperationalError("attempt to write a readonly database")
        )

        with pytest.raises(sqlite3.OperationalError):
            manager._perform_persist_set(
                composed="k",
                value={"answer": 1},
                namespace="tool",
                version="v1",
                ttl=None,
                created_at=1.0,
                expires_at=None,
            )

        text = warnings.text
        assert "Persistent cache write failed" in text
        assert NOTICE in text and path in text
        assert "TOOLUNIVERSE_CACHE_PERSIST=false" in text
        assert "attempt to write a readonly database" in text
    finally:
        manager.close()


def test_the_default_write_path_reports_the_refused_write_the_same_way(
    tmp_path, warnings
):
    """Async persistence is the default, so this is the notice a user sees."""
    path = str(tmp_path / "cache.sqlite")
    manager = _manager(path, async_persist=True)
    try:
        manager.persistent.set = lambda *_a, **_k: (_ for _ in ()).throw(
            sqlite3.OperationalError("attempt to write a readonly database")
        )

        manager.set(namespace="tool", version="v1", cache_key="k", value={"answer": 1})
        manager.flush()  # the worker has dealt with everything queued

        assert "Async cache write failed" in warnings.text
        assert NOTICE in warnings.text and path in warnings.text
        # And it stops trying, as before.
        assert manager.async_persist is False
    finally:
        manager.close()


def test_a_read_refused_by_the_database_is_the_same_notice(tmp_path, warnings):
    """A hit cannot even be counted on a read-only file; the layer is dropped."""
    path = str(tmp_path / "cache.sqlite")
    manager = _manager(path)
    try:
        manager.persistent.get = lambda _key: (_ for _ in ()).throw(
            sqlite3.OperationalError("attempt to write a readonly database")
        )

        assert manager.get(namespace="tool", version="v1", cache_key="k") is None

        assert "Persistent cache read failed" in warnings.text
        assert NOTICE in warnings.text and path in warnings.text
    finally:
        manager.close()


# --- what must not change ----------------------------------------------------------


def test_the_default_cache_stays_silent_when_nothing_was_configured(
    monkeypatch, warnings
):
    """Control: an unconfigured cache that cannot open is a debug line, as before."""
    monkeypatch.setattr(
        rcm,
        "PersistentCache",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError("read only")),
    )

    manager = _manager("/default/cache.sqlite", warn=False)

    try:
        assert manager.persistent is None
        assert "Failed to initialize persistent cache" not in warnings.text
        assert NOTICE not in warnings.text
    finally:
        manager.close()


def test_a_working_cache_logs_no_notice(tmp_path, warnings):
    """Control: nothing is degraded, so nothing is said."""
    manager = _manager(str(tmp_path / "cache.sqlite"))

    try:
        manager.set(namespace="tool", version="v1", cache_key="k", value={"answer": 1})
        manager.flush()
        assert manager.get(namespace="tool", version="v1", cache_key="k") == {
            "answer": 1
        }
        assert NOTICE not in warnings.text
    finally:
        manager.close()


def test_the_notice_is_one_log_line_not_a_traceback(monkeypatch, warnings):
    monkeypatch.setattr(
        rcm,
        "PersistentCache",
        lambda *_a, **_k: (_ for _ in ()).throw(
            sqlite3.OperationalError("unable to open database file")
        ),
    )

    manager = _manager()

    try:
        records = [r for r in warnings.records if NOTICE in r.getMessage()]
        assert len(records) == 1
        assert records[0].levelno == logging.WARNING
        assert "\n" not in records[0].getMessage()
    finally:
        manager.close()


# --- through the CLI ----------------------------------------------------------------


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root writes into a read-only directory",
)
@pytest.mark.integration
def test_e2e_a_read_only_cache_dir_leaves_the_result_clean_and_says_what_happened(
    tmp_path,
):
    """stderr carries the notice; stdout is the result alone; the exit code is 0."""
    cache = tmp_path / "shared"
    cache.mkdir()
    cache.chmod(0o555)
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "PYTHONPATH": _SRC,
        "TOOLUNIVERSE_STDIO_MODE": "1",
        "TOOLUNIVERSE_CACHE_DIR": str(cache),
    }
    env.pop("TOOLUNIVERSE_CACHE_PATH", None)
    env.pop("TOOLUNIVERSE_CACHE_PERSIST", None)
    env.pop("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", None)
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "tooluniverse.cli", "run", "ACMG_get_workflow_info"],
            capture_output=True,
            text=True,
            timeout=180,
            env=env,
            cwd=tmp_path,
        )
    finally:
        cache.chmod(0o755)

    assert completed.returncode == 0, completed.stderr[-2000:]
    document = json.loads(completed.stdout)
    assert document["status"] == "success"
    assert "Result cache notice" not in completed.stdout
    assert NOTICE in completed.stderr
    assert str(cache) in completed.stderr
    assert "TOOLUNIVERSE_CACHE_PERSIST=false" in completed.stderr
    # The shared directory was not written to.
    assert list(cache.iterdir()) == []


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root writes into a read-only directory",
)
@pytest.mark.integration
def test_e2e_turning_persistence_off_silences_the_notice(tmp_path):
    """The repair the notice names is a real one."""
    cache = tmp_path / "shared"
    cache.mkdir()
    cache.chmod(0o555)
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **os.environ,
        "HOME": str(home),
        "PYTHONPATH": _SRC,
        "TOOLUNIVERSE_STDIO_MODE": "1",
        "TOOLUNIVERSE_CACHE_DIR": str(cache),
        "TOOLUNIVERSE_CACHE_PERSIST": "false",
    }
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "tooluniverse.cli", "run", "ACMG_get_workflow_info"],
            capture_output=True,
            text=True,
            timeout=180,
            env=env,
            cwd=tmp_path,
        )
    finally:
        cache.chmod(0o755)

    assert completed.returncode == 0, completed.stderr[-2000:]
    assert "Result cache notice" not in completed.stdout + completed.stderr
