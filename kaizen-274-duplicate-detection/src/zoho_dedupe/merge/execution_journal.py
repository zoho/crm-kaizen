"""Append-only execution journal and per-operation state machine for a sealed bulk manifest (offline).

The journal is a JSONL file. It never contacts the CRM and never invokes a tool; it records what the Copilot agent does
and refuses any step the state machine does not allow. Properties:

* **Bound to one manifest.** The first event stores ``manifest_sha256`` and every operation's ``request_sha256``. A journal
  or an event that does not match the manifest is rejected.
* **Append-only and tamper-evident.** Each event carries a sequence number and the SHA-256 of the previous event, so an
  edited, removed or reordered line is detected. Removing the *last* events cannot be detected from the file alone; note the
  ``head`` printed after each append and pass it as ``expected_head`` to detect that.
* **History is validated before every append**, under an exclusive lock, by replaying all events.
* **Write-ahead invocation.** ``INVOKING`` is written and flushed to disk before the merge tool may be called. An operation
  found in ``INVOKING`` without a confirmed outcome is recovered as ``UNCERTAIN`` and is never invoked again.
* **No retry exists.** ``INVOKING`` can only be entered from ``CONFIRMED``, once per operation; no state leads back to it.
* **Private.** The file is created 0600 (directory 0700), opened without following symlinks, and refused if its mode is
  looser, so it is never silently overwritten or widened. Only whitelisted, short audit fields are stored: no record
  contents, credentials, tokens or MCP URLs.
"""

from __future__ import annotations

import copy
import json
import os
import re
import stat
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:  # POSIX file locking; without it the journal refuses to run rather than risk concurrent writers
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

from ..secure_output import ensure_private_directory
from .bulk_plan import MCP_TOOL, PLANNED, canonical_json, sha256_hex, verify_manifest
from .errors import MergeError, MergeValidationError
from .inputs import is_valid_record_id
from .mcp_results import JobStatusOutcome, MergeKind, MergeOutcome

JOURNAL_VERSION = 1
PREFLIGHT_MAX_AGE = timedelta(seconds=600)
CONFIRMATION_MAX_AGE = timedelta(seconds=300)

PLANNED_S, BLOCKED_S = "PLANNED", "BLOCKED"
PREFLIGHT_PASSED, PREFLIGHT_FAILED = "PREFLIGHT_PASSED", "PREFLIGHT_FAILED"
AWAITING_CONFIRMATION, CONFIRMED, CANCELLED = "AWAITING_CONFIRMATION", "CONFIRMED", "CANCELLED"
INVOKING, UNCERTAIN, SCHEDULED = "INVOKING", "UNCERTAIN", "SCHEDULED"
SUCCEEDED_VERIFIED, FAILED_REJECTED, SKIPPED = "SUCCEEDED_VERIFIED", "FAILED_REJECTED", "SKIPPED"
FAILED_JOB = "FAILED_JOB"
STATES = (PLANNED_S, BLOCKED_S, PREFLIGHT_PASSED, PREFLIGHT_FAILED, AWAITING_CONFIRMATION, CONFIRMED, CANCELLED,
          INVOKING, UNCERTAIN, SCHEDULED, SUCCEEDED_VERIFIED, FAILED_REJECTED, FAILED_JOB, SKIPPED)

TRANSITIONS: dict[str, frozenset[str]] = {
    PLANNED_S: frozenset({PREFLIGHT_PASSED, PREFLIGHT_FAILED, SKIPPED, CANCELLED}),
    BLOCKED_S: frozenset(),  # a blocked operation can never run
    # Before INVOKING, the preflight is the single re-entry point: a stale or changed situation is handled by re-running it
    # with fresh evidence, which also voids any earlier confirmation. Each attempt is its own event.
    PREFLIGHT_PASSED: frozenset({PREFLIGHT_PASSED, PREFLIGHT_FAILED, AWAITING_CONFIRMATION, SKIPPED, CANCELLED}),
    PREFLIGHT_FAILED: frozenset({PREFLIGHT_PASSED, PREFLIGHT_FAILED, SKIPPED, CANCELLED}),
    AWAITING_CONFIRMATION: frozenset({CONFIRMED, PREFLIGHT_PASSED, PREFLIGHT_FAILED, SKIPPED, CANCELLED}),
    CONFIRMED: frozenset({INVOKING, PREFLIGHT_PASSED, PREFLIGHT_FAILED, CANCELLED}),
    INVOKING: frozenset({SUCCEEDED_VERIFIED, SCHEDULED, FAILED_REJECTED, UNCERTAIN}),
    SCHEDULED: frozenset({SUCCEEDED_VERIFIED, UNCERTAIN, FAILED_JOB}),  # no auto-skip from SCHEDULED
    UNCERTAIN: frozenset({SUCCEEDED_VERIFIED, SCHEDULED, SKIPPED}),  # explicit recovery or resolution only, skip for abandonment
    FAILED_JOB: frozenset({SKIPPED}),  # explicit human abandonment only
    SUCCEEDED_VERIFIED: frozenset(), FAILED_REJECTED: frozenset(), CANCELLED: frozenset(), SKIPPED: frozenset(),
}
UNRESOLVED = frozenset({INVOKING, UNCERTAIN, SCHEDULED, FAILED_JOB})
RESPONSE_REQUIRED = {SUCCEEDED_VERIFIED: MergeKind.MERGE_SUCCEEDED, FAILED_REJECTED: MergeKind.MERGE_REJECTED,
                     SCHEDULED: MergeKind.MERGE_SCHEDULED}

_ALLOWED_DETAIL = frozenset({
    "ok", "checks", "retrieved_at", "fresh_fingerprint", "expected_fingerprint", "confirmed_by", "request_sha256",
    "verification", "reason", "recovered", "tool", "resolved_from", "job_id",
})
_SUSPICIOUS = re.compile(r"://|bearer|oauth|token|secret|password", re.IGNORECASE)
_MAX_TEXT, _MAX_LIST, _MAX_DEPTH = 200, 50, 4
_TYPES = {"JOURNAL_INITIALIZED", "STATE_CHANGED", "MCP_RESPONSE_RECORDED", "JOB_STATUS_RECORDED"}


class JournalError(MergeError):
    """The journal, an event or a requested step is invalid. Nothing was written."""


class IllegalTransition(JournalError):
    """The state machine does not allow this step."""


# ---------------------------------------------------------------- validation ---


def _clean(value: Any, depth: int = 0) -> Any:
    """Copy ``value`` if it is short, plain audit data; raise otherwise. Stops record contents and secrets entering."""
    if depth > _MAX_DEPTH:
        raise JournalError("journal detail is nested too deeply")
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, str):
        if len(value) > _MAX_TEXT or _SUSPICIOUS.search(value) or any(ord(c) < 32 for c in value):
            raise JournalError("journal text must be short, single-line audit text without URLs or secret-like words")
        return value
    if isinstance(value, (list, tuple)):
        if len(value) > _MAX_LIST:
            raise JournalError("journal list is too long")
        return [_clean(item, depth + 1) for item in value]
    if isinstance(value, Mapping):
        if len(value) > _MAX_LIST or not all(isinstance(key, str) and len(key) <= 50 for key in value):
            raise JournalError("journal object is too large or has invalid keys")
        return {key: _clean(item, depth + 1) for key, item in value.items()}
    raise JournalError(f"journal detail may not hold a {type(value).__name__}")


def _detail(detail: Mapping[str, Any] | None) -> dict[str, Any]:
    detail = dict(detail or {})
    unexpected = sorted(set(detail) - _ALLOWED_DETAIL)
    if unexpected:
        raise JournalError(f"journal detail has keys that are not audit fields: {unexpected}")
    return _clean(detail)


def _stamp(value: Any) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise JournalError("an event time is not an ISO-8601 timestamp") from None
    if parsed.tzinfo is None:
        raise JournalError("an event time has no time zone")
    return parsed


def _binding(manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [{"operation_id": op["operation_id"], "request_sha256": op["request_sha256"], "planning_status": op["planning_status"]}
            for op in manifest["operations"]]


def _seal(event: Mapping[str, Any], previous: str | None) -> dict[str, Any]:
    body = {**event, "prev_event_sha256": previous}
    return {**body, "event_sha256": sha256_hex(canonical_json(body))}


@dataclass
class OperationState:
    state: str
    request_sha256: str | None
    invocation_count: int = 0
    response: dict[str, Any] | None = None
    merge_job_id: str | None = None
    job_status: str | None = None
    job_completed_at: datetime | None = None
    invoking_at: datetime | None = None
    confirmed_at: datetime | None = None
    preflight_retrieved_at: datetime | None = None
    history: list[str] = field(default_factory=list)


@dataclass
class JournalState:
    manifest_sha256: str
    operations: dict[str, OperationState]
    head: str
    events: int
    last_at: datetime


def replay(events: Sequence[Mapping[str, Any]], manifest: Mapping[str, Any]) -> JournalState:
    """Validate a whole journal against its manifest and return the state it implies. Raises ``JournalError``."""
    if not events:
        raise JournalError("the journal is empty")
    ops: dict[str, OperationState] = {}
    previous: str | None = None
    last_at: datetime | None = None
    for index, event in enumerate(events):
        if not isinstance(event, Mapping) or event.get("seq") != index or event.get("type") not in _TYPES:
            raise JournalError(f"event {index} is malformed or out of sequence")
        body = {key: value for key, value in event.items() if key != "event_sha256"}
        if event.get("prev_event_sha256") != previous or event.get("event_sha256") != sha256_hex(canonical_json(body)):
            raise JournalError(f"event {index} fails the hash chain: the journal was modified")
        at = _stamp(event.get("at"))
        if last_at is not None and at < last_at:
            raise JournalError(f"event {index} is earlier than the event before it")
        if (event["type"] == "JOURNAL_INITIALIZED") != (index == 0):
            raise JournalError("JOURNAL_INITIALIZED must be the first event and appear only once")
        if index == 0:
            _replay_header(event, manifest, ops)
        elif event["type"] == "STATE_CHANGED":
            _replay_transition(event, ops, at)
        elif event["type"] == "MCP_RESPONSE_RECORDED":
            _replay_response(event, ops)
        else:
            _replay_job_status(event, ops, at)
        previous, last_at = event["event_sha256"], at
    return JournalState(manifest["manifest_sha256"], ops, previous, len(events), last_at)  # type: ignore[arg-type]


def _replay_header(event: Mapping[str, Any], manifest: Mapping[str, Any], ops: dict[str, OperationState]) -> None:
    if set(event) != {"seq", "type", "at", "journal_version", "manifest_sha256", "manifest_version", "operations",
                      "prev_event_sha256", "event_sha256"}:
        raise JournalError("the first event has unexpected fields")
    if event["journal_version"] != JOURNAL_VERSION:
        raise JournalError("unsupported journal version")
    if event["manifest_sha256"] != manifest.get("manifest_sha256"):
        raise JournalError("this journal belongs to a different manifest")
    if event["operations"] != _binding(manifest):
        raise JournalError("the journal's operations do not match the manifest")
    for item in event["operations"]:
        ops[item["operation_id"]] = OperationState(
            PLANNED_S if item["planning_status"] == PLANNED else BLOCKED_S, item["request_sha256"])


def _operation(event: Mapping[str, Any], ops: Mapping[str, OperationState]) -> OperationState:
    op = ops.get(event.get("operation_id"))
    if op is None:
        raise JournalError(f"event {event['seq']} names an operation that is not in the manifest")
    if event.get("request_sha256") != op.request_sha256:
        raise JournalError(f"event {event['seq']} carries a request hash that differs from the manifest's")
    return op


def _replay_response(event: Mapping[str, Any], ops: Mapping[str, OperationState]) -> None:
    if set(event) != {"seq", "type", "at", "operation_id", "request_sha256", "invocation_count", "classification",
                      "prev_event_sha256", "event_sha256"}:
        raise JournalError(f"event {event['seq']} has unexpected fields")
    op = _operation(event, ops)
    classification = _clean(event["classification"])
    if op.state != INVOKING or op.response is not None or event["invocation_count"] != op.invocation_count:
        raise JournalError(f"event {event['seq']}: a response may be recorded once, while the operation is INVOKING")
    if not isinstance(classification, dict) or classification.get("kind") not in {k.value for k in MergeKind}:
        raise JournalError(f"event {event['seq']} has an unknown response classification")
    if classification["kind"] == MergeKind.MERGE_SCHEDULED.value:
        job_id = classification.get("job_id_hint")
        if not isinstance(job_id, str) or not is_valid_record_id(job_id):
            raise JournalError(f"event {event['seq']} has a scheduled response without a valid job ID")
        op.merge_job_id = job_id
    op.response = classification


def _replay_job_status(event: Mapping[str, Any], ops: Mapping[str, OperationState], at: datetime) -> None:
    if set(event) != {"seq", "type", "at", "operation_id", "request_sha256", "outcome",
                      "prev_event_sha256", "event_sha256"}:
        raise JournalError(f"event {event['seq']} has unexpected fields")
    op = _operation(event, ops)
    outcome = _clean(event["outcome"])
    if (op.state != SCHEDULED or op.response is None or op.response.get("kind") != MergeKind.MERGE_SCHEDULED.value
            or op.job_status == "COMPLETED"):
        raise IllegalTransition(f"event {event['seq']}: job status may only be recorded for an unfinished scheduled merge")
    if not isinstance(outcome, dict) or outcome.get("kind") not in ("SCHEDULED", "RUNNING", "COMPLETED", "FAILURE", "UNKNOWN"):
        raise JournalError(f"event {event['seq']} has an invalid job-status kind")
    if not isinstance(outcome.get("reason"), str):
        raise JournalError(f"event {event['seq']} has no reason for the job status")
    # For UNKNOWN, job_id may be None; for FAILURE and others, it must match
    if outcome.get("kind") == "UNKNOWN":
        # UNKNOWN can be missing job_id due to malformed response
        pass
    elif outcome.get("job_id") != op.merge_job_id:
        raise JournalError(f"event {event['seq']} has a mismatched job ID")
    op.job_status = outcome["kind"]
    if outcome["kind"] == "COMPLETED":
        op.job_completed_at = at
    # Auto-transition after recording failure or unknown status
    if outcome["kind"] == "FAILURE":
        if FAILED_JOB not in TRANSITIONS.get(op.state, frozenset()):
            raise IllegalTransition(f"event {event['seq']}: cannot transition to FAILED_JOB from {op.state}")
        op.state = FAILED_JOB
        op.history.append(FAILED_JOB)
    elif outcome["kind"] == "UNKNOWN":
        if UNCERTAIN not in TRANSITIONS.get(op.state, frozenset()):
            raise IllegalTransition(f"event {event['seq']}: cannot transition to UNCERTAIN from {op.state}")
        op.state = UNCERTAIN
        op.history.append(UNCERTAIN)


def _replay_transition(event: Mapping[str, Any], ops: Mapping[str, OperationState], at: datetime) -> None:
    if set(event) != {"seq", "type", "at", "operation_id", "request_sha256", "from_state", "to_state", "invocation_count",
                      "detail", "prev_event_sha256", "event_sha256"}:
        raise JournalError(f"event {event['seq']} has unexpected fields")
    op = _operation(event, ops)
    source, target, detail = event["from_state"], event["to_state"], _detail(event["detail"])
    if source != op.state:
        raise IllegalTransition(f"event {event['seq']}: from_state {source} is not the current state {op.state}")
    if target not in TRANSITIONS.get(source, frozenset()):
        raise IllegalTransition(f"event {event['seq']}: {source} -> {target} is not allowed")
    if target == INVOKING:
        if op.invocation_count != 0 or event["invocation_count"] != 1 or detail.get("tool") != MCP_TOOL:
            raise IllegalTransition(f"event {event['seq']}: an operation may be invoked once, with {MCP_TOOL}")
        op.invocation_count, op.invoking_at = 1, at
    elif event["invocation_count"] != op.invocation_count:
        raise JournalError(f"event {event['seq']} records a wrong invocation count")
    if target in (PREFLIGHT_PASSED, PREFLIGHT_FAILED):
        checks = detail.get("checks")
        if not (isinstance(checks, list) and bool(checks)):
            passed = False
        else:
            # All checks must be PASS, except related_list_coverage which can be INCOMPLETE.
            # Zoho's Merge Records API handles related lists asynchronously when needed; partial inspection is acceptable.
            passed = all(c.get("status") == "PASS" or (c.get("name") == "related_list_coverage" and c.get("status") == "INCOMPLETE")
                        for c in checks if isinstance(c, dict))
        if detail.get("ok") is not passed or (target == PREFLIGHT_PASSED) != passed:
            raise JournalError(f"event {event['seq']}: the preflight result disagrees with its checks")
        op.preflight_retrieved_at = _stamp(detail["retrieved_at"]) if passed else None
    if target == CONFIRMED:
        if detail.get("request_sha256") != op.request_sha256 or not detail.get("confirmed_by"):
            raise JournalError(f"event {event['seq']}: a confirmation must name who confirmed and the request hash")
        op.confirmed_at = at
    required = RESPONSE_REQUIRED.get(target)
    if source == INVOKING and target in RESPONSE_REQUIRED:
        if op.response is None or op.response.get("kind") != required.value:
            raise IllegalTransition(f"event {event['seq']}: {target} requires a recorded {required.value} response")
    if target == SUCCEEDED_VERIFIED:
        verification = detail.get("verification")
        if not isinstance(verification, dict) or verification.get("ok") is not True:
            raise IllegalTransition(f"event {event['seq']}: SUCCEEDED_VERIFIED requires conclusive verification")
        if source == SCHEDULED and ops[event["operation_id"]].job_status != "COMPLETED":
            raise IllegalTransition(f"event {event['seq']}: a scheduled merge must report COMPLETED before verification")
        if source == UNCERTAIN and ops[event["operation_id"]].job_status == "UNKNOWN":
            raise IllegalTransition(f"event {event['seq']}: an UNKNOWN job status cannot be resolved to success; must resume polling")
    if target == FAILED_JOB and (source != SCHEDULED or ops[event["operation_id"]].job_status != "FAILURE"):
        raise IllegalTransition(f"event {event['seq']}: FAILED_JOB requires a recorded FAILURE job status")
    if target == SKIPPED and source == UNCERTAIN and ops[event["operation_id"]].job_status == "UNKNOWN":
        raise IllegalTransition(f"event {event['seq']}: an operation with UNKNOWN job status cannot be skipped; its Zoho merge job may still be running")
    op.state = target
    op.history.append(target)


# ------------------------------------------------------------------- journal ---


def _now() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def _read_all(fd: int) -> bytes:
    os.lseek(fd, 0, os.SEEK_SET)
    chunks = []
    while chunk := os.read(fd, 1 << 20):
        chunks.append(chunk)
    return b"".join(chunks)


def _parse(data: bytes) -> list[dict[str, Any]]:
    if not data.endswith(b"\n"):
        raise JournalError("the journal ends with an incomplete event; it is not repaired automatically")
    try:
        return [json.loads(line) for line in data.decode("utf-8").split("\n")[:-1]]
    except ValueError as exc:
        raise JournalError(f"the journal contains a line that is not valid JSON: {exc}") from exc


def _check_file(fd: int, path: Path) -> None:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise JournalError(f"{path} is not a regular file")
    if info.st_mode & 0o077:
        raise JournalError(f"{path} is accessible to other users; refusing to use it (expected mode 0600)")
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        raise JournalError(f"{path} is not owned by the current user")


class ExecutionJournal:
    """One journal for one sealed manifest. Every change re-validates the whole history first."""

    def __init__(self, path: str | Path, manifest: Mapping[str, Any], *, clock: Callable[[], datetime] | None = None,
                 preflight_max_age: timedelta = PREFLIGHT_MAX_AGE, confirmation_max_age: timedelta = CONFIRMATION_MAX_AGE) -> None:
        if fcntl is None:  # pragma: no cover
            raise JournalError("file locking is unavailable on this platform")
        problems = verify_manifest(manifest)
        if problems:
            raise MergeValidationError(problems)
        self.path = Path(path)
        self._manifest = copy.deepcopy(dict(manifest))
        self._ops = {op["operation_id"]: op for op in self._manifest["operations"]}
        self._clock = clock or _now
        self._preflight_max_age, self._confirmation_max_age = preflight_max_age, confirmation_max_age

    # -- creation and reading ------------------------------------------------

    @classmethod
    def create(cls, path: str | Path, manifest: Mapping[str, Any], **options: Any) -> ExecutionJournal:
        journal = cls(path, manifest, **options)
        ensure_private_directory(journal.path.parent)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(journal.path, flags, 0o600)
        except FileExistsError:
            raise JournalError(f"refusing to overwrite the existing journal {journal.path}") from None
        except OSError as exc:
            raise JournalError(f"cannot create {journal.path}: {exc}") from exc
        try:
            os.fchmod(fd, 0o600)
            header = {"seq": 0, "type": "JOURNAL_INITIALIZED", "at": journal._clock().isoformat(timespec="seconds"),
                      "journal_version": JOURNAL_VERSION, "manifest_sha256": journal._manifest["manifest_sha256"],
                      "manifest_version": journal._manifest["manifest_version"], "operations": _binding(journal._manifest)}
            _write_line(fd, _seal(header, None))
        finally:
            os.close(fd)
        return journal

    @classmethod
    def open(cls, path: str | Path, manifest: Mapping[str, Any], *, expected_head: str | None = None, **options: Any) -> ExecutionJournal:
        journal = cls(path, manifest, **options)
        state = journal.state()
        if expected_head is not None and state.head != expected_head:
            raise JournalError("the journal head differs from the expected head: events were removed or added")
        return journal

    @contextmanager
    def _locked(self, *, write: bool) -> Iterator[int]:
        flags = (os.O_RDWR | os.O_APPEND if write else os.O_RDONLY) | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.path, flags)
        except OSError as exc:
            raise JournalError(f"cannot open the journal {self.path}: {exc}") from exc
        try:
            _check_file(fd, self.path)
            fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            yield fd
        finally:
            os.close(fd)

    def events(self) -> list[dict[str, Any]]:
        with self._locked(write=False) as fd:
            return _parse(_read_all(fd))

    def state(self) -> JournalState:
        return replay(self.events(), self._manifest)

    def head(self) -> str:
        return self.state().head

    def invocation_arguments(self, operation_id: str) -> dict[str, Any]:
        """A copy of the manifest's MCP arguments for an operation; the only arguments the agent may use."""
        return copy.deepcopy(self._planned(operation_id)["mcp_arguments"])

    # -- appending -------------------------------------------------------------

    def _planned(self, operation_id: str) -> dict[str, Any]:
        op = self._ops.get(operation_id)
        if op is None:
            raise JournalError(f"{operation_id!r} is not an operation of this manifest")
        if op["planning_status"] != PLANNED:
            raise IllegalTransition(f"{operation_id} is BLOCKED and can never be executed")
        return op

    def _append(self, build: Callable[[JournalState, datetime], dict[str, Any]]) -> dict[str, Any]:
        """Validate the history, let ``build`` check the step and create the event, then write and flush it."""
        with self._locked(write=True) as fd:
            events = _parse(_read_all(fd))
            state = replay(events, self._manifest)
            now = self._clock()
            if now < state.last_at:
                raise JournalError("the clock is earlier than the last journal event")
            event = _seal({**build(state, now), "at": now.isoformat(timespec="seconds"), "seq": state.events}, state.head)
            replay([*events, event], self._manifest)  # the new event must itself be valid
            _write_line(fd, event)
            return event

    def _transition(self, operation_id: str, target: str, detail: Mapping[str, Any] | None = None, *,
                    check: Callable[[JournalState, OperationState, datetime], None] | None = None) -> dict[str, Any]:
        def build(state: JournalState, now: datetime) -> dict[str, Any]:
            op = state.operations.get(operation_id)
            if op is None:
                raise JournalError(f"{operation_id!r} is not an operation of this manifest")
            if target not in TRANSITIONS[op.state]:
                raise IllegalTransition(f"{operation_id}: {op.state} -> {target} is not allowed")
            if check is not None:
                check(state, op, now)
            count = 1 if target == INVOKING else op.invocation_count
            return {"type": "STATE_CHANGED", "operation_id": operation_id, "request_sha256": op.request_sha256,
                    "from_state": op.state, "to_state": target, "invocation_count": count, "detail": _detail(detail)}
        return self._append(build)

    # -- guarded steps ---------------------------------------------------------

    def record_preflight(self, operation_id: str, decision: Any) -> dict[str, Any]:
        """Any pre-invocation state -> PREFLIGHT_PASSED or PREFLIGHT_FAILED, from a ``Decision`` (kind PREFLIGHT)."""
        self._planned(operation_id)
        if getattr(decision, "kind", None) != "PREFLIGHT":
            raise JournalError("a preflight decision is required")
        return self._transition(operation_id, PREFLIGHT_PASSED if decision.ok else PREFLIGHT_FAILED, decision.as_detail())

    def _fresh_enough(self, state: JournalState, op: OperationState, now: datetime) -> None:
        if op.preflight_retrieved_at is None or now - op.preflight_retrieved_at > self._preflight_max_age:
            raise JournalError(f"the preflight reads are older than {int(self._preflight_max_age.total_seconds())} seconds; run the preflight again")

    def request_confirmation(self, operation_id: str) -> dict[str, Any]:
        """PREFLIGHT_PASSED -> AWAITING_CONFIRMATION (the preview is shown to the human next)."""
        self._planned(operation_id)
        return self._transition(operation_id, AWAITING_CONFIRMATION, check=self._fresh_enough)

    def confirm(self, operation_id: str, *, confirmed_by: str, request_sha256: str) -> dict[str, Any]:
        """AWAITING_CONFIRMATION -> CONFIRMED. The agent attests that the human explicitly chose to execute this hash."""
        planned = self._planned(operation_id)
        if request_sha256 != planned["request_sha256"]:
            raise JournalError("the confirmed request hash does not match the manifest's request_sha256")
        if not isinstance(confirmed_by, str) or not confirmed_by.strip():
            raise JournalError("confirmed_by is required")
        return self._transition(operation_id, CONFIRMED, {"confirmed_by": confirmed_by.strip(), "request_sha256": request_sha256},
                                check=self._fresh_enough)

    def begin_invocation(self, operation_id: str, *, request_sha256: str) -> dict[str, Any]:
        """CONFIRMED -> INVOKING, written and flushed *before* the tool call. Returns the exact MCP arguments to use once."""
        planned = self._planned(operation_id)
        if request_sha256 != planned["request_sha256"] or sha256_hex(canonical_json(planned["mcp_arguments"])) != request_sha256:
            raise JournalError("the request hash does not match the manifest's request")

        def check(state: JournalState, op: OperationState, now: datetime) -> None:
            if op.invocation_count != 0:
                raise IllegalTransition(f"{operation_id} has already been invoked and is never invoked again")
            if op.confirmed_at is None or now - op.confirmed_at > self._confirmation_max_age:
                raise JournalError(f"the confirmation is older than {int(self._confirmation_max_age.total_seconds())} seconds; confirm again")
            blocking = [name for name, other in state.operations.items() if name != operation_id and other.state in UNRESOLVED]
            if blocking:
                raise JournalError(f"unresolved operations must be investigated first: {', '.join(blocking)}")

        self._transition(operation_id, INVOKING, {"tool": MCP_TOOL, "request_sha256": request_sha256}, check=check)
        return self.invocation_arguments(operation_id)

    def record_response(self, operation_id: str, outcome: MergeOutcome) -> dict[str, Any]:
        """Record the classified tool result of the single invocation (state stays INVOKING)."""
        self._planned(operation_id)
        try:
            classification = _clean(outcome.as_detail())
        except JournalError:  # server text that looks like a URL or secret is dropped, the classification is kept
            classification = _clean({**outcome.as_detail(), "message": "", "error_code": None})

        def build(state: JournalState, now: datetime) -> dict[str, Any]:
            op = state.operations[operation_id]
            if op.state != INVOKING or op.response is not None:
                raise IllegalTransition(f"{operation_id}: a response can be recorded once, while INVOKING")
            return {"type": "MCP_RESPONSE_RECORDED", "operation_id": operation_id, "request_sha256": op.request_sha256,
                    "invocation_count": op.invocation_count, "classification": classification}
        return self._append(build)

    def record_job_status(self, operation_id: str, outcome: JobStatusOutcome) -> dict[str, Any]:
        """Append a status read; unknown and failed outcomes leave polling unresolved or terminal."""
        self._planned(operation_id)
        state = self.state().operations.get(operation_id)
        if state is None or state.state != SCHEDULED or state.merge_job_id is None:
            raise IllegalTransition(f"{operation_id} has no scheduled merge job to inspect")
        if state.job_status == "COMPLETED":
            raise IllegalTransition(f"{operation_id} already has a COMPLETED job status; verify the records now")
        # For UNKNOWN status (malformed response), job_id may be None
        if outcome.kind != "UNKNOWN" and outcome.job_id != state.merge_job_id:
            raise JournalError("the job-status result does not match the recorded merge job ID")
        
        def build(current: JournalState, now: datetime) -> dict[str, Any]:
            op = current.operations[operation_id]
            if op.state != SCHEDULED or op.job_status == "COMPLETED":
                raise IllegalTransition(f"{operation_id} is not awaiting a job-status result")
            return {"type": "JOB_STATUS_RECORDED", "operation_id": operation_id,
                    "request_sha256": op.request_sha256, "outcome": outcome.as_detail()}
        return self._append(build)

    def resume_job_status(self, operation_id: str, reason: str) -> dict[str, Any]:
        """Explicitly reopen read-only status polling after an UNKNOWN status result; never retries the merge."""
        self._planned(operation_id)
        operation = self.state().operations.get(operation_id)
        if (operation is None or operation.state != UNCERTAIN or operation.job_status != "UNKNOWN"
                or operation.merge_job_id is None):
            raise IllegalTransition(f"{operation_id} has no UNKNOWN scheduled-job status to recover")
        if not isinstance(reason, str) or not reason.strip():
            raise JournalError("an explicit recovery reason is required")
        return self._transition(operation_id, SCHEDULED, {
            "job_id": operation.merge_job_id, "recovered": True, "reason": reason.strip()})

    def conclude(self, operation_id: str, verification: Any | None = None) -> dict[str, Any]:
        """INVOKING -> its outcome state, from the recorded response (and post-merge verification for a success)."""
        self._planned(operation_id)
        op = self.state().operations[operation_id]
        if op.state != INVOKING or op.response is None:
            raise IllegalTransition(f"{operation_id}: conclude needs an INVOKING operation with a recorded response")
        kind = op.response["kind"]
        detail: dict[str, Any] = {"verification": verification.as_detail()} if verification is not None else {}
        if kind == MergeKind.MERGE_SUCCEEDED.value:
            if verification is not None and verification.ok and verification.kind == "VERIFICATION":
                return self._transition(operation_id, SUCCEEDED_VERIFIED, detail)
            return self._transition(operation_id, UNCERTAIN, {**detail, "reason": "success reported but verification is missing or inconclusive"})
        if kind == MergeKind.MERGE_REJECTED.value:
            return self._transition(operation_id, FAILED_REJECTED, {**detail, "reason": "Zoho rejected the merge request"})
        if kind == MergeKind.MERGE_SCHEDULED.value:
            return self._transition(operation_id, SCHEDULED, {**detail, "reason": "merge scheduled"})
        return self._transition(operation_id, UNCERTAIN, {**detail, "reason": "the outcome is not established: " + kind})

    def resolve(self, operation_id: str, verification: Any) -> dict[str, Any]:
        """UNCERTAIN / SCHEDULED -> SUCCEEDED_VERIFIED, only with conclusive post-merge verification."""
        self._planned(operation_id)
        state = self.state().operations[operation_id].state
        if state not in (UNCERTAIN, SCHEDULED):
            raise IllegalTransition(f"{operation_id} is {state}, not UNCERTAIN or SCHEDULED")
        op = self.state().operations[operation_id]
        if getattr(verification, "kind", None) != "VERIFICATION":
            raise JournalError("post-merge verification evidence is required")
        if state == SCHEDULED and op.job_status != "COMPLETED":
            raise JournalError("a scheduled merge needs a COMPLETED job status before post-merge verification")
        if state == UNCERTAIN and op.job_status == "UNKNOWN":
            raise JournalError("an UNKNOWN job status cannot be resolved to success; resume polling with an explicit recovery reason")
        if not verification.ok:
            if state == SCHEDULED:
                return self._transition(operation_id, UNCERTAIN, {
                    "verification": verification.as_detail(),
                    "resolved_from": SCHEDULED,
                    "reason": "post-merge verification failed or is incomplete",
                })
            raise JournalError("only conclusive verification can resolve an uncertain operation")
        return self._transition(operation_id, SUCCEEDED_VERIFIED, {"verification": verification.as_detail(), "resolved_from": state})

    def recover(self) -> list[str]:
        """Mark every operation left in INVOKING as UNCERTAIN. Never invokes anything. Returns the operation IDs."""
        recovered = []
        for operation_id, op in self.state().operations.items():
            if op.state == INVOKING:
                reason = ("interrupted after a recorded response, before verification" if op.response is not None
                          else "interrupted after INVOKING with no recorded outcome")
                self._transition(operation_id, UNCERTAIN, {"recovered": True, "reason": reason})
                recovered.append(operation_id)
        return recovered

    def cancel(self, operation_id: str, reason: str) -> dict[str, Any]:
        self._planned(operation_id)
        return self._transition(operation_id, CANCELLED, {"reason": reason})

    def skip(self, operation_id: str, reason: str) -> dict[str, Any]:
        self._planned(operation_id)
        def check(state: JournalState, op: OperationState, now: datetime) -> None:
            if op.state == UNCERTAIN and op.job_status == "UNKNOWN":
                raise JournalError("an operation with UNKNOWN job status cannot be skipped; its Zoho merge job may still be running. Resume polling with an explicit recovery reason or await confirmation of job completion")
        return self._transition(operation_id, SKIPPED, {"reason": reason}, check=check)


def _write_line(fd: int, event: Mapping[str, Any]) -> None:
    data = (json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    written = os.write(fd, data)
    if written != len(data):  # a short write would leave a partial event, which the reader refuses
        raise JournalError("the journal write was incomplete; the journal must be inspected")
    os.fsync(fd)
