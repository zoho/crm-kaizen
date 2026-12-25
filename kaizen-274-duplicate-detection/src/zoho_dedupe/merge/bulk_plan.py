"""Bulk dry-run planning for independently approved Lead merges (offline, planning only).

Turns a *completed* approval CSV (one row per duplicate pair, the same columns as ``approval_csv.TEMPLATE_COLUMNS``)
into one sealed ``DRY_RUN_MANIFEST``. Nothing here contacts the CRM, invokes a tool or changes a record; the manifest is a
planning artefact that a later, separately approved execution stage must process one operation at a time.

Every approved row is handled on its own by the existing, unchanged code:

1. ``approval_csv.build_approval`` validates the row (and calls ``prepare_merge``) against the labels and snapshot.
2. ``run_dry_run`` builds the schema-validated Merge request through ``prepare_merge`` / ``merge_request``.
3. The MCP arguments are copied from that plan; no second request builder exists.

This module only adds the rules that exist because many rows are processed together:

* a duplicate component (built from ``DUPLICATE`` labels) must be exactly two records, so groups of three or more are
  blocked, and so are pairs whose labels conflict;
* a record may take part in at most one approved operation;
* a pair may appear in only one approved row.

An invalid row becomes a ``BLOCKED`` operation with its reasons; it is never dropped and never affects other rows.
A label, label source or engine classification is never merge authorisation: only the reviewer's explicit row is.
"""

from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import json
import os
import sys
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import spec
from .__main__ import DEFAULT_LABELS
from .approval_csv import (
    SUPPORTED_MODULE,
    _flag,
    _names,
    build_approval,
    generate_template,
    load_merge_snapshots,
    read_approval_csv,
    write_template,
)
from .dry_run import run_dry_run
from .errors import Issue, MergeError, MergeInputError, MergeValidationError
from .inputs import PairLabel, is_valid_record_id, load_labels
from .request import FIELD_NAME
from .schema import validate
from ..secure_output import ensure_private_directory, open_private_text

MANIFEST_VERSION = 1
MODE = "DRY_RUN_MANIFEST"
MCP_TOOL = "ZohoCRM_mergeRecords"
PLANNED = "PLANNED"
BLOCKED = "BLOCKED"
# Conservative planning limit: every operation needs its own fresh reads and human confirmation later.
MAX_BULK_OPERATIONS = 200
# Label sources the project already documents as not independently verified (see ``prepare_merge``).
UNVERIFIED_LABEL_SOURCES = frozenset({"owner_attested_bulk_confirmation", "simulated_owner_instruction"})
FUTURE_EXECUTION_REQUIREMENTS = (
    "fresh read of the master and child immediately before each operation, compared with the snapshot fingerprint",
    "validation of every selected field against current Leads field metadata",
    "a merge preview and an explicit human confirmation for each operation",
    "the human supplies an authorised ZohoCRM.modules.leads.WRITE or ZohoCRM.modules.leads.ALL scope for merge POST; status GET accepts ZohoCRM.modules.leads.READ or ZohoCRM.modules.leads.ALL",
    "one invocation of the tool per operation and never an automatic retry",
    "an append-only execution journal kept outside this sealed manifest",
    "post-merge verification of the master and the child",
    "complete related-list coverage must be established before execution; the current five-list check alone is incomplete",
)
NOTES = (
    "Planning artefact only: nothing was sent, no tool was invoked and no record was changed.",
    "A BLOCKED operation must never be executed.",
    "OAuth scope requirements follow the current Zoho operation documentation; the embedded OAS still names CREATE for POST, so the documentation values supersede that stale scope value.",
    "No OAuth scope is requested or granted automatically.",
)

__all__ = [
    "BLOCKED", "MANIFEST_VERSION", "MAX_BULK_OPERATIONS", "MCP_TOOL", "PLANNED", "DuplicateComponent",
    "build_bulk_manifest", "canonical_json", "duplicate_components", "file_sha256", "generate_bulk_template",
    "independent_pair_ids", "label_conflicts", "load_manifest", "main", "mcp_arguments", "plan_from_files",
    "sha256_hex", "validate_mcp_arguments", "validate_pair_details", "verify_manifest", "write_manifest",
]


# ----------------------------------------------------------------- hashing ---


def canonical_json(value: Any) -> str:
    """Sorted keys, compact separators: the rule that produced the hash of the executed synthetic merge."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def sha256_hex(value: str | bytes) -> str:
    return hashlib.sha256(value.encode("utf-8") if isinstance(value, str) else value).hexdigest()


def file_sha256(path: str | Path) -> str:
    try:
        return sha256_hex(Path(path).read_bytes())
    except OSError as exc:
        raise MergeInputError(f"cannot read {path}: {exc}") from exc


def validate_pair_details(labels: Mapping[str, PairLabel], pair_details_path: str | Path) -> list[Issue]:
    """Cross-check reviewed labels against the matching run that assigned their pair IDs."""
    issues: list[Issue] = []
    source = Path(pair_details_path)
    required = ("pair_result_id", "left_record_id", "right_record_id", "classification", "score")
    try:
        with source.open(encoding="utf-8-sig", newline="") as file:
            reader = csv.DictReader(file)
            header = list(reader.fieldnames or ())
            missing = [column for column in required if column not in header]
            if missing:
                return [Issue("PAIR_DETAILS_MISMATCH", f"pair_details.csv is missing columns {missing}", "pair_details")]
            report: dict[str, tuple[str, str, str, str]] = {}
            for number, row in enumerate(reader, start=2):
                if None in row:
                    issues.append(Issue("PAIR_DETAILS_MALFORMED", f"row {number} has the wrong number of cells",
                                        "pair_details"))
                    continue
                pair_id = (row.get("pair_result_id") or "").strip()
                if not pair_id:
                    issues.append(Issue("PAIR_DETAILS_MALFORMED", f"row {number} has a blank pair_result_id",
                                        "pair_details"))
                    continue
                if pair_id in report:
                    issues.append(Issue("DUPLICATE_PAIR_ROW",
                                        f"pair_details.csv contains pair_result_id {pair_id} more than once",
                                        "pair_details"))
                    continue
                report[pair_id] = (
                    (row.get("left_record_id") or "").strip(),
                    (row.get("right_record_id") or "").strip(),
                    (row.get("classification") or "").strip(),
                    (row.get("score") or "").strip(),
                )
    except (OSError, csv.Error) as exc:
        return [Issue("PAIR_DETAILS_MISMATCH", f"cannot read pair_details.csv: {exc}", "pair_details")]

    for pair_id, label in labels.items():
        pair = report.get(pair_id)
        if pair is None:
            issues.append(Issue("PAIR_ID_NOT_IN_REPORT",
                                f"pair ID {pair_id} does not belong to the supplied pair_details.csv",
                                "pair_details"))
            continue
        left, right, classification, score = pair
        if not is_valid_record_id(left) or not is_valid_record_id(right):
            issues.append(Issue("INVALID_CRM_RECORD_ID",
                                f"pair {pair_id} contains an invalid CRM record ID in pair_details.csv",
                                "pair_details"))
        if {left, right} != set(label.record_ids):
            issues.append(Issue("PAIR_ID_MISMATCH",
                                f"pair {pair_id} record IDs do not match pair_details.csv",
                                "pair_details"))
        if label.engine_classification != classification:
            issues.append(Issue("PROVENANCE_MISMATCH",
                                f"pair {pair_id} engine classification differs from pair_details.csv",
                                "pair_details"))
        if not _same_score(label.engine_score, score):
            issues.append(Issue("PROVENANCE_MISMATCH",
                                f"pair {pair_id} engine score differs from pair_details.csv",
                                "pair_details"))
    return issues


# -------------------------------------------------- duplicate components ---


@dataclass(frozen=True)
class DuplicateComponent:
    """Records connected by ``DUPLICATE`` labels, and whether every pair among them is labelled ``DUPLICATE``."""

    records: tuple[str, ...]
    fully_cross_labelled: bool

    @property
    def size(self) -> int:
        return len(self.records)


def duplicate_components(labels: Mapping[str, PairLabel]) -> list[DuplicateComponent]:
    """Connected components of the ``DUPLICATE``-label graph. Other decisions never connect records."""
    adjacency: dict[str, set[str]] = defaultdict(set)
    edges: set[frozenset[str]] = set()
    for label in labels.values():
        left, right = label.record_ids
        if label.human_decision != "DUPLICATE" or left == right:
            continue
        adjacency[left].add(right)
        adjacency[right].add(left)
        edges.add(frozenset((left, right)))
    owner: dict[str, int] = {}
    members: list[set[str]] = []
    for start in sorted(adjacency):
        if start in owner:
            continue
        found: set[str] = set()
        stack = [start]
        while stack:
            node = stack.pop()
            if node in found:
                continue
            found.add(node)
            stack.extend(adjacency[node] - found)
        for node in found:
            owner[node] = len(members)
        members.append(found)
    edge_count = Counter(owner[next(iter(edge))] for edge in edges)
    return [
        DuplicateComponent(tuple(sorted(group)), edge_count[index] == len(group) * (len(group) - 1) // 2)
        for index, group in enumerate(members)
    ]


def label_conflicts(labels: Mapping[str, PairLabel]) -> dict[frozenset[str], tuple[str, ...]]:
    """Record pairs that carry different human decisions under different pair IDs."""
    decisions: dict[frozenset[str], set[str]] = defaultdict(set)
    for label in labels.values():
        decisions[frozenset(label.record_ids)].add(label.human_decision)
    return {pair: tuple(sorted(found)) for pair, found in decisions.items() if len(found) > 1}


def _component_by_record(components: Sequence[DuplicateComponent]) -> dict[str, DuplicateComponent]:
    return {record: component for component in components for record in component.records}


def _exclusion_reason(label: PairLabel, by_record: Mapping[str, DuplicateComponent],
                      conflicts: Mapping[frozenset[str], tuple[str, ...]]) -> str | None:
    """Why a ``DUPLICATE`` pair is not an independent pair, or None when it is."""
    if frozenset(label.record_ids) in conflicts:
        return "the same record pair carries conflicting human decisions"
    component = by_record.get(label.left_record_id)
    if component is None or component.size <= 2:
        return None
    if component.fully_cross_labelled:
        return f"part of a group of {component.size} records (groups are not supported in this release)"
    return (f"part of a chain of {component.size} records with missing or non-DUPLICATE cross-pair decisions "
            "(groups are not supported in this release)")


def independent_pair_ids(labels: Mapping[str, PairLabel]) -> list[str]:
    """``DUPLICATE`` pairs that form a two-record component with no conflicting decision."""
    by_record = _component_by_record(duplicate_components(labels))
    conflicts = label_conflicts(labels)
    return [pid for pid, label in labels.items()
            if label.human_decision == "DUPLICATE" and _exclusion_reason(label, by_record, conflicts) is None]


# ----------------------------------------------------------------- template ---


def generate_bulk_template(labels: Mapping[str, PairLabel], *, include_group_pairs: bool = False,
                           pair_ids: Sequence[str] | None = None) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """The existing approval template rows, limited to independent pairs unless told otherwise.

    Returns ``(rows, excluded)``; ``excluded`` lists every ``DUPLICATE`` pair left out and why, so nothing is dropped
    silently. Reviewer columns are blank and nothing is pre-approved.
    """
    rows = generate_template(labels, pair_ids)
    if include_group_pairs:
        return rows, []
    by_record = _component_by_record(duplicate_components(labels))
    conflicts = label_conflicts(labels)
    kept: list[dict[str, str]] = []
    excluded: list[dict[str, str]] = []
    for row in rows:
        reason = _exclusion_reason(labels[row["pair_id"]], by_record, conflicts)
        if reason is None:
            kept.append(row)
        else:
            excluded.append({"pair_id": row["pair_id"], "reason": reason})
    if not kept:
        raise MergeInputError(
            "no independent two-record DUPLICATE pair is available for a bulk approval template "
            f"({len(excluded)} DUPLICATE pair(s) are excluded: groups of three or more and conflicts are not supported)")
    return kept, excluded


# ------------------------------------------------------------ MCP arguments ---


def mcp_arguments(plan: Mapping[str, Any]) -> dict[str, Any]:
    """The ``ZohoCRM_mergeRecords`` arguments, copied from the existing plan's request (nothing is re-derived)."""
    return {
        "path_variables": {"module": plan["module"], "masterRecordId": plan["master_record_id"]},
        "body": copy.deepcopy(plan["request"]["body"]),
    }


def validate_mcp_arguments(arguments: Any) -> list[Issue]:
    """Check the arguments against the tool's verified input structure and this release's scope.

    Allowed: ``path_variables`` and ``body.merge`` with exactly one object holding exactly one child that has an ``id``
    and plain ``_fields`` entries. Never allowed here: ``query_params`` (``feature``), ``master_record_fields`` and
    ``_data``.
    """
    issues: list[Issue] = []
    add = lambda code, message, path="": issues.append(Issue(code, message, path))
    if not isinstance(arguments, Mapping) or set(arguments) != {"path_variables", "body"}:
        return [Issue("MCP_ARGUMENTS_INVALID", "arguments must be exactly path_variables and body (no query_params)")]
    path_variables, body = arguments["path_variables"], arguments["body"]
    if not isinstance(path_variables, Mapping) or set(path_variables) != {"module", "masterRecordId"}:
        add("MCP_ARGUMENTS_INVALID", "path_variables must be exactly module and masterRecordId", "path_variables")
        return issues
    if path_variables["module"] != SUPPORTED_MODULE:
        add("MCP_ARGUMENTS_INVALID", f"module must be {SUPPORTED_MODULE}", "path_variables.module")
    if not is_valid_record_id(path_variables["masterRecordId"]):
        add("MCP_ARGUMENTS_INVALID", "masterRecordId must be a numeric string", "path_variables.masterRecordId")
    if not isinstance(body, Mapping):
        add("MCP_ARGUMENTS_INVALID", "body must be an object", "body")
        return issues
    issues += [Issue("MCP_ARGUMENTS_INVALID", p.message, f"body{p.path[1:]}") for p in validate(body, spec.REQUEST_BODY_SCHEMA)]
    merge = body.get("merge")
    if set(body) != {"merge"} or not isinstance(merge, list) or len(merge) != 1 or not isinstance(merge[0], Mapping):
        add("MCP_ARGUMENTS_INVALID", "body must be exactly one merge object", "body.merge")
        return issues
    entry = merge[0]
    if set(entry) != {"data"}:
        add("MCP_ARGUMENTS_INVALID", "master_record_fields and other keys are not used by this release", "body.merge[0]")
    data = entry.get("data")
    if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], Mapping):
        add("MCP_ARGUMENTS_INVALID", "exactly one child is allowed per operation", "body.merge[0].data")
        return issues
    child = data[0]
    if not set(child) <= {"id", "_fields"} or not is_valid_record_id(child.get("id")):
        add("MCP_ARGUMENTS_INVALID", "the child must have a numeric id and only _fields besides", "body.merge[0].data[0]")
    if child.get("id") == path_variables["masterRecordId"]:
        add("MCP_ARGUMENTS_INVALID", "master and child are the same record", "body.merge[0].data[0].id")
    fields = child.get("_fields")
    if not isinstance(fields, list) or not fields:
        add("MCP_ARGUMENTS_INVALID", "at least one explicitly selected field is required", "body.merge[0].data[0]._fields")
        return issues
    names: list[Any] = []
    for index, field in enumerate(fields):
        if (not isinstance(field, Mapping) or set(field) != {"api_name"} or not isinstance(field["api_name"], str)
                or FIELD_NAME.fullmatch(field["api_name"]) is None):
            add("MCP_ARGUMENTS_INVALID", "each field must be exactly {api_name} (no _data)",
                f"body.merge[0].data[0]._fields[{index}]")
        else:
            names.append(field["api_name"])
    if len(set(names)) != len(names):
        add("MCP_ARGUMENTS_INVALID", "a field is selected more than once", "body.merge[0].data[0]._fields")
    return issues


# ----------------------------------------------------------------- planning ---


def _same_score(left: str, right: str) -> bool:
    try:
        return float(left) == float(right)
    except ValueError:
        return left == right


def snapshot_fingerprint(snapshots: Mapping[str, Mapping[str, str | None]], master: str, child: str) -> str:
    return sha256_hex(canonical_json({master: dict(snapshots[master]), child: dict(snapshots[child])}))


def _provenance(row: Mapping[str, str], label: PairLabel | None, number: int) -> dict[str, Any]:
    source = label.label_source if label else row["label_source"]
    if source == "local_review_ui":
        label_verification = "SELF_DECLARED_REVIEWER_NOT_AUTHENTICATED"
    elif source in UNVERIFIED_LABEL_SOURCES:
        label_verification = "NOT_INDEPENDENTLY_VERIFIED"
    else:
        label_verification = "UNKNOWN"
    return {
        "csv_row": number,
        "approved_by": row["approved_by"] or None,
        "approved_at": row["approved_at"] or None,
        "duplicate_confirmed": _flag(row["duplicate_confirmed"]) is True,
        "acknowledged_empty_child_fields": _names(row["acknowledge_empty_child_fields"])[0],
        "label_source": source,
        "label_verification": label_verification,
        "engine_classification": label.engine_classification if label else row["engine_classification"],
        "engine_score": label.engine_score if label else row["engine_score"],
        "owner_override": label.owner_override if label else None,
        "authorisation": "explicit reviewer row; labels, label sources and engine results are never merge authorisation",
    }


def _row_records(row: Mapping[str, str]) -> set[str]:
    return {value for value in (row["left_record_id"], row["right_record_id"], row["master_record_id"],
                                row["child_record_id"]) if value}


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _check_created_at(value: str) -> str:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        parsed = None
    if parsed is None or parsed.tzinfo is None:
        raise MergeInputError("created_at must be an ISO-8601 timestamp with a time zone")
    return value


def seal(manifest: dict[str, Any]) -> dict[str, Any]:
    """Set ``manifest_sha256`` to the SHA-256 of the canonical JSON of everything else."""
    body = {key: value for key, value in manifest.items() if key != "manifest_sha256"}
    return {**body, "manifest_sha256": sha256_hex(canonical_json(body))}


def build_bulk_manifest(labels: Mapping[str, PairLabel], rows: Sequence[Mapping[str, str]],
                        snapshots: Mapping[str, Mapping[str, str | None]], *,
                        sources: Mapping[str, Mapping[str, str]] | None = None,
                        created_at: str | None = None,
                        target_organisation_id: str | None = None,
                        runtime_organisation_id: str | None = None,
                        target_org_id: str | None = None,
                        runtime_org_id: str | None = None) -> dict[str, Any]:
    """Plan every approved row independently and return the sealed ``DRY_RUN_MANIFEST``. Sends nothing."""
    target_organisation_id = target_organisation_id if target_organisation_id is not None else target_org_id
    runtime_organisation_id = runtime_organisation_id if runtime_organisation_id is not None else runtime_org_id
    created = _check_created_at(created_at) if created_at is not None else _now()
    if target_organisation_id is not None:
        target_organisation_id = str(target_organisation_id).strip()
        if not target_organisation_id or not target_organisation_id.isdigit():
            raise MergeInputError("target_organisation_id must be a non-empty numeric CRM organisation ID")
    if runtime_organisation_id is not None:
        runtime_organisation_id = str(runtime_organisation_id).strip()
        if not runtime_organisation_id or not runtime_organisation_id.isdigit():
            raise MergeInputError("runtime_organisation_id must be a non-empty numeric CRM organisation ID")
    if target_organisation_id is not None and runtime_organisation_id is not None \
            and target_organisation_id != runtime_organisation_id:
        raise MergeInputError("runtime organisation does not match the explicitly configured target organisation")
    components = duplicate_components(labels)
    by_record = _component_by_record(components)
    conflicts = label_conflicts(labels)
    pair_rows = Counter(row["pair_id"] for row in rows if row["pair_id"])

    candidates: list[dict[str, Any]] = []
    not_approved: list[dict[str, Any]] = []
    for number, row in enumerate(rows, start=2):
        if _flag(row["approved"]) is False:
            not_approved.append({"csv_row": number, "pair_id": row["pair_id"]})
            continue
        candidates.append({"row": row, "number": number, "issues": [], "approval": None})
    if not candidates:
        raise MergeInputError("no row has approved=true, so there is nothing to plan; a reviewer must approve rows explicitly")
    if len(candidates) > MAX_BULK_OPERATIONS:
        raise MergeInputError(
            f"{len(candidates)} approved rows exceed the bulk planning limit of {MAX_BULK_OPERATIONS}; split the approval file")

    for item in candidates:
        row, issues = item["row"], item["issues"]
        label = labels.get(row["pair_id"])
        if pair_rows[row["pair_id"]] > 1 and row["pair_id"]:
            issues.append(Issue("DUPLICATE_PAIR_ROW", f"pair_id appears in {pair_rows[row['pair_id']]} approved rows", "pair_id"))
        if label is not None and label.human_decision == "DUPLICATE":
            reason = _exclusion_reason(label, by_record, conflicts)
            if reason is not None:
                code = "LABEL_CONFLICT" if "conflicting" in reason else "GROUP_NOT_SUPPORTED"
                issues.append(Issue(code, reason, "pair_id"))
        if label is not None:
            if (row["label_source"] != label.label_source or row["engine_classification"] != label.engine_classification
                    or not _same_score(row["engine_score"], label.engine_score)):
                issues.append(Issue("PROVENANCE_MISMATCH",
                                    "label_source, engine_classification and engine_score must be the label's own values",
                                    "pair_id"))
        try:
            item["approval"] = build_approval([row], labels, snapshots)
        except MergeValidationError as exc:
            issues.extend(exc.issues)

    users: dict[str, list[int]] = defaultdict(list)
    for index, item in enumerate(candidates):
        for record in _row_records(item["row"]):
            users[record].append(index)
    for index, item in enumerate(candidates):
        for record in sorted(_row_records(item["row"])):
            others = [i for i in users[record] if i != index]
            if others:
                names = ", ".join(f"op-{i + 1:04d}" for i in others)
                item["issues"].append(Issue(
                    "RECORD_IN_MULTIPLE_OPERATIONS",
                    f"record {record} is also used by {names}; a record may take part in only one operation", "record"))

    operations = [_operation(index, item, labels, snapshots) for index, item in enumerate(candidates)]
    planned = sum(op["planning_status"] == PLANNED for op in operations)
    manifest = {
        "manifest_version": MANIFEST_VERSION,
        "created_at": created,
        "mode": MODE,
        "executed": False,
        "network_calls": 0,
        "crm_modified": False,
        "credentials_used": False,
        "mcp_invoked": False,
        "module": SUPPORTED_MODULE,
        "scope": "independent two-record duplicate pairs; one master and one child per operation; groups are blocked",
        "target_organisation_id": target_organisation_id,
        "runtime_organisation_id": runtime_organisation_id,
        "sources": {name: dict(value) for name, value in (sources or {}).items()},
        "summary": {
            "csv_rows": len(rows), "approved_rows": len(candidates), "not_approved_rows": len(not_approved),
            "operations": len(operations), "planned": planned, "blocked": len(operations) - planned,
            "issue_codes": dict(sorted(Counter(i["code"] for op in operations for i in op["validation_issues"]).items())),
        },
        "operations": operations,
        "not_approved_rows": not_approved,
        "future_execution_requirements": list(FUTURE_EXECUTION_REQUIREMENTS),
        "notes": list(NOTES),
    }
    return seal(manifest)


def _operation(index: int, item: Mapping[str, Any], labels: Mapping[str, PairLabel],
               snapshots: Mapping[str, Mapping[str, str | None]]) -> dict[str, Any]:
    row, issues = item["row"], list(item["issues"])
    label = labels.get(row["pair_id"])
    operation: dict[str, Any] = {
        "operation_id": f"op-{index + 1:04d}",
        "sequence": index + 1,
        "pair_id": row["pair_id"],
        "module": SUPPORTED_MODULE,
        "master_record_id": row["master_record_id"] or None,
        "child_record_id": row["child_record_id"] or None,
        "replace_fields": _names(row["replace_fields"])[0],
        "approval": _provenance(row, label, item["number"]),
        "snapshot_fingerprint": None,
        "mcp_tool": None,
        "mcp_arguments": None,
        "request_sha256": None,
        "dry_run": None,
    }
    arguments: dict[str, Any] | None = None
    if not issues and item["approval"] is not None:
        report = run_dry_run(labels, [item["approval"]], snapshots, include_values=False)
        result = report["result"]
        if result["status"] != "VALID":
            issues.extend(Issue(i["code"], i["message"], i.get("path", "")) for i in result["issues"])
        else:
            plan = result["plan"]
            arguments = mcp_arguments(plan)
            issues.extend(validate_mcp_arguments(arguments))
            operation["dry_run"] = {
                "status": "VALID", "mode": report["mode"], "executed": report["executed"],
                "network_calls": report["network_calls"], "crm_modified": report["crm_modified"],
                "schema_validation": result["schema_validation"],
                "fields_replaced_from_child": plan["fields_replaced_from_child"],
                "fields_keeping_master_values_count": len(plan["fields_keeping_master_values"]),
                "warnings": plan["warnings"], "required_oauth_scopes": plan["required_oauth_scopes"],
                "oauth_scope_alternatives": plan["oauth_scope_alternatives"],
            }
    if issues or arguments is None:
        operation.update(planning_status=BLOCKED, dry_run=None)
    else:
        master, child = operation["master_record_id"], operation["child_record_id"]
        operation.update(
            planning_status=PLANNED, snapshot_fingerprint=snapshot_fingerprint(snapshots, master, child),
            mcp_tool=MCP_TOOL, mcp_arguments=arguments, request_sha256=sha256_hex(canonical_json(arguments)))
    operation["validation_issues"] = [issue.as_dict() for issue in issues]
    return operation


# ------------------------------------------------------------------ sealing ---


def verify_manifest(manifest: Any) -> list[Issue]:
    """Re-check the seal and every invariant. An empty list means the manifest is intact and consistent."""
    issues: list[Issue] = []
    add = lambda code, message, path="": issues.append(Issue(code, message, path))
    if not isinstance(manifest, Mapping):
        return [Issue("MANIFEST_MALFORMED", "the manifest must be a JSON object")]
    for key, expected in (("executed", False), ("crm_modified", False), ("credentials_used", False), ("mcp_invoked", False)):
        if manifest.get(key) is not expected:
            add("MANIFEST_NOT_DRY_RUN", f"{key} must be {expected}", key)
    if type(manifest.get("network_calls")) is not int or manifest.get("network_calls") != 0:
        add("MANIFEST_NOT_DRY_RUN", "network_calls must be 0", "network_calls")
    if manifest.get("mode") != MODE:
        add("MANIFEST_NOT_DRY_RUN", f"mode must be {MODE}", "mode")
    if manifest.get("manifest_version") != MANIFEST_VERSION:
        add("MANIFEST_VERSION_UNSUPPORTED", f"manifest_version must be {MANIFEST_VERSION}", "manifest_version")
    target_org = manifest.get("target_organisation_id")
    runtime_org = manifest.get("runtime_organisation_id")
    if target_org is not None:
        if not isinstance(target_org, str) or not target_org.isdigit():
            add("TARGET_ORGANISATION_INVALID", "target_organisation_id must be a numeric CRM organisation ID",
                "target_organisation_id")
        if runtime_org is None:
            add("TARGET_ORGANISATION_UNVERIFIED",
                "runtime_organisation_id must be supplied from ZohoCRM_getOrganization",
                "runtime_organisation_id")
        elif target_org != runtime_org:
            add("TARGET_ORGANISATION_MISMATCH",
                "runtime_organisation_id does not match target_organisation_id", "runtime_organisation_id")
    body = {key: value for key, value in manifest.items() if key != "manifest_sha256"}
    try:
        if manifest.get("manifest_sha256") != sha256_hex(canonical_json(body)):
            add("MANIFEST_HASH_MISMATCH", "manifest_sha256 does not match the content: the manifest was modified", "manifest_sha256")
    except (TypeError, ValueError):
        add("MANIFEST_MALFORMED", "the manifest content is not valid JSON data")
        return issues

    operations = manifest.get("operations")
    if not isinstance(operations, list) or not operations:
        add("MANIFEST_MALFORMED", "operations must be a non-empty list", "operations")
        return issues
    ids = [op.get("operation_id") if isinstance(op, Mapping) else None for op in operations]
    if len(set(ids)) != len(ids):
        add("MANIFEST_MALFORMED", "operation IDs must be unique", "operations")
    planned_records: Counter[str] = Counter()
    for index, op in enumerate(operations):
        where = f"operations[{index}]"
        if not isinstance(op, Mapping):
            add("MANIFEST_MALFORMED", "an operation must be an object", where)
            continue
        if op.get("sequence") != index + 1:
            add("MANIFEST_MALFORMED", "sequence must run 1..n in order", f"{where}.sequence")
        status = op.get("planning_status")
        if status == BLOCKED:
            if not op.get("validation_issues"):
                add("MANIFEST_MALFORMED", "a BLOCKED operation must explain why", f"{where}.validation_issues")
            if any(op.get(key) is not None for key in ("mcp_tool", "mcp_arguments", "request_sha256")):
                add("MANIFEST_MALFORMED", "a BLOCKED operation must carry no MCP request", where)
            continue
        if status != PLANNED:
            add("MANIFEST_MALFORMED", "planning_status must be PLANNED or BLOCKED", f"{where}.planning_status")
            continue
        if op.get("validation_issues"):
            add("MANIFEST_MALFORMED", "a PLANNED operation must have no validation issues", f"{where}.validation_issues")
        arguments = op.get("mcp_arguments")
        if op.get("mcp_tool") != MCP_TOOL:
            add("MANIFEST_MALFORMED", f"mcp_tool must be {MCP_TOOL}", f"{where}.mcp_tool")
        problems = validate_mcp_arguments(arguments)
        issues.extend(Issue(p.code, p.message, f"{where}.{p.path}") for p in problems)
        if problems:
            continue
        if op.get("request_sha256") != sha256_hex(canonical_json(arguments)):
            add("REQUEST_HASH_MISMATCH", "request_sha256 does not match mcp_arguments", f"{where}.request_sha256")
        child = arguments["body"]["merge"][0]["data"][0]
        if (arguments["path_variables"]["masterRecordId"] != op.get("master_record_id") or child["id"] != op.get("child_record_id")
                or [f["api_name"] for f in child["_fields"]] != op.get("replace_fields")):
            add("MANIFEST_MALFORMED", "mcp_arguments disagree with the operation's master, child or fields", where)
        planned_records.update({op.get("master_record_id"), op.get("child_record_id")})
    shared = sorted(record for record, count in planned_records.items() if count > 1)
    if shared:
        add("RECORD_IN_MULTIPLE_OPERATIONS", f"records {shared} appear in more than one PLANNED operation", "operations")
    summary = manifest.get("summary")
    planned = sum(isinstance(op, Mapping) and op.get("planning_status") == PLANNED for op in operations)
    if not isinstance(summary, Mapping) or (summary.get("operations"), summary.get("planned"), summary.get("blocked")) != (
            len(operations), planned, len(operations) - planned):
        add("MANIFEST_MALFORMED", "summary counts disagree with the operations", "summary")
    return issues


def write_manifest(manifest: Mapping[str, Any], path: str | Path) -> Path:
    """Write the sealed manifest privately and read-only (directory 0700, file 0400); never overwrite."""
    problems = verify_manifest(manifest)
    if problems:
        raise MergeValidationError(problems)
    target = Path(path)
    try:
        ensure_private_directory(target.parent)
        with open_private_text(target, exclusive=True, newline="\n") as file:
            file.write(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        os.chmod(target, 0o400)
    except FileExistsError as exc:
        raise MergeInputError(f"refusing to overwrite existing file {target}") from exc
    except OSError as exc:
        raise MergeInputError(f"cannot write {target}: {exc}") from exc
    return target


def load_manifest(path: str | Path) -> dict[str, Any]:
    """Read a manifest and refuse it unless its seal and invariants hold."""
    source = Path(path)
    try:
        manifest = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MergeInputError(f"cannot read manifest {source}: {exc}") from exc
    problems = verify_manifest(manifest)
    if problems:
        raise MergeValidationError(problems)
    return manifest


# --------------------------------------------------------------------- files ---


def plan_from_files(labels_path: str | Path, approval_csv: str | Path, snapshot_path: str | Path, *,
                    created_at: str | None = None, pair_details_path: str | Path | None = None,
                    target_organisation_id: str | None = None,
                    runtime_organisation_id: str | None = None,
                    pair_details_csv: str | Path | None = None,
                    target_org_id: str | None = None,
                    runtime_org_id: str | None = None) -> dict[str, Any]:
    """Labels + completed approval CSV + snapshot -> sealed manifest, recording each input file's SHA-256."""
    pair_details_path = pair_details_path if pair_details_path is not None else pair_details_csv
    target_organisation_id = target_organisation_id if target_organisation_id is not None else target_org_id
    runtime_organisation_id = runtime_organisation_id if runtime_organisation_id is not None else runtime_org_id
    labels = load_labels(labels_path)
    if pair_details_path is not None:
        problems = validate_pair_details(labels, pair_details_path)
        if problems:
            raise MergeValidationError(problems)
    sources = {
        "labels": {"file": Path(labels_path).name, "sha256": file_sha256(labels_path)},
        "approval_csv": {"file": Path(approval_csv).name, "sha256": file_sha256(approval_csv)},
        "snapshot": {"file": Path(snapshot_path).name, "sha256": file_sha256(snapshot_path)},
    }
    if pair_details_path is not None:
        sources["pair_details"] = {
            "file": Path(pair_details_path).name,
            "sha256": file_sha256(pair_details_path),
        }
    return build_bulk_manifest(
        labels, read_approval_csv(approval_csv), load_merge_snapshots(snapshot_path),
        sources=sources, created_at=created_at,
        target_organisation_id=target_organisation_id,
        runtime_organisation_id=runtime_organisation_id)


# ------------------------------------------------------------------------ CLI ---


def _print_manifest(manifest: Mapping[str, Any], path: Path | None) -> None:
    summary = manifest["summary"]
    print("BULK DRY-RUN MANIFEST - nothing was sent to the CRM; no tool was invoked; no record was changed.")
    print(f"Operations: {summary['operations']}  PLANNED: {summary['planned']}  BLOCKED: {summary['blocked']}  "
          f"(rows not approved: {summary['not_approved_rows']})")
    for op in manifest["operations"]:
        line = f"  {op['operation_id']}  {op['pair_id'] or '-'}  {op['planning_status']}"
        if op["planning_status"] == PLANNED:
            line += (f"  master {op['master_record_id']} <- child {op['child_record_id']}  fields "
                     f"{';'.join(op['replace_fields'])}  sha256 {op['request_sha256']}")
        print(line)
        for issue in op["validation_issues"]:
            print(f"      - {issue['code']}: {issue['message']}")
    print(f"manifest_sha256: {manifest['manifest_sha256']}")
    if path is not None:
        print(f"Manifest: {path} (read-only)")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m zoho_dedupe.merge.bulk_plan",
        description="Offline: prepare a bulk approval template and a sealed bulk dry-run manifest for independently "
                    "approved Lead merge pairs. Never contacts the CRM, never invokes a tool, never executes a merge.")
    sub = parser.add_subparsers(dest="command", required=True)
    template = sub.add_parser("template", help="write a blank approval CSV (independent DUPLICATE pairs only)")
    template.add_argument("--labels", type=Path, default=DEFAULT_LABELS)
    template.add_argument("--output", type=Path, required=True)
    template.add_argument("--pair-id", action="append", dest="pair_ids", help="only this pair (repeatable)")
    template.add_argument("--include-group-pairs", action="store_true",
                          help="also list pairs that belong to groups of three or more (the planner blocks them)")
    plan = sub.add_parser("plan", help="plan every approved row and write the sealed manifest")
    plan.add_argument("--labels", type=Path, default=DEFAULT_LABELS)
    plan.add_argument("--approval-csv", type=Path, required=True)
    plan.add_argument("--snapshot", type=Path, required=True)
    plan.add_argument("--output", type=Path, required=True)
    plan.add_argument("--created-at", default=None, help="ISO-8601 timestamp with a time zone (default: now)")
    plan.add_argument("--pair-details", type=Path, default=None,
                      help="the matching run's pair_details.csv; validates pair IDs and CRM IDs")
    plan.add_argument("--target-org", default=None,
                      help="explicit Zoho CRM organisation ID; must match the runtime getOrganization result")
    plan.add_argument("--runtime-org", default=None,
                      help="organisation ID returned by ZohoCRM_getOrganization")
    verify = sub.add_parser("verify", help="re-check a manifest's seal and invariants")
    verify.add_argument("--manifest", type=Path, required=True)
    args = parser.parse_args(argv)

    try:
        if args.command == "template":
            rows, excluded = generate_bulk_template(
                load_labels(args.labels), include_group_pairs=args.include_group_pairs, pair_ids=args.pair_ids)
            path = write_template(rows, args.output)
            print(f"Wrote {len(rows)} independent DUPLICATE pair(s) to {path}. Reviewer columns are blank; nothing is approved.")
            if excluded:
                print(f"Excluded {len(excluded)} DUPLICATE pair(s): groups of three or more and conflicting labels are "
                      "not supported in this release. Use --include-group-pairs to list them (they will be blocked).")
            return 0
        if args.command == "verify":
            manifest = load_manifest(args.manifest)
            print(f"Manifest is intact: {manifest['manifest_sha256']} ({manifest['summary']['planned']} PLANNED, "
                  f"{manifest['summary']['blocked']} BLOCKED). Nothing was sent to the CRM.")
            return 0
        manifest = plan_from_files(
            args.labels, args.approval_csv, args.snapshot, created_at=args.created_at,
            pair_details_path=args.pair_details, target_organisation_id=args.target_org,
            runtime_organisation_id=args.runtime_org)
        path = write_manifest(manifest, args.output)
        _print_manifest(manifest, path)
        return 0 if manifest["summary"]["blocked"] == 0 else 2
    except MergeValidationError as exc:
        print("The manifest failed verification:")
        for issue in exc.issues:
            print(f"  - {issue.code}: {issue.message}" + (f" [{issue.path}]" if issue.path else ""))
        return 2
    except MergeError as exc:
        print(f"Could not run: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
