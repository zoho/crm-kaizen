"""Command line for the controlled, per-operation execution workflow (offline: reads files, calls nothing).

The Copilot agent does every CRM read and the single merge call through the connected Zoho CRM MCP tools. This command
only validates the sealed manifest, applies the preflight and verification rules to the evidence the agent saved,
classifies the merge result, and keeps the append-only journal. It cannot invoke a tool, retry a merge, or contact the CRM.

    init           create the journal bound to the manifest
    status         show every operation's state (never writes)
    preflight      decide from fresh reads whether an operation may proceed
    preview        move a passed operation to AWAITING_CONFIRMATION and print the confirmation preview
    confirm        record the human's explicit confirmation of one request hash
    begin          write INVOKING (flushed) and print the exact arguments for the single tool call
    record-response  classify and record the tool result (or its absence)
    record-job-status append the result of a read-only scheduled-job status check
    verify         decide from post-merge reads and finish the operation
    recover        mark operations left in INVOKING as UNCERTAIN
    cancel / skip  stop an operation without executing it
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .approval_csv import load_merge_snapshots
from .bulk_plan import file_sha256, load_manifest
from .errors import MergeError, MergeInputError, MergeValidationError
from .execution_checks import Decision, ExecutionError, evaluate_preflight, evaluate_verification
from .execution_journal import INVOKING, SCHEDULED, UNCERTAIN, UNRESOLVED, ExecutionJournal, JournalError
from .mcp_results import MergeKind, classify_job_status_response, classify_merge_response

_MAX_EVIDENCE_BYTES = 20 * 1024 * 1024


def _read_json(path: Path, what: str) -> Any:
    try:
        if path.stat().st_size > _MAX_EVIDENCE_BYTES:
            raise MergeInputError(f"{what} {path} is larger than {_MAX_EVIDENCE_BYTES} bytes")
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MergeInputError(f"cannot read {what} {path}: {exc}") from exc


def _evidence(path: Path) -> Mapping[str, Any]:
    evidence = _read_json(path, "evidence file")
    if not isinstance(evidence, Mapping):
        raise MergeInputError("the evidence file must hold a JSON object")
    return evidence


def _snapshots(path: Path, manifest: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    if file_sha256(path) != manifest["sources"]["snapshot"]["sha256"]:
        raise MergeInputError("the snapshot file is not the one this manifest was planned from (SHA-256 differs)")
    return load_merge_snapshots(path)


def _operation(manifest: Mapping[str, Any], operation_id: str) -> Mapping[str, Any]:
    for op in manifest["operations"]:
        if op["operation_id"] == operation_id:
            return op
    raise MergeInputError(f"{operation_id!r} is not an operation of this manifest")


def build_preview(operation: Mapping[str, Any], snapshots: Mapping[str, Mapping[str, Any]]) -> str:
    """The confirmation preview: names, IDs, tool, arguments and hash. It never shows record values."""
    replaced = list(operation["replace_fields"])
    retained = [name for name in snapshots[operation["master_record_id"]] if name not in replaced]
    lines = [
        "MERGE PREVIEW - nothing has been sent; confirm this exact request or cancel",
        f"Operation: {operation['operation_id']}   Pair: {operation['pair_id']}",
        f"Module: {operation['module']}",
        f"Master record (kept): {operation['master_record_id']}",
        f"Child record (DELETED by the merge): {operation['child_record_id']}",
        f"Fields copied from the child: {', '.join(replaced)}",
        f"Fields retained from the master: {', '.join(retained)}",
    ]
    warnings = (operation.get("dry_run") or {}).get("warnings") or []
    lines.append("Warnings:" + ("" if warnings else " none"))
    lines += [f"  - {warning}" for warning in warnings]
    dry_run = operation.get("dry_run") or {}
    required_scopes = dry_run.get("required_oauth_scopes")
    alternatives = dry_run.get("oauth_scope_alternatives")
    if isinstance(required_scopes, Mapping):
        for key, label in (("merge_post", "merge POST"), ("status_get", "status GET")):
            required = required_scopes.get(key)
            choices = alternatives.get(key) if isinstance(alternatives, Mapping) else None
            other = [scope for scope in choices if scope != required] if isinstance(choices, list) else []
            if required:
                lines.append(f"OAuth scope ({label}): {required}" + (f" or {', '.join(other)}" if other else ""))
    lines += [f"MCP tool: {operation['mcp_tool']}", "MCP arguments:", json.dumps(operation["mcp_arguments"], indent=2),
              f"Request SHA-256: {operation['request_sha256']}"]
    return "\n".join(lines)


def _print_decision(decision: Decision) -> None:
    for check in decision.checks:
        print(f"  [{check.status:10}] {check.name}" + (f": {check.detail}" if check.detail else ""))


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--manifest", type=Path, required=True)
    common.add_argument("--journal", type=Path, required=True)
    common.add_argument("--expected-head", default=None, help="the head printed by the previous command (detects removed events)")
    parser = argparse.ArgumentParser(prog="python -m zoho_dedupe.merge.execution_cli", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("init", "status", "recover"):
        sub.add_parser(name, parents=[common])
    for name in ("preflight", "verify"):
        cmd = sub.add_parser(name, parents=[common])
        cmd.add_argument("--operation", required=True)
        cmd.add_argument("--snapshot", type=Path, required=True)
        cmd.add_argument("--evidence", type=Path, required=(name == "preflight"))
    preview = sub.add_parser("preview", parents=[common])
    preview.add_argument("--operation", required=True)
    preview.add_argument("--snapshot", type=Path, required=True)
    confirm = sub.add_parser("confirm", parents=[common])
    confirm.add_argument("--operation", required=True)
    confirm.add_argument("--request-sha256", required=True)
    confirm.add_argument("--confirmed-by", required=True)
    begin = sub.add_parser("begin", parents=[common])
    begin.add_argument("--operation", required=True)
    begin.add_argument("--request-sha256", required=True)
    record = sub.add_parser("record-response", parents=[common])
    record.add_argument("--operation", required=True)
    group = record.add_mutually_exclusive_group(required=True)
    group.add_argument("--response", type=Path, help="the raw tool result saved by the agent")
    group.add_argument("--no-response", action="store_true", help="the call timed out, crashed or returned nothing")
    job = sub.add_parser("record-job-status", parents=[common])
    job.add_argument("--operation", required=True)
    job_group = job.add_mutually_exclusive_group(required=True)
    job_group.add_argument("--response", type=Path, help="the raw MCP result from the merge-status read")
    job_group.add_argument("--no-response", action="store_true", help="the merge-status read returned nothing")
    for name in ("cancel", "skip"):
        cmd = sub.add_parser(name, parents=[common])
        cmd.add_argument("--operation", required=True)
        cmd.add_argument("--reason", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        manifest = load_manifest(args.manifest)
        if args.command == "init":
            journal = ExecutionJournal.create(args.journal, manifest)
            print(f"Journal created for manifest {manifest['manifest_sha256']}. Nothing was sent to the CRM.")
            print(f"head: {journal.head()}")
            return 0
        journal = ExecutionJournal.open(args.journal, manifest, expected_head=args.expected_head)
        code = _run(args, manifest, journal)
        if args.command != "status":
            print(f"head: {journal.head()}")
        return code
    except MergeValidationError as exc:
        print("Refused:")
        for issue in exc.issues:
            print(f"  - {issue.code}: {issue.message}")
        return 2
    except (JournalError, ExecutionError) as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        return 2
    except MergeError as exc:
        print(f"Could not run: {exc}", file=sys.stderr)
        return 1


def _run(args: argparse.Namespace, manifest: Mapping[str, Any], journal: ExecutionJournal) -> int:
    command = args.command
    if command == "status":
        state = journal.state()
        for operation_id, op in state.operations.items():
            note = "  <- unresolved: investigate before any other merge" if op.state in UNRESOLVED else ""
            job_status = f" job_status={op.job_status}" if op.job_status else ""
            print(f"{operation_id}  {op.state:22} invocations={op.invocation_count}{job_status}{note}")
        print(f"head: {state.head}  events: {state.events}")
        return 0
    if command == "recover":
        recovered = journal.recover()
        print(f"Recovered as UNCERTAIN (never invoked again): {', '.join(recovered) if recovered else 'none'}")
        return 0
    if command in ("cancel", "skip"):
        getattr(journal, command)(args.operation, args.reason)
        print(f"{args.operation}: {command} recorded")
        return 0
    operation = _operation(manifest, args.operation)

    if command == "preflight":
        decision = evaluate_preflight(operation, _snapshots(args.snapshot, manifest), _evidence(args.evidence))
        journal.record_preflight(args.operation, decision)
        print(f"{args.operation}: preflight {'PASSED' if decision.ok else 'FAILED - the operation is blocked'}")
        _print_decision(decision)
        return 0 if decision.ok else 2
    if command == "preview":
        journal.request_confirmation(args.operation)
        print(build_preview(operation, _snapshots(args.snapshot, manifest)))
        print("\nNext: ask the human to confirm or cancel THIS request. A bulk approval is not a confirmation.")
        return 0
    if command == "confirm":
        journal.confirm(args.operation, confirmed_by=args.confirmed_by, request_sha256=args.request_sha256)
        print(f"{args.operation}: confirmed")
        return 0
    if command == "begin":
        arguments = journal.begin_invocation(args.operation, request_sha256=args.request_sha256)
        print(f"{args.operation}: INVOKING recorded and flushed. Call {operation['mcp_tool']} exactly once with these "
              "arguments and never retry it:")
        print(json.dumps(arguments, indent=2))
        return 0
    if command == "record-response":
        response: Any = None
        if args.response is not None:
            try:
                response = json.loads(args.response.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                response = "unparseable"
        outcome = classify_merge_response(response, expected_master_id=operation["master_record_id"])
        journal.record_response(args.operation, outcome)
        print(f"{args.operation}: {outcome.kind.value} (tool call: {outcome.tool_call_status}; Zoho: {outcome.crm_merge_result}; "
              f"basis: {outcome.evidence_basis}) - {outcome.reason}")
        if outcome.kind is not MergeKind.MERGE_SUCCEEDED:
            if outcome.kind is MergeKind.MERGE_SCHEDULED:
                print("The merge is not complete. Do not retry the merge. Read the status, then verify after COMPLETED.")
                print(f"Read-only status lookup: module={operation['module']} masterRecordId={operation['master_record_id']} "
                      f"job_id={outcome.job_id_hint}")
                print("First run verify without --evidence to record the SCHEDULED state, then append the status result.")
            else:
                print("The merge is not confirmed. Do not retry. Run verify with fresh reads, or recover.")
        return 0
    if command == "record-job-status":
        op_state = journal.state().operations[args.operation]
        expected_job_id = (op_state.response or {}).get("job_id_hint")
        response: Any = None
        if args.response is not None:
            try:
                response = json.loads(args.response.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                response = "unparseable"
        outcome = classify_job_status_response(response, expected_job_id=expected_job_id)
        journal.record_job_status(args.operation, outcome)
        print(f"{args.operation}: job status {outcome.kind} - {outcome.reason}")
        if outcome.kind == "COMPLETED":
            print("The job is complete, but the merge is not verified. Run verify with fresh post-merge reads.")
        elif outcome.kind == "FAILURE":
            print("The job failed. Do not retry the merge; inspect the records and journal manually.")
        elif outcome.kind == "UNKNOWN":
            print("Job status is unresolved. Do not retry the merge; investigate and use fresh read-only verification.")
        else:
            print("The job is still pending. Do not retry the merge.")
        return 0
    return _verify(args, manifest, journal, operation)


def _verify(args: argparse.Namespace, manifest: Mapping[str, Any], journal: ExecutionJournal, operation: Mapping[str, Any]) -> int:
    op = journal.state().operations[args.operation]
    decision = None
    if args.evidence is not None:
        decision = evaluate_verification(operation, _snapshots(args.snapshot, manifest), _evidence(args.evidence),
                                         not_before=op.invoking_at)
    if op.state == INVOKING:
        if op.response is None:
            raise JournalError("no response is recorded: run record-response (or recover after an interruption)")
        if op.response["kind"] == MergeKind.MERGE_SUCCEEDED.value and decision is None:
            raise MergeInputError("verification needs --evidence: fresh reads taken after the merge")
        journal.conclude(args.operation, decision)
    elif op.state in (UNCERTAIN, SCHEDULED):
        if decision is None:
            raise MergeInputError("resolving an unresolved operation needs --evidence: fresh reads taken after the merge")
        journal.resolve(args.operation, decision)
    else:
        raise JournalError(f"{args.operation} is {op.state}; there is nothing to verify")
    final = journal.state().operations[args.operation].state
    print(f"{args.operation}: {final}")
    if decision is not None:
        _print_decision(decision)
    return 0 if final == "SUCCEEDED_VERIFIED" else 2


if __name__ == "__main__":
    raise SystemExit(main())
