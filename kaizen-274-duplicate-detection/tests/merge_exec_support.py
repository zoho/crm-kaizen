"""Shared builders for the execution tests: manifests, fake MCP results and evidence (synthetic data only)."""

from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from zoho_dedupe.merge import load_labels, load_snapshots
from zoho_dedupe.merge.approval_csv import TEMPLATE_COLUMNS
from zoho_dedupe.merge.bulk_plan import build_bulk_manifest, file_sha256
from zoho_dedupe.merge.execution_checks import REQUIRED_RELATED_LISTS

FIXTURES = Path(__file__).parent / "fixtures" / "merge"
LABELS_PATH = FIXTURES / "consolidated_labels.csv"
SNAPSHOT_PATH = FIXTURES / "snapshot.json"
SUCCESS_OBSERVED = json.loads((FIXTURES / "mcp_merge_success_observed.json").read_text(encoding="utf-8"))
EMPTY_204 = json.loads((FIXTURES / "mcp_empty_204_observed.json").read_text(encoding="utf-8"))
LABELS = load_labels(LABELS_PATH)
SNAPSHOTS = load_snapshots(SNAPSHOT_PATH)
IST = timezone(timedelta(hours=5, minutes=30))
T0 = datetime(2026, 12, 21, 8, 0, 0, tzinfo=IST)
A, B = "9000000000000000001", "9000000000000000002"  # pair-synth-001: A is the child, B the master
G, H = "9000000000000000007", "9000000000000000008"  # pair-synth-004: G is the child, H the master


class Clock:
    """A settable clock so freshness windows can be tested without waiting."""

    def __init__(self, start: datetime = T0) -> None:
        self.current = start

    def __call__(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += timedelta(seconds=seconds)


def approved_row(pair_id: str, left: str, right: str, master: str, child: str, fields: str, source: str, score: str) -> dict[str, str]:
    row = {column: "" for column in TEMPLATE_COLUMNS}
    row.update(
        pair_id=pair_id, left_record_id=left, right_record_id=right, label_source=source, engine_classification="EXACT_DUPLICATE",
        engine_score=score, master_record_id=master, child_record_id=child, replace_fields=fields, approved="true",
        approved_by="Synthetic Reviewer", approved_at="2026-12-20T16:30:00+05:30", duplicate_confirmed="true")
    return row


def row_001(fields: str = "Company") -> dict[str, str]:
    return approved_row("pair-synth-001", A, B, B, A, fields, "simulated_owner_instruction", "100.0")


def row_004(fields: str = "Website") -> dict[str, str]:
    return approved_row("pair-synth-004", G, H, H, G, fields, "owner_attested_bulk_confirmation", "99.0")


def make_manifest(*rows: dict[str, str]) -> dict[str, Any]:
    rows = rows or (row_001(),)
    sources = {"snapshot": {"file": SNAPSHOT_PATH.name, "sha256": file_sha256(SNAPSHOT_PATH)}}
    return build_bulk_manifest(LABELS, list(rows), SNAPSHOTS, sources=sources, created_at="2026-12-21T07:00:00+05:30")


def operation(manifest: dict[str, Any], index: int = 0) -> dict[str, Any]:
    return manifest["operations"][index]


# --------------------------------------------------------- fake MCP results ---


def full_record(record_id: str, values: dict[str, Any] | None = None, **flags: Any) -> dict[str, Any]:
    """A getRecord-style record: the snapshot values plus the system fields the preflight needs."""
    record: dict[str, Any] = {**copy.deepcopy(SNAPSHOTS[record_id]), "id": record_id, "Locked__s": False, "$locked_for_me": False,
                              "$in_merge": False, "$process_flow": False, "$orchestration": False, "$pathfinder": False,
                              "$approval_state": "approved", "$review": None,
                              "$approval": {"approve": False, "reject": False, "recall": False},
                              "$review_process": {"approve": False, "reject": False, "resubmit": False}}
    record.update(values or {})
    record.update(flags)
    return record


def read_envelope(*records: dict[str, Any], more_records: bool = False) -> dict[str, Any]:
    return {"status": "success", "headers": {"content-type": "application/json;charset=UTF-8"},
            "data": {"data": list(records), "info": {"count": len(records), "more_records": more_records, "page": 1}}}


def field_metadata(**overrides: dict[str, Any]) -> dict[str, Any]:
    names = ["First_Name", "Last_Name", "Email", "Phone", "Mobile", "Company", "Website", "City", "State", "Country", "Description"]
    fields = {name: {"api_name": name, "data_type": "text", "json_type": "string", "read_only": False, "field_read_only": False,
                     "operation_type": {"api_update": True, "api_create": True}} for name in names}
    fields["Record_Image"] = {"api_name": "Record_Image", "data_type": "profileimage", "read_only": False, "field_read_only": False,
                              "operation_type": {"api_update": True}}
    for name, change in overrides.items():
        fields[name] = {**fields.get(name, {"api_name": name}), **change}
    return {"status": "success", "headers": {}, "data": {"fields": list(fields.values())}}


def preflight_evidence(op: dict[str, Any], *, at: datetime = T0, **overrides: Any) -> dict[str, Any]:
    master, child = op["master_record_id"], op["child_record_id"]
    evidence: dict[str, Any] = {
        "retrieved_at": at.isoformat(), "target_confirmed": True, "requested_ids": [master, child],
        "record_reads": [read_envelope(full_record(master), full_record(child))],
        "field_metadata": field_metadata(), "related": {name: EMPTY_204 for name in REQUIRED_RELATED_LISTS},
    }
    evidence.update(overrides)
    return evidence


def post_merge_evidence(op: dict[str, Any], *, at: datetime, master_values: dict[str, Any] | None = None, child_present: bool = False,
                        **overrides: Any) -> dict[str, Any]:
    """Fresh reads after a merge: the master holds the child's values for the replaced fields, and the child is gone."""
    master, child = op["master_record_id"], op["child_record_id"]
    replaced = {name: SNAPSHOTS[child][name] for name in op["replace_fields"]}
    records = [full_record(master, {**replaced, **(master_values or {})})]
    if child_present:
        records.append(full_record(child))
    evidence: dict[str, Any] = {"retrieved_at": at.isoformat(), "requested_ids": [master, child],
                                "record_reads": [read_envelope(*records)]}
    evidence.update(overrides)
    return evidence


def success_response(master: str) -> dict[str, Any]:
    """The observed Phase 27 success shape, with the planned master ID."""
    response = copy.deepcopy(SUCCESS_OBSERVED)
    response["data"]["merge"][0]["details"]["id"] = master
    return response
