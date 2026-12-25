from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from zoho_dedupe.config import ConfigError, config_from_dict, load_config

ROOT = Path(__file__).parents[1]


def _raw_config() -> dict:
    return json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))


def test_load_example_config_and_resolve_nested_fields() -> None:
    config = load_config(ROOT / "config.example.json")

    assert config.dataset_label == "synthetic_leads"
    assert config.fields_for_path("address.country") == ("Country",)
    assert config.fields_for_path("phone") == ("Phone", "Mobile")
    assert config.source_fields() == (
        "First_Name",
        "Last_Name",
        "Email",
        "Phone",
        "Mobile",
        "Company",
        "Website",
        "Street",
        "City",
        "State",
        "Zip_Code",
        "Country",
    )


def test_role_weights_must_sum_to_100() -> None:
    raw = _raw_config()
    raw["role_weights"]["phone"] = 31

    with pytest.raises(ConfigError, match="sum to 100"):
        config_from_dict(raw)


def test_role_weights_must_match_configured_roles() -> None:
    raw = _raw_config()
    del raw["role_weights"]["website"]

    with pytest.raises(ConfigError, match="exactly the configured roles"):
        config_from_dict(raw)


def test_source_field_cannot_be_double_assigned_to_roles() -> None:
    raw = _raw_config()
    raw["field_roles"]["company"] = ["Email"]

    with pytest.raises(ConfigError, match="multiple roles"):
        config_from_dict(raw)


def test_local_phone_region_must_be_explicit() -> None:
    raw = _raw_config()
    raw["phone_region"] = {"mode": "fixed"}

    with pytest.raises(ConfigError, match="explicit region"):
        config_from_dict(raw)


def test_country_aliases_may_not_map_to_conflicting_regions() -> None:
    raw = _raw_config()
    raw["phone_region"]["country_to_region"]["United States"] = "CA"

    with pytest.raises(ConfigError, match="conflicting regions"):
        config_from_dict(raw)


def test_fixed_region_configuration_is_supported() -> None:
    raw = _raw_config()
    raw["phone_region"] = {"mode": "fixed", "region": "us"}

    config = config_from_dict(raw)

    assert config.phone_region.mode == "fixed"
    assert config.phone_region.region == "US"


def test_config_does_not_mutate_input_mapping() -> None:
    raw = _raw_config()
    original = copy.deepcopy(raw)

    config_from_dict(raw)

    assert raw == original


def test_fuzzy_matching_config_uses_configured_name_role_paths() -> None:
    raw = _raw_config()
    raw["fuzzy_matching"] = {
        "enabled": True,
        "threshold": 0.87,
        "role_paths": ["name.full", "name.given"],
    }

    config = config_from_dict(raw)

    assert config.fuzzy_matching.enabled is True
    assert config.fuzzy_matching.threshold == 0.87
    assert config.fuzzy_matching.role_paths == ("name.full", "name.given")


def test_fuzzy_matching_is_disabled_when_not_configured() -> None:
    raw = _raw_config()
    del raw["fuzzy_matching"]

    config = config_from_dict(raw)

    assert config.fuzzy_matching.enabled is False
    assert config.fuzzy_matching.role_paths == ()


def test_fuzzy_matching_rejects_organization_role_paths() -> None:
    raw = _raw_config()
    raw["fuzzy_matching"] = {
        "enabled": True,
        "threshold": 0.9,
        "role_paths": ["company"],
    }

    with pytest.raises(ConfigError, match="personal name roles"):
        config_from_dict(raw)


def test_fuzzy_matching_threshold_must_be_in_range() -> None:
    raw = _raw_config()
    raw["fuzzy_matching"]["threshold"] = 1.1

    with pytest.raises(ConfigError, match="threshold"):
        config_from_dict(raw)
