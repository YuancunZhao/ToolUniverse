"""Defensive contracts for public CSpec and gnomAD snapshot loaders."""

import hashlib
import json

import pytest

from tooluniverse.cspec_runtime import load_cspec_snapshot
from tooluniverse.frequency_evidence import (
    load_frequency_observation,
    store_frequency_observation,
)

pytestmark = pytest.mark.unit


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _write_snapshot(tmp_path):
    identity = {"spec_id": "GN094", "version": "1.0", "rule_set_id": "rules"}
    scene = {
        "gene": "TESTGENE",
        "mondo_id": "MONDO:0000001",
        "inheritance_id": "HP:0000006",
        "criterion": None,
    }
    material = {
        "identity": identity,
        "scene": scene,
        "resolution_status": "resolved",
        "public": "synthetic rules",
    }
    digest = hashlib.sha256(_canonical(material).encode("utf-8")).hexdigest()
    resolution_id = f"cspec_{digest}"
    response = {
        "resolution_id": resolution_id,
        "resolution_status": "resolved",
        "spec_id": "GN094",
        "version": "1.0",
        "rule_set_id": "rules",
        "scene": scene,
        "historical": False,
        "material_sha256": digest,
    }
    snapshot = {
        "resolution_id": resolution_id,
        "material_sha256": digest,
        "scene": scene,
        "response": response,
        "public_material": material,
    }
    (tmp_path / f"{resolution_id}.json").write_text(_canonical(snapshot))
    return resolution_id, snapshot


def _rebind(snapshot):
    digest = hashlib.sha256(
        _canonical(snapshot["public_material"]).encode("utf-8")
    ).hexdigest()
    resolution_id = f"cspec_{digest}"
    snapshot["resolution_id"] = resolution_id
    snapshot["material_sha256"] = digest
    snapshot["response"]["resolution_id"] = resolution_id
    snapshot["response"]["material_sha256"] = digest
    return resolution_id


@pytest.mark.parametrize(
    "snapshot_id",
    ["../outside", "cspec_short", "cspec_" + "g" * 64, "cspec_" + "0" * 63],
)
def test_snapshot_id_is_validated_before_path_construction(tmp_path, snapshot_id):
    with pytest.raises(ValueError, match="invalid CSpec snapshot_id"):
        load_cspec_snapshot(snapshot_id, tmp_path)


def test_snapshot_symlink_is_rejected(tmp_path):
    resolution_id, _ = _write_snapshot(tmp_path)
    outside = tmp_path / "outside.json"
    outside.write_text("{}")
    path = tmp_path / f"{resolution_id}.json"
    path.unlink()
    path.symlink_to(outside)

    with pytest.raises(ValueError, match="symlink"):
        load_cspec_snapshot(resolution_id, tmp_path)


def test_snapshot_recomputes_public_material_hash(tmp_path):
    resolution_id, snapshot = _write_snapshot(tmp_path)
    snapshot["public_material"]["public"] = "tampered"
    (tmp_path / f"{resolution_id}.json").write_text(_canonical(snapshot))

    with pytest.raises(ValueError, match="material_sha256"):
        load_cspec_snapshot(resolution_id, tmp_path)


def test_snapshot_response_identity_must_match_material(tmp_path):
    resolution_id, snapshot = _write_snapshot(tmp_path)
    snapshot["response"]["spec_id"] = "GN003"
    (tmp_path / f"{resolution_id}.json").write_text(_canonical(snapshot))

    with pytest.raises(ValueError, match="identity"):
        load_cspec_snapshot(resolution_id, tmp_path)


def test_snapshot_status_must_match_hashed_material(tmp_path):
    resolution_id, snapshot = _write_snapshot(tmp_path)
    snapshot["response"]["resolution_status"] = "no_applicable_spec"
    (tmp_path / f"{resolution_id}.json").write_text(_canonical(snapshot))

    with pytest.raises(ValueError, match="resolution_status"):
        load_cspec_snapshot(resolution_id, tmp_path)


def test_resolved_snapshot_requires_complete_specification_identity(tmp_path):
    _, snapshot = _write_snapshot(tmp_path)
    snapshot["response"]["rule_set_id"] = None
    snapshot["public_material"]["identity"]["rule_set_id"] = None
    resolution_id = _rebind(snapshot)
    (tmp_path / f"{resolution_id}.json").write_text(_canonical(snapshot))

    with pytest.raises(ValueError, match="identity"):
        load_cspec_snapshot(resolution_id, tmp_path)


def test_no_applicable_snapshot_cannot_carry_specification_identity(tmp_path):
    _, snapshot = _write_snapshot(tmp_path)
    snapshot["response"]["resolution_status"] = "no_applicable_spec"
    snapshot["public_material"]["resolution_status"] = "no_applicable_spec"
    resolution_id = _rebind(snapshot)
    (tmp_path / f"{resolution_id}.json").write_text(_canonical(snapshot))

    with pytest.raises(ValueError, match="identity"):
        load_cspec_snapshot(resolution_id, tmp_path)


@pytest.mark.parametrize(
    "observation_id",
    ["../outside", "gnomad_short", "gnomad_" + "g" * 64, "gnomad_" + "0" * 63],
)
def test_observation_id_is_validated_before_path_construction(
    tmp_path, monkeypatch, observation_id
):
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="invalid frequency observation_id"):
        load_frequency_observation(observation_id)


def test_observation_symlink_and_tampering_are_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))
    observation_id = store_frequency_observation(
        {
            "variant_id": "1-100-A-G",
            "reference_genome": "GRCh38",
            "dataset": "gnomad_r4",
            "dataset_release": "4.1",
            "callset": "joint",
        }
    )
    path = tmp_path / f"{observation_id}.json"
    observation = json.loads(path.read_text())
    observation["dataset_release"] = "4.0"
    path.write_text(json.dumps(observation))

    with pytest.raises(ValueError, match="observation_id"):
        load_frequency_observation(observation_id)

    outside = tmp_path / "outside.json"
    outside.write_text("{}")
    path.unlink()
    path.symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        load_frequency_observation(observation_id)
