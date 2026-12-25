from __future__ import annotations

import csv
import json
import os
import stat
from pathlib import Path

import pytest

from zoho_dedupe.candidate_matching import generate_candidates
from zoho_dedupe.classification import classify_candidate_pair
from zoho_dedupe.config import load_config
from zoho_dedupe.crm.__main__ import _write_provenance
from zoho_dedupe.evaluation import write_report
from zoho_dedupe.grouping import group_classified_pairs
from zoho_dedupe.inputs import Dataset, Record
from zoho_dedupe.pipeline import run_pipeline
from zoho_dedupe.reporting import CSV_REPORT_FILENAMES, build_report, export_csv_report
from zoho_dedupe.scoring import score_candidate_pair
from zoho_dedupe.secure_output import (
    csv_safe,
    csv_safe_mapping,
    csv_safe_row,
    ensure_private_directory,
    open_private_text,
)

ROOT = Path(__file__).parents[1]
CONFIG = ROOT / "config.example.json"
FIXTURE = ROOT / "tests" / "fixtures" / "leads_synthetic.csv"

HOSTILE_IDS = (
    "=HYPERLINK(\"http://x.invalid\",\"c\")",
    "+evil",
    "-evil",
    "@SUM(1+1)",
    "  =leading-space",
    "\t=leading-tab",
)


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def open_umask():
    """A permissive umask proves permissions do not depend on the caller's umask."""
    previous = os.umask(0o000)
    yield
    os.umask(previous)


def looks_like_formula(cell: str) -> bool:
    """Independent check used by the tests: first non-blank character is a formula trigger."""
    stripped = cell.lstrip(" \t\r\n\x0b\x0c\u00a0\u200b\ufeff")
    return bool(stripped) and stripped[0] in "=+-@"


# --- csv_safe -----------------------------------------------------------------------

@pytest.mark.parametrize(
    "value",
    [
        "=1+1", "+1 415 555 0101", "-5", "@SUM(A1)", "  =x", "\t=x", "\r\n=x", "\u00a0+x",
        "\u200b=x", "\ufeff@x", "＝cmd", "＋1", "＠x", "=", "+", "-", "@",
    ],
)
def test_formula_like_text_is_neutralised(value: str) -> None:
    result = csv_safe(value)

    assert result == "'" + value
    assert not looks_like_formula(result)


@pytest.mark.parametrize(
    "value",
    ["Alice", "a=b", "x-1", "user@example.test", "1+1", "'=already text", "", "   ", "\t", "(=x)"],
)
def test_ordinary_text_is_left_unchanged(value: str) -> None:
    assert csv_safe(value) == value


@pytest.mark.parametrize("value", [None, 0, -5, -1.5, True, 3.14])
def test_non_text_values_are_not_altered(value) -> None:
    assert csv_safe(value) is value


def test_helpers_do_not_mutate_their_input() -> None:
    row = {"id": "=x", "n": -1, "name": "Ana"}
    sequence = ["=x", -1, "Ana"]

    assert csv_safe_mapping(row) == {"id": "'=x", "n": -1, "name": "Ana"}
    assert csv_safe_row(sequence) == ["'=x", -1, "Ana"]
    assert row == {"id": "=x", "n": -1, "name": "Ana"}
    assert sequence == ["=x", -1, "Ana"]


# --- exported reports ---------------------------------------------------------------

def _hostile_dataset(config) -> Dataset:
    def lead(record_id: str) -> Record:
        values = {field: None for field in config.source_fields()}
        values.update(
            First_Name="Ana", Last_Name="Lopez", Email="ana@example.test",
            Company="=1+1", Website="@evil.invalid", Street="-12 Main St",
        )
        return Record(record_id, values)

    return Dataset(tuple(lead(record_id) for record_id in HOSTILE_IDS), "synthetic")


def _hostile_report(config):
    dataset = _hostile_dataset(config)
    candidates = generate_candidates(dataset, config)
    results = tuple(
        classify_candidate_pair(c, score_candidate_pair(c, config)) for c in candidates
    )
    grouping = group_classified_pairs([r.record_id for r in dataset.records], results)
    return dataset, candidates, build_report(dataset, results, grouping=grouping)


def test_exported_csv_cells_never_start_with_a_formula_character(tmp_path, open_umask) -> None:
    config = load_config(CONFIG)
    _, _, report = _hostile_report(config)

    paths = export_csv_report(report, tmp_path / "reports")

    seen_ids = set()
    for path in paths:
        with path.open(encoding="utf-8", newline="") as file:
            cells = [cell for row in csv.reader(file) for cell in row]
        assert cells, path.name
        assert not [cell for cell in cells if looks_like_formula(cell)], path.name
        seen_ids |= {cell for cell in cells if cell.lstrip("'") in HOSTILE_IDS}
    # The hostile IDs are present (escaped, not dropped) so reviewers can still find them.
    assert {"'" + record_id for record_id in HOSTILE_IDS} <= seen_ids


def test_escaping_happens_at_export_only_and_engine_values_are_unchanged(tmp_path) -> None:
    config = load_config(CONFIG)
    dataset, candidates, report = _hostile_report(config)

    export_csv_report(report, tmp_path / "reports")

    assert {r.record_id for r in dataset.records} == set(HOSTILE_IDS)
    assert {c.left_record_id for c in candidates} | {c.right_record_id for c in candidates} <= set(HOSTILE_IDS)
    assert all(record.values["Company"] == "=1+1" for record in dataset.records)
    ids_in_report = {item["left_record_id"] for item in report["pair_results"]}
    assert ids_in_report <= set(HOSTILE_IDS) and ids_in_report
    # The JSON report is not a CSV and keeps the original values.
    assert json.dumps(report).count("=HYPERLINK") > 0


def test_csv_export_keeps_every_existing_row_and_header(tmp_path) -> None:
    config = load_config(CONFIG)
    _, _, report = _hostile_report(config)

    paths = export_csv_report(report, tmp_path / "reports")

    assert [p.name for p in paths] == list(CSV_REPORT_FILENAMES)
    with (tmp_path / "reports" / "pair_details.csv").open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    assert len(rows) == len(report["pair_results"])


def test_evaluation_csv_neutralises_formulas_and_is_private(tmp_path, open_umask) -> None:
    report = {
        "missed_duplicates": [{"left": "=cmd", "right": "+evil", "category": "-x", "classification": "@y"}],
        "false_positives": [{"left": " =a", "right": "b", "score": -3.5}],
        "possible_duplicate_false_positives": [],
    }

    json_path, csv_path = write_report(report, tmp_path / "evaluation")

    with csv_path.open(encoding="utf-8", newline="") as file:
        cells = [cell for row in csv.reader(file) for cell in row]
    assert "'=cmd" in cells and "'+evil" in cells and "'-x" in cells and "'@y" in cells and "' =a" in cells
    assert [cell for cell in cells if looks_like_formula(cell)] == ["-3.5"]
    assert json.loads(json_path.read_text(encoding="utf-8"))["missed_duplicates"][0]["left"] == "=cmd"
    assert mode(json_path) == mode(csv_path) == 0o600
    assert mode(tmp_path / "evaluation") == 0o700


def test_crm_provenance_csv_is_escaped_and_private(tmp_path, open_umask) -> None:
    target = tmp_path / "provenance.csv"

    _write_provenance(target, {"=id1": {"Created_Time": "-1", "content_sha256": "abc"}})

    with target.open(encoding="utf-8", newline="") as file:
        rows = list(csv.reader(file))
    assert rows[1] == ["'=id1", "'-1", "abc"]
    assert mode(target) == 0o600


# --- permissions --------------------------------------------------------------------

def test_new_directories_are_private_whatever_the_umask(tmp_path, open_umask) -> None:
    target = ensure_private_directory(tmp_path / "a" / "b" / "reports")

    assert mode(target) == 0o700


def test_existing_directories_keep_their_mode(tmp_path) -> None:
    existing = tmp_path / "shared"
    existing.mkdir()
    existing.chmod(0o755)

    ensure_private_directory(existing)

    assert mode(existing) == 0o755


def test_private_files_are_created_0600_and_exclusive_creation_is_enforced(tmp_path, open_umask) -> None:
    path = tmp_path / "report.json"

    with open_private_text(path, exclusive=True) as file:
        file.write("{}")

    assert mode(path) == 0o600
    with pytest.raises(FileExistsError):
        open_private_text(path, exclusive=True)
    assert path.read_text() == "{}"


def test_overwriting_an_existing_file_tightens_its_mode(tmp_path) -> None:
    path = tmp_path / "old.csv"
    path.write_text("old")
    path.chmod(0o644)

    with open_private_text(path, exclusive=False) as file:
        file.write("new")

    assert path.read_text() == "new"
    assert mode(path) == 0o600


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="O_NOFOLLOW is unavailable")
@pytest.mark.parametrize("exclusive", [True, False])
def test_symlinks_at_the_target_path_are_refused(tmp_path, exclusive) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me")
    link = tmp_path / "report.csv"
    link.symlink_to(victim)

    with pytest.raises(OSError):
        open_private_text(link, exclusive=exclusive)
    assert victim.read_text() == "keep me"


def test_csv_report_files_and_new_directory_are_private(tmp_path, open_umask) -> None:
    config = load_config(CONFIG)
    _, _, report = _hostile_report(config)

    paths = export_csv_report(report, tmp_path / "new" / "reports")

    assert mode(tmp_path / "new" / "reports") == 0o700
    assert [mode(path) for path in paths] == [0o600] * len(paths)


def test_pipeline_reports_are_private_from_creation(tmp_path, open_umask) -> None:
    result = run_pipeline(FIXTURE, CONFIG, tmp_path / "run" / "reports", include_grouping=True)

    assert mode(tmp_path / "run" / "reports") == 0o700
    files = [result.json_report_path, *result.csv_report_paths]
    assert len(files) == 7
    assert [mode(path) for path in files] == [0o600] * 7


def test_pipeline_into_an_existing_directory_keeps_it_but_writes_private_files(tmp_path, open_umask) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o755)

    result = run_pipeline(FIXTURE, CONFIG, shared)

    assert mode(shared) == 0o755
    assert all(mode(path) == 0o600 for path in [result.json_report_path, *result.csv_report_paths])


def test_pipeline_still_refuses_to_overwrite(tmp_path) -> None:
    run_pipeline(FIXTURE, CONFIG, tmp_path / "out")

    with pytest.raises(FileExistsError):
        run_pipeline(FIXTURE, CONFIG, tmp_path / "out")
