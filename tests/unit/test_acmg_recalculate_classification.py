"""Stateless evidence replacement against the real ACMG P0 calculator."""

from copy import deepcopy

import pytest

from tooluniverse.clinical_calculators_tool import _acmg_classification

pytestmark = pytest.mark.unit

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
    return record


def original_request(*met_records, response_mode="full", blocking_issues=None):
    """Build a valid four-key request with one record per criterion."""
    replacements = {record["criterion"]: record for record in met_records}
    return {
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


def test_dedup_pause_uses_provisional_contributions_and_no_point_delta():
    """Fixing a shared fact exposes real old and new dedup-affected ledgers."""
    request = original_request(
        evidence_record("PS4", "met", "Strong", evidence_ids=["shared-fact"]),
        evidence_record("PP4", "met", "Moderate", evidence_ids=["shared-fact"]),
    )
    edited = replacement(request, "PP4", evidence_ids=["independent-fact"])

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
    assert change["before_contribution"]["points"] == 2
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
    assert data["changes"][0]["before_contribution"]["points"] == 1
    assert data["changes"][0]["after_contribution"]["points"] == 2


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
    request["rule_context"]["resolution_id"] = "receipt-must-stay-bound"
    snapshot = deepcopy(request)
    edited = replacement(request, "PS2", strength="Moderate")
    edited["source_refs"] = ["PMID:2", "supplement:table-3"]
    calls = []

    def calculate(arguments):
        calls.append(deepcopy(arguments))
        generic_replay = deepcopy(arguments)
        generic_replay["rule_context"].pop("resolution_id")
        return _acmg_classification(generic_replay)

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
