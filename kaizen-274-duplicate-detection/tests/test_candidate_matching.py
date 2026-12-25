from __future__ import annotations

import json
import random
import inspect
from dataclasses import replace
from pathlib import Path

import pytest

from zoho_dedupe.candidate_matching import (
    CandidateGenerationError,
    ComparisonStatus,
    ExactNormalizedIdentityStrategy,
    FuzzyNameStrategy,
    compare_records,
    generate_candidates,
)
from zoho_dedupe.config import DedupeConfig, config_from_dict, load_config
from zoho_dedupe.inputs import Dataset, Record, load_csv

# Temporary reference: the pre-optimisation all-pairs strategy, used only to prove equivalence.
from legacy_exact_strategy_reference import LegacyAllPairsExactStrategy

ROOT = Path(__file__).parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "leads_synthetic.csv"


@pytest.fixture
def config() -> DedupeConfig:
    return load_config(ROOT / "config.example.json")


@pytest.fixture
def dataset(config: DedupeConfig) -> Dataset:
    return load_csv(FIXTURE, config)


def _pairs(dataset: Dataset, config: DedupeConfig):
    return generate_candidates(dataset, config)


def _pair_ids(dataset: Dataset, config: DedupeConfig) -> set[tuple[str, str]]:
    return {
        (pair.left_record_id, pair.right_record_id)
        for pair in _pairs(dataset, config)
    }


def _pair_by_ids(dataset: Dataset, config: DedupeConfig, left: str, right: str):
    expected = tuple(sorted((left, right)))
    return next(
        pair
        for pair in _pairs(dataset, config)
        if (pair.left_record_id, pair.right_record_id) == expected
    )


def test_finds_exact_email_phone_and_name_matches(dataset, config) -> None:
    pairs = _pair_ids(dataset, config)

    assert ("r01", "r02") in pairs
    assert ("r13", "r14") in pairs
    assert ("r19", "r20") in pairs


def test_disabling_fuzzy_preserves_exact_only_behavior(dataset, config) -> None:
    exact_only_config = replace(
        config,
        fuzzy_matching=replace(
            config.fuzzy_matching,
            enabled=False,
        ),
    )
    left, right = dataset.records[2:4]
    left = replace(
        left,
        values={
            **left.values,
            "Email": "left@example.test",
            "Phone": "",
            "Mobile": "",
        },
    )
    right = replace(
        right,
        values={
            **right.values,
            "Email": "right@example.test",
            "Phone": "",
            "Mobile": "",
        },
    )
    pair_dataset = Dataset((left, right), dataset.source)

    assert generate_candidates(pair_dataset, exact_only_config) == ()


def test_matches_after_approved_normalization(dataset, config) -> None:
    pair = _pair_by_ids(dataset, config, "r01", "r02")

    evidence = {
        item.role_path: item.normalized_matches
        for item in pair.matching_evidence
    }
    assert evidence["email"] == ("ava.johnson@northstar.example",)
    assert evidence["phone"] == ("+14155550101",)
    assert evidence["company"] == ("northstar analytics",)
    assert evidence["website"] == ("northstar.example",)
    assert evidence["address.street"] == ("120 market street",)
    assert evidence["name.full"] == ("ava johnson",)


def test_uses_combinations_of_name_components_and_identity_signals(
    dataset, config
) -> None:
    pair = _pair_by_ids(dataset, config, "r03", "r04")
    evidence = {item.role_path: item for item in pair.matching_evidence}

    assert {"email", "phone", "name.family", "website", "name.full"} <= set(
        evidence
    )
    assert evidence["name.full"].status is ComparisonStatus.FUZZY_MATCH


def test_complete_normalized_name_can_generate_candidate_without_email_or_phone(
    dataset, config
) -> None:
    first, second = dataset.records[:2]
    name_only_records = tuple(
        replace(
            record,
            values={
                **record.values,
                "Email": "",
                "Phone": "",
                "Mobile": "",
            },
        )
        for record in (first, second)
    )
    name_only_dataset = Dataset(
        records=name_only_records,
        source=dataset.source,
    )

    pair = _pair_by_ids(name_only_dataset, config, "r01", "r02")

    name = next(
        item for item in pair.personal_identity_evidence
        if item.role_path == "name.full"
    )
    assert name.normalized_matches == (
        "ava johnson",
    )


def test_fuzzy_name_initial_generates_explainable_candidate(dataset, config) -> None:
    original_left, original_right = dataset.records[:2]
    left = replace(
        original_left,
        values={
            **original_left.values,
            "Email": "left@example.test",
            "Phone": "",
            "Mobile": "",
        },
    )
    right = replace(
        original_right,
        values={
            **original_right.values,
            "First_Name": "A.",
            "Email": "right@example.test",
            "Phone": "",
            "Mobile": "",
        },
    )
    name_dataset = Dataset((left, right), dataset.source)

    pair = _pair_by_ids(name_dataset, config, left.record_id, right.record_id)
    name = next(
        item for item in pair.personal_identity_evidence
        if item.role_path == "name.full"
    )

    assert name.status is ComparisonStatus.FUZZY_MATCH
    assert name.similarity_evidence[0].left_normalized == "ava johnson"
    assert name.similarity_evidence[0].right_normalized == "a johnson"
    assert name.similarity_evidence[0].similarity == 0.9


def test_fuzzy_strategy_uses_configured_source_field_names(dataset) -> None:
    raw = {
        "schema_version": 1,
        "dataset": {
            "label": "custom_contacts",
            "module_name": "Contacts",
            "record_id_field": None,
        },
        "field_roles": {
            "name": {
                "given": ["Given__c"],
                "family": ["Family__c"],
            }
        },
        "role_weights": {"name": 100},
        "phone_region": {"mode": "none"},
        "fuzzy_matching": {
            "enabled": True,
            "threshold": 0.9,
            "role_paths": ["name.full"],
        },
    }
    config = config_from_dict(raw)
    records = Dataset(
        records=(
            Record("a", {"Given__c": "Jonathan", "Family__c": "Smith"}),
            Record("b", {"Given__c": "Jon", "Family__c": "Smith"}),
        ),
        source="synthetic",
    )

    pairs = generate_candidates(records, config)

    assert [(pair.left_record_id, pair.right_record_id) for pair in pairs] == [
        ("a", "b")
    ]
    evidence = next(
        item for item in pairs[0].personal_identity_evidence
        if item.role_path == "name.full"
    )
    assert evidence.similarity_evidence[0].similarity == 0.9


def test_clearly_different_names_do_not_generate_fuzzy_candidate(
    dataset, config
) -> None:
    original_left, original_right = dataset.records[:2]
    left = replace(
        original_left,
        values={
            **original_left.values,
            "First_Name": "Ava",
            "Email": "left@example.test",
            "Phone": "",
            "Mobile": "",
        },
    )
    right = replace(
        original_right,
        values={
            **original_right.values,
            "First_Name": "Eve",
            "Email": "right@example.test",
            "Phone": "",
            "Mobile": "",
        },
    )

    assert generate_candidates(Dataset((left, right), dataset.source), config) == ()


def test_missing_name_values_do_not_fuzzy_match(dataset, config) -> None:
    original_left, original_right = dataset.records[:2]
    left = replace(
        original_left,
        values={
            **original_left.values,
            "First_Name": "",
            "Last_Name": "",
            "Email": "",
            "Phone": "",
            "Mobile": "",
        },
    )
    right = replace(
        original_right,
        values={
            **original_right.values,
            "Email": "",
            "Phone": "",
            "Mobile": "",
        },
    )

    assert generate_candidates(Dataset((left, right), dataset.source), config) == ()


def test_matching_company_and_website_alone_do_not_generate_fuzzy_candidates(
    dataset, config
) -> None:
    original_left, original_right = dataset.records[8:10]
    values_to_clear = ("First_Name", "Last_Name", "Email", "Phone", "Mobile")
    left = replace(
        original_left,
        values={
            **original_left.values,
            **{field: "" for field in values_to_clear},
        },
    )
    right = replace(
        original_right,
        values={
            **original_right.values,
            **{field: "" for field in values_to_clear},
        },
    )

    assert generate_candidates(Dataset((left, right), dataset.source), config) == ()


def test_missing_values_do_not_match_and_are_preserved(dataset, config) -> None:
    pair = _pair_by_ids(dataset, config, "r07", "r08")
    email = next(item for item in pair.comparisons if item.role_path == "email")

    assert email.status is ComparisonStatus.MISSING
    assert email.left_values[0].original == "david.wilson@cedargrove.example"
    assert email.right_values[0].original == ""
    assert email.normalized_matches == ()


def test_two_missing_values_are_not_a_match(dataset, config) -> None:
    first, second = dataset.records[8:10]
    first = replace(first, values={**first.values, "Email": ""})
    second = replace(second, values={**second.values, "Email": ""})

    email = next(
        item
        for item in compare_records(first, second, config)
        if item.role_path == "email"
    )

    assert email.status is ComparisonStatus.MISSING
    assert email.normalized_matches == ()


def test_non_comparable_phone_is_reported_without_blocking_email_candidate(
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
    pair = _pair_by_ids(dataset, no_region_config, "r03", "r04")
    phone = next(item for item in pair.comparisons if item.role_path == "phone")

    assert phone.status is ComparisonStatus.NON_COMPARABLE
    assert {value.reason for value in phone.left_values} == {"region_unresolved"}
    assert phone.right_values[0].normalized == "+14155550112"
    assert any(value.reason == "missing" for value in phone.right_values)
    assert any(item.role_path == "email" for item in pair.personal_identity_evidence)


def test_shared_company_website_and_address_do_not_create_identity_candidate(
    dataset, config
) -> None:
    pairs = _pair_ids(dataset, config)

    assert ("r09", "r10") not in pairs
    assert ("r11", "r12") not in pairs
    assert ("r17", "r18") not in pairs


def test_different_phones_do_not_block_other_matching_identity_evidence(
    dataset, config
) -> None:
    original = dataset.records
    michael, michelle = original[8], original[9]
    modified_michelle = replace(
        michelle,
        values={
            **michelle.values,
            "Email": michael.values["Email"],
        },
    )
    varied_dataset = Dataset(
        records=(*original[:9], modified_michelle, *original[10:]),
        source=dataset.source,
    )

    pair = _pair_by_ids(varied_dataset, config, "r09", "r10")
    phone = next(item for item in pair.comparisons if item.role_path == "phone")

    assert phone.status is ComparisonStatus.DIFFERENT
    assert {value.normalized for value in phone.left_values} != {
        value.normalized for value in phone.right_values
    }
    assert any(item.role_path == "email" for item in pair.personal_identity_evidence)


def test_no_self_pairs_and_pair_order_is_stable(dataset, config) -> None:
    candidates = _pairs(dataset, config)
    reordered = Dataset(
        records=tuple(reversed(dataset.records)),
        source=dataset.source,
    )

    assert all(pair.left_record_id != pair.right_record_id for pair in candidates)
    assert all(pair.left_record_id < pair.right_record_id for pair in candidates)
    assert [
        (pair.left_record_id, pair.right_record_id) for pair in candidates
    ] == sorted(
        (pair.left_record_id, pair.right_record_id) for pair in candidates
    )
    assert [
        (pair.left_record_id, pair.right_record_id)
        for pair in _pairs(reordered, config)
    ] == [
        (pair.left_record_id, pair.right_record_id) for pair in candidates
    ]


def test_duplicate_pair_proposals_are_deduplicated(dataset, config) -> None:
    class DuplicateStrategy:
        def propose_pairs(self, records, current_config):
            return {("r02", "r01"), ("r01", "r02"), ("r01", "r01")}

    candidates = generate_candidates(
        dataset,
        config,
        strategies=(DuplicateStrategy(), DuplicateStrategy()),
    )

    assert [
        (pair.left_record_id, pair.right_record_id) for pair in candidates
    ] == [("r01", "r02")]


def test_expected_candidate_relationships_are_generated(dataset, config) -> None:
    expected_path = ROOT / "tests" / "fixtures" / "expected_duplicate_groups.json"
    expected = json.loads(expected_path.read_text(encoding="utf-8"))
    expected_pairs = {
        tuple(pair) for pair in expected["expected_candidate_relationships"]
    }

    assert _pair_ids(dataset, config) == expected_pairs


def test_shared_company_examples_have_no_strong_identity_evidence(
    dataset, config
) -> None:
    expected_path = ROOT / "tests" / "fixtures" / "expected_duplicate_groups.json"
    expected = json.loads(expected_path.read_text(encoding="utf-8"))
    for left, right in (("r09", "r10"), ("r11", "r12"), ("r17", "r18")):
        comparisons = compare_records(
            next(record for record in dataset.records if record.record_id == left),
            next(record for record in dataset.records if record.record_id == right),
            config,
        )
        assert not any(
            item.personal_identifier and item.status is ComparisonStatus.MATCH
            for item in comparisons
        )
    assert not (
        _pair_ids(dataset, config)
        & {
            tuple(sorted(pair))
            for pair in expected["expected_non_candidate_pairs"]
        }
    )


def test_duplicate_record_ids_are_rejected(dataset, config) -> None:
    duplicated = replace(
        dataset,
        records=(dataset.records[0], dataset.records[0]),
    )

    with pytest.raises(CandidateGenerationError, match="Duplicate record ID"):
        generate_candidates(duplicated, config)


# --- Index-based ExactNormalizedIdentityStrategy -------------------------------

EXACT_ROLES = ("email", "phone", "name.full")



def _lead(config: DedupeConfig, record_id: str, **values: str) -> Record:
    blank = {field: "" for field in config.source_fields()}
    return Record(record_id, {**blank, **values})


def _exact(role: str, records, config: DedupeConfig) -> set[tuple[str, str]]:
    return ExactNormalizedIdentityStrategy(role).propose_pairs(records, config)


def _legacy(role: str, records, config: DedupeConfig) -> set[tuple[str, str]]:
    return LegacyAllPairsExactStrategy(role).propose_pairs(records, config)


def test_same_normalized_email_is_proposed(config) -> None:
    records = (
        _lead(config, "a", Email="Ana.Lopez@Example.test"),
        _lead(config, "b", Email="  ana.lopez@example.TEST "),
        _lead(config, "c", Email="someone.else@example.test"),
    )

    assert _exact("email", records, config) == {("a", "b")}
    assert _exact("phone", records, config) == set()
    assert _exact("name.full", records, config) == set()


def test_same_normalized_phone_is_proposed(config) -> None:
    records = (
        _lead(config, "a", Phone="+1 415 555 0101"),
        _lead(config, "b", Phone="(415) 555-0101", Country="United States"),
        _lead(config, "c", Phone="+1 415 555 0102"),
    )

    assert _exact("phone", records, config) == {("a", "b")}
    assert _exact("email", records, config) == set()


def test_phone_matches_across_phone_and_mobile_fields(config) -> None:
    records = (
        _lead(config, "a", Phone="+14155550101", Mobile="+14155550199"),
        _lead(config, "b", Mobile="+14155550101"),
        _lead(config, "c", Phone="+14155550199"),
    )

    assert _exact("phone", records, config) == {("a", "b"), ("a", "c")}
    assert _exact("phone", records, config) == _legacy("phone", records, config)


def test_same_normalized_full_name_is_proposed(config) -> None:
    records = (
        _lead(config, "a", First_Name="Ana", Last_Name="López"),
        _lead(config, "b", First_Name=" ANA ", Last_Name="lopez"),
        _lead(config, "c", First_Name="Ana", Last_Name="Garcia"),
        _lead(config, "d", First_Name="Ana"),
    )

    assert _exact("name.full", records, config) == {("a", "b")}


def test_missing_identity_values_do_not_generate_candidates(config) -> None:
    records = (
        _lead(config, "a"),
        _lead(config, "b"),
        _lead(config, "c", Company="Shared Co", Website="shared.example.test"),
        _lead(config, "d", Company="Shared Co", Website="shared.example.test"),
        _lead(config, "e", First_Name="Ana"),
        _lead(config, "f", First_Name="Ana"),
    )

    for role in EXACT_ROLES:
        assert _exact(role, records, config) == set()
    assert generate_candidates(Dataset(records, "synthetic"), config) == ()


def test_non_comparable_phone_values_do_not_generate_candidates(config) -> None:
    records = (
        _lead(config, "a", Phone="415-555-0101"),
        _lead(config, "b", Phone="415-555-0101"),
        _lead(config, "c", Phone="12", Country="India"),
        _lead(config, "d", Phone="12", Country="India"),
    )

    assert _exact("phone", records, config) == set()
    assert _exact("phone", records, config) == _legacy("phone", records, config)


def test_records_sharing_a_value_generate_every_unique_pair(config) -> None:
    records = (
        _lead(config, "a", Email="team@example.test"),
        _lead(config, "b", Email="TEAM@example.test"),
        _lead(config, "c", Email="team@example.test"),
        _lead(config, "d", Email="team@example.test"),
        _lead(config, "e", Email="pair@example.test"),
        _lead(config, "f", Email="pair@example.test"),
        _lead(config, "g", Email="alone@example.test"),
    )

    proposed = _exact("email", records, config)

    assert proposed == {
        ("a", "b"), ("a", "c"), ("a", "d"),
        ("b", "c"), ("b", "d"), ("c", "d"),
        ("e", "f"),
    }
    assert len(proposed) == 4 * 3 // 2 + 1


def test_pair_sharing_several_identity_values_is_not_duplicated(config) -> None:
    records = (
        _lead(
            config, "a", First_Name="Ana", Last_Name="Lopez",
            Email="ana@example.test", Phone="+14155550101", Mobile="+14155550101",
        ),
        _lead(
            config, "b", First_Name="ana", Last_Name="LOPEZ",
            Email="ANA@example.test", Phone="+14155550101", Mobile="+14155550101",
        ),
    )

    for role in EXACT_ROLES:
        assert _exact(role, records, config) == {("a", "b")}
    candidates = generate_candidates(Dataset(records, "synthetic"), config)
    assert [(c.left_record_id, c.right_record_id) for c in candidates] == [("a", "b")]


def test_exact_strategy_results_are_deterministic(config) -> None:
    rng = random.Random(7)
    records = _random_leads(config, rng, 60)
    first = [_exact(role, records, config) for role in EXACT_ROLES]
    shuffled = list(records)
    rng.shuffle(shuffled)

    assert [_exact(role, shuffled, config) for role in EXACT_ROLES] == first
    assert [_exact(role, records, config) for role in EXACT_ROLES] == first
    ordered = [
        (c.left_record_id, c.right_record_id)
        for c in generate_candidates(Dataset(tuple(shuffled), "synthetic"), config)
    ]
    assert ordered == sorted(ordered)
    assert ordered == [
        (c.left_record_id, c.right_record_id)
        for c in generate_candidates(Dataset(records, "synthetic"), config)
    ]


def _random_leads(config: DedupeConfig, rng: random.Random, count: int):
    first_names = ["Ana", "ANA", "Ana ", "Jon", "Jonathan", "Zoë", "Zoe", ""]
    last_names = ["Lopez", "López", "LOPEZ", "Smith", "Smyth", ""]
    emails = ["a@example.test", "A@Example.test", " b@example.test", "c@example.test", ""]
    phones = [
        "+1 415 555 0101", "(415) 555-0101", "415-555-0101", "+91 80 4567 8901",
        "080 4567 8901", "00 91 80 4567 8901", "12", "not a phone", "",
    ]
    countries = ["United States", "India", "USA", "Nowhereland", ""]
    return tuple(
        _lead(
            config,
            f"r{index:04d}",
            First_Name=rng.choice(first_names),
            Last_Name=rng.choice(last_names),
            Email=rng.choice(emails),
            Phone=rng.choice(phones),
            Mobile=rng.choice(phones),
            Company=rng.choice(["Acme", "ACME Inc", ""]),
            Country=rng.choice(countries),
        )
        for index in range(count)
    )


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5])
def test_index_strategy_matches_the_legacy_all_pairs_strategy(config, seed) -> None:
    records = _random_leads(config, random.Random(seed), 60)

    for role in EXACT_ROLES:
        assert _exact(role, records, config) == _legacy(role, records, config)


def test_index_strategy_matches_legacy_when_phone_regions_are_unresolved(config) -> None:
    no_region = replace(
        config,
        phone_region=replace(
            config.phone_region, mode="none", region=None, field_role=None,
            country_to_region={},
        ),
    )
    records = _random_leads(config, random.Random(11), 60)

    for role in EXACT_ROLES:
        assert _exact(role, records, no_region) == _legacy(role, records, no_region)


def test_non_identity_roles_never_create_exact_pairs(config) -> None:
    records = _random_leads(config, random.Random(3), 40)

    for role in ("company", "website", "address.city", "name.given", "unknown.role"):
        assert _exact(role, records, config) == set()
        assert _legacy(role, records, config) == set()


def test_default_candidates_are_unchanged_on_the_fixture(dataset, config) -> None:
    legacy_strategies = (
        *(LegacyAllPairsExactStrategy(role) for role in EXACT_ROLES),
        FuzzyNameStrategy(),
    )

    assert generate_candidates(dataset, config) == generate_candidates(
        dataset, config, strategies=legacy_strategies
    )
    for role in EXACT_ROLES:
        assert _exact(role, dataset.records, config) == _legacy(
            role, dataset.records, config
        )


def test_fuzzy_strategy_is_unaffected_by_the_exact_strategy_change(dataset, config) -> None:
    exact_only = replace(
        config, fuzzy_matching=replace(config.fuzzy_matching, enabled=False)
    )
    with_fuzzy = FuzzyNameStrategy().propose_pairs(dataset.records, config)

    assert with_fuzzy  # the fixture contains fuzzy-only name candidates
    assert FuzzyNameStrategy().propose_pairs(dataset.records, exact_only) == set()
    assert {
        (c.left_record_id, c.right_record_id)
        for c in generate_candidates(dataset, config, strategies=(FuzzyNameStrategy(),))
    } == with_fuzzy


def test_index_strategy_with_a_custom_name_only_configuration() -> None:
    raw = {
        "schema_version": 1,
        "dataset": {"label": "custom", "module_name": "Contacts", "record_id_field": None},
        "field_roles": {"name": {"given": ["Given__c"], "family": ["Family__c"]}},
        "role_weights": {"name": 100},
        "phone_region": {"mode": "none"},
    }
    config = config_from_dict(raw)
    records = (
        Record("a", {"Given__c": "Ana", "Family__c": "Lopez"}),
        Record("b", {"Given__c": "ANA", "Family__c": "lopez"}),
        Record("c", {"Given__c": "Ana", "Family__c": "Smith"}),
    )

    assert _exact("name.full", records, config) == {("a", "b")}
    assert _exact("email", records, config) == set()
    assert _exact("name.full", records, config) == _legacy("name.full", records, config)


def test_record_id_validation_still_happens_before_indexing(config) -> None:
    records = (
        _lead(config, "a", Email="x@example.test"),
        _lead(config, "a", Email="x@example.test"),
    )

    with pytest.raises(CandidateGenerationError, match="Duplicate record ID"):
        generate_candidates(Dataset(records, "synthetic"), config)



# --- Equivalence proof against the temporary legacy reference -------------------

@pytest.mark.parametrize("seed", range(100, 125))
def test_exact_pairs_are_identical_to_legacy_across_many_random_datasets(config, seed) -> None:
    rng = random.Random(seed)
    records = _random_leads(config, rng, rng.randint(2, 45))

    for role in EXACT_ROLES:
        assert _exact(role, records, config) == _legacy(role, records, config)


def test_exact_pairs_match_legacy_with_multiple_name_fields_and_values() -> None:
    raw = {
        "schema_version": 1,
        "dataset": {"label": "custom", "module_name": "Contacts", "record_id_field": None},
        "field_roles": {
            "name": {"given": ["Given", "Nick"], "family": ["Family", "Maiden"]},
            "email": ["Email", "Email2"],
            "phone": ["Phone", "Mobile", "Home"],
        },
        "role_weights": {"name": 40, "email": 30, "phone": 30},
        "phone_region": {"mode": "fixed", "region": "US"},
    }
    config = config_from_dict(raw)
    rng = random.Random(42)
    givens, families = ["Ana", "ANA", "Anna", ""], ["Lopez", "López", "Reyes", ""]
    emails = ["a@example.test", "A@EXAMPLE.TEST", "b@example.test", ""]
    phones = ["415-555-0101", "+1 415 555 0101", "(415) 555-0102", "abc", ""]
    records = tuple(
        Record(
            f"c{index:03d}",
            {
                "Given": rng.choice(givens), "Nick": rng.choice(givens),
                "Family": rng.choice(families), "Maiden": rng.choice(families),
                "Email": rng.choice(emails), "Email2": rng.choice(emails),
                "Phone": rng.choice(phones), "Mobile": rng.choice(phones), "Home": rng.choice(phones),
            },
        )
        for index in range(50)
    )

    for role in EXACT_ROLES:
        proposed = _exact(role, records, config)
        assert proposed == _legacy(role, records, config)
        assert proposed  # the data is dense enough that every role finds pairs


def test_generate_candidates_with_default_strategies_equals_legacy_exact_plus_fuzzy(config) -> None:
    records = _random_leads(config, random.Random(77), 40)
    dataset = Dataset(records, "synthetic")
    legacy = (*(LegacyAllPairsExactStrategy(r) for r in EXACT_ROLES), FuzzyNameStrategy())

    assert generate_candidates(dataset, config) == generate_candidates(
        dataset, config, strategies=legacy
    )


def test_production_has_a_single_exact_strategy_implementation() -> None:
    import zoho_dedupe.candidate_matching as module

    source = inspect.getsource(module)
    assert "Legacy" not in source and "AllPairs" not in source
    strategy_source = inspect.getsource(ExactNormalizedIdentityStrategy)
    assert "combinations(records" not in strategy_source
    assert "compare_records" not in strategy_source
    exact_defaults = [
        s for s in module.DEFAULT_STRATEGIES if isinstance(s, ExactNormalizedIdentityStrategy)
    ]
    assert [s.role_path for s in exact_defaults] == list(EXACT_ROLES)
    assert not any(type(s).__name__.startswith("Legacy") for s in module.DEFAULT_STRATEGIES)
