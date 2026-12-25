from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from zoho_dedupe.candidate_matching import (
    CandidatePair,
    ComparisonStatus,
    compare_records,
    generate_candidates,
)
from zoho_dedupe.classification import (
    Classification,
    ClassificationError,
    ClassificationThresholds,
    classify_candidate_pair,
)
from zoho_dedupe.config import DedupeConfig, load_config
from zoho_dedupe.inputs import Dataset, load_csv
from zoho_dedupe.scoring import CandidateScore, score_candidate_pair

ROOT = Path(__file__).parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "leads_synthetic.csv"


@pytest.fixture
def config() -> DedupeConfig:
    return load_config(ROOT / "config.example.json")


@pytest.fixture
def dataset(config: DedupeConfig) -> Dataset:
    return load_csv(FIXTURE, config)


def _candidate(dataset: Dataset, config: DedupeConfig, left: str, right: str):
    return next(
        pair
        for pair in generate_candidates(dataset, config)
        if (pair.left_record_id, pair.right_record_id) == (left, right)
    )


def _classify(dataset: Dataset, config: DedupeConfig, left: str, right: str):
    candidate = _candidate(dataset, config, left, right)
    score = score_candidate_pair(candidate, config)
    return candidate, score, classify_candidate_pair(candidate, score)


def test_classifies_strong_fixture_pairs_as_exact_duplicates(dataset, config) -> None:
    for left, right in (
        ("r01", "r02"),
        ("r03", "r04"),
        ("r13", "r14"),
        ("r19", "r20"),
    ):
        candidate, score, result = _classify(dataset, config, left, right)
        assert result.classification is Classification.EXACT_DUPLICATE
        assert result.score == score.score
        assert result.evidence_coverage == score.evidence_coverage
        assert result.comparison_evidence == candidate.comparisons
        assert result.score_details is score
        assert len(result.exact_identity_roles) >= 2
        assert not result.human_review_required


def test_fixture_pair_classifications_match_expected_results(dataset, config) -> None:
    expected_path = ROOT / "tests" / "fixtures" / "expected_duplicate_groups.json"
    expected = json.loads(expected_path.read_text(encoding="utf-8"))
    actual = {}
    for candidate in generate_candidates(dataset, config):
        score = score_candidate_pair(candidate, config)
        result = classify_candidate_pair(candidate, score)
        actual[(candidate.left_record_id, candidate.right_record_id)] = result

    assert set(actual) == {
        tuple(item["pair"])
        for item in expected["expected_pair_classifications"]
    }
    for item in expected["expected_pair_classifications"]:
        result = actual[tuple(item["pair"])]
        assert result.classification.value == item["classification"]
        assert result.score == item["score"]
        assert result.evidence_coverage == item["evidence_coverage"]


def test_classifies_compatible_fuzzy_name_and_missing_email_as_probable(
    dataset, config
) -> None:
    candidate, score, result = _classify(dataset, config, "r15", "r16")
    name = next(
        item
        for item in candidate.personal_identity_evidence
        if item.role_path == "name.full"
    )

    assert name.status is ComparisonStatus.FUZZY_MATCH
    assert name.similarity_evidence[0].similarity == 0.9
    assert result.classification is Classification.PROBABLE_DUPLICATE
    assert result.score == score.score == 91.43
    assert result.evidence_coverage == 70.0
    assert result.human_review_required


@pytest.mark.parametrize(
    ("left", "right"),
    [("r05", "r06"), ("r07", "r08")],
)
def test_classifies_ambiguous_fixture_pairs_as_possible_with_review(
    dataset, config, left, right
) -> None:
    _, _, result = _classify(dataset, config, left, right)

    assert result.classification is Classification.POSSIBLE_DUPLICATE
    assert result.human_review_required
    assert result.reasons


def test_conflicting_emails_are_preserved_as_unresolved_review_evidence(
    dataset, config
) -> None:
    candidate, _, result = _classify(dataset, config, "r05", "r06")
    email_conflicts = [
        conflict for conflict in result.conflicts
        if conflict.role_path == "email"
    ]

    assert len(email_conflicts) == 1
    assert email_conflicts[0].left_values[0].original == (
        "priya.sharma@asterdigital.example"
    )
    assert email_conflicts[0].right_values[0].original == (
        "priya.s@asterdigital.example"
    )
    assert any(
        conflict.role_path == "email"
        for conflict in result.unresolved_personal_conflicts
    )
    assert result.comparison_evidence == candidate.comparisons
    assert any("email" in reason for reason in result.reasons)


def test_organization_only_evidence_is_insufficient(dataset, config) -> None:
    left, right = dataset.records[8:10]
    candidate = CandidatePair(
        left.record_id,
        right.record_id,
        compare_records(left, right, config),
    )
    score = score_candidate_pair(candidate, config)

    result = classify_candidate_pair(candidate, score)

    assert score.score is not None
    assert result.classification is Classification.INSUFFICIENT_EVIDENCE
    assert result.human_review_required
    assert not result.identity_evidence
    assert any("cannot establish identity" in reason for reason in result.reasons)


def test_no_comparable_or_identity_evidence_is_insufficient(config) -> None:
    candidate = CandidatePair("left", "right", ())
    score = score_candidate_pair(candidate, config)

    result = classify_candidate_pair(candidate, score)

    assert result.classification is Classification.INSUFFICIENT_EVIDENCE
    assert result.score is None
    assert result.evidence_coverage == 0.0


def test_exact_threshold_boundaries_are_inclusive(dataset, config) -> None:
    candidate = _candidate(dataset, config, "r01", "r02")
    base_score = score_candidate_pair(candidate, config)

    at_boundary = replace(base_score, score=90.0, evidence_coverage=80.0)
    below_score = replace(base_score, score=89.99, evidence_coverage=80.0)
    below_coverage = replace(base_score, score=90.0, evidence_coverage=79.99)

    assert classify_candidate_pair(candidate, at_boundary).classification is (
        Classification.EXACT_DUPLICATE
    )
    assert classify_candidate_pair(candidate, below_score).classification is (
        Classification.PROBABLE_DUPLICATE
    )
    assert classify_candidate_pair(candidate, below_coverage).classification is (
        Classification.PROBABLE_DUPLICATE
    )


def test_probable_threshold_boundaries_are_inclusive(dataset, config) -> None:
    candidate = _candidate(dataset, config, "r15", "r16")
    base_score = score_candidate_pair(candidate, config)

    at_boundary = replace(base_score, score=70.0, evidence_coverage=60.0)
    below_score = replace(base_score, score=69.99, evidence_coverage=60.0)
    below_coverage = replace(base_score, score=70.0, evidence_coverage=59.99)

    assert classify_candidate_pair(candidate, at_boundary).classification is (
        Classification.PROBABLE_DUPLICATE
    )
    assert classify_candidate_pair(candidate, below_score).classification is (
        Classification.POSSIBLE_DUPLICATE
    )
    assert classify_candidate_pair(candidate, below_coverage).classification is (
        Classification.POSSIBLE_DUPLICATE
    )


def test_minimum_coverage_boundary_and_positive_identity_evidence(
    dataset, config
) -> None:
    candidate = _candidate(dataset, config, "r07", "r08")
    base_score = score_candidate_pair(candidate, config)

    at_boundary = replace(base_score, score=50.0, evidence_coverage=30.0)
    below_boundary = replace(base_score, score=50.0, evidence_coverage=29.99)

    assert classify_candidate_pair(candidate, at_boundary).classification is (
        Classification.POSSIBLE_DUPLICATE
    )
    assert classify_candidate_pair(candidate, below_boundary).classification is (
        Classification.INSUFFICIENT_EVIDENCE
    )


def test_phone_and_mobile_count_as_one_identity_role(dataset, config) -> None:
    candidate = _candidate(dataset, config, "r01", "r02")
    phone_only = replace(
        candidate,
        comparisons=tuple(
            item
            for item in candidate.comparisons
            if item.role_path in {"phone", "company", "website"}
        ),
    )
    score = score_candidate_pair(candidate, config)
    optimistic_score = replace(score, score=100.0, evidence_coverage=100.0)

    result = classify_candidate_pair(phone_only, optimistic_score)

    assert result.exact_identity_roles == ("phone",)
    assert result.positive_identity_roles == ("phone",)
    assert result.classification is Classification.POSSIBLE_DUPLICATE


def test_name_components_and_full_name_count_as_one_role(dataset, config) -> None:
    candidate = _candidate(dataset, config, "r03", "r04")
    name_only = replace(
        candidate,
        comparisons=tuple(
            item
            for item in candidate.comparisons
            if item.role_path.startswith("name.")
        ),
    )
    score = score_candidate_pair(candidate, config)
    optimistic_score = replace(score, score=100.0, evidence_coverage=100.0)

    result = classify_candidate_pair(name_only, optimistic_score)

    assert result.exact_identity_roles == ()
    assert result.positive_identity_roles == ("name",)
    assert result.classification is Classification.POSSIBLE_DUPLICATE


def test_different_phone_alone_does_not_block_exact_classification(
    dataset, config
) -> None:
    first, second = dataset.records[:2]
    changed_second = replace(
        second,
        values={**second.values, "Mobile": "+1 415-555-0199"},
    )
    pair_dataset = Dataset((first, changed_second), dataset.source)
    candidate = _candidate(pair_dataset, config, "r01", "r02")
    score = score_candidate_pair(candidate, config)

    result = classify_candidate_pair(candidate, score)

    assert result.classification is Classification.EXACT_DUPLICATE
    assert result.human_review_required
    assert any(
        conflict.role_path == "phone" for conflict in result.conflicts
    )
    assert any("not a definitive contradiction" in reason for reason in result.reasons)


def test_mismatched_candidate_and_score_ids_are_rejected(dataset, config) -> None:
    candidate = _candidate(dataset, config, "r01", "r02")
    score = score_candidate_pair(candidate, config)
    mismatched_score: CandidateScore = replace(score, right_record_id="other")

    with pytest.raises(ClassificationError, match="do not match score IDs"):
        classify_candidate_pair(candidate, mismatched_score)


def test_thresholds_are_validated_and_can_be_overridden() -> None:
    custom = ClassificationThresholds(exact_score=95.0)

    assert custom.exact_score == 95.0
    with pytest.raises(ValueError, match="exact_score"):
        ClassificationThresholds(exact_score=101.0)
