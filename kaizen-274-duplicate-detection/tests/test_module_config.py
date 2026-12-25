"""Schema v2 parsing, strict validation, the engine compiler, thresholds and CSV column mapping (Phase A)."""

from __future__ import annotations

import copy
import json
import math

import pytest
from golden_leads_support import FIXTURES, ROOT

from zoho_dedupe.candidate_matching import generate_candidates
from zoho_dedupe.classification import (
    DEFAULT_CLASSIFICATION_THRESHOLDS,
    Classification,
    ClassificationThresholds,
    classify_candidate_pair,
)
from zoho_dedupe.config import (
    ConfigError,
    UnsupportedByEngineError,
    config_from_dict,
    load_config,
)
from zoho_dedupe.inputs import InputValidationError, load_csv
from zoho_dedupe.module_config import (
    compile_for_engine,
    load_module_config,
    parse_module_config,
    parse_thresholds,
)
from zoho_dedupe.scoring import score_candidate_pair

MODULE_CONFIGS = FIXTURES / "module_configs"


def base() -> dict:
    return {
        "schema_version": 2,
        "module": {"api_name": "Leads", "label": "t"},
        "roles": {
            "name": {"type": "person_name", "weight": 50, "given": ["First_Name"], "family": ["Last_Name"]},
            "email": {"type": "email", "weight": 50, "fields": ["Email"]},
        },
    }


def mutated(change) -> dict:
    raw = copy.deepcopy(base())
    change(raw)
    return raw


def v1_base() -> dict:
    return json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))


def rejects(raw, message: str, parse=parse_module_config):
    with pytest.raises(ConfigError, match=message):
        parse(raw)


# ----------------------------------------------------------------------------- shipped v2 examples


@pytest.mark.parametrize("name", ["leads_v2", "contacts_v2", "accounts_v2", "custom_module_v2"])
def test_illustrative_v2_configurations_validate(name):
    assert load_module_config(MODULE_CONFIGS / f"{name}.json").schema_version == 2


def test_leads_example_executes_but_other_modules_fail_explicitly_until_the_role_type_engine_exists():
    assert load_config(MODULE_CONFIGS / "leads_v2.json").module_name == "Leads"
    for name in ("contacts_v2", "accounts_v2", "custom_module_v2"):
        with pytest.raises(UnsupportedByEngineError, match="role-type engine"):
            load_config(MODULE_CONFIGS / f"{name}.json")


def test_unsupported_error_names_roles_but_never_field_values_and_is_a_config_error():
    with pytest.raises(UnsupportedByEngineError) as caught:
        load_config(MODULE_CONFIGS / "accounts_v2.json")
    assert isinstance(caught.value, ConfigError)
    text = str(caught.value)
    assert "'tax_id'" in text and "'organisation'" in text
    assert "Tax_Registration__c" not in text


def test_accounts_example_expresses_exact_name_candidates_without_identity_evidence():
    module = load_module_config(MODULE_CONFIGS / "accounts_v2.json")
    organisation = next(role for role in module.roles if role.role_id == "organisation")
    assert (organisation.exact_candidate, organisation.identity) == (True, False)


def test_custom_role_identifiers_are_accepted_but_unknown_role_types_are_not():
    raw = mutated(lambda r: r["roles"].update(customer_ref={"type": "identifier", "weight": 0, "fields": ["Ref"]}))
    assert "customer_ref" in {role.role_id for role in parse_module_config(raw).roles}
    raw = mutated(lambda r: r["roles"].update(customer_ref={"type": "customer_ref", "weight": 0, "fields": ["Ref"]}))
    rejects(raw, "not a supported role type")


# ----------------------------------------------------------------------------- v2 strict validation


def test_minimal_valid_v2_configuration_parses_with_defaults():
    module = parse_module_config(base())
    assert module.thresholds == DEFAULT_CLASSIFICATION_THRESHOLDS
    assert module.column_map == {}
    assert module.csv_row_id_prefix == "r" and module.label == "t"
    assert module.phone_region.mode == "none"
    assert module.fuzzy_matching.enabled is False


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda r: r.update(schema_version=1), "schema_version must be 2"),
        (lambda r: r.update(schema_version=True), "schema_version must be 2"),
        (lambda r: r.update(schema_version="2"), "schema_version must be 2"),
        (lambda r: r.update(extra=1), "Unknown configuration keys"),
        (lambda r: r.pop("module"), "module must be an object"),
        (lambda r: r["module"].pop("api_name"), "module.api_name"),
        (lambda r: r["module"].update(bogus=1), "module contains unknown keys"),
        (lambda r: r.update(roles={}), "roles must not be empty"),
        (lambda r: r.update(roles=[]), "roles must be an object"),
        (lambda r: r["roles"].update({"1bad": {"type": "text", "weight": 0, "fields": ["X"]}}), "role identifiers"),
        (lambda r: r["roles"].update({"a.b": {"type": "text", "weight": 0, "fields": ["X"]}}), "role identifiers"),
        (lambda r: r["roles"]["email"].pop("type"), "type is required"),
        (lambda r: r["roles"]["email"].update(type="mail"), "not a supported role type"),
        (lambda r: r["roles"]["email"].update(type=5), "type is required"),
        (lambda r: r["roles"]["email"].pop("weight"), "weight must be"),
        (lambda r: r["roles"]["email"].update(weight=True), "weight must be"),
        (lambda r: r["roles"]["email"].update(weight=-1), "weight must be"),
        (lambda r: r["roles"]["email"].update(weight=math.inf), "weight must be"),
        (lambda r: r["roles"]["email"].update(weight=40), "weights must sum to 100"),
        (lambda r: r["roles"]["email"].update(unknown=1), "unsupported keys"),
        (lambda r: r["roles"]["email"].update(fields=[]), "non-empty list"),
        (lambda r: r["roles"]["email"].update(fields=["A", "A"]), "duplicate field"),
        (lambda r: r["roles"]["email"].update(fields=[""]), "non-empty string"),
        (lambda r: r["roles"]["email"].pop("fields"), "non-empty list"),
        (lambda r: r["roles"]["email"].update(fields="Email"), "non-empty list"),
        (lambda r: r["roles"]["email"].update(given=["X"]), "unsupported keys for type email"),
        (lambda r: r["roles"]["email"].update(components={}), "unsupported keys"),
        (lambda r: r["roles"]["name"].update(fields=["X"]), "unsupported keys for type person_name"),
        (lambda r: [r["roles"]["name"].pop("given"), r["roles"]["name"].pop("family")], "needs 'given'"),
        (lambda r: r["roles"]["name"].update(middle=["M"]), "unsupported keys"),
        (lambda r: r["roles"]["email"].update(fields=["First_Name"]), "multiple roles"),
        (lambda r: r["module"].update(record_id_field="Email"), "cannot also be a comparison field"),
        (lambda r: r["roles"]["email"].update(identity="yes"), "identity must be a boolean"),
        (lambda r: r["roles"]["email"].update(exact_candidate=1), "exact_candidate must be a boolean"),
        (lambda r: r["roles"]["email"].update(conflict="ignore"), "conflict must be one of"),
        (lambda r: r["roles"]["email"].update(fuzzy={"enabled": True}), "fuzzy matching is only supported"),
        (lambda r: r.update(phone_region={"mode": "none"}), "only valid when a role of type phone"),
    ],
)
def test_invalid_v2_configurations_are_rejected_explicitly(change, message):
    rejects(mutated(change), message)


def test_address_roles_are_validated():
    def address(**spec):
        def change(raw):
            raw["roles"]["email"]["weight"] = 40
            raw["roles"]["addr"] = {"type": "address", "weight": 10, **spec}

        return mutated(change)

    assert parse_module_config(address(components={"city": ["City"], "country": ["Country"]}))
    rejects(address(fields=["City"]), "unsupported keys for type address")
    rejects(address(), "components must be an object")
    rejects(address(components={}), "must not be empty")
    rejects(address(components={"planet": ["P"]}), "unsupported components")
    rejects(address(components={"city": []}), "non-empty list")


def test_strategy_flags_are_limited_to_types_that_can_support_them():
    def with_text(**flags):
        def change(raw):
            raw["roles"]["email"]["weight"] = 40
            raw["roles"]["notes"] = {"type": "text", "weight": 10, "fields": ["Notes"], **flags}

        return mutated(change)

    assert parse_module_config(with_text())
    rejects(with_text(identity=True), "cannot provide identity evidence or exact candidates")
    rejects(with_text(exact_candidate=True), "cannot provide identity evidence or exact candidates")


def test_fuzzy_block_validation():
    def fuzzy(block):
        return mutated(lambda r: r["roles"]["name"].update(fuzzy=block))

    good = {"enabled": True, "threshold": 0.9, "parts": ["full", "given"]}
    module = parse_module_config(fuzzy(good))
    assert module.fuzzy_matching.role_paths == ("name.full", "name.given")
    for block, message in [
        ("on", "must be an object"),
        ({**good, "extra": 1}, "unknown keys"),
        ({**good, "enabled": "yes"}, "enabled must be a boolean"),
        ({**good, "threshold": 0}, "threshold"),
        ({**good, "threshold": 1.5}, "threshold"),
        ({**good, "threshold": True}, "threshold"),
        ({**good, "threshold": math.nan}, "threshold"),
        ({**good, "parts": []}, "must not be empty"),
        ({**good, "parts": "full"}, "must be a list"),
        ({**good, "parts": ["full", "full"]}, "duplicates"),
        ({**good, "parts": ["middle"]}, "not a configured name component"),
    ]:
        rejects(fuzzy(block), message)
    given_only = mutated(lambda r: [r["roles"]["name"].pop("family"), r["roles"]["name"].update(fuzzy=good)])
    rejects(given_only, "requires both given and family")


def test_only_one_role_may_configure_fuzzy_matching():
    def change(raw):
        raw["roles"]["name"]["fuzzy"] = {"enabled": True, "parts": ["full"]}
        raw["roles"]["other"] = {"type": "person_name", "weight": 0, "given": ["G"], "family": ["F"],
                                 "fuzzy": {"enabled": True, "parts": ["full"]}}

    rejects(mutated(change), "at most one role")


def test_phone_region_is_required_with_a_phone_role_and_validated_strictly():
    def with_phone(region):
        def change(raw):
            raw["roles"]["email"]["weight"] = 30
            raw["roles"]["phone"] = {"type": "phone", "weight": 20, "fields": ["Phone"]}
            if region is not None:
                raw["phone_region"] = region

        return mutated(change)

    assert parse_module_config(with_phone({"mode": "fixed", "region": "us"})).phone_region.region == "US"
    rejects(with_phone(None), "phone_region must be an object")
    rejects(with_phone({"mode": "fixed", "region": "ZZ"}), "supported ISO region")
    rejects(with_phone({"mode": "fixed"}), "explicit region")
    rejects(with_phone({"mode": "country_field", "field_role": "ghost", "country_to_region": {"US": "US"}}),
            "does not identify a configured field")
    rejects(with_phone({"mode": "auto"}), "phone_region.mode")


def test_resource_limits_section_is_validated_with_existing_strictness():
    assert parse_module_config(mutated(lambda r: r.update(resource_limits={"max_bucket_size": 5}))).resource_limits.max_bucket_size == 5
    rejects(mutated(lambda r: r.update(resource_limits={"max_bucket_size": 0})), "at least 1")
    rejects(mutated(lambda r: r.update(resource_limits={"max_bucket_size": 1.5})), "integer")
    rejects(mutated(lambda r: r.update(resource_limits={"bogus": 1})), "unknown keys")


def test_non_object_configuration_is_rejected():
    rejects([], "configuration must be an object")
    rejects("{}", "configuration must be an object")


def test_load_module_config_reports_unreadable_files(tmp_path):
    with pytest.raises(ConfigError, match="Unable to load configuration"):
        load_module_config(tmp_path / "missing.json")
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    with pytest.raises(ConfigError, match="Unable to load configuration"):
        load_module_config(broken)


# ----------------------------------------------------------------------------- v2 -> engine compilation


def test_v2_roles_compile_only_when_the_engine_can_honour_them():
    assert compile_for_engine(parse_module_config(base())).field_roles["name"] == {
        "given": ("First_Name",), "family": ("Last_Name",)}
    cases = {
        "custom id": lambda r: r["roles"].update(tax_id={"type": "identifier", "weight": 0, "fields": ["T"]}),
        "standard id with another type": lambda r: r["roles"]["email"].update(type="identifier"),
        "identity override": lambda r: r["roles"]["email"].update(identity=False),
        "exact_candidate override": lambda r: r["roles"]["email"].update(exact_candidate=False),
        "conflict override": lambda r: r["roles"]["email"].update(conflict="informational"),
    }
    for change in cases.values():
        with pytest.raises(UnsupportedByEngineError, match="role-type engine"):
            config_from_dict(mutated(change))


def test_matching_overrides_that_equal_the_engine_behaviour_are_accepted():
    raw = mutated(lambda r: r["roles"]["email"].update(identity=True, exact_candidate=True, conflict="blocking"))
    assert config_from_dict(raw).schema_version == 2


# ----------------------------------------------------------------------------- v1 role vocabulary


def test_v1_rejects_unrecognised_role_names_instead_of_ignoring_them():
    raw = v1_base()
    raw["field_roles"]["emial"] = raw["field_roles"].pop("email")
    raw["role_weights"]["emial"] = raw["role_weights"].pop("email")
    with pytest.raises(ConfigError, match=r"Unrecognised field role names: \['emial'\]"):
        config_from_dict(raw)


def test_v1_rejects_custom_roles_and_points_to_schema_v2():
    raw = v1_base()
    raw["field_roles"]["tax_id"] = ["Tax"]
    raw["role_weights"]["tax_id"] = 0
    with pytest.raises(ConfigError, match="use schema v2"):
        config_from_dict(raw)


def test_v1_still_accepts_every_standard_role_name():
    assert set(config_from_dict(v1_base()).field_roles) == {"name", "email", "phone", "company", "website", "address"}


def test_v1_does_not_accept_the_v2_only_sections():
    for key, value in (("thresholds", {}), ("csv", {}), ("module", {}), ("roles", {})):
        raw = v1_base()
        raw[key] = value
        with pytest.raises(ConfigError, match="Unknown configuration keys"):
            config_from_dict(raw)


@pytest.mark.parametrize("version", [0, 3, "1", True, None, 1.5])
def test_unsupported_schema_versions_are_rejected(version):
    raw = v1_base()
    raw["schema_version"] = version
    with pytest.raises(ConfigError, match="schema_version must be 1 or 2"):
        config_from_dict(raw)


# ----------------------------------------------------------------------------- thresholds


def test_default_thresholds_are_unchanged():
    assert parse_thresholds(None) == ClassificationThresholds(90.0, 80.0, 2, 70.0, 60.0, 30.0)
    assert load_config(ROOT / "config.example.json").thresholds == DEFAULT_CLASSIFICATION_THRESHOLDS
    assert config_from_dict(base()).thresholds == DEFAULT_CLASSIFICATION_THRESHOLDS


def test_partial_threshold_overrides_keep_the_other_defaults():
    thresholds = parse_thresholds({"exact_score": 95, "exact_min_identity_roles": 3})
    assert thresholds == ClassificationThresholds(exact_score=95.0, exact_min_identity_roles=3)


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ([], "thresholds must be an object"),
        ({"exact_score": 101}, "between 0 and 100"),
        ({"exact_score": -1}, "between 0 and 100"),
        ({"exact_score": "90"}, "between 0 and 100"),
        ({"exact_score": True}, "between 0 and 100"),
        ({"exact_score": math.nan}, "between 0 and 100"),
        ({"exact_score": math.inf}, "between 0 and 100"),
        ({"exact_min_identity_roles": 0}, "integer of at least 1"),
        ({"exact_min_identity_roles": 2.0}, "integer of at least 1"),
        ({"exact_min_identity_roles": True}, "integer of at least 1"),
        ({"exact_min_identity_roles": "2"}, "integer of at least 1"),
        ({"bogus": 1}, "unknown keys"),
        ({"probable_min_identity_roles": 2}, "unknown keys"),
        ({"exact_score": 60}, "probable_score must not exceed"),
        ({"exact_coverage": 50}, "probable_coverage must not exceed"),
        ({"minimum_coverage": 70}, "minimum_coverage must not exceed"),
    ],
)
def test_invalid_thresholds_are_rejected(value, message):
    rejects(value, message, parse=parse_thresholds)


def test_configured_thresholds_change_classification_and_defaults_do_not():
    from zoho_dedupe.inputs import Dataset, Record

    values = {"First_Name": "Ana", "Last_Name": "Lopez", "Email": "a@x.test"}
    dataset = Dataset((Record("a", dict(values)), Record("b", dict(values))), "t")
    default = config_from_dict(base())
    strict = config_from_dict(mutated(lambda r: r.update(thresholds={"exact_min_identity_roles": 3})))
    (candidate,) = generate_candidates(dataset, default)
    score = score_candidate_pair(candidate, default)

    assert classify_candidate_pair(candidate, score, default.thresholds).classification is Classification.EXACT_DUPLICATE
    assert classify_candidate_pair(candidate, score, default.thresholds) == classify_candidate_pair(candidate, score)
    assert classify_candidate_pair(candidate, score, strict.thresholds).classification is not Classification.EXACT_DUPLICATE


# ----------------------------------------------------------------------------- CSV column mapping


def mapped_config(column_map, record_id_field=None):
    def change(raw):
        raw["module"]["record_id_field"] = record_id_field
        raw["csv"] = {"column_map": column_map}

    return mutated(change)


def write_csv(tmp_path, text):
    path = tmp_path / "in.csv"
    path.write_text(text, encoding="utf-8")
    return path


def test_column_map_reads_renamed_headers_into_canonical_field_names(tmp_path):
    config = config_from_dict(mapped_config({"First_Name": "Given name", "Email": "E-mail address"}))
    path = write_csv(tmp_path, "Given name,Last_Name,E-mail address\nAna,Lopez,a@x.test\n")
    dataset = load_csv(path, config)
    assert dataset.records[0].values == {"First_Name": "Ana", "Last_Name": "Lopez", "Email": "a@x.test"}
    assert dataset.records[0].record_id == "r01"


def test_column_map_applies_to_the_record_id_column_and_keeps_ids_as_strings(tmp_path):
    config = config_from_dict(mapped_config({"Id": "Record Id"}, record_id_field="Id"))
    path = write_csv(tmp_path, "Record Id,First_Name,Last_Name,Email\n 0012345678901234567 ,Ana,Lopez,a@x.test\n")
    assert load_csv(path, config).records[0].record_id == "0012345678901234567"


def test_missing_mapped_column_error_names_the_expected_header(tmp_path):
    config = config_from_dict(mapped_config({"Email": "E-mail address"}))
    path = write_csv(tmp_path, "First_Name,Last_Name,Email\nAna,Lopez,a@x.test\n")
    with pytest.raises(InputValidationError, match=r"missing configured columns: \['E-mail address'\]"):
        load_csv(path, config)


def test_a_header_that_was_mapped_away_is_not_silently_used(tmp_path):
    config = config_from_dict(mapped_config({"Email": "Mail"}))
    path = write_csv(tmp_path, "First_Name,Last_Name,Email,Mail\nAna,Lopez,wrong@x.test,right@x.test\n")
    assert load_csv(path, config).records[0].values["Email"] == "right@x.test"


def test_default_column_handling_is_unchanged_when_no_map_is_configured(tmp_path):
    config = config_from_dict(base())
    assert config.column_map == {}
    path = write_csv(tmp_path, "First_Name,Last_Name,Email\nAna,Lopez,a@x.test\n")
    assert load_csv(path, config).records[0].values["Email"] == "a@x.test"
    path = write_csv(tmp_path, "First_Name,Last_Name\nAna,Lopez\n")
    with pytest.raises(InputValidationError, match=r"missing configured columns: \['Email'\]"):
        load_csv(path, config)


@pytest.mark.parametrize(
    ("section", "message"),
    [
        ([], "csv must be an object"),
        ({"other": 1}, "csv contains unknown keys"),
        ({"column_map": []}, "csv.column_map must be an object"),
        ({"column_map": {"Nope": "X"}}, "unknown key"),
        ({"column_map": {"Email": ""}}, "non-empty CSV header"),
        ({"column_map": {"Email": "   "}}, "non-empty CSV header"),
        ({"column_map": {"Email": 5}}, "non-empty CSV header"),
        ({"column_map": {"Email": "First_Name"}}, "same CSV column"),
        ({"column_map": {"Email": "X", "First_Name": "X"}}, "same CSV column"),
    ],
)
def test_invalid_column_maps_are_rejected(section, message):
    rejects(mutated(lambda r: r.update(csv=section)), message)


def test_column_map_may_swap_two_headers():
    module = parse_module_config(mapped_config({"First_Name": "Last_Name", "Last_Name": "First_Name"}))
    assert module.column_map == {"First_Name": "Last_Name", "Last_Name": "First_Name"}


def test_column_map_must_not_reference_fields_of_the_record_id_when_none_is_configured():
    rejects(mapped_config({"Id": "Record Id"}), "unknown key")


# ----------------------------------------------------------------------------- callers use the configuration


def _write_v2_leads(tmp_path, **overrides):
    raw = json.loads((MODULE_CONFIGS / "leads_v2.json").read_text(encoding="utf-8"))
    raw.update(overrides)
    path = tmp_path / "config_v2.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    return path


def test_pipeline_with_v2_leads_config_matches_the_v1_run_and_honours_thresholds(tmp_path):
    from zoho_dedupe.pipeline import run_pipeline

    csv_path = FIXTURES / "leads_synthetic.csv"
    v1 = run_pipeline(csv_path, ROOT / "config.example.json", tmp_path / "v1")
    v2 = run_pipeline(csv_path, _write_v2_leads(tmp_path), tmp_path / "v2")
    assert v2.report == v1.report
    assert v1.report["summary"]["classification_counts"]["EXACT_DUPLICATE"] == 4

    strict = run_pipeline(
        csv_path, _write_v2_leads(tmp_path, thresholds={"exact_min_identity_roles": 4}), tmp_path / "strict"
    )
    counts = strict.report["summary"]["classification_counts"]
    assert counts["EXACT_DUPLICATE"] == 0
    assert strict.candidate_pair_count == v1.candidate_pair_count


def test_pipeline_with_column_map_reads_a_renamed_csv_and_gives_identical_results(tmp_path):
    from zoho_dedupe.pipeline import run_pipeline

    source = FIXTURES / "leads_synthetic.csv"
    header, _, body = source.read_text(encoding="utf-8").partition("\n")
    renamed = header.replace("Email", "Email Address").replace("First_Name", "First name")
    csv_path = tmp_path / "renamed.csv"
    csv_path.write_text(renamed + "\n" + body, encoding="utf-8")
    config_path = _write_v2_leads(tmp_path, csv={"column_map": {"Email": "Email Address", "First_Name": "First name"}})

    baseline = run_pipeline(source, ROOT / "config.example.json", tmp_path / "base")
    mapped = run_pipeline(csv_path, config_path, tmp_path / "mapped")
    assert {**mapped.report, "source": None} == {**baseline.report, "source": None}


def test_crm_cli_classifies_with_the_configured_thresholds(tmp_path, capsys):
    from test_crm import CLI_ENV, FakeTransport, _cli_leads_response, _token
    from zoho_dedupe.crm.__main__ import main as crm_main

    def run(config_path, name):
        code = crm_main(["--output", str(tmp_path / name), "--config", str(config_path)],
                        transport=FakeTransport(_token(), _cli_leads_response()), env=CLI_ENV)
        assert code == 0
        return json.loads(capsys.readouterr().out)["classification_counts"]

    default = run(_write_v2_leads(tmp_path), "default")
    strict = run(_write_v2_leads(tmp_path, thresholds={"exact_min_identity_roles": 4}), "strict")
    assert default["EXACT_DUPLICATE"] == 1 and strict["EXACT_DUPLICATE"] == 0
    assert sum(default.values()) == sum(strict.values()) == 1
