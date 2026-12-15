"""Production-data trust checks independent of the classification thresholds."""

import pytest

from tooluniverse.frequency_evidence import generic_observation_problem

VALID = dict(
    source={"api_url": "https://gnomad.broadinstitute.org/api"},
    dataset="gnomad_r4",
    dataset_release="4.1",
    reference_genome="GRCh38",
    callset="joint",
    ac=0,
    an=5000,
    af=0.0,
)


@pytest.mark.parametrize(
    "change",
    [
        {"source": {}},
        {"an": 0},
        {"an": None},
        {"ac": -1},
        {"ac": None},
        {"ac": False},
        {"ac": 5001},
        {"af": 0.1},
        {"lookup_status": "not_found"},
        {"lookup_status": "rate_limited"},
        {"reference_genome": "GRCh37"},
        {"dataset_release": None},
        {"callset": "unknown"},
        {"degraded": True},
    ],
)
def test_an_unusable_observation_cannot_authorize_a_frequency_code(change):
    assert generic_observation_problem(dict(VALID, **change))


def test_real_zero_and_positive_counts_are_distinct_from_failed_lookups():
    assert generic_observation_problem(VALID) is None
    assert generic_observation_problem(dict(VALID, ac=1, af=1 / 5000)) is None
