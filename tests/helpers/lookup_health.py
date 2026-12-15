"""Prime the public health checks when a test supplies only a business response."""

import pytest


@pytest.fixture(autouse=True)
def healthy_catalog():
    from tooluniverse.gnomad_tool import GNOMAD_SELF_TEST_CACHE
    from tooluniverse.mygene_tool import MYVARIANT_SELF_TEST_CACHE, MyVariantTool

    for dataset, assembly in (
        ("gnomad_r4", "GRCh38"),
        ("gnomad_r3", "GRCh38"),
        ("gnomad_r2_1", "GRCh37"),
    ):
        GNOMAD_SELF_TEST_CACHE.store(
            ("https://gnomad.broadinstitute.org/api", dataset, assembly),
            {"passed": True},
        )
    for assembly in ("hg19", "hg38"):
        MYVARIANT_SELF_TEST_CACHE.store(
            (MyVariantTool.MYVARIANT_BASE_URL, "query", assembly), {"passed": True}
        )
    yield
    GNOMAD_SELF_TEST_CACHE.clear()
    MYVARIANT_SELF_TEST_CACHE.clear()
