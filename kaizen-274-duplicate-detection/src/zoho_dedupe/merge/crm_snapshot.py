"""Prepare private Lead snapshots from independently collected Zoho MCP read results.

This module validates evidence supplied by the caller; it never contacts Zoho CRM.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import stat
import sys
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ..normalization import normalize_company, normalize_email, normalize_text
from ..secure_output import ensure_private_directory, open_private_text
from . import execution_checks
from .approval_csv import _names, generate_template, read_approval_csv, write_template
from .bulk_plan import independent_pair_ids
from .csv_workflow import validate_review_files
from .errors import Issue, MergeInputError, MergeValidationError
from .inputs import PairLabel, load_labels, load_snapshots
from .mcp_results import ReadKind, parse_field_metadata, parse_record_read

REQUIRED_RELATED_LISTS = execution_checks.REQUIRED_RELATED_LISTS
UNVERIFIED_LABEL_SOURCES = frozenset({"owner_attested_bulk_confirmation", "simulated_owner_instruction"})
SUPPORTED_REPLACEMENT_TYPES = frozenset({
    "text", "textarea", "email", "phone", "website", "picklist", "date", "datetime", "autonumber",
})
_DIGITS = re.compile(r"\D+")


def _organisation_id(response: Any) -> str | None:
    if not isinstance(response, Mapping) or response.get("status") != "success":
        return None
    data = response.get("data")
    candidates: list[Any] = []
    if isinstance(data, list):
        candidates = data
    elif isinstance(data, Mapping):
        orgs = data.get("org", data.get("organization", data.get("organizations")))
        if isinstance(orgs, list):
            candidates = orgs
        elif isinstance(orgs, Mapping):
            candidates = [orgs]
        elif "id" in data:
            candidates = [data]
    if len(candidates) != 1 or not isinstance(candidates[0], Mapping):
        return None
    value = candidates[0].get("id")
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    return value if isinstance(value, str) and value.isdigit() else None


def _load_pair_evidence(path: str | Path) -> dict[str, dict[str, dict[str, Any]]]:
    result: dict[str, dict[str, dict[str, Any]]] = {}
    source = Path(path)
    try:
        with source.open(encoding="utf-8-sig", newline="") as file:
            for row in csv.DictReader(file):
                pair_id = row["pair_result_id"]
                evidence = json.loads(row["comparison_evidence"])
                if not pair_id or not isinstance(evidence, list):
                    raise MergeInputError("pair_details.csv has malformed comparison evidence")
                sides: dict[str, dict[str, Any]] = {"left": {}, "right": {}}
                for comparison in evidence:
                    if not isinstance(comparison, Mapping):
                        raise MergeInputError(f"pair {pair_id} has malformed comparison evidence")
                    for side in ("left", "right"):
                        values = comparison.get(f"{side}_values")
                        if not isinstance(values, list):
                            raise MergeInputError(f"pair {pair_id} lacks {side} comparison values")
                        for item in values:
                            if not isinstance(item, Mapping) or not isinstance(item.get("field"), str):
                                raise MergeInputError(f"pair {pair_id} has malformed field evidence")
                            field_name = item["field"]
                            value = item.get("original")
                            existing = sides[side].get(field_name, value)
                            if field_name in sides[side] and existing != value:
                                raise MergeInputError(f"pair {pair_id} has conflicting evidence for {field_name}")
                            sides[side][field_name] = value
                result[pair_id] = sides
    except (OSError, csv.Error, KeyError, ValueError) as exc:
        if isinstance(exc, MergeInputError):
            raise
        raise MergeInputError(f"cannot read original pair evidence: {exc}") from exc
    return result


def _label_provenance(label: PairLabel) -> dict[str, Any]:
    return {
        "label_source": label.label_source,
        "engine_classification": label.engine_classification,
        "engine_score": label.engine_score,
        "owner_override": label.owner_override,
        "reviewer_id_authenticated": False,
        "approval_authority": False,
        "note": (
            "local_review_ui and other reviewer IDs are self-declared and unauthenticated"
            if label.label_source == "local_review_ui"
            else "the duplicate label is review evidence only; it does not authorise a CRM merge"
        ),
        "historical_simulated_source": label.label_source in UNVERIFIED_LABEL_SOURCES,
    }


def _identity_kind(field_name: str) -> str:
    name = field_name.casefold()
    if "email" in name:
        return "email"
    if any(token in name for token in ("phone", "mobile", "fax")):
        return "phone"
    if "company" in name:
        return "company"
    return "text"


def _is_personal_identity_field(field_name: str) -> bool:
    lowered = field_name.casefold()
    return (
        "email" in lowered
        or any(token in lowered for token in ("phone", "mobile", "fax"))
        or lowered in {"first_name", "last_name", "middle_name", "full_name", "name"}
    )


def _normalised(value: Any, kind: str) -> Any:
    if value is None:
        return None
    if not isinstance(value, str):
        return value
    if kind == "email":
        return normalize_email(value)
    if kind == "phone":
        digits = _DIGITS.sub("", value)
        return digits or None
    if kind == "company":
        return normalize_company(value)
    return normalize_text(value)


def _record_result(response: Any, record_id: str) -> tuple[Mapping[str, Any] | None, str | None]:
    parsed = parse_record_read(response)
    if parsed.kind is ReadKind.EMPTY:
        return None, "record not found"
    if parsed.kind is not ReadKind.FOUND:
        return None, "record read was malformed or unsuccessful"
    record = parsed.records.get(record_id)
    if record is None:
        return None, "requested record ID was not returned"
    if parsed.more_records is True:
        return None, "record response indicates incomplete pagination"
    if record.get("id") != record_id:
        return None, "returned record ID does not match the requested ID"
    return record, None


def _metadata_failures(field_names: set[str], response: Any) -> dict[str, list[str]]:
    metadata = parse_field_metadata(response)
    failures: dict[str, list[str]] = defaultdict(list)
    for field_name in sorted(field_names):
        item = metadata.get(field_name) if metadata is not None else None
        if item is None:
            failures["missing_or_unrecognised"].append(field_name)
            continue
        if item.get("api_name") != field_name:
            failures["api_name_mismatch"].append(field_name)
        operation = item.get("operation_type")
        can_update = operation.get("api_update") if isinstance(operation, Mapping) else None
        if item.get("read_only") is True or item.get("field_read_only") is True or can_update is False:
            failures["not_writable"].append(field_name)
        elif can_update is not True or not isinstance(item.get("read_only"), bool):
            failures["writability_unverified"].append(field_name)
        field_type = item.get("data_type")
        if field_type in execution_checks.UNSUPPORTED_DATA_TYPES:
            failures["unsupported_type"].append(field_name)
        elif field_type not in SUPPORTED_REPLACEMENT_TYPES:
            failures["unsupported_or_unknown_type"].append(field_name)
    return dict(failures)


def _related_result(pages: Any) -> dict[str, Any]:
    if not isinstance(pages, list) or not pages:
        return {"complete": False, "records": 0, "reason": "no related-list response"}
    total = 0
    previous_more: bool | None = None
    for index, response in enumerate(pages):
        parsed = parse_record_read(response)
        if parsed.kind is ReadKind.EMPTY:
            if len(pages) != 1:
                return {"complete": False, "records": total, "reason": "empty page followed by additional pages"}
            return {"complete": True, "records": 0, "reason": None}
        if parsed.kind is not ReadKind.FOUND or parsed.more_records is None:
            return {"complete": False, "records": total, "reason": "unrecognised or incomplete page"}
        if index and previous_more is not True:
            return {"complete": False, "records": total, "reason": "pages supplied after a terminal page"}
        total += len(parsed.records)
        previous_more = parsed.more_records
    if previous_more is not False:
        return {"complete": False, "records": total, "reason": "pagination has no terminal page"}
    return {"complete": True, "records": total, "reason": None}


def _secure_output_directory(path: Path, pair_details_path: Path) -> None:
    report_directory = pair_details_path.resolve().parent
    if path.is_symlink() or path.resolve().is_relative_to(report_directory):
        raise MergeInputError("snapshot output must be outside the source report directory")
    ensure_private_directory(path)
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise MergeInputError("snapshot output directory must be private (mode 0700)")


def _write_json_exclusive(path: Path, data: Mapping[str, Any]) -> None:
    with open_private_text(path, exclusive=True, newline="\n") as file:
        json.dump(data, file, ensure_ascii=False, indent=2, sort_keys=True)
        file.write("\n")


def prepare_crm_snapshot(
    labels_path: str | Path,
    pair_details_path: str | Path,
    *,
    target_organisation_id: str,
    organisation_response: Any,
    record_reads: Mapping[str, Any] | None = None,
    field_metadata_response: Any = None,
    related_responses: Mapping[str, Any] | None = None,
    approval_csv: str | Path | None = None,
    evidence_kind: str = "externally_supplied",
    output_dir: str | Path,
) -> dict[str, Any]:
    """Validate supplied MCP results and privately write a fresh snapshot and blank template if safe."""
    if evidence_kind not in {"mcp", "mocked", "externally_supplied"}:
        raise MergeInputError("evidence_kind must be 'mcp', 'mocked' or 'externally_supplied'")
    validate_review_files(labels_path, pair_details_path)
    labels = load_labels(labels_path)
    duplicate_ids = [pid for pid, label in labels.items() if label.human_decision == "DUPLICATE"]
    structurally_eligible = set(independent_pair_ids(labels))
    pair_evidence = _load_pair_evidence(pair_details_path)
    issues_by_pair: dict[str, list[str]] = defaultdict(list)
    approval_rows: dict[str, Mapping[str, str]] = {}
    if approval_csv is not None:
        approval_issues: list[Issue] = []
        for row in read_approval_csv(approval_csv):
            pair_id = row["pair_id"]
            label = labels.get(pair_id)
            if label is None or label.human_decision != "DUPLICATE":
                approval_issues.append(Issue(
                    "APPROVAL_PAIR_MISMATCH",
                    f"approval CSV row refers to unknown or non-DUPLICATE pair {pair_id!r}",
                    "pair_id",
                ))
                continue
            expected_provenance = (
                label.left_record_id, label.right_record_id, label.label_source,
                label.engine_classification, label.engine_score,
            )
            actual_provenance = (
                row["left_record_id"], row["right_record_id"], row["label_source"],
                row["engine_classification"], row["engine_score"],
            )
            if actual_provenance != expected_provenance:
                approval_issues.append(Issue(
                    "APPROVAL_PROVENANCE_MISMATCH",
                    f"approval CSV provenance does not match reviewed pair {pair_id!r}",
                    "pair_id",
                ))
            if pair_id in approval_rows:
                approval_issues.append(Issue(
                    "DUPLICATE_APPROVAL_PAIR",
                    f"approval CSV contains pair {pair_id!r} more than once",
                    "pair_id",
                ))
            approval_rows[pair_id] = row
        if approval_issues:
            raise MergeValidationError(approval_issues)

    record_reads = record_reads or {}
    related_bundle = related_responses if isinstance(related_responses, Mapping) else {}
    related_bound = (
        related_bundle.get("organisation_id") == target_organisation_id
        and related_bundle.get("module") == "Leads"
        and isinstance(related_bundle.get("records"), Mapping)
    )
    related_records = related_bundle.get("records", {}) if related_bound else {}
    metadata_bundle = field_metadata_response if isinstance(field_metadata_response, Mapping) else {}
    metadata_bound = (
        metadata_bundle.get("organisation_id") == target_organisation_id
        and metadata_bundle.get("module") == "Leads"
    )
    metadata_response = metadata_bundle.get("response") if metadata_bound else None
    metadata_parsed = parse_field_metadata(metadata_response)
    missing_side = Counter()
    failed_record_ids: set[str] = set()
    missing_record_ids: set[str] = set()
    retrieved_pair_ids: set[str] = set()
    complete_record_pair_ids: set[str] = set()
    snapshot_records: dict[str, dict[str, Any]] = {}
    changed_fields: dict[str, list[str]] = {}
    new_conflicts: dict[str, list[str]] = {}
    metadata_failures: dict[str, dict[str, list[str]]] = {}
    missing_required_fields: dict[str, dict[str, list[str]]] = {}
    related_report: dict[str, Any] = {}
    org_id = _organisation_id(organisation_response)
    org_matches = (
        isinstance(target_organisation_id, str)
        and target_organisation_id.isdigit()
        and org_id is not None
        and org_id == target_organisation_id
    )
    if not isinstance(target_organisation_id, str) or not target_organisation_id.isdigit():
        org_reason = "target organisation ID must be an explicit numeric ID"
    elif org_id is None:
        org_reason = "organisation response did not contain exactly one verifiable numeric ID"
    elif org_id != target_organisation_id:
        org_reason = "returned organisation ID does not match the explicit target"
    else:
        org_reason = None

    use_count = Counter(
        record_id
        for pid in structurally_eligible
        for record_id in labels[pid].record_ids
    )
    assignment_conflicts = {
        pid for pid in structurally_eligible
        if any(use_count[record_id] > 1 for record_id in labels[pid].record_ids)
    }
    lookup_eligible = structurally_eligible - assignment_conflicts

    if org_matches:
        for pid in sorted(lookup_eligible):
            label = labels[pid]
            if pid not in pair_evidence:
                issues_by_pair[pid].append("original comparison evidence is missing")
                continue
            records: dict[str, Mapping[str, Any]] = {}
            for side, record_id in zip(("left", "right"), label.record_ids, strict=True):
                evidence = record_reads.get(record_id)
                if (
                    not isinstance(evidence, Mapping)
                    or evidence.get("module") != "Leads"
                    or evidence.get("organisation_id") != target_organisation_id
                ):
                    issues_by_pair[pid].append(
                        f"{side} record evidence is not bound to the verified organisation and Leads module"
                    )
                    failed_record_ids.add(record_id)
                    continue
                record, error = _record_result(evidence.get("response"), record_id)
                if error:
                    issues_by_pair[pid].append(f"{side} record {error}")
                    failed_record_ids.add(record_id)
                    if error == "record not found":
                        missing_side[side] += 1
                        missing_record_ids.add(record_id)
                    continue
                records[side] = record
            if len(records) != 2:
                continue
            retrieved_pair_ids.add(pid)
            source_sides = pair_evidence[pid]
            relevant_fields = set(source_sides["left"]) | set(source_sides["right"])
            approval_row = approval_rows.get(pid)
            replacement_fields, empty_replacement_entries = (
                _names(approval_row["replace_fields"]) if approval_row is not None else ([], 0)
            )
            if empty_replacement_entries or len(set(replacement_fields)) != len(replacement_fields):
                issues_by_pair[pid].append("proposed replacement field selection is malformed")
            required_fields = relevant_fields | set(replacement_fields) | set(execution_checks.LOCK_KEYS)
            absent = {
                side: sorted(name for name in required_fields if name not in records[side])
                for side in ("left", "right")
            }
            absent = {side: names for side, names in absent.items() if names}
            if absent:
                missing_required_fields[pid] = absent
                for side, names in absent.items():
                    issues_by_pair[pid].append(f"{side} record is incomplete; missing fields: {', '.join(names)}")
            else:
                complete_record_pair_ids.add(pid)
            if not metadata_bound:
                field_failures = {"evidence_binding": ["Leads metadata is not bound to the verified organisation"]}
            elif metadata_parsed is None:
                field_failures = {"missing_or_unrecognised": ["Leads field metadata"]}
            else:
                field_failures = _metadata_failures(set(replacement_fields), metadata_response)
            if field_failures:
                metadata_failures[pid] = field_failures
                issues_by_pair[pid].append(
                    "current Leads metadata could not be bound or a proposed replacement field failed validation"
                )

            changed: set[str] = set()
            conflicts: set[str] = set()
            for field_name in sorted(set(source_sides["left"]) | set(source_sides["right"])):
                kind = _identity_kind(field_name)
                old_left = source_sides["left"].get(field_name)
                old_right = source_sides["right"].get(field_name)
                new_left = records["left"].get(field_name)
                new_right = records["right"].get(field_name)
                if field_name in source_sides["left"] and _normalised(old_left, kind) != _normalised(new_left, kind):
                    changed.add(field_name)
                if field_name in source_sides["right"] and _normalised(old_right, kind) != _normalised(new_right, kind):
                    changed.add(field_name)
                if _is_personal_identity_field(field_name):
                    was_consistent = (
                        _normalised(old_left, kind) is not None
                        and _normalised(old_left, kind) == _normalised(old_right, kind)
                    )
                    is_conflict = (
                        _normalised(new_left, kind) is not None
                        and _normalised(new_right, kind) is not None
                        and _normalised(new_left, kind) != _normalised(new_right, kind)
                    )
                    if was_consistent and is_conflict:
                        conflicts.add(field_name)
            if changed:
                changed_fields[pid] = sorted(changed)
                issues_by_pair[pid].append("identity evidence changed since matching; renewed human review is required")
            if conflicts:
                new_conflicts[pid] = sorted(conflicts)
                issues_by_pair[pid].append("new personal identity conflicts were found")

            related_for_pair: dict[str, Any] = {}
            for side, record_id in zip(("left", "right"), label.record_ids, strict=True):
                per_record = related_records.get(record_id) if related_bound else None
                for list_name in REQUIRED_RELATED_LISTS:
                    result = _related_result(
                        per_record.get(list_name) if isinstance(per_record, Mapping) else None
                    )
                    related_for_pair[f"{side}.{list_name}"] = result
                    if not result["complete"]:
                        issues_by_pair[pid].append(
                            f"related-list evidence is incomplete for {side}.{list_name}"
                        )
            related_report[pid] = related_for_pair

            snapshot_fields = sorted(relevant_fields | set(replacement_fields))
            for side, record_id in zip(("left", "right"), label.record_ids, strict=True):
                snapshot_records[record_id] = {
                    field_name: records[side][field_name]
                    for field_name in snapshot_fields
                    if field_name in records[side]
                }

    pair_status: dict[str, dict[str, Any]] = {}
    for pid in duplicate_ids:
        label = labels[pid]
        reasons = list(issues_by_pair.get(pid, ()))
        if pid not in structurally_eligible:
            reasons.append("not an independent two-record duplicate pair (group or conflicting decision)")
        elif pid in assignment_conflicts:
            reasons.append("a CRM record appears in multiple duplicate operations")
        if not org_matches:
            reasons.append(f"organisation verification failed: {org_reason}")
        pair_status[pid] = {
            "status": "READY_FOR_HUMAN_APPROVAL_REVIEW" if not reasons else "BLOCKED",
            "left_record_id": label.left_record_id,
            "right_record_id": label.right_record_id,
            "label_provenance": _label_provenance(label),
            "reasons": reasons,
            "changed_identity_fields": changed_fields.get(pid, []),
            "new_personal_conflicts": new_conflicts.get(pid, []),
            "metadata_validation_failures": metadata_failures.get(pid, {}),
            "related_lists": related_report.get(pid, {}),
        }

    ready_ids = [pid for pid in duplicate_ids if pair_status[pid]["status"] == "READY_FOR_HUMAN_APPROVAL_REVIEW"]
    related_results = [
        item
        for pair in related_report.values()
        for item in pair.values()
    ]
    output = Path(output_dir)
    _secure_output_directory(output, Path(pair_details_path))
    paths = {
        "snapshot": output / "crm_snapshot.json",
        "approval_template": output / "merge_approval_template.csv",
        "report": output / "crm_lookup_report.json",
    }
    if any(path.exists() for path in paths.values()):
        raise MergeInputError("refusing to overwrite an existing Phase 34B output")

    snapshot_path: str | None = None
    snapshot_hash: str | None = None
    template_path: str | None = None
    if ready_ids:
        ready_records = {
            record_id: snapshot_records[record_id]
            for pid in ready_ids
            for record_id in labels[pid].record_ids
        }
        snapshot_bytes = (
            json.dumps({"records": ready_records}, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        ).encode()
        with open_private_text(paths["snapshot"], exclusive=True, newline="\n") as file:
            file.write(snapshot_bytes.decode())
        os.chmod(paths["snapshot"], 0o600)
        # Exercise the existing loader on precisely the file that will be used downstream.
        loaded = load_snapshots(paths["snapshot"])
        if loaded != ready_records:
            raise MergeInputError("fresh CRM snapshot did not round-trip through load_snapshots()")
        snapshot_path = str(paths["snapshot"])
        snapshot_hash = hashlib.sha256(snapshot_bytes).hexdigest()
        rows = generate_template(labels, ready_ids)
        write_template(rows, paths["approval_template"])
        template_path = str(paths["approval_template"])

    report: dict[str, Any] = {
        "phase": "34B",
        "module": "Leads",
        "evidence_kind": evidence_kind,
        "evidence_origin_note": (
            "The Python package does not authenticate externally supplied responses; live evidence must be collected "
            "from the user's authorised Zoho CRM MCP connection after organisation verification."
        ),
        "crm_network_calls_from_python": 0,
        "organisation": {
            "target_id": target_organisation_id,
            "returned_id": org_id,
            "verified": org_matches,
            "reason": org_reason,
        },
        "reviewed_duplicate_pairs": len(duplicate_ids),
        "eligible_for_crm_lookup": len(lookup_eligible),
        "pairs_with_both_records_found": len(retrieved_pair_ids),
        "pairs_with_missing_required_fields": missing_required_fields,
        "pairs_with_all_required_fields": len(complete_record_pair_ids),
        "ready_for_human_approval_review": len(ready_ids),
        "blocked_pairs": len(duplicate_ids) - len(ready_ids),
        "changed_identity_field_count": sum(len(fields) for fields in changed_fields.values()),
        "missing_records": {
            "left": missing_side["left"],
            "right": missing_side["right"],
            "approved_master": sum(
                row["master_record_id"] in missing_record_ids
                for pid, row in approval_rows.items() if pid in labels
            ),
            "approved_child": sum(
                row["child_record_id"] in missing_record_ids
                for pid, row in approval_rows.items() if pid in labels
            ),
        },
        "inaccessible_or_incomplete_record_reads": len(failed_record_ids - missing_record_ids),
        "changed_identity_fields": changed_fields,
        "new_personal_conflicts": new_conflicts,
        "metadata_validation_failures": metadata_failures,
        "metadata_validation_failure_count": sum(
            len(field_names)
            for categories in metadata_failures.values()
            for field_names in categories.values()
        ),
        "related_list_requirements": list(REQUIRED_RELATED_LISTS),
        "related_list_query_results": {
            "queries": len(related_results),
            "complete": sum(item["complete"] is True for item in related_results),
            "incomplete": sum(item["complete"] is False for item in related_results),
        },
        "related_list_scope_note": (
            "Only Notes, Attachments, Tasks, Events and Calls are checked; this is not a claim that all Lead "
            "relationships were examined."
        ),
        "pairs": pair_status,
        "snapshot": {"path": snapshot_path, "sha256": snapshot_hash},
        "approval_template": {"path": template_path, "all_reviewer_fields_blank": True},
        "historical_label_note": (
            "Historical simulated labels are not independently verified approvals. All generated approval fields "
            "remain blank; local_review_ui reviewer IDs are self-declared and unauthenticated."
        ),
        "outputs": {"report": str(paths["report"])},
    }
    _write_json_exclusive(paths["report"], report)
    return report


def _read_json(path: str | Path) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MergeInputError(f"cannot read JSON evidence file {path}: {exc}") from exc


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prepare private CRM snapshots from supplied read-only MCP evidence.")
    parser.add_argument("--labels", required=True)
    parser.add_argument("--pair-details", required=True)
    parser.add_argument("--target-organisation-id", required=True)
    parser.add_argument("--organisation-response", required=True)
    parser.add_argument(
        "--record-reads", required=True,
        help='JSON object {"records": {id: {"organisation_id": ..., "module": "Leads", "response": ...}}}',
    )
    parser.add_argument("--field-metadata", required=True, help="JSON wrapper with organisation_id, module and response")
    parser.add_argument("--related-responses", required=True, help="JSON wrapper with organisation_id, module and related records")
    parser.add_argument("--approval-csv")
    parser.add_argument("--evidence-kind", required=True, choices=("mcp", "mocked"))
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args(argv)
    try:
        # Verify the organisation before opening any supplied record or related-list result file.
        organisation_response = _read_json(args.organisation_response)
        org_id = _organisation_id(organisation_response)
        if org_id != args.target_organisation_id:
            report = prepare_crm_snapshot(
                args.labels,
                args.pair_details,
                target_organisation_id=args.target_organisation_id,
                organisation_response=organisation_response,
                evidence_kind=args.evidence_kind,
                output_dir=args.output_dir,
            )
            print(json.dumps(report["organisation"], indent=2, sort_keys=True))
            return 2
        record_bundle = _read_json(args.record_reads)
        record_reads = record_bundle.get("records") if isinstance(record_bundle, Mapping) else None
        if not isinstance(record_reads, Mapping):
            raise MergeInputError('record reads must be JSON {"records": {...}}')
        report = prepare_crm_snapshot(
            args.labels,
            args.pair_details,
            target_organisation_id=args.target_organisation_id,
            organisation_response=organisation_response,
            record_reads=record_reads,
            field_metadata_response=_read_json(args.field_metadata),
            related_responses=_read_json(args.related_responses),
            approval_csv=args.approval_csv,
            evidence_kind=args.evidence_kind,
            output_dir=args.output_dir,
        )
    except (MergeInputError, MergeValidationError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps({key: report[key] for key in (
        "evidence_kind", "reviewed_duplicate_pairs", "eligible_for_crm_lookup", "pairs_with_both_records_found",
        "pairs_with_all_required_fields", "changed_identity_field_count",
        "metadata_validation_failure_count", "related_list_query_results",
        "ready_for_human_approval_review", "blocked_pairs", "snapshot", "approval_template",
    )}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
