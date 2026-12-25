from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from zoho_dedupe.candidate_matching import (
    CandidatePair,
    ComparisonStatus,
    generate_candidates,
)
from zoho_dedupe.config import DedupeConfig, load_config
from zoho_dedupe.inputs import Dataset, load_csv
from zoho_dedupe.scoring import score_candidate_pair

ROOT = Path(__file__).parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "leads_synthetic.csv"


@pytest.fixture
def config() -> DedupeConfig:
    return load_config(ROOT / "config.example.json")


@pytest.fixture
def dataset(config: DedupeConfig) -> Dataset:
    return load_csv(FIXTURE, config)


def _candidate(dataset: Dataset, config: DedupeConfig, left: str, right: str):
    pair = next(
        pair
        for pair in generate_candidates(dataset, config)
        if (pair.left_record_id, pair.right_record_id) == (left, right)
    )
    return pair


def _with_state(dataset: Dataset, record_id: str, state: str) -> Dataset:
    """Copy of ``dataset`` whose record ``record_id`` has a different State value."""
    records = tuple(
        replace(record, values={**record.values, "State": state})
        if record.record_id == record_id
        else record
        for record in dataset.records
    )
    return replace(dataset, records=records)


def _role(score, name: str):
    return next(role for role in score.roles if role.role == name)


def test_exact_fixture_pair_scores_exact_and_full_address_evidence(
    dataset, config
) -> None:
    # State "California" vs "CA" (country United States) resolves to US-CA on both sides, so all five
    # address components agree.
    score = score_candidate_pair(
        _candidate(dataset, config, "r01", "r02"),
        config,
    )

    assert score.score == 100.0
    assert score.evidence_coverage == 100.0
    assert _role(score, "name").agreement == 1.0
    assert _role(score, "name").available_weight == 30.0
    assert _role(score, "address").agreement == 1.0
    assert _role(score, "address").available_weight == 5.0


def test_exact_pair_with_a_genuinely_different_state_scores_partial_address_evidence(
    dataset, config
) -> None:
    different = _with_state(dataset, "r02", "Texas")
    score = score_candidate_pair(_candidate(different, config, "r01", "r02"), config)

    assert score.score == 99.0
    assert score.evidence_coverage == 100.0
    assert _role(score, "address").agreement == 0.8
    assert _role(score, "address").available_weight == 5.0


def test_fuzzy_name_similarity_contributes_to_role_score(dataset, config) -> None:
    score = score_candidate_pair(
        _candidate(dataset, config, "r03", "r04"),
        config,
    )
    name = _role(score, "name")
    evidence = next(
        item for item in name.evidence if item.role_path == "name.full"
    )

    assert evidence.status is ComparisonStatus.FUZZY_MATCH
    assert evidence.similarity_evidence[0].similarity == 0.9
    assert name.agreement == 0.9
    assert name.weighted_points == 27.0
    assert score.score == 94.0


def test_different_comparable_values_score_zero_and_remain_conflicts(
    dataset, config
) -> None:
    score = score_candidate_pair(
        _candidate(dataset, config, "r05", "r06"),
        config,
    )
    email = _role(score, "email")

    assert email.agreement == 0.0
    assert email.weighted_points == 0.0
    assert len(email.conflicts) == 1
    assert email.conflicts[0].role_path == "email"
    assert email.conflicts[0].left_values[0].original == (
        "priya.sharma@asterdigital.example"
    )
    assert email.conflicts[0].right_values[0].original == (
        "priya.s@asterdigital.example"
    )


def test_missing_email_is_excluded_from_score_and_coverage(dataset, config) -> None:
    score = score_candidate_pair(
        _candidate(dataset, config, "r07", "r08"),
        config,
    )
    email = _role(score, "email")

    assert email.agreement is None
    assert email.available_weight == 0.0
    assert score.evidence_coverage == 70.0
    assert score.score == 52.86


def test_non_comparable_phone_is_excluded_from_score_and_coverage(
    dataset, config
) -> None:
    no_region_config = replace(
        config,
        phone_region=replace(
            config.phone_region,
            mode="none",
            region=None,
            field_role=None,
            country_to_region={},
        ),
    )
    candidate = _candidate(dataset, no_region_config, "r03", "r04")
    score = score_candidate_pair(candidate, no_region_config)
    phone = _role(score, "phone")

    assert phone.agreement is None
    assert phone.available_weight == 0.0
    assert score.evidence_coverage == 70.0
    assert any(
        value.reason == "region_unresolved"
        for comparison in phone.evidence
        for value in comparison.left_values
    )


def test_missing_all_comparison_evidence_returns_no_score(config) -> None:
    candidate = CandidatePair("left", "right", ())

    score = score_candidate_pair(candidate, config)

    assert score.score is None
    assert score.evidence_coverage == 0.0
    assert score.comparable_weight == 0.0
    assert all(role.agreement is None for role in score.roles)


def test_phone_role_uses_one_weight_and_retains_unmatched_values(
    dataset, config
) -> None:
    original_left, original_right = dataset.records[:2]
    changed_right = replace(
        original_right,
        values={
            **original_right.values,
            "Mobile": "+1 415-555-0199",
        },
    )
    changed_dataset = Dataset(
        records=(original_left, changed_right),
        source=dataset.source,
    )
    candidate = _candidate(changed_dataset, config, "r01", "r02")

    score = score_candidate_pair(candidate, config)
    phone = _role(score, "phone")

    assert phone.configured_weight == 30.0
    assert phone.available_weight == 30.0
    assert phone.agreement == 0.75
    assert phone.weighted_points == 22.5
    assert len(phone.conflicts) == 1
    assert phone.conflicts[0].right_values[0].field == "Mobile"
    assert phone.conflicts[0].right_values[0].original == "+1 415-555-0199"


def test_complete_name_weight_is_not_counted_again_for_components(
    dataset, config
) -> None:
    score = score_candidate_pair(
        _candidate(dataset, config, "r01", "r02"),
        config,
    )
    name = _role(score, "name")

    assert name.configured_weight == 30.0
    assert name.available_weight == 30.0
    assert name.weighted_points == 30.0
    assert {item.role_path for item in name.evidence} >= {
        "name.given",
        "name.family",
        "name.full",
    }


def test_incomplete_name_uses_component_weight_once(config) -> None:
    from zoho_dedupe.candidate_matching import compare_records
    from zoho_dedupe.inputs import Record

    left = Record("left", {"First_Name": "Ava", "Last_Name": ""})
    right = Record("right", {"First_Name": "Ava", "Last_Name": "Johnson"})
    comparisons = compare_records(left, right, config)
    candidate = CandidatePair("left", "right", comparisons)

    score = score_candidate_pair(candidate, config)
    name = _role(score, "name")

    assert name.available_weight == 15.0
    assert name.agreement == 1.0
    assert score.evidence_coverage == 15.0


def test_nested_address_components_share_one_configured_weight(
    dataset, config
) -> None:
    score = score_candidate_pair(
        _candidate(dataset, config, "r01", "r02"),
        config,
    )
    address = _role(score, "address")

    assert address.configured_weight == 5.0
    assert address.available_weight == 5.0
    assert address.weighted_points == 5.0  # all five components agree once the state is canonicalised
    assert len(address.evidence) == 5


def test_a_differing_address_component_still_takes_one_fifth_of_the_address_weight(
    dataset, config
) -> None:
    different = _with_state(dataset, "r02", "Texas")
    address = _role(
        score_candidate_pair(_candidate(different, config, "r01", "r02"), config), "address"
    )

    assert address.configured_weight == 5.0
    assert address.available_weight == 5.0
    assert address.weighted_points == 4.0
    assert len(address.evidence) == 5
