from __future__ import annotations

import json
import os
import socket
import stat
import urllib.parse
import urllib.request
from dataclasses import replace
from pathlib import Path

import pytest

from zoho_dedupe.crm import CrmRequestNotAllowedError, ZohoSettings
from zoho_dedupe.crm.guard import restrict_transport
from zoho_dedupe.crm.transport import HttpRequest, HttpResponse
from zoho_dedupe.merge import (
    JobStatusReport,
    MergeApproval,
    MergeInputError,
    MergeRejected,
    MergeScheduled,
    MergeSucceeded,
    MergeValidationError,
    NoMergeJobs,
    UnexpectedMergeResponse,
    load_approvals,
    load_labels,
    load_snapshots,
    merge_request,
    parse_job_status_response,
    parse_merge_response,
    prepare_merge,
    required_scope,
    run_dry_run,
    status_request,
    write_report,
)
from zoho_dedupe.merge import spec
from zoho_dedupe.merge.__main__ import main as merge_main
from zoho_dedupe.merge.request import API_VERSION_PATH
from zoho_dedupe.merge.schema import validate

FIXTURES = Path(__file__).parent / "fixtures" / "merge"
LABELS = load_labels(FIXTURES / "consolidated_labels.csv")
SNAPSHOTS = load_snapshots(FIXTURES / "snapshot.json")
MASTER, CHILD = "9000000000000000002", "9000000000000000001"


def approval(**overrides) -> MergeApproval:
    base = dict(pair_id="pair-synth-001", master_record_id=MASTER, child_record_ids=[CHILD],
                master_module="Leads", child_module="Leads", replace_fields=["Company"],
                approved=True, approved_by="Synthetic Reviewer", approved_at="2026-12-18T10:30:00+05:30")
    base.update(overrides)
    return MergeApproval(**base)


def codes(approval_: MergeApproval, labels=LABELS, snapshots=SNAPSHOTS) -> set[str]:
    with pytest.raises(MergeValidationError) as exc:
        prepare_merge(labels, approval_, snapshots)
    return {i.code for i in exc.value.issues}


# ------------------------------------------------------------ valid selection --
def test_valid_master_and_child_selection_builds_a_plan() -> None:
    plan = prepare_merge(LABELS, approval(), SNAPSHOTS)

    assert (plan.master_record_id, plan.child_record_id, plan.module) == (MASTER, CHILD, "Leads")
    assert plan.replace_fields == ("Company",)
    assert "Company" not in plan.retained_fields and "First_Name" in plan.retained_fields


def test_either_record_of_the_pair_may_be_master_only_when_explicitly_selected() -> None:
    swapped = prepare_merge(LABELS, approval(master_record_id=CHILD, child_record_ids=[MASTER]), SNAPSHOTS)

    assert (swapped.master_record_id, swapped.child_record_id) == (CHILD, MASTER)


def test_master_is_never_inferred_from_order_or_score() -> None:
    # The labelled pair lists CHILD first and has an engine score, but selection must still be explicit.
    assert LABELS["pair-synth-001"].left_record_id == CHILD
    assert "MASTER_NOT_SELECTED" in codes(approval(master_record_id=None))
    assert "MASTER_NOT_SELECTED" in codes(approval(master_record_id=""))


# --------------------------------------------------------- rejected selections --
def test_same_record_as_master_and_child_is_rejected() -> None:
    assert "SAME_RECORD" in codes(approval(master_record_id=MASTER, child_record_ids=[MASTER]))


def test_more_than_one_child_is_rejected() -> None:
    assert "MULTIPLE_CHILDREN_UNSUPPORTED" in codes(approval(child_record_ids=[CHILD, "9000000000000000009"]))


def test_missing_or_empty_child_is_rejected() -> None:
    assert "CHILD_NOT_SELECTED" in codes(approval(child_record_ids=[]))
    assert "CHILD_NOT_SELECTED" in codes(approval(child_record_ids=CHILD))  # a bare string, not a list


def test_records_outside_the_labelled_pair_are_rejected() -> None:
    assert "MASTER_NOT_IN_PAIR" in codes(approval(master_record_id="9000000000000000007"))
    assert "CHILD_NOT_IN_PAIR" in codes(approval(child_record_ids=["9000000000000000007"]))


def test_duplicate_and_malformed_record_ids_are_rejected() -> None:
    assert "DUPLICATE_RECORD_IDS" in codes(approval(child_record_ids=[CHILD, CHILD]))
    for bad in ("12 34", "12a", "", "-1", "1.5", CHILD + "\n", "9" * 51, 9000000000000000001, None):
        found = codes(approval(child_record_ids=[bad]))
        assert found & {"MALFORMED_RECORD_ID", "CHILD_NOT_SELECTED"}, repr(bad)
    assert "MALFORMED_RECORD_ID" in codes(approval(master_record_id="abc"))


def test_invalid_module_is_rejected() -> None:
    assert "INVALID_MODULE" in codes(approval(master_module="Widgets", child_module="Widgets"))
    assert "INVALID_MODULE" in codes(approval(master_module="leads", child_module="leads"))
    assert "MODULE_NOT_SPECIFIED" in codes(approval(master_module=None))


def test_records_from_different_modules_are_rejected() -> None:
    assert "MODULE_MISMATCH" in codes(approval(master_module="Leads", child_module="Contacts"))


def test_invalid_field_selection_is_rejected() -> None:
    assert "UNKNOWN_FIELD" in codes(approval(replace_fields=["No_Such_Field"]))
    assert "DUPLICATE_FIELD" in codes(approval(replace_fields=["Company", "Company"]))
    assert "INVALID_FIELD_SELECTION" in codes(approval(replace_fields="Company"))
    for bad in ("", "1Company", "Comp any", "Company;drop", 5, {"api_name": "Company", "_data": None}):
        assert "INVALID_FIELD_SELECTION" in codes(approval(replace_fields=[bad])), repr(bad)
    assert "TOO_MANY_FIELDS" in codes(approval(replace_fields=[f"F{i}" for i in range(101)]))


def test_not_duplicate_and_insufficient_information_pairs_are_rejected() -> None:
    nd = approval(pair_id="pair-synth-002", master_record_id="9000000000000000004",
                  child_record_ids=["9000000000000000003"])
    ii = approval(pair_id="pair-synth-003", master_record_id="9000000000000000006",
                  child_record_ids=["9000000000000000005"])

    assert "NOT_DUPLICATE_REJECTED" in codes(nd)
    assert "INSUFFICIENT_INFORMATION_REJECTED" in codes(ii)
    assert "LABEL_NOT_FOUND" in codes(approval(pair_id="pair-does-not-exist"))
    assert "LABEL_NOT_FOUND" in codes(approval(pair_id=None))


def test_missing_explicit_approval_is_rejected_whatever_the_label_source() -> None:
    for value in (None, False, "true", "yes", 1):
        assert "APPROVAL_MISSING" in codes(approval(approved=value)), repr(value)
    # A DUPLICATE label from either source is not authorisation on its own.
    for pair in ("pair-synth-001", "pair-synth-004"):
        assert LABELS[pair].human_decision == "DUPLICATE"
    blank = MergeApproval(pair_id="pair-synth-004", master_record_id="9000000000000000007",
                          child_record_ids=["9000000000000000008"], master_module="Leads", child_module="Leads")
    assert {"APPROVAL_MISSING", "APPROVAL_INCOMPLETE"} <= codes(blank)


def test_incomplete_approval_details_are_rejected() -> None:
    assert "APPROVAL_INCOMPLETE" in codes(approval(approved_by="  "))
    assert "APPROVAL_INCOMPLETE" in codes(approval(approved_at="yesterday"))
    assert "APPROVAL_INCOMPLETE" in codes(approval(approved_at="2026-12-18T10:30:00"))  # no time zone


def test_all_problems_are_reported_together() -> None:
    found = codes(approval(approved=False, master_record_id=None, master_module="Widgets",
                           replace_fields=["Nope"]))

    assert {"APPROVAL_MISSING", "MASTER_NOT_SELECTED", "INVALID_MODULE", "UNKNOWN_FIELD"} <= found
    many = codes(approval(child_record_ids=[CHILD, CHILD]))
    assert {"MULTIPLE_CHILDREN_UNSUPPORTED", "DUPLICATE_RECORD_IDS"} <= many


def test_missing_snapshot_blocks_the_preview() -> None:
    assert "SNAPSHOT_MISSING" in codes(approval(), snapshots={MASTER: SNAPSHOTS[MASTER]})


def test_module_specific_field_constraints() -> None:
    deals = {r: {"Stage": "a", "Closing_Date": "b", "Probability": "c", "Expected_Revenue": "d", "Deal_Name": "e"}
             for r in (MASTER, CHILD)}
    for name in ("Stage", "Closing_Date", "Probability", "Expected_Revenue"):
        assert "MODULE_FIELD_NOT_ALLOWED" in codes(
            approval(master_module="Deals", child_module="Deals", replace_fields=[name]), snapshots=deals)
    assert prepare_merge(LABELS, approval(master_module="Deals", child_module="Deals", replace_fields=["Deal_Name"]), deals)

    contacts = {r: {"Reporting_To": "a", "Account_Name": "b", "Email": "c"} for r in (MASTER, CHILD)}
    kw = dict(master_module="Contacts", child_module="Contacts")
    assert "REPORTING_TO_ACCOUNT_MISMATCH" in codes(approval(replace_fields=["Reporting_To"], **kw), snapshots=contacts)
    assert "REPORTING_TO_ACCOUNT_MISMATCH" in codes(approval(replace_fields=["Account_Name"], **kw), snapshots=contacts)
    assert prepare_merge(LABELS, approval(replace_fields=["Reporting_To", "Account_Name"], **kw), contacts)


# -------------------------------------------------------- request construction --
def test_correct_request_body_is_generated_exactly() -> None:
    plan = prepare_merge(LABELS, approval(replace_fields=["Company", "Phone"]), SNAPSHOTS)

    assert plan.request.body == {"merge": [{"data": [{"id": CHILD, "_fields": [
        {"api_name": "Company"}, {"api_name": "Phone"}]}]}]}
    assert plan.request.method == "POST" and plan.request.query == ()
    assert list(plan.request.body) == ["merge"] and len(plan.request.body["merge"]) == 1
    assert len(plan.request.body["merge"][0]["data"]) == 1
    assert "master_record_fields" not in plan.request.body["merge"][0]  # file fields are not supported


def test_empty_selection_preserves_the_masters_values() -> None:
    for selection in ([], None):
        plan = prepare_merge(LABELS, approval(replace_fields=selection), SNAPSHOTS)

        assert plan.request.body == {"merge": [{"data": [{"id": CHILD}]}]}
        assert plan.replace_fields == () and set(plan.retained_fields) == set(SNAPSHOTS[MASTER])
        assert any("No replacement fields selected" in w for w in plan.warnings)


def test_correct_endpoint_construction() -> None:
    plan = prepare_merge(LABELS, approval(), SNAPSHOTS)

    assert plan.request.path == f"/crm/v8/Leads/{MASTER}/actions/merge"
    assert plan.request.url("com") == f"https://www.zohoapis.com{plan.request.path}"
    assert plan.request.url("in") == f"https://www.zohoapis.in{plan.request.path}"
    assert plan.request.url(None) is None
    assert API_VERSION_PATH == urllib.parse.urlsplit(
        ZohoSettings("id", "secret", "refresh", "com").api_base_url).path
    with pytest.raises(MergeInputError):
        plan.request.url("nowhere")


def test_endpoint_rejects_bad_path_parameters() -> None:
    for module, master in (("Widgets", MASTER), ("Leads", "12x"), ("Leads", MASTER + "\n"), ("../Leads", MASTER)):
        with pytest.raises(MergeValidationError):
            merge_request(module, master, CHILD)


def test_request_is_validated_against_the_specification_schema() -> None:
    good = {"merge": [{"data": [{"id": CHILD}]}]}
    assert validate(good, spec.REQUEST_BODY_SCHEMA) == []
    two_children = {"merge": [{"data": [{"id": "1"}, {"id": "2"}]}]}
    assert validate(two_children, spec.REQUEST_BODY_SCHEMA) == []          # the API allows two...
    for bad, fragment in (
        ({"merge": [{"data": [{"id": "1"}]}] * 2}, "more than 1 items"),     # merge: exactly one object
        ({"merge": [{"data": [{"id": "1"}, {"id": "2"}, {"id": "3"}]}]}, "more than 2 items"),
        ({"merge": [{"data": []}]}, "fewer than 1"),
        ({"merge": [{"data": [{"id": "12\n"}]}]}, "pattern"),
        ({"merge": [{"data": [{"id": "1", "extra": 1}]}]}, "not allowed"),
        ({"merge": [{"data": [{"id": "1", "_fields": [{"name": "x"}]}]}]}, "required"),
        ({"merge": [{}]}, "required"),
        ({}, "required"),
        ({"merge": [{"data": [{"id": "1"}]}], "other": 1}, "not allowed"),
    ):
        assert any(fragment in i.message for i in validate(bad, spec.REQUEST_BODY_SCHEMA)), bad
    # ...but this layer deliberately supports one child only.
    assert "MULTIPLE_CHILDREN_UNSUPPORTED" in codes(approval(child_record_ids=[CHILD, "9000000000000000009"]))


def test_spec_is_the_published_find_and_merge_specification() -> None:
    assert spec.SPEC_PROVENANCE["path"] == "v8.0/find_and_merge/find_and_merge.yaml"
    assert spec.SPEC_PROVENANCE["commit"] and len(spec.SPEC_PROVENANCE["sha256"]) == 64
    assert set(spec.MODULE_ENUM) == {"Accounts", "Contacts", "Leads", "Deals", "Cases", "Campaigns"}
    assert "ZohoCRM.modules.leads.WRITE" in spec.POST_SCOPES
    assert "ZohoCRM.modules.leads.ALL" in spec.POST_SCOPES
    assert "ZohoCRM.modules.leads.READ" in spec.GET_SCOPES
    assert "ZohoCRM.modules.leads.ALL" in spec.GET_SCOPES
    assert not any(scope.endswith(".CREATE") for scope in spec.POST_SCOPES)


def test_required_scopes_are_reported_separately_and_never_invented() -> None:
    assert required_scope("Leads", "POST") == "ZohoCRM.modules.leads.WRITE"
    assert required_scope("Leads", "GET") == "ZohoCRM.modules.leads.READ"
    assert required_scope("Deals", "POST") == "ZohoCRM.modules.potentials.WRITE"
    assert required_scope("Cases", "POST") is None and required_scope("Campaigns", "GET") is None
    plan = prepare_merge(LABELS, approval(), SNAPSHOTS)
    assert (plan.required_scope_post, plan.required_scope_get) == (
        "ZohoCRM.modules.leads.WRITE", "ZohoCRM.modules.leads.READ")
    plan_dict = plan.as_dict()
    assert plan_dict["oauth_scope_alternatives"] == {
        "merge_post": ["ZohoCRM.modules.leads.WRITE", "ZohoCRM.modules.leads.ALL"],
        "status_get": ["ZohoCRM.modules.leads.READ", "ZohoCRM.modules.leads.ALL"],
    }


# ------------------------------------------------------------- field preview ---
def test_preview_shows_replacements_and_retained_values() -> None:
    plan = prepare_merge(LABELS, approval(replace_fields=["Company", "Mobile"]), SNAPSHOTS)
    rows = {f.field: f for f in plan.fields}

    assert rows["Company"].selected and rows["Company"].outcome == "REPLACE_WITH_CHILD"
    assert (rows["Company"].master_value, rows["Company"].child_value) == ("Example Works Inc", "Example Works")
    assert rows["Email"].outcome == "KEEP_MASTER" and not rows["Email"].selected
    assert "child value is empty" in rows["Mobile"].note        # would blank the master's Mobile
    assert set(plan.replace_fields) == {"Company", "Mobile"}
    assert not set(plan.replace_fields) & set(plan.retained_fields)


def test_child_values_are_never_copied_unless_selected() -> None:
    plan = prepare_merge(LABELS, approval(replace_fields=["Company"]), SNAPSHOTS)

    body_fields = [f["api_name"] for f in plan.request.body["merge"][0]["data"][0]["_fields"]]
    assert body_fields == ["Company"]
    assert len(plan.retained_fields) == len(SNAPSHOTS[MASTER]) - 1


def test_labels_and_their_sources_are_flagged_as_not_authorisation() -> None:
    plan = prepare_merge(LABELS, approval(), SNAPSHOTS)

    assert any("does not authorise a merge" in w for w in plan.warnings)
    assert plan.label.label_source == "simulated_owner_instruction"


# ------------------------------------------------------------------ dry run ----
class _NoNetwork:
    calls = 0


@pytest.fixture
def no_network(monkeypatch):
    def boom(*args, **kwargs):
        _NoNetwork.calls += 1
        raise AssertionError("the dry run attempted a network operation")
    _NoNetwork.calls = 0
    monkeypatch.setattr(socket.socket, "connect", boom)
    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(socket, "getaddrinfo", boom)
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", boom)
    return _NoNetwork


def test_dry_run_makes_no_network_calls_and_reports_it(no_network, tmp_path) -> None:
    report = run_dry_run(LABELS, [approval()], SNAPSHOTS, data_center="com")
    write_report(report, tmp_path / "r")

    assert no_network.calls == 0
    assert report["mode"] == "DRY_RUN_ONLY"
    assert (report["executed"], report["network_calls"], report["crm_modified"], report["credentials_used"]) == (
        False, 0, False, False)
    assert report["result"]["status"] == "VALID"


def test_rejected_dry_run_explains_every_error_and_builds_no_request(no_network) -> None:
    report = run_dry_run(LABELS, [approval(approved=False, master_record_id=None)], SNAPSHOTS)

    result = report["result"]
    assert result["status"] == "REJECTED" and result["plan"] is None
    assert {i["code"] for i in result["issues"]} >= {"APPROVAL_MISSING", "MASTER_NOT_SELECTED"}
    assert all(i["message"] for i in result["issues"])


def test_exactly_one_approval_is_allowed_per_run_and_bulk_is_rejected() -> None:
    with pytest.raises(MergeInputError, match="exactly one"):
        run_dry_run(LABELS, [], SNAPSHOTS)
    with pytest.raises(MergeInputError, match="exactly one"):
        run_dry_run(LABELS, [approval(), approval()], SNAPSHOTS)
    one = {"pair_id": "x"}
    from zoho_dedupe.merge.inputs import approvals_from_object
    with pytest.raises(MergeInputError, match="bulk"):
        approvals_from_object({"approvals": [one, one]})
    with pytest.raises(MergeInputError, match="unknown keys"):
        approvals_from_object({"approvals": [{"pair_id": "x", "auto_select_master": True}]})


def test_report_is_private_never_overwritten_and_can_omit_values(tmp_path) -> None:
    full = run_dry_run(LABELS, [approval()], SNAPSHOTS)
    redacted = run_dry_run(LABELS, [approval()], SNAPSHOTS, include_values=False)

    path = write_report(full, tmp_path / "out")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    with pytest.raises(MergeInputError, match="overwrite"):
        write_report(full, tmp_path / "out")
    assert "alex@example.test" in path.read_text(encoding="utf-8")
    red = json.dumps(redacted)
    assert "example.test" not in red and "Example Works" not in red and redacted["contains_personal_data"] is False
    assert redacted["result"]["plan"]["fields_replaced_from_child"] == ["Company"]


def test_report_contains_no_credentials_or_tokens(tmp_path) -> None:
    text = json.dumps(run_dry_run(LABELS, [approval()], SNAPSHOTS)).lower()

    for word in ("access_token", "refresh_token", "client_secret", "authorization", "zoho-oauthtoken"):
        assert word not in text


def test_report_lists_future_scopes_and_unverified_preconditions() -> None:
    report = run_dry_run(LABELS, [approval()], SNAPSHOTS)

    assert "ZohoCRM.modules.leads.WRITE" in report["future_live_oauth_scopes"]["merge_post"]
    assert "ZohoCRM.modules.leads.ALL" in report["future_live_oauth_scopes"]["merge_post"]
    assert not any(scope.endswith(".CREATE") for scope in report["future_live_oauth_scopes"]["merge_post"])
    assert "ZohoCRM.modules.leads.READ" in report["future_live_oauth_scopes"]["status_get"]
    assert any("locked" in p for p in report["preconditions_not_verified"])
    assert any("1000" in p for p in report["preconditions_not_verified"])


def test_cli_dry_run_end_to_end_prints_no_values_and_exits_cleanly(tmp_path, capsys, no_network) -> None:
    code = merge_main(["--labels", str(FIXTURES / "consolidated_labels.csv"),
                       "--approval", str(FIXTURES / "approval_valid.json"),
                       "--snapshot", str(FIXTURES / "snapshot.json"),
                       "--report-dir", str(tmp_path / "rep"), "--data-center", "com"])

    out = capsys.readouterr().out
    assert code == 0 and no_network.calls == 0
    assert "DRY RUN ONLY" in out and f"POST /crm/v8/Leads/{MASTER}/actions/merge" in out
    assert '"api_name": "Company"' in out and "REPLACE_WITH_CHILD" in out and "KEEP_MASTER" in out
    for value in ("alex@example.test", "Example Works", "Springfield"):
        assert value not in out
    assert len(list((tmp_path / "rep").glob("dry_run_*.json"))) == 1


def test_cli_returns_error_codes_for_rejections_and_bad_input(tmp_path, capsys) -> None:
    bad = tmp_path / "approval.json"
    bad.write_text(json.dumps({"approvals": [{"pair_id": "pair-synth-002", "master_record_id": "9000000000000000004",
                                              "child_record_ids": ["9000000000000000003"], "master_module": "Leads",
                                              "child_module": "Leads", "approved": True, "approved_by": "x",
                                              "approved_at": "2026-12-18T10:30:00+05:30"}]}), encoding="utf-8")
    args = ["--labels", str(FIXTURES / "consolidated_labels.csv"), "--snapshot", str(FIXTURES / "snapshot.json")]

    assert merge_main([*args, "--approval", str(bad), "--report-dir", str(tmp_path / "r")]) == 2
    assert "NOT_DUPLICATE_REJECTED" in capsys.readouterr().out
    assert merge_main([*args, "--approval", str(tmp_path / "missing.json"), "--report-dir", str(tmp_path / "r2")]) == 1


# ----------------------------------------------------------- response design ---
def test_success_response_is_parsed() -> None:
    parsed = parse_merge_response(201, {"merge": [{"code": "SUCCESS", "details": {"id": "111111000000116112"},
                                                   "message": "The records has been merged successfully",
                                                   "status": "success"}]})
    assert parsed == MergeSucceeded("111111000000116112", "The records has been merged successfully")


def test_scheduled_response_carries_the_job_id() -> None:
    parsed = parse_merge_response(201, {"merge": [{"code": "SCHEDULED", "details": {"job_id": "1234567890"},
                                                   "message": "scheduled", "status": "success"}]})
    assert isinstance(parsed, MergeScheduled) and parsed.job_id == "1234567890"


def test_error_responses_are_parsed_and_sanitised() -> None:
    top = parse_merge_response(400, {"code": "INVALID_MODULE", "details": {"resource_path_index": 0},
                                     "message": "the module name given seems to be invalid\n" + "x" * 400,
                                     "status": "error"})
    assert isinstance(top, MergeRejected) and top.code == "INVALID_MODULE"
    assert "\n" not in top.message and len(top.message) <= 200
    per_op = parse_merge_response(400, {"merge": [{"code": "DUPLICATE_DATA", "message": "dup", "status": "error",
                                                   "details": {"api_name": "id", "json_path": "$.merge[0].data[0].id"}}]})
    assert per_op.code == "DUPLICATE_DATA" and per_op.operation_errors[0].api_name == "id"
    assert per_op.operation_errors[0].json_path == "$.merge[0].data[0].id"


def test_unexpected_responses_are_surfaced_not_guessed() -> None:
    for status, body in ((201, {"merge": [{"code": "WHATEVER"}]}), (201, {}), (400, {"nonsense": True}),
                         (500, None), (401, {"code": "INVALID_TOKEN"}), (429, None)):
        with pytest.raises(UnexpectedMergeResponse):
            parse_merge_response(status, body)


def test_job_status_responses_cover_every_state() -> None:
    for state, terminal in (("SCHEDULED", False), ("RUNNING", False), ("COMPLETED", True), ("FAILURE", True)):
        report = parse_job_status_response(200, {"merge": [{"job_id": "1234567890", "status": state}]})
        assert isinstance(report, JobStatusReport) and report.find("1234567890").terminal is terminal
    assert parse_job_status_response(204, None) == NoMergeJobs()
    assert parse_job_status_response(200, {"merge": []}).find("1") is None
    rejected = parse_job_status_response(400, {"code": "INVALID_DATA", "details": {"resource_path_index": 1},
                                               "message": "Master record is not found", "status": "error"})
    assert isinstance(rejected, MergeRejected)
    with pytest.raises(UnexpectedMergeResponse):
        parse_job_status_response(200, {"merge": [{"job_id": "1", "status": "exploded"}]})
    for state in ("running", "completed", "failed"):
        with pytest.raises(UnexpectedMergeResponse):
            parse_job_status_response(200, {"merge": [{"job_id": "1", "status": state}]})


def test_status_request_design() -> None:
    plain = status_request("Leads", MASTER)
    with_job = status_request("Leads", MASTER, "1234567890")

    assert (plain.method, plain.path, plain.query, plain.body) == ("GET", f"/crm/v8/Leads/{MASTER}/actions/merge", (), None)
    assert with_job.query == (("job_id", "1234567890"),)
    assert with_job.url("com").endswith("/actions/merge?job_id=1234567890")
    for bad_job in ("abc", "1\n", "9" * 51):
        with pytest.raises(MergeValidationError):
            status_request("Leads", MASTER, bad_job)
    with pytest.raises(MergeValidationError):
        status_request("Widgets", MASTER)


# ------------------------------------------------ guard and isolation intact ----
GUARD_SETTINGS = ZohoSettings("id", "secret", "refresh", "com")


class _Recorder:
    def __init__(self) -> None:
        self.requests: list[HttpRequest] = []

    def __call__(self, request: HttpRequest) -> HttpResponse:
        self.requests.append(request)
        return HttpResponse(204, {}, b"")


def test_existing_request_guard_still_blocks_merge_requests() -> None:
    plan = prepare_merge(LABELS, approval(), SNAPSHOTS)
    inner = _Recorder()
    guarded = restrict_transport(inner, GUARD_SETTINGS)
    merge_url = plan.request.url("com")
    status_url = plan.status_check.url("com")

    for blocked in (
        HttpRequest("POST", merge_url, {}, json.dumps(plan.request.body).encode()),
        HttpRequest("POST", merge_url + "?feature=web_record_approval", {}, b"{}"),
        HttpRequest("GET", merge_url),
        HttpRequest("GET", status_url),
        HttpRequest("GET", status_url + "?job_id=1234567890"),
        HttpRequest("PUT", merge_url, {}, b"{}"),
        HttpRequest("DELETE", merge_url),
    ):
        with pytest.raises(CrmRequestNotAllowedError):
            guarded(blocked)
    assert inner.requests == []


def test_existing_request_guard_still_allows_only_its_original_two_shapes() -> None:
    inner = _Recorder()
    guarded = restrict_transport(inner, GUARD_SETTINGS)

    guarded(HttpRequest("GET", "https://www.zohoapis.com/crm/v8/Leads?fields=Email&per_page=20&page=1"))
    guarded(HttpRequest("POST", GUARD_SETTINGS.token_url, {}, b"grant_type=refresh_token"))

    assert [r.method for r in inner.requests] == ["GET", "POST"]


def test_merge_package_has_no_network_or_credential_code() -> None:
    import zoho_dedupe.merge as pkg

    forbidden = ("urlopen", "HttpRequest(", "restrict_transport", "urllib_transport", "TokenProvider",
                 "ZohoSettings", "from_env", "refresh_token", "client_secret", "Authorization", "http.client", "socket")
    for path in Path(pkg.__file__).parent.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        for word in forbidden:
            assert word not in text.replace("credentials_used", ""), f"{path.name} mentions {word}"


def test_label_loader_rejects_bad_files(tmp_path) -> None:
    header = "pair_id,left_record_id,right_record_id,engine_classification,engine_score,human_decision,label_source,reviewer_comments\n"
    for name, content in (
        ("dup.csv", header + "p1,1,2,E,1,DUPLICATE,s,\np1,3,4,E,1,DUPLICATE,s,\n"),
        ("bad.csv", header + "p1,1,2,E,1,MAYBE,s,\n"),
        ("cols.csv", "pair_id,human_decision\np1,DUPLICATE\n"),
        ("empty.csv", header),
    ):
        path = tmp_path / name
        path.write_text(content, encoding="utf-8")
        with pytest.raises(MergeInputError):
            load_labels(path)
    with pytest.raises(MergeInputError):
        load_labels(tmp_path / "nope.csv")
