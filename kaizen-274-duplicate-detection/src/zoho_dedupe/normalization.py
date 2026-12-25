"""Field-specific normalization helpers; no candidate matching is performed."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

import phonenumbers
from phonenumbers import NumberParseException

from .config import DedupeConfig
from .countries import canonical_subdivision_code

_LEGAL_SUFFIXES = (
    ("private", "limited"),
    ("pvt", "ltd"),
    ("incorporated",),
    ("corporation",),
    ("company",),
    ("limited",),
    ("ltd",),
    ("inc",),
    ("corp",),
    ("llc",),
    ("co",),
)

_ADDRESS_EXPANSIONS = {
    "ave": "avenue",
    "blvd": "boulevard",
    "dr": "drive",
    "ln": "lane",
    "rd": "road",
    "st": "street",
    "w": "west",
}


# Explicit, country-scoped city aliases (country code -> normalised variant -> canonical normalised city).
# A city is rewritten only when its record's country is recognised and listed here.
_CITY_ALIASES: dict[str, dict[str, str]] = {
    "IN": {"bangalore": "bengaluru", "bengaluru": "bengaluru"},
}


@dataclass(frozen=True)
class NormalizedPhone:
    value: str | None
    comparable: bool
    reason: str | None
    region: str | None


def normalize_text(value: str | None) -> str | None:
    """Case-fold text, remove diacritics, and normalize punctuation/spacing."""
    if value is None or not value.strip():
        return None
    decomposed = unicodedata.normalize("NFKD", value).casefold()
    output: list[str] = []
    for char in decomposed:
        if unicodedata.combining(char):
            continue
        if char.isalnum():
            output.append(char)
        elif char in {"'", "’", "ʼ"}:
            continue
        else:
            output.append(" ")
    normalized = re.sub(r"\s+", " ", "".join(output)).strip()
    return normalized or None


def normalize_email(value: str | None) -> str | None:
    """Normalize an email address for comparison without changing its source."""
    if value is None or not value.strip():
        return None
    return value.strip().casefold()


def _split_camel_case(value: str) -> str:
    """Insert a space at lowercase-to-uppercase boundaries that follow at least two lowercase letters.

    ``BrightPath`` becomes ``Bright Path``. Short prefixes such as ``eBay``, ``iPhone`` and ``McDonald`` are left
    alone, and runs of capitals (``IBM``) are never split.
    """
    pieces: list[str] = []
    lowercase_run = 0
    for char in unicodedata.normalize("NFC", value):
        if char.isupper() and lowercase_run >= 2:
            pieces.append(" ")
        pieces.append(char)
        lowercase_run = lowercase_run + 1 if char.islower() else 0
    return "".join(pieces)


def normalize_company(value: str | None) -> str | None:
    """Normalize CamelCase boundaries, company punctuation and common trailing legal suffixes."""
    if value is None:
        return None
    normalized = normalize_text(_split_camel_case(value))
    if normalized is None:
        return None
    tokens = normalized.split()
    changed = True
    while changed:
        changed = False
        for suffix in _LEGAL_SUFFIXES:
            if len(tokens) >= len(suffix) and tuple(tokens[-len(suffix) :]) == suffix:
                del tokens[-len(suffix) :]
                changed = True
                break
    return " ".join(tokens) or None


def normalize_website(value: str | None) -> str | None:
    """Remove URL scheme, leading www, and trailing slash for comparison."""
    if value is None or not value.strip():
        return None
    raw = value.strip()
    parsed = urlsplit(raw if "://" in raw else f"//{raw}")
    host = parsed.hostname
    if not host:
        return normalize_text(raw)
    host = host.casefold()
    if host.startswith("www."):
        host = host[4:]
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is not None:
        host = f"{host}:{port}"
    path = parsed.path.rstrip("/")
    suffix = f"{path}?{parsed.query}" if parsed.query else path
    return f"{host}{suffix}" or None


def normalize_address_component(value: str | None) -> str | None:
    """Normalize common street abbreviations and text formatting."""
    normalized = normalize_text(value)
    if normalized is None:
        return None
    tokens = normalized.split()
    return " ".join(_ADDRESS_EXPANSIONS.get(token, token) for token in tokens)


def normalize_state(value: str | None, country_code: str | None) -> str | None:
    """Resolve a state name or abbreviation to its ISO 3166-2 code, using the record's own country.

    With no recognised country, or a value that is not a known subdivision of that country, the result is the
    ordinary ``normalize_text`` output. The country is never inferred from the state.
    """
    normalized = normalize_text(value)
    if normalized is None:
        return None
    return canonical_subdivision_code(normalized, country_code) or normalized


def normalize_city(value: str | None, country_code: str | None) -> str | None:
    """Apply the explicit country-scoped city aliases; otherwise return ``normalize_text`` output."""
    normalized = normalize_text(value)
    if normalized is None or country_code is None:
        return normalized
    return _CITY_ALIASES.get(country_code, {}).get(normalized, normalized)


def _phone_region(
    config: DedupeConfig,
    record_values: Mapping[str, object],
) -> str | None:
    region_config = config.phone_region
    if region_config.mode == "fixed":
        return region_config.region
    if region_config.mode != "country_field" or region_config.field_role is None:
        return None

    for field in config.fields_for_path(region_config.field_role):
        value = record_values.get(field)
        if isinstance(value, str) and value.strip():
            return config.region_for_country(value)
    return None


def normalize_phone(
    value: str | int | None,
    config: DedupeConfig,
    record_values: Mapping[str, object],
) -> NormalizedPhone:
    """Normalize a phone to E.164 or explain why it is not comparable.

    A leading ``+`` or ``00`` identifies an international number and therefore
    does not require a default region. Local/national numbers require an
    explicitly configured fixed region or a resolvable country-field mapping.
    """
    if value is None or isinstance(value, bool):
        return NormalizedPhone(None, False, "missing_or_invalid_value", None)
    raw = str(value).strip()
    if not raw:
        return NormalizedPhone(None, False, "missing_or_invalid_value", None)

    international = raw.startswith("+") or raw.startswith("00")
    parse_value = f"+{raw[2:]}" if raw.startswith("00") else raw
    region = None if international else _phone_region(config, record_values)
    if not international and region is None:
        return NormalizedPhone(None, False, "region_unresolved", None)

    try:
        parsed = phonenumbers.parse(parse_value, region)
    except NumberParseException:
        return NormalizedPhone(None, False, "invalid_phone_number", region)
    if not phonenumbers.is_possible_number(parsed):
        return NormalizedPhone(None, False, "impossible_phone_number", region)

    normalized = phonenumbers.format_number(
        parsed, phonenumbers.PhoneNumberFormat.E164
    )
    if parsed.extension:
        normalized = f"{normalized};ext={parsed.extension}"
    resolved_region = (
        phonenumbers.region_code_for_number(parsed)
        if international
        else region
    )
    return NormalizedPhone(normalized, True, None, resolved_region)
