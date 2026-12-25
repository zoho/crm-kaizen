"""Dry-run orchestration: validate, build the exact request, and write a private report.

This module never sends anything. It has no HTTP client, no credentials and no
transport; ``network_calls`` is always 0 and ``executed`` is always False.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import spec
from .errors import MergeInputError, MergeValidationError
from .inputs import MergeApproval, PairLabel
from .request import PRECONDITIONS_NOT_VERIFIED, prepare_merge

REPORT_VERSION = 1


def run_dry_run(labels: Mapping[str, PairLabel], approvals: Sequence[MergeApproval],
                snapshots: Mapping[str, Mapping[str, str | None]], *,
                data_center: str | None = None, include_values: bool = True) -> dict[str, Any]:
    """Prepare exactly one merge request and return the dry-run report (a plain dict)."""
    if len(approvals) != 1:
        raise MergeInputError(f"exactly one approval is required per dry run, got {len(approvals)}")
    approval = approvals[0]
    result: dict[str, Any] = {"pair_id": approval.pair_id if isinstance(approval.pair_id, str) else None}
    try:
        plan = prepare_merge(labels, approval, snapshots)
    except MergeValidationError as exc:
        result.update(status="REJECTED", issues=[i.as_dict() for i in exc.issues], plan=None)
    else:
        plan_dict = plan.as_dict(include_values=include_values, data_center=data_center)
        result.update(status="VALID", issues=[], schema_validation={"valid": True, "issues": []}, plan=plan_dict)
    return {
        "report_version": REPORT_VERSION,
        "mode": "DRY_RUN_ONLY",
        "executed": False,
        "network_calls": 0,
        "crm_modified": False,
        "credentials_used": False,
        "spec": spec.SPEC_PROVENANCE,
        "values_included": include_values,
        "contains_personal_data": include_values,
        "future_live_oauth_scopes": {
            "merge_post": sorted(s for s in spec.POST_SCOPES),
            "status_get": sorted(s for s in spec.GET_SCOPES),
            "note": "Current Zoho operation docs specify WRITE or ALL for merge POST and READ or ALL for status GET; any one matching module scope suffices. The embedded OAS still says CREATE for POST. No scope is requested, granted or checked in this phase.",
        },
        "preconditions_not_verified": list(PRECONDITIONS_NOT_VERIFIED),
        "result": result,
    }


def write_report(report: Mapping[str, Any], directory: str | Path) -> Path:
    """Write the report privately (directory 0700, file 0600); never overwrite."""
    pair_id = report["result"].get("pair_id") or "unidentified"
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", pair_id)[:80]
    out = Path(directory)
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(out, 0o700)
    path = out / f"dry_run_{safe}.json"
    if path.exists():
        raise MergeInputError(f"refusing to overwrite existing report {path}")
    with path.open("x", encoding="utf-8") as file:
        file.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    path.chmod(0o600)
    return path
