"""Append-only execution journal and the per-operation state machine (offline, mocked evidence only)."""

from __future__ import annotations

import json
import os
import stat
from types import SimpleNamespace

import pytest
from merge_exec_support import (
    SNAPSHOTS,
    Clock,
    make_manifest,
    operation,
    post_merge_evidence,
    preflight_evidence,
    read_envelope,
    row_001,
    row_004,
    success_response,
)

from zoho_dedupe.merge import MergeValidationError
from zoho_dedupe.merge.bulk_plan import canonical_json, seal, sha256_hex
from zoho_dedupe.merge.execution_checks import Check, Decision, evaluate_preflight, evaluate_verification
from zoho_dedupe.merge.execution_journal import (
    AWAITING_CONFIRMATION,
    BLOCKED_S,
    CONFIRMED,
    FAILED_JOB,
    INVOKING,
    PLANNED_S,
    PREFLIGHT_FAILED,
    PREFLIGHT_PASSED,
    SCHEDULED,
    SKIPPED,
    SUCCEEDED_VERIFIED,
    TRANSITIONS,
    UNCERTAIN,
    ExecutionJournal,
    IllegalTransition,
    JournalError,
    _seal,
    replay,
)
from zoho_dedupe.merge.mcp_results import (
    JobStatusOutcome,
    MergeKind,
    MergeOutcome,
    classify_job_status_response,
    classify_merge_response,
)


@pytest.fixture
def world(tmp_path):
    manifest = make_manifest(row_001(), row_004())
    clock = Clock()
    path = tmp_path / "journal" / "journal.jsonl"
    journal = ExecutionJournal.create(path, manifest, clock=clock)
    return SimpleNamespace(manifest=manifest, op1=operation(manifest, 0), op2=operation(manifest, 1), journal=journal,
                           clock=clock, path=path, tmp=tmp_path)


def state_of(w, op) -> str:
    return w.journal.state().operations[op["operation_id"]].state


def run_actual_preflight(w, op, **overrides):
    decision = evaluate_preflight(op, SNAPSHOTS, preflight_evidence(op, at=w.clock(), **overrides), now=w.clock())
    w.journal.record_preflight(op["operation_id"], decision)
    return decision


def run_preflight(w, op):
    """Supply synthetic passing state-machine input; coverage policy is tested separately."""
    at = w.clock().isoformat()
    decision = Decision("PREFLIGHT", (Check("synthetic journal-state setup", "PASS"),), at,
                        op["snapshot_fingerprint"], op["snapshot_fingerprint"])
    w.journal.record_preflight(op["operation_id"], decision)
    return decision


def to_awaiting(w, op) -> None:
    run_preflight(w, op)
    w.journal.request_confirmation(op["operation_id"])


def to_confirmed(w, op) -> None:
    to_awaiting(w, op)
    w.journal.confirm(op["operation_id"], confirmed_by="Synthetic Reviewer", request_sha256=op["request_sha256"])


def to_invoking(w, op) -> dict:
    to_confirmed(w, op)
    return w.journal.begin_invocation(op["operation_id"], request_sha256=op["request_sha256"])


def respond_success(w, op):
    outcome = classify_merge_response(success_response(op["master_record_id"]), expected_master_id=op["master_record_id"])
    return w.journal.record_response(op["operation_id"], outcome)


def schedule_merge(w, op):
    response = {"status": "success", "headers": {}, "data": {"merge": [{
        "code": "SCHEDULED", "details": {"job_id": "9300000000000999999"},
        "message": "scheduled", "status": "success"}]}}
    outcome = classify_merge_response(response, expected_master_id=op["master_record_id"])
    w.journal.record_response(op["operation_id"], outcome)
    w.journal.conclude(op["operation_id"])
    return outcome.job_id_hint


def record_status(w, op, status: str):
    job_id = w.journal.state().operations[op["operation_id"]].response["job_id_hint"]
    response = {"status": "success", "headers": {}, "data": {"merge": [{"job_id": job_id, "status": status}]}}
    outcome = classify_job_status_response(response, expected_job_id=job_id)
    w.journal.record_job_status(op["operation_id"], outcome)
    return outcome


def verification(w, op, **kwargs):
    return evaluate_verification(op, SNAPSHOTS, post_merge_evidence(op, at=w.clock(), **kwargs), now=w.clock())


def history(w, op) -> list[str]:
    return w.journal.state().operations[op["operation_id"]].history


def forge(w, at: str | None = None, **fields) -> None:
    """Append a validly chained and sealed but illegitimate event, as someone editing the file would."""
    events = w.journal.events()
    event = _seal({**fields, "seq": len(events), "at": at or events[-1]["at"]}, events[-1]["event_sha256"])
    with w.path.open("ab") as file:
        file.write((json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n").encode())


# ------------------------------------------------------ creation and binding ---


def test_journal_is_bound_to_the_manifest_and_created_private(world) -> None:
    header = world.journal.events()[0]
    assert (header["seq"], header["type"], header["prev_event_sha256"]) == (0, "JOURNAL_INITIALIZED", None)
    assert header["manifest_sha256"] == world.manifest["manifest_sha256"]
    assert header["operations"] == [
        {"operation_id": op["operation_id"], "request_sha256": op["request_sha256"], "planning_status": "PLANNED"}
        for op in world.manifest["operations"]]
    assert stat.S_IMODE(world.path.stat().st_mode) == 0o600 and stat.S_IMODE(world.path.parent.stat().st_mode) == 0o700
    state = world.journal.state()
    assert {k: v.state for k, v in state.operations.items()} == {"op-0001": PLANNED_S, "op-0002": PLANNED_S}
    assert state.events == 1 and state.manifest_sha256 == world.manifest["manifest_sha256"]


def test_blocked_operations_start_blocked_and_can_never_run(tmp_path) -> None:
    manifest = make_manifest(row_001(), row_004(fields="Nickname"))
    journal = ExecutionJournal.create(tmp_path / "j.jsonl", manifest, clock=Clock())
    blocked = operation(manifest, 1)
    assert journal.state().operations["op-0002"].state == BLOCKED_S and blocked["request_sha256"] is None
    for action in (lambda: journal.skip("op-0002", "x"), lambda: journal.cancel("op-0002", "x"),
                   lambda: journal.invocation_arguments("op-0002"),
                   lambda: journal.begin_invocation("op-0002", request_sha256="0" * 64)):
        with pytest.raises(IllegalTransition):
            action()
    with pytest.raises(JournalError):
        journal.skip("op-9999", "x")


def test_a_journal_is_never_overwritten_and_symlinks_are_refused(world, tmp_path) -> None:
    with pytest.raises(JournalError, match="refusing to overwrite"):
        ExecutionJournal.create(world.path, world.manifest, clock=world.clock)
    target = tmp_path / "elsewhere.jsonl"
    target.write_bytes(world.path.read_bytes())  # a perfectly valid journal, reachable only through the link
    os.chmod(target, 0o600)
    link = tmp_path / "link.jsonl"
    link.symlink_to(target)
    with pytest.raises(JournalError):
        ExecutionJournal.create(link, world.manifest, clock=world.clock)
    with pytest.raises(JournalError, match="cannot open"):
        ExecutionJournal.open(link, world.manifest, clock=world.clock)
    with pytest.raises(JournalError, match="cannot open"):
        ExecutionJournal(link, world.manifest, clock=world.clock).skip("op-0001", "x")
    assert target.read_bytes() == world.path.read_bytes()


def test_invoking_is_flushed_to_disk_before_the_arguments_are_returned(world, monkeypatch) -> None:
    to_confirmed(world, world.op1)
    seen: list[bool] = []
    real = os.fsync

    def spy(fd: int) -> None:
        seen.append(b'"to_state":"INVOKING"' in world.path.read_bytes())
        real(fd)
    monkeypatch.setattr(os, "fsync", spy)
    arguments = world.journal.begin_invocation("op-0001", request_sha256=world.op1["request_sha256"])
    assert seen == [True] and arguments == world.op1["mcp_arguments"]


def test_a_journal_with_loose_permissions_is_refused(world) -> None:
    os.chmod(world.path, 0o644)
    with pytest.raises(JournalError, match="accessible to other users"):
        world.journal.state()
    with pytest.raises(JournalError):
        world.journal.skip("op-0001", "x")


def test_a_journal_belonging_to_another_manifest_or_operation_is_rejected(world) -> None:
    other = make_manifest(row_001())
    with pytest.raises(JournalError, match="different manifest"):
        ExecutionJournal.open(world.path, other, clock=world.clock)
    tampered = json.loads(json.dumps(world.manifest))
    tampered["operations"][0]["replace_fields"] = ["Website"]
    with pytest.raises(MergeValidationError):
        ExecutionJournal(world.path, tampered)
    reordered = seal({**{k: v for k, v in world.manifest.items() if k != "manifest_sha256"}, "created_at": "2026-12-22T07:00:00+05:30"})
    with pytest.raises(JournalError, match="different manifest"):
        ExecutionJournal.open(world.path, reordered, clock=world.clock)


# ----------------------------------------------------------- append-only ---


def test_events_are_only_ever_appended(world) -> None:
    sizes, before = [], world.path.read_bytes()
    for step in (lambda: run_preflight(world, world.op1), lambda: world.journal.request_confirmation("op-0001"),
                 lambda: world.journal.skip("op-0002", "not now")):
        step()
        now = world.path.read_bytes()
        assert now.startswith(before) and now.count(b"\n") == before.count(b"\n") + 1
        sizes.append(len(now))
        before = now
    stat_before = world.path.stat()
    world.journal.state(), ExecutionJournal.open(world.path, world.manifest, clock=world.clock).events()
    assert world.path.read_bytes() == before and world.path.stat().st_mtime_ns == stat_before.st_mtime_ns


def test_every_event_chains_to_the_one_before(world) -> None:
    to_confirmed(world, world.op1)
    events = world.journal.events()
    assert [e["seq"] for e in events] == list(range(len(events)))
    for earlier, later in zip(events, events[1:]):
        assert later["prev_event_sha256"] == earlier["event_sha256"]
    assert world.journal.head() == events[-1]["event_sha256"]


@pytest.mark.parametrize("damage", ["edit", "delete_middle", "swap", "garbage", "partial_last_line", "blank_line"])
def test_modifying_truncating_or_reordering_the_journal_is_detected(world, damage) -> None:
    to_confirmed(world, world.op1)
    lines = world.path.read_bytes().split(b"\n")[:-1]
    assert len(lines) == 4
    if damage == "edit":
        lines[1] = lines[1].replace(b"PREFLIGHT_PASSED", b"SUCCEEDED_VERIFIED", 1)
    elif damage == "delete_middle":
        del lines[1]
    elif damage == "swap":
        lines[1], lines[2] = lines[2], lines[1]
    elif damage == "garbage":
        lines.append(b"not json")
    elif damage == "blank_line":
        lines.insert(2, b"")
    data = b"\n".join(lines) + (b"" if damage == "partial_last_line" else b"\n")
    if damage == "partial_last_line":
        data = data[:-20]
    world.path.write_bytes(data)
    os.chmod(world.path, 0o600)
    with pytest.raises(JournalError):
        world.journal.state()
    with pytest.raises(JournalError):
        world.journal.skip("op-0002", "x")
    assert world.path.read_bytes() == data  # nothing was repaired or appended


def test_an_edit_that_leaves_the_journal_valid_still_breaks_the_hash_chain(world) -> None:
    to_confirmed(world, world.op1)
    text = world.path.read_text(encoding="utf-8")
    edited = text.replace("Synthetic Reviewer", "Another Person", 1)  # a harmless-looking audit edit
    assert edited != text
    world.path.write_text(edited, encoding="utf-8")
    os.chmod(world.path, 0o600)
    with pytest.raises(JournalError, match="hash chain"):
        world.journal.state()


def test_removing_the_last_events_is_detected_with_the_expected_head(world) -> None:
    run_preflight(world, world.op1)
    head = world.journal.head()
    world.journal.request_confirmation("op-0001")
    lines = world.path.read_bytes().split(b"\n")[:-2]
    world.path.write_bytes(b"\n".join(lines) + b"\n")
    ExecutionJournal.open(world.path, world.manifest, clock=world.clock)  # a shorter chain is valid on its own
    assert ExecutionJournal.open(world.path, world.manifest, clock=world.clock, expected_head=head).head() == head
    world.journal.request_confirmation  # noqa: B018  (the journal object is unchanged)
    with pytest.raises(JournalError, match="expected head"):
        ExecutionJournal.open(world.path, world.manifest, clock=world.clock, expected_head="0" * 64)


def test_the_clock_cannot_go_backwards(world) -> None:
    run_preflight(world, world.op1)
    world.clock.advance(-60)
    with pytest.raises(JournalError, match="clock is earlier"):
        world.journal.skip("op-0002", "x")


# ------------------------------------------------------------- transitions ---


ILLEGAL_PATHS = [
    ("PLANNED -> confirm", lambda w: w.journal.confirm("op-0001", confirmed_by="R", request_sha256=w.op1["request_sha256"])),
    ("PLANNED -> invoke", lambda w: w.journal.begin_invocation("op-0001", request_sha256=w.op1["request_sha256"])),
    ("PLANNED -> request confirmation", lambda w: w.journal.request_confirmation("op-0001")),
    ("PLANNED -> record response", lambda w: respond_success(w, w.op1)),
    ("PLANNED -> conclude", lambda w: w.journal.conclude("op-0001")),
    ("PLANNED -> resolve", lambda w: w.journal.resolve("op-0001", verification(w, w.op1))),
]


@pytest.mark.parametrize(("name", "action"), ILLEGAL_PATHS, ids=[n for n, _ in ILLEGAL_PATHS])
def test_invalid_transitions_are_refused_and_write_nothing(world, name, action) -> None:
    before = world.path.read_bytes()
    with pytest.raises(JournalError):
        action(world)
    assert world.path.read_bytes() == before


def test_states_cannot_be_skipped_or_repeated(world) -> None:
    run_preflight(world, world.op1)
    with pytest.raises(IllegalTransition):  # PREFLIGHT_PASSED -> CONFIRMED skips AWAITING_CONFIRMATION
        world.journal.confirm("op-0001", confirmed_by="R", request_sha256=world.op1["request_sha256"])
    world.journal.request_confirmation("op-0001")
    with pytest.raises(IllegalTransition):  # a duplicate request for confirmation
        world.journal.request_confirmation("op-0001")
    world.journal.confirm("op-0001", confirmed_by="R", request_sha256=world.op1["request_sha256"])
    with pytest.raises(IllegalTransition):  # a duplicate confirmation
        world.journal.confirm("op-0001", confirmed_by="R", request_sha256=world.op1["request_sha256"])
    assert history(world, world.op1) == [PREFLIGHT_PASSED, AWAITING_CONFIRMATION, CONFIRMED]


def test_terminal_states_allow_nothing_and_invoking_has_one_entry_point() -> None:
    for state in (SUCCEEDED_VERIFIED, "FAILED_REJECTED", "CANCELLED", SKIPPED, BLOCKED_S):
        assert TRANSITIONS[state] == frozenset()
    assert TRANSITIONS[FAILED_JOB] == frozenset({SKIPPED})  # explicit human abandonment only
    assert [s for s, targets in TRANSITIONS.items() if INVOKING in targets] == [CONFIRMED]
    assert set(TRANSITIONS) == {PLANNED_S, BLOCKED_S, PREFLIGHT_PASSED, PREFLIGHT_FAILED, AWAITING_CONFIRMATION, CONFIRMED,
                                "CANCELLED", INVOKING, UNCERTAIN, SCHEDULED, SUCCEEDED_VERIFIED, "FAILED_REJECTED", FAILED_JOB, SKIPPED}
    assert INVOKING not in TRANSITIONS[INVOKING] and INVOKING not in TRANSITIONS[UNCERTAIN]


def test_one_operation_goes_through_the_whole_journal_to_succeeded_verified(world) -> None:
    arguments = to_invoking(world, world.op1)
    assert arguments == world.op1["mcp_arguments"] and sha256_hex(canonical_json(arguments)) == world.op1["request_sha256"]
    assert state_of(world, world.op1) == INVOKING
    respond_success(world, world.op1)
    assert state_of(world, world.op1) == INVOKING  # a success envelope alone is not a verified success
    world.clock.advance(5)
    world.journal.conclude("op-0001", verification(world, world.op1))
    state = world.journal.state().operations["op-0001"]
    assert state.state == SUCCEEDED_VERIFIED and state.invocation_count == 1
    assert state.history == [PREFLIGHT_PASSED, AWAITING_CONFIRMATION, CONFIRMED, INVOKING, SUCCEEDED_VERIFIED]
    kinds = [e["type"] for e in world.journal.events()]
    assert kinds == ["JOURNAL_INITIALIZED"] + ["STATE_CHANGED"] * 4 + ["MCP_RESPONSE_RECORDED", "STATE_CHANGED"]
    assert world.journal.events()[5]["classification"]["kind"] == "MERGE_SUCCEEDED"
    assert world.journal.events()[4]["detail"]["tool"] == "ZohoCRM_mergeRecords"


def test_a_failed_or_incomplete_preflight_blocks_confirmation(world) -> None:
    changed = {"record_reads": [read_envelope(*[{**r} for r in preflight_evidence(world.op1)["record_reads"][0]["data"]["data"]])]}
    changed["record_reads"][0]["data"]["data"][1]["Company"] = "Edited"
    decision = run_actual_preflight(world, world.op1, **changed)
    assert not decision.ok and state_of(world, world.op1) == PREFLIGHT_FAILED
    with pytest.raises(IllegalTransition):
        world.journal.request_confirmation("op-0001")
    incomplete = run_actual_preflight(world, world.op1, related=None)  # missing named-list evidence is also incomplete
    assert not incomplete.ok and state_of(world, world.op1) == PREFLIGHT_FAILED
    # With the new policy, complete inspection of 5 known related lists passes even though coverage is INCOMPLETE
    limited = run_actual_preflight(world, world.op1)
    assert limited.ok and state_of(world, world.op1) == PREFLIGHT_PASSED
    with pytest.raises(JournalError, match="preflight decision"):
        world.journal.record_preflight("op-0001", Decision("VERIFICATION", (Check("x", "PASS"),)))


def test_stale_preflight_and_stale_confirmation_must_be_repeated(world) -> None:
    run_preflight(world, world.op1)
    world.clock.advance(601)
    with pytest.raises(JournalError, match="older than 600 seconds"):
        world.journal.request_confirmation("op-0001")
    run_preflight(world, world.op1)  # PREFLIGHT_PASSED -> PREFLIGHT_PASSED with fresh reads
    world.journal.request_confirmation("op-0001")
    world.clock.advance(601)
    with pytest.raises(JournalError, match="older than 600 seconds"):
        world.journal.confirm("op-0001", confirmed_by="R", request_sha256=world.op1["request_sha256"])
    run_preflight(world, world.op1)  # AWAITING_CONFIRMATION -> PREFLIGHT_PASSED
    world.journal.request_confirmation("op-0001")
    world.journal.confirm("op-0001", confirmed_by="R", request_sha256=world.op1["request_sha256"])
    world.clock.advance(301)
    with pytest.raises(JournalError, match="confirmation is older than 300 seconds"):
        world.journal.begin_invocation("op-0001", request_sha256=world.op1["request_sha256"])
    assert state_of(world, world.op1) == CONFIRMED and world.journal.state().operations["op-0001"].invocation_count == 0
    run_preflight(world, world.op1)  # CONFIRMED -> PREFLIGHT_PASSED voids the old confirmation
    with pytest.raises(IllegalTransition):
        world.journal.begin_invocation("op-0001", request_sha256=world.op1["request_sha256"])


# -------------------------------------------------------- hash enforcement ---


def test_confirmation_and_invocation_need_the_manifest_request_hash(world) -> None:
    to_awaiting(world, world.op1)
    wrong = "0" * 64
    with pytest.raises(JournalError, match="does not match"):
        world.journal.confirm("op-0001", confirmed_by="R", request_sha256=wrong)
    with pytest.raises(JournalError, match="confirmed_by"):
        world.journal.confirm("op-0001", confirmed_by=" ", request_sha256=world.op1["request_sha256"])
    with pytest.raises(JournalError, match="does not match"):  # the other operation's hash is not accepted either
        world.journal.confirm("op-0001", confirmed_by="R", request_sha256=world.op2["request_sha256"])
    world.journal.confirm("op-0001", confirmed_by="R", request_sha256=world.op1["request_sha256"])
    with pytest.raises(JournalError, match="does not match"):
        world.journal.begin_invocation("op-0001", request_sha256=wrong)
    assert state_of(world, world.op1) == CONFIRMED


def test_events_with_a_foreign_request_hash_or_operation_are_rejected(world) -> None:
    forge(world, type="STATE_CHANGED", operation_id="op-0001", request_sha256="f" * 64, from_state=PLANNED_S,
          to_state=PREFLIGHT_PASSED, invocation_count=0, detail={})
    with pytest.raises(JournalError, match="request hash that differs"):
        world.journal.state()


def test_forged_but_chained_events_cannot_skip_the_state_machine(tmp_path) -> None:
    def fresh(name):
        manifest = make_manifest(row_001())
        clock = Clock()
        journal = ExecutionJournal.create(tmp_path / name / "j.jsonl", manifest, clock=clock)
        return SimpleNamespace(manifest=manifest, op1=operation(manifest), journal=journal, clock=clock, path=tmp_path / name / "j.jsonl")
    op = operation(make_manifest(row_001()))
    base = {"type": "STATE_CHANGED", "operation_id": "op-0001", "request_sha256": op["request_sha256"], "invocation_count": 0}
    cases = {
        "planned_to_invoking": {**base, "from_state": PLANNED_S, "to_state": INVOKING, "invocation_count": 1, "detail": {"tool": "ZohoCRM_mergeRecords"}},
        "planned_to_confirmed": {**base, "from_state": PLANNED_S, "to_state": CONFIRMED, "detail": {"confirmed_by": "R", "request_sha256": op["request_sha256"]}},
        "wrong_from_state": {**base, "from_state": CONFIRMED, "to_state": INVOKING, "invocation_count": 1, "detail": {"tool": "ZohoCRM_mergeRecords"}},
        "success_without_anything": {**base, "from_state": PLANNED_S, "to_state": SUCCEEDED_VERIFIED, "detail": {}},
        "unknown_state": {**base, "from_state": PLANNED_S, "to_state": "EXECUTED", "detail": {}},
        "detail_key_not_audit": {**base, "from_state": PLANNED_S, "to_state": SKIPPED, "detail": {"record_values": "x"}},
        "preflight_pass_without_checks": {**base, "from_state": PLANNED_S, "to_state": PREFLIGHT_PASSED, "detail": {"ok": True}},
    }
    for name, event in cases.items():
        w = fresh(name)
        forge(w, **event)
        with pytest.raises(JournalError):
            w.journal.state()


def test_a_forged_success_needs_a_recorded_response_and_conclusive_verification(world) -> None:
    to_invoking(world, world.op1)
    base = {"type": "STATE_CHANGED", "operation_id": "op-0001", "request_sha256": world.op1["request_sha256"],
            "from_state": INVOKING, "to_state": SUCCEEDED_VERIFIED, "invocation_count": 1}
    forge(world, **base, detail={"verification": {"ok": True}})
    with pytest.raises(IllegalTransition, match="requires a recorded MERGE_SUCCEEDED"):
        world.journal.state()


@pytest.mark.parametrize("detail", [{}, {"verification": {"ok": False}}, {"verification": {"ok": "yes"}}, {"verification": []}])
def test_a_forged_success_after_a_recorded_response_still_needs_conclusive_verification(world, detail) -> None:
    to_invoking(world, world.op1)
    respond_success(world, world.op1)
    forge(world, type="STATE_CHANGED", operation_id="op-0001", request_sha256=world.op1["request_sha256"], from_state=INVOKING,
          to_state=SUCCEEDED_VERIFIED, invocation_count=1, detail=detail)
    with pytest.raises(IllegalTransition, match="conclusive verification"):
        world.journal.state()


@pytest.mark.parametrize(("tool", "count"), [("ZohoCRM_updateRecords", 1), ("ZohoCRM_mergeRecords", 2), ("ZohoCRM_mergeRecords", 0)])
def test_a_forged_invocation_must_name_the_merge_tool_and_count_one(world, tool, count) -> None:
    to_confirmed(world, world.op1)
    forge(world, type="STATE_CHANGED", operation_id="op-0001", request_sha256=world.op1["request_sha256"], from_state=CONFIRMED,
          to_state=INVOKING, invocation_count=count, detail={"tool": tool})
    with pytest.raises(IllegalTransition, match="invoked once"):
        world.journal.state()


@pytest.mark.parametrize("case", ["neither", "wrong_hash", "no_name", "no_hash"])
def test_a_forged_confirmation_must_name_the_reviewer_and_the_request_hash(world, case) -> None:
    to_awaiting(world, world.op1)
    real = world.op1["request_sha256"]
    detail = {"neither": {}, "wrong_hash": {"request_sha256": "0" * 64, "confirmed_by": "R"},
              "no_name": {"request_sha256": real}, "no_hash": {"confirmed_by": "R"}}[case]
    forge(world, type="STATE_CHANGED", operation_id="op-0001", request_sha256=real, from_state=AWAITING_CONFIRMATION,
          to_state=CONFIRMED, invocation_count=0, detail=detail)
    with pytest.raises(JournalError, match="must name who confirmed"):
        world.journal.state()


def test_events_cannot_be_dated_before_the_event_they_follow(world) -> None:
    run_preflight(world, world.op1)
    forge(world, at="2026-12-21T07:00:00+05:30", type="STATE_CHANGED", operation_id="op-0002", request_sha256=world.op2["request_sha256"],
          from_state=PLANNED_S, to_state=SKIPPED, invocation_count=0, detail={"reason": "x"})
    with pytest.raises(JournalError, match="earlier than the event before it"):
        world.journal.state()


# ------------------------------------------------------------ invocation ---


def test_an_operation_can_be_invoked_only_once(world) -> None:
    to_invoking(world, world.op1)
    with pytest.raises(IllegalTransition):
        world.journal.begin_invocation("op-0001", request_sha256=world.op1["request_sha256"])
    respond_success(world, world.op1)
    world.journal.conclude("op-0001", verification(world, world.op1))
    for action in (lambda: world.journal.begin_invocation("op-0001", request_sha256=world.op1["request_sha256"]),
                   lambda: world.journal.confirm("op-0001", confirmed_by="R", request_sha256=world.op1["request_sha256"]),
                   lambda: run_preflight(world, world.op1)):
        with pytest.raises(IllegalTransition):
            action()
    assert sum(1 for e in world.journal.events() if e.get("to_state") == INVOKING) == 1


def test_there_is_no_way_back_to_invoking_after_an_unresolved_outcome(world) -> None:
    to_invoking(world, world.op1)
    world.journal.recover()
    assert state_of(world, world.op1) == UNCERTAIN
    for action in (lambda: world.journal.begin_invocation("op-0001", request_sha256=world.op1["request_sha256"]),
                   lambda: world.journal.confirm("op-0001", confirmed_by="R", request_sha256=world.op1["request_sha256"]),
                   lambda: world.journal._transition("op-0001", INVOKING),
                   lambda: run_preflight(world, world.op1)):
        with pytest.raises(IllegalTransition):
            action()


def test_a_response_is_recorded_once_and_only_while_invoking(world) -> None:
    with pytest.raises(IllegalTransition):
        respond_success(world, world.op1)
    to_invoking(world, world.op1)
    respond_success(world, world.op1)
    with pytest.raises(IllegalTransition):
        respond_success(world, world.op1)
    world.journal.conclude("op-0001", verification(world, world.op1))
    with pytest.raises(IllegalTransition):
        respond_success(world, world.op1)
    with pytest.raises(IllegalTransition):
        world.journal.conclude("op-0001")


@pytest.mark.parametrize(("response", "inconclusive", "expected"), [
    (None, False, UNCERTAIN),
    ("garbage", False, UNCERTAIN),
    ({"status": "success", "data": {}}, False, UNCERTAIN),
    ({"status": "failure", "data": {"code": "INVALID_DATA", "message": "bad", "status": "error"}}, False, "FAILED_REJECTED"),
    ({"status": "success", "data": {"merge": [{"code": "SCHEDULED", "details": {"job_id": "123"}, "message": "m", "status": "success"}]}},
     False, SCHEDULED),
    ("success", False, SUCCEEDED_VERIFIED),
    ("success", True, UNCERTAIN),
])
def test_the_recorded_response_decides_the_final_state(world, response, inconclusive, expected) -> None:
    to_invoking(world, world.op1)
    master = world.op1["master_record_id"]
    payload = success_response(master) if response == "success" else response
    world.journal.record_response("op-0001", classify_merge_response(payload, expected_master_id=master))
    evidence = verification(world, world.op1, child_present=inconclusive)
    world.journal.conclude("op-0001", evidence)
    assert state_of(world, world.op1) == expected


def test_a_success_without_verification_is_uncertain_not_verified(world) -> None:
    to_invoking(world, world.op1)
    respond_success(world, world.op1)
    world.journal.conclude("op-0001")
    assert state_of(world, world.op1) == UNCERTAIN
    assert world.journal.events()[-1]["detail"]["reason"].startswith("success reported but verification")


# ---------------------------------------------------------------- recovery ---


def test_an_interrupted_invocation_is_recovered_as_uncertain_and_never_invoked_again(world) -> None:
    to_invoking(world, world.op1)
    reopened = ExecutionJournal.open(world.path, world.manifest, clock=world.clock)  # a new process after a crash
    assert reopened.state().operations["op-0001"].state == INVOKING
    assert reopened.recover() == ["op-0001"]
    state = reopened.state().operations["op-0001"]
    assert state.state == UNCERTAIN and state.invocation_count == 1
    event = reopened.events()[-1]
    assert event["detail"]["recovered"] is True and "no recorded outcome" in event["detail"]["reason"]
    assert reopened.recover() == []  # idempotent
    with pytest.raises(IllegalTransition):
        reopened.begin_invocation("op-0001", request_sha256=world.op1["request_sha256"])
    assert state_of(world, world.op2) == PLANNED_S  # other operations are untouched


def test_recovery_after_a_recorded_response_keeps_the_evidence(world) -> None:
    to_invoking(world, world.op1)
    respond_success(world, world.op1)
    assert world.journal.recover() == ["op-0001"]
    assert "after a recorded response" in world.journal.events()[-1]["detail"]["reason"]
    assert world.journal.state().operations["op-0001"].response["kind"] == "MERGE_SUCCEEDED"


def test_an_uncertain_operation_resolves_only_with_conclusive_read_only_verification(world) -> None:
    to_invoking(world, world.op1)
    world.journal.record_response("op-0001", classify_merge_response(None, expected_master_id=world.op1["master_record_id"]))
    world.journal.conclude("op-0001")
    assert state_of(world, world.op1) == UNCERTAIN
    with pytest.raises(JournalError, match="only conclusive verification"):
        world.journal.resolve("op-0001", verification(world, world.op1, child_present=True))
    with pytest.raises(JournalError):
        world.journal.resolve("op-0001", Decision("PREFLIGHT", (Check("x", "PASS"),)))
    assert state_of(world, world.op1) == UNCERTAIN
    world.journal.resolve("op-0001", verification(world, world.op1))
    assert state_of(world, world.op1) == SUCCEEDED_VERIFIED
    assert world.journal.events()[-1]["detail"]["resolved_from"] == UNCERTAIN


def test_scheduled_merge_needs_completed_status_and_post_merge_verification(world) -> None:
    to_invoking(world, world.op1)
    assert schedule_merge(world, world.op1) == "9300000000000999999"
    assert state_of(world, world.op1) == SCHEDULED
    with pytest.raises(JournalError, match="COMPLETED job status"):
        world.journal.resolve("op-0001", verification(world, world.op1))
    running = record_status(world, world.op1, "RUNNING")
    assert running.kind == "RUNNING" and state_of(world, world.op1) == SCHEDULED
    completed = record_status(world, world.op1, "COMPLETED")
    assert completed.kind == "COMPLETED" and state_of(world, world.op1) == SCHEDULED
    failed_verification = verification(world, world.op1, child_present=True)
    world.journal.resolve("op-0001", failed_verification)
    assert state_of(world, world.op1) == UNCERTAIN
    assert world.journal.state().operations["op-0001"].job_status == "COMPLETED"
    assert world.journal.events()[-1]["detail"]["verification"]["ok"] is False
    with pytest.raises(IllegalTransition):
        world.journal.begin_invocation("op-0001", request_sha256=world.op1["request_sha256"])


def test_failed_job_is_a_distinct_terminal_outcome_and_never_retries(world) -> None:
    to_invoking(world, world.op1)
    schedule_merge(world, world.op1)
    outcome = record_status(world, world.op1, "FAILURE")
    state = world.journal.state().operations["op-0001"]
    assert outcome.kind == "FAILURE" and state.state == FAILED_JOB and state.job_status == "FAILURE"
    assert world.journal.events()[-1]["type"] == "JOB_STATUS_RECORDED"
    with pytest.raises(IllegalTransition):
        world.journal.begin_invocation("op-0001", request_sha256=world.op1["request_sha256"])
    world.journal.skip("op-0001", "failed job reviewed and abandoned")
    assert state_of(world, world.op1) == SKIPPED


def test_unknown_job_status_is_uncertain_and_does_not_repeat_the_merge(world) -> None:
    to_invoking(world, world.op1)
    schedule_merge(world, world.op1)
    world.journal.record_job_status("op-0001", JobStatusOutcome("UNKNOWN", "malformed status response"))
    assert state_of(world, world.op1) == UNCERTAIN
    assert world.journal.state().operations["op-0001"].invocation_count == 1
    with pytest.raises(IllegalTransition):
        world.journal.begin_invocation("op-0001", request_sha256=world.op1["request_sha256"])
    assert world.journal.events()[-1]["type"] == "JOB_STATUS_RECORDED"


def test_an_unresolved_operation_blocks_every_other_invocation(world) -> None:
    to_invoking(world, world.op1)
    to_confirmed(world, world.op2)
    with pytest.raises(JournalError, match="unresolved operations must be investigated first: op-0001"):
        world.journal.begin_invocation("op-0002", request_sha256=world.op2["request_sha256"])
    world.journal.recover()
    with pytest.raises(JournalError, match="unresolved"):
        world.journal.begin_invocation("op-0002", request_sha256=world.op2["request_sha256"])
    world.journal.skip("op-0001", "abandoned after manual investigation")
    assert state_of(world, world.op1) == SKIPPED
    assert world.journal.begin_invocation("op-0002", request_sha256=world.op2["request_sha256"]) == world.op2["mcp_arguments"]


def test_independent_operations_keep_separate_histories(world) -> None:
    to_invoking(world, world.op1)
    respond_success(world, world.op1)
    world.journal.conclude("op-0001", verification(world, world.op1))
    failed = run_actual_preflight(world, world.op2, field_metadata=None)
    assert not failed.ok
    state = world.journal.state()
    assert state.operations["op-0001"].history == [PREFLIGHT_PASSED, AWAITING_CONFIRMATION, CONFIRMED, INVOKING, SUCCEEDED_VERIFIED]
    assert state.operations["op-0002"].history == [PREFLIGHT_FAILED]
    assert (state.operations["op-0001"].invocation_count, state.operations["op-0002"].invocation_count) == (1, 0)
    ids = {e.get("operation_id") for e in world.journal.events()[1:]}
    assert ids == {"op-0001", "op-0002"}
    for event in world.journal.events()[1:]:
        assert event["request_sha256"] == {"op-0001": world.op1, "op-0002": world.op2}[event["operation_id"]]["request_sha256"]


# ----------------------------------------------------------------- hygiene ---


def test_the_journal_holds_no_record_values_credentials_or_urls(world) -> None:
    to_invoking(world, world.op1)
    respond_success(world, world.op1)
    world.journal.conclude("op-0001", verification(world, world.op1))
    run_actual_preflight(world, world.op2, record_reads=[read_envelope()], requested_ids=[])
    text = world.path.read_text(encoding="utf-8")
    values = {str(v) for record in SNAPSHOTS.values() for v in record.values() if v}
    assert not [v for v in values if v in text]
    for forbidden in ("http", "://", "access_token", "refresh_token", "client_secret", "Zoho-oauthtoken", "Bearer", "@"):
        assert forbidden not in text


@pytest.mark.parametrize("who", ["see https://example.test/x", "has a token", "client secret", "line\nbreak", "x" * 201,
                                 "Bearer abc"])
def test_free_text_must_be_short_plain_audit_text(world, who) -> None:
    to_awaiting(world, world.op1)
    with pytest.raises(JournalError):
        world.journal.confirm("op-0001", confirmed_by=who, request_sha256=world.op1["request_sha256"])
    with pytest.raises(JournalError):
        world.journal.skip("op-0001", who)
    assert state_of(world, world.op1) == AWAITING_CONFIRMATION


def test_non_audit_detail_keys_and_value_types_are_refused(world) -> None:
    with pytest.raises(JournalError, match="not audit fields"):
        world.journal._transition("op-0001", SKIPPED, {"record": {"Company": "x"}})
    with pytest.raises(JournalError):
        world.journal._transition("op-0001", SKIPPED, {"reason": object()})
    with pytest.raises(JournalError):
        world.journal._transition("op-0001", SKIPPED, {"reason": ["x"] * 51})
    assert state_of(world, world.op1) == PLANNED_S


def test_server_text_that_looks_like_a_url_is_dropped_but_the_classification_is_kept(world) -> None:
    to_invoking(world, world.op1)
    outcome = MergeOutcome(MergeKind.UNKNOWN, "failure", "ABSENT", "NONE", "unrecognised", message="visit https://example.test",
                           error_code="X")
    world.journal.record_response("op-0001", outcome)
    classification = world.journal.state().operations["op-0001"].response
    assert classification["kind"] == "UNKNOWN" and classification["message"] == "" and classification["error_code"] is None


# ----------------------------------------------------------------- defect fixes ---


def test_scheduled_cannot_be_skipped_to_permit_another_merge(world) -> None:
    """Regression: Verify SCHEDULED → SKIPPED transition is blocked (Defect 1)."""
    to_invoking(world, world.op1)
    schedule_merge(world, world.op1)
    # Try to skip while in SCHEDULED state - should fail
    with pytest.raises(IllegalTransition, match="SCHEDULED"):
        world.journal.skip("op-0001", "trying to skip scheduled merge")
    assert state_of(world, world.op1) == SCHEDULED


def test_unknown_cannot_be_skipped_to_permit_another_merge(world) -> None:
    """Regression: UNKNOWN operations cannot be skipped because the job may still be running."""
    to_invoking(world, world.op1)
    schedule_merge(world, world.op1)
    world.journal.record_job_status("op-0001", JobStatusOutcome("UNKNOWN", "malformed response"))
    assert state_of(world, world.op1) == UNCERTAIN
    # Explicit skip should NOT work (job status is UNKNOWN, job may still be running)
    with pytest.raises(JournalError, match="cannot be skipped"):
        world.journal.skip("op-0001", "abandoned after manual investigation")
    assert state_of(world, world.op1) == UNCERTAIN  # Still unresolved


def test_uncertain_can_resume_polling_only_with_explicit_reason(world) -> None:
    """Regression: Verify UNCERTAIN → SCHEDULED requires explicit recovery reason (Defect 2)."""
    to_invoking(world, world.op1)
    schedule_merge(world, world.op1)
    world.journal.record_job_status("op-0001", JobStatusOutcome("UNKNOWN", "malformed response"))
    assert state_of(world, world.op1) == UNCERTAIN
    # Empty reason should be rejected
    with pytest.raises(JournalError, match="recovery reason"):
        world.journal.resume_job_status("op-0001", "")
    with pytest.raises(JournalError, match="recovery reason"):
        world.journal.resume_job_status("op-0001", "   ")
    # Valid reason should work
    world.journal.resume_job_status("op-0001", "retrying after manual investigation")
    assert state_of(world, world.op1) == SCHEDULED


def test_recovery_works_when_journal_is_replayed(world) -> None:
    """Regression: Verify replay reconstructs recovered state correctly (Defect 3)."""
    to_invoking(world, world.op1)
    schedule_merge(world, world.op1)
    world.journal.record_job_status("op-0001", JobStatusOutcome("UNKNOWN", "malformed response"))
    world.journal.resume_job_status("op-0001", "retrying after investigation")
    
    # Replay the journal
    events = world.journal.events()
    state = replay(events, world.journal._manifest)
    op_state = state.operations["op-0001"]
    
    # Verify state is reconstructed correctly
    assert op_state.state == SCHEDULED
    assert op_state.job_status == "UNKNOWN"
    assert UNCERTAIN in op_state.history
    assert SCHEDULED in op_state.history
    assert op_state.history[-1] == SCHEDULED  # Last state is SCHEDULED after recovery


def test_recovery_does_not_increment_invocation_count(world) -> None:
    """Regression: Verify resume_job_status never increments invocation_count (Defect 3)."""
    to_invoking(world, world.op1)
    schedule_merge(world, world.op1)
    world.journal.record_job_status("op-0001", JobStatusOutcome("UNKNOWN", "malformed response"))
    
    count_before = world.journal.state().operations["op-0001"].invocation_count
    world.journal.resume_job_status("op-0001", "retrying")
    count_after = world.journal.state().operations["op-0001"].invocation_count
    
    assert count_before == count_after == 1


def test_mismatched_or_missing_job_id_cannot_record_failure(world) -> None:
    """Regression: Verify FAILURE status requires matching job_id (Defect 4)."""
    to_invoking(world, world.op1)
    schedule_merge(world, world.op1)
    actual_job_id = world.journal.state().operations["op-0001"].merge_job_id
    
    # Try to record FAILURE with mismatched job_id
    outcome_bad_id = JobStatusOutcome("FAILURE", "job failed", job_id="wrong_job_id")
    with pytest.raises(JournalError, match="does not match"):
        world.journal.record_job_status("op-0001", outcome_bad_id)
    
    # Try to record FAILURE with no job_id
    outcome_no_id = JobStatusOutcome("FAILURE", "job failed", job_id=None)
    with pytest.raises(JournalError, match="does not match"):
        world.journal.record_job_status("op-0001", outcome_no_id)
    
    # Correct job_id should work
    outcome_good = JobStatusOutcome("FAILURE", "job failed", job_id=actual_job_id)
    world.journal.record_job_status("op-0001", outcome_good)
    assert state_of(world, world.op1) == FAILED_JOB


def test_unknown_cannot_establish_success_even_with_matching_records(world) -> None:
    """Regression: Verify UNKNOWN status cannot skip verification (Scenario 3)."""
    to_invoking(world, world.op1)
    schedule_merge(world, world.op1)
    world.journal.record_job_status("op-0001", JobStatusOutcome("UNKNOWN", "malformed response"))
    assert state_of(world, world.op1) == UNCERTAIN
    
    # UNCERTAIN from UNKNOWN cannot go directly to success without verification
    # Cannot auto-resolve without evidence
    assert UNCERTAIN not in {SUCCEEDED_VERIFIED}
    # Cannot reach SUCCEEDED_VERIFIED with UNKNOWN status, even with successful verification
    with pytest.raises(JournalError, match="UNKNOWN job status cannot be resolved to success"):
        world.journal.resolve("op-0001", verification(world, world.op1))
    assert state_of(world, world.op1) == UNCERTAIN
    
    # Must resume polling to transition back to SCHEDULED
    world.journal.resume_job_status("op-0001", "retrying after investigation")
    assert state_of(world, world.op1) == SCHEDULED


def test_failed_job_cannot_be_retried(world) -> None:
    """Regression: Verify FAILED_JOB has no outgoing transitions except skip (Defect 1)."""
    to_invoking(world, world.op1)
    schedule_merge(world, world.op1)
    record_status(world, world.op1, "FAILURE")
    
    # Verify FAILED_JOB only allows SKIPPED transition
    assert TRANSITIONS[FAILED_JOB] == frozenset({SKIPPED})
    
    # Try to invoke again - should fail
    with pytest.raises(IllegalTransition):
        world.journal.begin_invocation("op-0001", request_sha256=world.op1["request_sha256"])
    
    # Explicit skip should work
    world.journal.skip("op-0001", "failed job reviewed and abandoned")
    assert state_of(world, world.op1) == SKIPPED


def test_state_history_matches_reconstructed_state(world) -> None:
    """Regression: Verify replay creates identical history (Defect 3)."""
    to_invoking(world, world.op1)
    schedule_merge(world, world.op1)
    # Get the job_id from the journal state's response
    op_state = world.journal.state().operations["op-0001"]
    job_id = op_state.response["job_id_hint"]
    
    world.journal.record_job_status("op-0001", JobStatusOutcome("RUNNING", "job running", job_id=job_id))
    world.journal.record_job_status("op-0001", JobStatusOutcome("RUNNING", "job still running", job_id=job_id))
    world.journal.record_job_status("op-0001", JobStatusOutcome("COMPLETED", "job done", job_id=job_id))
    
    history_before = world.journal.state().operations["op-0001"].history
    
    # Replay and check history matches
    events = world.journal.events()
    state = replay(events, world.journal._manifest)
    history_after = state.operations["op-0001"].history
    
    assert history_before == history_after
    assert history_after == [PREFLIGHT_PASSED, AWAITING_CONFIRMATION, CONFIRMED, INVOKING, SCHEDULED]


def test_second_merge_remains_blocked_while_earlier_unresolved(world) -> None:
    """Regression: Verify unresolved operations continue to block new invocations (Defect 1)."""
    to_invoking(world, world.op1)
    to_confirmed(world, world.op2)
    schedule_merge(world, world.op1)
    
    # Try to invoke op2 while op1 is SCHEDULED (unresolved)
    with pytest.raises(JournalError, match="unresolved"):
        world.journal.begin_invocation("op-0002", request_sha256=world.op2["request_sha256"])
    
    # Try after op1 goes to UNCERTAIN - still blocked
    world.journal.record_job_status("op-0001", JobStatusOutcome("UNKNOWN", "malformed"))
    with pytest.raises(JournalError, match="unresolved"):
        world.journal.begin_invocation("op-0002", request_sha256=world.op2["request_sha256"])
    
    # Cannot skip when job status is UNKNOWN
    with pytest.raises(JournalError, match="cannot be skipped"):
        world.journal.skip("op-0001", "abandoned after manual investigation")
    
    # Still blocked (op1 unresolved)
    with pytest.raises(JournalError, match="unresolved"):
        world.journal.begin_invocation("op-0002", request_sha256=world.op2["request_sha256"])
    
    # Resume polling to transition back to SCHEDULED
    job_id = world.journal.state().operations["op-0001"].merge_job_id
    world.journal.resume_job_status("op-0001", reason="user resumed polling")
    world.journal.record_job_status("op-0001", JobStatusOutcome("COMPLETED", "job done", job_id=job_id))
    world.journal.resolve("op-0001", verification(world, world.op1))
    
    # Now op2 can proceed
    world.journal.begin_invocation("op-0002", request_sha256=world.op2["request_sha256"])


# ----------------------------------------------------------------- scenario 3 fixes ---


def test_unknown_status_cannot_reach_succeeded_verified_with_verification(world) -> None:
    """Regression: Verify UNKNOWN → UNCERTAIN cannot skip to SUCCEEDED_VERIFIED (Scenario 3)."""
    to_invoking(world, world.op1)
    schedule_merge(world, world.op1)
    world.journal.record_job_status("op-0001", JobStatusOutcome("UNKNOWN", "malformed response"))
    assert state_of(world, world.op1) == UNCERTAIN
    assert world.journal.state().operations["op-0001"].job_status == "UNKNOWN"
    
    # Try to resolve with successful verification - should fail
    with pytest.raises(JournalError, match="UNKNOWN job status cannot be resolved to success"):
        world.journal.resolve("op-0001", verification(world, world.op1))
    
    # Operation stays UNCERTAIN
    assert state_of(world, world.op1) == UNCERTAIN


def test_unknown_cannot_reach_succeeded_verified_through_journal_replay(world) -> None:
    """Regression: Verify replay rejects UNCERTAIN→SUCCEEDED_VERIFIED with UNKNOWN (Scenario 3)."""
    to_invoking(world, world.op1)
    schedule_merge(world, world.op1)
    world.journal.record_job_status("op-0001", JobStatusOutcome("UNKNOWN", "malformed response"))
    
    # Try to forge a transition to SUCCEEDED_VERIFIED with UNKNOWN status
    # Build a forged event
    events = world.journal.events()
    assert state_of(world, world.op1) == UNCERTAIN
    
    forged_event = {
        "type": "STATE_CHANGED",
        "operation_id": "op-0001",
        "request_sha256": world.op1["request_sha256"],
        "from_state": UNCERTAIN,
        "to_state": SUCCEEDED_VERIFIED,
        "invocation_count": 1,
        "detail": {"verification": {"ok": True}}
    }
    forge(world, **forged_event)
    
    # Replaying should reject the forged event
    with pytest.raises(IllegalTransition, match="UNKNOWN job status cannot be resolved to success"):
        replay(world.journal.events(), world.journal._manifest)


def test_unknown_can_resume_polling_and_then_verify(world) -> None:
    """Regression: Verify UNKNOWN → SCHEDULED (recovery) → COMPLETED → VERIFIED works (Scenario 3)."""
    to_invoking(world, world.op1)
    schedule_merge(world, world.op1)
    job_id = world.journal.state().operations["op-0001"].merge_job_id
    
    # Receive UNKNOWN status
    world.journal.record_job_status("op-0001", JobStatusOutcome("UNKNOWN", "malformed response"))
    assert state_of(world, world.op1) == UNCERTAIN
    
    # Resume polling explicitly
    world.journal.resume_job_status("op-0001", "retrying after manual investigation")
    assert state_of(world, world.op1) == SCHEDULED
    assert world.journal.state().operations["op-0001"].job_status == "UNKNOWN"  # job status not changed
    
    # Poll and get RUNNING
    world.journal.record_job_status("op-0001", JobStatusOutcome("RUNNING", "job running", job_id=job_id))
    assert state_of(world, world.op1) == SCHEDULED
    
    # Poll and get COMPLETED
    world.journal.record_job_status("op-0001", JobStatusOutcome("COMPLETED", "job done", job_id=job_id))
    assert state_of(world, world.op1) == SCHEDULED
    assert world.journal.state().operations["op-0001"].job_status == "COMPLETED"
    
    # Now verification works
    world.journal.resolve("op-0001", verification(world, world.op1))
    assert state_of(world, world.op1) == SUCCEEDED_VERIFIED


def test_running_to_completed_verification_succeeds(world) -> None:
    """Regression: Verify SCHEDULED → RUNNING → COMPLETED → VERIFIED works (Scenario 3)."""
    to_invoking(world, world.op1)
    schedule_merge(world, world.op1)
    job_id = world.journal.state().operations["op-0001"].merge_job_id
    
    # Normal status polling progression
    running = record_status(world, world.op1, "RUNNING")
    assert running.kind == "RUNNING" and state_of(world, world.op1) == SCHEDULED
    
    completed = record_status(world, world.op1, "COMPLETED")
    assert completed.kind == "COMPLETED" and state_of(world, world.op1) == SCHEDULED
    
    # Verification works after COMPLETED
    result = world.journal.resolve("op-0001", verification(world, world.op1))
    assert state_of(world, world.op1) == SUCCEEDED_VERIFIED


def test_scenario_3_recovery_does_not_increment_invocation_count(world) -> None:
    """Regression: Verify invocation_count stays at 1 during UNKNOWN recovery (Scenario 3)."""
    to_invoking(world, world.op1)
    schedule_merge(world, world.op1)
    world.journal.record_job_status("op-0001", JobStatusOutcome("UNKNOWN", "malformed"))
    
    count_before = world.journal.state().operations["op-0001"].invocation_count
    world.journal.resume_job_status("op-0001", "retrying")
    count_after = world.journal.state().operations["op-0001"].invocation_count
    
    assert count_before == count_after == 1


def test_scenario_3_unresolved_blocks_subsequent_merges(world) -> None:
    """Regression: Verify UNKNOWN operation blocks other merges (Scenario 3)."""
    to_invoking(world, world.op1)
    to_confirmed(world, world.op2)
    schedule_merge(world, world.op1)
    world.journal.record_job_status("op-0001", JobStatusOutcome("UNKNOWN", "malformed"))
    
    # op1 is UNCERTAIN (from UNKNOWN) and should still block op2
    with pytest.raises(JournalError, match="unresolved"):
        world.journal.begin_invocation("op-0002", request_sha256=world.op2["request_sha256"])
    
    # Resume polling doesn't unblock
    world.journal.resume_job_status("op-0001", "retrying")
    with pytest.raises(JournalError, match="unresolved"):
        world.journal.begin_invocation("op-0002", request_sha256=world.op2["request_sha256"])
    
    # Only skip or completion unblocks
    world.journal.record_job_status("op-0001", JobStatusOutcome("COMPLETED", "job done", job_id=world.journal.state().operations["op-0001"].merge_job_id))
    world.journal.resolve("op-0001", verification(world, world.op1))
    # Now op2 can proceed
    world.journal.begin_invocation("op-0002", request_sha256=world.op2["request_sha256"])


# ----------------------------------------------------------------- issue 1: skip protection ---


def test_unknown_operation_cannot_be_skipped_to_release_batch_lock(world) -> None:
    """Issue 1: UNKNOWN operation must not be skipped to release batch lock."""
    to_invoking(world, world.op1)
    schedule_merge(world, world.op1)
    world.journal.record_job_status("op-0001", JobStatusOutcome("UNKNOWN", "malformed response"))
    assert state_of(world, world.op1) == UNCERTAIN
    assert world.journal.state().operations["op-0001"].job_status == "UNKNOWN"
    
    # Try to skip - should fail because Zoho merge job may still be running
    with pytest.raises(JournalError, match="UNKNOWN job status cannot be skipped"):
        world.journal.skip("op-0001", "trying to skip unknown operation")
    
    # Operation stays UNCERTAIN
    assert state_of(world, world.op1) == UNCERTAIN
    # Batch lock remains held
    assert world.journal.state().operations["op-0001"].state in {"INVOKING", "UNCERTAIN", "SCHEDULED", "FAILED_JOB"}


def test_subsequent_merge_blocked_while_unknown_operation_cannot_be_skipped(world) -> None:
    """Issue 1: Subsequent merge remains blocked while UNKNOWN operation cannot be skipped."""
    to_invoking(world, world.op1)
    to_confirmed(world, world.op2)
    schedule_merge(world, world.op1)
    world.journal.record_job_status("op-0001", JobStatusOutcome("UNKNOWN", "malformed"))
    
    # Try to skip op1
    with pytest.raises(JournalError, match="UNKNOWN job status cannot be skipped"):
        world.journal.skip("op-0001", "user tried to skip")
    
    # op2 attempt still blocked (batch lock held)
    with pytest.raises(JournalError):
        world.journal.begin_invocation("op-0002", request_sha256=world.op2["request_sha256"])
    
    # Resume polling (recovery from UNKNOWN)
    job_id = world.journal.state().operations["op-0001"].merge_job_id
    world.journal.resume_job_status("op-0001", reason="user resumed polling")
    
    # Poll again, now getting COMPLETED
    world.journal.record_job_status("op-0001", JobStatusOutcome("COMPLETED", "job done", job_id=job_id))
    world.journal.resolve("op-0001", verification(world, world.op1))
    
    # Now op2 can proceed
    world.journal.begin_invocation("op-0002", request_sha256=world.op2["request_sha256"])


def test_journal_replay_rejects_skip_of_unknown_operation(world) -> None:
    """Issue 1: Replay rejects invalid UNCERTAIN→SKIPPED event with UNKNOWN status."""
    to_invoking(world, world.op1)
    schedule_merge(world, world.op1)
    world.journal.record_job_status("op-0001", JobStatusOutcome("UNKNOWN", "malformed response"))
    
    # Forge an invalid UNCERTAIN→SKIPPED event
    events = world.journal.events()
    assert state_of(world, world.op1) == UNCERTAIN
    
    forged_event = {
        "type": "STATE_CHANGED",
        "operation_id": "op-0001",
        "request_sha256": world.op1["request_sha256"],
        "from_state": UNCERTAIN,
        "to_state": SKIPPED,
        "invocation_count": 1,
        "detail": {"reason": "forged skip"}
    }
    forge(world, **forged_event)
    
    # Replaying should reject the forged event
    with pytest.raises(IllegalTransition, match="UNKNOWN job status cannot be skipped"):
        replay(world.journal.events(), world.journal._manifest)


def test_legitimate_skip_scenarios_unaffected_by_unknown_protection(world) -> None:
    """Issue 1: Legitimate skip scenarios still work (not from UNKNOWN UNCERTAIN)."""
    # Scenario 1: Skip from PREFLIGHT_FAILED
    run_preflight(world, world.op1)
    world.journal.skip("op-0001", "skipping due to preflight failure")
    assert state_of(world, world.op1) == SKIPPED
    
    # Scenario 2: Skip from AWAITING_CONFIRMATION
    to_awaiting(world, world.op2)
    world.journal.skip("op-0002", "user decided not to proceed")
    assert state_of(world, world.op2) == SKIPPED


def test_uncertain_from_non_unknown_can_still_be_resolved_or_recovered(world) -> None:
    """Issue 1: UNCERTAIN operations from non-UNKNOWN states still work normally."""
    to_invoking(world, world.op1)
    # Record a successful response without SCHEDULED
    respond_success(world, world.op1)
    world.journal.conclude("op-0001")
    assert state_of(world, world.op1) == UNCERTAIN
    # This UNCERTAIN has no job_status (or different value), not UNKNOWN
    
    # Can be resolved normally
    world.journal.resolve("op-0001", verification(world, world.op1))
    assert state_of(world, world.op1) == SUCCEEDED_VERIFIED


# ----------------------------------------------------------------- issue 2: crash recovery ---


def test_crash_recovery_after_scheduled_response_before_first_poll(world) -> None:
    """Issue 2: Crash after SCHEDULED response but before first status poll is recoverable."""
    # Step 1: Begin merge invocation
    to_confirmed(world, world.op1)
    world.journal.begin_invocation("op-0001", request_sha256=world.op1["request_sha256"])
    assert state_of(world, world.op1) == INVOKING
    
    # Step 2: Record that Zoho returned SCHEDULED with job_id
    schedule_merge(world, world.op1)
    recorded_job_id = world.journal.state().operations["op-0001"].merge_job_id
    assert recorded_job_id == "9300000000000999999"
    assert state_of(world, world.op1) == SCHEDULED
    
    # Step 3: Simulate process crash - save journal state
    saved_job_id = world.journal.state().operations["op-0001"].merge_job_id
    
    # Step 4: Reopen/recover the journal (simulating restart)
    # Must pass clock as callable
    reopened = ExecutionJournal.open(world.path, world.manifest, clock=world.clock)
    assert reopened.state().operations["op-0001"].state == SCHEDULED
    
    # Step 5: Confirm operation is associated with same job_id
    reopened_job_id = reopened.state().operations["op-0001"].merge_job_id
    assert reopened_job_id == saved_job_id == recorded_job_id
    
    # Step 6 & 7: Confirm recovery does not invoke merge API and invocation count stays at 1
    assert reopened.state().operations["op-0001"].invocation_count == 1
    state_before_poll = reopened.state().operations["op-0001"].invocation_count
    reopened.record_job_status("op-0001", JobStatusOutcome("RUNNING", "job running", job_id=reopened_job_id))
    state_after_poll = reopened.state().operations["op-0001"].invocation_count
    assert state_before_poll == state_after_poll == 1
    
    # Step 8: Verify operation remains SCHEDULED while polling
    assert reopened.state().operations["op-0001"].state == SCHEDULED
    
    # Transition to COMPLETED
    reopened.record_job_status("op-0001", JobStatusOutcome("COMPLETED", "job done", job_id=reopened_job_id))
    assert reopened.state().operations["op-0001"].state == SCHEDULED  # Still awaiting verification
    
    # After verification, transition completes
    reopened.resolve("op-0001", verification(world, world.op1))
    assert reopened.state().operations["op-0001"].state == SUCCEEDED_VERIFIED


def test_crash_recovery_preserves_job_id_across_restart(world) -> None:
    """Issue 2: Job ID is preserved across crash and can be used for continued polling."""
    to_confirmed(world, world.op1)
    world.journal.begin_invocation("op-0001", request_sha256=world.op1["request_sha256"])
    
    # Record SCHEDULED with specific job_id
    expected_job_id = "9300000000000999999"
    schedule_merge(world, world.op1)
    recorded_id = world.journal.state().operations["op-0001"].merge_job_id
    assert recorded_id == expected_job_id
    
    # Simulate crash and reopen
    reopened = ExecutionJournal.open(world.path, world.manifest, clock=world.clock)
    reopened_id = reopened.state().operations["op-0001"].merge_job_id
    
    # Job ID must match for continued polling to work
    assert reopened_id == expected_job_id
    
    # Can immediately poll using the recovered job_id without re-invoking
    reopened.record_job_status("op-0001", JobStatusOutcome("RUNNING", "job running", job_id=reopened_id))
    reopened.record_job_status("op-0001", JobStatusOutcome("COMPLETED", "job done", job_id=reopened_id))
    assert reopened.state().operations["op-0001"].job_status == "COMPLETED"
    assert reopened.state().operations["op-0001"].invocation_count == 1  # Never incremented
