"""Command-line runner for the complete duplicate-detection pipeline."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import Sequence

from .candidate_matching import CandidatePair, generate_candidates
from .classification import ClassificationResult, classify_candidate_pair
from .config import DedupeConfig, load_config
from .grouping import GroupingResult, group_classified_pairs
from .inputs import Dataset, load_csv
from .reporting import (
    CSV_REPORT_FILENAMES,
    build_report,
    export_csv_report,
    report_to_json,
)
from .resource_limits import EXIT_CODE_RESOURCE_LIMIT, ResourceLimitError
from .scoring import CandidateScore, score_candidate_pair
from .secure_output import ensure_private_directory, open_private_text

_JSON_REPORT_FILENAME = "report.json"


class PipelineError(RuntimeError):
    """Raised when a pipeline invariant fails before report export."""


@dataclass(frozen=True)
class PipelineRunResult:
    report: dict[str, object]
    candidate_pair_count: int
    stage_timings_seconds: dict[str, float]
    json_report_path: Path
    csv_report_paths: tuple[Path, ...]


def _validate_pipeline_results(
    candidates: tuple[CandidatePair, ...],
    classifications: tuple[ClassificationResult, ...],
    grouping: GroupingResult | None,
    report: dict[str, object],
) -> None:
    candidate_pairs = tuple(
        (pair.left_record_id, pair.right_record_id) for pair in candidates
    )
    classified_pairs = tuple(
        (result.left_record_id, result.right_record_id)
        for result in classifications
    )
    if candidate_pairs != classified_pairs:
        raise PipelineError(
            "Not every generated candidate has exactly one classification result"
        )

    grouped_record_ids = [
        record_id
        for group in (grouping.groups if grouping is not None else ())
        for record_id in group.record_ids
    ]
    if len(grouped_record_ids) != len(set(grouped_record_ids)):
        raise PipelineError("A record was assigned to multiple duplicate groups")

    summary = report["summary"]
    if summary["classified_pair_count"] != len(candidates):
        raise PipelineError(
            "The report does not preserve every classified candidate relationship"
        )
    if summary["classification_result_count"] != len(classifications):
        raise PipelineError(
            "The report does not preserve every ClassificationResult"
        )
    if summary["review_link_count"] != len(report["review_links"]):
        raise PipelineError("The report does not preserve all review links")
    if grouping is not None:
        if len(report["review_links"]) != len(grouping.review_links):
            raise PipelineError("The report does not preserve all review links")
        if tuple(item["record_id"] for item in report["unassigned_records"]) != (
            grouping.unassigned_record_ids
        ):
            raise PipelineError("The report changed unassigned record identities")

    reported_pairs = sorted(
        (result["left_record_id"], result["right_record_id"])
        for result in report["pair_results"]
    )
    if reported_pairs != sorted(classified_pairs):
        raise PipelineError("The report changed classified pair identities")
    for result in report["pair_results"]:
        for comparison in result["comparison_evidence"]:
            if "left_values" not in comparison or "right_values" not in comparison:
                raise PipelineError(
                    "Pair comparison evidence must include both record sides"
                )


def run_pipeline(
    input_csv: str | Path,
    config_path: str | Path,
    output_directory: str | Path,
    *,
    include_grouping: bool = False,
) -> PipelineRunResult:
    """Write pair-first JSON/CSV reports, optionally adding group proposals."""
    input_path = Path(input_csv)
    config_file = Path(config_path)
    # The output directory is created only when reports are about to be written, so a failed or
    # limit-aborted analysis leaves nothing behind.
    output_path = Path(output_directory)

    target_paths = (
        output_path / _JSON_REPORT_FILENAME,
        *(output_path / filename for filename in CSV_REPORT_FILENAMES),
    )
    existing_targets = tuple(path for path in target_paths if path.exists())
    if existing_targets:
        names = ", ".join(str(path) for path in existing_targets)
        raise FileExistsError(
            f"Refusing to overwrite existing report files: {names}"
        )
    if input_path.resolve() in {path.resolve() for path in target_paths}:
        raise PipelineError("Report output path cannot overwrite the input dataset")

    total_started = perf_counter()
    timings: dict[str, float] = {}

    stage_started = perf_counter()
    config: DedupeConfig = load_config(config_file)
    timings["configuration_loading"] = perf_counter() - stage_started

    stage_started = perf_counter()
    dataset: Dataset = load_csv(input_path, config)
    timings["input_loading_and_validation"] = perf_counter() - stage_started

    stage_started = perf_counter()
    candidates = generate_candidates(dataset, config)
    timings["candidate_generation"] = perf_counter() - stage_started

    stage_started = perf_counter()
    scores: tuple[CandidateScore, ...] = tuple(
        score_candidate_pair(candidate, config) for candidate in candidates
    )
    timings["scoring"] = perf_counter() - stage_started

    stage_started = perf_counter()
    classifications = tuple(
        classify_candidate_pair(candidate, score, config.thresholds)
        for candidate, score in zip(candidates, scores, strict=True)
    )
    timings["classification"] = perf_counter() - stage_started

    grouping = None
    if include_grouping:
        stage_started = perf_counter()
        grouping = group_classified_pairs(
            (record.record_id for record in dataset.records),
            classifications,
        )
        timings["grouping"] = perf_counter() - stage_started

    stage_started = perf_counter()
    report = build_report(dataset, classifications, grouping=grouping)
    _validate_pipeline_results(candidates, classifications, grouping, report)
    timings["report_building_and_validation"] = perf_counter() - stage_started

    stage_started = perf_counter()
    ensure_private_directory(output_path)
    json_report_path = output_path / _JSON_REPORT_FILENAME
    with open_private_text(json_report_path, exclusive=True, newline="\n") as file:
        file.write(report_to_json(report))
        file.write("\n")
    csv_report_paths = export_csv_report(report, output_path)
    timings["report_export"] = perf_counter() - stage_started
    timings["total"] = perf_counter() - total_started

    return PipelineRunResult(
        report=report,
        candidate_pair_count=len(candidates),
        stage_timings_seconds=timings,
        json_report_path=json_report_path,
        csv_report_paths=csv_report_paths,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run duplicate detection on a configured CSV dataset."
    )
    parser.add_argument("input_csv", type=Path)
    parser.add_argument("config_json", type=Path)
    parser.add_argument("output_directory", type=Path)
    parser.add_argument(
        "--group",
        action="store_true",
        help="Add conservative group proposals and cross-pair validation",
    )
    arguments = parser.parse_args(argv)

    try:
        result = run_pipeline(
            arguments.input_csv,
            arguments.config_json,
            arguments.output_directory,
            include_grouping=arguments.group,
        )
    except ResourceLimitError as error:
        print(f"Analysis aborted (no reports written): {error}", file=sys.stderr)
        return EXIT_CODE_RESOURCE_LIMIT
    summary = result.report["summary"]
    print(
        json.dumps(
            {
                "records_processed": summary["records_analyzed"],
                "reporting_mode": result.report["reporting_mode"],
                "candidate_pairs_generated": result.candidate_pair_count,
                "classification_counts": summary["classification_counts"],
                "duplicate_groups_identified": summary["duplicate_group_count"],
                "records_assigned_to_groups": summary["grouped_record_count"],
                "review_links_generated": summary["review_link_count"],
                "unassigned_records": summary["unassigned_record_count"],
                "no_candidate_records": summary["no_candidate_record_count"],
                "stage_timings_seconds": result.stage_timings_seconds,
                "json_report_path": str(result.json_report_path),
                "csv_report_paths": [
                    str(path) for path in result.csv_report_paths
                ],
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        ),
        file=sys.stdout,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
