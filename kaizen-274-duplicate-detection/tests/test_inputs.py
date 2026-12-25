from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from zoho_dedupe.config import config_from_dict, load_config
from zoho_dedupe.inputs import InputValidationError, load_csv

ROOT = Path(__file__).parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "leads_synthetic.csv"


def _config():
    return load_config(ROOT / "config.example.json")


def _fixture_rows() -> list[dict[str, str]]:
    with FIXTURE.open(encoding="utf-8", newline="") as file:
        return list(csv.DictReader(file))


def test_loads_all_20_synthetic_rows_with_stable_fixture_ids() -> None:
    dataset = load_csv(FIXTURE, _config())

    assert len(dataset.records) == 20
    assert dataset.records[0].record_id == "r01"
    assert dataset.records[-1].record_id == "r20"
    assert dataset.records[0].values["Email"] == _fixture_rows()[0]["Email"]


def test_preserves_original_values_and_blank_cells() -> None:
    dataset = load_csv(FIXTURE, _config())
    fixture_rows = _fixture_rows()

    assert dataset.records[1].values["Email"] == fixture_rows[1]["Email"]
    assert dataset.records[3].values["Mobile"] == fixture_rows[3]["Mobile"]


def test_missing_configured_column_is_reported(tmp_path: Path) -> None:
    path = tmp_path / "missing.csv"
    path.write_text("First_Name,Last_Name\nAva,Johnson\n", encoding="utf-8")

    with pytest.raises(InputValidationError, match="missing configured columns"):
        load_csv(path, _config())


def test_duplicate_csv_headers_are_rejected(tmp_path: Path) -> None:
    path = tmp_path / "duplicate_headers.csv"
    path.write_text("First_Name,First_Name,Last_Name\n,,\n", encoding="utf-8")

    with pytest.raises(InputValidationError, match="duplicate headers"):
        load_csv(path, _config())


def test_extra_cells_are_rejected(tmp_path: Path) -> None:
    path = tmp_path / "extra.csv"
    config = _config()
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(config.source_fields())
        writer.writerow(["value"] * len(config.source_fields()) + ["unexpected"])

    with pytest.raises(InputValidationError, match="more cells than headers"):
        load_csv(path, config)


def test_empty_selected_record_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "blank_record.csv"
    config = _config()
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(config.source_fields())
        writer.writerow([""] * len(config.source_fields()))

    with pytest.raises(InputValidationError, match="no selected values"):
        load_csv(path, config)


def test_explicit_duplicate_record_ids_are_rejected(tmp_path: Path) -> None:
    raw = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
    raw["dataset"]["record_id_field"] = "Lead_ID"
    config = config_from_dict(raw)
    path = tmp_path / "duplicate_ids.csv"
    columns = ["Lead_ID", *config.source_fields()]
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=columns)
        writer.writeheader()
        row = {field: "value" for field in config.source_fields()}
        writer.writerow({"Lead_ID": "same", **row})
        writer.writerow({"Lead_ID": "same", **row})

    with pytest.raises(InputValidationError, match="Duplicate record ID"):
        load_csv(path, config)
