"""Stateless evidence replacement against the real ACMG P0 calculator."""

from copy import deepcopy

import pytest
from helpers.acmg_sources import (
    bind_test_request,
    source_record,
    isolated_receipts as isolated_receipts,
)

from tooluniverse.clinical_calculators_tool import _acmg_classification

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("isolated_receipts")]

PATHOGENIC = [
    "PVS1",
    "PS1",
    "PS2",
    "PS3",
    "PS4",
    "PM1",
    "PM2",
    "PM3",
    "PM4",
    "PM5",
    "PM6",
    "PP1",
    "PP2",
    "PP3",
    "PP4",
    "PP5",
]
BENIGN = [
    "BA1",
    "BS1",
    "BS2",
    "BS3",
    "BS4",
    "BP1",
    "BP2",
    "BP3",
    "BP4",
    "BP5",
    "BP6",
    "BP7",
]
CRITERIA = PATHOGENIC + BENIGN


def evidence_record(criterion, status="not_assessed", strength=None, **extra):
    """Build one complete synthetic evidence record."""
    record = {
        "criterion": criterion,
        "status": status,
        "strength": strength,
        "rationale": f"Synthetic {criterion} assessment" if status == "met" else "",
        "source_refs": [f"source-{criterion}"] if status == "met" else [],
        "rule_refs": [f"rule-{criterion}"] if status == "met" else [],
        "evidence_ids": [f"fact-{criterion}"] if status == "met" else [],
    }
    record.update(extra)
    return source_record(record)


def original_request(*met_records, response_mode="full", blocking_issues=None):
    """Build a valid four-key request with one record per criterion."""
    replacements = {record["criterion"]: record for record in met_records}
    request = {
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
        "evidence": [
            replacements.get(code, evidence_record(code)) for code in CRITERIA
        ],
        "blocking_issues": list(blocking_issues or []),
    }

    return bind_test_request(request)


def recalculate(request, replacements, calculate=_acmg_classification):
    """Invoke the new public helper with the real calculator by default."""
    from tooluniverse.acmg_recalculate import recalculate_classification

    return recalculate_classification(
        {"original_request": request, "replacements": replacements}, calculate
    )


def replacement(request, criterion, **changes):
    """Derive a complete replacement without sharing mutable state."""
    record = deepcopy(
        next(item for item in request["evidence"] if item["criterion"] == criterion)
    )
    record.update(changes)
    return record


def test_ps2_supporting_to_moderate_returns_actual_records_and_points():
    """An upgraded PS2 contributes one additional point, not a supplied override."""
    request = original_request(
        evidence_record("PS2", "met", "Supporting"),
        evidence_record("PM2", "met", "Supporting"),
    )
    edited = replacement(request, "PS2", strength="Moderate")

    result = recalculate(request, [edited])

    assert result["status"] == "success"
    data = result["data"]
    assert data["before"] == {
        "classification_status": "computed",
        "classification": "VUS",
        "total_score": 2,
    }
    assert data["after"] == {
        "classification_status": "computed",
        "classification": "VUS",
        "total_score": 3,
    }
    assert data["point_delta"] == 1
    assert len(data["changes"]) == 1
    change = data["changes"][0]
    assert change["criterion"] == "PS2"
    assert change["changed"] is True
    assert change["before_record"] == request["evidence"][CRITERIA.index("PS2")]
    assert change["after_record"] == edited
    assert change["before_contribution"]["points"] == 1
    assert change["after_contribution"]["points"] == 2


def test_ps2_moderate_to_supporting_reverses_point_delta():
    """A downgrade uses the calculator's actual two-to-one point change."""
    request = original_request(evidence_record("PS2", "met", "Moderate"))
    edited = replacement(request, "PS2", strength="Supporting")

    data = recalculate(request, [edited])["data"]

    assert data["before"]["total_score"] == 2
    assert data["after"]["total_score"] == 1
    assert data["point_delta"] == -1
    assert data["changes"][0]["before_contribution"]["points"] == 2
    assert data["changes"][0]["after_contribution"]["points"] == 1


def test_removing_valid_evidence_removes_its_contribution():
    """A complete not_met record replaces evidence without deleting its criterion."""
    request = original_request(
        evidence_record("PS2", "met", "Supporting"),
        evidence_record("PM2", "met", "Supporting"),
    )
    edited = evidence_record("PS2", "not_met")

    data = recalculate(request, [edited])["data"]

    assert data["after"]["total_score"] == 1
    assert data["point_delta"] == -1
    change = data["changes"][0]
    assert change["after_record"] == edited
    assert change["before_contribution"]["points"] == 1
    assert change["after_contribution"] is None


def test_dedup_pause_withholds_contributions_and_point_delta():
    """Fixing a shared fact exposes real old and new dedup-affected ledgers."""
    request = original_request(
        evidence_record("PS4", "met", "Strong", evidence_ids=["shared-fact"]),
        evidence_record("PP4", "met", "Moderate", evidence_ids=["shared-fact"]),
    )
    edited = evidence_record(
        "PP4", "met", "Moderate", evidence_ids=["independent-fact"]
    )

    data = recalculate(request, [edited])["data"]

    assert data["before"]["classification_status"] == "needs_review"
    assert data["before"]["total_score"] is None
    assert data["before"]["review_reasons"][0]["reason"] == "duplicate_scoring_facts"
    assert data["after"] == {
        "classification_status": "computed",
        "classification": "Likely Pathogenic",
        "total_score": 6,
    }
    assert data["point_delta"] is None
    change = data["changes"][0]
    assert change["before_contribution"] is None
    assert change["after_contribution"]["points"] == 2


def test_needs_review_is_preserved_without_a_fabricated_total_or_delta():
    """Original blockers remain authoritative even when replacement points change."""
    request = original_request(
        evidence_record("PS2", "met", "Supporting"),
        blocking_issues=["Synthetic unresolved variant identity"],
    )
    edited = replacement(request, "PS2", strength="Moderate")

    data = recalculate(request, [edited])["data"]

    for outcome in (data["before"], data["after"]):
        assert outcome["classification_status"] == "needs_review"
        assert outcome["classification"] is None
        assert outcome["total_score"] is None
        assert outcome["review_reasons"] == [
            {
                "reason": "blocking_issues_present",
                "detail": ["Synthetic unresolved variant identity"],
            }
        ]
    assert data["point_delta"] is None
    assert data["changes"][0]["before_contribution"] is None
    assert data["changes"][0]["after_contribution"] is None


def test_empty_replacements_still_validate_both_ledgers():
    """An empty edit returns a stable no-change diff after two real calculations."""
    request = original_request(evidence_record("PS2", "met", "Supporting"))
    calls = []

    def calculate(arguments):
        calls.append(deepcopy(arguments))
        return _acmg_classification(arguments)

    data = recalculate(request, [], calculate)["data"]

    assert len(calls) == 2
    assert data["changes"] == []
    assert data["point_delta"] == 0
    assert data["before"] == data["after"]


def test_identical_replacement_is_explicitly_unchanged():
    """A no-op record is reported without pretending that evidence changed."""
    request = original_request(evidence_record("PS2", "met", "Supporting"))
    unchanged = replacement(request, "PS2")

    data = recalculate(request, [unchanged])["data"]

    assert data["point_delta"] == 0
    assert data["changes"][0]["changed"] is False
    assert data["changes"][0]["before_contribution"]["points"] == 1
    assert data["changes"][0]["after_contribution"]["points"] == 1


def test_summary_input_uses_full_internal_receipts_without_mutating_input():
    """Summary callers still get records and actual contributions in the diff."""
    request = original_request(
        evidence_record(
            "PS2",
            "met",
            "Supporting",
            rationale="Original rationale and notes",
            source_refs=["PMID:1", "supplement:table-2"],
            rule_refs=["rule-receipt-9"],
        ),
        response_mode="summary",
    )
    snapshot = deepcopy(request)
    edited = replacement(request, "PS2", strength="Moderate")
    edited["source_refs"] = ["PMID:2", "supplement:table-3"]
    calls = []

    def calculate(arguments):
        calls.append(deepcopy(arguments))
        return _acmg_classification(arguments)

    data = recalculate(request, [edited], calculate)["data"]

    assert request == snapshot
    assert len(calls) == 2
    assert calls[0]["rule_context"]["response_mode"] == "full"
    assert calls[1]["rule_context"]["response_mode"] == "full"
    for call in calls:
        assert call["variant_context"] == snapshot["variant_context"]
        assert call["blocking_issues"] == snapshot["blocking_issues"]
        expected_rules = deepcopy(snapshot["rule_context"])
        expected_rules["response_mode"] = "full"
        assert call["rule_context"] == expected_rules
    assert calls[0]["evidence"] == snapshot["evidence"]
    assert [item["criterion"] for item in calls[1]["evidence"]] == CRITERIA
    change = data["changes"][0]
    assert change["before_record"]["rationale"] == "Original rationale and notes"
    assert change["before_record"]["source_refs"] == ["PMID:1", "supplement:table-2"]
    assert change["before_record"]["rule_refs"] == ["rule-receipt-9"]
    assert change["after_record"]["source_refs"] == ["PMID:2", "supplement:table-3"]
    assert change["after_contribution"]["points"] == 2


@pytest.mark.parametrize(
    "replacements, expected_message",
    [
        (
            [evidence_record("PS2", "met", "Supporting")] * 2,
            "duplicate replacement criterion 'PS2'",
        ),
        ([evidence_record("PX9")], "unknown replacement criterion 'PX9'"),
        (
            [evidence_record({"code": "PS2"})],
            "unknown replacement criterion {'code': 'PS2'}",
        ),
        (
            [evidence_record(["PS2"])],
            "unknown replacement criterion ['PS2']",
        ),
        ([{"criterion": "PS2", "status": "not_met"}], "original or edited evidence"),
        (
            [dict(evidence_record("PS2"), points=99)],
            "original or edited evidence",
        ),
        (
            [dict(evidence_record("PS2"), variant_context={"gene": "OTHER"})],
            "original or edited evidence",
        ),
    ],
)
def test_illegal_replacements_are_rejected(replacements, expected_message):
    """Duplicates, unknown codes, partial records, and bypass fields fail closed."""
    request = original_request(evidence_record("PS2", "met", "Supporting"))

    result = recalculate(request, replacements)

    assert result["status"] == "error"
    assert expected_message in result["error"]


def test_structurally_illegal_baseline_is_rejected_before_editing():
    """The helper never treats a partial original 28-record review as a baseline."""
    request = original_request(evidence_record("PS2", "met", "Supporting"))
    request["evidence"] = request["evidence"][:-1]
    calls = []

    def calculate(arguments):
        calls.append(arguments)
        return _acmg_classification(arguments)

    result = recalculate(request, [evidence_record("PS2", "not_met")], calculate)

    assert result["status"] == "error"
    assert "original_request" in result["error"]
    assert "BP7" in result["error"]
    assert len(calls) == 1


def test_top_level_context_changes_are_not_accepted():
    """The two-key edit interface cannot smuggle in a second scenario or rule set."""
    request = original_request(evidence_record("PS2", "met", "Supporting"))

    result = recalculate(request, [])
    from tooluniverse.acmg_recalculate import recalculate_classification

    mixed = recalculate_classification(
        {
            "original_request": request,
            "replacements": [],
            "variant_context": {"gene": "OTHER"},
        },
        _acmg_classification,
    )

    assert result["status"] == "success"
    assert mixed["status"] == "error"
    assert "unexpected field" in mixed["error"]


@pytest.mark.parametrize("bad_mode", ["verbose", None, ["summary"], {"mode": "full"}])
def test_illegal_original_response_mode_is_rejected_before_normalization(bad_mode):
    """Invalid caller response_mode fails closed instead of being coerced to full."""
    request = original_request(
        evidence_record("PS2", "met", "Supporting"),
        response_mode=bad_mode,
    )
    calls = []

    def calculate(arguments):
        calls.append(arguments)
        return _acmg_classification(arguments)

    result = recalculate(request, [], calculate)

    assert result["status"] == "error"
    assert "response_mode" in result["error"]
    assert calls == []


def test_cross_rule_untouched_contribution_changes_are_reported_separately():
    """Untouched criteria whose actual contributions change appear in affected_contributions."""
    request = original_request(
        evidence_record("PS2", "met", "Supporting"),
        evidence_record("PP3", "met", "Supporting"),
    )
    edited = replacement(request, "PS2", strength="Moderate")

    def calculate(arguments):
        response = _acmg_classification(arguments)
        ps2 = next(item for item in arguments["evidence"] if item["criterion"] == "PS2")
        if ps2["strength"] == "Moderate":
            for contrib in response["data"]["point_contributions"]:
                if contrib["criterion"] == "PP3":
                    contrib["points"] = 0
                    contrib["suppressed_by"] = "synthetic_cross_rule"
            response["data"]["total_score"] -= 1
        return response

    result = recalculate(request, [edited], calculate)

    assert result["status"] == "success"
    data = result["data"]
    assert data["point_delta"] == 0
    assert [item["criterion"] for item in data["changes"]] == ["PS2"]
    assert len(data["affected_contributions"]) == 1
    affected = data["affected_contributions"][0]
    assert affected["criterion"] == "PP3"
    assert affected["before_contribution"]["points"] == 1
    assert affected["after_contribution"]["points"] == 0
    assert affected["after_contribution"]["suppressed_by"] == "synthetic_cross_rule"


# --------------------------------------------------------------------------- #
# Gene-level missense evidence (2026-12-07): one regional OE observation is one
# scoring fact. Assigned to PP2 it cannot also carry PM1; an independent PM1
# finding stands on its own. Assessor evidence_ids pass through a replacement
# exactly as assessed, and both receipts are kept with the reason for the edit.
# --------------------------------------------------------------------------- #
# Shaped like the regional assessor's own ids: a release-specific fact id and
# the observation id that every release of one transcript shares.
_REGIONAL_OE_IDS = [
    "gnomad_mcr:4.1.1:NM_000000.1:GRCh38:1-100-200",
    "gnomad_mcr_observation:NM_000000.1",
]
_OTHER_RELEASE_OE_IDS = [
    "gnomad_mcr:2.1.1:NM_000000.1:GRCh37:1-100-200",
    "gnomad_mcr_observation:NM_000000.1",
]
_INDEPENDENT_PM1_IDS = ["synthetic-hotspot-fact-1"]
_COMPUTED_TWO_POINTS = {
    "classification_status": "computed",
    "classification": "VUS",
    "total_score": 2,
}


def _regional_request(pm1_ids):
    return original_request(
        evidence_record("PM1", "met", "Supporting", evidence_ids=list(pm1_ids)),
        evidence_record(
            "PP2", "met", "Supporting", evidence_ids=list(_REGIONAL_OE_IDS)
        ),
    )


@pytest.mark.parametrize(
    "pm1_ids, shared_fact",
    [
        (_REGIONAL_OE_IDS, _REGIONAL_OE_IDS[1]),  # the same release
        (_OTHER_RELEASE_OE_IDS, _REGIONAL_OE_IDS[1]),  # another release
    ],
    ids=["same-release", "other-release"],
)
def test_the_same_oe_under_pm1_and_pp2_is_a_duplicate_scoring_pause(
    pm1_ids, shared_fact
):
    """One regional measurement is one fact, whichever release reported it."""
    result = _acmg_classification(_regional_request(pm1_ids))

    assert result["data"]["classification_status"] == "needs_review"
    assert "total_score" not in result["data"]
    reasons = {item["reason"] for item in result["data"]["review_reasons"]}
    assert "duplicate_scoring_facts" in reasons
    detail = next(
        item["detail"]
        for item in result["data"]["review_reasons"]
        if item["reason"] == "duplicate_scoring_facts"
    )
    assert sorted(detail["shared_evidence_ids"][shared_fact]) == ["PM1", "PP2"]


def test_an_independent_pm1_stands_on_its_own_beside_the_oe_assigned_to_pp2():
    result = _acmg_classification(_regional_request(_INDEPENDENT_PM1_IDS))

    assert {
        key: result["data"][key] for key in _COMPUTED_TWO_POINTS
    } == _COMPUTED_TWO_POINTS
    contributions = {
        item["criterion"]: item["points"]
        for item in result["data"]["point_contributions"]
    }
    assert contributions == {"PM1": 1, "PP2": 1}


def test_replacing_a_shared_oe_pm1_with_an_independent_finding_is_a_revision():
    """The original receipt keeps its pause and reason; the revised one scores."""
    request = _regional_request(_REGIONAL_OE_IDS)
    independent = replacement(
        request,
        "PM1",
        evidence_ids=list(_INDEPENDENT_PM1_IDS),
        source_facts=source_record(
            {
                "criterion": "PM1",
                "status": "met",
                "evidence_ids": list(_INDEPENDENT_PM1_IDS),
            }
        )["source_facts"],
        rationale="Synthetic independent hotspot fact supports PM1",
        source_refs=["synthetic-hotspot-source"],
    )

    data = recalculate(request, [independent])["data"]

    assert data["before"]["classification_status"] == "needs_review"
    assert data["before"]["review_reasons"][0]["reason"] == "duplicate_scoring_facts"
    assert data["after"] == _COMPUTED_TWO_POINTS
    assert data["point_delta"] is None
    change = data["changes"][0]
    assert change["changed"] is True
    assert change["before_record"]["evidence_ids"] == _REGIONAL_OE_IDS
    assert change["after_record"] == independent
    # The original duplicate prevented scoring. PP2 now contributes independently.
    [affected] = data["affected_contributions"]
    assert affected["criterion"] == "PP2" and affected["before_contribution"] is None
    assert affected["after_contribution"]["points"] == 1


def test_assigning_the_oe_to_pm1_as_well_pauses_the_revised_receipt():
    request = _regional_request(_INDEPENDENT_PM1_IDS)
    shared = replacement(request, "PM1", evidence_ids=list(_OTHER_RELEASE_OE_IDS))

    data = recalculate(request, [shared])["data"]

    assert data["before"] == _COMPUTED_TWO_POINTS
    assert data["after"]["classification_status"] == "needs_review"
    assert data["after"]["review_reasons"][0]["reason"] == "duplicate_scoring_facts"
    assert data["after"]["total_score"] is None
    assert data["point_delta"] is None


def test_assessor_evidence_ids_pass_through_a_replacement_exactly_as_assessed():
    """No reordering, deduplication or renaming between assessor and calculator."""
    request = _regional_request(_INDEPENDENT_PM1_IDS)
    assessed = evidence_record(
        "PP2",
        "met",
        "Supporting",
        evidence_ids=list(_REGIONAL_OE_IDS),
        rationale="Synthetic assessor rationale",
        source_refs=["synthetic-official-region-record"],
        rule_refs=["synthetic-assessor-rule"],
    )
    calls = []

    def calculate(arguments):
        calls.append(deepcopy(arguments))
        return _acmg_classification(arguments)

    data = recalculate(request, [assessed], calculate)["data"]

    sent = next(item for item in calls[1]["evidence"] if item["criterion"] == "PP2")
    assert sent == assessed
    assert data["changes"][0]["after_record"] == assessed
    # The caller's original record is not rewritten in place.
    assert request["evidence"][CRITERIA.index("PP2")]["evidence_ids"] == (
        _REGIONAL_OE_IDS
    )
    assert request["evidence"][CRITERIA.index("PP2")]["rationale"] == (
        "Synthetic PP2 assessment"
    )


def test_new_evidence_is_a_revision_while_an_exact_retry_reproduces_the_receipt():
    request = original_request(evidence_record("PS2", "met", "Supporting"))
    reason = "Synthetic second de novo case upgrades PS2"
    revised_record = replacement(request, "PS2", strength="Moderate", rationale=reason)

    retried = recalculate(request, [replacement(request, "PS2")])["data"]
    revised = recalculate(request, [revised_record])["data"]

    # An exact retry of the same complete record is not a revision.
    assert retried["changes"][0]["changed"] is False
    assert retried["point_delta"] == 0
    assert retried["before"] == retried["after"] == revised["before"]
    # A revision keeps the original receipt, the revised receipt and the reason.
    original_receipt = {
        "classification_status": "computed",
        "classification": "VUS",
        "total_score": 1,
    }
    assert revised["before"] == original_receipt
    assert revised["after"] == {**original_receipt, "total_score": 2}
    assert revised["point_delta"] == 1
    assert revised["changes"][0]["changed"] is True
    assert revised["changes"][0]["before_record"]["rationale"] == (
        "Synthetic PS2 assessment"
    )
    assert revised["changes"][0]["after_record"] == revised_record


@pytest.mark.parametrize(
    "field", ["blocking_issues", "variant_context", "rule_context"]
)
def test_a_replacement_cannot_carry_the_scene_or_the_global_blockers(field):
    """They belong to the whole assessment; a criterion record cannot edit them."""
    request = original_request(evidence_record("PS2", "met", "Supporting"))
    smuggled = dict(evidence_record("PS2", "not_met"), **{field: []})

    result = recalculate(request, [smuggled])

    assert result["status"] == "error"
    assert (
        f"evidence record for 'PS2' has unexpected key(s): {field}" in result["error"]
    )


def test_a_changed_scene_or_blocker_set_is_a_new_assessment_not_a_revision():
    """The two-key interface never compares two scenes or two blocker sets."""
    request = original_request(evidence_record("PS2", "met", "Supporting"))
    other_scene = deepcopy(request)
    other_scene["variant_context"]["disease"] = "MONDO:0000002"
    blocked = deepcopy(request)
    blocked["blocking_issues"].append("Synthetic unresolved phase")

    moved = recalculate(other_scene, [])["data"]
    still_blocked = recalculate(
        blocked, [replacement(request, "PS2", strength="Moderate")]
    )["data"]

    # A different scene is calculated in full as the baseline of both receipts.
    assert moved["before"] == moved["after"]
    assert moved["changes"] == []
    # A global blocker holds both receipts; a criterion replacement cannot clear it.
    for outcome in (still_blocked["before"], still_blocked["after"]):
        assert outcome["classification_status"] == "needs_review"
        assert outcome["review_reasons"] == [
            {
                "reason": "blocking_issues_present",
                "detail": ["Synthetic unresolved phase"],
            }
        ]


def test_an_unchanged_assessor_record_is_a_disclosed_no_op():
    """Re-sending the assessor's own PP2 record changes nothing and mints nothing."""
    assessor_ids = list(_REGIONAL_OE_IDS)
    assessed = evidence_record(
        "PP2",
        "met",
        "Supporting",
        evidence_ids=assessor_ids,
        rationale=(
            "Synthetic regional missense OE 0.35 meets PP2 Supporting under a "
            "research calibration."
        ),
        source_refs=["synthetic-official-region-record"],
        rule_refs=["synthetic-assessor-rule"],
    )
    request = original_request(assessed)
    snapshot = deepcopy(request)
    calls = []

    def calculate(arguments):
        calls.append(deepcopy(arguments))
        return _acmg_classification(arguments)

    data = recalculate(request, [deepcopy(assessed)], calculate)["data"]

    assert data["changes"][0]["changed"] is False
    assert data["point_delta"] == 0
    assert (
        data["before"]
        == data["after"]
        == {
            "classification_status": "computed",
            "classification": "VUS",
            "total_score": 1,
        }
    )
    change = data["changes"][0]
    assert change["before_record"] == change["after_record"] == assessed
    assert change["after_record"]["evidence_ids"] == assessor_ids
    sent = next(item for item in calls[1]["evidence"] if item["criterion"] == "PP2")
    assert sent == assessed
    # No new evaluator identity: the diff holds only its documented keys, and the
    # caller's own record and ids are untouched.
    assert set(data) == {
        "before",
        "after",
        "point_delta",
        "changes",
        "affected_contributions",
    }
    assert set(change) == {
        "criterion",
        "changed",
        "before_record",
        "after_record",
        "before_contribution",
        "after_contribution",
    }
    assert request == snapshot
