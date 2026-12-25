"""The execution command line end to end, with mocked MCP results and fixture records (no CRM, no network)."""

from __future__ import annotations

import csv
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from merge_exec_support import (
    LABELS_PATH,
    SNAPSHOT_PATH,
    SNAPSHOTS,
    full_record,
    operation,
    post_merge_evidence,
    preflight_evidence,
    read_envelope,
    row_001,
    row_004,
    success_response,
)
from test_merge import no_network  # noqa: F401  (fixture: any network attempt fails the test)

from zoho_dedupe.merge.approval_csv import TEMPLATE_COLUMNS
from zoho_dedupe.merge.bulk_plan import plan_from_files, write_manifest
from zoho_dedupe.merge.execution_checks import Check, Decision
from zoho_dedupe.merge.execution_cli import build_preview, main
from zoho_dedupe.merge.execution_journal import ExecutionJournal


def now() -> datetime:
    return datetime.now(timezone.utc).astimezone()


@pytest.fixture
def env(tmp_path, capsys):
    approval = tmp_path / "approval.csv"
    with approval.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=TEMPLATE_COLUMNS)
        writer.writeheader()
        writer.writerows([row_001(), row_004(fields="Nickname")])  # op-0001 PLANNED, op-0002 BLOCKED
    manifest = plan_from_files(LABELS_PATH, approval, SNAPSHOT_PATH, created_at="2026-12-21T07:00:00+05:30")
    manifest_path = write_manifest(manifest, tmp_path / "plan" / "manifest.json")
    ns = SimpleNamespace(tmp=tmp_path, manifest=manifest, manifest_path=manifest_path, journal=tmp_path / "run" / "journal.jsonl",
                         op=operation(manifest), capsys=capsys)

    def run(*args: str) -> tuple[int, str]:
        capsys.readouterr()
        code = main([args[0], "--manifest", str(manifest_path), "--journal", str(ns.journal), *args[1:]])
        out, err = capsys.readouterr()
        return code, out + ("\n" + err if err else "")

    def save(name: str, data) -> Path:
        path = tmp_path / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def synthetic_preflight(operation_id: str = "op-0001") -> None:
        op = next(item for item in manifest["operations"] if item["operation_id"] == operation_id)
        decision = Decision("PREFLIGHT", (Check("synthetic CLI state-machine setup", "PASS"),), now().isoformat(),
                            op["snapshot_fingerprint"], op["snapshot_fingerprint"])
        journal_instance = ExecutionJournal.open(ns.journal, manifest)
        journal_instance.record_preflight(operation_id, decision)

    ns.run, ns.save, ns.synthetic_preflight = run, save, synthetic_preflight
    return ns


def head(output: str) -> str:
    return next(line for line in output.splitlines() if line.startswith("head: ")).split()[1]


def drive_to_begin(env) -> str:
    snapshot = ["--snapshot", str(SNAPSHOT_PATH)]
    assert env.run("init")[0] == 0
    env.synthetic_preflight()
    assert env.run("preview", "--operation", "op-0001", *snapshot)[0] == 0
    assert env.run("confirm", "--operation", "op-0001", "--request-sha256", env.op["request_sha256"], "--confirmed-by", "Synthetic Reviewer")[0] == 0
    code, output = env.run("begin", "--operation", "op-0001", "--request-sha256", env.op["request_sha256"])
    assert code == 0
    return output


def test_one_synthetic_operation_goes_all_the_way_to_succeeded_verified(env, no_network) -> None:
    snapshot = ["--snapshot", str(SNAPSHOT_PATH)]
    code, out = env.run("init")
    assert code == 0 and env.manifest["manifest_sha256"] in out and "Nothing was sent to the CRM" in out
    code, out = env.run("status")
    assert "op-0001  PLANNED" in out and "op-0002  BLOCKED" in out

    code, out = env.run("preflight", "--operation", "op-0001", *snapshot, "--evidence",
                        str(env.save("pre.json", preflight_evidence(env.op, at=now()))))
    # With the new policy, complete inspection of 5 known related lists passes even though coverage is INCOMPLETE
    assert code == 0 and "preflight PASSED" in out
    assert "[INCOMPLETE] related_list_coverage" in out
    assert "Only Notes, Attachments, Tasks, Events and Calls" in out
    assert "informational" in out.lower()

    code, out = env.run("preview", "--operation", "op-0001", *snapshot)
    assert code == 0
    for expected in ("Module: Leads", f"Master record (kept): {env.op['master_record_id']}",
                     f"Child record (DELETED by the merge): {env.op['child_record_id']}", "Fields copied from the child: Company",
                     "Fields retained from the master: First_Name, Last_Name", "ZohoCRM_mergeRecords",
                     f"Request SHA-256: {env.op['request_sha256']}", "A bulk approval is not a confirmation"):
        assert expected in out
    assert "Company, " not in out.split("retained from the master:")[1].splitlines()[0]
    assert "Example Works" not in out and "alex@example.test" not in out

    code, out = env.run("confirm", "--operation", "op-0001", "--request-sha256", env.op["request_sha256"], "--confirmed-by", "Synthetic Reviewer")
    assert code == 0
    code, out = env.run("begin", "--operation", "op-0001", "--request-sha256", env.op["request_sha256"])
    assert code == 0 and "exactly once" in out and "never retry" in out
    printed = json.loads(out[out.index("{"): out.rindex("}") + 1])
    assert printed == env.op["mcp_arguments"]

    response = env.save("response.json", success_response(env.op["master_record_id"]))
    code, out = env.run("record-response", "--operation", "op-0001", "--response", str(response))
    assert code == 0 and "MERGE_SUCCEEDED" in out and "basis: OBSERVED_MCP_RESPONSE" in out
    assert "SUCCEEDED_VERIFIED" not in env.run("status")[1]

    post = env.save("post.json", post_merge_evidence(env.op, at=now()))
    code, out = env.run("verify", "--operation", "op-0001", *snapshot, "--evidence", str(post))
    assert code == 0 and "op-0001: SUCCEEDED_VERIFIED" in out and "child_absent" in out
    assert "op-0001  SUCCEEDED_VERIFIED" in env.run("status")[1]
    assert no_network.calls == 0

    text = env.journal.read_text(encoding="utf-8")
    assert "Example Works" not in text and "http" not in text
    assert [json.loads(line).get("to_state") for line in text.splitlines()[1:]] == [
        "PREFLIGHT_PASSED", "AWAITING_CONFIRMATION", "CONFIRMED", "INVOKING", None, "SUCCEEDED_VERIFIED"]



def test_a_changed_record_fails_the_preflight_and_blocks_the_preview(env) -> None:
    env.run("init")
    changed = preflight_evidence(env.op, at=now(), record_reads=[read_envelope(
        full_record(env.op["master_record_id"]), full_record(env.op["child_record_id"], {"Company": "Edited Co"}))])
    code, out = env.run("preflight", "--operation", "op-0001", "--snapshot", str(SNAPSHOT_PATH), "--evidence", str(env.save("pre.json", changed)))
    assert code == 2 and "FAILED - the operation is blocked" in out and "[FAIL      ] fresh_values_match_snapshot" in out
    assert "Edited Co" not in out
    assert env.run("preview", "--operation", "op-0001", "--snapshot", str(SNAPSHOT_PATH))[0] == 2
    assert "op-0001  PREFLIGHT_FAILED" in env.run("status")[1]


def test_the_confirmation_must_name_the_planned_request_hash(env) -> None:
    env.run("init")
    env.run("preflight", "--operation", "op-0001", "--snapshot", str(SNAPSHOT_PATH),
            "--evidence", str(env.save("pre.json", preflight_evidence(env.op, at=now()))))
    env.synthetic_preflight()
    env.run("preview", "--operation", "op-0001", "--snapshot", str(SNAPSHOT_PATH))
    assert env.run("confirm", "--operation", "op-0001", "--request-sha256", "0" * 64, "--confirmed-by", "R")[0] == 2
    assert env.run("begin", "--operation", "op-0001", "--request-sha256", env.op["request_sha256"])[0] == 2  # not confirmed yet


def test_a_blocked_operation_cannot_enter_the_workflow(env) -> None:
    env.run("init")
    for command in (("skip", "--operation", "op-0002", "--reason", "x"), ("cancel", "--operation", "op-0002", "--reason", "x"),
                    ("begin", "--operation", "op-0002", "--request-sha256", "0" * 64)):
        assert env.run(*command)[0] == 2
    assert env.run("preflight", "--operation", "op-0002", "--snapshot", str(SNAPSHOT_PATH),
                   "--evidence", str(env.save("pre.json", {})))[0] == 2


def test_an_interrupted_invocation_is_recovered_as_uncertain_and_cannot_be_retried(env) -> None:
    drive_to_begin(env)
    code, out = env.run("recover")
    assert code == 0 and "op-0001" in out and "never invoked again" in out
    assert "op-0001  UNCERTAIN" in env.run("status")[1] and "investigate" in env.run("status")[1]
    assert env.run("begin", "--operation", "op-0001", "--request-sha256", env.op["request_sha256"])[0] == 2
    code, out = env.run("record-response", "--operation", "op-0001", "--no-response")
    assert code == 2  # nothing is INVOKING any more
    assert env.run("recover")[1].startswith("Recovered as UNCERTAIN (never invoked again): none")


def test_a_timeout_is_uncertain_and_only_conclusive_reads_resolve_it(env) -> None:
    drive_to_begin(env)
    code, out = env.run("record-response", "--operation", "op-0001", "--no-response")
    assert code == 0 and "UNKNOWN (tool call: missing" in out and "Do not retry" in out
    code, out = env.run("verify", "--operation", "op-0001", "--snapshot", str(SNAPSHOT_PATH))
    assert code == 2 and "op-0001: UNCERTAIN" in out
    assert env.run("verify", "--operation", "op-0001", "--snapshot", str(SNAPSHOT_PATH))[0] == 1  # needs --evidence
    still_there = env.save("post.json", post_merge_evidence(env.op, at=now(), child_present=True))
    assert env.run("verify", "--operation", "op-0001", "--snapshot", str(SNAPSHOT_PATH), "--evidence", str(still_there))[0] == 2
    assert "op-0001  UNCERTAIN" in env.run("status")[1]
    gone = env.save("post2.json", post_merge_evidence(env.op, at=now()))
    code, out = env.run("verify", "--operation", "op-0001", "--snapshot", str(SNAPSHOT_PATH), "--evidence", str(gone))
    assert code == 0 and "op-0001: SUCCEEDED_VERIFIED" in out


def test_an_unrecognised_or_mismatching_response_is_never_treated_as_success(env) -> None:
    drive_to_begin(env)
    wrong_master = env.save("response.json", success_response("9000000000000000099"))
    code, out = env.run("record-response", "--operation", "op-0001", "--response", str(wrong_master))
    assert code == 0 and "UNKNOWN" in out and "MERGE_SUCCEEDED" not in out
    code, out = env.run("verify", "--operation", "op-0001", "--snapshot", str(SNAPSHOT_PATH),
                        "--evidence", str(env.save("post.json", post_merge_evidence(env.op, at=now()))))
    assert code == 2 and "op-0001: UNCERTAIN" in out  # reads were supplied, but the response itself was never a confirmed success
    assert "op-0001  UNCERTAIN" in env.run("status")[1]


def test_a_success_response_with_inconclusive_verification_stays_uncertain(env) -> None:
    drive_to_begin(env)
    env.run("record-response", "--operation", "op-0001", "--response", str(env.save("r.json", success_response(env.op["master_record_id"]))))
    code, _ = env.run("verify", "--operation", "op-0001", "--snapshot", str(SNAPSHOT_PATH))
    assert code == 1  # a success needs --evidence
    still_there = env.save("post.json", post_merge_evidence(env.op, at=now(), child_present=True))
    code, out = env.run("verify", "--operation", "op-0001", "--snapshot", str(SNAPSHOT_PATH), "--evidence", str(still_there))
    assert code == 2 and "op-0001: UNCERTAIN" in out and "[FAIL      ] child_absent" in out


def test_scheduled_merge_status_requires_post_merge_verification_and_never_retries(env) -> None:
    drive_to_begin(env)
    scheduled = {"status": "success", "headers": {}, "data": {"merge": [{
        "code": "SCHEDULED", "details": {"job_id": "9300000000000999999"},
        "message": "scheduled", "status": "success"}]}}
    code, out = env.run("record-response", "--operation", "op-0001", "--response", str(env.save("scheduled.json", scheduled)))
    assert code == 0 and "job_id=9300000000000999999" in out
    code, out = env.run("verify", "--operation", "op-0001", "--snapshot", str(SNAPSHOT_PATH))
    assert code == 2 and "op-0001: SCHEDULED" in out
    status_result = {"status": "success", "headers": {}, "data": {"merge": [{
        "job_id": "9300000000000999999", "status": "COMPLETED"}]}}
    code, out = env.run("record-job-status", "--operation", "op-0001", "--response",
                        str(env.save("job-status.json", status_result)))
    assert code == 0 and "job status COMPLETED" in out and "not verified" in out
    status_text = env.run("status")[1]
    assert "op-0001  SCHEDULED" in status_text and "job_status=COMPLETED" in status_text
    assert env.run("begin", "--operation", "op-0001", "--request-sha256", env.op["request_sha256"])[0] == 2
    post = env.save("post.json", post_merge_evidence(env.op, at=now()))
    code, out = env.run("verify", "--operation", "op-0001", "--snapshot", str(SNAPSHOT_PATH), "--evidence", str(post))
    assert code == 0 and "op-0001: SUCCEEDED_VERIFIED" in out


def test_the_snapshot_must_be_the_one_the_manifest_was_planned_from(env, tmp_path) -> None:
    env.run("init")
    other = tmp_path / "snapshot.json"
    shutil.copy(SNAPSHOT_PATH, other)
    other.write_text(other.read_text(encoding="utf-8").replace("Example Works", "Changed"), encoding="utf-8")
    code, _ = env.run("preflight", "--operation", "op-0001", "--snapshot", str(other),
                      "--evidence", str(env.save("pre.json", preflight_evidence(env.op, at=now()))))
    assert code == 1
    assert env.run("preview", "--operation", "op-0001", "--snapshot", str(other))[0] == 2  # not passed, so refused first


def test_tampering_with_the_manifest_or_the_journal_stops_every_command(env) -> None:
    env.run("init")
    code, out = env.run("status")
    expected_head = head(out)
    assert env.run("status", "--expected-head", expected_head)[0] == 0
    assert env.run("status", "--expected-head", "0" * 64)[0] == 2
    lines = env.journal.read_text(encoding="utf-8")
    env.journal.write_text(lines.replace("PLANNED", "SKIPPED", 1), encoding="utf-8")
    env.journal.chmod(0o600)
    assert env.run("status")[0] == 2
    env.manifest_path.chmod(0o600)
    env.manifest_path.write_text(env.manifest_path.read_text(encoding="utf-8").replace('"Company"', '"Website"', 1), encoding="utf-8")
    code, out = env.run("status")
    assert code == 2 and "MANIFEST_HASH_MISMATCH" in out


def test_init_never_overwrites_an_existing_journal(env) -> None:
    assert env.run("init")[0] == 0
    before = env.journal.read_bytes()
    assert env.run("init")[0] == 2
    assert env.journal.read_bytes() == before


def test_cancel_and_skip_stop_an_operation_without_executing_it(env) -> None:
    env.run("init")
    assert env.run("skip", "--operation", "op-0001", "--reason", "reviewer decided to leave this pair")[0] == 0
    assert "op-0001  SKIPPED" in env.run("status")[1]
    assert env.run("begin", "--operation", "op-0001", "--request-sha256", env.op["request_sha256"])[0] == 2


def test_the_preview_shows_names_ids_tool_arguments_and_hash_but_no_values() -> None:
    manifest_op = {
        "operation_id": "op-0001", "pair_id": "pair-synth-001", "module": "Leads", "master_record_id": "2", "child_record_id": "1",
        "replace_fields": ["Company"], "mcp_tool": "ZohoCRM_mergeRecords", "request_sha256": "a" * 64,
        "mcp_arguments": {"path_variables": {"module": "Leads", "masterRecordId": "2"}, "body": {"merge": []}},
        "dry_run": {
            "warnings": ["child value is empty; replacing may clear the master's value"],
            "required_oauth_scopes": {"merge_post": "ZohoCRM.modules.leads.WRITE",
                                      "status_get": "ZohoCRM.modules.leads.READ"},
            "oauth_scope_alternatives": {
                "merge_post": ["ZohoCRM.modules.leads.WRITE", "ZohoCRM.modules.leads.ALL"],
                "status_get": ["ZohoCRM.modules.leads.READ", "ZohoCRM.modules.leads.ALL"],
            },
        }}
    snapshots = {"2": {"Company": "Secret Co", "Email": "x@example.test"}, "1": {"Company": "Other"}}
    text = build_preview(manifest_op, snapshots)
    assert "Fields retained from the master: Email" in text and "Warnings:\n  - child value is empty" in text
    assert "OAuth scope (merge POST): ZohoCRM.modules.leads.WRITE or ZohoCRM.modules.leads.ALL" in text
    assert "OAuth scope (status GET): ZohoCRM.modules.leads.READ or ZohoCRM.modules.leads.ALL" in text
    assert "Secret Co" not in text and "x@example.test" not in text and "a" * 64 in text


def test_the_cli_exposes_no_way_to_invoke_a_tool_or_retry() -> None:
    import zoho_dedupe.merge.execution_cli as cli
    parser = cli._build_parser()
    commands = set(parser._subparsers._group_actions[0].choices)  # type: ignore[union-attr]
    assert commands == {"init", "status", "recover", "preflight", "verify", "preview", "confirm", "begin", "record-response",
                        "record-job-status", "cancel", "skip"}
    assert not {name for name in dir(cli) if name.lower().startswith(("invoke", "execute", "retry", "send"))}
    assert SNAPSHOTS  # fixture data is synthetic
