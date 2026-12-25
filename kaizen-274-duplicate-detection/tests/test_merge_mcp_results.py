"""MCP result classification: confirmed success, scheduled, explicit failure, unknown and malformed results."""

from __future__ import annotations

import copy
import json

import pytest
from merge_exec_support import EMPTY_204, SUCCESS_OBSERVED, read_envelope

from zoho_dedupe.merge.mcp_results import (
    DOCUMENTED,
    OBSERVED,
    MergeKind,
    ReadKind,
    classify_job_status_response,
    classify_merge_response,
    parse_field_metadata,
    parse_record_read,
)

MASTER = "9300000000000000001"  # synthetic; matches the sanitised Phase 27 response fixture


def classify(response, master: str = MASTER):
    return classify_merge_response(response, expected_master_id=master)


def test_the_observed_phase_27_success_is_a_confirmed_merge() -> None:
    outcome = classify(SUCCESS_OBSERVED)
    assert outcome.kind is MergeKind.MERGE_SUCCEEDED
    assert (outcome.tool_call_status, outcome.crm_merge_result, outcome.evidence_basis) == ("success", "SUCCESS", OBSERVED)
    assert outcome.master_record_id == MASTER and outcome.message == "The records have been merged successfully"


def test_an_outer_success_alone_does_not_prove_the_merge() -> None:
    for data in (None, {}, {"merge": []}, {"message": "ok"}, {"merge": [{}]}, {"merge": [{"status": "success"}]}):
        outcome = classify({"status": "success", "headers": {}, "data": data})
        assert outcome.kind is MergeKind.UNKNOWN and outcome.tool_call_status == "success", data
        assert outcome.crm_merge_result in ("ABSENT", "UNRECOGNISED")


def test_success_must_name_the_planned_master_and_match_the_documented_body() -> None:
    assert classify(SUCCESS_OBSERVED, master="9000000000000000002").kind is MergeKind.UNKNOWN
    extra = copy.deepcopy(SUCCESS_OBSERVED)
    extra["data"]["info"] = {"x": 1}
    assert classify(extra).kind is MergeKind.UNKNOWN
    two = copy.deepcopy(SUCCESS_OBSERVED)
    two["data"]["merge"].append(two["data"]["merge"][0])
    assert classify(two).kind is MergeKind.UNKNOWN
    unrecognised = copy.deepcopy(SUCCESS_OBSERVED)
    unrecognised["data"]["merge"][0]["code"] = "PARTIAL"
    outcome = classify(unrecognised)
    assert outcome.kind is MergeKind.UNKNOWN and outcome.crm_merge_result == "UNRECOGNISED"
    no_id = copy.deepcopy(SUCCESS_OBSERVED)
    del no_id["data"]["merge"][0]["details"]["id"]
    assert classify(no_id).kind is MergeKind.UNKNOWN


@pytest.mark.parametrize("response", [None, "timeout", 42, [], {}, {"status": "ok"}, {"status": None, "data": {}}])
def test_missing_and_malformed_results_are_unknown(response) -> None:
    outcome = classify(response)
    assert outcome.kind is MergeKind.UNKNOWN and outcome.evidence_basis == "NONE" and outcome.master_record_id is None
    assert outcome.tool_call_status == ("missing" if response is None else "unrecognised")


def test_an_explicit_documented_failure_is_a_rejection() -> None:
    for body in (
        {"code": "INVALID_DATA", "message": "the child record is invalid", "status": "error", "details": {"api_name": "Company"}},
        {"merge": [{"code": "NOT_ALLOWED", "message": "locked record", "status": "error", "details": {}}]},
    ):
        outcome = classify({"status": "failure", "headers": {}, "data": body})
        assert outcome.kind is MergeKind.MERGE_REJECTED, body
        assert (outcome.tool_call_status, outcome.crm_merge_result, outcome.evidence_basis) == ("failure", "ERROR", DOCUMENTED)
        assert outcome.error_code in ("INVALID_DATA", "NOT_ALLOWED") and outcome.message


def test_a_failure_without_a_documented_zoho_body_is_unresolved_not_rejected() -> None:
    for data in (None, {}, {"message": "boom"}, {"code": "SOMETHING_NEW", "message": "x", "status": "error"}, "text"):
        outcome = classify({"status": "failure", "headers": {}, "data": data})
        assert outcome.kind is MergeKind.UNKNOWN and outcome.tool_call_status == "failure", data
    # a documented error body does not count as a rejection unless the tool itself reported failure
    assert classify({"status": "success", "headers": {}, "data": {"code": "INVALID_DATA", "message": "x", "status": "error"}}).kind is MergeKind.UNKNOWN


def test_a_scheduled_result_is_tracked_but_is_not_completion() -> None:
    scheduled = {"status": "success", "headers": {}, "data": {"merge": [{
        "code": "SCHEDULED", "details": {"job_id": "9300000000000999999"}, "message": "scheduled", "status": "success"}]}}
    outcome = classify(scheduled)
    assert outcome.kind is MergeKind.MERGE_SCHEDULED
    assert (outcome.crm_merge_result, outcome.evidence_basis, outcome.job_id_hint) == ("SCHEDULED", DOCUMENTED, "9300000000000999999")
    no_job = copy.deepcopy(scheduled)
    del no_job["data"]["merge"][0]["details"]["job_id"]
    assert classify(no_job).kind is MergeKind.UNKNOWN


def test_documented_job_statuses_are_case_sensitive_and_bound_to_the_job_id() -> None:
    job_id = "9300000000000999999"
    for status in ("RUNNING", "SCHEDULED", "COMPLETED", "FAILURE"):
        response = {"status": "success", "headers": {}, "data": {"merge": [{"job_id": job_id, "status": status}]}}
        outcome = classify_job_status_response(response, expected_job_id=job_id)
        assert outcome.kind == status and outcome.status == status and outcome.job_id == job_id
    wrong_job = {"status": "success", "data": {"merge": [{"job_id": "9300000000000999998", "status": "COMPLETED"}]}}
    assert classify_job_status_response(wrong_job, expected_job_id=job_id).kind == "UNKNOWN"


@pytest.mark.parametrize("response", [
    None,
    EMPTY_204,
    "x",
    {"status": "failure", "data": {"merge": []}},
    {"status": "success", "data": None},
    {"status": "success", "data": {"merge": []}},
    {"status": "success", "data": {"merge": [{"job_id": "9300000000000999999"}]}},
    {"status": "success", "data": {"merge": [{"job_id": "9300000000000999999", "status": "completed"}]}},
    {"status": "success", "data": {"merge": [
        {"job_id": "9300000000000999999", "status": "COMPLETED"},
        {"job_id": "9300000000000999999", "status": "RUNNING"},
    ]}},
])
def test_missing_unknown_and_malformed_job_statuses_fail_closed(response) -> None:
    assert classify_job_status_response(response, expected_job_id="9300000000000999999").kind == "UNKNOWN"
    complete = {"status": "success", "data": {"merge": [{"job_id": "9300000000000999999", "status": "COMPLETED"}]}}
    assert classify_job_status_response(complete, expected_job_id=None).kind == "UNKNOWN"


def test_job_status_selects_the_expected_job_from_a_documented_job_list() -> None:
    job_id = "9300000000000999999"
    response = {"status": "success", "data": {"merge": [
        {"job_id": "9300000000000999998", "status": "RUNNING"},
        {"job_id": job_id, "status": "COMPLETED"},
    ]}}
    outcome = classify_job_status_response(response, expected_job_id=job_id)
    assert outcome.kind == "COMPLETED" and outcome.job_id == job_id


def test_server_text_is_sanitised_and_bounded() -> None:
    noisy = copy.deepcopy(SUCCESS_OBSERVED)
    noisy["data"]["merge"][0]["message"] = "line one\nline two\t" + "x" * 400
    message = classify(noisy).message
    assert "\n" not in message and "\t" not in message and len(message) <= 200


def test_the_outcome_detail_holds_classification_only() -> None:
    detail = classify(SUCCESS_OBSERVED).as_detail()
    assert set(detail) == {"kind", "tool_call_status", "crm_merge_result", "evidence_basis", "reason", "master_record_id",
                           "job_id_hint", "error_code", "message"}
    assert "headers" not in json.dumps(detail)


def test_record_reads_are_classified_by_what_they_prove() -> None:
    found = parse_record_read(read_envelope({"id": "1", "Company": "A"}, {"id": "2"}))
    assert found.kind is ReadKind.FOUND and set(found.records) == {"1", "2"} and found.more_records is False
    assert parse_record_read(read_envelope({"id": "1"}, more_records=True)).more_records is True
    assert parse_record_read(EMPTY_204).kind is ReadKind.EMPTY
    for response in (None, "x", {"status": "failure", "data": {}}, {"status": "success", "data": None}, read_envelope(),
                     read_envelope({"id": "1"}, {"id": "1"}), {"status": "success", "data": {"data": [{"no_id": 1}]}},
                     {"status": "success", "data": {"message": "Something else"}},
                     {"status": "success", "data": {"message": EMPTY_204["data"]["message"], "extra": 1}}):
        assert parse_record_read(response).kind is ReadKind.UNKNOWN, response


def test_field_metadata_is_indexed_by_api_name() -> None:
    parsed = parse_field_metadata({"status": "success", "data": {"fields": [{"api_name": "Company", "data_type": "text"}]}})
    assert parsed == {"Company": {"api_name": "Company", "data_type": "text"}}
    for response in (None, {"status": "success", "data": {}}, {"status": "failure", "data": {"fields": []}},
                     {"status": "success", "data": {"fields": [{"data_type": "text"}]}}):
        assert parse_field_metadata(response) is None
