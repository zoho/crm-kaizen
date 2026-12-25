"""Offline CSV bridge for reviewed duplicate labels and the existing bulk merge planner.

This module has no CRM network code.  It only validates the label export against the
original matching report, generates approval templates, and builds sealed manifests
from an explicitly completed approval CSV.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .approval_csv import write_template
from .bulk_plan import (
    generate_bulk_template,
    plan_from_files,
    validate_pair_details,
)
from .errors import MergeValidationError
from .inputs import load_labels


def validate_review_files(labels_path: str | Path, pair_details_path: str | Path) -> dict[str, Any]:
    """Return a small, safe summary after cross-checking both CSV files."""
    labels = load_labels(labels_path)
    issues = validate_pair_details(labels, pair_details_path)
    if issues:
        raise MergeValidationError(issues)
    return {
        "pair_count": len(labels),
        "duplicate_count": sum(label.human_decision == "DUPLICATE" for label in labels.values()),
        "labels": str(Path(labels_path)),
        "pair_details": str(Path(pair_details_path)),
    }


def generate_approval_template(
    labels_path: str | Path,
    pair_details_path: str | Path,
    output_path: str | Path,
    *,
    include_group_pairs: bool = False,
) -> Path:
    """Write a blank approval template for independent DUPLICATE pairs."""
    validate_review_files(labels_path, pair_details_path)
    labels = load_labels(labels_path)
    rows, excluded = generate_bulk_template(labels, include_group_pairs=include_group_pairs)
    path = write_template(rows, output_path)
    if excluded:
        path_exclusions = path.parent / f"{path.name}.excluded.json"
        import json

        from ..secure_output import ensure_private_directory, open_private_text

        ensure_private_directory(path_exclusions.parent)
        with open_private_text(path_exclusions, exclusive=True, newline="\n") as file:
            json.dump(excluded, file, indent=2, sort_keys=True)
            file.write("\n")
    return path


def build_csv_manifest(
    labels_path: str | Path,
    pair_details_path: str | Path,
    approval_csv: str | Path,
    snapshot_path: str | Path,
    *,
    target_organisation_id: str,
    runtime_organisation_id: str | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    """Cross-check the report and create the existing sealed bulk dry-run manifest."""
    validate_review_files(labels_path, pair_details_path)
    return plan_from_files(
        labels_path,
        approval_csv,
        snapshot_path,
        pair_details_path=pair_details_path,
        target_organisation_id=target_organisation_id,
        runtime_organisation_id=runtime_organisation_id,
        created_at=created_at,
    )
