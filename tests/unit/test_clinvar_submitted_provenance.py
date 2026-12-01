"""ACMG P0 (acmg-p0-clinvar-20261201): version/snapshot provenance, per-type
aggregates and per-SCV assertion detail in ``ClinVar_get_submitted_records``.

What the adapter verified but used to discard, and what it never read:
- the VCV ``@Version`` (checked on a versioned request, then dropped) and the
  archive-level snapshot attributes (RecordType, RecordStatus, dates);
- the aggregate classification TYPE (the legacy fields return the first block,
  so a somatic-only record read like a germline one);
- ``<Assertion>`` (variation to disease / variation to included disease), the
  somatic ``ClinicalImpactAssertionType`` / significance / drug, the SCV
  ``<RecordStatus>``, ``DeletedSCVList`` and any malformed assertion;
- a conservative origin roll-up next to the raw ``origins`` list.

Contract pinned here (every legacy key keeps its name, type and meaning):
- ``vcv_accession`` stays WITHOUT a version; ``vcv_version`` and
  ``vcv_accession_versioned`` are added;
- ``classification_type_counts`` always has the four keys germline,
  somatic_clinical_impact, oncogenicity, unknown and is counted from
  ``classification_type`` alone -- never from origin, never from
  ``total_submissions``;
- a submission with no usable classification type is counted under ``unknown``,
  never under germline;
- origin never re-types a submission: a germline classification on a
  somatic-origin sample stays ``germline`` (the pattern of the four
  "variation to included disease" SCVs on public VCV000013961);
- ``citations`` (list of PMID strings) and ``citation_details`` are unchanged;
- ``independent_acmg_evidence`` is always ``false``: these are submitter
  assertions about the variant, not ACMG/AMP criterion evidence.

Fixtures live in ``tests/fixtures/clinvar/``: one trimmed PUBLIC record
(VCV004953512 v1, ``Origin=de novo``) and two SYNTHETIC records. The six-submission
record is a behavior fixture only; it is not a claim about any original report.

All network access is mocked; no test reaches NCBI.
"""

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import jsonschema
import pytest

import tooluniverse.clinvar_submitted_tool as module
from tooluniverse.clinvar_submitted_tool import ClinVarSubmittedRecordsTool
from tooluniverse.build_optimizer import calculate_tool_hash

pytestmark = pytest.mark.unit

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "clinvar"
SIX_MIXED = FIXTURE_DIR / "synthetic_vcv_six_mixed_submissions.xml"
EDGE_CASES = FIXTURE_DIR / "synthetic_vcv_edge_cases.xml"
PUBLIC_DENOVO = FIXTURE_DIR / "public_VCV004953512_v1_trimmed.xml"

RETRIEVED_AT = "2026-12-01T00:00:00+00:00"

# Every key a submission may carry. Pinned so no future change can smuggle in
# an evidence-like field (ps/pm/pp/bs/bp codes, scores, weights).
LEGACY_SUBMISSION_KEYS = {
    "scv_accession",
    "classification",
    "classification_type",
    "review_status",
    "submitter",
    "submitter_org_id",
    "submitter_category",
    "condition",
    "last_evaluated",
    "submission_date",
    "date_last_updated",
    "contributes_to_aggregate_classification",
    "assertion_method",
    "citations",
    "citation_details",
    "collection_methods",
    "origins",
    "affected_status",
    "sex",
    "ages",
    "clinical_features",
    "families_with_variant",
}
NEW_SUBMISSION_KEYS = {
    "assertion_type",
    "record_status",
    "record_is_current",
    "date_created",
    "somatic_impact_assertion_type",
    "somatic_impact_clinical_significance",
    "somatic_impact_drugs",
    "origin_categories",
    "origin_pattern",
    "is_de_novo",
    "assertion_flags",
}
SUBMISSION_KEYS = LEGACY_SUBMISSION_KEYS | NEW_SUBMISSION_KEYS

LEGACY_DATA_KEYS = {
    "variation_id",
    "vcv_accession",
    "name",
    "aggregate_classification",
    "aggregate_review_status",
    "total_submissions",
    "submissions",
    "citations_complete",
}
NEW_DATA_KEYS = {
    "vcv_version",
    "vcv_accession_versioned",
    "record_type",
    "record_status",
    "date_created",
    "most_recent_submission",
    "aggregate_classification_type",
    "aggregate_classifications",
    "classification_type_counts",
    "deleted_submissions",
    "snapshot",
    "independent_acmg_evidence",
}


class _Response:
    def __init__(self, content: bytes, payload=None):
        self.content = content
        self.status_code = 200
        self._payload = payload

    def json(self):
        return self._payload


def _run(
    xml: bytes,
    variant_id: str,
    titles: dict | None = None,
    clock: str | None = RETRIEVED_AT,
):
    """Run the tool with efetch (XML) and the PubMed esummary title backfill
    both mocked. ``clock=None`` leaves the real clock in place."""
    titles = titles or {}

    def fake_get(url, params=None, timeout=None, headers=None):
        if "efetch" in url:
            return _Response(xml)
        assert "esummary" in url and params.get("db") == "pubmed"
        return _Response(
            b"{}",
            {"result": {pmid: {"title": title} for pmid, title in titles.items()}},
        )

    tool = ClinVarSubmittedRecordsTool({"name": "ClinVar_get_submitted_records"})
    patchers = [
        patch("tooluniverse.clinvar_submitted_tool.requests.get", side_effect=fake_get),
        patch("tooluniverse.clinvar_submitted_tool.enforce_provider_rate_limit"),
    ]
    if clock is not None:
        patchers.append(
            patch(
                "tooluniverse.clinvar_submitted_tool._utc_now_iso", return_value=clock
            )
        )
    for patcher in patchers:
        patcher.start()
    try:
        return tool.run({"variant_id": variant_id})
    finally:
        for patcher in patchers:
            patcher.stop()


def _six(variant_id="VCV001000000.7", **kwargs):
    return _run(SIX_MIXED.read_bytes(), variant_id, **kwargs)


def _edge(variant_id="VCV0002000000", **kwargs):
    return _run(EDGE_CASES.read_bytes(), variant_id, **kwargs)


def _by_scv(result):
    return {s["scv_accession"]: s for s in result["data"]["submissions"]}


def _counts(result):
    return result["data"]["classification_type_counts"]


def _schema():
    """The success branch of the catalog return_schema (the inner ``data``)."""
    registry = json.loads(
        (
            Path(__file__).resolve().parents[2]
            / "src/tooluniverse/data/clinvar_submitted_tools.json"
        ).read_text()
    )
    entry = next(t for t in registry if t["name"] == "ClinVar_get_submitted_records")
    return entry, entry["return_schema"]["oneOf"][0]


# ---------------------------------------------------------------------------
# Versioned ids, VCV and SCV versions, snapshot fields
# ---------------------------------------------------------------------------


def test_versioned_request_emits_vcv_version_and_versioned_accession():
    """The verified ``@Version`` is no longer discarded: the legacy
    ``vcv_accession`` stays unversioned and two new fields carry the version."""
    result = _six("VCV001000000.7")
    assert result["status"] == "success"
    data = result["data"]
    assert data["vcv_accession"] == "VCV001000000"  # legacy, unchanged
    assert data["vcv_version"] == "7"
    assert data["vcv_accession_versioned"] == "VCV001000000.7"
    assert result["metadata"]["queried_id"] == "VCV001000000.7"


def test_versioned_request_sends_the_suffix_to_ncbi():
    tool = ClinVarSubmittedRecordsTool({"name": "ClinVar_get_submitted_records"})
    with (
        patch(
            "tooluniverse.clinvar_submitted_tool.requests.get",
            return_value=_Response(SIX_MIXED.read_bytes()),
        ) as mock_get,
        patch("tooluniverse.clinvar_submitted_tool.enforce_provider_rate_limit"),
    ):
        assert tool.run({"variant_id": "vcv1000000.7"})["status"] == "success"
    # The first call is the VCV efetch; later calls are the PubMed backfill.
    efetch_calls = [c for c in mock_get.call_args_list if "efetch" in c.args[0]]
    assert len(efetch_calls) == 1
    assert efetch_calls[0].kwargs["params"]["id"] == "VCV001000000.7"


def test_bare_variation_id_is_normalized_and_snapshot_names_it():
    result = _six("1000000")
    assert result["status"] == "success"
    assert result["data"]["vcv_accession"] == "VCV001000000"
    assert result["data"]["snapshot"]["requested_id"] == "VCV001000000"


def test_snapshot_binds_accession_version_request_and_content_hash():
    """Snapshot identity: what was asked, what was served, whether the version
    was pinned, ClinVar's own dates, and a hash of the raw response bytes."""
    raw = SIX_MIXED.read_bytes()
    result = _six("VCV001000000.7")
    assert result["data"]["snapshot"] == {
        "vcv_accession": "VCV001000000",
        "vcv_version": "7",
        "vcv_accession_versioned": "VCV001000000.7",
        "requested_id": "VCV001000000.7",
        "requested_version": "7",
        "version_verified": True,
        "record_type": "classified",
        "record_status": "current",
        "date_created": "2019-01-02",
        "date_last_updated": "2026-10-30",
        "most_recent_submission": "2026-06-02",
        "retrieved_at": RETRIEVED_AT,
        "content_sha256": hashlib.sha256(raw).hexdigest(),
    }
    # The archive-level dates are also exposed at the top level.
    assert result["data"]["record_type"] == "classified"
    assert result["data"]["record_status"] == "current"
    assert result["data"]["date_created"] == "2019-01-02"
    assert result["data"]["most_recent_submission"] == "2026-06-02"
    assert result["metadata"]["date_last_updated"] == "2026-10-30"


def test_unversioned_request_reports_the_served_version_without_pinning_it():
    """An unversioned request gets the latest record: the served version is
    reported, but ``version_verified`` is null -- nothing was verified."""
    result = _six("VCV001000000")
    snapshot = result["data"]["snapshot"]
    assert snapshot["requested_id"] == "VCV001000000"
    assert snapshot["requested_version"] is None
    assert snapshot["version_verified"] is None
    assert snapshot["vcv_version"] == "7"
    assert snapshot["vcv_accession_versioned"] == "VCV001000000.7"


def test_archive_without_version_attribute_leaves_version_fields_null():
    """No ``@Version`` on an unversioned request is an explicit null, never a
    fabricated version. (A versioned request already hard-errors.)"""
    xml = b"""<ClinVarResult-Set><VariationArchive VariationID="5" Accession="VCV000000005"
        RecordType="classified"><ClassifiedRecord></ClassifiedRecord></VariationArchive></ClinVarResult-Set>"""
    result = _run(xml, "VCV000000005")
    assert result["status"] == "success"
    assert result["data"]["vcv_accession"] == "VCV000000005"
    assert result["data"]["vcv_version"] is None
    assert result["data"]["vcv_accession_versioned"] is None
    assert result["data"]["snapshot"]["vcv_version"] is None
    assert result["data"]["snapshot"]["vcv_accession_versioned"] is None
    assert result["data"]["snapshot"]["version_verified"] is None


def test_snapshot_hash_changes_with_response_bytes_even_when_parse_does_not():
    """The hash is of the raw bytes, not of the parsed record: trailing
    whitespace changes nothing in ``data`` except ``content_sha256``."""
    raw = SIX_MIXED.read_bytes()
    plain = _six("VCV001000000")["data"]
    assert plain == _six("VCV001000000")["data"]  # same fixture + clock -> identical
    with (
        patch("tooluniverse.clinvar_submitted_tool.requests.get") as mock_get,
        patch("tooluniverse.clinvar_submitted_tool.enforce_provider_rate_limit"),
        patch(
            "tooluniverse.clinvar_submitted_tool._utc_now_iso",
            return_value=RETRIEVED_AT,
        ),
    ):
        mock_get.return_value = _Response(raw + b"\n", {"result": {}})
        other = ClinVarSubmittedRecordsTool(
            {"name": "ClinVar_get_submitted_records"}
        ).run({"variant_id": "VCV001000000"})["data"]
    plain_hash = plain["snapshot"].pop("content_sha256")
    other_hash = other["snapshot"].pop("content_sha256")
    assert other == plain
    assert plain_hash == hashlib.sha256(raw).hexdigest()
    assert other_hash == hashlib.sha256(raw + b"\n").hexdigest()
    assert plain_hash != other_hash


def test_retrieved_at_is_a_utc_timestamp_not_a_clinvar_date():
    """``retrieved_at`` is the wall clock of the fetch and sits only inside
    ``snapshot``; ClinVar's own dates are never overwritten by it."""
    with (
        patch(
            "tooluniverse.clinvar_submitted_tool.requests.get",
            return_value=_Response(SIX_MIXED.read_bytes()),
        ),
        patch("tooluniverse.clinvar_submitted_tool.enforce_provider_rate_limit"),
    ):
        result = ClinVarSubmittedRecordsTool(
            {"name": "ClinVar_get_submitted_records"}
        ).run({"variant_id": "VCV001000000"})
    retrieved_at = result["data"]["snapshot"]["retrieved_at"]
    assert retrieved_at.endswith("+00:00")
    assert retrieved_at != result["data"]["snapshot"]["date_last_updated"]
    assert "retrieved_at" not in result["data"]
    assert "retrieved_at" not in result["metadata"]


def test_every_submission_keeps_its_scv_version():
    """Control: SCV accessions keep their own version suffix, independent of
    the VCV version (SCV000000003.3 and SCV000000006.2 differ from VCV .7)."""
    result = _six("VCV001000000.7")
    assert [s["scv_accession"] for s in result["data"]["submissions"]] == [
        "SCV000000001.2",
        "SCV000000002.1",
        "SCV000000003.3",
        "SCV000000004.1",
        "SCV000000005.1",
        "SCV000000006.2",
    ]


# ---------------------------------------------------------------------------
# Mixed germline / somatic clinical impact / oncogenicity / unknown
# ---------------------------------------------------------------------------


def test_six_mixed_submissions_count_per_type_and_never_fold_somatic_into_germline():
    """Behavior fixture (synthetic, six SCVs): 3 germline, 2 somatic clinical
    impact, 1 oncogenicity. ``total_submissions`` is the total over all types
    and is NOT the germline count."""
    result = _six()
    assert result["status"] == "success"
    data = result["data"]
    assert data["total_submissions"] == 6
    assert _counts(result) == {
        "germline": {"submissions": 3, "current": 3, "contributes_to_aggregate": 2},
        "somatic_clinical_impact": {
            "submissions": 2,
            "current": 2,
            "contributes_to_aggregate": 1,
        },
        "oncogenicity": {"submissions": 1, "current": 1, "contributes_to_aggregate": 1},
        "unknown": {"submissions": 0, "current": 0, "contributes_to_aggregate": 0},
    }
    assert data["total_submissions"] != _counts(result)["germline"]["submissions"]
    assert (
        sum(c["submissions"] for c in _counts(result).values())
        == data["total_submissions"]
    )


def test_type_specific_aggregates_keep_clinvar_grouping_and_order():
    """One aggregate entry per ClinVar classification block, in document
    order, with the counts ClinVar itself reports; the legacy fields are
    untouched and now say which type they came from."""
    result = _six()
    data = result["data"]
    assert data["aggregate_classification"] == "Pathogenic/Likely pathogenic"
    assert (
        data["aggregate_review_status"]
        == "criteria provided, multiple submitters, no conflicts"
    )
    assert data["aggregate_classification_type"] == "germline"
    assert data["aggregate_classifications"] == [
        {
            "classification_type": "germline",
            "element": "GermlineClassification",
            "description": "Pathogenic/Likely pathogenic",
            "review_status": "criteria provided, multiple submitters, no conflicts",
            "explanation": "Pathogenic (1); Likely pathogenic (1)",
            "date_last_evaluated": "2026-10-15",
            "number_of_submissions": "3",
            "number_of_submitters": "3",
            "date_created": "2019-01-02",
            "most_recent_submission": "2026-10-15",
        },
        {
            "classification_type": "somatic_clinical_impact",
            "element": "SomaticClinicalImpact",
            "description": "Tier I - Strong",
            "review_status": "criteria provided, multiple submitters",
            "explanation": "Tier I - Strong",
            "date_last_evaluated": "2026-06-02",
            "number_of_submissions": "2",
            "number_of_submitters": "2",
            "date_created": "2026-06-02",
            "most_recent_submission": "2026-06-02",
        },
        {
            "classification_type": "oncogenicity",
            "element": "OncogenicityClassification",
            "description": "Oncogenic",
            "review_status": "criteria provided, single submitter",
            "explanation": "Oncogenic (1)",
            "date_last_evaluated": "2026-05-05",
            "number_of_submissions": "1",
            "number_of_submitters": "1",
            "date_created": "2026-05-05",
            "most_recent_submission": "2026-05-05",
        },
    ]
    assert result["metadata"]["number_of_submissions_reported"] == "6"


def test_unrecognized_classification_type_is_explicit_not_guessed():
    """A classification element this adapter does not know (ClinVar says more
    types may come) is never read as germline: the SCV lands under ``unknown``
    with a flag naming the element, and an unknown aggregate block is listed
    with its tag instead of being dropped."""
    xml = b"""<ClinVarResult-Set><VariationArchive VariationID="9" Accession="VCV000000009">
        <ClassifiedRecord><Classifications>
          <GermlineClassification><ReviewStatus>no classifications provided</ReviewStatus>
            <Description>not provided</Description></GermlineClassification>
          <PharmacogenomicClassification><Description>rapid metabolizer</Description>
          </PharmacogenomicClassification>
        </Classifications>
        <ClinicalAssertionList><ClinicalAssertion>
          <ClinVarAccession Accession="SCV000000009" Version="1" SubmitterName="X"/>
          <RecordStatus>current</RecordStatus>
          <Classification><ReviewStatus>no assertion criteria provided</ReviewStatus>
            <PharmacogenomicClassification>rapid metabolizer</PharmacogenomicClassification>
          </Classification>
        </ClinicalAssertion></ClinicalAssertionList>
        </ClassifiedRecord></VariationArchive></ClinVarResult-Set>"""
    result = _run(xml, "VCV000000009")
    data = result["data"]
    sub = data["submissions"][0]
    assert sub["classification_type"] is None
    assert sub["classification"] is None
    flags = sub["assertion_flags"]
    assert any(f.startswith("unrecognized_classification_element") for f in flags)
    assert any("PharmacogenomicClassification" in f for f in flags)
    assert _counts(result)["unknown"]["submissions"] == 1
    assert _counts(result)["germline"]["submissions"] == 0
    # Legacy aggregate is still the first known block.
    assert data["aggregate_classification"] == "not provided"
    assert data["aggregate_classification_type"] == "germline"
    assert [
        (a["classification_type"], a["element"])
        for a in data["aggregate_classifications"]
    ] == [
        ("germline", "GermlineClassification"),
        ("unknown", "PharmacogenomicClassification"),
    ]


def test_somatic_only_record_legacy_aggregate_is_labeled_somatic_not_germline():
    """A record with no germline block: the legacy ``aggregate_classification``
    keeps its value (first block) but ``aggregate_classification_type`` names
    it somatic, so nothing downstream can read it as a germline aggregate."""
    xml = b"""<ClinVarResult-Set><VariationArchive VariationID="9" Accession="VCV000000009"
        Version="2" NumberOfSubmissions="1"><ClassifiedRecord>
        <Classifications><SomaticClinicalImpact NumberOfSubmissions="1">
          <ReviewStatus>criteria provided, single submitter</ReviewStatus>
          <Description>Tier II - Potential</Description>
        </SomaticClinicalImpact></Classifications>
        <ClinicalAssertionList><ClinicalAssertion>
          <ClinVarAccession Accession="SCV000000009" Version="1" SubmitterName="X"/>
          <RecordStatus>current</RecordStatus>
          <Classification><ReviewStatus>no assertion criteria provided</ReviewStatus>
            <SomaticClinicalImpact ClinicalImpactAssertionType="prognostic"
                ClinicalImpactClinicalSignificance="poor outcome">Tier II - Potential</SomaticClinicalImpact>
          </Classification>
        </ClinicalAssertion></ClinicalAssertionList>
        </ClassifiedRecord></VariationArchive></ClinVarResult-Set>"""
    result = _run(xml, "VCV000000009.2")
    data = result["data"]
    assert data["aggregate_classification"] == "Tier II - Potential"
    assert data["aggregate_classification_type"] == "somatic_clinical_impact"
    assert [a["classification_type"] for a in data["aggregate_classifications"]] == [
        "somatic_clinical_impact"
    ]
    assert _counts(result)["germline"] == {
        "submissions": 0,
        "current": 0,
        "contributes_to_aggregate": 0,
    }
    assert _counts(result)["somatic_clinical_impact"]["submissions"] == 1
    # Somatic detail is read from the attributes, not from the guideline text.
    sub = data["submissions"][0]
    assert sub["somatic_impact_assertion_type"] == "prognostic"
    assert sub["somatic_impact_clinical_significance"] == "poor outcome"
    assert sub["somatic_impact_drugs"] is None
    assert sub["assertion_method"] is None
    assert data["snapshot"]["version_verified"] is True


def test_missing_classifications_block_yields_null_type_and_empty_list():
    xml = b"""<ClinVarResult-Set><VariationArchive VariationID="9" Accession="VCV000000009">
        <ClassifiedRecord></ClassifiedRecord></VariationArchive></ClinVarResult-Set>"""
    result = _run(xml, "VCV000000009")
    data = result["data"]
    assert data["aggregate_classification"] is None
    assert data["aggregate_review_status"] is None
    assert data["aggregate_classification_type"] is None
    assert data["aggregate_classifications"] == []
    assert data["deleted_submissions"] == []


def test_origin_never_retypes_a_submission():
    """SCV000000003 is a GERMLINE classification on a SOMATIC-origin sample
    (the pattern of VCV000013961's "variation to included disease" SCVs).
    Its type stays germline; the somatic count does not include it; and the
    germline count never comes from ``origins``."""
    result = _six()
    subs = _by_scv(result)
    third = subs["SCV000000003.3"]
    assert third["classification_type"] == "germline"
    assert third["classification"] == "Pathogenic"
    assert third["origins"] == ["somatic"]
    assert third["origin_categories"] == ["somatic"]
    assert third["origin_pattern"] == "somatic"
    assert third["contributes_to_aggregate_classification"] is False
    # Counted by type: 3 germline (incl. this one), 2 somatic clinical impact.
    assert _counts(result)["germline"]["submissions"] == 3
    assert _counts(result)["somatic_clinical_impact"]["submissions"] == 2
    # Counted by type with a type filter, not by origin: a type-based
    # germline selection includes it, an origin-based one would not.
    by_type = [s for s in subs.values() if s["classification_type"] == "germline"]
    assert len(by_type) == 3 and third in by_type
    assert third not in [s for s in by_type if s["origin_pattern"] == "germline"]


def test_de_novo_origin_is_kept_as_a_submitter_observation_not_evidence():
    result = _six()
    sub = _by_scv(result)["SCV000000002.1"]
    assert sub["origins"] == ["de novo"]
    assert sub["origin_categories"] == ["de_novo"]
    assert sub["origin_pattern"] == "de_novo"
    assert sub["is_de_novo"] is True
    # Everything else is simply not de novo.
    assert [s["is_de_novo"] for s in result["data"]["submissions"]] == [
        False,
        True,
        False,
        False,
        False,
        False,
    ]
    # And an origin is never an ACMG criterion: no evidence-like key exists.
    assert result["data"]["independent_acmg_evidence"] is False
    assert not {"evidence", "evidence_code", "criteria", "ps2", "pm6", "score"} & set(
        sub
    )


def test_somatic_impact_assertion_type_and_significance_are_separate_from_method():
    """``somatic_impact_*`` come from the SomaticClinicalImpact attributes;
    ``assertion_method`` is the guideline text under AttributeSet. They are
    independent: one submission has both, one has neither."""
    result = _six()
    subs = _by_scv(result)
    diagnostic = subs["SCV000000004.1"]
    assert diagnostic["classification_type"] == "somatic_clinical_impact"
    assert diagnostic["somatic_impact_assertion_type"] == "diagnostic"
    assert diagnostic["somatic_impact_clinical_significance"] == "supports diagnosis"
    assert diagnostic["somatic_impact_drugs"] is None
    assert diagnostic["assertion_method"] == "AMP/ASCO/CAP (Somatic) Guidelines, 2017"
    assert diagnostic["assertion_type"] == "variation to disease"

    therapeutic = subs["SCV000000005.1"]
    assert therapeutic["somatic_impact_assertion_type"] == "therapeutic"
    assert therapeutic["somatic_impact_clinical_significance"] == "sensitivity/response"
    assert therapeutic["somatic_impact_drugs"] == "Syntheticinib;Syntheticmab"
    assert therapeutic["assertion_method"] is None
    assert therapeutic["assertion_type"] == "variation to included disease"
    assert therapeutic["contributes_to_aggregate_classification"] is False

    # Non-somatic submissions carry explicit nulls, not another type's value.
    for scv in ("SCV000000001.2", "SCV000000002.1", "SCV000000003.3", "SCV000000006.2"):
        assert subs[scv]["somatic_impact_assertion_type"] is None
        assert subs[scv]["somatic_impact_clinical_significance"] is None
        assert subs[scv]["somatic_impact_drugs"] is None


def test_assertion_type_is_the_assertion_element_not_the_guideline():
    result = _six()
    subs = _by_scv(result)
    assert subs["SCV000000001.2"]["assertion_type"] == "variation to disease"
    assert subs["SCV000000001.2"]["assertion_method"] == "ACMG Guidelines, 2015"
    assert subs["SCV000000006.2"]["assertion_type"] == "variation to included disease"
    assert subs["SCV000000006.2"]["assertion_method"] is None


def test_citations_stay_legacy_pmids_plus_details_on_a_mixed_record():
    """Citation compatibility on the six-submission record: ``citations`` is
    still the upstream list of PMID strings from Classification/Citation only;
    ``citation_details`` still carries every supported path with provenance;
    the DOI is still disclosed as a warning rather than exposed."""
    result = _six(
        titles={
            "10000001": "Synthetic title A",
            "10000002": "Synthetic title B",
            "25741868": "ACMG 2015",
        }
    )
    subs = _by_scv(result)
    first = subs["SCV000000001.2"]
    assert first["citations"] == ["10000001"]
    assert first["citation_details"] == [
        {
            "pmid": "10000001",
            "title": "Synthetic title A",
            "source_path": "Classification/Citation",
        },
        {
            "pmid": "25741868",
            "title": "ACMG 2015",
            "source_path": "AttributeSet/Citation",
        },
    ]
    fourth = subs["SCV000000004.1"]
    assert fourth["citations"] == ["10000001", "10000002"]
    assert [(c["pmid"], c["source_path"]) for c in fourth["citation_details"]] == [
        ("10000001", "Classification/Citation"),
        ("10000002", "Classification/Citation"),
    ]
    assert subs["SCV000000002.1"]["citations"] == []
    assert subs["SCV000000002.1"]["citation_details"] == []
    # A non-PubMed ID is still not exposed and still flips completeness.
    assert result["data"]["citations_complete"] is False
    assert any("not PubMed" in w for w in result["data"]["citation_warnings"])


def test_clean_record_has_no_flags_no_deleted_and_exact_key_sets():
    result = _six()
    data = result["data"]
    assert all(s["assertion_flags"] == [] for s in data["submissions"])
    assert data["deleted_submissions"] == []
    assert all(s["record_status"] == "current" for s in data["submissions"])
    assert all(s["record_is_current"] is True for s in data["submissions"])
    assert all(s["date_created"] is not None for s in data["submissions"])
    # citation_warnings is the only optional legacy key (the fixture carries a
    # DOI); apart from it the key sets are exactly legacy + new, nothing else.
    assert set(data) - {"citation_warnings"} == LEGACY_DATA_KEYS | NEW_DATA_KEYS
    assert {frozenset(s) for s in data["submissions"]} == {frozenset(SUBMISSION_KEYS)}


# ---------------------------------------------------------------------------
# Removed, malformed and mixed-origin assertions
# ---------------------------------------------------------------------------


def test_removed_record_status_is_explicit_and_left_out_of_the_current_count():
    """``RecordStatus=removed`` keeps its row (original grouping is preserved)
    with the status spelled out; the ``current`` sub-count excludes it while
    ``submissions`` still includes it."""
    result = _edge()
    removed = _by_scv(result)["SCV000000101.2"]
    assert removed["record_status"] == "removed"
    assert removed["record_is_current"] is False
    assert removed["assertion_flags"] == ["record_status_not_current"]
    assert removed["classification_type"] == "germline"
    germline = _counts(result)["germline"]
    assert germline["submissions"] == 6  # A, B, F, G, H, I
    assert germline["current"] == 4  # F, G, H, I -- A removed, B unknown status
    assert germline["contributes_to_aggregate"] == 2  # B, H


def test_missing_record_status_is_null_not_current():
    """No ``<RecordStatus>`` element is an explicit null and is not counted as
    current -- absence is never read as 'current'."""
    result = _edge()
    sub = _by_scv(result)["SCV000000102.1"]
    assert sub["record_status"] is None
    assert sub["record_is_current"] is None
    assert "record_status_missing" in sub["assertion_flags"]


def test_missing_or_empty_classification_lands_in_unknown_never_germline():
    """Three malformations, one outcome: a submission whose classification
    cannot be read is counted under ``unknown`` and never under germline, even
    when the empty element is ``<GermlineClassification>``."""
    result = _edge()
    subs = _by_scv(result)
    no_element = subs["SCV000000103.1"]
    assert no_element["classification"] is None
    assert no_element["classification_type"] is None
    assert no_element["assertion_flags"] == ["classification_missing"]
    assert no_element["origins"] == []
    assert no_element["origin_categories"] == []
    assert no_element["origin_pattern"] == "not_provided"
    assert no_element["is_de_novo"] is False

    no_type = subs["SCV000000104.1"]
    assert no_type["classification_type"] is None
    assert no_type["assertion_flags"] == ["classification_element_missing"]

    blank = subs["SCV000000105.1"]
    assert blank["classification"] is None
    assert blank["classification_type"] is None
    assert blank["assertion_flags"] == ["classification_text_empty"]

    assert _counts(result)["unknown"] == {
        "submissions": 3,
        "current": 3,
        "contributes_to_aggregate": 0,
    }
    assert _counts(result)["germline"]["submissions"] == 6
    assert result["data"]["total_submissions"] == 10


def test_double_classification_element_keeps_legacy_match_and_is_flagged():
    """Two type elements in one SCV (an SCV carries exactly one type): the
    legacy first match is preserved so existing callers see no change, and the
    contradiction is flagged instead of silently resolved."""
    result = _edge()
    sub = _by_scv(result)["SCV000000106.1"]
    assert sub["classification"] == "Pathogenic"
    assert sub["classification_type"] == "germline"
    assert "multiple_classification_elements" in sub["assertion_flags"]
    # The somatic attributes are still reported raw, next to the flag.
    assert sub["somatic_impact_assertion_type"] == "diagnostic"


def test_missing_accession_and_assertion_element_are_flagged():
    result = _edge()
    sub = _by_scv(result)[None]
    assert sub["scv_accession"] is None
    assert sub["classification_type"] == "germline"
    assert sub["assertion_type"] is None
    assert set(sub["assertion_flags"]) == {
        "clinvar_accession_missing",
        "assertion_type_missing",
    }


def test_mixed_inherited_other_and_unknown_origins_are_distinguished():
    """Origin roll-up: mixed germline+somatic in one SCV is surfaced as
    ``mixed`` (not unioned into one label), inherited-family literals collapse
    to ``inherited``, an unrecognized literal is kept raw and bucketed as
    ``other``, and an explicit 'not provided' is ``unknown`` -- all distinct
    from ``not_provided`` (no Origin element at all)."""
    subs = _by_scv(_edge())
    mixed = subs[None]
    assert mixed["origins"] == ["germline", "somatic"]
    assert mixed["origin_categories"] == ["germline", "somatic"]
    assert mixed["origin_pattern"] == "mixed"

    inherited = subs["SCV000000108.1"]
    assert inherited["origins"] == ["inherited", "maternal", "paternal"]
    assert inherited["origin_categories"] == ["inherited"]
    assert inherited["origin_pattern"] == "inherited"
    assert inherited["is_de_novo"] is False

    other = subs["SCV000000109.1"]
    assert other["origins"] == ["blood-derived"]
    assert other["origin_categories"] == ["other"]
    assert other["origin_pattern"] == "other"

    unknown = subs["SCV000000110.1"]
    assert unknown["origins"] == ["not provided"]
    assert unknown["origin_categories"] == ["unknown"]
    assert unknown["origin_pattern"] == "unknown"

    assert subs["SCV000000103.1"]["origin_pattern"] == "not_provided"


def test_somatic_impact_without_assertion_type_is_null_and_flagged():
    result = _edge()
    sub = _by_scv(result)["SCV000000110.1"]
    assert sub["classification_type"] == "somatic_clinical_impact"
    assert sub["classification"] == "Tier III - Uncertain significance"
    assert sub["somatic_impact_assertion_type"] is None
    assert sub["somatic_impact_clinical_significance"] is None
    assert "somatic_impact_assertion_type_missing" in sub["assertion_flags"]
    assert _counts(result)["somatic_clinical_impact"] == {
        "submissions": 1,
        "current": 1,
        "contributes_to_aggregate": 0,
    }
    assert _counts(result)["oncogenicity"] == {
        "submissions": 0,
        "current": 0,
        "contributes_to_aggregate": 0,
    }


def test_deleted_scvs_are_listed_separately_and_never_counted():
    """``DeletedSCVList`` holds SCVs ClinVar already removed from the record;
    they are listed with their deletion date and are not submissions."""
    result = _edge()
    assert result["data"]["deleted_submissions"] == [
        {
            "scv_accession": "SCV000000099.1",
            "date_deleted": "2024-03-03",
            "description": "Synthetic note: replaced by a newer submission from the same submitter.",
        },
        {
            "scv_accession": "SCV000000098.2",
            "date_deleted": "2023-02-02",
            "description": "not specified",
        },
    ]
    assert result["data"]["total_submissions"] == 10
    assert len(result["data"]["submissions"]) == 10
    assert not {"SCV000000099.1", "SCV000000098.2"} & set(_by_scv(result))


def test_germline_only_edge_record_labels_the_legacy_aggregate_germline():
    result = _edge()
    assert result["data"]["aggregate_classification_type"] == "germline"
    assert [
        a["classification_type"] for a in result["data"]["aggregate_classifications"]
    ] == ["germline"]
    assert result["data"]["aggregate_classification"] == "Likely pathogenic"


# ---------------------------------------------------------------------------
# Public record with provenance: real NCBI shape, Origin=de novo
# ---------------------------------------------------------------------------


def test_public_denovo_record_parses_with_version_and_provenance():
    """Trimmed public VCV004953512 version 1 (one germline SCV, de novo)."""
    raw = PUBLIC_DENOVO.read_bytes()
    result = _run(raw, "VCV004953512.1", titles={"25741868": "ACMG 2015"})
    assert result["status"] == "success"
    data = result["data"]
    assert data["vcv_accession"] == "VCV004953512"
    assert data["vcv_version"] == "1"
    assert data["vcv_accession_versioned"] == "VCV004953512.1"
    assert data["snapshot"] == {
        "vcv_accession": "VCV004953512",
        "vcv_version": "1",
        "vcv_accession_versioned": "VCV004953512.1",
        "requested_id": "VCV004953512.1",
        "requested_version": "1",
        "version_verified": True,
        "record_type": "classified",
        "record_status": "current",
        "date_created": "2026-09-22",
        "date_last_updated": "2026-09-27",
        "most_recent_submission": "2026-09-22",
        "retrieved_at": RETRIEVED_AT,
        "content_sha256": hashlib.sha256(raw).hexdigest(),
    }
    assert _counts(result)["germline"] == {
        "submissions": 1,
        "current": 1,
        "contributes_to_aggregate": 1,
    }
    sub = data["submissions"][0]
    assert sub["scv_accession"] == "SCV007904582.1"
    assert sub["classification_type"] == "germline"
    assert sub["origins"] == ["de novo"]
    assert sub["origin_categories"] == ["de_novo"]
    assert sub["origin_pattern"] == "de_novo"
    assert sub["is_de_novo"] is True
    assert sub["assertion_type"] == "variation to disease"
    assert sub["assertion_method"] == "ACMG Guidelines, 2015"
    assert sub["record_status"] == "current"
    assert sub["date_created"] == "2026-09-22"
    assert sub["assertion_flags"] == []
    assert sub["citations"] == []
    assert sub["citation_details"] == [
        {
            "pmid": "25741868",
            "title": "ACMG 2015",
            "source_path": "AttributeSet/Citation",
        }
    ]
    assert (
        data["aggregate_classifications"][0]["explanation"] == "Likely pathogenic (1)"
    )
    assert data["aggregate_classifications"][0]["number_of_submissions"] == "1"


# ---------------------------------------------------------------------------
# Catalog schema and SDK metadata stay in sync (targeted, no broad regen)
# ---------------------------------------------------------------------------


def test_catalog_schema_declares_and_validates_the_new_fields():
    entry, success = _schema()
    assert "vcv_version" in success["properties"]
    assert "vcv_accession_versioned" in success["properties"]
    assert "aggregate_classification_type" in success["properties"]
    assert "aggregate_classifications" in success["properties"]
    assert "classification_type_counts" in success["properties"]
    assert "deleted_submissions" in success["properties"]
    assert "snapshot" in success["properties"]
    assert "independent_acmg_evidence" in success["properties"]
    item_props = success["properties"]["submissions"]["items"]["properties"]
    for key in NEW_SUBMISSION_KEYS:
        assert key in item_props, key
    assert set(success["properties"]["snapshot"]["properties"]) == {
        "vcv_accession",
        "vcv_version",
        "vcv_accession_versioned",
        "requested_id",
        "requested_version",
        "version_verified",
        "record_type",
        "record_status",
        "date_created",
        "date_last_updated",
        "most_recent_submission",
        "retrieved_at",
        "content_sha256",
    }
    # Legacy citations contract is still what it was.
    assert item_props["citations"]["items"]["type"] == "string"
    assert set(item_props["citation_details"]["items"]["properties"]) == {
        "pmid",
        "title",
        "source_path",
    }
    # Both fixture outputs validate against the declared data shape, and the
    # description states the evidence boundary.
    jsonschema.validate(_six()["data"], success)
    jsonschema.validate(_edge()["data"], success)
    jsonschema.validate(
        _run(PUBLIC_DENOVO.read_bytes(), "VCV004953512")["data"], success
    )
    assert "not ACMG" in entry["description"]


def test_sdk_metadata_hash_matches_the_catalog_entry():
    """The wrapper file is unchanged (the description keeps its opening), so
    only the hash in ``.tool_metadata.json`` must move with the entry."""
    (
        Path(__file__).resolve().parents[2]
        / "src/tooluniverse/data/clinvar_submitted_tools.json"
    )
    metadata = json.loads(
        (
            Path(__file__).resolve().parents[2]
            / "src/tooluniverse/tools/.tool_metadata.json"
        ).read_text()
    )
    from tooluniverse import ToolUniverse

    catalog = (
        Path(__file__).resolve().parents[2]
        / "src/tooluniverse/data/clinvar_submitted_tools.json"
    )
    tu = ToolUniverse()
    tu.load_tools(tool_config_files={"clinvar_submitted": str(catalog)}, quiet=True)
    config = tu.all_tool_dict["ClinVar_get_submitted_records"]
    assert calculate_tool_hash(config) == metadata["ClinVar_get_submitted_records"]
