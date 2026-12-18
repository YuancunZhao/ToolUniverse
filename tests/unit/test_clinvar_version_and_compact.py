"""ClinVar version status and the optional compact search projection.

Two changes to the ClinVar tools, both exercised here offline against
synthetic NCBI responses shaped like the real ones (esummary states
``accession_version`` and leaves ``record_status`` empty on a current record;
the VCV XML carries ``Version`` on the VariationArchive):

- ``ClinVar_get_variant_details`` accepts a Variation ID or a VCV accession,
  with or without a version. A version pins one exact snapshot, and the
  response says whether that snapshot is the current one. The check that the
  served archive IS the requested version is what the tests guard hardest:
  asked for a version that does not exist, NCBI answers HTTP 200 with the
  LATEST archive (observed live 2026-12-16), which would otherwise be passed
  off as the snapshot that was asked for.
- ``ClinVar_search_variants`` takes an opt-in ``response_mode="compact"``
  that projects each row and leaves paging, filters and completeness flags
  exactly those of the full response.

No test reaches NCBI.
"""

import ast
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from tooluniverse.clinvar_tool import (
    ClinVarGetVariantDetails,
    ClinVarSearchVariants,
    _evaluation_date,
)
from tooluniverse.tools import ClinVar_search_variants

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_ACCESSION = "VCV000014206"
_UID = "14206"
_SEARCH_CATALOG = _REPO / "src/tooluniverse/data/clinvar_tools.json"


# --------------------------------------------------------------------------- #
# Synthetic NCBI responses
# --------------------------------------------------------------------------- #
def _record(version="3", **overrides):
    """One db=clinvar esummary record in NCBI's real shape."""
    record = {
        "uid": _UID,
        "accession": _ACCESSION,
        "accession_version": f"{_ACCESSION}.{version}",
        "record_status": "",
        "obj_type": "single nucleotide variant",
        "chr_sort": "17",
        "title": "NM_002982.4(CCL2):c.77-109=",
        "genes": [{"symbol": "CCL2", "geneid": "6347"}],
        "variation_set": [
            {
                "variation_name": "NM_002982.4(CCL2):c.77-109=",
                "variation_loc": [{"assembly_name": "GRCh38", "band": "17q12"}],
            }
        ],
        "germline_classification": {
            "description": "protective",
            "review_status": "no assertion criteria provided",
            "last_evaluated": "2003/11/07 00:00",
            "trait_set": [
                {
                    "trait_name": "Susceptibility to HIV infection",
                    "trait_xrefs": [
                        {"db_source": "MedGen", "db_id": "C1836230"},
                        {"db_source": "MONDO", "db_id": "MONDO:0004951"},
                    ],
                }
            ],
        },
    }
    record.update(overrides)
    return record


def _vcv_xml(
    version="1",
    accession=_ACCESSION,
    description="Likely pathogenic",
    review="criteria provided, single submitter",
    evaluated="2024-01-02",
    condition="Hereditary breast ovarian cancer syndrome",
    pmid=None,
    classified=True,
):
    """One ClinVar VCV archive, in the element order of the real XML."""
    citation = f'<Citation><ID Source="PubMed">{pmid}</ID></Citation>' if pmid else ""
    classifications = (
        f"""
      <Classifications>
        <GermlineClassification DateLastEvaluated="{evaluated}" NumberOfSubmissions="1" NumberOfSubmitters="1">
          <ReviewStatus>{review}</ReviewStatus>
          <Description>{description}</Description>
        </GermlineClassification>
      </Classifications>"""
        if classified
        else ""
    )
    assertion = (
        f"""
        <ClinicalAssertion ID="1" SubmissionDate="2024-01-02" ContributesToAggregateClassification="true">
          <ClinVarAccession Accession="SCV000000001" Version="1" SubmitterName="Example Lab" OrgID="1" OrganizationCategory="resource"/>
          <RecordStatus>current</RecordStatus>
          <Classification DateLastEvaluated="{evaluated}">
            <ReviewStatus>{review}</ReviewStatus>
            <GermlineClassification>{description}</GermlineClassification>
            {citation}
          </Classification>
          <Assertion>variation to disease</Assertion>
          <TraitSet Type="Disease">
            <Trait Type="Disease"><Name><ElementValue Type="Preferred">{condition}</ElementValue></Name></Trait>
          </TraitSet>
        </ClinicalAssertion>"""
        if classified
        else ""
    )
    return f"""<?xml version="1.0" encoding="UTF-8" ?>
<ClinVarResult-Set>
  <VariationArchive VariationID="{_UID}" VariationName="NM_002982.4(CCL2):c.77-109=" Accession="{accession}" Version="{version}" RecordType="classified">
    <RecordStatus>current</RecordStatus>
    <ClassifiedRecord>{classifications}
      <ClinicalAssertionList>{assertion}
      </ClinicalAssertionList>
    </ClassifiedRecord>
  </VariationArchive>
</ClinVarResult-Set>"""


class _DetailsApi:
    """Offline stand-in for the two NCBI endpoints the details tool uses."""

    def __init__(self, latest=None, xml_by_id=None, served=None):
        # `latest` is the esummary record for the numeric ID (current), or
        # None to make that lookup fail.
        self.latest = latest
        self._xml_by_id = xml_by_id or {}
        self._served = served
        self.esummary_calls = []
        self.efetch_ids = []

    def esummary(self, endpoint, params):
        self.esummary_calls.append((endpoint, dict(params)))
        if self.latest is None:
            return {"status": "error", "error": "offline"}
        # The success envelope _make_request builds around the payload.
        return {
            "status": "success",
            "data": {"result": {_UID: self.latest}},
            "url": "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi",
            "content_type": "application/json",
            "rate_limit_info": {"limit": "3", "remaining": "2"},
        }

    def http_get(self, url, *, params, **_kwargs):
        if "efetch" in url:
            self.efetch_ids.append(params["id"])
            # An archive that genuinely is the version requested, unless a
            # test supplies the one NCBI should serve instead.
            xml = self._served or self._xml_by_id.get(
                params["id"], _vcv_xml(version=params["id"].rsplit(".", 1)[-1])
            )
            return SimpleNamespace(status_code=200, content=xml.encode())
        # PubMed esummary: the title backfill the submitted-records tool runs.
        pmids = params["id"].split(",")
        return SimpleNamespace(
            status_code=200,
            json=lambda: {"result": {p: {"title": f"Title {p}"} for p in pmids}},
        )


def _details_tool(monkeypatch, latest=None, xml_by_id=None, served=None):
    api = _DetailsApi(latest=latest, xml_by_id=xml_by_id, served=served)
    tool = ClinVarGetVariantDetails({"name": "ClinVar_get_variant_details"})
    monkeypatch.setattr(tool, "_make_request", api.esummary)
    # The submitted-records tool keeps its real fetch + parse + version
    # check; only the network is replaced.
    monkeypatch.setattr(
        "tooluniverse.clinvar_submitted_tool.requests.get", api.http_get
    )
    monkeypatch.setattr(
        "tooluniverse.clinvar_submitted_tool.enforce_provider_rate_limit",
        lambda *_args: None,
    )
    return tool, api


_LEGACY_DETAIL_KEYS = {
    "variant_id",
    "accession",
    "obj_type",
    "chromosome",
    "location",
    "variation_name",
    "title",
    "genes",
    "clinical_significance",
    "review_status",
    "conditions",
    "condition_xrefs",
    "raw_data",
    "citations",
    "citations_complete",
}
_VERSION_KEYS = {
    "requested_accession",
    "returned_accession",
    "current_accession",
    "record_status",
    "last_evaluated",
}


# --------------------------------------------------------------------------- #
# Current lookup: Variation ID or unsuffixed accession
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "query", ["14206", _ACCESSION, "vcv000014206", " VCV14206 ", "VCV.14206", 14206]
)
def test_numeric_or_unsuffixed_accession_resolves_to_the_current_record(
    monkeypatch, query
):
    """Every spelling of an unversioned ID asks esummary for the numeric UID.

    The legacy tool pasted the caller's text straight into ``id=``: a VCV
    accession therefore never matched a record keyed by UID and came back as
    "No ClinVar record found" for a variant that exists.
    """
    tool, api = _details_tool(monkeypatch, latest=_record("3"))
    result = tool.run({"variant_id": query})
    assert result["status"] == "success"
    assert api.esummary_calls == [
        ("/esummary.fcgi", {"db": "clinvar", "id": _UID, "retmode": "json"})
    ]
    data = result["data"]
    assert data["requested_accession"] == _ACCESSION
    assert data["returned_accession"] == "VCV000014206.3"
    assert data["current_accession"] == "VCV000014206.3"
    assert data["record_status"] == "current"
    assert "version_warning" not in data
    # The record is the current one and nothing was pinned.
    assert "version_pinned" not in data and "snapshot_note" not in data
    assert data["clinical_significance"] == "protective"
    assert data["genes"] == ["CCL2"]


def test_current_lookup_keeps_the_legacy_shape_and_adds_the_version_fields(
    monkeypatch,
):
    """Existing keys keep their values; the version fields are added beside them."""
    tool, _api = _details_tool(monkeypatch, latest=_record("3"))
    result = tool.run({"variant_id": _UID})
    assert result["status"] == "success"
    assert set(result["data"]) == _LEGACY_DETAIL_KEYS | _VERSION_KEYS
    assert set(result) == {
        "status",
        "data",
        "url",
        "content_type",
        "rate_limit_info",
        "variant_id",
    }
    # Unchanged legacy values, read off the same esummary record as before.
    assert result["variant_id"] == _UID
    assert result["data"]["accession"] == _ACCESSION
    assert result["data"]["location"] == "17q12"
    assert result["data"]["chromosome"] == "17"
    assert result["data"]["condition_xrefs"] == [
        {"db_source": "MedGen", "db_id": "C1836230"},
        {"db_source": "MONDO", "db_id": "MONDO:0004951"},
    ]


def test_submissions_are_fetched_at_the_version_the_summary_reported(monkeypatch):
    """Citations belong to the same snapshot as the classification.

    The record is version 3 at esummary time; asking for the unversioned
    archive afterwards could pick up a newer version whose submissions differ.
    """
    tool, api = _details_tool(monkeypatch, latest=_record("3"))
    tool.run({"variant_id": _UID})
    assert api.efetch_ids == ["VCV000014206.3"]


@pytest.mark.parametrize(
    ("overrides", "expected_returned", "expected_current"),
    [
        ({"accession_version": ""}, _ACCESSION, None),
        ({"accession_version": None}, _ACCESSION, None),
        ({"record_status": "replaced"}, _ACCESSION + ".3", None),
        ({"record_status": " Replaced "}, _ACCESSION + ".3", None),
        ({"record_status": 1}, _ACCESSION + ".3", None),
        # A missing status is NCBI's spelling of "current" and still verifies.
        ({"record_status": None}, _ACCESSION + ".3", _ACCESSION + ".3"),
        ({"record_status": "CURRENT"}, _ACCESSION + ".3", _ACCESSION + ".3"),
    ],
)
def test_status_is_unknown_whenever_the_current_version_is_not_verified(
    monkeypatch, overrides, expected_returned, expected_current
):
    """No verified current version means ``unknown``, never a guess.

    What the record SAYS it is (``returned_accession``) and whether that is
    current (``current_accession``, ``record_status``) are two facts, and the
    first can be known while the second is not.
    """
    tool, api = _details_tool(monkeypatch, latest=_record("3", **overrides))
    result = tool.run({"variant_id": _UID})
    assert result["status"] == "success"
    data = result["data"]
    assert data["returned_accession"] == expected_returned
    assert data["current_accession"] == expected_current
    assert data["record_status"] == ("current" if expected_current else "unknown")
    assert ("version_warning" in data) == (expected_current is None)
    # An unverified version cannot pin the submissions; the latest archive is
    # what the tool always fetched, so that is what it still falls back to.
    assert api.efetch_ids == [expected_current or _ACCESSION]


@pytest.mark.parametrize(
    "overrides",
    [
        {"accession": "VCV000000123"},
        {"accession_version": "VCV000000123.3"},
        {"accession": ["VCV000014206"]},
    ],
)
def test_a_record_for_another_accession_is_an_error(monkeypatch, overrides):
    """The record served for an ID must be the series that was asked for."""
    tool, api = _details_tool(monkeypatch, latest=_record("3", **overrides))
    result = tool.run({"variant_id": _UID})
    assert result["status"] == "error"
    assert "accession mismatch" in result["error"]
    assert api.efetch_ids == []


# --------------------------------------------------------------------------- #
# Evaluation dates
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026/03/11 00:00", "2026-03-11"),
        ("2003/11/07 00:00", "2003-11-07"),
        ("2024-01-02", "2024-01-02"),
        # NCBI's internal null date, not a day in the year 1.
        ("1/01/01 00:00", None),
        ("", None),
        (None, None),
        (5, None),
        (True, None),
        # Never turned into a date it is not.
        ("not a date", "not a date"),
        ("2003/13/45 00:00", "2003/13/45 00:00"),
    ],
)
def test_evaluation_date_is_iso_or_null(raw, expected):
    """esummary's ``YYYY/MM/DD HH:MM`` is re-formatted and its null placeholder
    dropped; anything unreadable passes through rather than being invented."""
    assert _evaluation_date(raw) == expected


def test_details_report_when_the_classification_was_last_evaluated(monkeypatch):
    """The evaluation date travels with the classification it dates."""
    tool, _api = _details_tool(monkeypatch, latest=_record("3"))
    data = tool.run({"variant_id": _UID})["data"]
    assert data["last_evaluated"] == "2003-11-07"
    tool, _api = _details_tool(
        monkeypatch,
        latest=_record(
            3,
            germline_classification={
                "description": "",
                "review_status": "",
                "last_evaluated": "1/01/01 00:00",
            },
        ),
    )
    assert tool.run({"variant_id": _UID})["data"]["last_evaluated"] is None


# --------------------------------------------------------------------------- #
# Version-pinned lookup
# --------------------------------------------------------------------------- #
def test_pinned_snapshot_is_historical_and_keeps_its_own_fields(monkeypatch):
    """A pinned record is the snapshot asked for, compared against current.

    Every clinical field comes from the version-1 XML. The current record
    (version 3, a different classification, title, gene and date) is read
    only to learn which version is current, and none of its content may
    appear in the response.
    """
    tool, api = _details_tool(
        monkeypatch,
        latest=_record(
            "3",
            title="Current name",
            genes=[{"symbol": "CURRENTGENE"}],
            germline_classification={
                "description": "Pathogenic",
                "review_status": "reviewed by expert panel",
                "last_evaluated": "2026/03/11 00:00",
            },
        ),
        xml_by_id={_ACCESSION + ".1": _vcv_xml(version="1", pmid="1000")},
    )
    result = tool.run({"variant_id": _ACCESSION + ".1"})
    assert result["status"] == "success"
    assert api.efetch_ids == [_ACCESSION + ".1"]
    assert len(api.esummary_calls) == 1
    data = result["data"]
    assert (
        data["requested_accession"] == data["returned_accession"] == (_ACCESSION + ".1")
    )
    assert data["current_accession"] == _ACCESSION + ".3"
    assert data["record_status"] == "historical"
    assert _ACCESSION + ".3" in data["version_warning"]
    assert data["clinical_significance"] == "Likely pathogenic"
    assert data["review_status"] == "criteria provided, single submitter"
    assert data["last_evaluated"] == "2024-01-02"
    assert data["conditions"] == ["Hereditary breast ovarian cancer syndrome"]
    assert data["version_pinned"] is True
    assert "not read from the snapshot" in data["snapshot_note"]
    # Citations come from the snapshot's own submissions.
    assert data["citations"] == [
        {
            "pmid": "1000",
            "title": "Title 1000",
            "source_path": "Classification/Citation",
            "scv_accession": "SCV000000001.1",
            "submitter": "Example Lab",
        }
    ]
    assert data["citations_complete"] is True
    assert data["raw_data"]["snapshot"]["version_verified"] is True
    # Nothing of the current record leaked into the historical one.
    serialized = json.dumps(data)
    assert "CURRENTGENE" not in serialized
    assert "Current name" not in serialized
    assert "Pathogenic" not in serialized
    assert "2026-03-11" not in serialized


def test_pinned_view_says_which_fields_it_leaves_blank(monkeypatch):
    """Genes, location and condition identifiers are not read from the pinned
    XML. They are blank and said to be, not copied from the current record."""
    tool, _api = _details_tool(
        monkeypatch, latest=_record("3"), xml_by_id={_ACCESSION + ".1": _vcv_xml()}
    )
    data = tool.run({"variant_id": _ACCESSION + ".1"})["data"]
    for key in ("genes", "obj_type", "chromosome", "location"):
        assert data[key] in ([], "")
    assert data["condition_xrefs"] == []
    for key in ("genes", "obj_type", "chromosome", "location", "condition_xrefs"):
        assert key in data["snapshot_note"]
    # The keys are still there, so a consumer written against the full shape
    # keeps working.
    assert _LEGACY_DETAIL_KEYS | _VERSION_KEYS <= set(data)


def test_pinned_snapshot_that_is_the_current_version_is_current(monkeypatch):
    """Pinning the version NCBI calls current is still a pinned lookup."""
    tool, api = _details_tool(
        monkeypatch, latest=_record("3"), xml_by_id={_ACCESSION + ".3": _vcv_xml("3")}
    )
    data = tool.run({"variant_id": _ACCESSION + ".3"})["data"]
    assert data["record_status"] == "current"
    assert data["current_accession"] == _ACCESSION + ".3"
    assert "version_warning" not in data
    assert data["version_pinned"] is True


def test_pinned_snapshot_with_no_germline_classification_stays_blank(monkeypatch):
    """A snapshot without a classification is reported without one.

    The current record says Pathogenic; the version-1 archive has no
    germline classification at all, and that is what a reader of the pinned
    record must see.
    """
    tool, _api = _details_tool(
        monkeypatch,
        latest=_record("3"),
        xml_by_id={_ACCESSION + ".1": _vcv_xml(version="1", classified=False)},
    )
    data = tool.run({"variant_id": _ACCESSION + ".1"})["data"]
    assert data["clinical_significance"] == ""
    assert data["review_status"] == ""
    assert data["last_evaluated"] is None
    assert data["conditions"] == []
    assert data["record_status"] == "historical"


def test_no_fallback_when_ncbi_serves_another_version(monkeypatch):
    """A version NCBI cannot serve comes back as the latest one.

    Observed live: ``id=VCV000013961.999`` answered HTTP 200 with
    ``Version="143"``. The response is an error, the current record is not
    looked up, and nothing is returned under the requested version's name.
    """
    tool, api = _details_tool(
        monkeypatch, latest=_record("3"), served=_vcv_xml(version="3")
    )
    result = tool.run({"variant_id": _ACCESSION + ".1"})
    assert result["status"] == "error"
    assert "version mismatch" in result["error"]
    assert "no fallback" in result["error"].lower()
    assert api.efetch_ids == [_ACCESSION + ".1"]
    assert api.esummary_calls == []


def test_no_fallback_when_ncbi_serves_another_accession(monkeypatch):
    """An archive for a different variation is never reported as this one."""
    tool, api = _details_tool(
        monkeypatch,
        latest=_record("3"),
        served=_vcv_xml(version="1", accession="VCV000000999"),
    )
    result = tool.run({"variant_id": _ACCESSION + ".1"})
    assert result["status"] == "error"
    assert "accession mismatch" in result["error"]
    assert api.esummary_calls == []


def test_unverified_pinned_snapshot_is_an_error(monkeypatch):
    """The details tool re-checks the parse instead of trusting it."""
    tool, _api = _details_tool(monkeypatch, latest=_record("3"))
    submitted = {
        "status": "success",
        "data": {
            "vcv_accession_versioned": _ACCESSION + ".1",
            "snapshot": {"version_verified": False},
        },
    }
    monkeypatch.setattr(tool, "_submitted_record", Mock(return_value=submitted))
    result = tool.run({"variant_id": _ACCESSION + ".1"})
    assert result["status"] == "error"
    assert _ACCESSION + ".1" in result["error"]
    assert "data" not in result


def test_current_check_failure_leaves_a_pinned_snapshot_unknown(monkeypatch):
    """If the current version cannot be read, the snapshot is still served and
    its status is ``unknown`` -- not ``current``, and not an error."""
    tool, api = _details_tool(
        monkeypatch, latest=None, xml_by_id={_ACCESSION + ".1": _vcv_xml()}
    )
    result = tool.run({"variant_id": _ACCESSION + ".1"})
    assert result["status"] == "success"
    assert len(api.esummary_calls) == 1
    data = result["data"]
    assert data["current_accession"] is None
    assert data["record_status"] == "unknown"
    assert "could not be verified" in data["version_warning"]
    assert data["clinical_significance"] == "Likely pathogenic"
    assert data["last_evaluated"] == "2024-01-02"


def test_current_version_below_the_requested_one_is_unknown(monkeypatch):
    """Versions only increase; a contradiction is reported as unknown rather
    than resolved in favour of either record."""
    tool, _api = _details_tool(
        monkeypatch, latest=_record("3"), xml_by_id={_ACCESSION + ".5": _vcv_xml("5")}
    )
    data = tool.run({"variant_id": _ACCESSION + ".5"})["data"]
    assert data["record_status"] == "unknown"
    assert data["current_accession"] is None
    assert data["returned_accession"] == _ACCESSION + ".5"


# --------------------------------------------------------------------------- #
# Identifiers
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "variant_id",
    [
        "rs14206",
        "VCV000014206.0",
        "VCV000014206.01",
        "VCV000000000",
        "VCV000000000.1",
        "0",
        0,
        "14206.1",
        "VCV000014206.1.2",
        "VCV1234567890",
        "N/A",
        " ",
        True,
        1.5,
        None,
        [],
    ],
)
def test_unusable_identifiers_never_query_ncbi(monkeypatch, variant_id):
    """Anything that is not a Variation ID or a VCV accession is rejected
    before any request, instead of becoming a query that cannot match."""
    tool, api = _details_tool(monkeypatch, latest=_record("3"))
    result = tool.run({"variant_id": variant_id})
    assert result["status"] == "error"
    assert "variant_id" in result["error"]
    assert api.esummary_calls == [] and api.efetch_ids == []


def test_an_rsid_error_points_at_the_working_alternative(monkeypatch):
    """The one rejection a caller is most likely to hit says what to do."""
    tool, _api = _details_tool(monkeypatch, latest=_record("3"))
    result = tool.run({"variant_id": "rs121912528"})
    assert result["status"] == "error"
    assert "dbSNP rsID" in result["error"]
    assert "ClinVar_search_variants" in result["error"]


# --------------------------------------------------------------------------- #
# Compact search projection
# --------------------------------------------------------------------------- #
def _search_record(index, conditions=None, xrefs=4):
    """A search result row: mostly one condition with a few identifiers."""
    conditions = conditions if conditions is not None else 1 + (index % 4 == 0)
    record = _record(
        "2",
        uid=str(index),
        title=f"NM_000000.1(GENE{index}):c.{index}A>G",
        genes=[{"symbol": f"GENE{index}"}],
        germline_classification={
            "description": "Uncertain significance",
            "review_status": "criteria provided, single submitter",
            "trait_set": [
                {
                    "trait_name": f"Condition {index}-{n}",
                    "trait_xrefs": [
                        {"db_source": db, "db_id": f"{db}:{index}-{n}"}
                        for db in ["MedGen", "MONDO", "OMIM", "Orphanet", "SNOMED CT"][
                            :xrefs
                        ]
                    ],
                }
                for n in range(conditions)
            ],
        },
    )
    return record


class _SearchApi:
    """Offline db=clinvar search: one ordered id list, paged by retstart.

    ``missing`` lists ids the search returns that have no summary record;
    ``total`` overrides the count esearch reports, for a page taken from the
    middle of a larger result set.
    """

    def __init__(self, records, missing=(), total=None):
        self.records = records
        self.missing = list(missing)
        self.total = total
        self.calls = []

    def __call__(self, endpoint, params):
        self.calls.append((endpoint, dict(params)))
        ids = [r["uid"] for r in self.records] + self.missing
        if endpoint == "/esearch.fcgi":
            start = int(params.get("retstart", 0))
            limit = int(params.get("retmax", 20))
            return {
                "status": "success",
                "data": {
                    "esearchresult": {
                        "count": str(
                            self.total if self.total is not None else len(ids)
                        ),
                        "idlist": ids[start : start + limit],
                        "querytranslation": "GENE0[gene]",
                    }
                },
            }
        by_uid = {r["uid"]: r for r in self.records}
        return {
            "status": "success",
            "data": {
                "result": {u: by_uid[u] for u in params["id"].split(",") if u in by_uid}
            },
        }


_LEGACY_ROW_KEYS = {
    "variant_id",
    "title",
    "genes",
    "clinical_significance",
    "review_status",
    "conditions",
    "condition_xrefs",
}
_LEGACY_PAGE_KEYS = {
    "total_count",
    "variant_ids",
    "variants",
    "details_complete",
    "missing_variant_ids",
    "query_translation",
    "search_params",
    "returned",
    "offset",
    "has_more",
    "truncated",
    "next_offset",
}


def _search_tool(monkeypatch, records, missing=(), total=None):
    api = _SearchApi(records, missing=missing, total=total)
    tool = ClinVarSearchVariants({"name": "ClinVar_search_variants"})
    monkeypatch.setattr(tool, "_make_request", api)
    return tool, api


def test_full_response_is_the_unchanged_legacy_shape(monkeypatch):
    """Omitting response_mode, and passing 'full', give the same response as
    before: the same keys, the same rows, byte for byte."""
    tool, _api = _search_tool(monkeypatch, [_search_record(i) for i in range(5)])
    args = {"gene": "GENE0", "limit": 3}
    plain = tool.run(dict(args))
    full = tool.run({**args, "response_mode": "full"})
    assert json.dumps(plain, sort_keys=True) == json.dumps(full, sort_keys=True)
    assert set(plain["data"]) == _LEGACY_PAGE_KEYS
    assert all(set(row) == _LEGACY_ROW_KEYS for row in plain["data"]["variants"])
    for key in ("response_mode", "omitted_fields", "projection_note"):
        assert key not in plain["data"]


def test_compact_projection_keeps_paging_and_the_significance_filter(monkeypatch):
    """Compact changes what each row carries, not which records are returned."""
    # The 11th row of a 100-result set, taken from offset 10.
    tool, api = _search_tool(
        monkeypatch,
        [_search_record(i, conditions=7) for i in range(11)],
        total=100,
    )
    args = {"gene": "GENE0", "offset": 10, "limit": 1, "clinical_significance": "VUS"}
    full = tool.run(dict(args))["data"]
    call_count = len(api.calls)
    compact = tool.run({**args, "response_mode": "compact"})["data"]
    # The very same two requests go to NCBI.
    assert api.calls[:call_count] == api.calls[call_count:]
    esearch = next(p for e, p in api.calls if e == "/esearch.fcgi")
    assert esearch["retstart"] == 10 and esearch["retmax"] == 1
    assert "clinsig_vus[prop]" in esearch["term"]
    for key in _LEGACY_PAGE_KEYS - {"variants"}:
        assert compact[key] == full[key], key
    assert compact["offset"] == 10 and compact["next_offset"] == 11
    assert compact["response_mode"] == "compact"
    assert compact["omitted_fields"] == ["condition_xrefs"]
    assert "condition cross-references" in compact["projection_note"]
    row, full_row = compact["variants"][0], full["variants"][0]
    assert "condition_xrefs" not in row and full_row["condition_xrefs"]
    assert row["condition_count"] == 7
    assert row["conditions"] == full_row["conditions"][:3]
    for key in _LEGACY_ROW_KEYS - {"conditions", "condition_xrefs"}:
        assert row[key] == full_row[key], key
    assert set(row) == _LEGACY_ROW_KEYS - {"condition_xrefs"} | {"condition_count"}


def test_paging_through_a_compact_search_covers_the_same_records(monkeypatch):
    """Every page of a compact walk returns the ids, offsets and has_more of
    the full walk, so a compact search is complete in the same way."""
    tool, api = _search_tool(monkeypatch, [_search_record(i) for i in range(25)])
    walks = {}
    for mode in ("full", "compact"):
        ids, offsets, has_more, next_offsets, projected = [], [], [], [], []
        offset = 0
        while True:
            data = tool.run(
                {"gene": "GENE0", "limit": 10, "offset": offset, "response_mode": mode}
            )["data"]
            assert data["details_complete"] is True
            # The two walks are only worth comparing if the compact pages
            # really are compact projections.
            projected.append(
                data.get("response_mode") == "compact"
                and all("condition_xrefs" not in row for row in data["variants"])
            )
            ids += data["variant_ids"]
            offsets.append(data["offset"])
            has_more.append(data["has_more"])
            next_offsets.append(data["next_offset"])
            if not data["has_more"]:
                break
            offset = data["next_offset"]
        walks[mode] = (ids, offsets, has_more, next_offsets, projected)
    # Same records on the same pages, and only the compact pages are projected.
    assert walks["full"][:4] == walks["compact"][:4]
    assert not any(walks["full"][4]) and all(walks["compact"][4])
    ids, offsets, has_more, next_offsets = walks["compact"][:4]
    assert ids == [str(i) for i in range(25)]
    assert offsets == [0, 10, 20] and has_more == [True, True, False]
    assert next_offsets == [10, 20, None]
    retstarts = [p["retstart"] for e, p in api.calls if e == "/esearch.fcgi"]
    assert retstarts == [0, 10, 20, 0, 10, 20]


def test_incomplete_details_are_disclosed_the_same_way_in_compact(monkeypatch):
    """A returned id without a parseable record is just as missing in compact
    mode, and is disclosed in the same words."""
    tool, _api = _search_tool(monkeypatch, [_search_record(0)], missing=["1"])
    full = tool.run({"gene": "GENE0"})["data"]
    compact = tool.run({"gene": "GENE0", "response_mode": "compact"})["data"]
    # Stated so the comparison below is between a full page and a genuinely
    # compact one, not two identical full pages.
    assert "response_mode" not in full
    assert compact["response_mode"] == "compact"
    assert "condition_xrefs" in full["variants"][0]
    assert "condition_xrefs" not in compact["variants"][0]
    assert full["variant_ids"] == compact["variant_ids"] == ["0", "1"]
    assert full["missing_variant_ids"] == compact["missing_variant_ids"] == ["1"]
    assert full["details_complete"] is compact["details_complete"] is False
    assert [r["variant_id"] for r in compact["variants"]] == ["0"]
    assert full["warnings"] == compact["warnings"]


def test_compact_response_is_measurably_smaller_than_the_full_one(monkeypatch):
    """The projection has to earn its name on a realistic page.

    The rows mirror the shape measured live on 2026-12-16 (a BRCA1 page of
    100 rows: 44,005 B full against 29,872 B compact, the condition
    cross-references being the largest field), so the saving expected here is
    about a third of the payload.
    """
    tool, _api = _search_tool(monkeypatch, [_search_record(i) for i in range(100)])
    full = tool.run({"gene": "GENE0", "limit": 100})["data"]
    compact = tool.run({"gene": "GENE0", "limit": 100, "response_mode": "compact"})[
        "data"
    ]
    full_bytes = len(json.dumps(full))
    compact_bytes = len(json.dumps(compact))
    assert compact_bytes < full_bytes
    assert compact_bytes <= 0.75 * full_bytes, (full_bytes, compact_bytes)
    # The saving is the dropped field; the rest of the envelope is untouched.
    untouched = {"response_mode", "omitted_fields", "projection_note", "variants"}
    assert {k: v for k, v in full.items() if k not in untouched} == {
        k: v for k, v in compact.items() if k not in untouched
    }


def test_single_row_compact_is_never_larger(monkeypatch):
    """For one exact match the envelope dominates and the saving is small, but
    the compact row is still the smaller of the two."""
    tool, _api = _search_tool(monkeypatch, [_search_record(0)])
    args = {"gene": "GENE0", "variant_name": "c.0A>G"}
    full = tool.run(dict(args))["data"]
    compact = tool.run({**args, "response_mode": "compact"})["data"]
    assert len(json.dumps(compact["variants"])) < len(json.dumps(full["variants"]))
    assert len(json.dumps(compact)) <= len(json.dumps(full))


@pytest.mark.parametrize("response_mode", ["wrong", "FULL", "", "summmary", 1])
def test_an_unknown_projection_fails_before_any_search(monkeypatch, response_mode):
    """A mistyped response_mode is refused, not silently run as full."""
    tool, _api = _search_tool(monkeypatch, [_search_record(0)])
    request = Mock()
    monkeypatch.setattr(tool, "_make_request", request)
    result = tool.run({"gene": "GENE0", "response_mode": response_mode})
    assert result["status"] == "error"
    assert "response_mode" in result["error"]
    request.assert_not_called()


# --------------------------------------------------------------------------- #
# Catalog, SDK wrapper and build metadata
# --------------------------------------------------------------------------- #
def _catalog(name):
    tools = json.loads(_SEARCH_CATALOG.read_text(encoding="utf-8"))
    return next(t for t in tools if t["name"] == name)


def test_catalog_declares_the_compact_projection_and_the_version_fields():
    """What the tool returns is what its schema says it returns."""
    search = _catalog("ClinVar_search_variants")
    projection = search["parameter"]["properties"]["response_mode"]
    assert projection["enum"] == ["full", "compact"]
    assert list(search["parameter"]["properties"])[-1] == "response_mode"
    schema = search["return_schema"]["properties"]
    for field in ("response_mode", "omitted_fields", "projection_note"):
        assert field in schema
    assert "condition_count" in schema["variants"]["items"]["properties"]

    details = _catalog("ClinVar_get_variant_details")
    data = details["return_schema"]["properties"]["data"]
    for field in _VERSION_KEYS | {"version_pinned", "snapshot_note", "version_warning"}:
        assert field in data["properties"], field
    assert data["properties"]["record_status"]["enum"] == [
        "current",
        "historical",
        "unknown",
    ]


def test_sdk_wrapper_takes_response_mode_after_the_positional_parameters():
    """The new parameter is appended, so existing positional calls keep
    their meaning, and it is left out of the payload unless asked for."""
    parameters = list(inspect.signature(ClinVar_search_variants).parameters)
    assert parameters[:11] == [
        "gene",
        "condition",
        "variant_id",
        "variant_name",
        "max_results",
        "limit",
        "offset",
        "clinical_significance",
        "gene_symbol",
        "significance",
        "query",
    ]
    assert parameters[11:13] == ["response_mode", "stream_callback"]
    captured = []

    def run_one_function(payload, **_kwargs):
        captured.append(payload["arguments"])
        return {"status": "success", "data": {}}

    with patch(
        "tooluniverse.tools.ClinVar_search_variants.get_shared_client",
        return_value=SimpleNamespace(run_one_function=run_one_function),
    ):
        ClinVar_search_variants("BRCA1")
        ClinVar_search_variants("BRCA1", response_mode="compact")
    assert "response_mode" not in captured[0]
    assert captured[1]["response_mode"] == "compact"


@pytest.mark.parametrize(
    "name", ["ClinVar_search_variants", "ClinVar_get_variant_details"]
)
def test_wrapper_is_what_the_build_generates_from_the_catalog(tmp_path, name):
    """The committed wrapper is exactly the active build's output."""
    from tooluniverse.generate_tools import (
        generate_tool_file,
        validate_generated_code,
    )

    config = _catalog(name)
    generated = generate_tool_file(name, config, tmp_path)
    ok, issues = validate_generated_code(name, config, generated)
    assert ok, issues
    committed = _REPO / "src/tooluniverse/tools" / f"{name}.py"
    assert ast.dump(
        ast.parse(committed.read_text(encoding="utf-8")), include_attributes=False
    ) == ast.dump(
        ast.parse(generated.read_text(encoding="utf-8")), include_attributes=False
    )


@pytest.mark.parametrize(
    "name", ["ClinVar_search_variants", "ClinVar_get_variant_details"]
)
def test_build_metadata_hash_matches_the_catalog_entry(name):
    """Otherwise ``tu build`` reports the tool as changed and rewrites it."""
    from tooluniverse import ToolUniverse
    from tooluniverse.build_optimizer import calculate_tool_hash

    metadata = json.loads(
        (_REPO / "src/tooluniverse/tools/.tool_metadata.json").read_text(
            encoding="utf-8"
        )
    )
    tu = ToolUniverse()
    tu.load_tools(tool_config_files={"clinvar": str(_SEARCH_CATALOG)}, quiet=True)
    assert metadata[name] == calculate_tool_hash(tu.all_tool_dict[name])
