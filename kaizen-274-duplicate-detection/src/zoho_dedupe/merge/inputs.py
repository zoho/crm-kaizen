"""Read the consolidated labels, the explicit approval and the record snapshots.

Nothing here decides anything: labels are read as recorded, approvals are read
exactly as written (missing values stay missing so validation can report them),
and snapshots are plain field values for the preview.
"""

from __future__ import annotations

import csv
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .errors import MergeInputError

csv.field_size_limit(sys.maxsize)

RECORD_ID = re.compile(r"[0-9]+")
MAX_ID_LENGTH = 50
DECISIONS = ("DUPLICATE", "NOT_DUPLICATE", "INSUFFICIENT_INFORMATION")
LABEL_COLUMNS = ("pair_id", "left_record_id", "right_record_id", "engine_classification",
                 "engine_score", "human_decision", "label_source", "reviewer_comments")
APPROVAL_KEYS = ("pair_id", "master_record_id", "child_record_ids", "master_module",
                 "child_module", "replace_fields", "approved", "approved_by", "approved_at")
# One merge request per run: bulk merging is deliberately not supported.
MAX_APPROVALS_PER_RUN = 1


def is_valid_record_id(value: Any) -> bool:
    return (isinstance(value, str) and len(value) <= MAX_ID_LENGTH
            and RECORD_ID.fullmatch(value) is not None)


@dataclass(frozen=True)
class PairLabel:
    pair_id: str
    left_record_id: str
    right_record_id: str
    engine_classification: str
    engine_score: str
    human_decision: str
    label_source: str
    reviewer_comments: str
    owner_override: bool = False

    @property
    def record_ids(self) -> tuple[str, str]:
        return (self.left_record_id, self.right_record_id)


@dataclass(frozen=True)
class MergeApproval:
    """An explicit, per-merge approval exactly as supplied (None = not supplied)."""

    pair_id: Any = None
    master_record_id: Any = None
    child_record_ids: Any = None
    master_module: Any = None
    child_module: Any = None
    replace_fields: Any = None
    approved: Any = None
    approved_by: Any = None
    approved_at: Any = None


def load_labels(path: str | Path) -> dict[str, PairLabel]:
    """Read ``consolidated_labels.csv``; pair IDs must be unique and decisions valid."""
    source = Path(path)
    try:
        with source.open(encoding="utf-8-sig", newline="") as file:
            reader = csv.DictReader(file)
            missing = [c for c in LABEL_COLUMNS if c not in (reader.fieldnames or ())]
            if missing:
                raise MergeInputError(f"labels file {source.name} is missing columns {missing}")
            labels: dict[str, PairLabel] = {}
            for row in reader:
                pair_id = row["pair_id"]
                if not pair_id or pair_id in labels:
                    raise MergeInputError(f"labels file has a blank or duplicate pair_id {pair_id!r}")
                if row["human_decision"] not in DECISIONS:
                    raise MergeInputError(f"labels file has an invalid decision for {pair_id}")
                labels[pair_id] = PairLabel(
                    **{c: row[c] for c in LABEL_COLUMNS},
                    owner_override=row.get("owner_override", "false").strip().lower() == "true",
                )
    except OSError as exc:
        raise MergeInputError(f"cannot read labels file {source}: {exc}") from exc
    if not labels:
        raise MergeInputError(f"labels file {source.name} has no rows")
    return labels


def approvals_from_object(obj: Any) -> list[MergeApproval]:
    if not isinstance(obj, dict) or set(obj) != {"approvals"} or not isinstance(obj["approvals"], list):
        raise MergeInputError('approval file must be {"approvals": [ ... ]}')
    if len(obj["approvals"]) > MAX_APPROVALS_PER_RUN:
        raise MergeInputError(
            f"bulk merge preparation is not supported: {len(obj['approvals'])} approvals given, "
            f"at most {MAX_APPROVALS_PER_RUN} per run")
    approvals = []
    for entry in obj["approvals"]:
        if not isinstance(entry, dict):
            raise MergeInputError("each approval must be a JSON object")
        unknown = set(entry) - set(APPROVAL_KEYS)
        if unknown:
            raise MergeInputError(f"approval has unknown keys {sorted(unknown)}; allowed: {list(APPROVAL_KEYS)}")
        approvals.append(MergeApproval(**entry))
    return approvals


def load_approvals(path: str | Path) -> list[MergeApproval]:
    source = Path(path)
    try:
        obj = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MergeInputError(f"cannot read approval file {source}: {exc}") from exc
    return approvals_from_object(obj)


def snapshots_from_pair_details(path: Path) -> dict[str, dict[str, str | None]]:
    """Field values per record from a Phase 13 ``pair_details.csv`` (read-only snapshot)."""
    snapshots: dict[str, dict[str, str | None]] = {}
    with path.open(encoding="utf-8", newline="") as file:
        for row in csv.DictReader(file):
            for side, record_id in (("left_values", row["left_record_id"]), ("right_values", row["right_record_id"])):
                values = snapshots.setdefault(record_id, {})
                for comparison in json.loads(row["comparison_evidence"]):
                    for value in comparison[side]:
                        values[value["field"]] = value["original"]
    return snapshots


def load_snapshots(path: str | Path) -> dict[str, dict[str, str | None]]:
    """Load record snapshots from JSON ``{"records": {id: {field: value}}}`` or ``pair_details.csv``.

    A snapshot is the stored copy of a record's values at retrieval time; it is
    never refreshed from the CRM here.
    """
    source = Path(path)
    try:
        if source.suffix.lower() == ".csv":
            return snapshots_from_pair_details(source)
        obj = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError) as exc:
        raise MergeInputError(f"cannot read snapshot file {source}: {exc}") from exc
    records = obj.get("records") if isinstance(obj, dict) else None
    if not isinstance(records, dict):
        raise MergeInputError('snapshot JSON must be {"records": {record_id: {field: value}}}')
    return {str(k): dict(v) for k, v in records.items()}
