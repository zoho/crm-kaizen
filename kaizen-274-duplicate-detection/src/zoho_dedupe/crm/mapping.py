"""Map CRM Lead records to the engine's ``Dataset`` input structure."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from ..inputs import Dataset, Record
from .errors import CrmMappingError

SOURCE_LABEL = "zoho_crm:Leads"
# Provenance columns requested next to (never instead of) the matching fields.
PROVENANCE_FIELDS = ("Created_Time",)
FINGERPRINT_COLUMN = "content_sha256"


@dataclass(frozen=True)
class LeadsFetchResult:
    dataset: Dataset
    fetched_count: int
    # Leads that had none of the configured fields populated; not in dataset.
    skipped_record_ids: tuple[str, ...]
    # Validated against the token response; safe to display.
    granted_scope: str | None = None
    # Host requests were actually sent to (the approved API host).
    api_host: str | None = None
    # Host named by the token's api_domain (may differ for the local environment).
    token_api_domain_host: str | None = None
    # CRM id -> provenance values for every fetched Lead (including skipped
    # ones). Never used by matching and never part of ``dataset``.
    provenance: Mapping[str, Mapping[str, str | None]] = field(default_factory=dict)


def _field_value(record_id: str, field: str, raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return str(raw)
    raise CrmMappingError(
        f"Lead {record_id}: field {field!r} has unsupported type "
        f"{type(raw).__name__}"
    )


def content_fingerprint(values: Mapping[str, str | None], fields: Sequence[str]) -> str:
    """SHA-256 of the case-folded, whitespace-collapsed configured field values.

    Lets a CRM record be compared with a source file without writing the
    personal data itself. Fields are taken in the given order.
    """
    parts = ["" if values.get(f) is None else " ".join(values[f].split()).casefold()
             for f in fields]
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def build_provenance(
    raw_records: Sequence[Mapping[str, Any]],
    fields: Sequence[str],
    provenance_fields: Sequence[str],
) -> dict[str, dict[str, str | None]]:
    """Provenance values and a content fingerprint for every fetched Lead."""
    provenance: dict[str, dict[str, str | None]] = {}
    for raw in raw_records:
        record_id = raw["id"]
        values = {f: _field_value(record_id, f, raw.get(f)) for f in fields}
        entry = {
            name: _field_value(record_id, name, raw.get(name))
            for name in provenance_fields
        }
        entry[FINGERPRINT_COLUMN] = content_fingerprint(values, fields)
        provenance[record_id] = entry
    return provenance


def leads_to_dataset(
    raw_records: Sequence[Mapping[str, Any]], fields: Sequence[str]
) -> LeadsFetchResult:
    """Build a ``Dataset`` keyed by the original CRM record IDs.

    Missing or null fields become ``None``. Existing CSV loading is untouched.
    """
    records: list[Record] = []
    skipped: list[str] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_records):
        record_id = raw.get("id")
        if not isinstance(record_id, str) or not record_id.strip():
            raise CrmMappingError(
                f"CRM record at position {index} has no string 'id'"
            )
        if record_id in seen:
            raise CrmMappingError(f"Duplicate CRM record ID {record_id!r}")
        seen.add(record_id)

        values = {
            field: _field_value(record_id, field, raw.get(field)) for field in fields
        }
        if not any(v is not None and v.strip() for v in values.values()):
            skipped.append(record_id)
            continue
        records.append(Record(record_id=record_id, values=values))

    return LeadsFetchResult(
        dataset=Dataset(records=tuple(records), source=SOURCE_LABEL),
        fetched_count=len(raw_records),
        skipped_record_ids=tuple(skipped),
    )
