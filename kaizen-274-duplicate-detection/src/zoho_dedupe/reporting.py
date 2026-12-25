"""Versioned JSON reporting for duplicate-detection results."""

from __future__ import annotations

import csv
import json
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import TextIO

from .candidate_matching import ComparedValue, FieldComparison, SimilarityEvidence
from .classification import Classification, ClassificationResult
from .grouping import DuplicateGroup, GroupingResult, ReviewLink
from .inputs import Dataset, Record
from .scoring import CandidateScore, RoleScore, ValueConflict
from .secure_output import csv_safe_mapping, ensure_private_directory, open_private_text

REPORT_SCHEMA_VERSION = "1.1"

_CLASSIFICATION_ORDER = (
    "EXACT_DUPLICATE",
    "PROBABLE_DUPLICATE",
    "POSSIBLE_DUPLICATE",
    "INSUFFICIENT_EVIDENCE",
)
_CSV_HEADERS = {
    "summary.csv": ("metric", "value"),
    "groups.csv": (
        "group_id",
        "member_count",
        "human_review_required",
        "review_reasons",
    ),
    "group_members.csv": ("group_id", "record_id", "source_values"),
    "pair_details.csv": (
        "pair_result_id",
        "relationship_type",
        "group_id",
        "left_record_id",
        "right_record_id",
        "classification",
        "score",
        "evidence_coverage",
        "human_review_required",
        "reasons",
        "score_details",
        "comparison_evidence",
        "identity_evidence",
        "conflicts",
        "unresolved_personal_conflicts",
        "exact_identity_roles",
        "positive_identity_roles",
    ),
    "review_links.csv": (
        "review_link_id",
        "left_record_id",
        "right_record_id",
        "unverified",
        "human_review_required",
        "classification_result_count",
        "classifications",
        "pair_result_ids",
        "unverified_cross_pairs",
        "reasons",
    ),
    "unassigned_records.csv": ("record_id", "source_values"),
}
CSV_REPORT_FILENAMES = tuple(_CSV_HEADERS)


class ReportingError(ValueError):
    """Raised when a report input does not describe the same dataset."""


def _serialize_compared_value(value: ComparedValue) -> dict[str, object]:
    return {
        "field": value.field,
        "original": value.original,
        "normalized": value.normalized,
        "reason": value.reason,
    }


def _serialize_similarity(
    evidence: SimilarityEvidence,
) -> dict[str, object]:
    return {
        "left_normalized": evidence.left_normalized,
        "right_normalized": evidence.right_normalized,
        "similarity": evidence.similarity,
    }


def _serialize_comparison(comparison: FieldComparison) -> dict[str, object]:
    return {
        "role_path": comparison.role_path,
        "status": comparison.status.value,
        "left_values": [
            _serialize_compared_value(value) for value in comparison.left_values
        ],
        "right_values": [
            _serialize_compared_value(value) for value in comparison.right_values
        ],
        "normalized_matches": list(comparison.normalized_matches),
        "personal_identifier": comparison.personal_identifier,
        "similarity_evidence": [
            _serialize_similarity(item)
            for item in comparison.similarity_evidence
        ],
    }


def _serialize_conflict(conflict: ValueConflict) -> dict[str, object]:
    return {
        "role_path": conflict.role_path,
        "left_values": [
            _serialize_compared_value(value) for value in conflict.left_values
        ],
        "right_values": [
            _serialize_compared_value(value) for value in conflict.right_values
        ],
        "reason": conflict.reason,
    }


def _serialize_role_score(role: RoleScore) -> dict[str, object]:
    return {
        "role": role.role,
        "configured_weight": role.configured_weight,
        "available_weight": role.available_weight,
        "agreement": role.agreement,
        "weighted_points": role.weighted_points,
        "evidence": [_serialize_comparison(item) for item in role.evidence],
        "conflicts": [_serialize_conflict(item) for item in role.conflicts],
    }


def _serialize_candidate_score(score: CandidateScore) -> dict[str, object]:
    return {
        "left_record_id": score.left_record_id,
        "right_record_id": score.right_record_id,
        "score": score.score,
        "evidence_coverage": score.evidence_coverage,
        "comparable_weight": score.comparable_weight,
        "configured_weight": score.configured_weight,
        "roles": [_serialize_role_score(role) for role in score.roles],
    }


def _serialize_classification(
    result: ClassificationResult,
) -> dict[str, object]:
    return {
        "left_record_id": result.left_record_id,
        "right_record_id": result.right_record_id,
        "classification": result.classification.value,
        "score": result.score,
        "evidence_coverage": result.evidence_coverage,
        "score_details": _serialize_candidate_score(result.score_details),
        "comparison_evidence": [
            _serialize_comparison(item) for item in result.comparison_evidence
        ],
        "identity_evidence": [
            _serialize_comparison(item) for item in result.identity_evidence
        ],
        "conflicts": [_serialize_conflict(item) for item in result.conflicts],
        "unresolved_personal_conflicts": [
            _serialize_conflict(item)
            for item in result.unresolved_personal_conflicts
        ],
        "exact_identity_roles": list(result.exact_identity_roles),
        "positive_identity_roles": list(result.positive_identity_roles),
        "human_review_required": result.human_review_required,
        "reasons": list(result.reasons),
    }


def _serialized_pair_results(
    results: tuple[ClassificationResult, ...],
) -> list[dict[str, object]]:
    serialized = [_serialize_classification(result) for result in results]
    return sorted(
        serialized,
        key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":")),
    )


def _serialize_group(
    group: DuplicateGroup,
    records_by_id: dict[str, Record],
) -> dict[str, object]:
    record_ids = tuple(sorted(group.record_ids))
    return {
        "record_ids": list(record_ids),
        "member_records": [
            {
                "record_id": record_id,
                "source_values": dict(sorted(records_by_id[record_id].values.items())),
            }
            for record_id in record_ids
        ],
        "pair_results": _serialized_pair_results(group.pair_results),
        "human_review_required": group.human_review_required,
        "reasons": list(group.reasons),
    }


def _serialize_review_link(link: ReviewLink) -> dict[str, object]:
    return {
        "left_record_id": link.left_record_id,
        "right_record_id": link.right_record_id,
        "pair_results": _serialized_pair_results(link.pair_results),
        "reasons": list(link.reasons),
        "human_review_required": link.human_review_required,
        "unverified": link.unverified,
        "unverified_cross_pairs": [
            list(pair) for pair in sorted(link.unverified_cross_pairs)
        ],
    }


def _validate_dataset_coverage(
    dataset: Dataset,
    grouping: GroupingResult,
    records_by_id: dict[str, Record],
) -> None:
    if len(records_by_id) != len(dataset.records):
        raise ReportingError("Dataset record IDs must be unique")

    grouped_ids = [
        record_id for group in grouping.groups for record_id in group.record_ids
    ]
    unassigned_ids = list(grouping.unassigned_record_ids)
    if len(grouped_ids) != len(set(grouped_ids)):
        raise ReportingError("A record cannot belong to multiple report groups")
    if len(unassigned_ids) != len(set(unassigned_ids)):
        raise ReportingError("Unassigned record IDs must be unique")
    if set(grouped_ids) & set(unassigned_ids):
        raise ReportingError("Grouped records cannot also be unassigned")
    if set(grouped_ids) | set(unassigned_ids) != set(records_by_id):
        raise ReportingError(
            "Grouping result must account for every dataset record exactly once"
        )

    referenced_ids = set(grouped_ids) | set(unassigned_ids)
    for link in grouping.review_links:
        referenced_ids.update((link.left_record_id, link.right_record_id))
        for left, right in link.unverified_cross_pairs:
            referenced_ids.update((left, right))
        for result in link.pair_results:
            referenced_ids.update((result.left_record_id, result.right_record_id))
    for group in grouping.groups:
        for result in group.pair_results:
            referenced_ids.update((result.left_record_id, result.right_record_id))
    unknown_ids = referenced_ids - set(records_by_id)
    if unknown_ids:
        raise ReportingError(
            f"Grouping result references unknown record IDs: {sorted(unknown_ids)}"
        )


def _build_grouped_report(
    dataset: Dataset, grouping: GroupingResult,
) -> dict[str, object]:
    """Project a dataset and grouping result into a deterministic report document."""
    records_by_id = {record.record_id: record for record in dataset.records}
    _validate_dataset_coverage(dataset, grouping, records_by_id)

    pair_results = [
        result
        for group in grouping.groups
        for result in group.pair_results
    ]
    pair_results.extend(
        result for link in grouping.review_links for result in link.pair_results
    )
    classification_counts = Counter(
        result.classification.value for result in pair_results
    )
    classified_pair_ids = {
        tuple(sorted((result.left_record_id, result.right_record_id)))
        for result in pair_results
    }
    unverified_cross_pairs = {
        pair
        for link in grouping.review_links
        for pair in link.unverified_cross_pairs
    }
    grouped_record_ids = {
        record_id for group in grouping.groups for record_id in group.record_ids
    }
    summary = {
        "records_analyzed": len(dataset.records),
        "classified_pair_count": len(classified_pair_ids),
        "classification_result_count": len(pair_results),
        "classification_counts": {
            classification.value: classification_counts[classification.value]
            for classification in Classification
        },
        "duplicate_group_count": len(grouping.groups),
        "grouped_record_count": len(grouped_record_ids),
        "review_link_count": len(grouping.review_links),
        "unverified_relationship_count": sum(
            link.unverified for link in grouping.review_links
        ),
        "missing_cross_pair_count": len(unverified_cross_pairs),
        "human_review_required_group_count": sum(
            group.human_review_required for group in grouping.groups
        ),
        "human_review_required_link_count": sum(
            link.human_review_required for link in grouping.review_links
        ),
        "unassigned_record_count": len(grouping.unassigned_record_ids),
    }

    groups = [
        _serialize_group(group, records_by_id)
        for group in sorted(
            grouping.groups,
            key=lambda item: tuple(sorted(item.record_ids)),
        )
    ]
    review_links = [
        _serialize_review_link(link)
        for link in sorted(
            grouping.review_links,
            key=lambda item: (
                item.left_record_id,
                item.right_record_id,
                item.unverified,
            ),
        )
    ]
    unassigned_records = [
        {
            "record_id": record_id,
            "source_values": dict(sorted(records_by_id[record_id].values.items())),
        }
        for record_id in sorted(grouping.unassigned_record_ids)
    ]
    return {
        "schema_version": "1.0",
        "source": dataset.source,
        "summary": summary,
        "groups": groups,
        "review_links": review_links,
        "unassigned_records": unassigned_records,
    }


def build_report(
    dataset: Dataset,
    pair_results: Iterable[ClassificationResult] | GroupingResult | None = None,
    *,
    grouping: GroupingResult | None = None,
) -> dict[str, object]:
    """Build a pair-first report, optionally enriched with group proposals.

    Passing only a GroupingResult retains the legacy schema 1.0 report.
    """
    if isinstance(pair_results, GroupingResult):
        if grouping is not None:
            raise ReportingError("Supply the grouping result only once")
        return _build_grouped_report(dataset, pair_results)
    if pair_results is None and grouping is not None:
        return _build_grouped_report(dataset, grouping)

    results = tuple(pair_results) if pair_results is not None else ()
    records_by_id = {record.record_id: record for record in dataset.records}
    if len(records_by_id) != len(dataset.records):
        raise ReportingError("Dataset record IDs must be unique")
    buckets: dict[tuple[str, str], list[ClassificationResult]] = {}
    for result in results:
        left, right = result.left_record_id, result.right_record_id
        if left == right:
            raise ReportingError(f"Candidate pair cannot contain itself: {left!r}")
        if left not in records_by_id or right not in records_by_id:
            raise ReportingError(
                f"Candidate pair references unknown record IDs: {(left, right)!r}"
            )
        buckets.setdefault(tuple(sorted((left, right))), []).append(result)

    serialized = _serialized_pair_results(results)
    related_ids = {record_id for pair in buckets for record_id in pair}
    no_candidate_records = [
        {
            "record_id": record_id,
            "source_values": dict(sorted(records_by_id[record_id].values.items())),
        }
        for record_id in sorted(set(records_by_id) - related_ids)
    ]
    if grouping is not None:
        report = _build_grouped_report(dataset, grouping)
        grouped_results = [
            result for group in grouping.groups for result in group.pair_results
        ]
        grouped_results.extend(
            result for link in grouping.review_links for result in link.pair_results
        )
        canonical_counts = Counter(_json_cell(item) for item in serialized)
        grouped_counts = Counter(
            _json_cell(_serialize_classification(item)) for item in grouped_results
        )
        if (
            grouped_counts.keys() != canonical_counts.keys()
            or grouped_counts - canonical_counts
        ):
            raise ReportingError(
                "Grouping must preserve the supplied classification results "
                "without changing their evidence"
            )
    else:
        review_links = []
        for (left, right), pair_bucket in sorted(buckets.items()):
            disagreement = len({
                _json_cell(_serialize_classification(item)) for item in pair_bucket
            }) > 1
            if not disagreement and not any(
                item.human_review_required for item in pair_bucket
            ):
                continue
            reasons = list(dict.fromkeys(
                reason for item in pair_bucket for reason in item.reasons
            ))
            if disagreement:
                reasons.append(
                    "Multiple classification results disagree; retain all for review."
                )
            review_links.append({
                "left_record_id": left,
                "right_record_id": right,
                "pair_results": _serialized_pair_results(tuple(pair_bucket)),
                "reasons": sorted(reasons),
                "human_review_required": True,
                "unverified": False,
                "unverified_cross_pairs": [],
            })
        report = {
            "source": dataset.source,
            "summary": {
                "records_analyzed": len(dataset.records),
                "duplicate_group_count": 0,
                "grouped_record_count": 0,
                "review_link_count": len(review_links),
                "unverified_relationship_count": 0,
                "missing_cross_pair_count": 0,
                "human_review_required_group_count": 0,
                "human_review_required_link_count": len(review_links),
                "unassigned_record_count": len(no_candidate_records),
            },
            "groups": [],
            "review_links": review_links,
            "unassigned_records": no_candidate_records,
        }

    counts = Counter(result.classification.value for result in results)
    report["summary"].update({
        "classified_pair_count": len(buckets),
        "classification_result_count": len(results),
        "classification_counts": {
            classification.value: counts[classification.value]
            for classification in Classification
        },
        "human_review_required_pair_count": sum(
            any(result.human_review_required for result in pair_bucket)
            for pair_bucket in buckets.values()
        ),
        "no_candidate_record_count": len(no_candidate_records),
    })
    report.update({
        "schema_version": REPORT_SCHEMA_VERSION,
        "reporting_mode": "grouped" if grouping is not None else "pairs",
        "pair_results": serialized,
        "no_candidate_records": no_candidate_records,
    })
    return report


def report_to_json(report: dict[str, object]) -> str:
    """Serialize a report document as stable, human-readable JSON."""
    return json.dumps(
        report,
        ensure_ascii=False,
        allow_nan=False,
        indent=2,
        sort_keys=True,
    )


def _json_cell(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _csv_boolean(value: bool) -> str:
    return "true" if value else "false"


def _write_csv(
    file: TextIO,
    headers: tuple[str, ...],
    rows: list[dict[str, object]],
) -> None:
    writer = csv.DictWriter(file, fieldnames=headers, extrasaction="raise")
    writer.writeheader()
    # Neutralise spreadsheet formulas at the export boundary only; the report dict is untouched.
    writer.writerows(csv_safe_mapping(row) for row in rows)


def _summary_rows(report: dict[str, object]) -> list[dict[str, object]]:
    summary = report["summary"]
    classification_counts = summary["classification_counts"]
    rows: list[dict[str, object]] = [
        {"metric": "schema_version", "value": report["schema_version"]},
        {"metric": "source", "value": report["source"]},
    ]
    if "reporting_mode" in report:
        rows.append({"metric": "reporting_mode", "value": report["reporting_mode"]})
    for metric in (
        "records_analyzed",
        "classified_pair_count",
        "classification_result_count",
    ):
        rows.append({"metric": metric, "value": summary[metric]})

    for classification in _CLASSIFICATION_ORDER:
        rows.append(
            {
                "metric": f"classification_count_{classification}",
                "value": classification_counts.get(classification, 0),
            }
        )
    extra_classifications = sorted(
        set(classification_counts) - set(_CLASSIFICATION_ORDER)
    )
    for classification in extra_classifications:
        rows.append(
            {
                "metric": f"classification_count_{classification}",
                "value": classification_counts[classification],
            }
        )

    for metric in (
        "duplicate_group_count",
        "grouped_record_count",
        "review_link_count",
        "unverified_relationship_count",
        "missing_cross_pair_count",
        "human_review_required_group_count",
        "human_review_required_link_count",
        "unassigned_record_count",
    ):
        rows.append({"metric": metric, "value": summary[metric]})
    for metric in (
        "human_review_required_pair_count",
        "no_candidate_record_count",
    ):
        if metric in summary:
            rows.append({"metric": metric, "value": summary[metric]})
    return rows


def _sort_pair_results(
    pair_results: list[dict[str, object]],
) -> list[dict[str, object]]:
    return sorted(
        pair_results,
        key=lambda item: json.dumps(
            item,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ),
    )


def _pair_detail_row(
    pair_result_id: str,
    relationship_type: str,
    group_id: str,
    result: dict[str, object],
) -> dict[str, object]:
    return {
        "pair_result_id": pair_result_id,
        "relationship_type": relationship_type,
        "group_id": group_id,
        "left_record_id": result["left_record_id"],
        "right_record_id": result["right_record_id"],
        "classification": result["classification"],
        "score": "" if result["score"] is None else result["score"],
        "evidence_coverage": result["evidence_coverage"],
        "human_review_required": _csv_boolean(result["human_review_required"]),
        "reasons": _json_cell(result["reasons"]),
        "score_details": _json_cell(result["score_details"]),
        "comparison_evidence": _json_cell(result["comparison_evidence"]),
        "identity_evidence": _json_cell(result["identity_evidence"]),
        "conflicts": _json_cell(result["conflicts"]),
        "unresolved_personal_conflicts": _json_cell(
            result["unresolved_personal_conflicts"]
        ),
        "exact_identity_roles": _json_cell(result["exact_identity_roles"]),
        "positive_identity_roles": _json_cell(result["positive_identity_roles"]),
    }


def _csv_rows(
    report: dict[str, object],
) -> dict[str, list[dict[str, object]]]:
    groups = sorted(
        report["groups"],
        key=lambda group: tuple(sorted(group["record_ids"])),
    )
    group_rows: list[dict[str, object]] = []
    member_rows: list[dict[str, object]] = []
    pair_rows: list[dict[str, object]] = []
    review_rows: list[dict[str, object]] = []
    pair_result_number = 0
    canonical_pairs = report.get("pair_results")
    canonical_ids: dict[str, list[str]] = {}
    if canonical_pairs is not None:
        group_by_pair = {
            tuple(sorted((result["left_record_id"], result["right_record_id"]))):
                f"group-{number:04d}"
            for number, group in enumerate(groups, start=1)
            for result in group["pair_results"]
        }
        for result in _sort_pair_results(canonical_pairs):
            pair_result_number += 1
            pair_result_id = f"pair-result-{pair_result_number:06d}"
            canonical_ids.setdefault(_json_cell(result), []).append(pair_result_id)
            group_id = group_by_pair.get(
                tuple(sorted((result["left_record_id"], result["right_record_id"]))),
                "",
            )
            pair_rows.append(_pair_detail_row(
                pair_result_id,
                "group" if group_id else "pair",
                group_id,
                result,
            ))

    for group_number, group in enumerate(groups, start=1):
        group_id = f"group-{group_number:04d}"
        members = sorted(
            group["member_records"],
            key=lambda member: member["record_id"],
        )
        group_rows.append(
            {
                "group_id": group_id,
                "member_count": len(group["record_ids"]),
                "human_review_required": _csv_boolean(
                    group["human_review_required"]
                ),
                "review_reasons": _json_cell(group["reasons"]),
            }
        )
        for member in members:
            member_rows.append(
                {
                    "group_id": group_id,
                    "record_id": member["record_id"],
                    "source_values": _json_cell(member["source_values"]),
                }
            )
        for result in (
            _sort_pair_results(group["pair_results"])
            if canonical_pairs is None else ()
        ):
            pair_result_number += 1
            pair_rows.append(
                _pair_detail_row(
                    f"pair-result-{pair_result_number:06d}",
                    "group",
                    group_id,
                    result,
                )
            )

    review_links = sorted(
        report["review_links"],
        key=lambda link: (
            link["left_record_id"],
            link["right_record_id"],
            link["unverified"],
            _json_cell(link["pair_results"]),
            _json_cell(link["reasons"]),
        ),
    )
    for review_number, link in enumerate(review_links, start=1):
        review_link_id = f"review-{review_number:04d}"
        pair_result_ids: list[str] = []
        pair_results = _sort_pair_results(link["pair_results"])
        if canonical_pairs is not None:
            results_by_key = {_json_cell(result): result for result in pair_results}
            pair_results = [
                results_by_key[key]
                for key in sorted(results_by_key)
                for _ in canonical_ids[key]
            ]
            pair_result_ids = [
                pair_id
                for key in sorted(results_by_key)
                for pair_id in canonical_ids[key]
            ]
        for result in pair_results if canonical_pairs is None else ():
            pair_result_number += 1
            pair_result_id = f"pair-result-{pair_result_number:06d}"
            pair_result_ids.append(pair_result_id)
            pair_rows.append(
                _pair_detail_row(
                    pair_result_id,
                    "review_link",
                    "",
                    result,
                )
            )
        review_rows.append(
            {
                "review_link_id": review_link_id,
                "left_record_id": link["left_record_id"],
                "right_record_id": link["right_record_id"],
                "unverified": _csv_boolean(link["unverified"]),
                "human_review_required": _csv_boolean(
                    link["human_review_required"]
                ),
                "classification_result_count": len(pair_results),
                "classifications": _json_cell(
                    [result["classification"] for result in pair_results]
                ),
                "pair_result_ids": _json_cell(pair_result_ids),
                "unverified_cross_pairs": _json_cell(
                    link["unverified_cross_pairs"]
                ),
                "reasons": _json_cell(link["reasons"]),
            }
        )

    unassigned_rows = [
        {
            "record_id": record["record_id"],
            "source_values": _json_cell(record["source_values"]),
        }
        for record in sorted(
            report["unassigned_records"],
            key=lambda item: item["record_id"],
        )
    ]
    return {
        "summary.csv": _summary_rows(report),
        "groups.csv": group_rows,
        "group_members.csv": member_rows,
        "pair_details.csv": pair_rows,
        "review_links.csv": review_rows,
        "unassigned_records.csv": unassigned_rows,
    }


def export_csv_report(
    report: dict[str, object],
    output_directory: str | Path,
) -> tuple[Path, ...]:
    """Write the six report CSVs and return their paths in stable order."""
    output_path = ensure_private_directory(output_directory)
    rows_by_file = _csv_rows(report)
    output_files = tuple(
        output_path / filename for filename in CSV_REPORT_FILENAMES
    )

    for path in output_files:
        with open_private_text(path, exclusive=False, newline="") as file:
            _write_csv(file, _CSV_HEADERS[path.name], rows_by_file[path.name])
    return output_files
