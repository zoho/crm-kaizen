from __future__ import annotations

import json
import random
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

import zoho_dedupe.candidate_matching as cm
from zoho_dedupe.candidate_matching import (
    DEFAULT_STRATEGIES,
    ExactNormalizedIdentityStrategy,
    FuzzyNameStrategy,
    generate_candidates,
)
from zoho_dedupe.config import ConfigError, DedupeConfig, ResourceLimits, config_from_dict, load_config
from zoho_dedupe.inputs import Dataset, Record
from zoho_dedupe.normalization import normalize_email, normalize_text
from zoho_dedupe.pipeline import main as pipeline_main
from zoho_dedupe.pipeline import run_pipeline
from zoho_dedupe.resource_limits import EXIT_CODE_RESOURCE_LIMIT, ResourceLimitError
from zoho_dedupe.workload import estimate_workload, fuzzy_comparison_count, preflight

from test_candidate_matching import _random_leads  # synthetic generator shared with the Phase 28 tests

ROOT = Path(__file__).parents[1]
EXAMPLE = ROOT / "config.example.json"
FIXTURE = ROOT / "tests" / "fixtures" / "leads_synthetic.csv"

# Distinctive values: if any appears in an error message, personal data leaked.
SECRET_NAME, SECRET_FAMILY = "Zebediah", "Quillfeather"
SECRET_EMAIL, SECRET_PHONE, SECRET_COMPANY = "zeb.quill@secret-example.test", "+14155550177", "Secret Holdings"
SECRETS = (SECRET_NAME, SECRET_FAMILY, SECRET_EMAIL, SECRET_PHONE, SECRET_COMPANY, "secret-example")


@pytest.fixture
def config() -> DedupeConfig:
    return load_config(EXAMPLE)


def limited(config: DedupeConfig, **limits: int) -> DedupeConfig:
    return replace(config, resource_limits=replace(config.resource_limits, **limits))


def word(value: int) -> str:
    letters = []
    for _ in range(5):
        value, remainder = divmod(value, 26)
        letters.append(chr(97 + remainder))
    return "".join(reversed(letters)).capitalize()


def lead(config: DedupeConfig, record_id: str, **values: str) -> Record:
    base = {field: "" for field in config.source_fields()}
    return Record(record_id, {**base, **values})


def unique_leads(config: DedupeConfig, count: int, start: int = 0) -> list[Record]:
    """Records that share no identity value and have clearly different names (no candidates at all)."""
    return [
        lead(
            config, f"u{index:04d}",
            First_Name=word((index + start) * 7919 + 11), Last_Name=word((index + start) * 104729 + 5),
            Email=f"unique{index + start}@example.test", Phone=f"+1415555{(index + start) % 10000:04d}",
        )
        for index in range(count)
    ]


def dataset(records) -> Dataset:
    return Dataset(tuple(records), "synthetic")


# --- configuration -------------------------------------------------------------------

def test_defaults_apply_when_the_section_is_missing_from_existing_configs() -> None:
    limits = load_config(ROOT / "config.example.json").resource_limits

    assert limits == ResourceLimits(2000, 2_000_000, 50, 2000, 256)
    assert (limits.max_input_records, limits.max_fuzzy_comparisons, limits.max_bucket_size,
            limits.max_candidate_pairs, limits.max_fuzzy_name_length) == (2000, 2_000_000, 50, 2000, 256)


def test_limits_can_be_configured_and_partial_sections_keep_the_other_defaults() -> None:
    raw = json.loads(EXAMPLE.read_text())

    full = config_from_dict({**raw, "resource_limits": {
        "max_input_records": 10, "max_fuzzy_comparisons": 20, "max_bucket_size": 3,
        "max_candidate_pairs": 4, "max_fuzzy_name_length": 5}}).resource_limits
    partial = config_from_dict({**raw, "resource_limits": {"max_bucket_size": 7}}).resource_limits

    assert full == ResourceLimits(10, 20, 3, 4, 5)
    assert partial == ResourceLimits(max_bucket_size=7)


@pytest.mark.parametrize("name", list(ResourceLimits.__dataclass_fields__))
@pytest.mark.parametrize("bad", [0, -1, 1.5, "10", True, False, None, [1]])
def test_invalid_limit_values_are_rejected(name: str, bad) -> None:
    raw = json.loads(EXAMPLE.read_text())

    with pytest.raises(ConfigError, match=name):
        config_from_dict({**raw, "resource_limits": {name: bad}})


@pytest.mark.parametrize("section", ["limits", [], 5, ["max_bucket_size"]])
def test_resource_limits_must_be_an_object(section) -> None:
    raw = json.loads(EXAMPLE.read_text())

    with pytest.raises(ConfigError, match="resource_limits"):
        config_from_dict({**raw, "resource_limits": section})


def test_unknown_limit_keys_are_rejected_and_limits_are_validated_when_constructed_directly() -> None:
    raw = json.loads(EXAMPLE.read_text())

    with pytest.raises(ConfigError, match="unknown keys"):
        config_from_dict({**raw, "resource_limits": {"max_everything": 5}})
    with pytest.raises(ConfigError):
        ResourceLimits(max_bucket_size=0)
    with pytest.raises(ConfigError):
        replace(ResourceLimits(), max_candidate_pairs=-3)


# --- each limit: at the threshold passes, one over fails -----------------------------

def test_max_input_records(config) -> None:
    capped = limited(config, max_input_records=6)

    assert generate_candidates(dataset(unique_leads(config, 6)), capped) == ()
    with pytest.raises(ResourceLimitError) as caught:
        generate_candidates(dataset(unique_leads(config, 7)), capped)
    assert (caught.value.limit_name, caught.value.limit, caught.value.observed) == ("max_input_records", 6, 7)


def test_max_fuzzy_comparisons(config) -> None:
    capped = limited(config, max_fuzzy_comparisons=45)  # 10 records -> exactly 45 comparisons

    assert generate_candidates(dataset(unique_leads(config, 10)), capped) == ()
    with pytest.raises(ResourceLimitError) as caught:
        generate_candidates(dataset(unique_leads(config, 11)), capped)  # 55 comparisons
    assert (caught.value.limit_name, caught.value.observed) == ("max_fuzzy_comparisons", 55)


def test_fuzzy_comparison_limit_applies_only_when_fuzzy_matching_runs(config) -> None:
    capped = limited(config, max_fuzzy_comparisons=1)
    records = dataset(unique_leads(config, 11))
    fuzzy_off = replace(capped, fuzzy_matching=replace(capped.fuzzy_matching, enabled=False))
    exact_only = tuple(s for s in DEFAULT_STRATEGIES if isinstance(s, ExactNormalizedIdentityStrategy))

    assert generate_candidates(records, fuzzy_off) == ()
    assert generate_candidates(records, capped, strategies=exact_only) == ()
    with pytest.raises(ResourceLimitError):
        generate_candidates(records, capped)


def test_default_fuzzy_comparison_limit_matches_the_two_thousand_record_boundary(config) -> None:
    assert fuzzy_comparison_count(2000, config, DEFAULT_STRATEGIES) == 1_999_000 <= config.resource_limits.max_fuzzy_comparisons
    assert fuzzy_comparison_count(2001, config, DEFAULT_STRATEGIES) == 2_001_000 > config.resource_limits.max_fuzzy_comparisons


@pytest.mark.parametrize(
    ("role", "values"),
    [
        ("email", {"Email": "shared@example.test"}),
        ("phone", {"Phone": "+14155550101"}),
        ("name.full", {"First_Name": "Ana", "Last_Name": "Lopez"}),
    ],
)
def test_max_bucket_size_for_every_exact_role(config, role, values) -> None:
    capped = limited(config, max_bucket_size=5)

    def bucket(size: int):
        return dataset(lead(config, f"b{i}", **values) for i in range(size))

    assert len(generate_candidates(bucket(5), capped)) == 10
    with pytest.raises(ResourceLimitError) as caught:
        generate_candidates(bucket(6), capped)
    assert (caught.value.limit_name, caught.value.limit, caught.value.observed) == ("max_bucket_size", 5, 6)
    assert f"'{role}'" in str(caught.value)


def test_bucket_size_counts_phone_and_mobile_together(config) -> None:
    capped = limited(config, max_bucket_size=3)
    records = [lead(config, "a", Phone="+14155550101"), lead(config, "b", Mobile="+14155550101"),
               lead(config, "c", Phone="+14155550101"), lead(config, "d", Mobile="+14155550101")]

    with pytest.raises(ResourceLimitError) as caught:
        generate_candidates(dataset(records), capped)
    assert caught.value.observed == 4
    assert len(generate_candidates(dataset(records[:3]), capped)) == 3


def _two_email_buckets(config) -> list[Record]:
    """Two separate groups of 4 records (6 pairs each): 12 distinct pairs, largest group implies only 6."""
    return [
        lead(config, f"g{group}{i}", Email=f"group{group}@example.test",
             First_Name=word(group * 31 + i * 7 + 3), Last_Name=word(group * 17 + i * 13 + 9))
        for group in range(2) for i in range(4)
    ]


def test_max_candidate_pairs_is_enforced_on_the_distinct_total_during_generation(config) -> None:
    records = dataset(_two_email_buckets(config))

    assert len(generate_candidates(records, limited(config, max_candidate_pairs=12))) == 12
    with pytest.raises(ResourceLimitError) as caught:
        generate_candidates(records, limited(config, max_candidate_pairs=11))
    assert (caught.value.limit_name, caught.value.limit) == ("max_candidate_pairs", 11)
    assert caught.value.observed_is_lower_bound and caught.value.observed >= 12
    assert "at least" in str(caught.value)
    # The preflight alone cannot know this: the largest single group only implies 6 pairs.
    assert estimate_workload(records, config, DEFAULT_STRATEGIES).exact_pair_lower_bound == 6


def test_max_candidate_pairs_fails_in_the_preflight_when_one_group_already_exceeds_it(config) -> None:
    records = dataset(lead(config, f"s{i}", Email="same@example.test") for i in range(5))  # 10 pairs

    assert len(generate_candidates(records, limited(config, max_candidate_pairs=10))) == 10
    with pytest.raises(ResourceLimitError) as caught:
        preflight(records, limited(config, max_candidate_pairs=9), DEFAULT_STRATEGIES)
    assert caught.value.observed == 10 and caught.value.observed_is_lower_bound


def test_max_fuzzy_name_length_counts_only_the_names_fuzzy_matching_compares(config) -> None:
    capped = limited(config, max_fuzzy_name_length=20)

    def person(family_length: int) -> list[Record]:
        return [lead(config, "p", First_Name="a" * 9, Last_Name="b" * family_length)]

    assert generate_candidates(dataset(person(10)), capped) == ()  # "aaaaaaaaa bbbbbbbbbb" is 20 characters
    with pytest.raises(ResourceLimitError) as caught:
        generate_candidates(dataset(person(11)), capped)  # 21 characters
    assert (caught.value.limit_name, caught.value.limit, caught.value.observed) == ("max_fuzzy_name_length", 20, 21)

    # Long values in unrelated CRM fields are not subject to the name limit.
    unrelated = [lead(config, "q", First_Name="Ana", Last_Name="Lopez", Company="C" * 10_000,
                      Website="w" * 10_000, Street="s" * 10_000, City="c" * 10_000)]
    assert generate_candidates(dataset(unrelated), capped) == ()


def test_name_length_limit_is_not_enforced_when_fuzzy_matching_is_not_used(config) -> None:
    capped = limited(config, max_fuzzy_name_length=5)
    long_name = [lead(config, "p", First_Name="Alexander", Last_Name="Montgomery")]
    fuzzy_off = replace(capped, fuzzy_matching=replace(capped.fuzzy_matching, enabled=False))
    exact_only = tuple(s for s in DEFAULT_STRATEGIES if isinstance(s, ExactNormalizedIdentityStrategy))

    assert generate_candidates(dataset(long_name), fuzzy_off) == ()
    assert generate_candidates(dataset(long_name), capped, strategies=exact_only) == ()
    with pytest.raises(ResourceLimitError):
        generate_candidates(dataset(long_name), capped)


def test_checks_run_cheapest_first_so_an_oversized_input_never_builds_an_index(config, monkeypatch) -> None:
    import zoho_dedupe.workload as workload

    def forbidden(*args, **kwargs):
        raise AssertionError("an index was built for an over-limit input")

    monkeypatch.setattr(workload, "_identity_key_extractors", forbidden)
    monkeypatch.setattr(workload, "_complete_names", forbidden)

    with pytest.raises(ResourceLimitError) as caught:
        preflight(dataset(unique_leads(config, 8)), limited(config, max_input_records=7), DEFAULT_STRATEGIES)
    assert caught.value.limit_name == "max_input_records"


# --- pairs proposed more than once ---------------------------------------------------

def test_a_pair_found_by_several_strategies_counts_once(config) -> None:
    same = dict(First_Name="Ana", Last_Name="Lopez", Email="ana@example.test", Phone="+14155550101")
    records = dataset(lead(config, f"t{i}", **same) for i in range(3))
    estimate = estimate_workload(records, config, DEFAULT_STRATEGIES)

    assert estimate.exact_pair_upper_bound == 9  # 3 pairs found through each of three roles
    assert len(generate_candidates(records, limited(config, max_candidate_pairs=3))) == 3
    with pytest.raises(ResourceLimitError):
        generate_candidates(records, limited(config, max_candidate_pairs=2))


def test_duplicate_proposals_from_custom_strategies_count_once(config) -> None:
    class Repeats:
        def propose_pairs(self, records, current_config):
            return {("t0", "t1"), ("t1", "t0"), ("t0", "t1")}

    records = dataset(lead(config, f"t{i}", Email="same@example.test") for i in range(2))
    capped = limited(config, max_candidate_pairs=1)

    assert len(generate_candidates(records, capped, strategies=(Repeats(), Repeats(), Repeats()))) == 1


# --- the preflight measures what generation actually does ----------------------------

@pytest.mark.parametrize("seed", [1, 2, 3, 4])
def test_preflight_counts_match_actual_generation(config, seed) -> None:
    records = _random_leads(config, random.Random(seed), 45)
    estimate = estimate_workload(dataset(records), config, DEFAULT_STRATEGIES)

    calls = []
    original = cm.compare_records
    cm.compare_records = lambda left, right, current: (calls.append(1), original(left, right, current))[1]
    try:
        FuzzyNameStrategy().propose_pairs(records, config)
    finally:
        cm.compare_records = original
    actual = {role: ExactNormalizedIdentityStrategy(role).propose_pairs(records, config)
              for role in ("email", "phone", "name.full")}
    distinct = set().union(*actual.values())
    emails = Counter(normalize_email(r.values["Email"]) for r in records if normalize_email(r.values["Email"]))
    names = Counter(
        f"{normalize_text(r.values['First_Name'])} {normalize_text(r.values['Last_Name'])}"
        for r in records if normalize_text(r.values["First_Name"]) and normalize_text(r.values["Last_Name"])
    )

    assert estimate.records == 45
    assert estimate.fuzzy_comparisons == len(calls) == 45 * 44 // 2
    assert estimate.max_bucket_size_by_role["email"] == max(emails.values())
    assert estimate.max_bucket_size_by_role["name.full"] == max(names.values())
    # Single-field roles are counted exactly; phone spans Phone and Mobile, so it can only over-count.
    assert sum(n * (n - 1) // 2 for n in emails.values()) == len(actual["email"])
    assert sum(n * (n - 1) // 2 for n in names.values()) == len(actual["name.full"])
    assert estimate.exact_pair_upper_bound >= sum(len(pairs) for pairs in actual.values()) >= len(distinct)
    assert estimate.exact_pair_lower_bound <= len(distinct)
    assert estimate.max_fuzzy_name_length == max(len(n) for n in names)


def test_estimate_creates_no_pairs_and_makes_no_comparisons(config, monkeypatch) -> None:
    def forbidden(*args, **kwargs):
        raise AssertionError("pairs were generated or compared during the preflight")

    monkeypatch.setattr(cm, "compare_records", forbidden)
    monkeypatch.setattr(ExactNormalizedIdentityStrategy, "propose_pairs", forbidden)
    monkeypatch.setattr(FuzzyNameStrategy, "propose_pairs", forbidden)

    estimate = estimate_workload(dataset(_random_leads(config, random.Random(9), 30)), config, DEFAULT_STRATEGIES)

    assert estimate.records == 30 and estimate.fuzzy_comparisons == 435


# --- no output and no personal data after a limit error ------------------------------

def _config_file(tmp_path: Path, **limits: int) -> Path:
    raw = json.loads(EXAMPLE.read_text())
    raw["resource_limits"] = limits
    path = tmp_path / "limited.json"
    path.write_text(json.dumps(raw))
    return path


def test_pipeline_aborts_without_writing_anything(tmp_path) -> None:
    configuration = _config_file(tmp_path, max_candidate_pairs=1)
    new_output = tmp_path / "does-not-exist-yet" / "reports"
    existing_output = tmp_path / "existing"
    existing_output.mkdir()
    (existing_output / "keep.txt").write_text("unrelated")

    for target in (new_output, existing_output):
        with pytest.raises(ResourceLimitError):
            run_pipeline(FIXTURE, configuration, target, include_grouping=True)

    assert not new_output.exists() and not new_output.parent.exists()
    assert sorted(p.name for p in existing_output.iterdir()) == ["keep.txt"]


def test_pipeline_command_returns_a_distinct_exit_code(tmp_path, capsys) -> None:
    configuration = _config_file(tmp_path, max_input_records=5)
    output = tmp_path / "reports"

    code = pipeline_main([str(FIXTURE), str(configuration), str(output)])

    captured = capsys.readouterr()
    assert code == EXIT_CODE_RESOURCE_LIMIT == 3 and code not in (0, 1, 2)
    assert captured.out == ""  # no success summary
    assert "max_input_records" in captured.err and "no reports written" in captured.err
    assert not output.exists()


def test_a_successful_run_under_the_limits_is_unchanged(tmp_path, capsys) -> None:
    configuration = _config_file(tmp_path, max_input_records=20, max_candidate_pairs=100)

    code = pipeline_main([str(FIXTURE), str(configuration), str(tmp_path / "reports")])

    assert code == 0
    assert json.loads(capsys.readouterr().out)["candidate_pairs_generated"] == 7
    assert (tmp_path / "reports" / "report.json").exists()


def test_crm_command_aborts_without_reports_and_without_personal_data(tmp_path, capsys) -> None:
    from test_crm import CLI_ENV, FakeTransport, _cli_leads_response, _token
    from zoho_dedupe.crm.__main__ import main as crm_main

    output = tmp_path / "review"
    code = crm_main(
        ["--output", str(output), "--config", str(_config_file(tmp_path, max_input_records=2)), "--provenance"],
        transport=FakeTransport(_token(), _cli_leads_response()), env=CLI_ENV,
    )

    captured = capsys.readouterr()
    assert code == EXIT_CODE_RESOURCE_LIMIT
    assert captured.out == "" and "max_input_records" in captured.err
    assert not output.exists()  # no reports, no provenance file, no empty directory
    for forbidden in ("ann@x.example", "Ann", "Lee", "5000000000001", "415"):
        assert forbidden.lower() not in (captured.out + captured.err).lower()


def test_evaluation_command_aborts_with_the_distinct_exit_code(tmp_path, capsys) -> None:
    from zoho_dedupe.evaluation import main as evaluation_main

    output = tmp_path / "evaluation"
    code = evaluation_main(["--config", str(_config_file(tmp_path, max_input_records=5)), "--output", str(output)])

    assert code == EXIT_CODE_RESOURCE_LIMIT
    assert capsys.readouterr().out == "" and not output.exists()


@pytest.mark.parametrize("limit", ["max_input_records", "max_fuzzy_comparisons", "max_bucket_size",
                                   "max_candidate_pairs", "max_fuzzy_name_length"])
def test_error_messages_never_contain_record_values(config, limit) -> None:
    person = dict(First_Name=SECRET_NAME, Last_Name=SECRET_FAMILY, Email=SECRET_EMAIL,
                  Phone=SECRET_PHONE, Company=SECRET_COMPANY)
    records = dataset(lead(config, f"id-{i}", **person) for i in range(4))
    caps = {"max_input_records": 3, "max_fuzzy_comparisons": 5, "max_bucket_size": 3,
            "max_candidate_pairs": 5, "max_fuzzy_name_length": 10}

    with pytest.raises(ResourceLimitError) as caught:
        generate_candidates(records, limited(config, **{limit: caps[limit]}))

    message = str(caught.value)
    assert caught.value.limit_name == limit and f"resource_limits.{limit}" in message
    assert str(caps[limit]) in message and str(caught.value.observed) in message
    for secret in (*SECRETS, "id-0", "id-3"):
        assert secret.lower() not in message.lower(), secret


def test_resource_limit_errors_are_not_mistaken_for_input_or_config_errors() -> None:
    assert issubclass(ResourceLimitError, RuntimeError)
    assert not issubclass(ResourceLimitError, ValueError)  # InputValidationError and ConfigError are ValueErrors


# --- existing behaviour is unchanged -------------------------------------------------

@pytest.mark.parametrize("seed", [1, 2, 3])
def test_generous_limits_give_exactly_the_same_candidates_as_the_defaults(config, seed) -> None:
    records = dataset(_random_leads(config, random.Random(seed), 60))
    generous = limited(config, max_input_records=10**9, max_fuzzy_comparisons=10**12, max_bucket_size=10**9,
                       max_candidate_pairs=10**9, max_fuzzy_name_length=10**9)
    default_ok = limited(config, max_candidate_pairs=10**9, max_bucket_size=10**9)  # random data is dense

    assert generate_candidates(records, generous) == generate_candidates(records, default_ok)


def test_the_fixture_dataset_is_within_the_default_limits(config) -> None:
    from zoho_dedupe.inputs import load_csv

    fixture = load_csv(FIXTURE, config)

    assert len(generate_candidates(fixture, config)) == 7
    estimate = preflight(fixture, config, DEFAULT_STRATEGIES)
    assert estimate.records == 20 and estimate.fuzzy_comparisons == 190
