"""Where frequency observations are stored, and what a caller is told when that fails.

The gnomAD tools store content-addressed observations under
``~/.tooluniverse/frequency_observations`` unless a setting moves them. Two
defects followed (measured 2026-12-21 on ``2a954637``):

* a read-only home directory -- common for a venv, a CLI sandbox or shared
  read-only data -- failed with a bare ``PermissionError`` naming a temporary
  file. Through the engine it came back as a *retriable* server error
  ("Unexpected error: [Errno 13] Permission denied: .../.gnomad_<id>.json
  <pid>.<rand>.tmp", "Retry the request"): no directory, no setting, no repair;
* a whitespace-only ``TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR`` was taken as a
  relative directory named ``"   "`` in the working directory, where the
  CSpec snapshot directory's convention is that a blank setting falls through.

The directory now follows one order in every entry point --
``TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR``, ``TOOLUNIVERSE_CACHE_DIR/frequency_observations``,
``XDG_CACHE_HOME/tooluniverse/frequency_observations``, then
``~/.tooluniverse/frequency_observations`` -- with a blank setting falling
through, and a directory that cannot take a record is a structured, actionable
``FrequencyObservationStorageError``. It is an ``OSError``, so the callers that
already catch one keep catching it, and it says in ``str()`` that no observation
was stored and no ``observation_id`` was issued. All tests are offline.
"""

import errno
import os

import pytest

from tooluniverse.base_tool import BaseTool
from tooluniverse.exceptions import ToolConfigError
from tooluniverse.frequency_evidence import (
    FrequencyObservationStorageError,
    _observation_dir,
    load_frequency_observation,
    observation_location,
    store_frequency_observation,
)

pytestmark = pytest.mark.unit

SETTINGS = (
    "TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR",
    "TOOLUNIVERSE_CACHE_DIR",
    "XDG_CACHE_HOME",
)
# Where each setting places the observations, relative to the value it is given.
PLACEMENT = {
    "TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR": "",
    "TOOLUNIVERSE_CACHE_DIR": "frequency_observations",
    "XDG_CACHE_HOME": "tooluniverse/frequency_observations",
}
OBSERVATION = {
    "source": {"api_url": "https://gnomad.broadinstitute.org/api"},
    "variant_id": "1-100-A-G",
    "reference_genome": "GRCh38",
    "dataset": "gnomad_r4",
    "dataset_release": "4.1",
    "callset": "joint",
    "ac": 3,
    "an": 12000,
    "af": 3 / 12000,
    "filters": [],
}


@pytest.fixture(autouse=True)
def home(monkeypatch, tmp_path):
    """No observation setting at all and a private HOME: the last default."""
    for name in SETTINGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return tmp_path / "home"


def _files(directory):
    """The names in *directory*; nothing when there is no directory."""
    return sorted(p.name for p in directory.iterdir()) if directory.is_dir() else []


def _blocked_root(tmp_path):
    """A file where the store directory should be: portable, root or not."""
    root = tmp_path / "observations"
    root.write_text("a file where the store directory should be")
    return root


# --------------------------------------------------------------------------- #
# The order of precedence
# --------------------------------------------------------------------------- #
def test_with_nothing_set_the_observations_go_under_the_home_directory(home):
    """The last default, and the source says it is a default."""
    directory, source = observation_location()

    assert directory == home / ".tooluniverse" / "frequency_observations"
    assert source == "default"
    assert _observation_dir() == directory


@pytest.mark.parametrize("setting", SETTINGS)
def test_the_first_setting_in_the_order_decides(setting, home, tmp_path, monkeypatch):
    """Each setting wins over the ones after it, whatever they hold."""
    order = SETTINGS.index(setting)
    for name in SETTINGS[order:]:
        monkeypatch.setenv(name, str(tmp_path / name.lower()))
    for name in SETTINGS[:order]:
        monkeypatch.delenv(name, raising=False)

    directory, source = observation_location()

    assert directory == tmp_path / setting.lower() / PLACEMENT[setting]
    assert source == setting


def test_a_later_setting_decides_when_the_earlier_one_is_unset(
    home, tmp_path, monkeypatch
):
    """Control for the order: without the first setting, the second decides."""
    monkeypatch.delenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", raising=False)
    monkeypatch.setenv("TOOLUNIVERSE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))

    assert observation_location() == (
        tmp_path / "cache" / "frequency_observations",
        "TOOLUNIVERSE_CACHE_DIR",
    )


@pytest.mark.parametrize("blank", [" ", "\t", "\n "])
def test_a_blank_observation_setting_falls_through(blank, tmp_path, monkeypatch):
    """At base ``"   "`` became a relative directory of that name in the CWD."""
    cache = tmp_path / "cache"
    monkeypatch.setenv("TOOLUNIVERSE_CACHE_DIR", str(cache))
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", blank)

    assert observation_location() == (
        cache / "frequency_observations",
        "TOOLUNIVERSE_CACHE_DIR",
    )
    # And it is not created anywhere, least of all in the working directory.
    monkeypatch.chdir(tmp_path)
    store_frequency_observation(OBSERVATION)
    assert (cache / "frequency_observations").is_dir()
    assert [p.name for p in tmp_path.iterdir()] == ["cache"]


@pytest.mark.parametrize("name", SETTINGS[1:])
def test_a_blank_fallback_setting_is_not_a_directory_either(
    name, home, tmp_path, monkeypatch
):
    """A blank cache or XDG setting is no setting, as it is for the CSpec dir."""
    monkeypatch.setenv(name, "  ")

    assert observation_location() == (
        home / ".tooluniverse" / "frequency_observations",
        "default",
    )


def test_a_user_relative_setting_is_expanded(home, monkeypatch):
    """``~`` is the caller's home, as the CSpec directory treats it."""
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", "~/observations")

    assert observation_location()[0] == home / "observations"


# --------------------------------------------------------------------------- #
# A read-only home or shared data, and a writable directory elsewhere
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root writes into a read-only directory",
)
def test_a_read_only_home_is_no_obstacle_when_an_observation_dir_is_writable(
    home, tmp_path, monkeypatch
):
    """The setting that points at a writable directory is honoured, not the home."""
    home.mkdir()
    home.chmod(0o500)
    writable = tmp_path / "observations"
    try:
        monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(writable))

        observation_id = store_frequency_observation(OBSERVATION)

        assert (writable / f"{observation_id}.json").is_file()
        assert load_frequency_observation(observation_id)["ac"] == 3
        # Nothing was created under the home directory.
        assert _files(home) == []
    finally:
        home.chmod(0o700)


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root writes into a read-only directory",
)
def test_read_only_shared_cache_data_with_a_writable_observation_dir(
    tmp_path, monkeypatch
):
    """``TOOLUNIVERSE_CACHE_DIR`` on read-only shared data: the explicit
    observation directory wins, and the shared directory is not touched."""
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "pinned.txt").write_text("read-only data")
    shared.chmod(0o500)
    writable = tmp_path / "observations"
    try:
        monkeypatch.setenv("TOOLUNIVERSE_CACHE_DIR", str(shared))
        monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(writable))

        observation_id = store_frequency_observation(OBSERVATION)

        assert (writable / f"{observation_id}.json").is_file()
        assert _files(shared) == ["pinned.txt"]
    finally:
        shared.chmod(0o700)


def test_the_cache_dir_serves_as_the_store_when_nothing_else_is_set(
    tmp_path, monkeypatch
):
    """The shared-data layout: observations sit beside the result cache."""
    monkeypatch.setenv("TOOLUNIVERSE_CACHE_DIR", str(tmp_path / "cache"))

    observation_id = store_frequency_observation(OBSERVATION)

    assert (
        tmp_path / "cache" / "frequency_observations" / f"{observation_id}.json"
    ).is_file()


# --------------------------------------------------------------------------- #
# A directory that cannot take a record is a structured failure
# --------------------------------------------------------------------------- #
def test_a_directory_that_cannot_be_created_is_a_structured_failure(
    tmp_path, monkeypatch
):
    """The record is refused with the directory, the setting and the repair."""
    monkeypatch.setenv(
        "TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(_blocked_root(tmp_path))
    )

    with pytest.raises(FrequencyObservationStorageError) as raised:
        store_frequency_observation(OBSERVATION)

    error = raised.value
    assert error.error_code == "frequency_observation_store_unwritable"
    assert error.operation == "create_directory"
    assert error.directory == str(tmp_path / "observations")
    assert error.path_source == "TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR"
    assert error.errno in {errno.EEXIST, errno.ENOTDIR}
    assert error.details == {
        "error_code": error.error_code,
        "operation": error.operation,
        "directory": error.directory,
        "path_source": error.path_source,
        "errno": error.errno,
        "guidance": error.guidance,
    }
    assert error.guidance and all(
        isinstance(step, str) and step for step in error.guidance
    )


def test_the_default_directory_under_a_blocked_home_names_the_default(
    home, monkeypatch
):
    """Nothing configured and a home that cannot hold the store: the default
    location is named as such, so the caller knows no setting is behind it."""
    home.mkdir()
    (home / ".tooluniverse").write_text("a file where the directory should be")

    with pytest.raises(FrequencyObservationStorageError) as raised:
        store_frequency_observation(OBSERVATION)

    error = raised.value
    assert error.path_source == "default"
    assert error.directory == str(home / ".tooluniverse" / "frequency_observations")
    assert "the default location" in str(error)


def test_the_cache_dir_is_named_as_the_source_when_it_placed_the_store(
    tmp_path, monkeypatch
):
    """The setting that placed the store is the one the message names."""
    monkeypatch.setenv("TOOLUNIVERSE_CACHE_DIR", str(_blocked_root(tmp_path)))

    with pytest.raises(FrequencyObservationStorageError) as raised:
        store_frequency_observation(OBSERVATION)

    error = raised.value
    assert error.path_source == "TOOLUNIVERSE_CACHE_DIR"
    assert error.directory == str(tmp_path / "observations" / "frequency_observations")
    assert "TOOLUNIVERSE_CACHE_DIR" in str(error)


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root writes into a read-only directory",
)
def test_a_read_only_directory_is_reported_with_its_real_path_and_the_setting(
    tmp_path, monkeypatch
):
    """The case the review hit: the directory exists and refuses the write."""
    directory = tmp_path / "observations"
    directory.mkdir()
    directory.chmod(0o500)
    try:
        monkeypatch.setenv("TOOLUNIVERSE_CACHE_DIR", str(tmp_path / "results"))
        monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(directory))
        with pytest.raises(FrequencyObservationStorageError) as raised:
            store_frequency_observation(OBSERVATION)
    finally:
        directory.chmod(0o700)

    error = raised.value
    assert error.operation == "write"
    # The directory, not the temporary file the write was aiming at.
    assert error.errno in {errno.EACCES, errno.EPERM}
    assert "Permission denied" in str(error)
    assert ".tmp" not in str(error)
    # Nothing was written, and no temporary file was left behind.
    assert _files(directory) == []


def test_the_message_says_where_why_and_what_to_do_and_that_no_id_was_issued(
    tmp_path, monkeypatch
):
    """``str()`` is what callers record, so it carries the whole guidance."""
    monkeypatch.setenv(
        "TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(_blocked_root(tmp_path))
    )

    with pytest.raises(FrequencyObservationStorageError) as raised:
        store_frequency_observation(OBSERVATION)

    error = raised.value
    message = str(error)
    assert str(tmp_path / "observations") in message
    assert "TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR" in message
    assert "TOOLUNIVERSE_CACHE_DIR" in message
    assert "no observation_id was issued" in message
    # The cause is kept and its own words are carried, so nothing is hidden.
    assert isinstance(error.__cause__, OSError)
    assert error.__cause__.strerror in message


def test_no_observation_id_is_issued_when_nothing_could_be_stored(
    tmp_path, monkeypatch
):
    """Nothing a caller could later resolve: the id would not load."""
    monkeypatch.setenv(
        "TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(_blocked_root(tmp_path))
    )

    with pytest.raises(FrequencyObservationStorageError):
        store_frequency_observation(OBSERVATION)

    # Nothing landed anywhere: the root is still the one file it was.
    assert _files(tmp_path) == ["observations"]
    assert (tmp_path / "observations").read_text() == (
        "a file where the store directory should be"
    )


def test_the_error_is_an_oserror_so_existing_callers_still_catch_it(
    tmp_path, monkeypatch
):
    """``gnomad_get_site_allele_number`` records ``str(exc)`` under
    ``observation_error`` and leaves ``observation_id`` null (not mine to edit)."""
    monkeypatch.setenv(
        "TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(_blocked_root(tmp_path))
    )
    entry = {"observation_id": None}

    try:
        entry["observation_id"] = store_frequency_observation(OBSERVATION)
    except (OSError, ValueError) as exc:  # the call site's own clause
        entry["observation_error"] = str(exc)

    assert entry["observation_id"] is None
    assert "TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR" in entry["observation_error"]


def test_the_engine_classifies_it_as_a_configuration_problem_not_a_server_error(
    tmp_path, monkeypatch
):
    """At base a permission failure came back retriable: "Retry the request"."""
    monkeypatch.setenv(
        "TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(_blocked_root(tmp_path))
    )
    with pytest.raises(FrequencyObservationStorageError) as raised:
        store_frequency_observation(OBSERVATION)

    classified = BaseTool({}).handle_error(raised.value)

    assert isinstance(classified, ToolConfigError)
    details = classified.to_dict()
    assert details["retriable"] is False
    assert "TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR" in details["message"]
    assert details["next_steps"]


# --------------------------------------------------------------------------- #
# A read-only store can still serve what is already in it
# --------------------------------------------------------------------------- #
@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root writes into a read-only directory",
)
def test_an_observation_already_in_a_read_only_directory_is_served_without_a_write(
    tmp_path, monkeypatch
):
    """The record is there, so there is nothing to write and nothing to refuse."""
    directory = tmp_path / "observations"
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(directory))
    observation_id = store_frequency_observation(OBSERVATION)
    before = (directory / f"{observation_id}.json").stat().st_mtime_ns
    directory.chmod(0o500)
    try:
        assert store_frequency_observation(OBSERVATION) == observation_id
        assert load_frequency_observation(observation_id)["an"] == 12000
    finally:
        directory.chmod(0o700)

    assert (directory / f"{observation_id}.json").stat().st_mtime_ns == before
    assert _files(directory) == [f"{observation_id}.json"]


# --------------------------------------------------------------------------- #
# What never changed
# --------------------------------------------------------------------------- #
def test_the_store_still_refuses_a_mismatched_id_and_a_symlink(tmp_path, monkeypatch):
    """Controls for the two refusals that are not storage failures."""
    directory = tmp_path / "observations"
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(directory))

    with pytest.raises(ValueError, match="does not match"):
        store_frequency_observation(
            dict(OBSERVATION, observation_id="gnomad_" + "0" * 64)
        )

    observation_id = store_frequency_observation(OBSERVATION)
    (directory / f"{observation_id}.json").unlink()
    (directory / "elsewhere.json").write_text("{}")
    (directory / f"{observation_id}.json").symlink_to(directory / "elsewhere.json")
    with pytest.raises(ValueError, match="symlinks"):
        store_frequency_observation(OBSERVATION)
    with pytest.raises(ValueError, match="symlinks"):
        load_frequency_observation(observation_id)


def test_a_stored_observation_is_written_once_and_never_rewritten(
    tmp_path, monkeypatch
):
    """Control: the store never rewrites a record it already holds."""
    directory = tmp_path / "observations"
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(directory))

    observation_id = store_frequency_observation(OBSERVATION)
    path = directory / f"{observation_id}.json"
    before = path.stat().st_mtime_ns

    assert store_frequency_observation(OBSERVATION) == observation_id

    assert path.stat().st_mtime_ns == before
    assert _files(directory) == [f"{observation_id}.json"]


def test_corrupt_record_cannot_be_reissued(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))
    key = store_frequency_observation(OBSERVATION)
    (tmp_path / f"{key}.json").write_text("{}")
    with pytest.raises(ValueError):
        store_frequency_observation(OBSERVATION)
