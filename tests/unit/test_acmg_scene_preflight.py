"""Contract tests for ACMG_check_gene_disease_scene (scene preflight).

Every row is synthetic and shaped like the public GenCC submissions export and
the public ClinGen gene-disease validity file (both read on 2026-12-07). The
disease and gene identifiers are the public HH15 / HS6ST1 and HH26 / TCF12
pairing that the bundled curated subtype map cites. No test reaches the network.
"""

import hashlib
import io
import json
import threading
import time
from pathlib import Path

import jsonschema
import pytest
import requests
import urllib3.response

from tooluniverse import acmg_scene_preflight, gencc_tool
from tooluniverse.acmg_scene_preflight import (
    CLINGEN_GENE_VALIDITY_URL,
    GENCC_TSV_URL,
    TOOL_NAME,
    ProviderUnavailable,
    _validate_subtype_map,
    check_gene_disease_scene,
)
from tooluniverse.clinical_calculators_tool import (
    ClinicalCalculatorTool,
    _acmg_classification,
)
from tooluniverse.gencc_tool import GenCCTool, _gencc_cache

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def own_shared_gencc_cache(monkeypatch, tmp_path):
    """Each test's shared GenCC cache is a directory of its own.

    A test that goes through the real loader publishes what it downloads.
    Pointed at a directory of the test's own, nothing it publishes reaches
    another test, whatever TOOLUNIVERSE_CACHE_DIR the environment names, and
    nothing reaches the cache a real user's calls read. A test that wants a
    different directory sets it itself.
    """
    monkeypatch.setenv("TOOLUNIVERSE_GENCC_CACHE_DIR", str(tmp_path / "gencc"))


ROOT = Path(__file__).resolve().parents[2]
HH15 = "MONDO:0013946"  # hypogonadotropic hypogonadism 15, curated gene HS6ST1
HH26 = "MONDO:0030534"  # hypogonadotropic hypogonadism 26, curated gene TCF12
AD = "HP:0000006"
AR = "HP:0000007"
UNKNOWN_MOI = "HP:0000005"
MEDGEN_HH15 = "https://www.ncbi.nlm.nih.gov/medgen/766891"
GTR_HH26 = "https://www.ncbi.nlm.nih.gov/gtr/conditions/C5676903/"
GENCC_HH26 = "https://thegencc.org/submissions/SGC-121515.2"

_GENCC_CURIE = {
    "Definitive": "GENCC:100001",
    "Strong": "GENCC:100002",
    "Moderate": "GENCC:100003",
    "Limited": "GENCC:100004",
    "Disputed Evidence": "GENCC:100005",
    "Refuted Evidence": "GENCC:100006",
    "No Known Disease Relationship": "GENCC:100008",
    "Supportive": "GENCC:100009",
}
_MOI_TITLE = {
    AD: "Autosomal dominant",
    AR: "Autosomal recessive",
    UNKNOWN_MOI: "Unknown",
}


def gencc_row(
    gene,
    mondo,
    classification="Strong",
    moi=AD,
    submitter="Synthetic Submitter",
    submitted_symbol=None,
):
    """One synthetic GenCC export row, with the export's own column names."""
    return {
        "uuid": f"GENCC_900000-HGNC_0-{gene}-{mondo}-{moi}",
        "gene_curie": "HGNC:0",
        "gene_symbol": gene,
        "disease_curie": mondo,
        "disease_title": f"synthetic disease {mondo}",
        "disease_original_curie": mondo,
        "disease_original_title": f"SYNTHETIC DISEASE {mondo}",
        "classification_curie": _GENCC_CURIE[classification],
        "classification_title": classification,
        "moi_curie": moi,
        "moi_title": _MOI_TITLE.get(moi, moi),
        "submitter_curie": "",
        "submitter_title": submitter,
        "submitted_as_hgnc_id": "",
        "submitted_as_hgnc_symbol": submitted_symbol or gene,
        "submitted_as_date": "2025-01-17T00:00:00.000000Z",
        "submitted_as_public_report_url": "https://panelapp.example",
        "submitted_as_pmids": "23354436, 32620954",
        "submitted_as_submission_id": "synthetic-0001",
        "submitted_run_date": "2026-04-05",
    }


def clingen_row(gene, mondo, classification="Definitive", moi="AD"):
    """One synthetic ClinGen gene-validity row, with the file's column names."""
    return {
        "GENE SYMBOL": gene,
        "GENE ID (HGNC)": "HGNC:0",
        "DISEASE LABEL": f"synthetic disease {mondo}",
        "DISEASE ID (MONDO)": mondo,
        "MOI": moi,
        "SOP": "SOP8",
        "CLASSIFICATION": classification,
        "ONLINE REPORT": f"https://search.clinicalgenome.org/kb/gene-validity/{gene}",
        "CLASSIFICATION DATE": "2021-01-28T17:00:00.000Z",
        "GCEP": "Synthetic Gene Curation Expert Panel",
    }


def check(
    gene,
    mondo,
    inheritance,
    gencc_rows=(),
    clingen_rows=(),
    gencc_error=None,
    clingen_error=None,
):
    """Run the preflight over injected sources; the ClinGen adapter is gene-scoped."""

    def gencc():
        if gencc_error:
            raise ProviderUnavailable("gencc", gencc_error)
        return {
            "rows": list(gencc_rows),
            "provenance": {
                "etag": '"synthetic"',
                "last_modified": "Sat, 05 Dec 2026 00:00:00 GMT",
                "sha256": "b" * 64,
                "row_count": len(gencc_rows),
            },
        }

    def clingen_gene_validity(requested_gene):
        if clingen_error:
            raise ProviderUnavailable("clingen_gene_validity", clingen_error)
        rows = [
            row for row in clingen_rows if row["GENE SYMBOL"].upper() == requested_gene
        ]
        return {
            "rows": rows,
            "provenance": {
                "url": CLINGEN_GENE_VALIDITY_URL,
                "rows_returned": len(rows),
                "curated_genes_in_file": 3746,
            },
        }

    return check_gene_disease_scene(
        {"gene": gene, "mondo_id": mondo, "inheritance_id": inheritance},
        gencc=gencc,
        clingen_gene_validity=clingen_gene_validity,
    )


def codes(result):
    return [reason["code"] for reason in result["reasons"]]


# --------------------------------------------------------------------------- #
# Request validation: exact identifiers only
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "arguments, fragment",
    [
        ({"mondo_id": HH15, "inheritance_id": AD}, "gene"),
        ({"gene": "chr15:57523362", "mondo_id": HH15, "inheritance_id": AD}, "HGNC"),
        ({"gene": "TCF12", "inheritance_id": AD}, "mondo_id"),
        (
            {
                "gene": "TCF12",
                "mondo_id": "HH15 (MONDO:0013946; OMIM:614880)",
                "inheritance_id": AD,
            },
            "composite display string",
        ),
        ({"gene": "TCF12", "mondo_id": "OMIM:614880", "inheritance_id": AD}, "OMIM"),
        (
            {
                "gene": "TCF12",
                "mondo_id": "hypogonadotropic hypogonadism 15",
                "inheritance_id": AD,
            },
            "free text",
        ),
        (
            {"gene": "TCF12", "mondo_id": "HH15", "inheritance_id": AD},
            "not a MONDO identifier",
        ),
        (
            {"gene": "TCF12", "mondo_id": "MONDO:15", "inheritance_id": AD},
            "not a MONDO identifier",
        ),
        ({"gene": "TCF12", "mondo_id": HH15, "inheritance_id": 5}, "inheritance_id"),
        (
            {"gene": "TCF12", "mondo_id": HH15, "inheritance_id": AD, "disease": HH15},
            "unexpected",
        ),
    ],
)
def test_malformed_requests_are_errors_that_never_read_a_source(arguments, fragment):
    def never():
        raise AssertionError("no source may be read for a malformed request")

    with pytest.raises(ValueError, match="ACMG_check_gene_disease_scene") as error:
        check_gene_disease_scene(
            arguments, gencc=never, clingen_gene_validity=lambda gene: never()
        )
    assert fragment in str(error.value)


def test_composite_display_string_names_the_exact_field_and_extracts_nothing():
    composite = "Hypogonadotropic hypogonadism 15 (MONDO:0013946)"
    with pytest.raises(ValueError) as error:
        check_gene_disease_scene(
            {"gene": "TCF12", "mondo_id": composite, "inheritance_id": AD}
        )
    message = str(error.value)
    assert "data.scene.mondo_id" in message
    assert "does not extract an identifier from surrounding text" in message
    assert "MONDO:0013946'" in message  # the accepted forms are spelled out


@pytest.mark.parametrize(
    "raw",
    [
        "MONDO:0013946",
        "mondo:0013946",
        "MONDO_0013946",
        "0013946",
        "MONDO:0013946/",
        "http://purl.obolibrary.org/obo/MONDO_0013946",
    ],
)
def test_resolver_normalizations_of_the_same_mondo_id_are_accepted(raw):
    result = check("HS6ST1", raw, AD)

    assert result["scene"]["mondo_id"] == HH15


@pytest.mark.parametrize(
    "raw, expected",
    [("AD", AD), ("ad", AD), ("Autosomal dominant inheritance", AD)],
)
def test_resolver_inheritance_forms_are_echoed_like_the_resolver(raw, expected):
    result = check("TCF12", HH26, raw, gencc_rows=[gencc_row("TCF12", HH26)])

    assert result["scene"]["inheritance_id"] == expected
    assert result["status"] == "consistent"


# --------------------------------------------------------------------------- #
# Adopted rule: curated subtype gene mismatch
# --------------------------------------------------------------------------- #
def test_requested_gene_of_another_genes_subtypes_disease_is_a_conflict():
    result = check("HS6ST1", HH26, AD)

    assert result["status"] == "conflict"
    assert result["rule"] == "curated_subtype_gene_mismatch"
    assert result["curated_subtype"]["gene_symbol"] == "TCF12"
    assert result["curated_subtype"]["gene_matches_request"] is False
    # The reverse direction of the same pairing conflicts too.
    reverse = check("TCF12", HH15, AD)
    assert reverse["rule"] == "curated_subtype_gene_mismatch"
    assert reverse["curated_subtype"]["gene_symbol"] == "HS6ST1"


def test_subtype_conflict_keeps_the_exact_identifiers_and_citations():
    result = check("TCF12", HH15, AD)
    entry = result["curated_subtype"]

    assert entry["mondo_id"] == HH15
    assert entry["omim_id"] == "OMIM:614880"
    assert entry["hgnc_id"] == "HGNC:5201"
    cited = {item["url"] for item in entry["citations"]}
    assert MEDGEN_HH15 in cited
    assert any(url.startswith("https://www.ebi.ac.uk/ols4/") for url in cited)
    assert all(item["retrieved_on"] == "2026-12-07" for item in entry["citations"])
    # No cited source states an inheritance for HH15, so none is claimed.
    assert entry["inheritance_stated_by_citations"] == []
    for citation in entry["citations"]:
        assert citation["inheritance_id"] is None


def test_subtype_conflict_message_is_about_one_term_and_names_no_inheritance():
    result = check("HS6ST1", HH26, AD)

    message = result["message"]
    assert HH26 in message and "TCF12" in message and "HS6ST1" in message
    assert GTR_HH26 in message
    assert "does not say that other terms of the disease family exclude" in message
    assert "states no inheritance" in message
    assert "not a statement about ClinGen specifications" in message


def test_subtype_conflict_stands_when_no_source_can_be_read():
    result = check(
        "HS6ST1",
        HH26,
        AD,
        gencc_error="Timeout: 120s",
        clingen_error="HTTP 503",
    )

    assert result["status"] == "conflict"
    assert result["sources"]["gencc"]["status"] == "unavailable"
    assert result["sources"]["clingen_gene_validity"]["status"] == "unavailable"


def test_gene_matching_the_curated_subtype_never_conflicts():
    for gene, mondo in (("TCF12", HH26), ("HS6ST1", HH15)):
        result = check(gene, mondo, AR, gencc_rows=[gencc_row(gene, mondo)])
        assert result["status"] == "unverified", (gene, mondo)
        assert result["rule"] is None


def test_unknown_inheritance_applies_no_conflict_rule_but_discloses_it():
    for inheritance in (None, "", "unknown"):
        result = check("HS6ST1", HH26, inheritance)
        assert result["status"] == "unverified", inheritance
        assert result["rule"] is None
        assert codes(result) == ["inheritance_unknown"]
        assert [item["rule"] for item in result["pending_conflicts"]] == [
            "curated_subtype_gene_mismatch"
        ]
        assert "TCF12" in result["pending_conflicts"][0]["message"]


def test_unrecognized_inheritance_is_unverified_with_the_accepted_forms():
    result = check("TCF12", HH26, "autosomal dominant or recessive")

    assert result["status"] == "unverified"
    assert codes(result) == ["inheritance_unknown"]
    assert "not a recognized inheritance form" in result["reasons"][0]["message"]


# --------------------------------------------------------------------------- #
# Adopted rule: exact scene refuted
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "source, row",
    [
        ("gencc", gencc_row("TCF12", HH26, "Refuted Evidence", AD)),
        ("clingen_gene_validity", clingen_row("TCF12", HH26, "Refuted", "AD")),
    ],
)
def test_exact_scene_refutation_is_a_conflict(source, row):
    gencc_rows = [row] if source == "gencc" else []
    clingen_rows = [row] if source != "gencc" else []
    result = check("TCF12", HH26, AD, gencc_rows=gencc_rows, clingen_rows=clingen_rows)

    assert result["status"] == "conflict"
    assert result["rule"] == "scene_refuted"
    assert result["exact_scene_records"][0]["stance"] == "refutes"
    # The message is what the workflow carries into blocking_issues, verbatim:
    # it names the tool, the rule and the record that refuted the scene.
    assert result["message"].startswith(
        "ACMG_check_gene_disease_scene [scene_refuted]: "
    )
    assert "Refuted" in result["message"]


def test_refutation_and_support_of_the_exact_scene_are_both_listed_for_review():
    result = check(
        "TCF12",
        HH26,
        AD,
        gencc_rows=[
            gencc_row("TCF12", HH26, "Strong", AD, "Supporting Submitter"),
            gencc_row("TCF12", HH26, "Refuted Evidence", AD, "Refuting Submitter"),
        ],
    )

    assert result["status"] == "conflict"
    assert "Refuting Submitter" in result["message"]
    # The supporting side is named once, in the structured records.
    submitters = {
        record["citation"]["submitter"] for record in result["exact_scene_records"]
    }
    assert submitters == {"Supporting Submitter", "Refuting Submitter"}
    assert len(result["notes"]) == 1
    assert "support the scene and disagree with the refutation" in result["notes"][0]
    assert "Supporting Submitter" not in result["notes"][0]


# --------------------------------------------------------------------------- #
# Coordinator decision (2026-12-07): "No Known Disease Relationship" is not a
# refutation. It is insufficient evidence: unverified, never a conflict.
# --------------------------------------------------------------------------- #
NKDR_GENCC = gencc_row("TCF12", HH26, "No Known Disease Relationship", AD)
NKDR_CLINGEN = clingen_row("TCF12", HH26, "No Known Disease Relationship", "AD")


@pytest.mark.parametrize(
    "gencc_rows, clingen_rows",
    [([NKDR_GENCC], []), ([], [NKDR_CLINGEN])],
    ids=["gencc", "clingen"],
)
def test_no_known_disease_relationship_is_unverified_not_a_conflict(
    gencc_rows, clingen_rows
):
    result = check("TCF12", HH26, AD, gencc_rows=gencc_rows, clingen_rows=clingen_rows)

    assert result["status"] == "unverified"
    assert result["rule"] is None
    assert result["exact_scene_records"][0]["stance"] == "no_relationship"
    assert "no_known_disease_relationship" in codes(result)
    reason = result["reasons"][0]
    assert reason["code"] == "no_known_disease_relationship"
    assert "It is not a refutation" in reason["message"]
    assert "no_known_disease_relationship" in result["message"]


def test_no_known_disease_relationship_beside_support_leaves_the_scene_unverified():
    result = check(
        "TCF12",
        HH26,
        AD,
        gencc_rows=[
            gencc_row("TCF12", HH26, "Strong", AD, "Supporting Submitter"),
            gencc_row("TCF12", HH26, "No Known Disease Relationship", AD, "Sceptic"),
        ],
    )

    # Supported, but a submitter states no known relationship: not consistent.
    assert result["status"] == "unverified"
    assert result["rule"] is None
    assert codes(result) == ["no_known_disease_relationship"]
    assert "Sceptic" in result["reasons"][0]["message"]
    assert any("Supporting Submitter" in note for note in result["notes"])


@pytest.mark.parametrize(
    "inheritance, inheritance_reason",
    [
        # Stated on the record but not the requested one.
        ("AR", "inheritance_mismatch"),
        # Unstated on the record: it cannot be excluded from the requested triple.
        (UNKNOWN_MOI, "inheritance_not_stated"),
    ],
    ids=["other-inheritance", "no-inheritance"],
)
def test_no_known_disease_relationship_never_leaves_the_exact_rule(
    inheritance, inheritance_reason
):
    result = check(
        "TCF12",
        HH26,
        AD,
        gencc_rows=[
            gencc_row("TCF12", HH26, "No Known Disease Relationship", inheritance)
        ],
    )

    assert result["status"] == "unverified"
    assert result["rule"] is None
    # The statement is about the gene-disease pair whatever inheritance it names.
    assert codes(result) == [
        "no_known_disease_relationship",
        inheritance_reason,
        "inconclusive_validity_classification",
    ]


def test_no_known_disease_relationship_is_not_a_pending_conflict():
    def pending(classification):
        result = check(
            "TCF12",
            HH26,
            None,
            gencc_rows=[gencc_row("TCF12", HH26, classification, AD)],
        )
        assert result["status"] == "unverified"
        return [item["rule"] for item in result["pending_conflicts"]]

    # TCF12 is the gene the map names for HH26, so only a record rule could pend.
    assert pending("No Known Disease Relationship") == []
    # The contrast: an explicit Refuted verdict does pend, labelled as not applied.
    assert pending("Refuted Evidence") == ["scene_refuted"]
    labelled = check(
        "TCF12",
        HH26,
        None,
        gencc_rows=[gencc_row("TCF12", HH26, "Refuted Evidence", AD)],
    )
    assert labelled["pending_conflicts"][0]["message"].startswith(
        "Not a conflict on this call"
    )


def test_refutation_under_another_inheritance_or_without_one_never_conflicts():
    other_mode = check(
        "TCF12", HH26, AD, gencc_rows=[gencc_row("TCF12", HH26, "Refuted Evidence", AR)]
    )
    no_mode = check(
        "TCF12",
        HH26,
        AD,
        gencc_rows=[gencc_row("TCF12", HH26, "Refuted Evidence", UNKNOWN_MOI)],
    )

    assert other_mode["status"] == "unverified"
    assert other_mode["rule"] is None
    assert no_mode["status"] == "unverified"
    assert no_mode["rule"] is None
    assert codes(other_mode) == [
        "inheritance_mismatch",
        "inconclusive_validity_classification",
    ]


def test_support_beside_an_unstated_inheritance_refutation_is_source_disagreement():
    result = check(
        "TCF12",
        HH26,
        AD,
        gencc_rows=[
            gencc_row("TCF12", HH26, "Strong", AD, "Supporting Submitter"),
            gencc_row(
                "TCF12", HH26, "Refuted Evidence", UNKNOWN_MOI, "Refuting Submitter"
            ),
        ],
    )

    assert result["status"] == "unverified"
    assert "source_disagreement" in codes(result)
    assert "Refuting Submitter" in result["reasons"][0]["message"]


# --------------------------------------------------------------------------- #
# Nothing else conflicts
# --------------------------------------------------------------------------- #
def test_general_absence_is_unverified_not_conflict():
    result = check("TCF12", "MONDO:9999999", AD)

    assert result["status"] == "unverified"
    assert codes(result) == ["no_exact_scene_record"]
    assert result["curated_subtype"] is None


def test_a_similar_disease_name_under_the_gene_is_not_matched():
    result = check(
        "HS6ST1",
        HH15,
        AD,
        gencc_rows=[
            dict(
                gencc_row("HS6ST1", "MONDO:0013947", "Definitive", AD),
                disease_title="hypogonadotropic hypogonadism 15 with anosmia",
            )
        ],
    )

    assert result["status"] == "unverified"
    # The name is not compared: the record belongs to another exact term.
    assert result["exact_scene_records"] == []
    assert codes(result) == ["no_exact_scene_record"]


def test_the_same_disease_under_another_gene_never_conflicts_by_itself():
    result = check(
        "TCF12",
        "MONDO:7777777",
        AD,
        gencc_rows=[
            gencc_row(
                "HS6ST1", "MONDO:7777777", "Definitive", AD, "Other Gene Submitter"
            )
        ],
    )

    assert result["status"] == "unverified"
    assert result["rule"] is None
    assert codes(result) == ["no_exact_scene_record", "alternative_gene_only"]
    assert result["other_gene"]["total"] == 1
    assert result["other_gene"]["genes"] == ["HS6ST1"]


def test_a_broader_or_narrower_term_under_the_gene_is_not_the_exact_disease():
    parent = "MONDO:0018555"  # hypogonadotropic hypogonadism, parent of both subtypes
    result = check(
        "HS6ST1",
        HH15,
        AD,
        gencc_rows=[gencc_row("HS6ST1", parent, "Definitive", AD)],
    )

    assert result["status"] == "unverified"
    assert result["exact_scene_records"] == []


def test_records_stating_no_inheritance_cannot_confirm_or_conflict():
    result = check(
        "TCF12",
        HH26,
        AD,
        gencc_rows=[gencc_row("TCF12", HH26, "Refuted Evidence", UNKNOWN_MOI)],
    )

    assert result["status"] == "unverified"
    assert result["rule"] is None
    # The refutation is disclosed, but its inheritance cannot be compared.
    assert codes(result) == [
        "source_disagreement",
        "inheritance_not_stated",
        "inconclusive_validity_classification",
    ]


def test_provider_failure_is_unverified_and_never_evidence():
    both = check(
        "TCF12",
        HH26,
        AD,
        gencc_error="Timeout: 120s",
        clingen_error="HTTP 503",
    )

    assert both["status"] == "unverified"
    assert both["rule"] is None
    assert codes(both) == [
        "no_exact_scene_record",
        "provider_unavailable",
        "provider_unavailable",
    ]
    assert_unavailable(both["sources"]["gencc"], "Timeout: 120s")
    assert "never yields a conflict" in both["reasons"][-1]["message"]


def test_a_half_read_source_contributes_no_records():
    def broken():
        return {
            "rows": [gencc_row("TCF12", HH26, "Definitive", AD), "not a row"],
            "provenance": {},
        }

    result = check_gene_disease_scene(
        {"gene": "TCF12", "mondo_id": HH26, "inheritance_id": AD},
        gencc=broken,
        clingen_gene_validity=lambda gene: {"rows": [], "provenance": {}},
    )

    assert result["exact_scene_records"] == []
    assert result["sources"]["gencc"]["status"] == "unavailable"
    assert "not an object" in result["sources"]["gencc"]["error"]


def test_an_unexpected_adapter_error_is_reported_not_raised():
    def explodes():
        raise KeyError("rows")

    result = check_gene_disease_scene(
        {"gene": "TCF12", "mondo_id": HH26, "inheritance_id": AD},
        gencc=explodes,
        clingen_gene_validity=lambda gene: {"rows": [], "provenance": {}},
    )

    assert result["status"] == "unverified"
    # The failure is reported, not raised, and it names no retry advice it cannot know.
    assert_unavailable(result["sources"]["gencc"], "KeyError: 'rows'")
    assert "error_code" not in result["sources"]["gencc"]
    assert "retryable" not in result["sources"]["gencc"]


# --------------------------------------------------------------------------- #
# consistent, and what it requires
# --------------------------------------------------------------------------- #
def test_positive_exact_records_from_both_sources_establish_the_scene():
    result = check(
        "TCF12",
        HH26,
        AD,
        gencc_rows=[
            gencc_row(
                "TCF12", HH26, "Strong", AD, "Labcorp Genetics (formerly Invitae)"
            ),
            gencc_row("TCF12", HH26, "Strong", AD, "PanelApp Australia"),
        ],
        clingen_rows=[clingen_row("TCF12", HH26, "Definitive", "AD")],
    )

    assert result["status"] == "consistent"
    assert result["rule"] is None
    assert result["reasons"] == []
    assert "Labcorp Genetics (formerly Invitae)" in result["message"]
    assert "Synthetic Gene Curation Expert Panel" in result["message"]


def test_records_keep_their_citations_and_source_versions():
    result = check(
        "TCF12",
        HH26,
        AD,
        gencc_rows=[gencc_row("TCF12", HH26, "Strong", AD, "PanelApp Australia")],
        clingen_rows=[clingen_row("TCF12", HH26, "Definitive", "AD")],
    )
    gencc, clingen = (
        record
        for source in ("gencc", "clingen_gene_validity")
        for record in result["exact_scene_records"]
        if record["source"] == source
    )

    assert gencc["source"] == "gencc"
    assert gencc["inheritance_matches_request"] is True
    assert gencc["inheritance_as_stated"] == f"{AD} Autosomal dominant"
    assert gencc["citation"] == {
        "submitter": "PanelApp Australia",
        "uuid": gencc_row("TCF12", HH26)["uuid"],
        "submission_id": "synthetic-0001",
        "submitted": "2025-01-17T00:00:00.000000Z",
        "run_date": "2026-04-05",
        "hgnc_id": "HGNC:0",
        "submitted_disease_id": HH26,
        "pmids": ["23354436", "32620954"],
        "public_report_url": "https://panelapp.example",
        "url": GENCC_TSV_URL,
    }
    assert clingen["source"] == "clingen_gene_validity"
    assert clingen["inheritance_as_stated"] == "AD"
    assert clingen["citation"]["gcep"] == "Synthetic Gene Curation Expert Panel"
    assert clingen["citation"]["classified_on"] == "2021-01-28T17:00:00.000Z"
    assert clingen["citation"]["url"].startswith("https://search.clinicalgenome.org/")
    assert result["sources"]["gencc"]["etag"] == '"synthetic"'
    assert result["sources"]["gencc"]["row_count"] == 1
    assert result["sources"]["clingen_gene_validity"]["rows_returned"] == 1
    assert (
        result["sources"]["clingen_gene_validity"]["url"] == CLINGEN_GENE_VALIDITY_URL
    )


def test_source_versions_name_the_bundled_map_file():
    result = check("TCF12", HH26, AD)
    source = result["sources"]["curated_subtype_mapping"]
    bundled = (
        ROOT / "src/tooluniverse/data/acmg_gene_disease_subtype_map.json"
    ).read_bytes()

    assert source["status"] == "ok"
    assert source["entry_count"] == 2
    assert source["retrieved_on"] == "2026-12-07"
    assert source["sha256"] == hashlib.sha256(bundled).hexdigest()


def test_clingen_short_codes_match_the_resolver_inheritance_ids():
    for code, inheritance in (("AD", AD), ("AR", AR)):
        result = check(
            "TCF12",
            HH26,
            inheritance,
            clingen_rows=[clingen_row("TCF12", HH26, "Moderate", code)],
        )
        assert result["status"] == "consistent", (code, inheritance)


def test_unspecified_x_linked_never_matches_a_specified_x_linked_mode():
    result = check(
        "GENEX",
        "MONDO:8888888",
        "HP:0001423",
        clingen_rows=[clingen_row("GENEX", "MONDO:8888888", "Definitive", "XL")],
    )

    assert result["status"] == "unverified"
    assert codes(result) == ["inheritance_mismatch"]


def test_a_weaker_record_beside_support_is_disclosed_not_counted():
    result = check(
        "TCF12",
        HH26,
        AD,
        gencc_rows=[
            gencc_row("TCF12", HH26, "Strong", AD, "Strong Submitter"),
            gencc_row("TCF12", HH26, "Limited", AD, "Limited Submitter"),
        ],
    )

    assert result["status"] == "consistent"
    assert [record["stance"] for record in result["exact_scene_records"]] == [
        "supports",
        "weak",
    ]
    # The supporting records are named once, in the message; the weaker one in a note.
    assert "Strong Submitter" in result["message"]
    assert "Strong Submitter" not in " ".join(result["notes"])
    assert any("Limited Submitter" in note for note in result["notes"])


def test_orphanets_supportive_is_disclosed_and_never_establishes_a_scene():
    alone = check(
        "TCF12", HH26, AD, gencc_rows=[gencc_row("TCF12", HH26, "Supportive", AD)]
    )
    beside = check(
        "TCF12",
        HH26,
        AD,
        gencc_rows=[
            gencc_row("TCF12", HH26, "Strong", AD, "Strong Submitter"),
            gencc_row("TCF12", HH26, "Supportive", AD, "Orphanet"),
        ],
    )

    assert alone["status"] == "unverified"
    assert codes(alone) == [
        "inheritance_not_established",
        "inconclusive_validity_classification",
    ]
    assert beside["status"] == "consistent"
    assert any("Orphanet" in note for note in beside["notes"])
    assert "Orphanet" not in beside["message"]


def test_disputed_evidence_beside_support_is_source_disagreement():
    result = check(
        "TCF12",
        HH26,
        AD,
        gencc_rows=[
            gencc_row("TCF12", HH26, "Strong", AD, "Strong Submitter"),
            gencc_row("TCF12", HH26, "Disputed Evidence", AD, "Doubtful Submitter"),
        ],
    )

    assert result["status"] == "unverified"
    assert result["rule"] is None
    assert codes(result) == ["source_disagreement"]


def test_consistent_requires_every_source_to_have_been_read():
    result = check(
        "TCF12",
        HH26,
        AD,
        gencc_rows=[gencc_row("TCF12", HH26, "Strong", AD)],
        clingen_error="Timeout after 60s",
    )

    assert result["status"] == "unverified"
    assert codes(result) == ["provider_unavailable"]
    assert "Exact-scene records that support the scene" in result["notes"][0]


# --------------------------------------------------------------------------- #
# The HH15 shape: recognized gene, Limited validity, inheritance not established
# --------------------------------------------------------------------------- #
def test_limited_only_submissions_do_not_establish_the_inheritance():
    result = check(
        "HS6ST1",
        HH15,
        AD,
        gencc_rows=[
            gencc_row("HS6ST1", HH15, "Limited", AD, "Ambry Genetics"),
            gencc_row(
                "HS6ST1",
                HH15,
                "Limited",
                UNKNOWN_MOI,
                "Labcorp Genetics (formerly Invitae)",
            ),
            gencc_row(
                "HS6ST1",
                HH15,
                "Limited",
                UNKNOWN_MOI,
                "Laboratory for Molecular Medicine",
            ),
        ],
    )

    assert result["status"] == "unverified"
    assert result["rule"] is None
    assert codes(result) == [
        "inheritance_not_established",
        "limited_validity_classification",
    ]
    assert result["curated_subtype"]["gene_matches_request"] is True
    assert result["curated_subtype"]["inheritance_stated_by_citations"] == []
    # The one AD record is a Limited submission: it is reported, not adopted.
    assert "Ambry Genetics: Limited" in result["reasons"][0]["message"]


def test_a_different_inheritance_for_the_same_pair_is_unverified_not_conflict():
    result = check(
        "HS6ST1",
        HH15,
        AR,
        gencc_rows=[
            gencc_row("HS6ST1", HH15, "Limited", AD, "Ambry Genetics"),
            gencc_row(
                "HS6ST1",
                HH15,
                "Limited",
                UNKNOWN_MOI,
                "Laboratory for Molecular Medicine",
            ),
        ],
    )

    assert result["status"] == "unverified"
    assert result["rule"] is None
    assert "inheritance_mismatch" in codes(result)
    mismatch = next(r for r in result["reasons"] if r["code"] == "inheritance_mismatch")
    assert (
        "Autosomal dominant inheritance, not Autosomal recessive inheritance"
        in mismatch["message"]
    )
    assert "1 of them state no inheritance" in mismatch["message"]


def test_the_curated_map_alone_never_establishes_a_scene():
    result = check("HS6ST1", HH15, AD)

    assert result["status"] == "unverified"
    assert result["curated_subtype"]["gene_matches_request"] is True
    assert any("the map never establishes a scene" in note for note in result["notes"])


def test_requested_gene_entries_point_at_the_other_subtype_without_asserting_it():
    result = check("TCF12", HH15, AD)

    assert [entry["mondo_id"] for entry in result["requested_gene_entries"]] == [HH26]
    entry = result["requested_gene_entries"][0]
    assert entry["gene_symbol"] == "TCF12"
    gencc = next(item for item in entry["citations"] if item["url"] == GENCC_HH26)
    assert gencc["accession"] == "SGC-121515.2"
    assert gencc["classification"] == "Strong"
    assert gencc["inheritance_id"] == AD


def test_other_gene_records_are_bounded():
    rows = [
        gencc_row(f"GENE{index:02d}", HH26, "Definitive", AD, f"Submitter {index}")
        for index in range(15)
    ]
    result = check("HS6ST1", HH26, AD, gencc_rows=rows)

    assert result["other_gene"]["total"] == 15
    assert len(result["other_gene"]["records"]) == 10
    assert len(result["other_gene"]["genes"]) == 15


def test_exact_scene_records_are_capped_and_the_sentence_names_a_few():
    rows = [
        gencc_row("TCF12", HH26, "Strong", AD, f"Submitter {index:02d}")
        for index in range(30)
    ]
    result = check("TCF12", HH26, AD, gencc_rows=rows)

    assert result["exact_scene_total"] == 30
    assert len(result["exact_scene_records"]) == 25
    assert result["exact_scene_records"][0]["citation"]["submitter"] == "Submitter 00"
    assert "Submitter 04" in result["message"]
    assert "Submitter 05" not in result["message"]
    assert "25 more record(s) not named here" in result["message"]


def test_capped_refutation_keeps_the_decisive_record_and_a_supporting_record():
    rows = [
        gencc_row("TCF12", HH26, "Strong", AD, f"Support {index:02d}")
        for index in range(25)
    ]
    rows.append(
        dict(
            gencc_row("TCF12", HH26, "Refuted Evidence", AD, "Decisive Refuter"),
            submitted_as_submission_id="decisive-refutation",
            submitted_as_public_report_url="https://example.test/decisive-refutation",
        )
    )

    result = check("TCF12", HH26, AD, gencc_rows=rows)

    assert result["status"] == "conflict"
    assert result["rule"] == "scene_refuted"
    assert result["exact_scene_total"] == 26
    assert len(result["exact_scene_records"]) == 25
    refuting = next(
        record
        for record in result["exact_scene_records"]
        if record["stance"] == "refutes"
    )
    assert refuting["citation"]["submitter"] == "Decisive Refuter"
    assert refuting["citation"]["submission_id"] == "decisive-refutation"
    assert refuting["citation"]["public_report_url"] == (
        "https://example.test/decisive-refutation"
    )
    assert any(
        record["stance"] == "supports" for record in result["exact_scene_records"]
    )


def test_capped_source_disagreement_keeps_supporting_and_contested_records():
    rows = [
        gencc_row("TCF12", HH26, "Strong", AD, f"Support {index:02d}")
        for index in range(25)
    ]
    rows.append(gencc_row("TCF12", HH26, "Disputed Evidence", AD, "Contesting Panel"))

    result = check("TCF12", HH26, AD, gencc_rows=rows)

    assert result["status"] == "unverified"
    assert "source_disagreement" in codes(result)
    assert result["exact_scene_total"] == 26
    assert len(result["exact_scene_records"]) == 25
    assert {record["stance"] for record in result["exact_scene_records"]} == {
        "supports",
        "disputed",
    }
    assert any(
        record["citation"]["submitter"] == "Contesting Panel"
        for record in result["exact_scene_records"]
    )


def test_an_unverified_message_names_the_codes_and_states_each_reason_once():
    result = check(
        "TCF12",
        "MONDO:7777777",
        AD,
        gencc_rows=[
            gencc_row("HS6ST1", "MONDO:7777777", "Definitive", AD, "Other Gene Panel")
        ],
    )
    message = result["message"]

    assert "is not confirmed: no_exact_scene_record; alternative_gene_only" in message
    assert "An unverified scene is not in conflict" in message
    # Each reason is stated in `reasons` only; the message does not repeat it.
    for reason in result["reasons"]:
        assert reason["message"] not in message
    assert not message.startswith("ACMG_check_gene_disease_scene")


# --------------------------------------------------------------------------- #
# The workflow translation: only an explicit conflict is a calculator blocker
# --------------------------------------------------------------------------- #
ACMG_CODES = (
    ["PVS1"]
    + [f"PS{index}" for index in range(1, 5)]
    + [f"PM{index}" for index in range(1, 7)]
    + [f"PP{index}" for index in range(1, 6)]
    + ["BA1"]
    + [f"BS{index}" for index in range(1, 5)]
    + [f"BP{index}" for index in range(1, 8)]
)


def _review_request(blocking_issues):
    """One valid four-key calculator request for the same scene, PS2 Supporting."""

    def record(code):
        met = code == "PS2"
        return {
            "criterion": code,
            "status": "met" if met else "not_assessed",
            "strength": "Supporting" if met else None,
            "rationale": "Synthetic PS2 assessment" if met else "",
            "source_refs": ["synthetic-ps2-source"] if met else [],
            "rule_refs": ["synthetic-ps2-rule"] if met else [],
            "evidence_ids": ["synthetic-ps2-fact"] if met else [],
        }

    return {
        "variant_context": {
            "variant": "NM_999999.1:c.1000C>T",
            "gene": "TCF12",
            "disease": HH26,
            "inheritance_mode": "Autosomal dominant inheritance",
        },
        "rule_context": {
            "cspec_lookup_status": "no_released_spec",
            "combination_method": "tavtigian2020",
            "specification": None,
            "applicable_rules_complete": True,
            "response_mode": "summary",
        },
        "evidence": [record(code) for code in ACMG_CODES],
        "blocking_issues": list(blocking_issues),
    }


def test_only_an_explicit_conflict_reaches_the_calculator_blockers(
    tmp_path, monkeypatch
):
    """The skill's whole translation rule, run against the real calculator.

    A `conflict` receipt has its `message` carried into `blocking_issues`;
    every other receipt contributes nothing, whatever its reasons say.
    """
    scenes = {
        "consistent": check("TCF12", HH26, AD, gencc_rows=[gencc_row("TCF12", HH26)]),
        "subtype conflict": check("HS6ST1", HH26, AD),
        "refuted": check(
            "TCF12", HH26, AD, gencc_rows=[gencc_row("TCF12", HH26, "Refuted Evidence")]
        ),
        "limited only": check(
            "HS6ST1", HH15, AD, gencc_rows=[gencc_row("HS6ST1", HH15, "Limited", AD)]
        ),
        "no known relationship": check("TCF12", HH26, AD, gencc_rows=[NKDR_GENCC]),
        "disputed beside support": check(
            "TCF12",
            HH26,
            AD,
            gencc_rows=[
                gencc_row("TCF12", HH26, "Strong", AD),
                gencc_row("TCF12", HH26, "Disputed Evidence", AD),
            ],
        ),
        "absent": check("TCF12", "MONDO:9999999", AD),
        "unknown inheritance": check("HS6ST1", HH26, None),
        "provider failure": check(
            "TCF12", HH26, AD, gencc_error="Timeout: 120s", clingen_error="HTTP 503"
        ),
    }
    assert (
        sorted(receipt["status"] == "conflict" for receipt in scenes.values()).count(
            True
        )
        == 2
    )

    for label, receipt in scenes.items():
        carried = [receipt["message"]] if receipt["status"] == "conflict" else []
        from helpers.acmg_sources import bind_test_request

        monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(tmp_path))
        monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path))
        outcome = _acmg_classification(bind_test_request(_review_request(carried)))[
            "data"
        ]

        if receipt["status"] == "conflict":
            assert receipt["message"].startswith(f"{TOOL_NAME} [{receipt['rule']}]: ")
            assert outcome["classification_status"] == "needs_review", label
            assert outcome["classification"] is None
            assert outcome["review_reasons"] == [
                {"reason": "blocking_issues_present", "detail": [receipt["message"]]}
            ], label
        else:
            # Nothing about an unverified scene is carriable as a blocker.
            assert receipt["rule"] is None, label
            assert not receipt["message"].startswith(TOOL_NAME), label
            for pending in receipt.get("pending_conflicts", []):
                assert pending["message"].startswith("Not a conflict on this call")
            assert outcome["classification_status"] == "computed", label
            assert outcome["classification"] == "VUS", label


# --------------------------------------------------------------------------- #
# The bundled map is validated when it is loaded
# --------------------------------------------------------------------------- #
def _map(**changes):
    entry = {
        "mondo_id": HH26,
        "mondo_label": "hypogonadotropic hypogonadism 26 with or without anosmia",
        "abbreviation": "HH26",
        "omim_id": "OMIM:619718",
        "gene_symbol": "TCF12",
        "hgnc_id": "HGNC:11623",
        "subtype_kind": "gene_defined",
        "citations": [
            {
                "source": "Synthetic Registry",
                "title": "Synthetic citation",
                "url": "https://registry.example/condition",
                "retrieved_on": "2026-12-07",
                "relationship": "associated_gene",
                "states": "Associated genes: TCF12.",
                "inheritance_id": None,
                "inheritance_statement": "The page states no mode of inheritance.",
            }
        ],
    }
    entry.update(changes)
    return {"schema": "acmg_gene_disease_subtype_map_v1", "entries": [entry]}


def test_the_shipped_map_validates_and_cites_its_genes():
    shipped = json.loads(
        (ROOT / "src/tooluniverse/data/acmg_gene_disease_subtype_map.json").read_text()
    )
    loaded = _validate_subtype_map(shipped)

    assert [entry["mondo_id"] for entry in loaded["entries"]] == [HH15, HH26]
    for entry in loaded["entries"]:
        naming = [
            item
            for item in entry["citations"]
            if item["relationship"] != "identifier_cross_reference"
        ]
        assert naming
        assert entry["gene_symbol"].upper() in naming[0]["states"].upper()


@pytest.mark.parametrize(
    "mutation, fragment",
    [
        ({"gene_symbol": "OTHERGENE"}, "does not name"),
        ({"subtype_kind": "family"}, "not an exact gene_defined"),
        ({"mondo_id": "HH26"}, "not an exact gene_defined"),
        ({"citations": []}, "no citations"),
        ({"citations": ["not an object"]}, "not an object"),
    ],
)
def test_a_map_entry_without_a_gene_naming_citation_is_a_defect(mutation, fragment):
    data = _map()
    data["entries"][0].update(mutation)
    with pytest.raises(ValueError, match=fragment):
        _validate_subtype_map(data)


def test_a_citation_may_not_state_an_unrecognized_inheritance():
    data = _map()
    data["entries"][0]["citations"][0]["inheritance_id"] = "sometimes dominant"
    with pytest.raises(ValueError, match="unrecognized inheritance"):
        _validate_subtype_map(data)


def test_one_mondo_term_is_mapped_once():
    data = _map()
    data["entries"].append(dict(data["entries"][0], gene_symbol="HS6ST1"))
    with pytest.raises(ValueError, match="more than one entry"):
        _validate_subtype_map(data)


# --------------------------------------------------------------------------- #
# The live adapters are the existing GenCC and ClinGen adapters
# --------------------------------------------------------------------------- #
class _Response:
    """A streamed HTTP response: the body is served chunk by chunk, as live.

    By default it is a stand-in built by hand, with no transport layer, as an
    offline replay's response is. ``from_transport=True`` gives it the
    ``urllib3`` response a real download carries.
    """

    def __init__(
        self, text, url, content=None, headers=None, status=200, from_transport=False
    ):
        self.text = text
        self.url = url
        self.content = content if content is not None else text.encode("utf-8")
        self.headers = headers or {}
        self.status_code = status
        self.encoding = "utf-8"
        self.closed = False
        self.raw = (
            urllib3.response.HTTPResponse(
                body=io.BytesIO(b""),
                status=status,
                headers=self.headers,
                preload_content=False,
                decode_content=False,
            )
            if from_transport
            else None
        )

    def iter_content(self, chunk_size=65536):
        for start in range(0, len(self.content), chunk_size):
            yield self.content[start : start + chunk_size]

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(
                f"{self.status_code} Error for url: {self.url}", response=self
            )

    def close(self):
        self.closed = True


def _gencc_tsv(*rows):
    columns = list(rows[0])
    lines = ["\t".join(columns)]
    lines += ["\t".join(str(row[column]) for column in columns) for row in rows]
    return "\n".join(lines) + "\n"


def _validity_csv(*rows):
    header = ",".join(f'"{name}"' for name in rows[0])
    body = "\n".join(",".join(f'"{value}"' for value in row.values()) for row in rows)
    return (
        '"CLINGEN GENE DISEASE VALIDITY CURATIONS"\n'
        '"FILE CREATED: 2026-12-07"\n'
        f'"{CLINGEN_GENE_VALIDITY_URL}"\n'
        f"{header}\n+++++++\n{body}\n"
    )


@pytest.fixture
def clear_caches():
    """Both adapter caches start empty: a read cached by one test never leaks."""
    _gencc_cache.update(data=None, provenance=None, timestamp=0)
    gencc_tool._gencc_inflight.clear()
    acmg_scene_preflight._CLINGEN_CACHE.clear()
    yield
    _gencc_cache.update(data=None, provenance=None, timestamp=0)
    gencc_tool._gencc_inflight.clear()
    acmg_scene_preflight._CLINGEN_CACHE.clear()


def assert_unavailable(source, error, **diagnostics):
    """An unread source keeps its two original fields and gains its diagnostics."""
    assert source["status"] == "unavailable"
    assert source["error"] == error
    assert source["elapsed_seconds"] >= 0
    assert source["deadline_seconds"] > 0
    for key, value in diagnostics.items():
        assert source[key] == value, key


def test_live_gencc_adapter_reports_how_the_export_was_identified(
    monkeypatch, clear_caches
):
    tsv = _gencc_tsv(gencc_row("TCF12", HH26, "Strong", AD, "PanelApp Australia"))
    calls = []

    def fake_get(url, **_kwargs):
        calls.append(url)
        return _Response(
            tsv,
            "https://thegencc.org/download/action/submissions-export-tsv",
            headers={
                "ETag": '"140f2d0cda794bda481b06cfdd346eb2"',
                "Last-Modified": "Sat, 05 Dec 2026 00:00:00 GMT",
            },
        )

    monkeypatch.setattr("tooluniverse.gencc_tool.requests.get", fake_get)
    monkeypatch.setattr(
        "tooluniverse.acmg_scene_preflight._default_clingen_gene_validity",
        lambda gene: {"rows": [], "provenance": {"url": CLINGEN_GENE_VALIDITY_URL}},
    )

    result = check_gene_disease_scene(
        {"gene": "TCF12", "mondo_id": HH26, "inheritance_id": AD}
    )
    source = result["sources"]["gencc"]

    assert calls == [GENCC_TSV_URL]
    assert result["status"] == "consistent"
    assert source["status"] == "ok"
    assert source["etag"] == '"140f2d0cda794bda481b06cfdd346eb2"'
    assert source["last_modified"] == "Sat, 05 Dec 2026 00:00:00 GMT"
    assert source["sha256"] == hashlib.sha256(tsv.encode("utf-8")).hexdigest()
    assert source["row_count"] == 1
    assert source["cached"] is False
    assert source["resolved_url"].startswith("https://thegencc.org/")


def test_live_clingen_adapter_reads_the_real_file_layout(monkeypatch, clear_caches):
    csv_text = _validity_csv(
        clingen_row("TCF12", HH26, "Strong", "AD"),
        clingen_row("TCF12", "MONDO:0014128", "Definitive", "AD"),
    )
    monkeypatch.setattr(
        "tooluniverse.clingen_tool.requests.get",
        lambda url, **_kwargs: _Response(csv_text, url),
    )
    monkeypatch.setattr(
        "tooluniverse.acmg_scene_preflight._default_gencc",
        lambda: {"rows": [], "provenance": {"url": GENCC_TSV_URL}},
    )

    result = check_gene_disease_scene(
        {"gene": "TCF12", "mondo_id": HH26, "inheritance_id": "AD"}
    )
    source = result["sources"]["clingen_gene_validity"]

    assert result["status"] == "consistent"
    assert source["status"] == "ok"
    assert source["rows_returned"] == 2
    assert source["curated_genes_in_file"] == 1
    assert result["exact_scene_records"][0]["inheritance_matches_request"] is True


def test_blank_clingen_http_200_is_unavailable_not_consistent(
    monkeypatch, clear_caches
):
    monkeypatch.setattr(
        "tooluniverse.clingen_tool.requests.get",
        lambda url, **_kwargs: _Response("", url),
    )
    monkeypatch.setattr(
        "tooluniverse.acmg_scene_preflight._default_gencc",
        lambda: {
            "rows": [gencc_row("TCF12", HH26, "Strong", AD)],
            "provenance": {"url": GENCC_TSV_URL},
        },
    )

    result = check_gene_disease_scene(
        {"gene": "TCF12", "mondo_id": HH26, "inheritance_id": AD}
    )

    assert result["status"] == "unverified"
    assert result["sources"]["clingen_gene_validity"]["status"] == "unavailable"
    assert codes(result) == ["provider_unavailable"]


def test_valid_clingen_table_with_no_gene_match_is_a_successful_read(
    monkeypatch, clear_caches
):
    csv_text = _validity_csv(clingen_row("OTHERGENE", HH15, "Definitive", "AD"))
    monkeypatch.setattr(
        "tooluniverse.clingen_tool.requests.get",
        lambda url, **_kwargs: _Response(csv_text, url),
    )
    monkeypatch.setattr(
        "tooluniverse.acmg_scene_preflight._default_gencc",
        lambda: {
            "rows": [gencc_row("TCF12", HH26, "Strong", AD)],
            "provenance": {"url": GENCC_TSV_URL},
        },
    )

    result = check_gene_disease_scene(
        {"gene": "TCF12", "mondo_id": HH26, "inheritance_id": AD}
    )

    assert result["status"] == "consistent"
    assert result["sources"]["clingen_gene_validity"]["status"] == "ok"
    assert result["sources"]["clingen_gene_validity"]["rows_returned"] == 0
    assert result["sources"]["clingen_gene_validity"]["curated_genes_in_file"] == 1


def test_live_clingen_adapter_failure_is_reported_as_unread(monkeypatch, clear_caches):
    def timeout(url, **_kwargs):
        raise requests.exceptions.Timeout()

    monkeypatch.setattr("tooluniverse.clingen_tool.requests.get", timeout)
    monkeypatch.setattr(
        "tooluniverse.acmg_scene_preflight._default_gencc",
        lambda: {"rows": [], "provenance": {"url": GENCC_TSV_URL}},
    )

    result = check_gene_disease_scene(
        {"gene": "TCF12", "mondo_id": HH26, "inheritance_id": AD}
    )

    assert_unavailable(result["sources"]["clingen_gene_validity"], "Timeout after 60s")
    assert codes(result) == ["no_exact_scene_record", "provider_unavailable"]


def test_live_gencc_download_failure_is_unread_and_never_cached(
    monkeypatch, clear_caches
):
    def refuse(url, **_kwargs):
        raise requests.exceptions.ConnectionError("gencc down")

    monkeypatch.setattr("tooluniverse.gencc_tool.requests.get", refuse)
    monkeypatch.setattr(
        "tooluniverse.acmg_scene_preflight._default_clingen_gene_validity",
        lambda gene: {"rows": [], "provenance": {}},
    )
    arguments = {"gene": "TCF12", "mondo_id": HH26, "inheritance_id": AD}

    first = check_gene_disease_scene(arguments)
    second = check_gene_disease_scene(arguments)

    for result in (first, second):
        assert result["sources"]["gencc"]["status"] == "unavailable"
        assert "gencc down" in result["sources"]["gencc"]["error"]
    assert _gencc_cache["data"] is None  # nothing was cached from a failed read


def test_existing_gencc_tools_read_the_same_cached_export(monkeypatch, clear_caches):
    """The narrow adapter change leaves the three GenCC operations as they were."""
    tsv = _gencc_tsv(
        gencc_row("TCF12", HH26, "Strong", AD, "PanelApp Australia"),
        gencc_row("TCF12", "MONDO:0014128", "Definitive", AD, "ClinGen"),
    )
    calls = []

    def fake_get(url, **_kwargs):
        calls.append(url)
        return _Response(tsv, url, headers={"ETag": '"current"'})

    monkeypatch.setattr("tooluniverse.gencc_tool.requests.get", fake_get)
    catalog = {
        name: {
            "name": name,
            "type": "GenCCTool",
            "parameter": {"properties": {"operation": {"const": operation}}},
            "fields": {"operation": operation},
        }
        for name, operation in (
            ("GenCC_search_gene", "search_gene"),
            ("GenCC_search_disease", "search_disease"),
            ("GenCC_get_classifications", "get_classifications"),
        )
    }

    gene = GenCCTool(catalog["GenCC_search_gene"]).run({"gene_symbol": "tcf12"})
    assert gene["status"] == "success"
    assert gene["data"]["submission_count"] == 2
    assert [item["classification"] for item in gene["data"]["submissions"]] == [
        "Definitive",
        "Strong",
    ]
    assert gene["data"]["submissions"][0]["submitter"] == "ClinGen"

    disease = GenCCTool(catalog["GenCC_search_disease"]).run({"disease": HH26})
    assert disease["data"]["submission_count"] == 1
    assert disease["data"]["unique_genes"] == 1

    summary = GenCCTool(catalog["GenCC_get_classifications"]).run(
        {"gene_symbol": "TCF12"}
    )
    assert summary["data"]["total_submissions"] == 2
    assert summary["metadata"]["source"] == "GenCC (Gene Curation Coalition)"

    assert len(calls) == 1  # one download, then the module cache


def test_gencc_search_still_reports_a_failed_download_as_an_error(
    monkeypatch, clear_caches
):
    """The GenCC operations' failure message is unchanged; its kind is now named."""

    def refuse(url, **_kwargs):
        raise requests.exceptions.HTTPError("503 Service Unavailable")

    monkeypatch.setattr("tooluniverse.gencc_tool.requests.get", refuse)

    config = {
        "name": "GenCC_search_gene",
        "parameter": {"properties": {"operation": {"const": "search_gene"}}},
        "fields": {"operation": "search_gene"},
    }
    result = GenCCTool(config).run({"gene_symbol": "TCF12"})

    # The message is the one these operations always returned; the failure is now
    # also named and its retryability stated.
    assert result == {
        "status": "error",
        "error": "Failed to download GenCC data: 503 Service Unavailable",
        "error_code": "http_error",
        "retryable": False,
    }


# --------------------------------------------------------------------------- #
# Provider deadlines: each source is read on its own clock
# --------------------------------------------------------------------------- #
SCENE_DEADLINE_ENV = "TOOLUNIVERSE_SCENE_PROVIDER_DEADLINE_SECONDS"
SCENE_ARGUMENTS = {"gene": "TCF12", "mondo_id": HH26, "inheritance_id": AD}


def set_deadline(monkeypatch, seconds):
    monkeypatch.setenv(SCENE_DEADLINE_ENV, str(seconds))


def slow_source(seconds, rows):
    """A source that takes ``seconds`` to answer, then returns ``rows``."""

    def read(*_args):
        time.sleep(seconds)
        return {"rows": list(rows), "provenance": {}}

    return read


def quick_source(rows):
    return lambda *_args: {"rows": list(rows), "provenance": {}}


def test_each_provider_has_its_own_deadline_and_reports_its_own_time():
    result = check(
        "TCF12",
        HH26,
        AD,
        gencc_rows=[gencc_row("TCF12", HH26)],
        clingen_rows=[clingen_row("TCF12", HH26)],
    )

    assert result["status"] == "consistent"
    for name, default in (("gencc", 20.0), ("clingen_gene_validity", 15.0)):
        source = result["sources"][name]
        assert source["status"] == "ok"
        assert source["deadline_seconds"] == default
        assert source["elapsed_seconds"] >= 0.0
    # The bundled map is not a network read and carries no deadline.
    assert "elapsed_seconds" not in result["sources"]["curated_subtype_mapping"]


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("0.5", 0.5),
        ("garbage", "default"),
        ("", "default"),
        ("0", 0.05),  # never zero: a read gets at least a moment
        ("-4", 0.05),
        ("9999", 300.0),  # and never longer than five minutes
    ],
)
def test_a_deadline_override_is_parsed_and_bounded(monkeypatch, raw, expected):
    set_deadline(monkeypatch, raw)
    result = check("TCF12", HH26, AD, gencc_rows=[gencc_row("TCF12", HH26)])

    defaults = {"gencc": 20.0, "clingen_gene_validity": 15.0}
    for name, default in defaults.items():
        applied = default if expected == "default" else expected
        assert result["sources"][name]["deadline_seconds"] == applied, name


def test_both_providers_are_read_at_the_same_time():
    """Neither read waits for the other to finish, so neither hides the other."""
    gencc_started, clingen_started = threading.Event(), threading.Event()

    def gencc():
        gencc_started.set()
        assert clingen_started.wait(2), "ClinGen was not read while GenCC was"
        return {"rows": [gencc_row("TCF12", HH26)], "provenance": {}}

    def clingen(_gene):
        clingen_started.set()
        assert gencc_started.wait(2), "GenCC was not read while ClinGen was"
        return {"rows": [clingen_row("TCF12", HH26)], "provenance": {}}

    result = check_gene_disease_scene(
        SCENE_ARGUMENTS, gencc=gencc, clingen_gene_validity=clingen
    )

    assert result["status"] == "consistent"


def test_a_provider_that_misses_its_deadline_is_unavailable_and_retryable(monkeypatch):
    set_deadline(monkeypatch, 0.2)

    result = check_gene_disease_scene(
        SCENE_ARGUMENTS,
        gencc=slow_source(1.0, [gencc_row("TCF12", HH26)]),
        clingen_gene_validity=quick_source([clingen_row("TCF12", HH26)]),
    )

    # One source read is not every source read: supporting records from ClinGen
    # alone do not make the scene consistent.
    assert result["status"] == "unverified"
    assert result["rule"] is None
    assert codes(result) == ["provider_unavailable"]
    gencc = result["sources"]["gencc"]
    assert gencc["status"] == "unavailable"
    assert gencc["error_code"] == "deadline_exceeded"
    assert gencc["retryable"] is True
    assert gencc["deadline_seconds"] == 0.2
    assert gencc["elapsed_seconds"] >= 0.2
    assert "0.2 s" in gencc["error"]
    assert "deadline" in gencc["error"]
    assert result["sources"]["clingen_gene_validity"]["status"] == "ok"


def test_one_slow_provider_costs_only_its_deadline_and_hides_nothing(monkeypatch):
    set_deadline(monkeypatch, 0.3)
    started = time.monotonic()

    result = check_gene_disease_scene(
        SCENE_ARGUMENTS,
        gencc=slow_source(1.5, [gencc_row("TCF12", HH26)]),  # will miss
        clingen_gene_validity=slow_source(  # answers well inside its deadline
            0.05, [clingen_row("TCF12", HH26, "Definitive", AD)]
        ),
    )
    wall = time.monotonic() - started
    clingen = result["sources"]["clingen_gene_validity"]

    # The check returns at the deadline, not after the sum of both reads.
    assert wall < 1.0
    assert clingen["status"] == "ok"
    # Its time is its own read's, not the wall time of the whole check.
    assert clingen["elapsed_seconds"] < 0.3
    assert result["exact_scene_total"] == 1
    assert result["exact_scene_records"][0]["source"] == "clingen_gene_validity"
    assert result["sources"]["gencc"]["error_code"] == "deadline_exceeded"


def test_a_deadline_failure_stays_apart_from_no_exact_scene_record(monkeypatch):
    set_deadline(monkeypatch, 0.2)

    result = check_gene_disease_scene(
        SCENE_ARGUMENTS,
        gencc=slow_source(1.0, []),
        clingen_gene_validity=quick_source([]),
    )

    assert result["status"] == "unverified"
    assert result["rule"] is None
    # Two different statements, as before: nothing was found in what was read,
    # and one source could not be read at all. Neither is a conflict.
    assert codes(result) == ["no_exact_scene_record", "provider_unavailable"]
    assert result["sources"]["gencc"]["error_code"] == "deadline_exceeded"
    assert result["sources"]["clingen_gene_validity"]["status"] == "ok"


def test_conflict_rules_still_apply_when_a_provider_misses_its_deadline(monkeypatch):
    set_deadline(monkeypatch, 0.2)

    # An explicit refutation from the source that did answer is still a conflict.
    refuted = check_gene_disease_scene(
        SCENE_ARGUMENTS,
        gencc=slow_source(1.0, []),
        clingen_gene_validity=quick_source(
            [clingen_row("TCF12", HH26, "Refuted", "AD")]
        ),
    )
    assert (refuted["status"], refuted["rule"]) == ("conflict", "scene_refuted")
    assert refuted["sources"]["gencc"]["error_code"] == "deadline_exceeded"
    assert refuted["sources"]["clingen_gene_validity"]["status"] == "ok"

    # The subtype rule needs no provider at all.
    subtype = check_gene_disease_scene(
        {"gene": "HS6ST1", "mondo_id": HH26, "inheritance_id": AD},
        gencc=slow_source(1.0, []),
        clingen_gene_validity=slow_source(1.0, []),
    )
    assert (subtype["status"], subtype["rule"]) == (
        "conflict",
        "curated_subtype_gene_mismatch",
    )
    assert [
        subtype["sources"][name]["error_code"]
        for name in ("gencc", "clingen_gene_validity")
    ] == ["deadline_exceeded", "deadline_exceeded"]
    jsonschema.validate(subtype, catalog_entry()["return_schema"])


def test_a_rate_limited_gencc_leaves_the_scene_unverified_with_retry_advice(
    monkeypatch, tmp_path, clear_caches
):
    monkeypatch.setenv("TOOLUNIVERSE_GENCC_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(
        "tooluniverse.gencc_tool.requests.get",
        lambda url, **_kwargs: _Response(
            "", url, headers={"Retry-After": "120"}, status=429
        ),
    )
    monkeypatch.setattr(
        "tooluniverse.acmg_scene_preflight._default_clingen_gene_validity",
        lambda gene: {
            "rows": [clingen_row("TCF12", HH26, "Definitive", AD)],
            "provenance": {},
        },
    )

    result = check_gene_disease_scene(SCENE_ARGUMENTS)

    gencc = result["sources"]["gencc"]
    # ClinGen's support does not make the scene consistent while GenCC is unread,
    # and a provider failure is still never a conflict.
    assert result["status"] == "unverified"
    assert result["rule"] is None
    assert codes(result) == ["provider_unavailable"]
    assert gencc["status"] == "unavailable"
    assert "429" in gencc["error"]
    assert gencc["error_code"] == "rate_limited"
    assert gencc["retryable"] is True
    assert gencc["retry_after_seconds"] == 120.0
    assert gencc["status_code"] == 429
    # The reason tells a caller when to come back, not only that it failed.
    assert "retry" in result["reasons"][0]["message"].lower()
    assert gencc["next_allowed_time"] in result["reasons"][0]["message"]
    jsonschema.validate(result, catalog_entry()["return_schema"])


def test_an_invalid_gencc_export_is_unavailable_not_an_empty_read(
    monkeypatch, tmp_path, clear_caches
):
    monkeypatch.setenv("TOOLUNIVERSE_GENCC_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(
        "tooluniverse.gencc_tool.requests.get",
        lambda url, **_kwargs: _Response("<html>Maintenance</html>", url),
    )
    monkeypatch.setattr(
        "tooluniverse.acmg_scene_preflight._default_clingen_gene_validity",
        lambda gene: {"rows": [], "provenance": {}},
    )

    result = check_gene_disease_scene(SCENE_ARGUMENTS)

    gencc = result["sources"]["gencc"]
    assert result["status"] == "unverified"
    assert gencc["status"] == "unavailable"
    assert gencc["error_code"] == "invalid_response"
    assert gencc["retryable"] is True
    assert codes(result) == ["no_exact_scene_record", "provider_unavailable"]
    jsonschema.validate(result, catalog_entry()["return_schema"])


def test_the_gencc_source_says_whether_its_export_came_from_a_cache(
    monkeypatch, tmp_path, clear_caches
):
    monkeypatch.setenv("TOOLUNIVERSE_GENCC_CACHE_DIR", str(tmp_path))
    calls = []
    tsv = _gencc_tsv(gencc_row("TCF12", HH26, "Strong", AD, "PanelApp Australia"))

    def fake_get(url, **_kwargs):
        calls.append(url)
        return _Response(tsv, url, headers={"ETag": '"current"'}, from_transport=True)

    monkeypatch.setattr("tooluniverse.gencc_tool.requests.get", fake_get)
    monkeypatch.setattr(
        "tooluniverse.acmg_scene_preflight._default_clingen_gene_validity",
        lambda gene: {"rows": [], "provenance": {}},
    )

    first = check_gene_disease_scene(SCENE_ARGUMENTS)
    second = check_gene_disease_scene(SCENE_ARGUMENTS)

    assert calls == [GENCC_TSV_URL]
    assert first["sources"]["gencc"]["cache"] is None
    assert first["sources"]["gencc"]["cached"] is False
    assert second["sources"]["gencc"]["cache"] == "process"
    assert second["sources"]["gencc"]["cached"] is True
    assert first["sources"]["gencc"]["sha256"] == second["sources"]["gencc"]["sha256"]
    # A cache write that is refused is disclosed on the read it could not serve.
    assert "cache_error" not in first["sources"]["gencc"]
    assert "cache_note" not in first["sources"]["gencc"]


def test_a_stand_in_response_is_used_but_never_published(
    monkeypatch, tmp_path, clear_caches
):
    """What an offline replay's server sees: a receipt that says why nothing
    was written, and nothing written wherever the cache would live."""
    monkeypatch.setenv("TOOLUNIVERSE_GENCC_CACHE_DIR", str(tmp_path / "shared"))
    monkeypatch.setattr(
        "tooluniverse.gencc_tool.requests.get",
        lambda url, **_kwargs: _Response(
            _gencc_tsv(gencc_row("TCF12", HH26, "Strong", AD)), url
        ),
    )
    monkeypatch.setattr(
        "tooluniverse.acmg_scene_preflight._default_clingen_gene_validity",
        lambda gene: {"rows": [], "provenance": {}},
    )

    result = check_gene_disease_scene(SCENE_ARGUMENTS)

    gencc = result["sources"]["gencc"]
    assert result["status"] == "consistent"  # the stand-in served its own call
    assert gencc["cache"] is None
    assert "cache_error" not in gencc
    assert "not offered to the shared cache" in gencc["cache_note"]
    assert not (tmp_path / "shared").exists()
    jsonschema.validate(result, catalog_entry()["return_schema"])


def _downloaded(tsv):
    """A response as a real download leaves it: bytes that came over a socket."""

    def get(url, **_kwargs):
        return _Response(tsv, url, from_transport=True)

    return get


def test_a_refused_cache_write_is_disclosed_and_changes_nothing_else(
    monkeypatch, tmp_path, clear_caches
):
    monkeypatch.setenv("TOOLUNIVERSE_GENCC_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(
        "tooluniverse.gencc_tool.requests.get",
        _downloaded(_gencc_tsv(gencc_row("TCF12", HH26, "Strong", AD))),
    )
    monkeypatch.setattr(
        "tooluniverse.acmg_scene_preflight._default_clingen_gene_validity",
        lambda gene: {"rows": [], "provenance": {}},
    )

    def refused(*_args, **_kwargs):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr("os.replace", refused)

    result = check_gene_disease_scene(SCENE_ARGUMENTS)

    gencc = result["sources"]["gencc"]
    assert result["status"] == "consistent"
    assert gencc["status"] == "ok"
    assert "Operation not permitted" in gencc["cache_error"]
    assert gencc["cache"] is None
    jsonschema.validate(result, catalog_entry()["return_schema"])


# --------------------------------------------------------------------------- #
# Catalog registration: closed schema, valid example, every status validates
# --------------------------------------------------------------------------- #
def catalog_entry():
    catalog = ROOT / "src/tooluniverse/data/clinical_calculators_tools.json"
    return next(
        item
        for item in json.loads(catalog.read_text())
        if item["name"] == "ACMG_check_gene_disease_scene"
    )


def assert_closed(schema):
    if isinstance(schema, dict):
        if schema.get("type") == "object":
            assert schema.get("additionalProperties") is False, schema
        for value in schema.values():
            assert_closed(value)
    elif isinstance(schema, list):
        for value in schema:
            assert_closed(value)


def test_catalog_entry_is_closed_and_its_example_validates():
    config = catalog_entry()

    assert config["type"] == "ClinicalCalculatorTool"
    assert config["fields"] == {"calculator": "acmg_check_gene_disease_scene"}
    assert_closed(config["parameter"])
    assert config["parameter"]["required"] == ["gene", "mondo_id", "inheritance_id"]
    jsonschema.validate(config["test_examples"][0], config["parameter"])


def _run_through_dispatch(monkeypatch, gencc_rows=(), clingen_rows=()):
    monkeypatch.setattr(
        "tooluniverse.acmg_scene_preflight._default_gencc",
        lambda: {"rows": list(gencc_rows), "provenance": {"url": GENCC_TSV_URL}},
    )
    monkeypatch.setattr(
        "tooluniverse.acmg_scene_preflight._default_clingen_gene_validity",
        lambda gene: {"rows": list(clingen_rows), "provenance": {}},
    )
    return ClinicalCalculatorTool(catalog_entry())


@pytest.mark.parametrize(
    "gene, mondo, inheritance, gencc_rows, clingen_rows, expected",
    [
        ("TCF12", HH26, AD, [gencc_row("TCF12", HH26)], [], "consistent"),
        ("TCF12", HH15, AD, [], [], "conflict"),
        ("TCF12", "MONDO:9999999", AD, [], [], "unverified"),
        ("TCF12", HH26, None, [gencc_row("TCF12", HH26)], [], "unverified"),
    ],
)
def test_every_status_validates_against_the_catalog_return_schema(
    monkeypatch, gene, mondo, inheritance, gencc_rows, clingen_rows, expected
):
    tool = _run_through_dispatch(monkeypatch, gencc_rows, clingen_rows)

    result = tool.run({"gene": gene, "mondo_id": mondo, "inheritance_id": inheritance})

    assert result["status"] == expected
    jsonschema.validate(result, catalog_entry()["return_schema"])


def test_dispatch_reports_malformed_input_through_the_error_branch(monkeypatch):
    tool = _run_through_dispatch(monkeypatch)

    result = tool.run(
        {
            "gene": "TCF12",
            "mondo_id": "HH15 (MONDO:0013946; OMIM:614880)",
            "inheritance_id": AD,
        }
    )

    assert result["status"] == "error"
    assert "composite display string" in result["error"]
    jsonschema.validate(result, catalog_entry()["return_schema"])
    jsonschema.validate(
        {
            "status": "error",
            "error": "x",
            "error_details": {"type": "UnsupportedIdentifier"},
        },
        catalog_entry()["return_schema"],
    )


def test_the_shipped_example_conflicts_through_the_curated_subtype_rule():
    example = catalog_entry()["test_examples"][0]

    result = check_gene_disease_scene(
        example,
        gencc=lambda: {
            "rows": [gencc_row("HS6ST1", HH15, "Limited", AD)],
            "provenance": {},
        },
        clingen_gene_validity=lambda gene: {"rows": [], "provenance": {}},
    )

    assert result["status"] == "conflict"
    assert result["rule"] == "curated_subtype_gene_mismatch"
    assert result["other_gene"]["genes"] == ["HS6ST1"]
