"""`tu tools` -- the manifest of what a process actually loaded.

`tu list` says which tools the catalogue describes. `tu tools` says what *this*
interpreter loaded, where that code came from, and whether it is the same as
what another interpreter loaded. The tests pin the three properties that any
comparison between entry points rests on:

1. nothing loaded is held back, duplicated or reordered;
2. a digest is equal for equal content and different otherwise, whichever
   process or key order produced it;
3. availability is asserted only on evidence found locally, and "missing" is
   never concluded from a name that was looked up the wrong way.

Most tests drive the command through its real parser with a stand-in engine.
Two use the real registry: one in-process against this checkout, one in a
fresh interpreter to check that stdout is clean and byte-reproducible.
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SRC = str(Path(__file__).resolve().parents[2] / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)


# ── stand-in engine ────────────────────────────────────────────────────────────


class _FakeTU:
    """The registration records ``build_tool_manifest`` reads, and nothing else."""

    def __init__(self, tools, gated=None, any_of=None, missing=None, categories=None):
        self.all_tool_dict = tools
        self.all_tools = list(tools.values())
        self.tool_category_dicts = categories or {}
        self._workspace_dir = Path("/nonexistent/.tooluniverse")
        self._workspace_profile_config = None
        self.tool_files = {"a": "a.json", "b": "b.json"}
        self.cache_manager = None
        self._excluded_api_key_tools = gated or {}
        self._excluded_any_api_key_tools = any_of or {}
        self._missing = missing or {}
        self.auto_loads = 0

    def _auto_load_tools_if_empty(self):
        self.auto_loads += 1

    def _missing_required_credentials(self, name):
        return list(self._missing.get(name, []))


def _registered_type():
    """An implementation type the real registry knows about."""
    # Importing the engine is what fills the lazy registry.
    import tooluniverse.execute_function  # noqa: F401
    from tooluniverse import tool_registry

    return sorted(tool_registry._lazy_registry)[0]


def _config(tool_name, **extra):
    """A loaded config shaped like the ones the engine holds."""
    config = {
        "name": tool_name,
        "type": _registered_type(),
        "description": f"{tool_name} description",
        "parameter": {
            "type": "object",
            "properties": {"gene": {"type": "string"}},
            "required": ["gene"],
        },
        "return_schema": {"type": "object"},
        "category": "unit_test_category",
        "source_file": f"/wherever/{tool_name}.json",
        "test_examples": [{"gene": "BRCA1"}],
    }
    config.update(extra)
    return config


def _run(monkeypatch, capsys, tu, *flags):
    """Parse and execute `tu tools *flags` against *tu*; return (stdout, stderr)."""
    import tooluniverse.cli as m

    monkeypatch.setattr(m, "_get_tu", lambda: tu)
    args = m.build_parser().parse_args(["tools", *flags])
    args.func(args)
    captured = capsys.readouterr()
    return captured.out, captured.err


def _manifest(monkeypatch, capsys, tu, *flags):
    out, _ = _run(monkeypatch, capsys, tu, "--raw", *flags)
    return json.loads(out)


def _digest(obj):
    return hashlib.sha256(
        json.dumps(
            obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode()
    ).hexdigest()


def _same_qualname_function():
    def inner():
        return 1

    return inner


# ── 1. nothing held back, duplicated or reordered ──────────────────────────────


@pytest.mark.unit
def test_every_loaded_tool_is_listed_once_in_name_order(monkeypatch, capsys):
    """The tool list is the whole loaded registry, sorted by name, with no page."""
    tu = _FakeTU(
        {
            "zeta_tool": _config("zeta_tool"),
            "Alpha_tool": _config("Alpha_tool"),
            "mid_tool": _config("mid_tool"),
        }
    )

    d = _manifest(monkeypatch, capsys, tu)

    names = [t["name"] for t in d["tools"]]
    # Plain codepoint order: an upper-case name sorts before every lower-case one.
    assert names == ["Alpha_tool", "mid_tool", "zeta_tool"] == sorted(tu.all_tool_dict)
    assert d["summary"]["total_tools"] == len(tu.all_tool_dict) == 3
    assert d["gated"] == [] and d["summary"]["gated_not_loaded"] == 0
    # The command loads before it describes: an empty registry is never reported as "no tools".
    assert tu.auto_loads == 1


@pytest.mark.unit
def test_category_falls_back_to_the_loader_key_then_unknown(monkeypatch, capsys):
    """Category comes from the config, else the loader key, else "unknown"."""
    in_config = _config("a_in_config")
    by_loader = _config("b_by_loader")
    del by_loader["category"]
    nowhere = _config("c_nowhere")
    del nowhere["category"]
    tu = _FakeTU(
        {c["name"]: c for c in (nowhere, by_loader, in_config)},
        categories={"loader_category": [{"name": "b_by_loader"}]},
    )

    d = _manifest(monkeypatch, capsys, tu)

    by_name = {t["name"]: t["category"] for t in d["tools"]}
    assert by_name == {
        "a_in_config": "unit_test_category",
        "b_by_loader": "loader_category",
        "c_nowhere": "unknown",
    }
    assert d["summary"]["categories"] == 3


@pytest.mark.unit
def test_gated_tools_are_listed_apart_from_the_loaded_set(monkeypatch, capsys):
    """A tool withheld for a credential is reported, with key names only, and never as loaded."""
    loaded = _config("m_loaded")
    tu = _FakeTU(
        {loaded["name"]: loaded},
        gated={"z_needs_one_key": ["Z_KEY"], "a_needs_two_keys": ["A_KEY", "B_KEY"]},
        any_of={"n_needs_any_of": ["X_KEY", "Y_KEY"]},
    )

    d = _manifest(monkeypatch, capsys, tu)

    assert [t["name"] for t in d["tools"]] == ["m_loaded"]
    assert d["gated"] == [
        {
            "name": "a_needs_two_keys",
            "any_of": False,
            "missing_api_keys": ["A_KEY", "B_KEY"],
        },
        {
            "name": "n_needs_any_of",
            "any_of": True,
            "missing_api_keys": ["X_KEY", "Y_KEY"],
        },
        {"name": "z_needs_one_key", "any_of": False, "missing_api_keys": ["Z_KEY"]},
    ]
    assert d["summary"]["gated_not_loaded"] == 3
    assert d["summary"]["total_tools"] == 1


# ── 2. digests ─────────────────────────────────────────────────────────────────


@pytest.mark.unit
def test_contract_digest_ignores_where_a_definition_came_from(monkeypatch):
    """Only the calling contract is digested; provenance and examples are not."""
    from tooluniverse.cli import _tool_contract_sha256

    base = _tool_contract_sha256(_config("t"))
    elsewhere = _tool_contract_sha256(
        _config(
            "t",
            source_file="/another/checkout/src/tooluniverse/data/other.json",
            category="a_different_category",
            type="SomeOtherImplementationType",
            test_examples=[{"gene": "TP53"}],
            timestamp="2026-12-14T00:00:00Z",
            mcp_annotations={"title": "T"},
        )
    )

    assert base == elsewhere


@pytest.mark.unit
@pytest.mark.parametrize(
    "field, changed",
    [
        ("name", "t_renamed"),
        ("description", "a different description"),
        ("parameter", {"type": "object"}),
        ("return_schema", {"type": "array"}),
    ],
)
def test_contract_digest_changes_when_the_calling_contract_changes(field, changed):
    """Each of the four contract keys moves the digest when it changes."""
    from tooluniverse.cli import _tool_contract_sha256

    before = _tool_contract_sha256(_config("t"))
    after = _tool_contract_sha256(_config("t", **{field: changed}))

    assert before != after


@pytest.mark.unit
def test_contract_digest_does_not_depend_on_key_order_or_process_details():
    """Key order, set iteration order and a function's address must not reach the digest."""
    from tooluniverse.cli import _tool_contract_sha256

    def config_with(default, *set_members):
        return {
            "name": "t",
            "description": "d",
            "parameter": {
                "properties": {
                    "choice": {"default": default, "enum": set(set_members)}
                },
                "type": "object",
            },
            "return_schema": {"type": "object"},
        }

    first, second = _same_qualname_function(), _same_qualname_function()
    assert first is not second and repr(first) != repr(second)

    left = _tool_contract_sha256(config_with(first, "a", "b", "c"))
    right = _tool_contract_sha256(config_with(second, "c", "b", "a"))

    assert left == right
    # Equal by content, not by ignoring the value: a different default still differs.
    assert left != _tool_contract_sha256(config_with(second, "a", "b", "d"))
    assert left != _tool_contract_sha256(config_with(_digest, "a", "b", "c"))


@pytest.mark.unit
def test_contract_digest_is_the_same_under_different_hash_seeds():
    """A set in a config must not make its digest depend on the process's hash seed.

    Within one process a set iterates the same way however it was built, so the
    test above cannot see order dependence; two interpreters with different
    seeds can. Two CLI runs would otherwise print different digests for the
    same tool.
    """
    program = (
        "from tooluniverse.cli import _tool_contract_sha256\n"
        "config = {\n"
        "    'name': 't',\n"
        "    'description': 'd',\n"
        "    'parameter': {'type': 'object', 'properties': {'choice': "
        "{'enum': {f'choice_{i}' for i in range(16)}}}},\n"
        "    'return_schema': {'type': 'object'},\n"
        "}\n"
        "print(_tool_contract_sha256(config))\n"
    )
    digests = set()
    for seed in ("1", "2"):
        completed = subprocess.run(
            [sys.executable, "-c", program],
            capture_output=True,
            text=True,
            timeout=120,
            env={**os.environ, "PYTHONPATH": _SRC, "PYTHONHASHSEED": seed},
        )
        assert completed.returncode == 0, completed.stderr[-2000:]
        digests.add(completed.stdout.strip())

    assert len(digests) == 1, digests
    # And it is the digest of the same content written as a sorted list
    # (sorted, not built in order: "choice_10" sorts before "choice_2").
    from tooluniverse.cli import _tool_contract_sha256

    choices = sorted(f"choice_{i}" for i in range(16))
    listed = _tool_contract_sha256(
        {
            "name": "t",
            "description": "d",
            "parameter": {
                "type": "object",
                "properties": {"choice": {"enum": choices}},
            },
            "return_schema": {"type": "object"},
        }
    )
    assert digests == {listed}


@pytest.mark.unit
def test_manifest_digest_is_recomputed_from_the_tool_list_alone(monkeypatch, capsys):
    """The overall digest covers the tool list, and nothing else in the document."""
    tu = _FakeTU({"a_tool": _config("a_tool"), "b_tool": _config("b_tool")})

    d = _manifest(monkeypatch, capsys, tu)

    assert d["manifest_sha256"] == _digest(d["tools"])

    # Runtime, environment and cache differ; the tool list does not.
    monkeypatch.setenv("TOOLUNIVERSE_CACHE_DIR", "/somewhere/else")
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", "/somewhere/else/cspec")
    monkeypatch.setattr("tooluniverse.cli._TU_VERSION", "0.0.0-test")
    d2 = _manifest(monkeypatch, capsys, tu)
    assert d2["runtime"]["tooluniverse_version"] == "0.0.0-test"
    assert d2["cache"] != d["cache"]
    assert d2["manifest_sha256"] == d["manifest_sha256"]

    # One tool that cannot run here is a different manifest.
    tu.all_tool_dict["b_tool"]["required_packages"] = ["not_installed_anywhere_xyz"]
    d3 = _manifest(monkeypatch, capsys, tu)
    assert d3["manifest_sha256"] != d["manifest_sha256"]
    assert d3["tools"][1]["availability"] == "unavailable"


# ── 3. availability on local evidence only ─────────────────────────────────────


@pytest.mark.unit
def test_unavailable_names_each_missing_requirement(monkeypatch, capsys):
    """Every unmet declared requirement is named, so the verdict can be checked."""
    monkeypatch.setattr("tooluniverse.cli._package_installed", lambda name: False)
    monkeypatch.setattr("tooluniverse.cli.shutil.which", lambda name: None)
    tu = _FakeTU(
        {
            "t": _config(
                "t",
                required_api_keys=["T_KEY"],
                required_packages=["rdkit"],
                required_binaries=[{"name": "mmseqs", "env_var": "T_BINARY"}],
            )
        },
        missing={"t": ["T_KEY"]},
    )

    d = _manifest(monkeypatch, capsys, tu)
    (tool,) = d["tools"]

    assert tool["availability"] == "unavailable"
    assert tool["reasons"] == [
        {"reason": "missing_api_key", "name": "T_KEY"},
        {"reason": "missing_package", "name": "rdkit"},
        {"reason": "missing_binary", "name": "mmseqs"},
    ]
    assert d["summary"]["availability"] == {
        "available": 0,
        "unavailable": 1,
        "unknown": 0,
    }


@pytest.mark.unit
def test_available_when_everything_declared_is_present(monkeypatch, capsys, tmp_path):
    """Present requirements leave no reason, so the tool reads as available."""
    binary = tmp_path / "mmseqs"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    monkeypatch.setenv("TOOLUNIVERSE_T_BINARY", str(binary))
    monkeypatch.setattr("tooluniverse.cli._package_installed", lambda name: True)
    tu = _FakeTU(
        {
            "t": _config(
                "t",
                required_packages=["rdkit"],
                required_binaries=[
                    {"name": "mmseqs", "env_var": "TOOLUNIVERSE_T_BINARY"}
                ],
            )
        }
    )

    d = _manifest(monkeypatch, capsys, tu)

    assert d["tools"][0]["availability"] == "available"
    assert d["tools"][0]["reasons"] == []


@pytest.mark.unit
def test_unknown_when_only_the_implementation_is_in_question(monkeypatch, capsys):
    """An unregistered type alone is not proof a tool is broken, so it is "unknown"."""
    unregistered = {"type": "NotARegisteredType_dsh1214e"}
    only_type = _FakeTU({"t": _config("t", **unregistered)})
    type_and_package = _FakeTU(
        {
            "t": _config(
                "t",
                required_packages=["not_installed_anywhere_xyz"],
                **unregistered,
            )
        }
    )

    d1 = _manifest(monkeypatch, capsys, only_type)
    d2 = _manifest(monkeypatch, capsys, type_and_package)

    assert d1["tools"][0]["availability"] == "unknown"
    assert d1["tools"][0]["reasons"] == [
        {
            "reason": "implementation_not_registered",
            "name": "NotARegisteredType_dsh1214e",
        }
    ]
    assert d1["summary"]["availability"] == {
        "available": 0,
        "unavailable": 0,
        "unknown": 1,
    }
    # A missing package is evidence on its own.
    assert d2["tools"][0]["availability"] == "unavailable"
    assert [r["reason"] for r in d2["tools"][0]["reasons"]] == [
        "missing_package",
        "implementation_not_registered",
    ]


@pytest.mark.unit
def test_nothing_is_concluded_about_the_implementation_when_no_registry_is_populated(
    monkeypatch, capsys
):
    """An empty registry is not evidence about any type, so none is judged by it."""
    from tooluniverse import tool_registry

    tu = _FakeTU({"t": _config("t", type="NotARegisteredType_dsh1214e")})
    monkeypatch.setattr(tool_registry, "_lazy_registry", {})
    monkeypatch.setattr(tool_registry, "_tool_registry", {})

    d = _manifest(monkeypatch, capsys, tu)

    assert d["tools"][0]["availability"] == "available"
    assert d["tools"][0]["reasons"] == []


@pytest.mark.unit
def test_package_installed_accepts_a_pypi_name_that_is_not_an_import_name(
    tmp_path, monkeypatch
):
    """A distribution can be installed under a name nothing imports as."""
    dist = tmp_path / "unit_test_pkg-1.0.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: unit-test-pkg\nVersion: 1.0\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    from tooluniverse.cli import _package_installed
    from tooluniverse.extras import _is_importable

    assert _is_importable("unit_test_pkg") is False  # there is no such module

    # The name as declared, and with the separator a package index would use.
    assert _package_installed("unit_test_pkg") is True
    assert _package_installed("unit-test-pkg") is True
    assert _package_installed("Unit.Test.Pkg") is True
    assert _package_installed("unit_test_pkg_not_installed") is False


@pytest.mark.unit
def test_binary_override_must_point_at_an_executable_file(monkeypatch, tmp_path):
    """An override is honoured only when it resolves to a runnable file."""
    from tooluniverse.cli import _binary_available

    good = tmp_path / "mmseqs"
    good.write_text("#!/bin/sh\n")
    good.chmod(0o755)
    not_executable = tmp_path / "mmseqs_no_exec"
    not_executable.write_text("#!/bin/sh\n")
    entry = {"name": "no_such_binary_on_path_xyz", "env_var": "TOOLUNIVERSE_T_BINARY"}

    monkeypatch.delenv("TOOLUNIVERSE_T_BINARY", raising=False)
    assert _binary_available(entry) is False

    monkeypatch.setenv("TOOLUNIVERSE_T_BINARY", str(good))
    assert _binary_available(entry) is True

    monkeypatch.setenv("TOOLUNIVERSE_T_BINARY", str(tmp_path / "absent"))
    assert _binary_available(entry) is False

    monkeypatch.setenv("TOOLUNIVERSE_T_BINARY", str(not_executable))
    assert _binary_available(entry) is False

    # A bare string entry is looked up on PATH like a dict entry's name.
    assert _binary_available("no_such_binary_on_path_xyz") is False
    assert _binary_available({"env_var": "TOOLUNIVERSE_T_BINARY"}) is True


# ── runtime, environment, cache ────────────────────────────────────────────────


@pytest.mark.unit
def test_environment_block_lists_only_the_whitelisted_knobs_and_no_secret(
    monkeypatch, capsys
):
    """The document names the whitelisted variables and cannot carry a credential."""
    monkeypatch.setenv("TOOLUNIVERSE_HOME", "/home/for/this/test")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-unit-test-secret-value")
    monkeypatch.setenv("TOOLUNIVERSE_SERVICE_KEY", "unit-test-service-secret")
    tu = _FakeTU({"t": _config("t")})

    out, err = _run(monkeypatch, capsys, tu, "--raw")

    d = json.loads(out)
    import tooluniverse.cli as m

    assert set(d["environment"]["variables"]) == set(m._MANIFEST_ENV_VARS)
    assert d["environment"]["variables"]["TOOLUNIVERSE_HOME"] == "/home/for/this/test"
    # The whitelist stays free of anything that could hold a credential.
    assert not [
        name
        for name in m._MANIFEST_ENV_VARS
        if name.endswith(("_KEY", "_TOKEN", "_SECRET", "_PASSWORD"))
        or "CREDENTIAL" in name
    ]
    assert "sk-unit-test-secret-value" not in out + err
    assert "unit-test-service-secret" not in out + err


@pytest.mark.unit
def test_cache_block_reports_the_cspec_dir_without_creating_it(
    monkeypatch, capsys, tmp_path
):
    """The CSpec directory is reported as it stands; an inspection creates nothing."""
    cspec = tmp_path / "cspec_runtime"
    observations = tmp_path / "results" / "frequency_observations"
    monkeypatch.setenv("TOOLUNIVERSE_CACHE_DIR", str(tmp_path / "results"))
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(cspec))
    monkeypatch.delenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    tu = _FakeTU({"t": _config("t")})
    tu.cache_manager = SimpleNamespace(
        persistent=SimpleNamespace(path=tmp_path / "results" / "cache.sqlite")
    )

    d = _manifest(monkeypatch, capsys, tu)

    assert d["cache"] == {
        "result_cache_dir": str(tmp_path / "results"),
        "result_cache_path": str(tmp_path / "results" / "cache.sqlite"),
        "cspec_runtime_dir": str(cspec),
        # Absent: no directory, so there is no count to report and nothing probed.
        "cspec_runtime_dir_exists": False,
        "cspec_runtime_dir_access_writable": True,
        "cspec_snapshots": None,
        # The observation store rides on the cache dir when nothing else is set.
        "frequency_observation_dir": str(observations),
        "frequency_observation_dir_source": "TOOLUNIVERSE_CACHE_DIR",
        "frequency_observation_dir_exists": False,
        "frequency_observation_dir_access_writable": True,
    }
    assert not cspec.exists()
    assert not (tmp_path / "results").exists()

    # An existing directory is counted, and only CSpec receipts are counted.
    cspec.mkdir()
    (cspec / f"cspec_{'a' * 64}.json").write_text("{}")
    (cspec / f"cspec_{'b' * 64}.json").write_text("{}")
    (cspec / "unrelated.json").write_text("{}")
    d2 = _manifest(monkeypatch, capsys, tu)
    assert d2["cache"]["cspec_runtime_dir_exists"] is True
    assert d2["cache"]["cspec_snapshots"] == 2

    # No persistent result cache configured: reported as null, not invented. The
    # observation store then falls back to the home directory, and says so.
    tu.cache_manager = None
    monkeypatch.delenv("TOOLUNIVERSE_CACHE_DIR")
    d3 = _manifest(monkeypatch, capsys, tu)
    assert d3["cache"]["result_cache_dir"] is None
    assert d3["cache"]["result_cache_path"] is None
    assert d3["cache"]["frequency_observation_dir"] == str(
        tmp_path / "home" / ".tooluniverse" / "frequency_observations"
    )
    assert d3["cache"]["frequency_observation_dir_source"] == "default"


@pytest.mark.unit
def test_cache_block_reports_the_observation_dir_the_store_will_use(
    monkeypatch, capsys, tmp_path
):
    """One resolver for the store and for the report, so the two cannot drift.

    A gnomAD receipt is refused when this directory cannot be written to, and
    before this the manifest said nothing about where it was.
    """
    import tooluniverse.cli as m
    from tooluniverse.frequency_evidence import observation_location

    explicit = tmp_path / "shared" / "observations"
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(explicit))
    monkeypatch.setenv("TOOLUNIVERSE_CACHE_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    tu = _FakeTU({"t": _config("t")})

    cache = _manifest(monkeypatch, capsys, tu)["cache"]

    assert (
        Path(cache["frequency_observation_dir"]),
        cache["frequency_observation_dir_source"],
    ) == (observation_location())
    assert cache["frequency_observation_dir"] == str(explicit)
    assert (
        cache["frequency_observation_dir_source"]
        == "TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR"
    )
    # The explicit setting wins over the cache dir for the store, and for the report.
    assert cache["result_cache_dir"] == str(tmp_path / "elsewhere")
    assert not explicit.exists()
    assert set(m._MANIFEST_ENV_VARS) >= {"TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR"}


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root writes into a read-only directory",
)
@pytest.mark.unit
def test_cache_block_says_when_the_observation_dir_cannot_be_written(
    monkeypatch, capsys, tmp_path
):
    """What access() says about the directory; not a write test, as for CSpec."""
    directory = tmp_path / "observations"
    directory.mkdir()
    directory.chmod(0o500)
    try:
        monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(directory))
        monkeypatch.delenv("TOOLUNIVERSE_CACHE_DIR", raising=False)
        cache = _manifest(monkeypatch, capsys, _FakeTU({"t": _config("t")}))["cache"]
    finally:
        directory.chmod(0o700)

    assert cache["frequency_observation_dir_exists"] is True
    assert cache["frequency_observation_dir_access_writable"] is False
    assert list(directory.iterdir()) == []


@pytest.mark.unit
def test_human_rendering_shows_where_observations_go_and_when_that_is_a_problem():
    """A person reads the directory, where it came from, and whether it is usable."""
    from tooluniverse.cli import _render_tools

    def render(cache):
        return _render_tools(
            {
                "runtime": {"tooluniverse_version": "1.0.0"},
                "cache": cache,
                "summary": {},
            }
        )

    def line(rendered):
        return next(
            text for text in rendered.splitlines() if text.startswith("observations:")
        )

    writable = line(
        render(
            {
                "frequency_observation_dir": "/shared/observations",
                "frequency_observation_dir_source": "TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR",
                "frequency_observation_dir_exists": True,
                "frequency_observation_dir_access_writable": True,
            }
        )
    )
    assert writable == (
        "observations:     /shared/observations  "
        "(from TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR)"
    )

    absent_and_blocked = line(
        render(
            {
                "frequency_observation_dir": "/home/u/.tooluniverse/frequency_observations",
                "frequency_observation_dir_source": "default",
                "frequency_observation_dir_exists": False,
                "frequency_observation_dir_access_writable": False,
            }
        )
    )
    assert absent_and_blocked == (
        "observations:     /home/u/.tooluniverse/frequency_observations  "
        "(default)  (absent)  (not writable)"
    )

    # A manifest from before this field existed still renders.
    assert "observations:" not in _render_tools({"runtime": {}, "summary": {}})


@pytest.mark.unit
@pytest.mark.parametrize(
    "layout, expected",
    [
        ("src", "9.9.9"),  # src/tooluniverse beside pyproject.toml at the root
        ("flat", "9.9.9"),  # tooluniverse beside pyproject.toml at the root
        ("wheel", None),  # an installed wheel has no pyproject.toml
        ("dynamic", None),  # the version is not stated statically
    ],
)
def test_pyproject_version_reads_the_checkout_beside_the_imported_package(
    tmp_path, layout, expected
):
    """The version of the running code, read from where that code was imported from."""
    from tooluniverse.cli import _pyproject_version

    package = tmp_path / ("src" if layout == "src" else "") / "tooluniverse"
    package.mkdir(parents=True)
    if layout == "dynamic":
        table = 'name = "tooluniverse"\ndynamic = ["version"]\n'
    else:
        table = 'name = "tooluniverse"\nversion = "9.9.9"\n'
    if layout != "wheel":
        (tmp_path / "pyproject.toml").write_text(
            f'[build-system]\nrequires = ["setuptools"]\n\n[project]\n{table}'
        )

    assert _pyproject_version(str(package / "__init__.py")) == expected


_TOKEN_URLS = (
    # a VCS URL with a token in the userinfo
    '{"url":"https://user:s3cret-vcs-token@github.com/org/tooluniverse",'
    '"vcs_info":{"vcs":"git","commit_id":"0123456789abcdef"}}',
    # a package on a private index, behind a signed query string
    '{"url":"https://pypi.internal.example/simple/tooluniverse/'
    'tooluniverse-1.0-py3-none-any.whl?X-Amz-Signature=abc123&X-Amz-Credential=AKIA%2Fkey",'
    '"archive_info":{}}',
)


@pytest.mark.unit
@pytest.mark.parametrize("direct_url", _TOKEN_URLS)
def test_distribution_origin_never_repeats_a_remote_url(direct_url):
    """An install URL can carry a password or signed token: say "remote", not the URL."""
    from tooluniverse.cli import _distribution_origin

    origin = _distribution_origin(direct_url)

    assert origin["source"] == "remote"
    assert origin["source_path"] is None
    # Nothing from the URL survives -- host, path, user, token, signature.
    for part in (
        "github.com",
        "pypi.internal.example",
        "s3cret-vcs-token",
        "X-Amz-Signature",
        "AKIA",
        "user",
        "://",
        "0123456789abcdef",
    ):
        assert part not in json.dumps(origin)


@pytest.mark.unit
@pytest.mark.parametrize(
    "direct_url, expected",
    [
        # A local checkout: the path is the useful fact, and it is this machine's own.
        (
            '{"url":"file:///home/u/Documents/ToolUniverse-fork","dir_info":{"editable":true}}',
            {
                "source": "local",
                "source_path": "/home/u/Documents/ToolUniverse-fork",
                "editable": True,
            },
        ),
        # A local archive: installed, not editable.
        (
            '{"url":"file:///home/u/Downloads/tooluniverse-1.0.tar.gz","archive_info":{"hashes":{}}}',
            {
                "source": "local",
                "source_path": "/home/u/Downloads/tooluniverse-1.0.tar.gz",
                "editable": None,
            },
        ),
        # A file URL with a query is not a plain path; it is not repeated either.
        (
            '{"url":"file:///home/u/Downloads/pkg.whl?token=s3cret-file-token"}',
            {"source": "remote", "source_path": None, "editable": None},
        ),
        ("", None),  # no PEP 610 record: installed by a tool that wrote none
        ("not json at all", None),  # unreadable record
        ('["not","an","object"]', None),
        # No URL in it: where it came from is unknown, but "editable" is still a fact.
        (
            '{"url":"","dir_info":{"editable":true}}',
            {"source": None, "source_path": None, "editable": True},
        ),
    ],
)
def test_distribution_origin_reports_a_local_path_and_nothing_invented(
    direct_url, expected
):
    """A local source is named by path; an absent or unreadable record yields nulls."""
    from tooluniverse.cli import _distribution_origin

    origin = _distribution_origin(direct_url)

    if expected is None:
        assert origin == {"source": None, "source_path": None, "editable": None}
    else:
        assert origin == expected


@pytest.mark.unit
def test_manifest_does_not_print_the_install_url(monkeypatch, capsys):
    """The whole document stays free of the URL the distribution was installed from."""
    import tooluniverse.cli as m

    class _Dist:
        version = "1.0.0"

        def locate_file(self, _path):
            return "/venv/lib/python3.12/site-packages"

        def read_text(self, name):
            return _TOKEN_URLS[1] if name == "direct_url.json" else None

    monkeypatch.setattr(m.importlib.metadata, "distribution", lambda name: _Dist())
    tu = _FakeTU({"t": _config("t")})

    out, err = _run(monkeypatch, capsys, tu, "--raw")

    document = json.loads(out)
    assert document["runtime"]["distribution"] == {
        "name": "tooluniverse",
        "version": "1.0.0",
        "path": "/venv/lib/python3.12/site-packages",
        "source": "remote",
        "source_path": None,
        "editable": None,
    }
    for part in ("internal.example", "X-Amz-Signature", "AKIA", "://", ".whl"):
        assert part not in out + err


# ── output and wiring ──────────────────────────────────────────────────────────


@pytest.mark.unit
def test_output_modes_json_raw_and_human(monkeypatch, capsys):
    """--json is pretty, --raw is one line, and both parse to the same document."""
    tu = _FakeTU(
        {"b_tool": _config("b_tool"), "a_tool": _config("a_tool")},
        gated={"g_tool": ["G_KEY"]},
    )

    pretty, _ = _run(monkeypatch, capsys, tu, "--json")
    raw, _ = _run(monkeypatch, capsys, tu, "--raw")
    human, _ = _run(monkeypatch, capsys, tu)

    document = json.loads(raw)
    assert json.loads(pretty) == document
    assert raw.count("\n") == 1 and pretty.count("\n") > 10
    assert list(document) == [
        "manifest_version",
        "command",
        "runtime",
        "environment",
        "load",
        "cache",
        "summary",
        "gated",
        "tools",
        "manifest_sha256",
    ]
    assert document["manifest_version"] == 1 and document["command"] == "tu tools"

    assert not human.startswith("{")
    assert f"manifest sha256:   {document['manifest_sha256']}" in human
    assert "2 loaded" in human and "1 gated (not loaded)" in human
    # One row per loaded tool, in name order, with a gated tool absent from the table.
    rows = [
        line for line in human.splitlines() if line.startswith(("a_tool ", "b_tool "))
    ]
    assert [line.split()[0] for line in rows] == ["a_tool", "b_tool"]
    assert not any(line.startswith("g_tool ") for line in human.splitlines())


@pytest.mark.unit
def test_human_rendering_names_the_reason_and_flags_a_version_disagreement():
    """What a person reads first: the mismatch, then what cannot run and why."""
    from tooluniverse.cli import _render_tools

    rendered = _render_tools(
        {
            "runtime": {
                "tooluniverse_version": "1.0.0",
                "pyproject_version": "1.5.12",
                "python_version": "3.12.13",
                "python_executable": "/venv/bin/python",
                "module_file": "/checkout/src/tooluniverse/__init__.py",
                "argv0": "/venv/bin/tu",
            },
            "load": {"workspace": None},
            "cache": {
                "cspec_runtime_dir": "/home/u/.tooluniverse/cspec_runtime",
                "cspec_runtime_dir_exists": False,
            },
            "summary": {
                "total_tools": 2,
                "availability": {"available": 1, "unavailable": 1, "unknown": 0},
                "categories": 2,
                "gated_not_loaded": 0,
            },
            "manifest_sha256": "ab12",
            "tools": [
                {
                    "name": "t_ok",
                    "category": "c",
                    "availability": "available",
                    "reasons": [],
                    "contract_sha256": "0123456789abcdef0123456789abcdef",
                },
                {
                    "name": "t_no",
                    "category": "c",
                    "availability": "unavailable",
                    "reasons": [{"reason": "missing_package", "name": "rdkit"}],
                    "contract_sha256": "fedcba9876543210fedcba9876543210",
                },
            ],
        }
    )

    assert (
        "version:          1.0.0  (the code running here declares 1.5.12)" in rendered
    )
    assert "launcher:         /venv/bin/tu" in rendered
    assert "cspec runtime:    /home/u/.tooluniverse/cspec_runtime  (absent)" in rendered
    assert (
        "2 loaded · 1 available · 1 unavailable · 0 unknown · 0 gated (not loaded)"
        in rendered
    )
    assert "t_ok" in rendered and "0123456789abcdef" in rendered
    unavailable_rows = [
        line for line in rendered.splitlines() if line.startswith("t_no ")
    ]
    assert len(unavailable_rows) == 1
    assert "unavailable" in unavailable_rows[0]
    assert "missing_package=rdkit" in unavailable_rows[0]
    # The table shows a prefix of the digest, never the whole of it.
    assert "0123456789abcdef0123456789abcdef" not in rendered

    # No disagreement to flag: the version line stays plain.
    same = _render_tools(
        {
            "runtime": {
                "tooluniverse_version": "1.5.12",
                "pyproject_version": "1.5.12",
            },
            "summary": {"availability": {}},
        }
    )
    assert rendered is not None and same.splitlines()[0] == "version:          1.5.12"


@pytest.mark.unit
def test_parser_registers_tools_without_paging_flags_and_leaves_list_as_it_was():
    """`tu tools` takes only the output flags; `tu list` keeps its own surface."""
    import tooluniverse.cli as m

    parser = m.build_parser()
    sub = next(
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )

    tools_options = {
        option
        for action in sub.choices["tools"]._actions
        for option in action.option_strings
    }
    assert tools_options == {"-h", "--help", "--json", "--raw"}
    assert sub.choices["tools"].get_default("func") is m.cmd_tools

    list_options = {
        option
        for action in sub.choices["list"]._actions
        for option in action.option_strings
    }
    assert list_options == {
        "-h",
        "--help",
        "--json",
        "--raw",
        "--mode",
        "--categories",
        "--category",
        "--fields",
        "--limit",
        "--offset",
        "--group-by-category",
    }
    assert sub.choices["list"].get_default("func") is m.cmd_list
    mode = next(a for a in sub.choices["list"]._actions if "--mode" in a.option_strings)
    assert mode.choices == [
        "names",
        "categories",
        "basic",
        "by_category",
        "summary",
        "custom",
    ]

    # `tu tools` is a valid command line and `tu tools --limit 5` is not one.
    assert parser.parse_args(["tools"]).func is m.cmd_tools
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(["tools", "--limit", "5"])
    assert exc.value.code == 2


@pytest.mark.unit
def test_a_failure_to_build_still_prints_a_json_error_and_exits_nonzero(
    monkeypatch, capsys
):
    """A --json caller gets something to parse, and the reason stays on stderr."""
    import tooluniverse.cli as m

    def boom(_tu):
        raise RuntimeError("registry unreadable")

    monkeypatch.setattr(m, "build_tool_manifest", boom)
    monkeypatch.setattr(m, "_get_tu", lambda: _FakeTU({"t": _config("t")}))
    args = m.build_parser().parse_args(["tools", "--json"])

    with pytest.raises(SystemExit) as exc:
        args.func(args)

    out, err = capsys.readouterr()
    assert exc.value.code == 1
    assert json.loads(out) == {
        "error": "could not build the tool manifest: registry unreadable"
    }
    assert "RuntimeError: registry unreadable" in err


# ── the real registry ──────────────────────────────────────────────────────────


@pytest.fixture
def real_tu(monkeypatch, tmp_path):
    """This checkout's full registry, with its result cache kept out of the home directory."""
    monkeypatch.setenv("TOOLUNIVERSE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.delenv("TOOLUNIVERSE_HOME", raising=False)
    from tooluniverse.execute_function import ToolUniverse

    instance = ToolUniverse()
    instance.load_tools()
    return instance


_CORE_TOOLS = (
    # the classifier and the resolver that authorises its CSpec path
    "ACMG_calculate_classification",
    "ClinGen_resolve_cspec",
    # the evidence tools the chain reads frequency, variant and literature facts from
    "gnomad_get_variant_populations",
    "MyVariant_query_variants",
    "ClinVar_search_variants",
    "PubMed_search_articles",
)


@pytest.mark.unit
def test_local_runtime_manifest_carries_the_acmg_cspec_and_data_tools(real_tu, capsys):
    """Against the real registry: complete, ordered, digested, and the core tools runnable here."""
    from tooluniverse.cli import build_tool_manifest

    with capsys.disabled():
        manifest = build_tool_manifest(real_tu)

    tools = manifest["tools"]
    by_name = {t["name"]: t for t in tools}

    # "Actually loaded" means the registry `run_one_function` resolves against.
    assert [t["name"] for t in tools] == sorted(real_tu.all_tool_dict)
    assert len(by_name) == len(tools) == len(real_tu.all_tool_dict)
    assert {t["name"] for t in real_tu.all_tools} == set(by_name)
    assert manifest["summary"]["total_tools"] == len(tools) > 1000
    assert manifest["manifest_sha256"] == _digest(tools)

    # Every digest is the documented one, over the config this process loaded.
    import tooluniverse.cli as m

    for tool in tools:
        contract = real_tu.all_tool_dict[tool["name"]]
        assert tool["contract_sha256"] == _digest(
            {k: contract[k] for k in m._CONTRACT_KEYS if k in contract}
        )

    # The chain this work exists for is present and nothing it declares is missing.
    for name in _CORE_TOOLS:
        assert name in by_name, f"{name} is not loaded"
        assert by_name[name]["availability"] == "available", by_name[name]
        assert by_name[name]["reasons"] == []
    assert by_name["ACMG_calculate_classification"]["type"] == "ClinicalCalculatorTool"
    assert by_name["ClinGen_resolve_cspec"]["category"] == "clingen"

    # The verdicts add up, and each unavailable tool says why.
    counts = manifest["summary"]["availability"]
    assert sum(counts.values()) == len(tools)
    assert counts["available"] > 0
    for tool in tools:
        if tool["availability"] == "available":
            assert tool["reasons"] == []
        else:
            assert tool["reasons"], tool["name"]

    # Credential-gated tools are declared, not loaded: listed apart, and absent above.
    gated_names = {g["name"] for g in manifest["gated"]}
    assert gated_names and not (gated_names & set(by_name))
    assert manifest["summary"]["gated_not_loaded"] == len(gated_names)

    # The runtime block reports both versions, so a disagreement is visible not inferred.
    import platform

    import tooluniverse

    runtime = manifest["runtime"]
    assert runtime["module_file"] == tooluniverse.__file__
    assert runtime["python_executable"] == sys.executable
    assert runtime["python_version"] == platform.python_version()
    if Path(tooluniverse.__file__).resolve().is_relative_to(_SRC):
        assert runtime["pyproject_version"] is not None
    else:
        assert runtime["pyproject_version"] is None
        assert runtime["tooluniverse_version"] == runtime["distribution"]["version"]
    # The distribution's origin is a fact and maybe a path -- never its URL.
    distribution = runtime["distribution"]
    assert distribution is not None
    assert set(distribution) == {
        "name",
        "version",
        "path",
        "source",
        "source_path",
        "editable",
    }
    assert distribution["source"] in (
        None,
        "local",
        "remote",
    )  # wheel without PEP 610 metadata
    assert "://" not in json.dumps(distribution)


@pytest.mark.integration
def test_e2e_tools_json_stdout_is_clean_and_byte_reproducible(tmp_path):
    """Two fresh interpreters print the same bytes on stdout and nothing else."""
    env = {
        **os.environ,
        "PYTHONPATH": _SRC,
        "TOOLUNIVERSE_STDIO_MODE": "1",
        "TOOLUNIVERSE_CACHE_DIR": str(tmp_path / "cache"),
    }
    outputs = []
    for _ in range(2):
        completed = subprocess.run(
            [sys.executable, "-m", "tooluniverse.cli", "tools", "--raw"],
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
        )
        assert completed.returncode == 0, completed.stderr[-2000:]
        assert completed.stdout.count("\n") == 1
        outputs.append(completed.stdout)

    # A fresh process has a fresh hash seed: equal bytes mean no digest leaked one.
    assert outputs[0] == outputs[1]
    document = json.loads(outputs[0])
    assert len(document["tools"]) == document["summary"]["total_tools"] > 1000
    for name in _CORE_TOOLS:
        assert name in {t["name"] for t in document["tools"]}
