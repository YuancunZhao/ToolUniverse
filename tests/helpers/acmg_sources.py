"""Explicit synthetic sources for arithmetic-only tests. Never touch the user's store."""

import pytest
from tooluniverse.cspec_runtime import _freeze
from tooluniverse.frequency_evidence import store_frequency_observation


@pytest.fixture
def isolated_receipts(tmp_path, monkeypatch):
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path / "cspec"))
    monkeypatch.setenv(
        "TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path / "frequency")
    )


def source_record(record):
    if record.get("status") == "met":
        code = record["criterion"]
        obs = next(iter(record.get("evidence_ids") or []), code)
        record.setdefault(
            "source_facts",
            [
                dict(
                    source_id="fixture",
                    subject_id="example",
                    observation_type="synthetic",
                    observation_id=obs,
                )
            ],
        )
        if code in ("PS3", "BS3"):
            record.setdefault("assay_type", "protein_function")
    return record


def bind_test_request(request):
    ctx = request["variant_context"]
    rule = request["rule_context"]
    if rule.get("cspec_lookup_status") != "no_released_spec":
        return request
    if "resolution_id" not in rule:
        scene = dict(
            gene=ctx.get("gene"),
            mondo_id=ctx.get("disease"),
            inheritance_id="HP:0000006",
            criterion=None,
        )
        data = _freeze(
            {},
            "no_applicable_spec",
            {"status": "success", "data": [], "index_provenance": {"fixture": True}},
            None,
            scene,
            "current_index_exhausted",
        )["data"]
        rule["resolution_id"] = data["resolution_id"]
    for record in request["evidence"]:
        if (
            not isinstance(record, dict)
            or record.get("status") != "met"
            or "criterion" not in record
        ):
            continue
        source_record(record)
        if record["criterion"] in ("PM2", "BA1", "BS1"):
            ctx.setdefault("genomic_id", "1-100-C-T")
            ctx.setdefault("reference_genome", "GRCh38")
            ac = 0 if record["criterion"] == "PM2" else 5000
            oid = store_frequency_observation(
                dict(
                    variant_id=ctx["genomic_id"],
                    reference_genome=ctx["reference_genome"],
                    dataset="gnomad_r4",
                    dataset_release="4.1",
                    callset="joint",
                    ac=ac,
                    an=10000,
                    af=ac / 10000,
                    filters=[],
                    source={"synthetic": True, "api_url": "https://gnomad.broadinstitute.org/api"},
                )
            )
            record.setdefault("frequency_observation_ids", [oid])
    return request
