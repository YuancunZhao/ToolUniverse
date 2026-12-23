"""`reported_literature`: the per-paper registry beside the 28 evidence records.

Everything here runs the real `ClinicalCalculatorTool` calculators offline
against synthetic requests. The registry is a statement about the evidence,
not an input to the score, so the tests fall into three groups:

* what is guaranteed regardless of scoring -- the list is always returned,
  full and summary, computed and needs_review, and nothing in the verdict
  moves when a registry is supplied;
* what a paper must do to be counted -- an explicit `criteria` +
  `evidence_ids` link to a met record, never a criterion merely being met;
* what stays honest when metadata is missing -- a legacy request gets the
  identifiers its evidence cites and nothing invented, duplicates keep their
  linkage, and no patient count is ever summed.

Structural faults are the input contract and are refused as errors; a link
the current evidence does not support is resolved and disclosed instead, which
is what keeps `ACMG_recalculate_classification` valid across an edit.
"""

import copy
import hashlib
import json
from pathlib import Path

import pytest
from helpers.acmg_sources import bind_test_request
from helpers.acmg_sources import isolated_receipts as isolated_receipts

from tooluniverse import cspec_runtime
from tooluniverse.clinical_calculators_tool import ClinicalCalculatorTool

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("isolated_receipts")]

PATHOGENIC = [
    "PVS1", "PS1", "PS2", "PS3", "PS4", "PM1", "PM2", "PM3", "PM4", "PM5",
    "PM6", "PP1", "PP2", "PP3", "PP4", "PP5",
]
BENIGN = [
    "BA1", "BS1", "BS2", "BS3", "BS4", "BP1", "BP2", "BP3", "BP4", "BP5",
    "BP6", "BP7",
]
CRITERIA = PATHOGENIC + BENIGN
assert len(CRITERIA) == 28

# The closed record, in output order, and the keys the calculator derives.
RECORD_KEYS = [
    "citation", "pmid", "doi", "patient_count", "phenotype", "outcome",
    "locator", "verification", "case_group", "duplicate_of", "criteria",
    "evidence_ids", "scoring_reason",
]
DERIVED_KEYS = {"scored", "scored_criteria", "cited_by"}
LITERATURE_KEYS = {"reported_literature", "reported_literature_status"}
CALCULATOR_KEYS = ("variant_context", "rule_context", "evidence", "blocking_issues")

CATALOG = (
    Path(__file__).resolve().parents[2]
    / "src/tooluniverse/data/clinical_calculators_tools.json"
)
ENTRIES = {
    entry["name"]: entry
    for entry in json.loads(CATALOG.read_text(encoding="utf-8"))
}
VERDICT_KEYS = (
    "classification_status",
    "classification",
    "total_score",
    "pathogenic_points",
    "benign_points",
    "ba1_standalone",
    "point_contributions",
    "uncounted_records",
    "review_reasons",
    "warnings",
)


def _tool(name):
    return ClinicalCalculatorTool({"name": name, "fields": {"calculator": name}})


def _catalog_tool(name):
    """The tool as the engine builds it, with the catalogue's own config."""
    return ClinicalCalculatorTool(copy.deepcopy(ENTRIES[name]))


def ev(criterion, status="not_assessed", **kw):
    rec = {
        "criterion": criterion,
        "status": status,
        "strength": None,
        "rationale": "",
        "source_refs": [],
        "rule_refs": [],
        "evidence_ids": [],
    }
    rec.update(kw)
    return rec


def met(criterion, strength, *, refs=("PMID:1",), ids=None):
    return ev(
        criterion,
        "met",
        strength=strength,
        rationale=f"{criterion} is met at {strength} strength",
        source_refs=list(refs),
        rule_refs=["SVI-rule"],
        evidence_ids=list(ids or [f"fact-{criterion}"]),
    )


def request(*records, response_mode="full", blocking_issues=None, registry=None):
    """A synthetic generic-path request, one record per criterion."""
    by_criterion = {record["criterion"]: record for record in records}
    payload = {
        "variant_context": {
            "variant": "NM_999999.1:c.1000C>T",
            "gene": "TESTGENE",
            "disease": "MONDO:0000001",
            "inheritance_mode": "Autosomal dominant inheritance",
        },
        "rule_context": {
            "cspec_lookup_status": "no_released_spec",
            "combination_method": "tavtigian2020",
            "specification": None,
            "applicable_rules_complete": True,
            "response_mode": response_mode,
        },
        "evidence": [by_criterion.get(code, ev(code)) for code in CRITERIA],
        "blocking_issues": list(blocking_issues or []),
    }
    if registry is not None:
        payload["reported_literature"] = copy.deepcopy(registry)
    # Gives met records their structured facts and a resolution snapshot.
    return bind_test_request(payload)


def calculate(payload):
    return _tool("acmg_classification").run(payload)


def paper(pmid="1", reason="not_counted_background", **kw):
    """One minimal valid registry record."""
    record = {
        "citation": kw.pop("citation", f"Synthetic paper {pmid}"),
        "pmid": pmid,
        "verification": "full_text",
        "scoring_reason": reason,
    }
    record.update(kw)
    return record


def scored(pmid="1", criteria=("PS4",), ids=("fact-PS4",), **kw):
    return paper(
        pmid,
        "scored_evidence_link",
        criteria=list(criteria),
        evidence_ids=list(ids),
        **kw,
    )


def base_registry():
    return [
        scored("1"),
        paper("9", "not_counted_duplicate", duplicate_of="1"),
        paper(None, "not_counted_background", doi="10.1000/c"),
    ]


def by_identifier(registry, pmid=None, doi=None):
    """The one output record for a paper, found the way the calculator matches."""
    matches = [
        record
        for record in registry
        if (pmid is not None and record["pmid"] == pmid)
        or (doi is not None and (record["doi"] or "").lower() == doi.lower())
    ]
    assert len(matches) == 1, matches
    return matches[0]


def derived(citation, pmid, doi, cited_by):
    """The identifier-only record a legacy citation becomes, key for key."""
    return {
        "citation": citation,
        "pmid": pmid,
        "doi": doi,
        "patient_count": None,
        "phenotype": None,
        "outcome": None,
        "locator": None,
        "verification": "unverified",
        "case_group": None,
        "duplicate_of": None,
        "criteria": [],
        "evidence_ids": [],
        "scoring_reason": "undetermined",
        "scored": None,
        "scored_criteria": [],
        "cited_by": cited_by,
    }


def numbers_in(value, path=""):
    """Every (path, number) in a JSON structure."""
    if isinstance(value, dict):
        return [n for key, item in value.items() for n in numbers_in(item, f"{path}.{key}")]
    if isinstance(value, list):
        return [n for index, item in enumerate(value) for n in numbers_in(item, f"{path}[{index}]")]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return [(path, value)]
    return []


# --------------------------------------------------------------------------- #
# Guaranteed regardless of scoring
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("response_mode", ["full", "summary"])
@pytest.mark.parametrize(
    "records, blocking_issues, expected_status",
    [
        ([met("PS4", "Strong"), met("PM2", "Supporting")], [], "computed"),
        ([met("BA1", "StandAlone")], [], "computed"),
        ([met("PS4", "Strong")], ["phenotype specificity unresolved"], "needs_review"),
        (
            [
                met("PS4", "Strong", ids=["shared"]),
                met("PP4", "Moderate", refs=("PMID:2",), ids=["shared"]),
            ],
            [],
            "needs_review",
        ),
        ([], [], "needs_review"),
    ],
    ids=["computed", "ba1-standalone", "blocking-issue", "duplicate-facts", "nothing-met"],
)
def test_registry_is_always_returned_and_never_moves_the_verdict(
    response_mode, records, blocking_issues, expected_status
):
    """Full and summary, computed and needs_review: the list is there, the verdict is not."""
    legacy = calculate(
        request(*records, response_mode=response_mode, blocking_issues=blocking_issues)
    )
    supplied = calculate(
        request(
            *records,
            response_mode=response_mode,
            blocking_issues=blocking_issues,
            registry=base_registry(),
        )
    )

    assert legacy["status"] == supplied["status"] == "success"
    assert supplied["data"]["classification_status"] == expected_status
    assert supplied["data"]["reported_literature_status"] == "provided"
    assert isinstance(supplied["data"]["reported_literature"], list)
    assert legacy["data"]["reported_literature_status"] == "derived_from_evidence"
    assert isinstance(legacy["data"]["reported_literature"], list)
    stripped = {
        key: value for key, value in supplied["data"].items() if key not in LITERATURE_KEYS
    }
    assert stripped == {
        key: value for key, value in legacy["data"].items() if key not in LITERATURE_KEYS
    }
    assert verdict(legacy["data"]) == verdict(supplied["data"])


def verdict(data):
    return {key: data[key] for key in VERDICT_KEYS if key in data}


def test_supplied_empty_registry_is_provided_not_legacy():
    """An empty array is the caller's statement, not a missing one."""
    result = calculate(request(met("PS4", "Strong"), registry=[]))

    assert result["data"]["reported_literature_status"] == "provided"
    # The evidence still cites PMID:1, and nothing cited is hidden.
    assert [r["citation"] for r in result["data"]["reported_literature"]] == ["PMID:1"]
    assert result["data"]["reported_literature"][0]["scoring_reason"] == "undetermined"


@pytest.mark.parametrize("response_mode", ["full", "summary"])
def test_registry_rides_along_on_the_cspec_execution_path(monkeypatch, response_mode):
    """The CSpec path returns the rule engine's own result; the registry rides beside it."""
    from tooluniverse import clinical_calculators_tool as clinical

    executed = {
        "classification_status": "needs_review",
        "classification": None,
        "review_reasons": [{"reason": "synthetic_rule_outcome"}],
        "method": {"name": "cspec_combination_v1"},
    }
    receipt = {
        "response": {"resolution_status": "resolved", "spec_id": "GN003", "version": "3.2"}
    }
    monkeypatch.setattr(
        clinical, "_load_acmg_resolution_snapshot", lambda resolution_id, r: (receipt, None)
    )
    monkeypatch.setattr(clinical, "scene_binding_diagnostic", lambda snapshot, context: None)
    monkeypatch.setattr(clinical, "execute_resolution_snapshot", lambda *items: dict(executed))
    payload = request(met("PS4", "Strong"), response_mode=response_mode, registry=[scored("1")])
    payload["rule_context"].update(
        cspec_lookup_status="released_spec_found",
        specification={
            "id": "GN003",
            "version": "3.2",
            "source_url": "https://cspec.example/GN003",
            "vcep": "Synthetic public VCEP",
        },
        combination_method="cspec_combination_v1",
        resolution_id="cspec_synthetic",
    )

    result = calculate(payload)

    assert result["status"] == "success", result
    data = result["data"]
    assert {key: data[key] for key in executed} == executed
    assert data["reported_literature_status"] == "provided"
    assert by_identifier(data["reported_literature"], pmid="1")["scored"] is True
    if response_mode == "full":
        assert data["evidence"] is payload["evidence"]
    else:
        # The summary stays compact: the registry rides along, the evidence does not.
        assert "evidence" not in data


# --------------------------------------------------------------------------- #
# Counted only through an explicit link
# --------------------------------------------------------------------------- #
def test_paper_is_scored_through_its_evidence_link():
    result = calculate(request(met("PS4", "Strong"), registry=[scored("1", patient_count=3)]))
    record = by_identifier(result["data"]["reported_literature"], pmid="1")

    assert record["scored"] is True
    assert record["scored_criteria"] == ["PS4"]
    assert record["scoring_reason"] == "scored_evidence_link"
    assert "declared_scoring_reason" not in record
    assert record["cited_by"] == [{"criterion": "PS4", "status": "met"}]
    assert record["patient_count"] == 3


def test_a_met_criterion_never_makes_a_citing_paper_counted():
    """PS4 is met on other grounds; two papers name it, neither has a link."""
    registry = [
        paper("1", "not_counted_background", criteria=["PS4"]),
        paper("2", "not_counted_criterion_not_met", criteria=["PS4"]),
    ]
    result = calculate(request(met("PS4", "Strong", refs=("synthetic:other-paper",)), registry=registry))
    output = result["data"]["reported_literature"]

    assert result["data"]["total_score"] == 4
    assert [r["scored"] for r in output] == [False, False]
    # The reviewer said PS4 was not met; it is. Not counted, and the reason
    # the evidence supports replaces the one it does not.
    claim = by_identifier(output, pmid="2")
    assert claim["scoring_reason"] == "not_counted_not_linked"
    assert claim["declared_scoring_reason"] == "not_counted_criterion_not_met"
    assert by_identifier(output, pmid="1")["scoring_reason"] == "not_counted_background"
    assert all(r["cited_by"] == [] for r in output)


def test_link_counts_only_where_the_met_record_lists_the_evidence_id():
    result = calculate(request(met("PS4", "Strong", ids=["fact-PS4"]), registry=[scored("1", ids=["other-cohort"])]))
    record = by_identifier(result["data"]["reported_literature"], pmid="1")

    assert record["scored"] is False
    assert record["scored_criteria"] == []
    assert record["scoring_reason"] == "not_counted_not_linked"
    assert record["declared_scoring_reason"] == "scored_evidence_link"


def test_link_resolves_per_criterion():
    """Two criteria declared, one met and sharing the id: counted through that one."""
    registry = [scored("1", criteria=("PS4", "PP1"), ids=("fact-PS4",))]
    result = calculate(request(met("PS4", "Strong"), registry=registry))

    assert by_identifier(result["data"]["reported_literature"], pmid="1")["scored_criteria"] == ["PS4"]


def test_legacy_citation_of_a_met_criterion_stays_undetermined():
    """The identifier-only record for a paper cited by met PS4 is never 'scored'."""
    result = calculate(request(met("PS4", "Strong")))
    record = by_identifier(result["data"]["reported_literature"], pmid="1")

    assert record["scored"] is None
    assert record["scoring_reason"] == "undetermined"
    assert record["cited_by"] == [{"criterion": "PS4", "status": "met"}]


# --------------------------------------------------------------------------- #
# Legacy requests: identifiers only, nothing invented
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "status",
    ["met", "not_met", "not_assessed", "needs_review", "deprecated", "not_applicable"],
)
def test_every_cited_identifier_is_surfaced_whatever_the_citing_status(status):
    record = (
        met("PS4", "Supporting", refs=("PMID:11",))
        if status == "met"
        else ev("PS4", status, source_refs=["PMID:11"])
    )
    result = calculate(request(record))

    assert result["data"]["reported_literature_status"] == "derived_from_evidence"
    assert result["data"]["reported_literature"] == [
        derived("PMID:11", "11", None, [{"criterion": "PS4", "status": status}])
    ]


def test_legacy_request_without_cited_identifiers_is_an_empty_derived_list():
    result = calculate(request(met("PS4", "Strong", refs=("synthetic:cohort",))))

    assert result["data"]["reported_literature"] == []
    # Empty is not a claim that no literature exists: the status says so.
    assert result["data"]["reported_literature_status"] == "derived_from_evidence"


@pytest.mark.parametrize(
    "reference, pmid, doi",
    [
        ("PMID:12345678", "12345678", None),
        ("pmid = 123", "123", None),
        ("https://pubmed.ncbi.nlm.nih.gov/123/", "123", None),
        ("doi:10.1016/j.ajhg.2023.01.001", None, "10.1016/j.ajhg.2023.01.001"),
        ("https://doi.org/10.1016/j.ajhg.2023.01.001.", None, "10.1016/j.ajhg.2023.01.001"),
        ("https://dx.doi.org/10.1000/AbC", None, "10.1000/abc"),
        ("10.1000/bare", None, "10.1000/bare"),
        ("PMID:7 (doi:10.1000/both)", "7", "10.1000/both"),
        ("<https://doi.org/10.1000/autolink>", None, "10.1000/autolink"),
        (
            "doi:10.1002/(SICI)1097-4636(1997)39:2<237::AID-JBM10>3.0.CO;2-B",
            None,
            "10.1002/(sici)1097-4636(1997)39:2<237::aid-jbm10>3.0.co;2-b",
        ),
        ("synthetic:fixture", None, None),
        ("12345678", None, None),
        ("PMID:0", None, None),
        ("doi:10.1/short", None, None),
    ],
    ids=[
        "pmid", "pmid-spaced", "pubmed-url", "doi", "doi-url", "doi-url-case",
        "doi-bare", "both-ids-one-ref", "markdown-autolink", "sici-doi",
        "not-an-id", "bare-digits", "pmid-zero", "short-doi",
    ],
)
def test_identifier_forms_recognised_in_source_refs(reference, pmid, doi):
    result = calculate(request(ev("PS2", "not_met", source_refs=[reference])))
    registry = result["data"]["reported_literature"]

    if pmid is None and doi is None:
        assert registry == []
        return
    assert len(registry) == 1
    assert (registry[0]["pmid"], registry[0]["doi"]) == (pmid, doi)
    assert registry[0]["citation"] == reference


def test_one_record_per_paper_however_it_is_cited():
    """The same paper under two spellings, and one ref naming two ids.

    Derived records follow the evidence's own order, so the paper PS2 cites
    (third in the 28-record list) comes before the one PS4 cites.
    """
    records = [
        met("PS4", "Strong", refs=("PMID:1",)),
        ev("PP4", "not_met", source_refs=["https://pubmed.ncbi.nlm.nih.gov/1/"]),
        ev("PS2", "not_assessed", source_refs=["PMID:2 doi:10.1000/two"]),
        ev("PM2", "not_applicable", source_refs=["https://doi.org/10.1000/TWO"]),
    ]
    registry = calculate(request(*records))["data"]["reported_literature"]

    assert [(r["pmid"], r["doi"]) for r in registry] == [
        ("2", "10.1000/two"),
        ("1", None),
    ]
    assert registry[0]["cited_by"] == [
        {"criterion": "PM2", "status": "not_applicable"},
        {"criterion": "PS2", "status": "not_assessed"},
    ]
    assert registry[1]["citation"] == "PMID:1 | https://pubmed.ncbi.nlm.nih.gov/1/"
    assert registry[1]["cited_by"] == [
        {"criterion": "PP4", "status": "not_met"},
        {"criterion": "PS4", "status": "met"},
    ]


# --------------------------------------------------------------------------- #
# Duplicates, linkage, patient counts
# --------------------------------------------------------------------------- #
def test_duplicates_are_all_kept_with_their_linkage_and_nothing_is_summed():
    registry = [
        scored("1", patient_count=3, case_group="cohort-2020"),
        paper("9", "not_counted_duplicate", duplicate_of="1", patient_count=3),
        paper(
            None,
            "not_counted_duplicate",
            doi="10.1000/follow-up",
            case_group="cohort-2020",
            patient_count=4,
        ),
        paper("5", "not_counted_duplicate", duplicate_of="10.1000/follow-up"),
    ]
    result = calculate(
        request(
            met("PS4", "Strong", refs=("PMID:1", "PMID:9", "doi:10.1000/follow-up")),
            registry=registry,
        )
    )
    output = result["data"]["reported_literature"]

    assert [r["citation"] for r in output] == [p["citation"] for p in registry]
    assert [r["scored"] for r in output] == [True, False, False, False]
    assert output[1]["duplicate_of"] == "1"
    assert output[0]["case_group"] == output[2]["case_group"] == "cohort-2020"
    assert output[3]["duplicate_of"] == "10.1000/follow-up"
    assert [r["patient_count"] for r in output] == [3, 3, 4, None]
    assert by_identifier(output, pmid="1")["cited_by"] == [{"criterion": "PS4", "status": "met"}]
    assert by_identifier(output, doi="10.1000/follow-up")["cited_by"] == [
        {"criterion": "PS4", "status": "met"}
    ]
    # No total anywhere: the only numbers in the whole registry are the
    # per-record patient counts the caller supplied.
    found = numbers_in(output)
    assert sorted(value for _, value in found) == [3, 3, 4]
    assert all(path.endswith(".patient_count") for path, _ in found)


def test_a_duplicate_chain_is_allowed_a_cycle_is_not():
    chain = [
        scored("1"),
        paper("9", "not_counted_duplicate", duplicate_of="1"),
        paper("8", "not_counted_duplicate", duplicate_of="9"),
    ]
    output = calculate(request(met("PS4", "Strong"), registry=chain))["data"]["reported_literature"]
    assert [r["duplicate_of"] for r in output] == [None, "1", "9"]


def test_cited_by_is_matched_by_identifier_case_insensitively():
    registry = [paper(None, "not_counted_background", doi="10.1000/AbC")]
    result = calculate(
        request(ev("PS2", "not_met", source_refs=["doi:10.1000/abc"]), registry=registry)
    )

    assert by_identifier(result["data"]["reported_literature"], doi="10.1000/abc")["cited_by"] == [
        {"criterion": "PS2", "status": "not_met"}
    ]


def test_cited_identifier_no_supplied_record_covers_is_appended_undetermined():
    result = calculate(
        request(
            met("PS4", "Strong"),
            ev("PS2", "not_met", source_refs=["PMID:2"]),
            registry=[scored("1")],
        )
    )
    output = result["data"]["reported_literature"]

    assert [r["citation"] for r in output] == ["Synthetic paper 1", "PMID:2"]
    assert output[1] == derived("PMID:2", "2", None, [{"criterion": "PS2", "status": "not_met"}])


def test_output_records_are_closed_normalized_and_not_aliases_of_the_input():
    registry = [
        scored("1", patient_count=2, phenotype="HCM", outcome="affected", locator="Table 2")
    ]
    payload = request(met("PS4", "Strong"), registry=registry)
    frozen = copy.deepcopy(payload["reported_literature"])
    result = calculate(payload)
    record = result["data"]["reported_literature"][0]

    assert set(record) == set(RECORD_KEYS) | DERIVED_KEYS
    assert list(record)[: len(RECORD_KEYS)] == RECORD_KEYS
    assert record["doi"] is None and record["case_group"] is None
    assert record["criteria"] == ["PS4"] and record["evidence_ids"] == ["fact-PS4"]
    record["criteria"].append("PM2")
    record["cited_by"].clear()
    record["scored_criteria"].append("PS4")
    assert payload["reported_literature"] == frozen


# --------------------------------------------------------------------------- #
# Structural faults are the input contract: errors
# --------------------------------------------------------------------------- #
CYCLE = [
    paper("1", "not_counted_duplicate", duplicate_of="9"),
    paper("9", "not_counted_duplicate", duplicate_of="1"),
]


@pytest.mark.parametrize(
    "registry, field, fragment",
    [
        ("not a list", "reported_literature", "must be an array"),
        (["PMID:1"], "reported_literature[0]", "each record must be an object"),
        ([paper("1", extra="x")], "reported_literature[0]", "unexpected key(s): extra"),
        (
            [{"pmid": "1", "verification": "full_text", "scoring_reason": "not_counted_background"}],
            "reported_literature[0]",
            "missing required key(s): citation",
        ),
        (
            [{"citation": "x", "scoring_reason": "not_counted_background", "pmid": "1"}],
            "reported_literature[0]",
            "missing required key(s): verification",
        ),
        ([paper("1", citation="   ")], "reported_literature[0].citation", "non-blank string"),
        ([paper(None, doi=None)], "reported_literature[0]", "at least one of pmid or doi"),
        ([paper("PMID:1")], "reported_literature[0].pmid", "bare digits"),
        ([paper(1)], "reported_literature[0].pmid", "bare digits"),
        ([paper("0123")], "reported_literature[0].pmid", "bare digits"),
        ([paper(None, doi="10.1/x")], "reported_literature[0].doi", "a DOI such as"),
        ([paper("1", patient_count=-1)], "reported_literature[0].patient_count", "non-negative integer"),
        ([paper("1", patient_count=2.0)], "reported_literature[0].patient_count", "non-negative integer"),
        ([paper("1", patient_count=True)], "reported_literature[0].patient_count", "non-negative integer"),
        ([paper("1", patient_count="3")], "reported_literature[0].patient_count", "non-negative integer"),
        ([paper("1", phenotype="")], "reported_literature[0].phenotype", "non-blank string or null"),
        ([paper("1", outcome=3)], "reported_literature[0].outcome", "non-blank string or null"),
        ([paper("1", locator=["p. 3"])], "reported_literature[0].locator", "non-blank string or null"),
        ([paper("1", verification="read")], "reported_literature[0].verification", "must be one of"),
        ([paper("1", scoring_reason="maybe")], "reported_literature[0].scoring_reason", "must be one of"),
        ([paper("1", "undetermined")], "reported_literature[0].scoring_reason", "set only by the calculator"),
        ([paper("1", "not_counted_not_linked")], "reported_literature[0].scoring_reason", "set only by the calculator"),
        ([scored("1", criteria=())], "reported_literature[0].criteria", "requires a non-empty criteria"),
        ([scored("1", ids=())], "reported_literature[0].evidence_ids", "requires a non-empty evidence_ids"),
        (
            [paper("1", "not_counted_background", evidence_ids=["fact-PS4"])],
            "reported_literature[0].evidence_ids",
            "only with scoring_reason 'scored_evidence_link'",
        ),
        ([paper("1", "not_counted_criterion_not_met")], "reported_literature[0].criteria", "requires the criteria"),
        ([paper("1", "not_counted_duplicate")], "reported_literature[0].scoring_reason", "requires case_group or"),
        ([paper("1", "not_counted_unverified")], "reported_literature[0].scoring_reason", "contradicts"),
        ([paper("1", case_group="g", duplicate_of="1")], "reported_literature[0]", "not both"),
        ([paper("1", criteria=["NOPE"])], "reported_literature[0].criteria", "unknown criterion code"),
        ([paper("1", criteria=["PS4", "PS4"])], "reported_literature[0].criteria", "repeats"),
        ([paper("1", criteria="PS4")], "reported_literature[0].criteria", "must be a list"),
        ([paper("1", criteria=[" "])], "reported_literature[0].criteria", "non-blank string"),
        ([scored("1", ids=["a", "a"])], "reported_literature[0].evidence_ids", "repeats"),
        ([paper("1"), paper("1", citation="again")], "reported_literature[1].pmid", "also used by record 0"),
        (
            [paper(None, doi="10.1000/A"), paper(None, doi="10.1000/a", citation="again")],
            "reported_literature[1].doi",
            "also used by record 0",
        ),
        ([paper("1", "not_counted_duplicate", duplicate_of="7")], "reported_literature[0].duplicate_of", "found 0"),
        (
            [paper("1", "not_counted_duplicate", duplicate_of="1")],
            "reported_literature[0].duplicate_of",
            "exactly one other record",
        ),
        (CYCLE, "reported_literature[0].duplicate_of", "cycle"),
    ],
)
def test_structural_faults_are_refused_with_the_record_path(registry, field, fragment):
    result = calculate(request(met("PS4", "Strong"), registry=registry))

    assert result["status"] == "error"
    assert result["error_code"] == "invalid_reported_literature"
    index = None if field == "reported_literature" else int(field.split("[")[1].split("]")[0])
    assert result["error_details"] == {"field": field, "index": index}
    assert fragment in result["error"]
    assert field in result["error"]
    assert "data" not in result


def test_the_evidence_is_validated_first_so_existing_errors_are_unchanged():
    """An invalid request reports what it reported before this field existed."""
    payload = request(met("PS4", "Strong"), registry=["not a list"])
    del payload["blocking_issues"]

    result = calculate(payload)

    assert result["status"] == "error"
    assert "missing required field(s): blocking_issues" in result["error"]
    assert result.get("error_code") != "invalid_reported_literature"


def test_explicit_null_is_not_an_omission():
    payload = request(met("PS4", "Strong"))
    payload["reported_literature"] = None

    result = calculate(payload)

    assert result["status"] == "error"
    assert result["error_details"] == {"field": "reported_literature", "index": None}


def test_unexpected_top_level_fields_are_still_refused():
    payload = request(met("PS4", "Strong"))
    payload["total_score"] = 99

    result = calculate(payload)

    assert result["status"] == "error"
    assert "unexpected field(s): total_score" in result["error"]
    assert "optional reported_literature are accepted" in result["error"]


# --------------------------------------------------------------------------- #
# The catalogue: what the engine enforces before the calculator runs
# --------------------------------------------------------------------------- #
def test_calculator_catalogue_schema_accepts_a_registry_and_refuses_a_bad_record():
    assert _catalog_tool("ACMG_calculate_classification").validate_parameters(
        request(met("PS4", "Strong"), registry=base_registry())
    ) is None

    refusal = _catalog_tool("ACMG_calculate_classification").validate_parameters(
        request(met("PS4", "Strong"), registry=[paper("1", "undetermined")])
    )
    assert refusal is not None and "reported_literature" in str(refusal)


def test_recalculate_catalogue_schema_accepts_original_request_with_registry():
    payload = {
        "original_request": request(met("PS4", "Strong"), registry=base_registry()),
        "replacements": [],
    }
    tool = _catalog_tool("ACMG_recalculate_classification")

    assert tool.validate_parameters(payload) is None
    bad = copy.deepcopy(payload)
    bad["original_request"]["reported_literature"][0]["extra"] = 1
    refusal = tool.validate_parameters(bad)
    assert refusal is not None and "reported_literature" in str(refusal)


@pytest.mark.parametrize(
    "name, record_schema",
    [
        (
            "ACMG_calculate_classification",
            lambda properties: properties["reported_literature"]["items"],
        ),
        (
            "ACMG_recalculate_classification",
            lambda properties: properties["original_request"]["properties"]["reported_literature"]["items"],
        ),
    ],
)
def test_the_catalogue_record_schema_is_closed_and_optional(name, record_schema):
    parameter = ENTRIES[name]["parameter"]
    record = record_schema(parameter["properties"])

    assert record["additionalProperties"] is False
    assert set(record["properties"]) == set(RECORD_KEYS)
    assert set(record["required"]) == {"citation", "verification", "scoring_reason"}
    # Only the six reasons a reviewer may state; the other two are the calculator's.
    assert set(record["properties"]["scoring_reason"]["enum"]) == {
        "scored_evidence_link",
        "not_counted_duplicate",
        "not_counted_criterion_not_met",
        "not_counted_background",
        "not_counted_unverified",
        "not_counted_other",
    }
    assert "reported_literature" not in parameter.get("required", [])


def test_calculator_return_schema_declares_the_two_keys():
    data = ENTRIES["ACMG_calculate_classification"]["return_schema"]["properties"]["data"]["properties"]
    assert LITERATURE_KEYS <= set(data)
    assert data["reported_literature_status"]["enum"] == ["provided", "derived_from_evidence"]


def test_validate_catalogue_schema_types_the_top_level_registry_and_nothing_more():
    """Like the four fields: typed, so a bad registry is collected, not refused early."""
    schema = ENTRIES["ACMG_validate_evidence"]["parameter"]["properties"]["reported_literature"]
    assert schema["type"] == "array" and set(schema) == {"type", "description"}


# --------------------------------------------------------------------------- #
# ACMG_validate_evidence: both shapes
# --------------------------------------------------------------------------- #
def test_validate_accepts_the_registry_in_both_shapes():
    payload = request(met("PS4", "Strong"), registry=base_registry())
    wrapped = _tool("acmg_validate_evidence").run({"request": payload})
    flat = _tool("acmg_validate_evidence").run(payload)

    assert wrapped == flat
    assert flat["status"] == "success"
    assert flat["data"]["ready"] is True
    assert flat["data"]["classification"] is None
    assert flat["data"]["reported_literature_status"] == "provided"
    assert flat["data"]["reported_literature"] == calculate(payload)["data"]["reported_literature"]


def test_validate_engine_schema_admits_a_bad_registry_in_both_shapes():
    """Neither shape is refused before the preflight can collect the problem."""
    payload = request(met("PS4", "Strong"), registry=[paper("1", "undetermined")])
    tool = _catalog_tool("ACMG_validate_evidence")

    assert tool.validate_parameters({"request": payload}) is None
    assert tool.validate_parameters(payload) is None


@pytest.mark.parametrize("shape", ["wrapped", "flat"])
def test_validate_reports_schema_faults_at_the_record_path(shape):
    payload = request(met("PS4", "Strong"), registry=[paper("1", extra="x")])
    arguments = {"request": payload} if shape == "wrapped" else payload

    result = _tool("acmg_validate_evidence").run(arguments)

    assert result["status"] == "success"
    assert result["data"]["ready"] is False
    (error,) = result["data"]["errors"]
    assert error["path"] == "reported_literature[0]"
    assert error["reason"] == "schema_validation"
    assert "'extra' was unexpected" in error["detail"]
    assert "reported_literature" not in result["data"]


def test_validate_reports_runtime_faults_the_schema_cannot_see():
    """A dangling duplicate_of is well-formed JSON and still a broken record."""
    payload = request(
        met("PS4", "Strong"), registry=[paper("1", "not_counted_duplicate", duplicate_of="7")]
    )

    for result in (
        _tool("acmg_validate_evidence").run({"request": payload}),
        _tool("acmg_validate_evidence").run(payload),
    ):
        assert result["data"]["ready"] is False
        (error,) = result["data"]["errors"]
        assert error["path"] == "reported_literature[0].duplicate_of"
        assert error["reason"] == "invalid_reported_literature"
        assert error["index"] == 0
        assert "found 0" in error["detail"]


def test_validate_refuses_two_different_registries_by_name():
    payload = request(met("PS4", "Strong"), registry=base_registry())
    other = request(met("PS4", "Strong"), registry=[scored("2")])

    refused = _tool("acmg_validate_evidence").run(
        {"request": other, "reported_literature": payload["reported_literature"]}
    )
    assert refused["status"] == "error"
    assert refused["error_code"] == "conflicting_request_forms"
    assert refused["error_details"]["fields"] == ["reported_literature"]

    agreed = _tool("acmg_validate_evidence").run(
        {"request": payload, "reported_literature": payload["reported_literature"]}
    )
    assert agreed["status"] == "success" and agreed["data"]["ready"] is True


def test_validate_resolves_the_registry_without_issuing_a_verdict():
    """The reviewer sees what will be counted before calculating."""
    registry = [
        scored("1"),
        paper("9", "not_counted_duplicate", duplicate_of="1"),
        paper("5", "not_counted_criterion_not_met", criteria=["PS2"]),
    ]
    result = _tool("acmg_validate_evidence").run(
        request(met("PS4", "Strong"), registry=registry)
    )

    assert result["data"]["classification"] is None
    assert result["data"]["reported_literature_status"] == "provided"
    assert [r["scored"] for r in result["data"]["reported_literature"]] == [True, False, False]


def test_validate_of_a_legacy_request_reports_derived():
    result = _tool("acmg_validate_evidence").run(request(met("PS4", "Strong")))

    assert result["data"]["ready"] is True
    assert result["data"]["reported_literature_status"] == "derived_from_evidence"
    assert result["data"]["reported_literature"] == [
        derived("PMID:1", "1", None, [{"criterion": "PS4", "status": "met"}])
    ]


def test_validate_of_an_invalid_request_carries_no_registry():
    payload = request(met("PS4", "Strong"), registry=base_registry())
    payload["evidence"][0]["status"] = "bogus"

    result = _tool("acmg_validate_evidence").run({"request": payload})

    assert result["data"]["ready"] is False
    assert result["data"]["errors"]
    assert LITERATURE_KEYS.isdisjoint(result["data"])


def test_workflow_info_advertises_the_capability():
    result = _tool("acmg_workflow_info").run({})

    assert result["status"] == "success"
    assert "reported_literature_v1" in result["data"]["capabilities"]


# --------------------------------------------------------------------------- #
# ACMG_recalculate_classification
# --------------------------------------------------------------------------- #
def recalculate(payload, replacements):
    return _tool("acmg_recalculate_classification").run(
        {"original_request": payload, "replacements": replacements}
    )


def test_recalculate_resolves_the_registry_against_each_run():
    """A declared scored link survives, resolved, the edit that invalidates it."""
    payload = request(
        met("PS4", "Strong"),
        met("PM2", "Supporting", refs=("PMID:3",)),
        registry=[scored("1")],
    )
    downgraded = ev("PS4", "not_met", rationale="Cases fall short of PS4")

    result = recalculate(payload, [downgraded])

    assert result["status"] == "success", result
    before, after = result["data"]["before"], result["data"]["after"]
    assert (before["total_score"], after["total_score"]) == (5, 1)
    assert before["reported_literature_status"] == after["reported_literature_status"] == "provided"
    scored_before = by_identifier(before["reported_literature"], pmid="1")
    assert scored_before["scored"] is True and scored_before["scored_criteria"] == ["PS4"]
    resolved_after = by_identifier(after["reported_literature"], pmid="1")
    assert resolved_after["scored"] is False and resolved_after["scored_criteria"] == []
    assert resolved_after["scoring_reason"] == "not_counted_criterion_not_met"
    assert resolved_after["declared_scoring_reason"] == "scored_evidence_link"
    assert resolved_after["cited_by"] == []
    # The caller's own request is not rewritten with the resolution.
    assert payload["reported_literature"][0]["scoring_reason"] == "scored_evidence_link"


def test_recalculate_resolves_a_link_that_starts_counting_after_the_edit():
    registry = [paper("1", "not_counted_criterion_not_met", criteria=["PS4"])]
    payload = request(ev("PS4", "not_met"), met("PM2", "Supporting", refs=("PMID:3",)), registry=registry)

    result = recalculate(payload, [met("PS4", "Strong")])

    before, after = result["data"]["before"], result["data"]["after"]
    assert before["reported_literature"][0]["scoring_reason"] == "not_counted_criterion_not_met"
    # PS4 is met now, but this paper never had an evidence link: still not counted.
    after_record = after["reported_literature"][0]
    assert after_record["scored"] is False
    assert after_record["scoring_reason"] == "not_counted_not_linked"
    assert after_record["declared_scoring_reason"] == "not_counted_criterion_not_met"


def test_recalculate_keeps_the_legacy_outcome_shape_exactly():
    """No registry supplied: before/after are what they always were, PMIDs or not."""
    payload = request(met("PS4", "Strong", refs=("PMID:1",)), met("PM2", "Supporting", refs=("PMID:3",)))

    result = recalculate(payload, [])

    assert result["status"] == "success", result
    assert result["data"]["before"] == {
        "classification_status": "computed",
        "classification": "VUS",
        "total_score": 5,
    }
    assert result["data"]["after"] == result["data"]["before"]


def test_recalculate_refuses_a_structurally_broken_registry():
    payload = request(met("PS4", "Strong"), registry="not a list")

    result = recalculate(payload, [])

    assert result["status"] == "error"
    assert "reported_literature: must be an array" in result["error"]


# --------------------------------------------------------------------------- #
# Workflow: prepare -> validate -> calculate
# --------------------------------------------------------------------------- #
@pytest.fixture
def prepared(tmp_path, monkeypatch):
    """A prepared worksheet from a synthetic generic (no-applicable-spec) scene."""
    cache = tmp_path / "cspec"
    cache.mkdir()
    monkeypatch.setenv("TOOLUNIVERSE_CSPEC_RUNTIME_DIR", str(cache))
    monkeypatch.setenv("TOOLUNIVERSE_FREQUENCY_OBSERVATION_DIR", str(tmp_path / "obs"))
    scene = {
        "gene": "RELA",
        "mondo_id": "MONDO:0032659",
        "inheritance_id": "HP:0000006",
        "criterion": None,
    }
    identity = {"spec_id": None, "version": None, "rule_set_id": None}
    material = {"identity": identity, "resolution_status": "no_applicable_spec", "scene": scene}
    digest = hashlib.sha256(cspec_runtime._canonical(material).encode()).hexdigest()
    snapshot_id = "cspec_" + digest
    response = dict(
        identity,
        scene=scene,
        resolution_id=snapshot_id,
        resolution_status="no_applicable_spec",
        material_sha256=digest,
        combination_method="tavtigian2020",
        historical=False,
        current_index_reconfirmed=True,
    )
    snapshot = {
        "resolution_id": snapshot_id,
        "material_sha256": digest,
        "response": response,
        "scene": scene,
        "public_material": material,
    }
    (cache / f"{snapshot_id}.json").write_text(json.dumps(snapshot))
    result = _tool("acmg_prepare_evidence").run(
        {"resolution_id": snapshot_id, "variant": "NM_021975.4:c.1515_1516del"}
    )
    assert result["status"] == "success", result
    return result["data"]["request"]


def test_prepared_worksheet_takes_a_registry_end_to_end(prepared):
    worksheet = prepared
    assert set(worksheet) == set(CALCULATOR_KEYS)  # optional: the template assumes nothing
    row = next(r for r in worksheet["evidence"] if r["criterion"] == "PS4")
    row.update(
        status="met",
        strength="Strong",
        rationale="Synthetic cohort",
        source_refs=["PMID:1"],
        rule_refs=["synthetic:rule"],
        evidence_ids=["obs:PS4"],
        source_facts=[
            {
                "source_id": "synthetic:fixture",
                "subject_id": "synthetic:subject",
                "observation_type": "fixture",
                "observation_id": "observation:PS4",
            }
        ],
    )
    worksheet["rule_context"]["applicable_rules_complete"] = True
    worksheet["reported_literature"] = [
        scored("1", ids=("obs:PS4",), citation="Synthetic cohort report"),
        paper("9", "not_counted_duplicate", duplicate_of="1", citation="Same cohort, follow-up"),
    ]

    preflight = _tool("acmg_validate_evidence").run({"request": worksheet})
    assert preflight["status"] == "success"
    assert preflight["data"]["ready"] is True, preflight
    verdict = _tool("acmg_classification").run(worksheet)

    # The prepared template asks for summary output; the registry rides along.
    assert verdict["data"]["classification_status"] == "computed"
    assert verdict["data"]["total_score"] == 4
    assert verdict["data"]["reported_literature_status"] == "provided"
    assert [r["scored"] for r in verdict["data"]["reported_literature"]] == [True, False]
    assert preflight["data"]["reported_literature"] == verdict["data"]["reported_literature"]


def test_prepared_worksheet_without_a_registry_reports_derived(prepared):
    """Legacy end to end: the list is there, with nothing invented."""
    row = next(r for r in prepared["evidence"] if r["criterion"] == "PS4")
    row.update(status="not_met", rationale="No cohort found", source_refs=["PMID:4"])

    preflight = _tool("acmg_validate_evidence").run(prepared)

    assert preflight["status"] == "success"
    assert preflight["data"]["ready"] is False  # applicable_rules_complete is still false
    assert preflight["data"]["reported_literature_status"] == "derived_from_evidence"
    assert preflight["data"]["reported_literature"] == [
        derived("PMID:4", "4", None, [{"criterion": "PS4", "status": "not_met"}])
    ]


def test_one_reference_with_multiple_pmids_keeps_unlisted_paper():
    evidence = ev("PP4", "not_assessed", source_refs=["PMID:1 and PMID:2"])
    result = calculate(request(evidence, registry=[paper("1")]))
    rows = result["data"]["reported_literature"]
    assert [r["pmid"] for r in rows] == ["1", "2"]
    assert rows[1]["scored"] is None
    assert rows[1]["cited_by"] == [{"criterion": "PP4", "status": "not_assessed"}]
