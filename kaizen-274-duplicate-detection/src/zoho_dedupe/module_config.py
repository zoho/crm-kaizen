"""Module-level configuration model, the schema-v2 parser and the engine compiler.

Two front-ends (legacy schema v1 in ``config.py`` and schema v2 here) produce a ``ModuleConfig``. ``compile_for_engine``
turns it into the ``DedupeConfig`` the unchanged matching engine consumes. In this phase the engine still understands
only the six standard Leads roles, so a v2 role is *validated* in full but only *executable* when it is one of them,
with the legacy type and legacy strategy flags. Anything else is rejected explicitly with ``UnsupportedByEngineError``
rather than being ignored or silently falling back to a default.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .classification import ClassificationThresholds
from .config import (
    LEGACY_ROLE_TYPES,
    ConfigError,
    DedupeConfig,
    FieldSelection,
    FuzzyMatchingConfig,
    PhoneRegionConfig,
    ResourceLimits,
    UnsupportedByEngineError,
    _flatten_selection,
    _nonempty_string,
    _parse_phone_region,
    _parse_resource_limits,
    _require_object,
)

ROLE_TYPES = frozenset(
    {"person_name", "email", "phone", "organisation_name", "website", "address", "identifier", "text"}
)
PERSON_NAME_PARTS = ("given", "family")
ADDRESS_COMPONENTS = ("street", "city", "state", "postal_code", "country")
CONFLICT_POLICIES = frozenset({"blocking", "informational"})
ROLE_ID_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")

# Types whose values may drive identity evidence / exact candidate generation.
_IDENTITY_CAPABLE = frozenset({"person_name", "email", "phone", "organisation_name", "website", "identifier"})

# (identity, exact_candidate, conflict) used when a v2 role does not state them. They equal the behaviour the engine
# hard-codes for the standard Leads roles, which is why the Leads configuration needs no overrides.
_TYPE_DEFAULTS: dict[str, tuple[bool, bool, str]] = {
    "person_name": (True, True, "blocking"),
    "email": (True, True, "blocking"),
    "phone": (True, True, "informational"),
    "organisation_name": (False, False, "informational"),
    "website": (False, False, "informational"),
    "address": (False, False, "informational"),
    "identifier": (True, True, "blocking"),
    "text": (False, False, "informational"),
}

_THRESHOLD_SCORE_FIELDS = (
    "exact_score",
    "exact_coverage",
    "probable_score",
    "probable_coverage",
    "minimum_coverage",
)


@dataclass(frozen=True)
class RoleSpec:
    role_id: str
    role_type: str
    weight: float
    selection: FieldSelection
    identity: bool
    exact_candidate: bool
    conflict: str


@dataclass(frozen=True)
class ModuleConfig:
    schema_version: int
    api_name: str | None
    label: str
    record_id_field: str | None
    csv_row_id_prefix: str
    roles: tuple[RoleSpec, ...]
    weight_order: tuple[str, ...]
    phone_region: PhoneRegionConfig
    fuzzy_matching: FuzzyMatchingConfig
    thresholds: ClassificationThresholds = field(default_factory=ClassificationThresholds)
    resource_limits: ResourceLimits = field(default_factory=ResourceLimits)
    column_map: dict[str, str] = field(default_factory=dict)


def _is_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _is_strict_int(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int)


def _parse_flag(raw: dict[str, Any], key: str, default: bool, label: str) -> bool:
    value = raw.get(key, default)
    if not isinstance(value, bool):
        raise ConfigError(f"{label}.{key} must be a boolean")
    return value


def _parse_fields(raw: dict[str, Any], key: str, label: str) -> tuple[str, ...]:
    value = raw.get(key)
    if not isinstance(value, list) or not value:
        raise ConfigError(f"{label}.{key} must be a non-empty list of field API names")
    fields = tuple(_nonempty_string(item, f"{label}.{key} item") for item in value)
    if len(set(fields)) != len(fields):
        raise ConfigError(f"{label}.{key} contains a duplicate field")
    return fields


def _parse_role_selection(role_id: str, role_type: str, raw: dict[str, Any]) -> FieldSelection:
    label = f"roles.{role_id}"
    if role_type == "person_name":
        parts = [key for key in raw if key in PERSON_NAME_PARTS]
        if not parts:
            raise ConfigError(f"{label} of type person_name needs 'given' and/or 'family' fields")
        return {part: _parse_fields(raw, part, label) for part in parts}
    if role_type == "address":
        components = _require_object(raw.get("components"), f"{label}.components")
        if not components:
            raise ConfigError(f"{label}.components must not be empty")
        unknown = set(components) - set(ADDRESS_COMPONENTS)
        if unknown:
            raise ConfigError(f"{label}.components contains unsupported components: {sorted(unknown)}")
        return {name: _parse_fields(components, name, f"{label}.components") for name in components}
    return _parse_fields(raw, "fields", label)


def _parse_v2_fuzzy(role_id: str, raw: Any, selection: FieldSelection) -> FuzzyMatchingConfig:
    label = f"roles.{role_id}.fuzzy"
    block = _require_object(raw, label)
    if set(block) - {"enabled", "threshold", "parts"}:
        raise ConfigError(f"{label} contains unknown keys")
    enabled = block.get("enabled")
    if not isinstance(enabled, bool):
        raise ConfigError(f"{label}.enabled must be a boolean")
    threshold = block.get("threshold", 0.9)
    if not _is_number(threshold) or not 0 < threshold <= 1:
        raise ConfigError(f"{label}.threshold must be greater than 0 and at most 1")
    parts = block.get("parts", [])
    if not isinstance(parts, list):
        raise ConfigError(f"{label}.parts must be a list")
    parts = [_nonempty_string(part, f"{label}.parts item") for part in parts]
    if len(set(parts)) != len(parts):
        raise ConfigError(f"{label}.parts contains duplicates")
    if enabled and not parts:
        raise ConfigError(f"{label}.parts must not be empty when enabled")
    assert isinstance(selection, dict)
    for part in parts:
        if part == "full":
            if "given" not in selection or "family" not in selection:
                raise ConfigError(f"{label} part 'full' requires both given and family fields")
        elif part not in selection:
            raise ConfigError(f"{label} part is not a configured name component: {part}")
    return FuzzyMatchingConfig(enabled, float(threshold), tuple(f"{role_id}.{part}" for part in parts))


def _parse_role(role_id: Any, raw_role: Any) -> tuple[RoleSpec, FuzzyMatchingConfig | None]:
    if not isinstance(role_id, str) or not ROLE_ID_PATTERN.fullmatch(role_id):
        raise ConfigError("role identifiers must start with a letter and contain only letters, digits and underscores")
    label = f"roles.{role_id}"
    raw = _require_object(raw_role, label)
    role_type = raw.get("type")
    if not isinstance(role_type, str) or not role_type:
        raise ConfigError(f"{label}.type is required and must be a string")
    if role_type not in ROLE_TYPES:
        raise ConfigError(f"{label}.type {role_type!r} is not a supported role type; supported: {sorted(ROLE_TYPES)}")
    allowed = {"type", "weight", "identity", "exact_candidate", "conflict", "fuzzy"}
    allowed |= {"person_name": set(PERSON_NAME_PARTS), "address": {"components"}}.get(role_type, {"fields"})
    unknown = set(raw) - allowed
    if unknown:
        raise ConfigError(f"{label} contains unsupported keys for type {role_type}: {sorted(unknown)}")

    weight = raw.get("weight")
    if not _is_number(weight) or weight < 0:
        raise ConfigError(f"{label}.weight must be a finite, non-negative number")
    selection = _parse_role_selection(role_id, role_type, raw)

    default_identity, default_exact, default_conflict = _TYPE_DEFAULTS[role_type]
    identity = _parse_flag(raw, "identity", default_identity, label)
    exact_candidate = _parse_flag(raw, "exact_candidate", default_exact, label)
    conflict = raw.get("conflict", default_conflict)
    if conflict not in CONFLICT_POLICIES:
        raise ConfigError(f"{label}.conflict must be one of {sorted(CONFLICT_POLICIES)}")
    if (identity or exact_candidate) and role_type not in _IDENTITY_CAPABLE:
        raise ConfigError(f"{label}: type {role_type} cannot provide identity evidence or exact candidates")

    fuzzy = None
    if "fuzzy" in raw:
        if role_type != "person_name":
            raise ConfigError(f"{label}: fuzzy matching is only supported for type person_name")
        fuzzy = _parse_v2_fuzzy(role_id, raw["fuzzy"], selection)
    spec = RoleSpec(role_id, role_type, float(weight), selection, identity, exact_candidate, conflict)
    return spec, fuzzy


def parse_thresholds(value: Any) -> ClassificationThresholds:
    """Strictly parse ``thresholds``; an absent section keeps today's defaults."""
    if value is None:
        return ClassificationThresholds()
    raw = _require_object(value, "thresholds")
    allowed = set(_THRESHOLD_SCORE_FIELDS) | {"exact_min_identity_roles"}
    unknown = set(raw) - allowed
    if unknown:
        raise ConfigError(f"thresholds contains unknown keys: {sorted(unknown)}")
    kwargs: dict[str, Any] = {}
    for name in _THRESHOLD_SCORE_FIELDS:
        if name in raw:
            if not _is_number(raw[name]) or not 0 <= raw[name] <= 100:
                raise ConfigError(f"thresholds.{name} must be a number between 0 and 100")
            kwargs[name] = float(raw[name])
    if "exact_min_identity_roles" in raw:
        if not _is_strict_int(raw["exact_min_identity_roles"]) or raw["exact_min_identity_roles"] < 1:
            raise ConfigError("thresholds.exact_min_identity_roles must be an integer of at least 1")
        kwargs["exact_min_identity_roles"] = raw["exact_min_identity_roles"]
    thresholds = ClassificationThresholds(**kwargs)
    if thresholds.probable_score > thresholds.exact_score:
        raise ConfigError("thresholds.probable_score must not exceed thresholds.exact_score")
    if thresholds.probable_coverage > thresholds.exact_coverage:
        raise ConfigError("thresholds.probable_coverage must not exceed thresholds.exact_coverage")
    if thresholds.minimum_coverage > thresholds.probable_coverage:
        raise ConfigError("thresholds.minimum_coverage must not exceed thresholds.probable_coverage")
    return thresholds


def _parse_column_map(value: Any, source_fields: list[str], record_id_field: str | None) -> dict[str, str]:
    if value is None:
        return {}
    raw = _require_object(value, "csv")
    if set(raw) - {"column_map"}:
        raise ConfigError("csv contains unknown keys")
    mapping = _require_object(raw.get("column_map", {}), "csv.column_map")
    known = set(source_fields) | ({record_id_field} if record_id_field else set())
    column_map: dict[str, str] = {}
    for field_name, header in mapping.items():
        if field_name not in known:
            raise ConfigError(
                "csv.column_map keys must be configured fields or the record ID field; "
                f"unknown key: {field_name!r}"
            )
        if not isinstance(header, str) or not header.strip():
            raise ConfigError(f"csv.column_map[{field_name!r}] must be a non-empty CSV header name")
        column_map[field_name] = header
    required = source_fields + ([record_id_field] if record_id_field else [])
    resolved = [column_map.get(name, name) for name in required]
    if len(set(resolved)) != len(resolved):
        raise ConfigError("csv.column_map makes two configured fields read the same CSV column")
    return column_map


def parse_module_config(raw_value: Any) -> ModuleConfig:
    """Strictly validate a schema-v2 configuration. Validation does not depend on engine support."""
    raw = _require_object(raw_value, "configuration")
    unknown = set(raw) - {
        "schema_version", "module", "roles", "csv", "phone_region", "thresholds", "resource_limits",
    }
    if unknown:
        raise ConfigError(f"Unknown configuration keys: {sorted(unknown)}")
    if not _is_strict_int(raw.get("schema_version")) or raw["schema_version"] != 2:
        raise ConfigError("schema_version must be 2")

    module = _require_object(raw.get("module"), "module")
    if set(module) - {"api_name", "label", "record_id_field", "csv_row_id_prefix"}:
        raise ConfigError("module contains unknown keys")
    api_name = _nonempty_string(module.get("api_name"), "module.api_name")
    label = _nonempty_string(module.get("label", api_name), "module.label")
    record_id_field = module.get("record_id_field")
    if record_id_field is not None:
        record_id_field = _nonempty_string(record_id_field, "module.record_id_field")
    prefix = _nonempty_string(module.get("csv_row_id_prefix", "r"), "module.csv_row_id_prefix")

    raw_roles = _require_object(raw.get("roles"), "roles")
    if not raw_roles:
        raise ConfigError("roles must not be empty")
    specs: list[RoleSpec] = []
    fuzzy_blocks: list[FuzzyMatchingConfig] = []
    for role_id, raw_role in raw_roles.items():
        spec, fuzzy = _parse_role(role_id, raw_role)
        specs.append(spec)
        if fuzzy is not None:
            fuzzy_blocks.append(fuzzy)
    if len(fuzzy_blocks) > 1:
        raise ConfigError("at most one role may configure fuzzy matching")

    source_fields = [name for spec in specs for name in _flatten_selection(spec.selection)]
    if len(set(source_fields)) != len(source_fields):
        raise ConfigError("A source field cannot be assigned to multiple roles")
    if record_id_field is not None and record_id_field in source_fields:
        raise ConfigError("record_id_field cannot also be a comparison field")
    if not math.isclose(sum(spec.weight for spec in specs), 100.0, abs_tol=1e-6):
        raise ConfigError("role weights must sum to 100")

    field_roles = {spec.role_id: spec.selection for spec in specs}
    if any(spec.role_type == "phone" for spec in specs):
        phone_region = _parse_phone_region(raw.get("phone_region"), field_roles)
    elif "phone_region" in raw:
        raise ConfigError("phone_region is only valid when a role of type phone is configured")
    else:
        phone_region = PhoneRegionConfig("none", None, None, {})

    return ModuleConfig(
        schema_version=2,
        api_name=api_name,
        label=label,
        record_id_field=record_id_field,
        csv_row_id_prefix=prefix,
        roles=tuple(specs),
        weight_order=tuple(spec.role_id for spec in specs),
        phone_region=phone_region,
        fuzzy_matching=fuzzy_blocks[0] if fuzzy_blocks else FuzzyMatchingConfig(False, 0.9, ()),
        thresholds=parse_thresholds(raw.get("thresholds")),
        resource_limits=_parse_resource_limits(raw.get("resource_limits")),
        column_map=_parse_column_map(raw.get("csv"), source_fields, record_id_field),
    )


def load_module_config(path: str | Path) -> ModuleConfig:
    """Load and validate a schema-v2 JSON file without requiring engine support for its roles."""
    try:
        with Path(path).open("r", encoding="utf-8") as file:
            raw = json.load(file)
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Unable to load configuration {path}: {exc}") from exc
    return parse_module_config(raw)


def module_from_v1(config: DedupeConfig) -> ModuleConfig:
    """Map a validated legacy (schema v1) configuration into the module model."""
    roles = []
    for role_id, selection in config.field_roles.items():
        role_type = LEGACY_ROLE_TYPES[role_id]
        identity, exact_candidate, conflict = _TYPE_DEFAULTS[role_type]
        roles.append(
            RoleSpec(role_id, role_type, config.role_weights[role_id], selection, identity, exact_candidate, conflict)
        )
    return ModuleConfig(
        schema_version=config.schema_version,
        api_name=config.module_name,
        label=config.dataset_label,
        record_id_field=config.record_id_field,
        csv_row_id_prefix=config.csv_row_id_prefix,
        roles=tuple(roles),
        weight_order=tuple(config.role_weights),
        phone_region=config.phone_region,
        fuzzy_matching=config.fuzzy_matching,
        thresholds=config.thresholds,
        resource_limits=config.resource_limits,
        column_map=dict(config.column_map),
    )


def _require_executable(module: ModuleConfig) -> None:
    """Reject roles the current engine cannot honour, instead of letting them be silently inert."""
    problems = []
    for spec in module.roles:
        expected_type = LEGACY_ROLE_TYPES.get(spec.role_id)
        if expected_type is None:
            problems.append(f"role {spec.role_id!r} is not a standard role identifier")
        elif spec.role_type != expected_type:
            problems.append(f"role {spec.role_id!r} must have type {expected_type!r}, not {spec.role_type!r}")
        elif (spec.identity, spec.exact_candidate, spec.conflict) != _TYPE_DEFAULTS[spec.role_type]:
            problems.append(f"role {spec.role_id!r} overrides identity/exact_candidate/conflict behaviour")
    if problems:
        raise UnsupportedByEngineError(
            "Configuration is valid but needs the role-type engine, which is not available yet: "
            + "; ".join(problems)
        )


def compile_for_engine(module: ModuleConfig) -> DedupeConfig:
    """Compile the module model into the configuration object consumed by the unchanged matching engine."""
    _require_executable(module)
    weights = {spec.role_id: spec.weight for spec in module.roles}
    return DedupeConfig(
        schema_version=module.schema_version,
        dataset_label=module.label,
        module_name=module.api_name,
        record_id_field=module.record_id_field,
        csv_row_id_prefix=module.csv_row_id_prefix,
        field_roles={spec.role_id: spec.selection for spec in module.roles},
        role_weights={role_id: weights[role_id] for role_id in module.weight_order},
        phone_region=module.phone_region,
        fuzzy_matching=module.fuzzy_matching,
        resource_limits=module.resource_limits,
        thresholds=module.thresholds,
        column_map=dict(module.column_map),
    )
