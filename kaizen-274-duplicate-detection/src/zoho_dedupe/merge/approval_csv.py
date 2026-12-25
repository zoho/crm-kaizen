"""Offline bridge from reviewed duplicate labels to the existing merge dry run.

Three steps, none of which contacts the CRM or changes a record:

1. ``template``: read the consolidated labels and write an approval CSV with one row per ``DUPLICATE`` label.
   Every reviewer column is blank. Nothing is pre-selected, pre-filled or pre-approved.
2. A person completes **one** row (see the columns below).
3. ``convert`` / ``prepare``: turn that row into the existing approval JSON (``inputs.APPROVAL_KEYS``) and run it
   through the unchanged ``prepare_merge`` / ``run_dry_run`` to build and validate the request and the dry-run report.

Approval CSV columns (``TEMPLATE_COLUMNS``). The first six are copied from the label and never edited:
``pair_id, left_record_id, right_record_id, label_source, engine_classification, engine_score``. The reviewer fills:

``master_record_id``  the record that is kept; must be the left or the right record. Never inferred.
``child_record_id``   the other record; it would be deleted by a real merge. Never inferred.
``replace_fields``    Zoho field API names taken from the child, separated by ``;`` (for example ``Company;Website``).
                      Names contain only letters, digits and underscores, so ``;`` is unambiguous. Must not be empty.
``approved``          ``true`` approves this row. ``false`` or blank means not approved. Anything else is rejected.
``approved_by``       who approved.
``approved_at``       ISO-8601 timestamp with a time zone, for example ``2026-12-20T16:30:00+05:30``.
``duplicate_confirmed``  ``true``: the reviewer personally confirms the two records are the same entity. The existing
                      label, its source and the engine classification never authorise a merge.
``acknowledge_empty_child_fields``  fields (``;``-separated, a subset of ``replace_fields``) whose child value is empty
                      and which the reviewer accepts replacing anyway. Without it such a selection is rejected.

Only the Leads module is supported. Exactly one approved row per run is accepted, like ``MAX_APPROVALS_PER_RUN``.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ..secure_output import csv_safe_mapping, ensure_private_directory, open_private_text
from .__main__ import DEFAULT_LABELS, DEFAULT_REPORT_DIR, format_result
from .dry_run import run_dry_run, write_report
from .errors import Issue, MergeError, MergeInputError, MergeValidationError
from .inputs import (
    APPROVAL_KEYS,
    MergeApproval,
    PairLabel,
    approvals_from_object,
    is_valid_record_id,
    load_labels,
    load_snapshots,
)
from .request import prepare_merge

SUPPORTED_MODULE = "Leads"
FIELD_SEPARATOR = ";"
PROVENANCE_COLUMNS = (
    "pair_id", "left_record_id", "right_record_id", "label_source", "engine_classification", "engine_score",
)
REVIEWER_COLUMNS = (
    "master_record_id", "child_record_id", "replace_fields", "approved", "approved_by", "approved_at",
    "duplicate_confirmed", "acknowledge_empty_child_fields",
)
TEMPLATE_COLUMNS = PROVENANCE_COLUMNS + REVIEWER_COLUMNS

__all__ = [
    "FIELD_SEPARATOR", "SUPPORTED_MODULE", "TEMPLATE_COLUMNS", "approval_to_object", "build_approval",
    "convert_approval_csv", "generate_template", "load_merge_snapshots", "main", "prepare_from_approval_csv",
    "read_approval_csv", "write_approval_json", "write_template",
]


# ------------------------------------------------------------------ template ---


def generate_template(labels: Mapping[str, PairLabel], pair_ids: Sequence[str] | None = None) -> list[dict[str, str]]:
    """One row per ``DUPLICATE`` label (label order). Reviewer columns are blank; nothing is selected or approved."""
    eligible = {pid: label for pid, label in labels.items() if label.human_decision == "DUPLICATE"}
    if pair_ids:
        problems = [pid for pid in pair_ids if pid not in eligible]
        if problems:
            raise MergeInputError(
                f"pair IDs {sorted(set(problems))} have no DUPLICATE label (unknown pair, NOT_DUPLICATE or "
                "INSUFFICIENT_INFORMATION) and cannot appear in a merge approval template")
        eligible = {pid: label for pid, label in eligible.items() if pid in set(pair_ids)}
    if not eligible:
        raise MergeInputError("the labels contain no DUPLICATE pair, so there is nothing to put in a template")
    rows = []
    for label in eligible.values():
        row = {column: "" for column in TEMPLATE_COLUMNS}
        row.update(
            pair_id=label.pair_id, left_record_id=label.left_record_id, right_record_id=label.right_record_id,
            label_source=label.label_source, engine_classification=label.engine_classification,
            engine_score=label.engine_score,
        )
        rows.append(row)
    return rows


def _write_private(path: Path, write) -> Path:
    try:
        ensure_private_directory(path.parent)
        with open_private_text(path, exclusive=True, newline="") as file:
            write(file)
    except FileExistsError as exc:
        raise MergeInputError(f"refusing to overwrite existing file {path}") from exc
    except OSError as exc:
        raise MergeInputError(f"cannot write {path}: {exc}") from exc
    return path


def write_template(rows: Sequence[Mapping[str, str]], path: str | Path) -> Path:
    """Write the template privately (directory 0700, file 0600), never overwriting, spreadsheet-safe."""
    def write(file) -> None:
        writer = csv.DictWriter(file, fieldnames=TEMPLATE_COLUMNS, extrasaction="raise")
        writer.writeheader()
        writer.writerows(csv_safe_mapping(row) for row in rows)
    return _write_private(Path(path), write)


# ----------------------------------------------------------- completed CSV ---


def read_approval_csv(path: str | Path) -> list[dict[str, str]]:
    """Read a completed approval CSV. The header must be exactly ``TEMPLATE_COLUMNS`` (any order)."""
    source = Path(path)
    try:
        with source.open(encoding="utf-8-sig", newline="") as file:
            reader = csv.DictReader(file)
            header = list(reader.fieldnames or ())
            if len(set(header)) != len(header):
                raise MergeInputError(f"approval CSV {source.name} has duplicate column names")
            missing = [c for c in TEMPLATE_COLUMNS if c not in header]
            unknown = [c for c in header if c not in TEMPLATE_COLUMNS]
            if missing or unknown:
                raise MergeInputError(
                    f"approval CSV {source.name} must have exactly the template columns; "
                    f"missing {missing}, unexpected {unknown}")
            rows = []
            for number, row in enumerate(reader, start=2):
                if None in row:
                    raise MergeInputError(f"approval CSV row {number} has more cells than columns")
                rows.append({column: (row[column] or "").strip() for column in TEMPLATE_COLUMNS})
    except (OSError, csv.Error) as exc:
        raise MergeInputError(f"cannot read approval CSV {source}: {exc}") from exc
    return rows


def _flag(value: str) -> bool | None:
    """``true`` -> True; ``false`` or blank -> False; anything else -> None (invalid, fail closed)."""
    lowered = value.strip().lower()
    if lowered == "true":
        return True
    return False if lowered in ("", "false") else None


def _names(cell: str) -> tuple[list[str], int]:
    """Split a ``;`` list into names; returns (names, number of empty entries such as ``a;;b`` or a trailing ``;``)."""
    if not cell.strip():
        return [], 0
    parts = [part.strip() for part in cell.split(FIELD_SEPARATOR)]
    return [part for part in parts if part], sum(1 for part in parts if not part)


def build_approval(rows: Sequence[Mapping[str, str]], labels: Mapping[str, PairLabel],
                   snapshots: Mapping[str, Mapping[str, str | None]]) -> MergeApproval:
    """Validate the single approved row and return it as the existing ``MergeApproval``.

    Only the rules specific to the CSV are decided here. Everything the merge package already checks (label exists and
    is DUPLICATE, record IDs, master/child belong to the pair, approval details, timestamp, field names, duplicate
    fields, fields present in the snapshot) is delegated to the unchanged ``prepare_merge`` and its issues are
    reported together with these.
    """
    issues: list[Issue] = []
    add = lambda code, message, path="": issues.append(Issue(code, message, path))

    seen: set[str] = set()
    approved_rows: list[tuple[int, Mapping[str, str]]] = []
    for number, row in enumerate(rows, start=2):
        if row["pair_id"] in seen and row["pair_id"]:
            add("DUPLICATE_PAIR_ROW", f"row {number}: pair_id appears more than once in the approval CSV", "pair_id")
        seen.add(row["pair_id"])
        flag = _flag(row["approved"])
        if flag is None:
            add("APPROVED_VALUE_INVALID", f"row {number}: approved must be 'true', 'false' or blank", "approved")
        elif flag:
            approved_rows.append((number, row))
    if not approved_rows and not any(i.code == "APPROVED_VALUE_INVALID" for i in issues):
        add("NO_APPROVED_ROW", "no row has approved=true; a reviewer must explicitly approve exactly one pair", "approved")
    if len(approved_rows) > 1:
        add("MULTIPLE_APPROVED_ROWS",
            f"exactly one approved row is allowed per run, found {len(approved_rows)} (rows "
            f"{[n for n, _ in approved_rows]}); bulk and group merging are not supported", "approved")
    if issues:
        raise MergeValidationError(issues)

    number, row = approved_rows[0]
    label = labels.get(row["pair_id"])
    if label is not None and (row["left_record_id"], row["right_record_id"]) != label.record_ids:
        add("PAIR_ID_MISMATCH", f"row {number}: left/right record IDs do not match the labelled pair", "pair_id")
    if _flag(row["duplicate_confirmed"]) is not True:
        add("DUPLICATE_NOT_CONFIRMED",
            "duplicate_confirmed must be 'true': the reviewer has to confirm the same-entity decision themselves", "duplicate_confirmed")
    names, empty_entries = _names(row["replace_fields"])
    if empty_entries:
        add("REPLACE_FIELDS_MALFORMED", "replace_fields has an empty entry (stray ';'); separate names with a single ';'", "replace_fields")
    if not names:
        add("REPLACE_FIELDS_EMPTY", "replace_fields must name at least one child field to take; it is never filled in automatically", "replace_fields")
    acknowledged, ack_empty = _names(row["acknowledge_empty_child_fields"])
    if ack_empty:
        add("ACKNOWLEDGED_FIELDS_MALFORMED", "acknowledge_empty_child_fields has an empty entry (stray ';')", "acknowledge_empty_child_fields")
    not_selected = [name for name in acknowledged if name not in names]
    if not_selected:
        add("ACKNOWLEDGED_FIELD_NOT_SELECTED", f"acknowledged fields {not_selected} are not in replace_fields", "acknowledge_empty_child_fields")

    master = row["master_record_id"] or None
    child = row["child_record_id"]
    approval = MergeApproval(
        pair_id=row["pair_id"], master_record_id=master, child_record_ids=[child] if child else [],
        master_module=SUPPORTED_MODULE, child_module=SUPPORTED_MODULE, replace_fields=names, approved=True,
        approved_by=row["approved_by"] or None, approved_at=row["approved_at"] or None,
    )

    child_values = snapshots.get(child) if is_valid_record_id(child) else None
    if child_values is not None:
        for name in names:
            if name in child_values and not (child_values[name] or "").strip() and name not in acknowledged:
                add("EMPTY_CHILD_VALUE_NOT_ACKNOWLEDGED",
                    f"{name}: the child's value is empty, so replacing it may clear the master's value; "
                    "list it in acknowledge_empty_child_fields to accept that, or remove it", f"replace_fields.{name}")
    try:
        prepare_merge(labels, approval, snapshots)
    except MergeValidationError as exc:
        issues.extend(exc.issues)
    if issues:
        raise MergeValidationError(issues)
    return approval


def approval_to_object(approval: MergeApproval) -> dict[str, Any]:
    """The existing approval JSON structure, checked by the existing loader."""
    obj = {"approvals": [{key: getattr(approval, key) for key in APPROVAL_KEYS}]}
    approvals_from_object(obj)
    return obj


def convert_approval_csv(approval_csv: str | Path, labels: Mapping[str, PairLabel],
                         snapshots: Mapping[str, Mapping[str, str | None]]) -> MergeApproval:
    return build_approval(read_approval_csv(approval_csv), labels, snapshots)


def write_approval_json(approval: MergeApproval, path: str | Path) -> Path:
    obj = approval_to_object(approval)
    return _write_private(Path(path), lambda file: file.write(json.dumps(obj, indent=2) + "\n"))


# ------------------------------------------------------------- dry-run wiring ---


def load_merge_snapshots(path: str | Path) -> dict[str, dict[str, str | None]]:
    """The existing snapshot loader, but a review queue or labels CSV is refused: it is not a record snapshot."""
    source = Path(path)
    if source.suffix.lower() == ".csv":
        try:
            with source.open(encoding="utf-8-sig", newline="") as file:
                header = next(csv.reader(file), [])
        except (OSError, csv.Error) as exc:
            raise MergeInputError(f"cannot read snapshot file {source}: {exc}") from exc
        if "comparison_evidence" not in header:
            raise MergeInputError(
                f"{source.name} is not a snapshot: review queues and label files do not hold full record values. "
                "Use a JSON snapshot ({\"records\": {...}}) or a pair_details.csv report")
    return load_snapshots(source)


def prepare_from_approval_csv(labels_path: str | Path, approval_csv: str | Path, snapshot_path: str | Path, *,
                              data_center: str | None = None, include_values: bool = True) -> tuple[dict[str, Any], MergeApproval]:
    """Labels + completed approval CSV + snapshot -> validated request in the existing dry-run report. Sends nothing."""
    labels = load_labels(labels_path)
    snapshots = load_merge_snapshots(snapshot_path)
    approval = convert_approval_csv(approval_csv, labels, snapshots)
    report = run_dry_run(labels, [approval], snapshots, data_center=data_center, include_values=include_values)
    return report, approval


# ------------------------------------------------------------------------ CLI ---


def _print_issues(error: MergeValidationError) -> None:
    print("The approval was rejected; nothing was built or sent:")
    for issue in error.issues:
        print(f"  - {issue.code}: {issue.message}" + (f" [{issue.path}]" if issue.path else ""))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m zoho_dedupe.merge.approval_csv",
        description="Offline: prepare a merge approval CSV from reviewed labels and convert one approved row for the "
                    "existing dry run. Never contacts the CRM and never changes a record.")
    sub = parser.add_subparsers(dest="command", required=True)

    template = sub.add_parser("template", help="write a blank approval CSV (DUPLICATE labels only)")
    template.add_argument("--labels", type=Path, default=DEFAULT_LABELS)
    template.add_argument("--output", type=Path, required=True)
    template.add_argument("--pair-id", action="append", dest="pair_ids", help="only this pair (repeatable)")

    convert = sub.add_parser("convert", help="turn the one approved row into the existing approval JSON")
    convert.add_argument("--labels", type=Path, default=DEFAULT_LABELS)
    convert.add_argument("--approval-csv", type=Path, required=True)
    convert.add_argument("--snapshot", type=Path, required=True)
    convert.add_argument("--output", type=Path, required=True)

    prepare = sub.add_parser("prepare", help="convert, then run the existing dry-run merge preparation")
    prepare.add_argument("--labels", type=Path, default=DEFAULT_LABELS)
    prepare.add_argument("--approval-csv", type=Path, required=True)
    prepare.add_argument("--snapshot", type=Path, required=True)
    prepare.add_argument("--report-dir", type=Path, default=DEFAULT_REPORT_DIR)
    prepare.add_argument("--data-center", default=None)
    prepare.add_argument("--redact-values", action="store_true")
    args = parser.parse_args(argv)

    try:
        if args.command == "template":
            rows = generate_template(load_labels(args.labels), args.pair_ids)
            path = write_template(rows, args.output)
            print(f"Wrote {len(rows)} DUPLICATE pair(s) to {path}. Reviewer columns are blank; nothing is approved.")
            return 0
        if args.command == "convert":
            labels = load_labels(args.labels)
            approval = convert_approval_csv(args.approval_csv, labels, load_merge_snapshots(args.snapshot))
            path = write_approval_json(approval, args.output)
            print(f"Approval for {approval.pair_id} is valid and written to {path}. Nothing was sent to the CRM.")
            return 0
        report, _ = prepare_from_approval_csv(
            args.labels, args.approval_csv, args.snapshot, data_center=args.data_center,
            include_values=not args.redact_values)
        path = write_report(report, args.report_dir)
        print(format_result(report, path))
        return 0 if report["result"]["status"] == "VALID" else 2
    except MergeValidationError as exc:
        _print_issues(exc)
        return 2
    except MergeError as exc:
        print(f"Could not run: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
