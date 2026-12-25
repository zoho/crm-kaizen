"""Minimal JSON-Schema subset validator for the Find and Merge specification.

Supports exactly the keywords the published schemas use: type, properties,
required, additionalProperties, items, enum, pattern, minItems, maxItems,
minLength, maxLength and oneOf (``format`` is ignored). An unsupported keyword
raises ``ValueError`` so a spec change can never be silently skipped. No
third-party library is used.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

_SUPPORTED = {
    "type", "properties", "required", "additionalProperties", "items", "enum",
    "pattern", "minItems", "maxItems", "minLength", "maxLength", "oneOf", "format",
}


@dataclass(frozen=True)
class SchemaIssue:
    path: str
    message: str


def _is_type(value: Any, name: str) -> bool:
    if name == "object":
        return isinstance(value, dict)
    if name == "array":
        return isinstance(value, list)
    if name == "string":
        return isinstance(value, str)
    if name == "null":
        return value is None
    if name == "boolean":
        return isinstance(value, bool)
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    raise ValueError(f"unsupported schema type {name!r}")


def _pattern_matches(pattern: str, value: str) -> bool:
    # "^...$" is treated as a full match so a trailing newline cannot slip through.
    if pattern.startswith("^") and pattern.endswith("$"):
        return re.fullmatch(pattern[1:-1], value) is not None
    return re.search(pattern, value) is not None


def _walk(value: Any, schema: dict, path: str, issues: list[SchemaIssue]) -> None:
    unknown = set(schema) - _SUPPORTED
    if unknown:
        raise ValueError(f"unsupported schema keyword(s) {sorted(unknown)} at {path}")
    if "oneOf" in schema:
        matches = 0
        for option in schema["oneOf"]:
            trial: list[SchemaIssue] = []
            _walk(value, option, path, trial)
            matches += not trial
        if matches != 1:
            issues.append(SchemaIssue(path, f"does not match exactly one allowed shape (matched {matches})"))
        return
    expected = schema.get("type")
    if expected is not None and not _is_type(value, expected):
        issues.append(SchemaIssue(path, f"expected {expected}, got {type(value).__name__}"))
        return
    if "enum" in schema and value not in schema["enum"]:
        issues.append(SchemaIssue(path, f"{value!r} is not one of {schema['enum']}"))
    if isinstance(value, str):
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            issues.append(SchemaIssue(path, f"longer than {schema['maxLength']} characters"))
        if "minLength" in schema and len(value) < schema["minLength"]:
            issues.append(SchemaIssue(path, f"shorter than {schema['minLength']} characters"))
        if "pattern" in schema and not _pattern_matches(schema["pattern"], value):
            issues.append(SchemaIssue(path, f"does not match pattern {schema['pattern']}"))
    if isinstance(value, list):
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            issues.append(SchemaIssue(path, f"more than {schema['maxItems']} items"))
        if "minItems" in schema and len(value) < schema["minItems"]:
            issues.append(SchemaIssue(path, f"fewer than {schema['minItems']} items"))
        if "items" in schema:
            for index, item in enumerate(value):
                _walk(item, schema["items"], f"{path}[{index}]", issues)
    if isinstance(value, dict):
        for name in schema.get("required", ()):
            if name not in value:
                issues.append(SchemaIssue(f"{path}.{name}", "required property is missing"))
        properties = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            for name in value:
                if name not in properties:
                    issues.append(SchemaIssue(f"{path}.{name}", "property is not allowed by the specification"))
        for name, sub in properties.items():
            if name in value:
                _walk(value[name], sub, f"{path}.{name}", issues)


def validate(instance: Any, schema: dict, path: str = "$") -> list[SchemaIssue]:
    """Return every violation of ``schema`` found in ``instance`` (empty if valid)."""
    issues: list[SchemaIssue] = []
    _walk(instance, schema, path, issues)
    return issues
