"""Dry-run command: python -m zoho_dedupe.merge --approval FILE --snapshot FILE [options]

Builds and validates one Find and Merge request from an explicit approval and
writes a private report. It NEVER sends the request, never reads credentials and
never contacts the CRM. The terminal shows IDs, field names, the exact request
and masked values; the report file holds the values (0600) unless --redact-values.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .dry_run import run_dry_run, write_report
from .errors import MergeError
from .inputs import load_approvals, load_labels, load_snapshots

DEFAULT_LABELS = Path("output/phase20_consolidated_labels/consolidated_labels.csv")
DEFAULT_REPORT_DIR = Path("output/phase21_merge_dry_run")


def _mask(value: str | None) -> str:
    return "(empty)" if not (value or "").strip() else f"<{len(value)} chars>"


def format_result(report: dict, report_path: Path | None) -> str:
    result = report["result"]
    lines = ["DRY RUN ONLY - nothing was sent to the CRM; no record was changed.",
             f"Pair: {result['pair_id']}   Status: {result['status']}"]
    if result["status"] == "REJECTED":
        lines.append("Validation errors (no request was built):")
        lines += [f"  - {i['code']}: {i['message']}" + (f" [{i['path']}]" if i.get("path") else "") for i in result["issues"]]
    else:
        plan = result["plan"]
        request = plan["request"]
        lines += [f"Module: {plan['module']}",
                  f"Master record: {plan['master_record_id']}   Child record: {plan['child_record_id']}",
                  f"Endpoint: {request['method']} {request['path']}"
                  + (f"   ({request['url']})" if request.get("url") else ""),
                  "Request body:", json.dumps(request["body"], indent=2),
                  f"Fields replaced from the child ({len(plan['fields_replaced_from_child'])}): "
                  + (", ".join(plan["fields_replaced_from_child"]) or "none - the master keeps all its values"),
                  f"Fields keeping the master's values ({len(plan['fields_keeping_master_values'])}): "
                  + (", ".join(plan["fields_keeping_master_values"]) or "none"),
                  "Field preview (values masked on the terminal):"]
        for row in plan["field_preview"]:
            lines.append(f"  {row['field']:<14} {row['outcome']}")
        lines.append(f"Required OAuth scope for a future live merge: {plan['required_oauth_scopes']['merge_post']}"
                     f" (status check: {plan['required_oauth_scopes']['status_get']})")
        lines += [f"Warning: {w}" for w in plan["warnings"]]
    if report_path:
        lines.append(f"Report: {report_path}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Prepare (never execute) one Zoho CRM Find and Merge request.")
    ap.add_argument("--labels", type=Path, default=DEFAULT_LABELS, help="consolidated_labels.csv")
    ap.add_argument("--approval", type=Path, required=True, help='JSON {"approvals": [one explicit approval]}')
    ap.add_argument("--snapshot", type=Path, required=True, help="stored record values (JSON or Phase 13 pair_details.csv)")
    ap.add_argument("--report-dir", type=Path, default=DEFAULT_REPORT_DIR)
    ap.add_argument("--data-center", default=None, help="optional: show the full URL for this data centre key")
    ap.add_argument("--redact-values", action="store_true", help="omit field values from the report file")
    args = ap.parse_args(argv)
    try:
        report = run_dry_run(load_labels(args.labels), load_approvals(args.approval), load_snapshots(args.snapshot),
                             data_center=args.data_center, include_values=not args.redact_values)
        path = write_report(report, args.report_dir)
    except MergeError as exc:
        print(f"Dry run could not run: {exc}", file=sys.stderr)
        return 1
    print(format_result(report, path))
    return 0 if report["result"]["status"] == "VALID" else 2


if __name__ == "__main__":
    raise SystemExit(main())
