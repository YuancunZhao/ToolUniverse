"""Offline regression for a local GN095 v1.0 request with three gnomAD observations.

PYTHONPATH=src .venv/bin/python scripts/verify_gn095_frequency.py REQUEST SNAPSHOT EXOME GENOME JOINT
Each argument is a JSON file path. Reads only, and emits no case identifiers.
"""

import argparse
import json
import os
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("observations", nargs=3, type=Path)
    args = parser.parse_args()
    (folder,) = {p.resolve().parent for p in args.observations}
    os.environ["TOOLUNIVERSE_CSPEC_RUNTIME_DIR"] = str(args.snapshot.resolve().parent)
    os.environ["TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR"] = str(folder)
    from tooluniverse.acmg_population_frequency import (
        assess_population_frequency,
        review_population_frequency_receipt,
    )
    from tooluniverse.cspec_runtime import load_cspec_snapshot

    request = json.loads(args.request.read_text())
    expected = {"PM2": ("<=", 0.00004), "BA1": (">=", 0.001), "BS1": (">=", 0.0002)}
    result = assess_population_frequency(
        dict(
            variant_context=request["variant_context"],
            resolution_id=args.snapshot.stem,
            frequency_observation_ids=[p.stem for p in args.observations],
            criteria=list(expected),
            mode="formal",
        )
    )["data"]
    print(result["assessment_status"])
    assert result["assessment_status"] == "assessed"
    assert result["authority"]["id"] == "GN095"
    rows = result["evaluation"]
    assert {r["criterion"] for r in rows} == set(expected)
    for row in rows:
        code, rule = row["criterion"], row["rule"]
        print(
            code, rule["measure"], rule["comparator"], rule["threshold"], row["status"]
        )
        assert (rule["comparator"], rule["threshold"]) == expected[code]
        assert row["status"] == "not_met"
    replay = review_population_frequency_receipt(
        result["receipt"],
        load_cspec_snapshot(args.snapshot.stem),
        request["variant_context"],
        request["evidence"],
    )
    assert not replay["review_reasons"], replay["review_reasons"]
    assert len(replay["frequency_validations"]) == 3
    print("receipt replay passed")


if __name__ == "__main__":
    main()
