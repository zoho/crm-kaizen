from __future__ import annotations

from pathlib import Path

import pytest

from zoho_dedupe.candidate_matching import (
    ComparisonStatus,
    compare_records,
    generate_candidates,
)
from zoho_dedupe.config import config_from_dict, load_config
from zoho_dedupe.countries import canonical_country_code, canonical_subdivision_code
from zoho_dedupe.inputs import Dataset, Record
from zoho_dedupe.normalization import (
    normalize_address_component,
    normalize_city,
    normalize_company,
    normalize_email,
    normalize_phone,
    normalize_state,
    normalize_text,
    normalize_website,
)

ROOT = Path(__file__).parents[1]


@pytest.fixture
def config():
    return load_config(ROOT / "config.example.json")


def test_text_normalization_handles_case_punctuation_and_diacritics() -> None:
    assert normalize_text("  O’Connor, José  ") == "oconnor jose"
    assert normalize_text(" \t ") is None
    assert normalize_text(None) is None


def test_email_normalization_is_case_insensitive() -> None:
    assert normalize_email("  Ava.Johnson@Example.COM ") == (
        "ava.johnson@example.com"
    )
    assert normalize_email("") is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Northstar Analytics Inc.", "northstar analytics"),
        ("Aster Digital Pvt Ltd", "aster digital"),
        ("Aster Digital Private Limited", "aster digital"),
    ],
)
def test_company_normalization_removes_common_legal_suffixes(
    value: str, expected: str
) -> None:
    assert normalize_company(value) == expected


def test_website_normalization_removes_scheme_www_and_trailing_slash() -> None:
    assert normalize_website("https://www.northstar.example/") == "northstar.example"
    assert normalize_website("www.northstar.example") == "northstar.example"


def test_address_component_expands_common_abbreviations() -> None:
    assert normalize_address_component("18 W. 21st St.") == (
        "18 west 21st street"
    )


@pytest.mark.parametrize(
    ("country", "expected"),
    [
        ("US", "US"),
        ("USA", "US"),
        ("U.S.A.", "US"),
        ("United States", "US"),
        ("United States of America", "US"),
        ("GBR", "GB"),
        ("UK", "GB"),
        ("India", "IN"),
        ("IND", "IN"),
    ],
)
def test_country_names_and_iso_codes_canonicalize(
    country: str, expected: str
) -> None:
    assert canonical_country_code(country) == expected


def test_country_field_mapping_resolves_local_phone_region(config) -> None:
    us_phone = normalize_phone(
        "4155550101",
        config,
        {"Country": "United States of America"},
    )
    india_phone = normalize_phone(
        "9000022001",
        config,
        {"Country": "IND"},
    )

    assert us_phone.comparable is True
    assert us_phone.value == "+14155550101"
    assert us_phone.region == "US"
    assert india_phone.comparable is True
    assert india_phone.value == "+919000022001"
    assert india_phone.region == "IN"


def test_international_phone_needs_no_default_region(config) -> None:
    result = normalize_phone("+91 90000 22001", config, {})

    assert result.comparable is True
    assert result.value == "+919000022001"
    assert result.region == "IN"


def test_00_international_prefix_needs_no_default_region(config) -> None:
    result = normalize_phone("0091 90000 22001", config, {})

    assert result.comparable is True
    assert result.value == "+919000022001"


def test_unresolved_local_phone_is_non_comparable(config) -> None:
    result = normalize_phone("4155550101", config, {"Country": "Atlantis"})

    assert result.comparable is False
    assert result.value is None
    assert result.reason == "region_unresolved"


def test_local_phone_without_region_is_non_comparable() -> None:
    raw = {
        "schema_version": 1,
        "dataset": {
            "label": "no-region",
            "module_name": "Leads",
            "record_id_field": None,
        },
        "field_roles": {
            "name": {"given": ["First_Name"], "family": ["Last_Name"]},
            "email": ["Email"],
            "phone": ["Phone"],
            "company": ["Company"],
            "website": ["Website"],
            "address": {"country": ["Country"]},
        },
        "role_weights": {
            "name": 30,
            "email": 30,
            "phone": 30,
            "company": 3,
            "website": 2,
            "address": 5,
        },
        "phone_region": {"mode": "none"},
    }
    config = config_from_dict(raw)

    result = normalize_phone("4155550101", config, {})

    assert result.comparable is False
    assert result.reason == "region_unresolved"


def test_fixed_region_overrides_country_field_mapping() -> None:
    raw = {
        "schema_version": 1,
        "dataset": {
            "label": "fixed-region",
            "module_name": None,
            "record_id_field": None,
        },
        "field_roles": {
            "name": {"given": ["First_Name"], "family": ["Last_Name"]},
            "email": ["Email"],
            "phone": ["Phone"],
            "company": ["Company"],
            "website": ["Website"],
            "address": {"country": ["Country"]},
        },
        "role_weights": {
            "name": 30,
            "email": 30,
            "phone": 30,
            "company": 3,
            "website": 2,
            "address": 5,
        },
        "phone_region": {"mode": "fixed", "region": "US"},
    }
    config = config_from_dict(raw)

    result = normalize_phone("4155550101", config, {"Country": "India"})

    assert result.comparable is True
    assert result.value == "+14155550101"
    assert result.region == "US"


def test_impossible_phone_is_reported_non_comparable(config) -> None:
    result = normalize_phone("123", config, {"Country": "USA"})

    assert result.comparable is False
    assert result.reason == "impossible_phone_number"



# ----------------------------------------------------------------------------- CamelCase company names


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("BrightPath Systems", "bright path systems"),
        ("Bright Path Systems", "bright path systems"),
        ("NorthstarAnalytics", "northstar analytics"),
        ("BrightPath Systems Inc.", "bright path systems"),
        ("NorthstarAnalytics Pvt Ltd", "northstar analytics"),
        ("ÉcoleCentrale", "ecole centrale"),
        ("  BrightPath   Systems ", "bright path systems"),
    ],
)
def test_camel_case_company_names_split_before_normalization(value: str, expected: str) -> None:
    assert normalize_company(value) == expected


def test_camel_case_and_spaced_company_names_are_equivalent_but_singular_is_not_plural() -> None:
    assert normalize_company("BrightPath Systems") == normalize_company("Bright Path Systems")
    assert normalize_company("BrightPath Systems") != normalize_company("Bright Path System")
    assert normalize_company("BrightPath Systems") != normalize_company("BrightPath")


@pytest.mark.parametrize("value", ["ACME", "IBM Corp", "eBay", "iPhone Labs", "McDonald", "brightpath", "Acme-Corp"])
def test_company_names_without_a_clear_camel_case_boundary_are_not_split(value: str) -> None:
    assert normalize_company(value) == normalize_text(value).removesuffix(" corp")


def test_company_normalization_keeps_empty_and_missing_values_empty() -> None:
    assert normalize_company(None) is None
    assert normalize_company("   ") is None
    assert normalize_company("Inc.") is None


# ----------------------------------------------------------------------------- country-aware state and city


@pytest.mark.parametrize(
    ("country", "value", "expected"),
    [
        ("US", "California", "US-CA"),
        ("US", "CA", "US-CA"),
        ("US", " ca ", "US-CA"),
        ("US", "New York", "US-NY"),
        ("US", "NY", "US-NY"),
        ("US", "new   york", "US-NY"),
        ("IN", "Karnataka", "IN-KA"),
        ("IN", "KA", "IN-KA"),
        ("IN", "Tamil Nadu", "IN-TN"),
        ("IN", "TN", "IN-TN"),
        ("IN", "Tamil Nādu", "IN-TN"),
    ],
)
def test_state_names_and_abbreviations_resolve_to_one_code(country: str, value: str, expected: str) -> None:
    assert normalize_state(value, country) == expected


def test_state_resolution_is_country_specific_and_never_infers_the_country() -> None:
    assert normalize_state("CA", "IN") == "ca"       # CA is a US abbreviation, not an Indian one
    assert normalize_state("KA", "US") == "ka"
    assert normalize_state("CA", None) == "ca"
    assert normalize_state("California", None) == "california"
    assert canonical_subdivision_code("ca", None) is None


@pytest.mark.parametrize("country", ["US", "IN", None])
def test_unknown_states_fall_back_to_text_normalization(country: str | None) -> None:
    assert normalize_state("Atlantis", country) == "atlantis"
    assert normalize_state("  Nowhere-Land ", country) == "nowhere land"
    assert normalize_state("", country) is None
    assert normalize_state(None, country) is None


def test_state_lookup_is_deterministic_and_idempotent_over_repeated_calls() -> None:
    first = [normalize_state(v, "US") for v in ("California", "CA", "New York", "NY")]
    assert first == [normalize_state(v, "US") for v in ("California", "CA", "New York", "NY")]
    assert first == ["US-CA", "US-CA", "US-NY", "US-NY"]


@pytest.mark.parametrize("value", ["Bangalore", "Bengaluru", " BANGALORE ", "bengaluru"])
def test_bengaluru_and_bangalore_are_equivalent_in_india(value: str) -> None:
    assert normalize_city(value, "IN") == "bengaluru"


def test_city_aliases_apply_only_in_the_alias_country_and_only_to_listed_cities() -> None:
    assert normalize_city("Bangalore", "US") == "bangalore"
    assert normalize_city("Bangalore", None) == "bangalore"
    assert normalize_city("Bengaluru", None) == "bengaluru"
    assert normalize_city("Pune", "IN") == "pune"
    assert normalize_city("San José", "US") == "san jose"
    assert normalize_city("", "IN") is None
    assert normalize_city(None, "IN") is None


# ----------------------------------------------------------------------------- integration with comparison evidence


def _record(record_id: str, **values: str) -> Record:
    base = {field: "" for field in ("First_Name", "Last_Name", "Company", "Email", "Phone", "Mobile", "Website",
                                    "Street", "City", "State", "Zip_Code", "Country")}
    base.update(values)
    return Record(record_id, base)


def _comparison(left: Record, right: Record, config, role_path: str):
    return next(c for c in compare_records(left, right, config) if c.role_path == role_path)


def test_state_equivalence_uses_each_records_own_country(config) -> None:
    us_long = _record("a", State="California", Country="United States")
    us_short = _record("b", State="CA", Country="USA")
    assert _comparison(us_long, us_short, config, "address.state").status is ComparisonStatus.MATCH

    in_record = _record("c", State="CA", Country="India")  # not a recognised Indian state
    comparison = _comparison(us_short, in_record, config, "address.state")
    assert comparison.status is ComparisonStatus.DIFFERENT
    assert [v.normalized for v in comparison.left_values] == ["US-CA"]
    assert [v.normalized for v in comparison.right_values] == ["ca"]


def test_a_record_without_a_country_uses_ordinary_text_normalization(config) -> None:
    with_country = _record("a", State="California", Country="United States")
    without_country = _record("b", State="CA", Country="")
    unknown_country = _record("c", State="CA", Country="Nowhereland")
    assert _comparison(with_country, without_country, config, "address.state").status is ComparisonStatus.DIFFERENT
    assert _comparison(with_country, unknown_country, config, "address.state").status is ComparisonStatus.DIFFERENT
    same_text = _record("d", State="CA", Country="")
    assert _comparison(without_country, same_text, config, "address.state").status is ComparisonStatus.MATCH


def test_indian_state_and_city_equivalence_in_comparison_evidence(config) -> None:
    left = _record("a", City="Bangalore", State="Karnataka", Country="India")
    right = _record("b", City="Bengaluru", State="KA", Country="IN")
    assert _comparison(left, right, config, "address.city").status is ComparisonStatus.MATCH
    assert _comparison(left, right, config, "address.state").status is ComparisonStatus.MATCH
    us_city = _record("c", City="Bangalore", Country="United States")
    assert _comparison(left, us_city, config, "address.city").status is ComparisonStatus.DIFFERENT


def test_original_values_are_preserved_in_comparison_evidence(config) -> None:
    left = _record("a", Company="BrightPath Systems", City="Bangalore", State="Karnataka", Country="India")
    right = _record("b", Company="Bright Path Systems", City="Bengaluru", State="KA", Country="India")
    by_role = {c.role_path: c for c in compare_records(left, right, config)}
    assert by_role["address.state"].left_values[0].original == "Karnataka"
    assert by_role["address.state"].left_values[0].normalized == "IN-KA"
    assert by_role["address.state"].right_values[0].original == "KA"
    assert by_role["address.city"].left_values[0].original == "Bangalore"
    assert by_role["address.city"].left_values[0].normalized == "bengaluru"
    assert by_role["company"].left_values[0].original == "BrightPath Systems"
    assert by_role["company"].left_values[0].normalized == "bright path systems"
    assert by_role["company"].status is ComparisonStatus.MATCH
    assert left.values["State"] == "Karnataka"  # the source record is never rewritten


def test_a_configuration_without_a_country_field_falls_back_to_text_normalization() -> None:
    no_country = config_from_dict(
        {
            "schema_version": 1,
            "dataset": {"label": "t"},
            "field_roles": {"name": {"given": ["F"], "family": ["L"]}, "address": {"state": ["State"]}},
            "role_weights": {"name": 80, "address": 20},
            "phone_region": {"mode": "none"},
        }
    )
    left = Record("a", {"F": "Ana", "L": "Lopez", "State": "California"})
    right = Record("b", {"F": "Ana", "L": "Lopez", "State": "CA"})
    assert _comparison(left, right, no_country, "address.state").status is ComparisonStatus.DIFFERENT


def test_equivalent_geography_and_company_never_create_candidate_pairs(config) -> None:
    records = [
        _record("a", First_Name="Ana", Last_Name="Lopez", Company="BrightPath Systems", City="Bangalore",
                State="Karnataka", Country="India", Website="brightpath.test"),
        _record("b", First_Name="Raj", Last_Name="Patel", Company="Bright Path Systems", City="Bengaluru",
                State="KA", Country="India", Website="brightpath.test"),
        _record("c", First_Name="Wei", Last_Name="Chen", Company="Bright Path Systems", City="Bengaluru",
                State="Karnataka", Country="IN", Website="https://www.brightpath.test/"),
    ]
    assert generate_candidates(Dataset(tuple(records), "t"), config) == ()


def test_equivalent_geography_only_adds_corroboration_to_an_existing_candidate(config) -> None:
    from zoho_dedupe.classification import classify_candidate_pair
    from zoho_dedupe.scoring import score_candidate_pair

    def run(left_state: str, right_state: str):
        records = (
            _record("a", First_Name="Ana", Last_Name="Lopez", Email="ana@example.test", State=left_state,
                    Country="United States"),
            _record("b", First_Name="Ana", Last_Name="Lopez", Email="ana@example.test", State=right_state,
                    Country="USA"),
        )
        (candidate,) = generate_candidates(Dataset(records, "t"), config)
        score = score_candidate_pair(candidate, config)
        return candidate, score, classify_candidate_pair(candidate, score, config.thresholds)

    same_candidate, same_score, same_result = run("California", "CA")
    different_candidate, different_score, different_result = run("California", "Texas")
    assert (same_candidate.left_record_id, same_candidate.right_record_id) == ("a", "b")
    assert same_score.score > different_score.score        # equivalent state raises corroborating address evidence
    assert same_result.classification == different_result.classification
    assert same_result.exact_identity_roles == different_result.exact_identity_roles == ("email", "name")


def test_ambiguous_subdivision_keys_are_dropped_instead_of_guessed(monkeypatch) -> None:
    from types import SimpleNamespace

    from zoho_dedupe import countries

    fake = [
        SimpleNamespace(code="XX-AA", name="Alpha"),
        SimpleNamespace(code="XX-BB", name="Beta"),
        SimpleNamespace(code="XX-AL", name="Aal"),   # suffix "al" is not ambiguous
        SimpleNamespace(code="XX-CC", name="Alpha"),  # same name as XX-AA
    ]
    monkeypatch.setattr(countries.pycountry.subdivisions, "get", lambda country_code: fake)
    countries._subdivision_index.cache_clear()
    try:
        assert canonical_subdivision_code("alpha", "XX") is None
        assert canonical_subdivision_code("beta", "XX") == "XX-BB"
        assert canonical_subdivision_code("bb", "XX") == "XX-BB"
        assert canonical_subdivision_code("al", "XX") == "XX-AL"
    finally:
        countries._subdivision_index.cache_clear()
