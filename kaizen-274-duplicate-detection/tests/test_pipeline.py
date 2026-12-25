from __future__ import annotations

import json
from pathlib import Path

import pytest

from zoho_dedupe.pipeline import run_pipeline

ROOT = Path(__file__).parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "leads_synthetic.csv"
CONFIG = ROOT / "config.example.json"


def test_pipeline_runs_all_stages_and_exports_reports(tmp_path: Path) -> None:
    output_directory = tmp_path / "run"

    result = run_pipeline(
        FIXTURE, CONFIG, output_directory, include_grouping=True,
    )
    report_from_disk = json.loads(
        result.json_report_path.read_text(encoding="utf-8")
    )

    assert result.report == report_from_disk
    assert result.candidate_pair_count == report_from_disk["summary"][
        "classified_pair_count"
    ]
    assert result.candidate_pair_count == report_from_disk["summary"][
        "classification_result_count"
    ]
    assert report_from_disk["summary"]["records_analyzed"] == 20
    assert report_from_disk["reporting_mode"] == "grouped"
    assert report_from_disk["groups"]
    assert report_from_disk["summary"]["review_link_count"] == len(
        report_from_disk["review_links"]
    )
    assert result.json_report_path.is_file()
    assert len(result.csv_report_paths) == 6
    assert all(path.is_file() for path in result.csv_report_paths)
    assert set(result.stage_timings_seconds) == {
        "configuration_loading",
        "input_loading_and_validation",
        "candidate_generation",
        "scoring",
        "classification",
        "grouping",
        "report_building_and_validation",
        "report_export",
        "total",
    }

    group_members = [
        record_id
        for group in report_from_disk["groups"]
        for record_id in group["record_ids"]
    ]
    assert len(group_members) == len(set(group_members))
    assert all("unique" not in record for record in report_from_disk["unassigned_records"])
    for collection in (
        report_from_disk["groups"],
        report_from_disk["review_links"],
    ):
        for relation in collection:
            for pair_result in relation["pair_results"]:
                for comparison in pair_result["comparison_evidence"]:
                    assert "left_values" in comparison
                    assert "right_values" in comparison


def test_pipeline_reports_are_deterministic_across_runs(tmp_path: Path) -> None:
    first = run_pipeline(FIXTURE, CONFIG, tmp_path / "first")
    second = run_pipeline(FIXTURE, CONFIG, tmp_path / "second")

    assert first.report == second.report
    assert first.json_report_path.read_bytes() == second.json_report_path.read_bytes()
    assert [path.name for path in first.csv_report_paths] == [
        path.name for path in second.csv_report_paths
    ]
    assert [path.read_bytes() for path in first.csv_report_paths] == [
        path.read_bytes() for path in second.csv_report_paths
    ]
    assert "stage_timings_seconds" not in first.report


def test_pipeline_refuses_to_overwrite_existing_report_files(
    tmp_path: Path,
) -> None:
    output_directory = tmp_path / "existing"
    output_directory.mkdir()
    report_path = output_directory / "report.json"
    report_path.write_text("preserve", encoding="utf-8")

    with pytest.raises(FileExistsError, match="Refusing to overwrite"):
        run_pipeline(FIXTURE, CONFIG, output_directory)

    assert report_path.read_text(encoding="utf-8") == "preserve"


def test_pipeline_leaves_unrelated_files_untouched(tmp_path: Path) -> None:
    output_directory = tmp_path / "with-note"
    output_directory.mkdir()
    note = output_directory / "notes.txt"
    note.write_text("preserve", encoding="utf-8")

    run_pipeline(FIXTURE, CONFIG, output_directory)

    assert note.read_text(encoding="utf-8") == "preserve"


def test_pipeline_defaults_to_pair_reporting_without_calling_grouping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_grouping(*args: object, **kwargs: object) -> None:
        pytest.fail("Pair-first reporting must not call grouping")

    monkeypatch.setattr(
        "zoho_dedupe.pipeline.group_classified_pairs", unexpected_grouping,
    )

    result = run_pipeline(FIXTURE, CONFIG, tmp_path / "pairs")

    assert result.report["reporting_mode"] == "pairs"
    assert "grouping" not in result.stage_timings_seconds
    assert result.report["groups"] == []
    assert len(result.report["pair_results"]) == result.candidate_pair_count
    related_ids = {
        pair[side]
        for pair in result.report["pair_results"]
        for side in ("left_record_id", "right_record_id")
    }
    no_candidate_ids = {
        record["record_id"] for record in result.report["no_candidate_records"]
    }
    assert not related_ids & no_candidate_ids
    assert len(related_ids | no_candidate_ids) == 20
    assert result.report["unassigned_records"] == result.report["no_candidate_records"]


def test_grouping_does_not_change_canonical_pair_results(tmp_path: Path) -> None:
    pairs = run_pipeline(FIXTURE, CONFIG, tmp_path / "pairs")
    grouped = run_pipeline(
        FIXTURE, CONFIG, tmp_path / "grouped", include_grouping=True,
    )

    assert pairs.report["pair_results"] == grouped.report["pair_results"]
    assert pairs.report["no_candidate_records"] == grouped.report["no_candidate_records"]


@pytest.mark.parametrize("grouped", [False, True])
def test_pipeline_cli_group_option(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], grouped: bool,
) -> None:
    from zoho_dedupe.pipeline import main

    args = [str(FIXTURE), str(CONFIG), str(tmp_path / "cli")]
    if grouped:
        args.append("--group")

    assert main(args) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["reporting_mode"] == ("grouped" if grouped else "pairs")
    assert ("grouping" in output["stage_timings_seconds"]) == grouped
