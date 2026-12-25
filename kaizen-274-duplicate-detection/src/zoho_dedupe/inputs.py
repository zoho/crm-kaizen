"""CSV input loading and validation."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path

from .config import DedupeConfig


class InputValidationError(ValueError):
    """Raised when a CSV file does not satisfy the input contract."""


@dataclass(frozen=True)
class Record:
    record_id: str
    values: dict[str, str | None]


@dataclass(frozen=True)
class Dataset:
    records: tuple[Record, ...]
    source: str


def load_csv(path: str | Path, config: DedupeConfig) -> Dataset:
    """Load selected CSV columns while preserving original cell values."""
    source_path = Path(path)
    try:
        file = source_path.open("r", encoding="utf-8-sig", newline="")
    except OSError as exc:
        raise InputValidationError(f"Unable to open CSV {source_path}: {exc}") from exc

    with file:
        reader = csv.reader(file, strict=True)
        try:
            headers = next(reader)
        except StopIteration as exc:
            raise InputValidationError("CSV file is empty") from exc
        except csv.Error as exc:
            raise InputValidationError(f"Invalid CSV header: {exc}") from exc

        if not headers or any(not header.strip() for header in headers):
            raise InputValidationError("CSV headers must be non-empty")
        if len(set(headers)) != len(headers):
            raise InputValidationError("CSV contains duplicate headers")

        # Canonical (configured) field name -> CSV header; identity unless csv.column_map renames it.
        def header_for(field_name: str) -> str:
            return config.column_map.get(field_name, field_name)

        required_fields = {header_for(name) for name in config.source_fields()}
        if config.record_id_field is not None:
            required_fields.add(header_for(config.record_id_field))
        missing_fields = required_fields - set(headers)
        if missing_fields:
            raise InputValidationError(
                f"CSV is missing configured columns: {sorted(missing_fields)}"
            )

        records: list[Record] = []
        seen_ids: set[str] = set()
        data_row_number = 0
        try:
            for row in reader:
                data_row_number += 1
                if len(row) > len(headers):
                    raise InputValidationError(
                        f"CSV data row {data_row_number} has more cells than headers"
                    )
                row.extend([None] * (len(headers) - len(row)))
                row_data = dict(zip(headers, row, strict=True))

                if config.record_id_field is None:
                    record_id = (
                        f"{config.csv_row_id_prefix}{data_row_number:02d}"
                    )
                else:
                    raw_id = row_data[header_for(config.record_id_field)]
                    if raw_id is None or not raw_id.strip():
                        raise InputValidationError(
                            f"CSV data row {data_row_number} has an empty record ID"
                        )
                    record_id = raw_id.strip()

                if record_id in seen_ids:
                    raise InputValidationError(
                        f"Duplicate record ID {record_id!r} at data row "
                        f"{data_row_number}"
                    )
                seen_ids.add(record_id)

                values = {
                    field: row_data[header_for(field)]
                    for field in config.source_fields()
                }
                if not any(
                    value is not None and value.strip()
                    for value in values.values()
                ):
                    raise InputValidationError(
                        f"CSV data row {data_row_number} has no selected values"
                    )
                records.append(Record(record_id=record_id, values=values))
        except csv.Error as exc:
            raise InputValidationError(f"Invalid CSV data: {exc}") from exc

    return Dataset(records=tuple(records), source=str(source_path))
