from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from zoho_dedupe.candidate_matching import (
    ComparisonStatus,
    ComparedValue,
    FieldComparison,
)
from zoho_dedupe.classification import Classification, ClassificationResult
from zoho_dedupe.grouping import (
    GroupingError,
    group_classified_pairs,
)
from zoho_dedupe.scoring import CandidateScore, ValueConflict

ROOT = Path(__file__).parents[1]
GROUPING_CASES = ROOT / "tests" / "fixtures" / "duplicate_grouping_cases.json"


def _role_path(role: str) -> str:
    return "name.full" if role == "name" else role


def _comparison(role: str, exact: bool) -> FieldComparison:
    return FieldComparison(
        role_path=_role_path(role),
        status=ComparisonStatus.MATCH if exact else ComparisonStatus.FUZZY_MATCH,
        left_values=(),
        right_values=(),
        normalized_matches=(),
        personal_identifier=True,
    )


def _pair_result(data: dict[str, object]) -> ClassificationResult:
    left, right = data["pair"]
    classification = Classification(data["classification"])
    exact_roles = tuple(data["exact_identity_roles"])
    positive_roles = tuple(data["positive_identity_roles"])
    identity_evidence = tuple(
        _comparison(role, role in exact_roles)
        for role in positive_roles
    )
    conflicts = tuple(
        ValueConflict(
            role_path=_role_path(role),
            left_values=(
                ComparedValue(role, f"{left}-{role}", f"{left}-{role}"),
            ),
            right_values=(
                ComparedValue(role, f"{right}-{role}", f"{right}-{role}"),
            ),
            reason="synthetic_identity_conflict",
        )
        for role in data["unresolved_personal_conflicts"]
    )
    score = data["score"]
    coverage = data["evidence_coverage"]
    score_details = CandidateScore(
        left_record_id=left,
        right_record_id=right,
        score=score,
        evidence_coverage=coverage,
        comparable_weight=coverage,
        configured_weight=100.0,
        roles=(),
    )
    return ClassificationResult(
        left_record_id=left,
        right_record_id=right,
        classification=classification,
        score=score,
        evidence_coverage=coverage,
        score_details=score_details,
        comparison_evidence=identity_evidence,
        identity_evidence=identity_evidence,
        conflicts=conflicts,
        unresolved_personal_conflicts=conflicts,
        exact_identity_roles=exact_roles,
        positive_identity_roles=positive_roles,
        human_review_required=(
            classification is not Classification.EXACT_DUPLICATE
            or bool(conflicts)
        ),
        reasons=("Synthetic pair result for grouping tests.",),
    )


def _case_results(case: dict[str, object]) -> tuple[ClassificationResult, ...]:
    return tuple(_pair_result(item) for item in case["pair_results"])


def _pair_keys(pairs: list[list[str]] | tuple[tuple[str, str], ...]):
    return {tuple(sorted(pair)) for pair in pairs}


def _review_required_pairs(result) -> set[tuple[str, str]]:
    review_required: set[tuple[str, str]] = set()
    for group in result.groups:
        for pair_result in group.pair_results:
            if pair_result.human_review_required:
                review_required.add(
                    tuple(
                        sorted(
                            (
                                pair_result.left_record_id,
                                pair_result.right_record_id,
                            )
                        )
                    )
                )
    for link in result.review_links:
        for pair_result in link.pair_results:
            if pair_result.human_review_required:
                review_required.add((link.left_record_id, link.right_record_id))
    return review_required


def test_six_grouping_scenarios_from_fixture() -> None:
    fixture = json.loads(GROUPING_CASES.read_text(encoding="utf-8"))
    assert len(fixture["scenarios"]) == 6

    for case in fixture["scenarios"]:
        input_results = _case_results(case)
        result = group_classified_pairs(case["records"], input_results)

        assert [group.record_ids for group in result.groups] == [
            tuple(group) for group in case["expected_groups"]
        ], case["id"]
        assert {
            (link.left_record_id, link.right_record_id)
            for link in result.review_links
            if not link.unverified
        } == _pair_keys(case["expected_review_links"]), case["id"]
        assert all(
            not link.pair_results for link in result.review_links if link.unverified
        ), case["id"]
        input_pair_keys = {
            tuple(sorted((pair.left_record_id, pair.right_record_id)))
            for pair in input_results
        }
        assert all(
            (link.left_record_id, link.right_record_id) not in input_pair_keys
            for link in result.review_links
            if link.unverified
        ), case["id"]
        assert result.unassigned_record_ids == tuple(
            case["expected_unassigned_records"]
        ), case["id"]
        assert _review_required_pairs(result) == _pair_keys(
            case["expected_review_required_pairs"]
        ), case["id"]

        represented_results = [
            pair_result
            for group in result.groups
            for pair_result in group.pair_results
        ]
        represented_results.extend(
            pair_result
            for link in result.review_links
            for pair_result in link.pair_results
        )
        assert sorted(represented_results, key=repr) == sorted(
            input_results, key=repr
        ), case["id"]
        grouped_members = [
            record_id for group in result.groups for record_id in group.record_ids
        ]
        assert len(grouped_members) == len(set(grouped_members)), case["id"]


def test_empty_input_returns_empty_result() -> None:
    assert group_classified_pairs((), ()) == group_classified_pairs([], [])


def test_single_record_is_unassigned_without_a_uniqueness_claim() -> None:
    result = group_classified_pairs(("only-record",), ())

    assert result.groups == ()
    assert result.review_links == ()
    assert result.unassigned_record_ids == ("only-record",)


def test_multiple_independent_groups_remain_separate() -> None:
    first = _pair_result(
        {
            "pair": ["A", "B"],
            "classification": "EXACT_DUPLICATE",
            "score": 99.0,
            "evidence_coverage": 100.0,
            "exact_identity_roles": ["email", "phone"],
            "positive_identity_roles": ["email", "phone"],
            "unresolved_personal_conflicts": [],
        }
    )
    second = _pair_result(
        {
            "pair": ["C", "D"],
            "classification": "EXACT_DUPLICATE",
            "score": 98.0,
            "evidence_coverage": 100.0,
            "exact_identity_roles": ["email", "phone"],
            "positive_identity_roles": ["email", "phone"],
            "unresolved_personal_conflicts": [],
        }
    )

    result = group_classified_pairs(("D", "C", "B", "A", "E"), (second, first))

    assert [group.record_ids for group in result.groups] == [("A", "B"), ("C", "D")]
    assert result.unassigned_record_ids == ("E",)


def test_duplicate_identical_pair_edges_are_deduplicated() -> None:
    pair = _pair_result(
        {
            "pair": ["A", "B"],
            "classification": "EXACT_DUPLICATE",
            "score": 99.0,
            "evidence_coverage": 100.0,
            "exact_identity_roles": ["email", "phone"],
            "positive_identity_roles": ["email", "phone"],
            "unresolved_personal_conflicts": [],
        }
    )

    result = group_classified_pairs(("A", "B"), (pair, pair))

    assert [group.record_ids for group in result.groups] == [("A", "B")]
    assert len(result.groups[0].pair_results) == 1


def test_duplicate_pair_results_that_disagree_remain_a_review_link() -> None:
    exact = _pair_result(
        {
            "pair": ["A", "B"],
            "classification": "EXACT_DUPLICATE",
            "score": 99.0,
            "evidence_coverage": 100.0,
            "exact_identity_roles": ["email", "phone"],
            "positive_identity_roles": ["email", "phone"],
            "unresolved_personal_conflicts": [],
        }
    )
    possible = replace(
        exact,
        classification=Classification.POSSIBLE_DUPLICATE,
        reasons=("Conflicting duplicate edge.",),
        human_review_required=True,
    )

    result = group_classified_pairs(("A", "B"), (possible, exact))

    assert result.groups == ()
    assert len(result.review_links) == 1
    assert result.review_links[0].pair_results == (exact, possible)


def test_insufficient_evidence_is_preserved_but_never_grouped() -> None:
    insufficient = _pair_result(
        {
            "pair": ["A", "B"],
            "classification": "INSUFFICIENT_EVIDENCE",
            "score": None,
            "evidence_coverage": 0.0,
            "exact_identity_roles": [],
            "positive_identity_roles": [],
            "unresolved_personal_conflicts": [],
        }
    )

    result = group_classified_pairs(("A", "B"), (insufficient,))

    assert result.groups == ()
    assert len(result.review_links) == 1
    assert result.review_links[0].pair_results == (insufficient,)
    assert any(
        "Insufficient-evidence" in reason
        for reason in result.review_links[0].reasons
    )
    assert result.unassigned_record_ids == ("A", "B")


def test_grouping_is_deterministic_for_reordered_inputs() -> None:
    fixture = json.loads(GROUPING_CASES.read_text(encoding="utf-8"))
    case = fixture["scenarios"][1]
    pair_results = _case_results(case)

    forward = group_classified_pairs(case["records"], pair_results)
    reordered = group_classified_pairs(
        reversed(case["records"]),
        reversed(pair_results),
    )

    assert forward == reordered


def test_missing_cross_pair_support_blocks_transitive_grouping() -> None:
    exact = _pair_result(
        {
            "pair": ["A", "B"],
            "classification": "EXACT_DUPLICATE",
            "score": 99.0,
            "evidence_coverage": 100.0,
            "exact_identity_roles": ["email", "phone"],
            "positive_identity_roles": ["email", "phone"],
            "unresolved_personal_conflicts": [],
        }
    )
    probable = _pair_result(
        {
            "pair": ["B", "C"],
            "classification": "PROBABLE_DUPLICATE",
            "score": 78.0,
            "evidence_coverage": 70.0,
            "exact_identity_roles": ["phone"],
            "positive_identity_roles": ["name", "phone"],
            "unresolved_personal_conflicts": [],
        }
    )

    result = group_classified_pairs(("A", "B", "C"), (exact, probable))

    assert [group.record_ids for group in result.groups] == [("A", "B")]
    assert [
        (link.left_record_id, link.right_record_id)
        for link in result.review_links
    ] == [("A", "C"), ("B", "C")]
    assert result.unassigned_record_ids == ("C",)
    unverified = result.review_links[0]
    blocked_candidate = result.review_links[1]
    assert unverified.unverified
    assert unverified.pair_results == ()
    assert any("A-C" in reason for reason in unverified.reasons)
    assert blocked_candidate.unverified_cross_pairs == (("A", "C"),)
    assert any("A-C" in reason for reason in blocked_candidate.reasons)


def test_equally_strong_competing_edges_are_not_assigned_arbitrarily() -> None:
    def exact_pair(left: str, right: str) -> ClassificationResult:
        return _pair_result(
            {
                "pair": [left, right],
                "classification": "EXACT_DUPLICATE",
                "score": 99.0,
                "evidence_coverage": 100.0,
                "exact_identity_roles": ["email", "phone"],
                "positive_identity_roles": ["email", "phone"],
                "unresolved_personal_conflicts": [],
            }
        )

    result = group_classified_pairs(
        ("A", "B", "C"),
        (exact_pair("A", "B"), exact_pair("B", "C")),
    )

    assert result.groups == ()
    assert [
        (link.left_record_id, link.right_record_id)
        for link in result.review_links
    ] == [("A", "B"), ("A", "C"), ("B", "C")]
    assert result.review_links[1].unverified
    assert result.review_links[1].pair_results == ()
    assert result.unassigned_record_ids == ("A", "B", "C")
    assert all(link.human_review_required for link in result.review_links)


def test_equally_strong_cross_edge_contests_two_exact_groups() -> None:
    def exact_pair(left: str, right: str) -> ClassificationResult:
        return _pair_result(
            {
                "pair": [left, right],
                "classification": "EXACT_DUPLICATE",
                "score": 99.0,
                "evidence_coverage": 100.0,
                "exact_identity_roles": ["email", "phone"],
                "positive_identity_roles": ["email", "phone"],
                "unresolved_personal_conflicts": [],
            }
        )

    result = group_classified_pairs(
        ("A", "C", "D", "Z"),
        (
            exact_pair("A", "Z"),
            exact_pair("C", "D"),
            exact_pair("D", "Z"),
        ),
    )

    assert result.groups == ()
    assert result.unassigned_record_ids == ("A", "C", "D", "Z")
    assert {
        (link.left_record_id, link.right_record_id)
        for link in result.review_links
        if link.unverified
    } == {("A", "C"), ("A", "D"), ("C", "Z")}


@pytest.mark.parametrize(
    (
        "classification",
        "score",
        "coverage",
        "exact_roles",
        "positive_roles",
    ),
    [
        (
            Classification.EXACT_DUPLICATE,
            99.0,
            100.0,
            ["email", "phone"],
            ["email", "phone"],
        ),
        (
            Classification.PROBABLE_DUPLICATE,
            78.0,
            70.0,
            ["phone"],
            ["name", "phone"],
        ),
    ],
)
def test_phone_conflict_is_preserved_and_group_requires_review(
    classification,
    score,
    coverage,
    exact_roles,
    positive_roles,
) -> None:
    pair = _pair_result(
        {
            "pair": ["A", "B"],
            "classification": classification.value,
            "score": score,
            "evidence_coverage": coverage,
            "exact_identity_roles": exact_roles,
            "positive_identity_roles": positive_roles,
            "unresolved_personal_conflicts": [],
        }
    )
    phone_conflict = ValueConflict(
        role_path="phone",
        left_values=(ComparedValue("Phone", "+14155550101", "+14155550101"),),
        right_values=(ComparedValue("Mobile", "+14155550199", "+14155550199"),),
        reason="unmatched_values_within_role",
    )
    pair_with_phone_conflict = replace(
        pair,
        conflicts=(phone_conflict,),
        human_review_required=True,
        reasons=("Different phone values require review.",),
    )

    result = group_classified_pairs(("A", "B"), (pair_with_phone_conflict,))

    assert len(result.groups) == 1
    group = result.groups[0]
    assert group.record_ids == ("A", "B")
    assert group.human_review_required
    assert phone_conflict in group.pair_results[0].conflicts
    assert group.pair_results[0] is pair_with_phone_conflict
    assert group.pair_results[0] == pair_with_phone_conflict
    assert group.pair_results[0].reasons == pair_with_phone_conflict.reasons
    assert group.reasons == pair_with_phone_conflict.reasons


def test_duplicate_record_ids_and_unknown_pair_records_are_rejected() -> None:
    with pytest.raises(GroupingError, match="must be unique"):
        group_classified_pairs(("A", "A"), ())

    pair = _pair_result(
        {
            "pair": ["A", "B"],
            "classification": "EXACT_DUPLICATE",
            "score": 99.0,
            "evidence_coverage": 100.0,
            "exact_identity_roles": ["email", "phone"],
            "positive_identity_roles": ["email", "phone"],
            "unresolved_personal_conflicts": [],
        }
    )
    with pytest.raises(GroupingError, match="unknown record"):
        group_classified_pairs(("A",), (pair,))
