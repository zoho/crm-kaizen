"""Country-name and ISO-code normalization for explicit phone-region maps."""

from __future__ import annotations

import re
from collections.abc import Mapping
from functools import lru_cache

import pycountry

_ALIASES = {
    "america": "US",
    "britain": "GB",
    "great britain": "GB",
    "korea south": "KR",
    "republic of korea": "KR",
    "russian federation": "RU",
    "u a e": "AE",
    "u k": "GB",
    "u s": "US",
    "u s a": "US",
    "uae": "AE",
    "uk": "GB",
    "united states of america": "US",
    "viet nam": "VN",
}


def _country_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()


def canonical_country_code(value: str) -> str | None:
    """Return an ISO alpha-2 code for a recognized name or ISO code."""
    key = _country_key(value)
    if not key:
        return None

    alias_code = _ALIASES.get(key)
    if alias_code is not None:
        return alias_code

    try:
        return pycountry.countries.lookup(value.strip()).alpha_2
    except LookupError:
        return None


def canonical_country_mapping(
    mapping: Mapping[str, str],
) -> dict[str, str]:
    """Canonicalize mapping keys and reject contradictory country aliases."""
    normalized: dict[str, str] = {}
    for country, region in mapping.items():
        code = canonical_country_code(country)
        if code is None:
            raise ValueError(f"Unrecognized country name or ISO code: {country!r}")

        prior = normalized.get(code)
        if prior is not None and prior != region:
            raise ValueError(
                f"Country aliases for {code} map to conflicting regions "
                f"{prior!r} and {region!r}"
            )
        normalized[code] = region
    return normalized


def region_for_country(
    country_value: str | None,
    country_to_region: Mapping[str, str],
) -> str | None:
    """Resolve a country value through a canonicalized explicit mapping."""
    if country_value is None:
        return None
    country_code = canonical_country_code(country_value)
    if country_code is None:
        return None
    return country_to_region.get(country_code)



@lru_cache(maxsize=None)
def _subdivision_index(country_code: str) -> dict[str, str]:
    """Map normalised subdivision names and code suffixes (``ca``, ``california``) to ISO 3166-2 codes.

    Built from ``pycountry``. A key that would resolve to more than one subdivision of the country is dropped
    instead of guessed.
    """
    from .normalization import normalize_text  # imported lazily: normalization imports config, which imports this module

    candidates: dict[str, set[str]] = {}
    for subdivision in pycountry.subdivisions.get(country_code=country_code) or ():
        suffix = subdivision.code.partition("-")[2]
        for text in (subdivision.name, suffix):
            key = normalize_text(text)
            if key:
                candidates.setdefault(key, set()).add(subdivision.code)
    return {key: next(iter(codes)) for key, codes in candidates.items() if len(codes) == 1}


def canonical_subdivision_code(normalized_value: str, country_code: str | None) -> str | None:
    """Return the ISO 3166-2 code (for example ``US-CA``) for a normalised state name or abbreviation.

    ``normalized_value`` must already be ``normalize_text`` output. The country must be known: a subdivision
    is never resolved without it, and an unrecognised value returns ``None``.
    """
    if not country_code or not normalized_value:
        return None
    return _subdivision_index(country_code).get(normalized_value)
