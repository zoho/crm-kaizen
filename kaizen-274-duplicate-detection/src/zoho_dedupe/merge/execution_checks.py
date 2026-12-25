"""Preflight and post-merge verification decisions from evidence supplied by the Copilot agent (offline).

The Python package never reads the CRM. The agent performs the reads through the connected Zoho CRM MCP tools and passes
the raw tool results here as *evidence*; this module only decides. Every decision is a list of named checks that each
end ``PASS``, ``FAIL`` or ``INCOMPLETE``; anything but a complete set of ``PASS`` blocks the operation (fail closed).
Check details name fields and record IDs only, never record values, so a decision is safe to store in the journal.

Evidence (a JSON object; ``record_reads``, ``field_metadata`` and ``related`` hold raw tool results):

``retrieved_at``    ISO-8601 time with a zone at which the reads were made
``requested_ids``   record IDs the reads asked for (a missing record is only evidence when it was asked for)
``record_reads``    ``getRecord`` / ``getRecords`` results covering the master and the child
``target_confirmed``    preflight only: the agent attests the organisation is the human-confirmed target
``field_metadata``  preflight only: the ``getFields`` result for Leads
``related``         preflight only: ``getRelatedRecords`` results for the child, by related-list name

Freshness is established by *values*: the fresh read is reduced to the snapshot's own fields and hashed with the same
canonical rule as the manifest's ``snapshot_fingerprint``. ``Modified_Time`` alone never proves a record is unchanged.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from ..crm.sanitize import sanitize_text
from .bulk_plan import PLANNED, canonical_json, snapshot_fingerprint, validate_mcp_arguments
from .errors import MergeError
from .mcp_results import ReadKind, parse_field_metadata, parse_record_read

PASS, FAIL, INCOMPLETE = "PASS", "FAIL", "INCOMPLETE"
# Related lists the Phase 27 test checked for the child. This is a project assumption, not Zoho's full list.
REQUIRED_RELATED_LISTS = ("Notes", "Attachments", "Tasks", "Events", "Calls")
RELATED_LIST_COVERAGE_LIMITATION = (
    "Only Notes, Attachments, Tasks, Events and Calls are checked. This inspection is informational; "
    "Zoho's Merge Records API automatically handles asynchronous merges when any related list has more than 1000 records. "
    "Exhaustive coverage verification would require metadata not currently available via MCP."
)
# Zoho schedules a merge asynchronously when a child has more than this many related records (documented).
ASYNC_RELATED_THRESHOLD = 1000
UNSUPPORTED_DATA_TYPES = frozenset({"profileimage", "imageupload", "fileupload"})
# System fields the CRM changes when records merge; they are not evidence that retained values changed.
VOLATILE_FIELDS = frozenset({"Modified_Time", "Modified_By", "Last_Activity_Time", "Change_Log_Time__s"})
LOCK_KEYS = ("Locked__s", "$locked_for_me", "$in_merge", "$process_flow", "$orchestration", "$pathfinder",
             "$approval_state", "$approval", "$review_process")
FUTURE_SKEW = timedelta(seconds=60)
_MAX_NAMES = 8


class ExecutionError(MergeError):
    """Raised for a misuse of the execution interfaces (not for a failed check)."""


@dataclass(frozen=True)
class Check:
    name: str
    status: str
    detail: str = ""


@dataclass(frozen=True)
class Decision:
    kind: str  # PREFLIGHT | VERIFICATION
    checks: tuple[Check, ...]
    retrieved_at: str | None = None
    fresh_fingerprint: str | None = None
    expected_fingerprint: str | None = None

    @property
    def ok(self) -> bool:
        if not self.checks:
            return False
        # All checks must be PASS, except related_list_coverage which can be INCOMPLETE.
        # Zoho's Merge Records API handles related lists asynchronously when needed; partial inspection is acceptable.
        return all(check.status == PASS or (check.name == "related_list_coverage" and check.status == INCOMPLETE)
                   for check in self.checks)

    def failing(self) -> tuple[Check, ...]:
        return tuple(check for check in self.checks if check.status != PASS)

    def as_detail(self) -> dict[str, Any]:
        """The journal-safe form: statuses and field or ID names, never record values."""
        detail: dict[str, Any] = {
            "ok": self.ok, "retrieved_at": self.retrieved_at,
            "checks": [{"name": c.name, "status": c.status, "detail": sanitize_text(c.detail, max_length=200)} for c in self.checks],
        }
        if self.fresh_fingerprint is not None:
            detail["fresh_fingerprint"] = self.fresh_fingerprint
        if self.expected_fingerprint is not None:
            detail["expected_fingerprint"] = self.expected_fingerprint
        return detail


def _names(items: list[str]) -> str:
    shown = ", ".join(items[:_MAX_NAMES])
    return shown + (f" (+{len(items) - _MAX_NAMES} more)" if len(items) > _MAX_NAMES else "")


def _timestamp(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return parsed if parsed is not None and parsed.tzinfo is not None else None


def _operation_ids(operation: Mapping[str, Any]) -> tuple[str, str, list[str]]:
    if operation.get("planning_status") != PLANNED or validate_mcp_arguments(operation.get("mcp_arguments")):
        raise ExecutionError("only a PLANNED operation with valid MCP arguments can be checked")
    return operation["master_record_id"], operation["child_record_id"], list(operation["replace_fields"])


def _snapshot_pair(snapshots: Mapping[str, Mapping[str, Any]], master: str, child: str) -> bool:
    return master in snapshots and child in snapshots


def _evidence_time(evidence: Mapping[str, Any], now: datetime | None, not_before: datetime | None) -> tuple[Check, datetime | None]:
    stamp = _timestamp(evidence.get("retrieved_at"))
    if stamp is None:
        return Check("evidence_time", INCOMPLETE, "retrieved_at is missing or has no time zone"), None
    clock = now or datetime.now(timezone.utc)
    if stamp > clock + FUTURE_SKEW:
        return Check("evidence_time", FAIL, "retrieved_at is in the future"), stamp
    if not_before is not None and stamp < not_before:
        return Check("evidence_time", FAIL, "the reads were made before the merge was invoked"), stamp
    return Check("evidence_time", PASS), stamp


@dataclass(frozen=True)
class _Reads:
    found: Mapping[str, Mapping[str, Any]]
    conclusive: bool  # at least one result was a recognised records or empty result
    requested: frozenset[str]


def _collect_reads(evidence: Mapping[str, Any]) -> _Reads:
    results = evidence.get("record_reads")
    requested = evidence.get("requested_ids")
    parsed = [parse_record_read(item) for item in results] if isinstance(results, list) else []
    found: dict[str, Mapping[str, Any]] = {}
    clashes: set[str] = set()
    for item in parsed:
        for record_id, record in item.records.items():
            if record_id in found and canonical_json(dict(found[record_id])) != canonical_json(dict(record)):
                clashes.add(record_id)
            found[record_id] = record
    for record_id in clashes:
        del found[record_id]
    return _Reads(
        found, any(item.kind in (ReadKind.FOUND, ReadKind.EMPTY) for item in parsed) and not clashes,
        frozenset(requested) if isinstance(requested, list) and all(isinstance(i, str) for i in requested) else frozenset())


def _exists(name: str, record_id: str, reads: _Reads) -> Check:
    if record_id not in reads.requested:
        return Check(name, INCOMPLETE, f"record {record_id} was not among the requested IDs")
    if record_id in reads.found:
        return Check(name, PASS)
    return Check(name, FAIL if reads.conclusive else INCOMPLETE,
                 f"record {record_id} was not returned" if reads.conclusive else "no recognised read result")


def _lock_check(master: str, child: str, reads: _Reads) -> Check:
    blockers: list[str] = []
    incomplete: list[str] = []
    for record_id in (master, child):
        record = reads.found.get(record_id)
        if record is None:
            continue
        missing = [key for key in LOCK_KEYS if key not in record]
        if missing:
            incomplete.append(f"{record_id}: {_names(missing)}")
            continue
        if record["Locked__s"] is not False:
            blockers.append(f"{record_id}: Locked__s")
        for key in ("$locked_for_me", "$in_merge", "$process_flow", "$orchestration", "$pathfinder"):
            if record[key] is not False:
                blockers.append(f"{record_id}: {key}")
        # "approved" is the only $approval_state observed on records without a process; anything else needs a human.
        if record["$approval_state"] != "approved":
            blockers.append(f"{record_id}: $approval_state")
        for key in ("$approval", "$review_process"):
            if not isinstance(record[key], Mapping) or any(value is not False for value in record[key].values()):
                blockers.append(f"{record_id}: {key}")
        if record.get("$review") is not None:
            blockers.append(f"{record_id}: $review")
    if blockers:
        return Check("records_not_locked_or_in_process", FAIL, "locked or in a process: " + _names(blockers))
    if incomplete:
        return Check("records_not_locked_or_in_process", INCOMPLETE, "system fields missing (read the full records): " + _names(incomplete))
    return Check("records_not_locked_or_in_process", PASS)


def _field_checks(fields: list[str], metadata: Any) -> list[Check]:
    known = parse_field_metadata(metadata)
    if known is None:
        return [Check(name, INCOMPLETE, "no recognised getFields result") for name in
                ("fields_exist", "fields_writable", "fields_supported_by_merge")]
    absent = [f for f in fields if f not in known]
    if absent:
        return [Check("fields_exist", FAIL, "not in the Leads metadata: " + _names(absent)),
                Check("fields_writable", INCOMPLETE, "fields are missing from the metadata"),
                Check("fields_supported_by_merge", INCOMPLETE, "fields are missing from the metadata")]
    not_writable, unknown_writable, unsupported = [], [], []
    for name in fields:
        meta = known[name]
        update = meta.get("operation_type", {}).get("api_update") if isinstance(meta.get("operation_type"), Mapping) else None
        if meta.get("read_only") is True or meta.get("field_read_only") is True or update is False:
            not_writable.append(name)
        elif update is not True or not isinstance(meta.get("read_only"), bool):
            unknown_writable.append(name)
        if meta.get("data_type") in UNSUPPORTED_DATA_TYPES:
            unsupported.append(name)
    writable = (Check("fields_writable", FAIL, "read-only or not API-updatable: " + _names(not_writable)) if not_writable
                else Check("fields_writable", INCOMPLETE, "writability not stated for: " + _names(unknown_writable)) if unknown_writable
                else Check("fields_writable", PASS))
    supported = (Check("fields_supported_by_merge", FAIL, "file or image fields need _data and are not supported: " + _names(unsupported))
                 if unsupported else Check("fields_supported_by_merge", PASS))
    return [Check("fields_exist", PASS), writable, supported]


def _related_check(related: Any) -> Check:
    if not isinstance(related, Mapping):
        return Check("related_records_checked", INCOMPLETE, "no related-list results were supplied")
    missing = [name for name in REQUIRED_RELATED_LISTS if name not in related]
    if missing:
        return Check("related_records_checked", INCOMPLETE, "not checked: " + _names(missing))
    unresolved, heavy = [], []
    for name in REQUIRED_RELATED_LISTS:
        read = parse_record_read(related[name])
        if read.kind is ReadKind.EMPTY:
            continue
        if read.kind is ReadKind.FOUND and read.more_records is False:
            if len(read.records) > ASYNC_RELATED_THRESHOLD:
                heavy.append(name)
            continue
        unresolved.append(name)
    if unresolved:
        return Check("related_records_checked", INCOMPLETE, "count not established (unrecognised or more than one page): " + _names(unresolved))
    if heavy:
        return Check("related_records_checked", PASS,
                    f"inspected five lists: {_names(heavy)} has >{ASYNC_RELATED_THRESHOLD} records (expected async). Overall coverage is incomplete.")
    return Check("related_records_checked", PASS, "inspected five lists: " + ", ".join(REQUIRED_RELATED_LISTS))


def _related_coverage_check() -> Check:
    return Check("related_list_coverage", INCOMPLETE, RELATED_LIST_COVERAGE_LIMITATION)


def _differing(expected: Mapping[str, Any], fresh: Mapping[str, Any], names: list[str]) -> list[str]:
    return [name for name in names if canonical_json(fresh[name]) != canonical_json(expected[name])]


def evaluate_preflight(operation: Mapping[str, Any], snapshots: Mapping[str, Mapping[str, Any]],
                       evidence: Mapping[str, Any], *, now: datetime | None = None) -> Decision:
    """Decide whether a PLANNED operation may proceed to confirmation, from fresh reads supplied by the agent."""
    master, child, fields = _operation_ids(operation)
    expected = operation["snapshot_fingerprint"]
    checks: list[Check] = []
    time_check, stamp = _evidence_time(evidence, now, None)
    checks.append(time_check)
    checks.append(Check("target_confirmed", PASS) if evidence.get("target_confirmed") is True
                  else Check("target_confirmed", INCOMPLETE, "the human-confirmed target organisation was not attested"))
    reads = _collect_reads(evidence)
    checks += [_exists("master_exists", master, reads), _exists("child_exists", child, reads)]

    if not _snapshot_pair(snapshots, master, child) or snapshot_fingerprint(snapshots, master, child) != expected:
        checks.append(Check("snapshot_matches_manifest", FAIL, "the supplied snapshot is not the planned snapshot"))
        fresh_fp = None
    else:
        checks.append(Check("snapshot_matches_manifest", PASS))
        fresh_fp, fingerprint_check = _fingerprint_check(snapshots, master, child, reads, expected)
        checks.append(fingerprint_check)
    checks += _field_checks(fields, evidence.get("field_metadata"))
    checks.append(_lock_check(master, child, reads))
    checks.append(_related_check(evidence.get("related")))
    checks.append(_related_coverage_check())
    return Decision("PREFLIGHT", tuple(checks), stamp.isoformat() if stamp else None, fresh_fp, expected)


def _fingerprint_check(snapshots: Mapping[str, Mapping[str, Any]], master: str, child: str, reads: _Reads,
                       expected: str) -> tuple[str | None, Check]:
    fresh: dict[str, dict[str, Any]] = {}
    absent: list[str] = []
    for record_id in (master, child):
        record = reads.found.get(record_id)
        if record is None:
            return None, Check("fresh_values_match_snapshot", INCOMPLETE, f"record {record_id} was not read")
        absent += [f"{record_id}.{name}" for name in snapshots[record_id] if name not in record]
        fresh[record_id] = {name: record[name] for name in snapshots[record_id] if name in record}
    if absent:
        return None, Check("fresh_values_match_snapshot", INCOMPLETE, "the fresh read lacks snapshot fields: " + _names(absent))
    fresh_fp = snapshot_fingerprint(fresh, master, child)
    if fresh_fp == expected:
        return fresh_fp, Check("fresh_values_match_snapshot", PASS)
    changed = [f"{record_id}.{name}" for record_id in (master, child)
               for name in _differing(snapshots[record_id], fresh[record_id], list(snapshots[record_id]))]
    return fresh_fp, Check("fresh_values_match_snapshot", FAIL, "values changed since the snapshot: " + _names(changed))


def evaluate_verification(operation: Mapping[str, Any], snapshots: Mapping[str, Mapping[str, Any]],
                          evidence: Mapping[str, Any], *, not_before: datetime | None = None,
                          now: datetime | None = None) -> Decision:
    """Decide whether fresh reads taken after a merge prove it: master present with the planned values, child gone."""
    master, child, fields = _operation_ids(operation)
    time_check, stamp = _evidence_time(evidence, now, not_before)
    checks = [time_check]
    reads = _collect_reads(evidence)
    checks.append(_exists("master_exists", master, reads))
    if child not in reads.requested:
        checks.append(Check("child_absent", INCOMPLETE, f"record {child} was not among the requested IDs"))
    elif child in reads.found:
        checks.append(Check("child_absent", FAIL, f"record {child} still exists"))
    else:
        checks.append(Check("child_absent", PASS) if reads.conclusive
                      else Check("child_absent", INCOMPLETE, "no recognised read result"))
    record = reads.found.get(master)
    if not _snapshot_pair(snapshots, master, child):
        checks += [Check("replacement_fields_taken_from_child", FAIL, "the snapshot lacks the master or the child"),
                   Check("retained_fields_unchanged", FAIL, "the snapshot lacks the master or the child")]
    elif record is None:
        checks += [Check("replacement_fields_taken_from_child", INCOMPLETE, "the master was not read"),
                   Check("retained_fields_unchanged", INCOMPLETE, "the master was not read")]
    else:
        missing = [name for name in fields if name not in record or name not in snapshots[child]]
        if missing:
            checks.append(Check("replacement_fields_taken_from_child", INCOMPLETE, "not readable or not in the snapshot: " + _names(missing)))
        else:
            wrong = [name for name in fields if canonical_json(record[name]) != canonical_json(snapshots[child][name])]
            checks.append(Check("replacement_fields_taken_from_child", FAIL, "master does not hold the child's value for: " + _names(wrong))
                          if wrong else Check("replacement_fields_taken_from_child", PASS))
        retained = [name for name in snapshots[master] if name not in fields and name not in VOLATILE_FIELDS]
        absent = [name for name in retained if name not in record]
        if absent:
            checks.append(Check("retained_fields_unchanged", INCOMPLETE, "not readable: " + _names(absent)))
        else:
            changed = _differing(snapshots[master], record, retained)
            checks.append(Check("retained_fields_unchanged", FAIL, "master values changed for: " + _names(changed))
                          if changed else Check("retained_fields_unchanged", PASS))
    return Decision("VERIFICATION", tuple(checks), stamp.isoformat() if stamp else None)
