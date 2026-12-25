"""Golden characterisation of the Leads reference behaviour (Phase A).

The expected data in ``fixtures/golden_leads.json`` was captured from the implementation before schema v2 existed.
Every legacy configuration, and its schema-v2 equivalent, must still compile to the same configuration and produce the
same candidate pairs, scores, classifications, groups and report/CSV bytes.
"""

from __future__ import annotations

import copy
import json
from dataclasses import replace

import pytest
from golden_leads_support import (
    FIXTURES,
    GOLDEN_PATH,
    ROOT,
    V1_VARIANTS,
    config_snapshot,
    describe_run,
    golden_leads,
    scenarios,
)

from zoho_dedupe.classification import DEFAULT_CLASSIFICATION_THRESHOLDS
from zoho_dedupe.config import config_from_dict, load_config
from zoho_dedupe.inputs import load_csv
from zoho_dedupe.module_config import compile_for_engine, module_from_v1

GOLDEN = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
SHIPPED = {
    "shipped_example": ROOT / "config.example.json",
}
V1_CONFIGS = {
    **{name: json.loads(path.read_text(encoding="utf-8")) for name, path in SHIPPED.items()},
    **copy.deepcopy(V1_VARIANTS),
}
LEGACY_TYPES = {
    "name": "person_name", "email": "email", "phone": "phone", "company": "organisation_name",
    "website": "website", "address": "address",
}


def v1_to_v2(raw: dict) -> dict:
    """Mechanical schema-v1 -> schema-v2 translation used to prove the two front-ends are equivalent."""
    roles = {}
    for role, selection in raw["field_roles"].items():
        spec = {"type": LEGACY_TYPES[role], "weight": raw["role_weights"][role]}
        if role == "name":
            spec.update(selection)
        elif role == "address":
            spec["components"] = selection
        else:
            spec["fields"] = selection
        roles[role] = spec
    fuzzy = raw.get("fuzzy_matching")
    if fuzzy is not None and "name" in roles:
        roles["name"]["fuzzy"] = {
            "enabled": fuzzy["enabled"],
            "threshold": fuzzy["threshold"],
            "parts": [path.removeprefix("name.") for path in fuzzy["role_paths"]],
        }
    dataset = raw["dataset"]
    module = {"api_name": dataset.get("module_name"), "label": dataset["label"]}
    if module["api_name"] is None:
        module["api_name"] = "Unnamed"  # v2 requires a module API name; legacy allowed none
    for key in ("record_id_field", "csv_row_id_prefix"):
        if key in dataset:
            module[key] = dataset[key]
    result = {"schema_version": 2, "module": module, "roles": roles}
    if "phone" in roles:
        result["phone_region"] = raw["phone_region"]
    return result


def test_golden_file_covers_every_class_and_shape():
    for name, run in GOLDEN["runs"].items():
        assert run["candidate_pairs"] > 0, name
    classes = {c for run in GOLDEN["runs"].values() for c in run["classification_counts"]}
    assert {"EXACT_DUPLICATE", "PROBABLE_DUPLICATE", "POSSIBLE_DUPLICATE"} <= classes
    assert any(run["groups"] for run in GOLDEN["runs"].values())
    assert any(run["review_links"] for run in GOLDEN["runs"].values())


@pytest.mark.parametrize("name", sorted(V1_CONFIGS))
def test_v1_config_matches_golden_snapshot(name):
    assert config_snapshot(config_from_dict(V1_CONFIGS[name])) == GOLDEN["configs"][name]


@pytest.mark.parametrize("name", sorted(SHIPPED))
def test_shipped_files_load_to_golden_snapshot(name):
    assert config_snapshot(load_config(SHIPPED[name])) == GOLDEN["configs"][name]


@pytest.mark.parametrize("name", sorted(V1_CONFIGS))
def test_v2_translation_of_each_v1_config_matches_golden_snapshot(name):
    config = config_from_dict(v1_to_v2(V1_CONFIGS[name]))
    snapshot = config_snapshot(config)
    expected = dict(GOLDEN["configs"][name])
    if V1_CONFIGS[name]["dataset"].get("module_name") is None:
        expected["module_name"] = snapshot["module_name"] = None
    assert snapshot == expected
    assert config.schema_version == 2


@pytest.mark.parametrize("name", sorted(V1_CONFIGS))
def test_v1_to_module_model_to_engine_round_trip_is_lossless(name):
    from zoho_dedupe.config import _config_from_v1

    legacy = _config_from_v1(V1_CONFIGS[name])
    compiled = compile_for_engine(module_from_v1(legacy))
    assert compiled == legacy
    assert list(compiled.role_weights) == list(legacy.role_weights)
    assert compiled.source_fields() == legacy.source_fields()


@pytest.mark.parametrize("run_name", sorted(GOLDEN["runs"]))
def test_engine_output_matches_golden_run(run_name):
    example = load_config(ROOT / "config.example.json")
    by_name = {name: (dataset, config) for name, dataset, config in scenarios(example)}
    dataset, config = by_name[run_name]
    assert describe_run(dataset, config) == GOLDEN["runs"][run_name]


@pytest.mark.parametrize("run_name", sorted(GOLDEN["runs"]))
def test_explicit_config_thresholds_reproduce_golden_run(run_name):
    example = load_config(ROOT / "config.example.json")
    by_name = {name: (dataset, config) for name, dataset, config in scenarios(example)}
    dataset, config = by_name[run_name]
    assert config.thresholds == DEFAULT_CLASSIFICATION_THRESHOLDS
    assert describe_run(dataset, config, config.thresholds) == GOLDEN["runs"][run_name]


def test_v2_leads_fixture_is_equivalent_to_the_shipped_v1_config():
    v1 = load_config(ROOT / "config.example.json")
    v2 = load_config(FIXTURES / "module_configs" / "leads_v2.json")
    assert v2 == replace(v1, schema_version=2)
    assert config_snapshot(v2) == GOLDEN["configs"]["shipped_example"]
    for run_name, size in (("fixture_20_rows", None), ("dense_synthetic_60", 60), ("dense_synthetic_140", 140)):
        dataset = load_csv(FIXTURES / "leads_synthetic.csv", v2) if size is None else golden_leads(v2, size)
        assert describe_run(dataset, v2) == GOLDEN["runs"][run_name]
