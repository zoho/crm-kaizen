"""Append-only record of human review decisions, and export to the existing consolidated-labels format.

* Every saved action (``DUPLICATE``, ``NOT_DUPLICATE`` or ``DEFER``) is one JSON line in
  ``review_events.jsonl``. Lines are never rewritten: changing a decision appends a new event that
  ``supersedes`` the previous one for that pair. Each line carries the SHA-256 of the line before it, so an
  edited or removed middle line is detected when the file is read.
* The file is bound to one report set through its fingerprint, so a decision file cannot be applied to a
  different run.
* ``DEFER`` is recorded as history only. It never produces a label, and it withdraws an earlier label for the
  same pair from future exports (the earlier event stays in the journal).
* Exports are new files (``consolidated_labels_<UTC timestamp>.csv``), never overwrites, and are re-read with
  the existing ``load_labels`` before they are accepted.

Only the decision metadata is stored here: pair and record IDs, the engine's classification and score,
the reviewer text and timestamps. No CRM record values are copied.
"""

from __future__ import annotations

import csv
import fcntl
import hashlib
import json
import os
import stat
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..merge.errors import MergeInputError
from ..merge.inputs import LABEL_COLUMNS, load_labels
from ..secure_output import csv_safe_mapping, ensure_private_directory, open_private_text
from .run import DEFERRED, REVIEWED_DECISIONS, UNREVIEWED, ReviewRun

JOURNAL_NAME = "review_events.jsonl"
ACTIONS = ("DUPLICATE", "NOT_DUPLICATE", "DEFER")
LABEL_SOURCE = "local_review_ui"
EXPORT_COLUMNS = (*LABEL_COLUMNS, "owner_override", "reviewer_id", "decided_at", "review_event_seq")
JOURNAL_VERSION = 1
GENESIS = "0" * 64
MAX_REVIEWER_LENGTH = 100
MAX_COMMENT_LENGTH = 2000
_EVENT_KEYS = frozenset({
    "seq", "prev_sha256", "event", "pair_id", "left_record_id", "right_record_id", "engine_classification",
    "engine_score", "decision", "reviewer_id", "comment", "decided_at", "supersedes"})


class ReviewStoreError(ValueError):
    """A decision cannot be recorded or exported, or the journal is invalid. The journal is never repaired."""


@dataclass(frozen=True)
class ReviewEvent:
    seq: int
    pair_id: str
    left_record_id: str
    right_record_id: str
    engine_classification: str
    engine_score: str
    decision: str
    reviewer_id: str
    comment: str
    decided_at: str
    supersedes: int | None

    @property
    def status(self) -> str:
        return DEFERRED if self.decision == "DEFER" else self.decision


def _line_hash(line: str) -> str:
    return hashlib.sha256(line.encode("utf-8")).hexdigest()


def _dump(obj: dict[str, Any]) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _clean_text(value: Any, name: str, limit: int, *, allow_empty: bool) -> str:
    if not isinstance(value, str):
        raise ReviewStoreError(f"{name} must be text")
    value = value.strip()
    if not value and not allow_empty:
        raise ReviewStoreError(f"{name} is required")
    if len(value) > limit:
        raise ReviewStoreError(f"{name} is longer than {limit} characters")
    if any(unicodedata.category(ch).startswith("C") and ch not in "\n\t" for ch in value):
        raise ReviewStoreError(f"{name} contains control characters")
    return value


def validate_reviewer_id(value: Any) -> str:
    reviewer = _clean_text(value, "reviewer identifier", MAX_REVIEWER_LENGTH, allow_empty=False)
    if "\n" in reviewer or "\t" in reviewer:
        raise ReviewStoreError("reviewer identifier must be a single line")
    return reviewer


def validate_comment(value: Any) -> str:
    return _clean_text(value, "comment", MAX_COMMENT_LENGTH, allow_empty=True)


def _timestamp(value: Any) -> str:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ReviewStoreError("decided_at is not an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise ReviewStoreError("decided_at must include a time zone")
    return value


class DecisionStore:
    """Reads and appends the review journal for one run, in a private run-specific output directory."""

    def __init__(self, run: ReviewRun, output_directory: str | Path) -> None:
        self.run = run
        self.output_directory = Path(output_directory)
        self._check_directory()
        ensure_private_directory(self.output_directory)
        self.journal_path = self.output_directory / JOURNAL_NAME
        if not self.journal_path.exists():
            self._create_journal()
        self._load()  # validates an existing journal immediately

    # -- setup --------------------------------------------------------------------------------------------
    def _check_directory(self) -> None:
        out = self.output_directory
        if out.is_symlink():
            raise ReviewStoreError("the review output directory must not be a symbolic link")
        if out.exists() and not out.is_dir():
            raise ReviewStoreError("the review output path exists and is not a directory")
        resolved, report = out.resolve(), self.run.directory.resolve()
        if resolved == report or report in resolved.parents:
            raise ReviewStoreError("the review output must be outside the report directory, which is never modified")

    def _create_journal(self) -> None:
        header = {"seq": 0, "prev_sha256": GENESIS, "event": "HEADER", "journal_version": JOURNAL_VERSION,
                  "run_fingerprint": self.run.fingerprint, "label_source": LABEL_SOURCE,
                  "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        try:
            with open_private_text(self.journal_path, exclusive=True, newline="\n") as file:
                file.write(_dump(header) + "\n")
                file.flush()
                os.fsync(file.fileno())
        except FileExistsError:
            pass

    # -- reading ------------------------------------------------------------------------------------------
    def _read_lines(self) -> list[str]:
        try:
            descriptor = os.open(self.journal_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError as exc:
            raise ReviewStoreError(f"cannot open the review journal: {exc.strerror or 'error'}") from exc
        with os.fdopen(descriptor, "r", encoding="utf-8", newline="") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ReviewStoreError("the review journal must be a private regular file owned by you")
            try:
                text = file.read()
            except UnicodeDecodeError as exc:
                raise ReviewStoreError("the review journal is not valid UTF-8") from exc
        if not text.endswith("\n"):
            raise ReviewStoreError("the review journal ends with an incomplete line; do not edit it, report it")
        return text.split("\n")[:-1]

    def _load(self) -> tuple[list[ReviewEvent], str, int]:
        lines = self._read_lines()
        if not lines:
            raise ReviewStoreError("the review journal is empty")
        events: list[ReviewEvent] = []
        latest: dict[str, ReviewEvent] = {}
        previous = GENESIS
        for index, line in enumerate(lines):
            try:
                obj = json.loads(line)
            except ValueError as exc:
                raise ReviewStoreError(f"journal line {index} is not valid JSON") from exc
            if not isinstance(obj, dict) or obj.get("seq") != index or obj.get("prev_sha256") != previous:
                raise ReviewStoreError(f"journal line {index} breaks the sequence or hash chain; it was edited or reordered")
            previous = _line_hash(line)
            if index == 0:
                if obj.get("event") != "HEADER" or obj.get("journal_version") != JOURNAL_VERSION:
                    raise ReviewStoreError("the review journal has no valid header")
                if obj.get("run_fingerprint") != self.run.fingerprint:
                    raise ReviewStoreError("this review journal belongs to a different report set")
                continue
            event = self._event(obj, latest, index)
            events.append(event)
            latest[event.pair_id] = event
        return events, previous, len(lines)

    def _event(self, obj: dict[str, Any], latest: dict[str, ReviewEvent], index: int) -> ReviewEvent:
        where = f"journal line {index}"
        if set(obj) != _EVENT_KEYS or obj["event"] != "DECISION":
            raise ReviewStoreError(f"{where} has an unexpected structure")
        try:
            candidate = self.run.candidate(obj["pair_id"])
        except (KeyError, TypeError) as exc:
            raise ReviewStoreError(f"{where} refers to a pair that is not in this report set") from exc
        if (obj["left_record_id"], obj["right_record_id"], obj["engine_classification"], obj["engine_score"]) != (
                candidate.left_record_id, candidate.right_record_id, candidate.classification, candidate.score_text):
            raise ReviewStoreError(f"{where} does not match the report's pair {candidate.pair_id}")
        if obj["decision"] not in ACTIONS:
            raise ReviewStoreError(f"{where} has an invalid decision")
        previous = latest.get(candidate.pair_id)
        if obj["supersedes"] != (previous.seq if previous else None):
            raise ReviewStoreError(f"{where} does not supersede the previous decision for its pair")
        validate_reviewer_id(obj["reviewer_id"])
        validate_comment(obj["comment"])
        return ReviewEvent(
            seq=obj["seq"], pair_id=obj["pair_id"], left_record_id=obj["left_record_id"],
            right_record_id=obj["right_record_id"], engine_classification=obj["engine_classification"],
            engine_score=obj["engine_score"], decision=obj["decision"], reviewer_id=obj["reviewer_id"],
            comment=obj["comment"], decided_at=_timestamp(obj["decided_at"]), supersedes=obj["supersedes"])

    # -- queries ------------------------------------------------------------------------------------------
    def events(self) -> list[ReviewEvent]:
        return self._load()[0]

    def history(self, pair_id: str) -> list[ReviewEvent]:
        return [event for event in self.events() if event.pair_id == pair_id]

    def current(self, pair_id: str) -> ReviewEvent | None:
        history = self.history(pair_id)
        return history[-1] if history else None

    def statuses(self) -> dict[str, str]:
        """``UNREVIEWED``, ``DUPLICATE``, ``NOT_DUPLICATE`` or ``DEFERRED`` for every candidate."""
        latest = {event.pair_id: event for event in self.events()}
        return {c.pair_id: latest[c.pair_id].status if c.pair_id in latest else UNREVIEWED for c in self.run.candidates}

    # -- writing ------------------------------------------------------------------------------------------
    def record(self, pair_id: str, decision: str, reviewer_id: str, comment: str = "", *,
               expected_seq: int | None, now: datetime | None = None) -> ReviewEvent:
        """Append one decision.

        ``expected_seq`` is the sequence number of the pair's current event as the reviewer saw it (``None``
        if the pair had no decision). If the journal has moved on, nothing is written, so a stale screen or a
        double click cannot silently supersede or duplicate a decision.
        """
        if decision not in ACTIONS:
            raise ReviewStoreError(f"decision must be one of {', '.join(ACTIONS)}")
        try:
            candidate = self.run.candidate(pair_id)
        except KeyError as exc:
            raise ReviewStoreError("that pair is not in this report set") from exc
        reviewer = validate_reviewer_id(reviewer_id)
        text = validate_comment(comment)
        moment = (now or datetime.now(timezone.utc))
        if moment.tzinfo is None:
            raise ReviewStoreError("the decision time must include a time zone")
        try:
            descriptor = os.open(self.journal_path, os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0))
        except OSError as exc:
            raise ReviewStoreError(f"cannot open the review journal: {exc.strerror or 'error'}") from exc
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            events, previous_hash, next_seq = self._load()
            current = next((e for e in reversed(events) if e.pair_id == pair_id), None)
            if (current.seq if current else None) != expected_seq:
                raise ReviewStoreError("this pair's decision changed since it was opened; reload it before saving")
            if current and (current.decision, current.reviewer_id, current.comment) == (decision, reviewer, text):
                raise ReviewStoreError("that is already the current decision; nothing to record")
            obj = {"seq": next_seq, "prev_sha256": previous_hash, "event": "DECISION", "pair_id": pair_id,
                   "left_record_id": candidate.left_record_id, "right_record_id": candidate.right_record_id,
                   "engine_classification": candidate.classification, "engine_score": candidate.score_text,
                   "decision": decision, "reviewer_id": reviewer, "comment": text,
                   "decided_at": moment.isoformat(timespec="seconds"), "supersedes": current.seq if current else None}
            os.write(descriptor, (_dump(obj) + "\n").encode("utf-8"))
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return self._event(obj, {pair_id: current} if current else {}, next_seq)

    # -- export -------------------------------------------------------------------------------------------
    def export_labels(self, now: datetime | None = None) -> Path:
        """Write a new labels CSV holding each pair's current DUPLICATE / NOT_DUPLICATE decision.

        Deferred pairs and pairs whose latest event is DEFER are not exported. The file is accepted only if the
        existing ``load_labels`` reads it back with the same decisions.
        """
        latest: dict[str, ReviewEvent] = {}
        for event in self.events():
            latest[event.pair_id] = event
        chosen = sorted((e for e in latest.values() if e.decision in REVIEWED_DECISIONS), key=lambda e: e.pair_id)
        if not chosen:
            raise ReviewStoreError("there are no DUPLICATE or NOT_DUPLICATE decisions to export "
                                   "(deferred pairs never create labels)")
        by_records: dict[tuple[str, str], dict[str, list[str]]] = {}
        for event in chosen:
            records = self.run.candidate(event.pair_id).record_pair
            by_records.setdefault(records, {}).setdefault(event.decision, []).append(event.pair_id)
        for decisions in by_records.values():
            if len(decisions) > 1:
                ids = sorted(pair for pairs in decisions.values() for pair in pairs)
                raise ReviewStoreError(
                    f"pairs {', '.join(ids)} compare the same two records but have conflicting decisions; "
                    "resolve them before exporting")

        stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
        path = self.output_directory / f"consolidated_labels_{stamp}.csv"
        counter = 1
        while path.exists() or path.is_symlink():
            counter += 1
            path = self.output_directory / f"consolidated_labels_{stamp}_{counter}.csv"
        with open_private_text(path, exclusive=True, newline="") as file:
            writer = csv.DictWriter(file, fieldnames=EXPORT_COLUMNS, extrasaction="raise")
            writer.writeheader()
            for event in chosen:
                writer.writerow(csv_safe_mapping({
                    "pair_id": event.pair_id, "left_record_id": event.left_record_id,
                    "right_record_id": event.right_record_id, "engine_classification": event.engine_classification,
                    "engine_score": event.engine_score, "human_decision": event.decision,
                    "label_source": LABEL_SOURCE, "reviewer_comments": event.comment, "owner_override": "false",
                    "reviewer_id": event.reviewer_id, "decided_at": event.decided_at,
                    "review_event_seq": str(event.seq)}))
        try:
            labels = load_labels(path)
            if {pair: label.human_decision for pair, label in labels.items()} != {e.pair_id: e.decision for e in chosen}:
                raise ReviewStoreError("the exported labels do not read back identically")
        except (MergeInputError, ReviewStoreError) as exc:
            path.unlink(missing_ok=True)
            raise ReviewStoreError(f"the exported labels were rejected by the existing label loader: {exc}") from exc
        return path
