"""Preflight and post-merge verification decisions from supplied evidence (no CRM access)."""

from __future__ import annotations

import copy
import json

import pytest
from merge_exec_support import (
    A,
    B,
    EMPTY_204,
    SNAPSHOTS,
    T0,
    field_metadata,
    full_record,
    make_manifest,
    operation,
    post_merge_evidence,
    preflight_evidence,
    read_envelope,
    row_004,
)

from zoho_dedupe.merge.execution_checks import (
    FAIL,
    INCOMPLETE,
    PASS,
    RELATED_LIST_COVERAGE_LIMITATION,
    REQUIRED_RELATED_LISTS,
    Check,
    Decision,
    ExecutionError,
    evaluate_preflight,
    evaluate_verification,
)

MANIFEST = make_manifest()
OP = operation(MANIFEST)
MASTER, CHILD = OP["master_record_id"], OP["child_record_id"]
NOW = T0


def preflight(evidence=None, snapshots=SNAPSHOTS, op=OP):
    return evaluate_preflight(op, snapshots, preflight_evidence(op) if evidence is None else evidence, now=NOW)


def status(decision, name: str) -> str:
    return next(check.status for check in decision.checks if check.name == name)


def detail(decision, name: str) -> str:
    return next(check.detail for check in decision.checks if check.name == name)


def test_five_complete_related_lists_do_not_establish_full_coverage() -> None:
    decision = preflight()
    # With the new policy, partial related-list coverage is acceptable; decision should now pass
    assert decision.ok
    assert all(check.status == PASS for check in decision.checks if check.name != "related_list_coverage")
    assert status(decision, "related_records_checked") == PASS
    # Verify the message mentions five inspected lists, not "complete"
    records_detail = detail(decision, "related_records_checked")
    assert "inspected five lists" in records_detail.lower()
    assert "Notes, Attachments, Tasks, Events, Calls" in records_detail
    
    assert status(decision, "related_list_coverage") == INCOMPLETE
    # Verify the message explains it's informational, not a blocker
    coverage_detail = detail(decision, "related_list_coverage")
    assert "informational" in coverage_detail.lower()
    assert "asynchronous" in coverage_detail.lower()
    assert decision.fresh_fingerprint == OP["snapshot_fingerprint"] == decision.expected_fingerprint
    assert {c.name for c in decision.checks} >= {
        "evidence_time", "target_confirmed", "master_exists", "child_exists", "snapshot_matches_manifest",
        "fresh_values_match_snapshot", "fields_exist", "fields_writable", "fields_supported_by_merge",
        "records_not_locked_or_in_process", "related_records_checked", "related_list_coverage"}


def test_a_changed_value_blocks_even_when_the_system_fields_look_untouched() -> None:
    changed = preflight_evidence(OP, record_reads=[read_envelope(full_record(MASTER), full_record(CHILD, {"Company": "Edited Co"}))])
    decision = preflight(changed)
    assert not decision.ok and status(decision, "fresh_values_match_snapshot") == FAIL
    assert detail(decision, "fresh_values_match_snapshot") == f"values changed since the snapshot: {CHILD}.Company"
    assert decision.fresh_fingerprint != OP["snapshot_fingerprint"]


def test_modified_time_alone_is_not_the_test() -> None:
    snapshots = copy.deepcopy(SNAPSHOTS)
    for rid in (MASTER, CHILD):
        snapshots[rid]["Modified_Time"] = "2026-12-20T17:49:18+05:30"
    op = copy.deepcopy(OP)
    from zoho_dedupe.merge.bulk_plan import snapshot_fingerprint
    op["snapshot_fingerprint"] = snapshot_fingerprint(snapshots, MASTER, CHILD)
    evidence = preflight_evidence(op, record_reads=[read_envelope(
        full_record(MASTER, {"Modified_Time": "2026-12-20T17:49:18+05:30"}),
        full_record(CHILD, {"Modified_Time": "2026-12-20T17:49:18+05:30", "Company": "Silently Edited"}))])
    decision = evaluate_preflight(op, snapshots, evidence, now=NOW)
    assert status(decision, "fresh_values_match_snapshot") == FAIL


def test_fresh_reads_missing_snapshot_fields_are_incomplete() -> None:
    record = full_record(CHILD)
    del record["Mobile"]
    decision = preflight(preflight_evidence(OP, record_reads=[read_envelope(full_record(MASTER), record)]))
    assert not decision.ok and status(decision, "fresh_values_match_snapshot") == INCOMPLETE
    assert f"{CHILD}.Mobile" in detail(decision, "fresh_values_match_snapshot")


def test_the_supplied_snapshot_must_be_the_planned_one() -> None:
    other = copy.deepcopy(SNAPSHOTS)
    other[CHILD]["Company"] = "Different"
    decision = preflight(snapshots=other)
    assert not decision.ok and status(decision, "snapshot_matches_manifest") == FAIL
    assert preflight(snapshots={}).checks[4].status == FAIL


def test_missing_and_unrequested_records_block() -> None:
    gone = preflight(preflight_evidence(OP, record_reads=[read_envelope(full_record(MASTER))]))
    assert status(gone, "child_exists") == FAIL and status(gone, "master_exists") == PASS and not gone.ok
    empty = preflight(preflight_evidence(OP, record_reads=[EMPTY_204]))
    assert status(empty, "master_exists") == FAIL and status(empty, "child_exists") == FAIL
    unrequested = preflight(preflight_evidence(OP, requested_ids=[MASTER]))
    assert status(unrequested, "child_exists") == INCOMPLETE
    unknown = preflight(preflight_evidence(OP, record_reads=[{"status": "success", "data": {"x": 1}}]))
    assert status(unknown, "master_exists") == INCOMPLETE and not unknown.ok
    assert not preflight(preflight_evidence(OP, record_reads=[], requested_ids=[])).ok


def test_conflicting_duplicate_reads_are_not_trusted() -> None:
    clash = preflight_evidence(OP, record_reads=[read_envelope(full_record(MASTER), full_record(CHILD)),
                                                 read_envelope(full_record(MASTER, {"Company": "Other"}))])
    decision = preflight(clash)
    assert not decision.ok and status(decision, "master_exists") == INCOMPLETE


def test_evidence_must_be_timed_attested_and_not_from_the_future() -> None:
    assert status(preflight(preflight_evidence(OP, retrieved_at="2026-12-21T08:00:00")), "evidence_time") == INCOMPLETE
    assert status(preflight(preflight_evidence(OP, retrieved_at="not a time")), "evidence_time") == INCOMPLETE
    assert status(preflight(preflight_evidence(OP, retrieved_at="2026-12-21T09:00:00+05:30")), "evidence_time") == FAIL
    missing = {key: value for key, value in preflight_evidence(OP).items() if key != "retrieved_at"}
    assert status(preflight(missing), "evidence_time") == INCOMPLETE
    assert status(preflight(preflight_evidence(OP, target_confirmed=False)), "target_confirmed") == INCOMPLETE
    assert status(preflight(preflight_evidence(OP, target_confirmed="yes")), "target_confirmed") == INCOMPLETE


@pytest.mark.parametrize(("overrides", "writable", "supported"), [
    ({"Company": {"read_only": True}}, FAIL, PASS),
    ({"Company": {"field_read_only": True}}, FAIL, PASS),
    ({"Company": {"operation_type": {"api_update": False}}}, FAIL, PASS),
    ({"Company": {"operation_type": {}}}, INCOMPLETE, PASS),
    ({"Company": {"read_only": "unknown"}}, INCOMPLETE, PASS),
    ({"Company": {"data_type": "profileimage"}}, PASS, FAIL),
    ({"Company": {"data_type": "fileupload"}}, PASS, FAIL),
])
def test_selected_fields_must_be_writable_and_supported(overrides, writable, supported) -> None:
    decision = preflight(preflight_evidence(OP, field_metadata=field_metadata(**overrides)))
    assert (status(decision, "fields_writable"), status(decision, "fields_supported_by_merge")) == (writable, supported)
    assert not decision.ok and status(decision, "fields_exist") == PASS


def test_a_selected_field_missing_from_the_metadata_or_no_metadata_blocks() -> None:
    op = operation(make_manifest(row_004(fields="Website")), 0)  # a different operation, same checks
    metadata = field_metadata()
    metadata["data"]["fields"] = [f for f in metadata["data"]["fields"] if f["api_name"] != "Company"]
    decision = preflight(preflight_evidence(OP, field_metadata=metadata))
    assert status(decision, "fields_exist") == FAIL and detail(decision, "fields_exist") == "not in the Leads metadata: Company"
    assert status(decision, "fields_writable") == INCOMPLETE
    none = preflight(preflight_evidence(OP, field_metadata=None))
    assert {status(none, n) for n in ("fields_exist", "fields_writable", "fields_supported_by_merge")} == {INCOMPLETE}
    decision = evaluate_preflight(op, SNAPSHOTS, preflight_evidence(op), now=NOW)
    assert op["replace_fields"] == ["Website"]
    assert status(decision, "fields_exist") == PASS
    assert status(decision, "fields_writable") == PASS
    # With the new policy, partial related-list coverage alone does not block; decision should pass if other checks pass
    assert decision.ok and status(decision, "related_list_coverage") == INCOMPLETE


@pytest.mark.parametrize("flags", [
    {"Locked__s": True}, {"$locked_for_me": True}, {"$in_merge": True}, {"$process_flow": True}, {"$orchestration": True},
    {"$pathfinder": True}, {"$approval_state": "pending"}, {"$approval": {"approve": True}}, {"$review_process": {"resubmit": True}},
    {"$review": {"id": "1"}}, {"Locked__s": None},
])
def test_locked_or_in_process_records_block(flags) -> None:
    decision = preflight(preflight_evidence(OP, record_reads=[read_envelope(full_record(MASTER), full_record(CHILD, **flags))]))
    assert status(decision, "records_not_locked_or_in_process") == FAIL and not decision.ok
    assert CHILD in detail(decision, "records_not_locked_or_in_process")


def test_records_without_the_system_fields_are_incomplete_evidence() -> None:
    record = full_record(MASTER)
    del record["Locked__s"], record["$in_merge"]
    decision = preflight(preflight_evidence(OP, record_reads=[read_envelope(record, full_record(CHILD))]))
    assert status(decision, "records_not_locked_or_in_process") == INCOMPLETE and not decision.ok


def test_related_record_checks_must_be_complete() -> None:
    related = {name: EMPTY_204 for name in REQUIRED_RELATED_LISTS}
    assert status(preflight(preflight_evidence(OP, related=None)), "related_records_checked") == INCOMPLETE
    partial = {k: v for k, v in related.items() if k != "Calls"}
    decision = preflight(preflight_evidence(OP, related=partial))
    assert status(decision, "related_records_checked") == INCOMPLETE and detail(decision, "related_records_checked") == "not checked: Calls"
    few = {**related, "Notes": read_envelope({"id": "1"}, {"id": "2"})}
    assert status(preflight(preflight_evidence(OP, related=few)), "related_records_checked") == PASS
    decision = preflight(preflight_evidence(OP, related=related))
    assert status(decision, "related_list_coverage") == INCOMPLETE
    assert "Only Notes, Attachments, Tasks, Events and Calls" in detail(decision, "related_list_coverage")
    # Message now says inspection is "informational" rather than claiming to check "every related list"
    assert "informational" in detail(decision, "related_list_coverage").lower()
    # With the new policy, complete inspection of 5 known lists should pass despite incomplete coverage
    assert decision.ok
    more = {**related, "Notes": read_envelope({"id": "1"}, more_records=True)}
    assert status(preflight(preflight_evidence(OP, related=more)), "related_records_checked") == INCOMPLETE
    unknown = {**related, "Tasks": {"status": "success", "data": {"x": 1}}}
    assert status(preflight(preflight_evidence(OP, related=unknown)), "related_records_checked") == INCOMPLETE
    # High counts (>1000) don't block; Zoho automatically schedules async merges
    heavy = {**related, "Notes": read_envelope(*[{"id": str(i)} for i in range(1001)])}
    heavy_decision = preflight(preflight_evidence(OP, related=heavy))
    assert status(heavy_decision, "related_records_checked") == PASS
    # Message should clarify that coverage is incomplete despite inspecting the five lists
    detail_msg = detail(heavy_decision, "related_records_checked")
    assert "expected async" in detail_msg.lower()
    assert "incomplete" in detail_msg.lower()


def test_only_a_complete_set_of_passing_checks_is_ok() -> None:
    assert not Decision("PREFLIGHT", ()).ok
    assert not Decision("PREFLIGHT", (Check("a", "PASS"), Check("b", "INCOMPLETE"))).ok
    assert Decision("PREFLIGHT", (Check("a", "PASS"),)).ok


def test_the_decision_detail_names_fields_but_holds_no_values() -> None:
    changed = preflight_evidence(OP, record_reads=[read_envelope(full_record(MASTER), full_record(CHILD, {"Company": "Edited Co"}))])
    text = json.dumps(preflight(changed).as_detail())
    for value in ("Edited Co", "Example Works", "alex@example.test", "+1 555-0100"):
        assert value not in text
    assert f"{CHILD}.Company" in text


def test_only_a_planned_operation_can_be_checked() -> None:
    blocked = operation(make_manifest(row_004(fields="Nickname")))
    assert blocked["planning_status"] == "BLOCKED"
    with pytest.raises(ExecutionError):
        evaluate_preflight(blocked, SNAPSHOTS, {}, now=NOW)
    with pytest.raises(ExecutionError):
        evaluate_verification(blocked, SNAPSHOTS, {})


# ------------------------------------------------------------- verification ---


def verify(evidence, **kwargs):
    return evaluate_verification(OP, SNAPSHOTS, evidence, now=T0.replace(hour=9), **kwargs)


def test_successful_post_merge_reads_are_conclusive() -> None:
    decision = verify(post_merge_evidence(OP, at=T0.replace(hour=8, minute=30)))
    assert decision.kind == "VERIFICATION" and decision.ok
    assert [c.name for c in decision.checks] == ["evidence_time", "master_exists", "child_absent",
                                                 "replacement_fields_taken_from_child", "retained_fields_unchanged"]


def test_a_child_that_still_exists_is_not_a_success() -> None:
    decision = verify(post_merge_evidence(OP, at=T0, child_present=True))
    assert not decision.ok and status(decision, "child_absent") == FAIL and detail(decision, "child_absent") == f"record {CHILD} still exists"


def test_master_values_must_match_the_planned_replacement_and_the_retained_fields() -> None:
    wrong_value = verify(post_merge_evidence(OP, at=T0, master_values={"Company": "Something Else"}))
    assert status(wrong_value, "replacement_fields_taken_from_child") == FAIL and not wrong_value.ok
    not_replaced = verify(post_merge_evidence(OP, at=T0, master_values={"Company": SNAPSHOTS[MASTER]["Company"]}))
    assert status(not_replaced, "replacement_fields_taken_from_child") == FAIL
    lost = verify(post_merge_evidence(OP, at=T0, master_values={"Email": "changed@example.test"}))
    assert status(lost, "retained_fields_unchanged") == FAIL and detail(lost, "retained_fields_unchanged") == f"master values changed for: Email"
    assert "changed@example.test" not in json.dumps(lost.as_detail())


def test_system_fields_the_merge_touches_are_not_counted_as_retained_changes() -> None:
    snapshots = copy.deepcopy(SNAPSHOTS)
    snapshots[MASTER]["Modified_Time"] = "2026-12-20T17:49:18+05:30"
    evidence = post_merge_evidence(OP, at=T0, master_values={"Modified_Time": "2026-12-21T06:30:24+05:30"})
    assert evaluate_verification(OP, snapshots, evidence, now=T0.replace(hour=9)).ok


def test_incomplete_or_unrecognised_verification_evidence_is_inconclusive() -> None:
    assert status(verify(post_merge_evidence(OP, at=T0, requested_ids=[MASTER])), "child_absent") == INCOMPLETE
    assert status(verify(post_merge_evidence(OP, at=T0, requested_ids=[CHILD])), "master_exists") == INCOMPLETE
    garbage = verify(post_merge_evidence(OP, at=T0, record_reads=[{"status": "success", "data": {"x": 1}}]))
    assert not garbage.ok and status(garbage, "child_absent") == INCOMPLETE
    only_empty = verify(post_merge_evidence(OP, at=T0, record_reads=[EMPTY_204]))
    assert status(only_empty, "master_exists") == FAIL and status(only_empty, "child_absent") == PASS and not only_empty.ok
    partial = full_record(MASTER, {"Company": SNAPSHOTS[CHILD]["Company"]})
    del partial["Email"]
    assert status(verify(post_merge_evidence(OP, at=T0, record_reads=[read_envelope(partial)])), "retained_fields_unchanged") == INCOMPLETE


def test_reads_taken_before_the_invocation_do_not_verify_it() -> None:
    evidence = post_merge_evidence(OP, at=T0)
    assert verify(evidence).ok
    decision = verify(evidence, not_before=T0.replace(minute=5))
    assert not decision.ok and status(decision, "evidence_time") == FAIL
    assert not verify({k: v for k, v in evidence.items() if k != "retrieved_at"}).ok


# ============================================================ related-list coverage policy tests


def test_related_list_coverage_incomplete_alone_does_not_block_merge() -> None:
    """The related_list_coverage INCOMPLETE status is informational, not a blocker."""
    decision = preflight()
    # All other checks pass or are unavoidable INCOMPLETE
    assert status(decision, "related_records_checked") == PASS
    assert status(decision, "related_list_coverage") == INCOMPLETE
    # Decision should succeed despite related_list_coverage being INCOMPLETE
    # because Zoho's Merge API handles asynchronous merges automatically
    assert decision.ok, "related_list_coverage INCOMPLETE should not block an otherwise eligible merge"


def test_unrelated_incomplete_checks_still_block_merge() -> None:
    """INCOMPLETE status on other checks still blocks, only related_list_coverage is exempted."""
    # Create evidence where field metadata is missing (which would make field checks INCOMPLETE)
    no_metadata = preflight_evidence(OP, field_metadata=None)
    decision = preflight(no_metadata)
    assert status(decision, "fields_exist") == INCOMPLETE
    assert status(decision, "related_list_coverage") == INCOMPLETE
    # This should NOT pass because fields_exist is INCOMPLETE
    assert not decision.ok, "INCOMPLETE fields_exist should block despite related_list_coverage being INCOMPLETE"


def test_fail_checks_still_block_regardless_of_coverage() -> None:
    """FAIL status on any check still blocks, including related_list_coverage if it were to fail."""
    # Create evidence where a field has changed
    changed = preflight_evidence(OP, record_reads=[read_envelope(full_record(MASTER), full_record(CHILD, {"Company": "Changed"}))])
    decision = preflight(changed)
    assert status(decision, "fresh_values_match_snapshot") == FAIL
    # This should NOT pass because a core check failed
    assert not decision.ok, "FAIL on any check should still block the merge"


def test_partial_related_list_inspection_remains_reported() -> None:
    """The partial inspection is still reported accurately in audit output."""
    decision = preflight()
    assert status(decision, "related_list_coverage") == INCOMPLETE
    detail_text = detail(decision, "related_list_coverage")
    assert "Only Notes, Attachments, Tasks, Events and Calls are checked" in detail_text
    assert "informational" in detail_text.lower()
    assert "asynchronous" in detail_text.lower()


def test_five_examined_related_lists_with_no_records_permit_merge() -> None:
    """Five empty related lists establish no threshold violation; merge is eligible."""
    related = {name: EMPTY_204 for name in REQUIRED_RELATED_LISTS}
    decision = preflight(preflight_evidence(OP, related=related))
    assert status(decision, "related_records_checked") == PASS
    assert status(decision, "related_list_coverage") == INCOMPLETE
    assert decision.ok, "Empty examined lists should permit merge despite coverage being INCOMPLETE"


def test_examined_list_exceeding_threshold_does_not_block() -> None:
    """A child with >1000 records in an examined list triggers asynchronous execution, not a merge block.
    
    According to Zoho CRM API v8 documentation, if a child has more than 1000 records in any
    related list, Zoho automatically schedules the merge asynchronously and returns a job_id.
    This is not a merge rejection; it's the documented scheduling behavior.
    """
    # Create a related list with more than 1000 records
    many_records = [{"id": str(i)} for i in range(1001)]
    heavy_notes = read_envelope(*many_records)
    related = {name: EMPTY_204 for name in REQUIRED_RELATED_LISTS}
    related["Notes"] = heavy_notes
    decision = preflight(preflight_evidence(OP, related=related))
    
    # The check should PASS and report that async execution is expected
    assert status(decision, "related_records_checked") == PASS
    detail_text = detail(decision, "related_records_checked")
    assert "expected async" in detail_text.lower()
    assert "Notes" in detail_text
    
    # Decision should still pass despite the high count
    # (may be INCOMPLETE for coverage, but not FAIL for threshold)
    assert decision.ok, "High related-list count should not block merge; Zoho handles async scheduling"


def test_existing_lock_and_approval_checks_remain_blocking() -> None:
    """Lock, approval, process and other checks remain unchanged and still block."""
    locked_master = full_record(MASTER, {"Locked__s": True})
    locked_evidence = preflight_evidence(OP, record_reads=[read_envelope(locked_master, full_record(CHILD))])
    decision = preflight(locked_evidence)
    assert status(decision, "records_not_locked_or_in_process") == FAIL
    assert status(decision, "related_list_coverage") == INCOMPLETE
    # Locked record blocks, not coverage
    assert not decision.ok, "Locked record should still block despite coverage being INCOMPLETE"
