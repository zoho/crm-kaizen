"""Configuration parsing and validation for the CSV prototype."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

import phonenumbers

from .countries import canonical_country_mapping

if TYPE_CHECKING:
    from .classification import ClassificationThresholds


class ConfigError(ValueError):
    """Raised when a configuration file is invalid."""


FieldSelection = tuple[str, ...] | dict[str, "FieldSelection"]

# The role names (and their types) the matching engine understands. Schema v1 accepts only these.
LEGACY_ROLE_TYPES = {
    "name": "person_name",
    "email": "email",
    "phone": "phone",
    "company": "organisation_name",
    "website": "website",
    "address": "address",
}


class UnsupportedByEngineError(ConfigError):
    """A syntactically valid configuration needs engine capabilities that are not implemented yet."""


@dataclass(frozen=True)
class PhoneRegionConfig:
    mode: str
    region: str | None
    field_role: str | None
    country_to_region: dict[str, str]


@dataclass(frozen=True)
class FuzzyMatchingConfig:
    enabled: bool
    threshold: float
    role_paths: tuple[str, ...]


@dataclass(frozen=True)
class ResourceLimits:
    """Upper bounds checked before and during candidate generation (fail closed).

    Exceeding any limit aborts the analysis with ``ResourceLimitError``; nothing is skipped or truncated.
    All values are positive integers. Configurations without a ``resource_limits`` section use the defaults.
    """

    max_input_records: int = 2000
    max_fuzzy_comparisons: int = 2_000_000
    max_bucket_size: int = 50
    max_candidate_pairs: int = 2000
    max_fuzzy_name_length: int = 256

    def __post_init__(self) -> None:
        for item in fields(self):
            value = getattr(self, item.name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise ConfigError(f"resource_limits.{item.name} must be an integer")
            if value < 1:
                raise ConfigError(f"resource_limits.{item.name} must be at least 1")


def _default_thresholds() -> ClassificationThresholds:
    # Imported lazily: classification imports scoring, which imports this module.
    from .classification import ClassificationThresholds

    return ClassificationThresholds()


@dataclass(frozen=True)
class DedupeConfig:
    schema_version: int
    dataset_label: str
    module_name: str | None
    record_id_field: str | None
    csv_row_id_prefix: str
    field_roles: dict[str, FieldSelection]
    role_weights: dict[str, float]
    phone_region: PhoneRegionConfig
    fuzzy_matching: FuzzyMatchingConfig
    resource_limits: ResourceLimits = field(default_factory=ResourceLimits)
    thresholds: ClassificationThresholds = field(default_factory=lambda: _default_thresholds())
    column_map: dict[str, str] = field(default_factory=dict)

    def source_fields(self) -> tuple[str, ...]:
        """Return selected source columns in configuration order."""
        fields: list[str] = []

        def visit(selection: FieldSelection) -> None:
            if isinstance(selection, tuple):
                fields.extend(selection)
            else:
                for child in selection.values():
                    visit(child)

        for selection in self.field_roles.values():
            visit(selection)
        return tuple(fields)

    def fields_for_path(self, role_path: str) -> tuple[str, ...]:
        """Resolve a dotted field-role path such as ``address.country``."""
        selection: FieldSelection
        parts = role_path.split(".")
        if not parts or any(not part for part in parts):
            raise KeyError(role_path)
        try:
            selection = self.field_roles[parts[0]]
            for part in parts[1:]:
                if isinstance(selection, tuple):
                    raise KeyError(role_path)
                selection = selection[part]
        except KeyError as exc:
            raise KeyError(f"Unknown field role path: {role_path}") from exc

        if not isinstance(selection, tuple):
            raise KeyError(f"Field role path is not a leaf: {role_path}")
        return selection

    def region_for_country(self, country: str | None) -> str | None:
        from .countries import region_for_country

        return region_for_country(country, self.phone_region.country_to_region)


def _require_object(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise ConfigError(f"{label} must be an object")
    return value


def _nonempty_string(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{label} must be a non-empty string")
    return value.strip()


def _parse_selection(value: Any, label: str) -> FieldSelection:
    if isinstance(value, list):
        fields = tuple(_nonempty_string(item, f"{label} field") for item in value)
        if not fields:
            raise ConfigError(f"{label} must select at least one field")
        if len(set(fields)) != len(fields):
            raise ConfigError(f"{label} contains a duplicate field")
        return fields
    if isinstance(value, dict):
        if not value:
            raise ConfigError(f"{label} must contain at least one component")
        return {
            _nonempty_string(key, f"{label} component"): _parse_selection(
                child, f"{label}.{key}"
            )
            for key, child in value.items()
        }
    raise ConfigError(f"{label} must be a list of fields or a component object")


def _flatten_selection(selection: FieldSelection) -> list[str]:
    if isinstance(selection, tuple):
        return list(selection)
    fields: list[str] = []
    for child in selection.values():
        fields.extend(_flatten_selection(child))
    return fields


def _valid_region(value: Any, label: str) -> str:
    region = _nonempty_string(value, label).upper()
    if region not in phonenumbers.SUPPORTED_REGIONS:
        raise ConfigError(f"{label} must be a supported ISO region code")
    return region


def _parse_phone_region(
    value: Any,
    field_roles: dict[str, FieldSelection],
) -> PhoneRegionConfig:
    raw = _require_object(value, "phone_region")
    mode = raw.get("mode")

    if mode == "fixed":
        if set(raw) - {"mode", "region"}:
            raise ConfigError("fixed phone_region accepts only mode and region")
        if "region" not in raw:
            raise ConfigError("fixed phone_region requires an explicit region")
        return PhoneRegionConfig(
            mode="fixed",
            region=_valid_region(raw["region"], "phone_region.region"),
            field_role=None,
            country_to_region={},
        )

    if mode == "country_field":
        if set(raw) - {"mode", "field_role", "country_to_region"}:
            raise ConfigError(
                "country_field phone_region accepts mode, field_role, "
                "and country_to_region"
            )
        field_role = _nonempty_string(
            raw.get("field_role"), "phone_region.field_role"
        )
        try:
            parts = field_role.split(".")
            selection: FieldSelection = field_roles[parts[0]]
            for part in parts[1:]:
                if isinstance(selection, tuple):
                    raise KeyError(field_role)
                selection = selection[part]
            if not isinstance(selection, tuple):
                raise KeyError(field_role)
        except KeyError as exc:
            raise ConfigError(
                f"phone_region.field_role does not identify a configured field: "
                f"{field_role}"
            ) from exc

        raw_mapping = _require_object(
            raw.get("country_to_region"), "phone_region.country_to_region"
        )
        if not raw_mapping:
            raise ConfigError("country_to_region must not be empty")

        region_mapping: dict[str, str] = {}
        for country, region in raw_mapping.items():
            region_mapping[country] = _valid_region(
                region, f"country_to_region[{country!r}]"
            )
        try:
            canonical_mapping = canonical_country_mapping(region_mapping)
        except ValueError as exc:
            raise ConfigError(str(exc)) from exc
        return PhoneRegionConfig(
            mode="country_field",
            region=None,
            field_role=field_role,
            country_to_region=canonical_mapping,
        )

    if mode == "none":
        if set(raw) != {"mode"}:
            raise ConfigError("none phone_region accepts only mode")
        return PhoneRegionConfig(
            mode="none",
            region=None,
            field_role=None,
            country_to_region={},
        )

    raise ConfigError(
        "phone_region.mode must be 'country_field', 'fixed', or 'none'"
    )


def _parse_fuzzy_matching(
    value: Any,
    field_roles: dict[str, FieldSelection],
) -> FuzzyMatchingConfig:
    if value is None:
        return FuzzyMatchingConfig(False, 0.9, ())

    raw = _require_object(value, "fuzzy_matching")
    if set(raw) - {"enabled", "threshold", "role_paths"}:
        raise ConfigError("fuzzy_matching contains unknown keys")

    enabled = raw.get("enabled")
    if not isinstance(enabled, bool):
        raise ConfigError("fuzzy_matching.enabled must be a boolean")

    threshold = raw.get("threshold", 0.9)
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, (int, float))
        or not math.isfinite(threshold)
        or not 0 < threshold <= 1
    ):
        raise ConfigError(
            "fuzzy_matching.threshold must be greater than 0 and at most 1"
        )

    raw_role_paths = raw.get("role_paths", [])
    if not isinstance(raw_role_paths, list):
        raise ConfigError("fuzzy_matching.role_paths must be a list")
    role_paths = tuple(
        _nonempty_string(role_path, "fuzzy_matching.role_paths item")
        for role_path in raw_role_paths
    )
    if len(set(role_paths)) != len(role_paths):
        raise ConfigError("fuzzy_matching.role_paths contains duplicates")
    if enabled and not role_paths:
        raise ConfigError(
            "fuzzy_matching.role_paths must not be empty when enabled"
        )

    for role_path in role_paths:
        if role_path == "name.full":
            name_selection = field_roles.get("name")
            if (
                not isinstance(name_selection, dict)
                or not isinstance(name_selection.get("given"), tuple)
                or not isinstance(name_selection.get("family"), tuple)
            ):
                raise ConfigError(
                    "fuzzy_matching role 'name.full' requires configured "
                    "name.given and name.family fields"
                )
            continue
        if not role_path.startswith("name."):
            raise ConfigError(
                "Fuzzy candidate roles must be configured personal name roles"
            )
        try:
            parts = role_path.split(".")
            selection = field_roles[parts[0]]
            for part in parts[1:]:
                if isinstance(selection, tuple):
                    raise KeyError(role_path)
                selection = selection[part]
            if not isinstance(selection, tuple):
                raise KeyError(role_path)
        except KeyError as exc:
            raise ConfigError(
                f"fuzzy_matching role path is not configured: {role_path}"
            ) from exc

    return FuzzyMatchingConfig(
        enabled=enabled,
        threshold=float(threshold),
        role_paths=role_paths,
    )


def _parse_resource_limits(value: Any) -> ResourceLimits:
    if value is None:
        return ResourceLimits()
    raw = _require_object(value, "resource_limits")
    allowed = {item.name for item in fields(ResourceLimits)}
    unknown = set(raw) - allowed
    if unknown:
        raise ConfigError(f"resource_limits contains unknown keys: {sorted(unknown)}")
    return ResourceLimits(**raw)


def config_from_dict(raw_value: Any) -> DedupeConfig:
    """Validate a parsed configuration object (schema v1 or v2) and compile it for the engine."""
    raw = _require_object(raw_value, "configuration")
    version = raw.get("schema_version")
    if not isinstance(version, bool) and version == 2:
        from .module_config import compile_for_engine, parse_module_config

        return compile_for_engine(parse_module_config(raw))
    if isinstance(version, bool) or version != 1:
        raise ConfigError("schema_version must be 1 or 2")

    from .module_config import compile_for_engine, module_from_v1

    return compile_for_engine(module_from_v1(_config_from_v1(raw)))


def _config_from_v1(raw: Mapping[str, Any]) -> DedupeConfig:
    """Validate a legacy schema-v1 object. The key set is frozen: v1 has no thresholds or column map."""
    allowed = {
        "schema_version",
        "dataset",
        "field_roles",
        "role_weights",
        "phone_region",
        "fuzzy_matching",
        "resource_limits",
    }
    unknown = set(raw) - allowed
    if unknown:
        raise ConfigError(f"Unknown configuration keys: {sorted(unknown)}")

    dataset = _require_object(raw.get("dataset"), "dataset")
    if set(dataset) - {
        "label",
        "module_name",
        "record_id_field",
        "csv_row_id_prefix",
    }:
        raise ConfigError("dataset contains unknown keys")
    dataset_label = _nonempty_string(dataset.get("label"), "dataset.label")
    module_name_raw = dataset.get("module_name")
    module_name = (
        None
        if module_name_raw is None
        else _nonempty_string(module_name_raw, "dataset.module_name")
    )
    record_id_field_raw = dataset.get("record_id_field")
    record_id_field = (
        None
        if record_id_field_raw is None
        else _nonempty_string(record_id_field_raw, "dataset.record_id_field")
    )
    row_prefix = _nonempty_string(
        dataset.get("csv_row_id_prefix", "r"), "dataset.csv_row_id_prefix"
    )

    raw_roles = _require_object(raw.get("field_roles"), "field_roles")
    if not raw_roles:
        raise ConfigError("field_roles must not be empty")
    unrecognised = sorted(set(raw_roles) - set(LEGACY_ROLE_TYPES))
    if unrecognised:
        raise ConfigError(
            f"Unrecognised field role names: {unrecognised}; schema v1 supports "
            f"{sorted(LEGACY_ROLE_TYPES)} (use schema v2 for custom roles)"
        )
    field_roles = {
        _nonempty_string(role, "field role"): _parse_selection(
            selection, f"field_roles.{role}"
        )
        for role, selection in raw_roles.items()
    }
    source_fields = [
        field
        for selection in field_roles.values()
        for field in _flatten_selection(selection)
    ]
    if len(set(source_fields)) != len(source_fields):
        raise ConfigError("A source field cannot be assigned to multiple roles")
    if record_id_field is not None and record_id_field in source_fields:
        raise ConfigError("record_id_field cannot also be a comparison field")

    raw_weights = _require_object(raw.get("role_weights"), "role_weights")
    if set(raw_weights) != set(field_roles):
        raise ConfigError("role_weights must contain exactly the configured roles")
    role_weights: dict[str, float] = {}
    for role, weight in raw_weights.items():
        if isinstance(weight, bool) or not isinstance(weight, (int, float)):
            raise ConfigError(f"role_weights.{role} must be a number")
        if not math.isfinite(weight) or weight < 0:
            raise ConfigError(f"role_weights.{role} must be finite and non-negative")
        role_weights[role] = float(weight)
    if not math.isclose(sum(role_weights.values()), 100.0, abs_tol=1e-6):
        raise ConfigError("role_weights must sum to 100")

    phone_region = _parse_phone_region(raw.get("phone_region"), field_roles)
    if phone_region.mode == "country_field":
        assert phone_region.field_role is not None
        if phone_region.field_role.split(".")[0] not in field_roles:
            raise ConfigError("phone country field role is not configured")
    fuzzy_matching = _parse_fuzzy_matching(
        raw.get("fuzzy_matching"),
        field_roles,
    )
    resource_limits = _parse_resource_limits(raw.get("resource_limits"))

    return DedupeConfig(
        schema_version=1,
        dataset_label=dataset_label,
        module_name=module_name,
        record_id_field=record_id_field,
        csv_row_id_prefix=row_prefix,
        field_roles=field_roles,
        role_weights=role_weights,
        phone_region=phone_region,
        fuzzy_matching=fuzzy_matching,
        resource_limits=resource_limits,
    )


def load_config(path: str | Path) -> DedupeConfig:
    """Load and validate a JSON configuration file."""
    try:
        with Path(path).open("r", encoding="utf-8") as file:
            raw = json.load(file)
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Unable to load configuration {path}: {exc}") from exc
    return config_from_dict(raw)
