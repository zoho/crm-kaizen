"""Merge preparation (dry-run only) for the Zoho CRM Find and Merge API.

Builds and validates, but never sends, ``POST /{module}/{masterRecordId}/actions/merge``
requests, and defines typed handling for its responses and for the later
``GET`` status check. Separate from the matching engine and the read-only CRM client.
"""

from .errors import Issue, MergeError, MergeInputError, MergeValidationError
from .inputs import MergeApproval, PairLabel, load_approvals, load_labels, load_snapshots
from .request import (
    MergePlan,
    PreparedRequest,
    merge_request,
    prepare_merge,
    required_scope,
    status_request,
)
from .responses import (
    JobStatusReport,
    MergeRejected,
    MergeScheduled,
    MergeSucceeded,
    NoMergeJobs,
    UnexpectedMergeResponse,
    parse_job_status_response,
    parse_merge_response,
)
from .dry_run import run_dry_run, write_report
from .csv_workflow import build_csv_manifest, generate_approval_template, validate_review_files

__all__ = [
    "Issue", "JobStatusReport", "MergeApproval", "MergeError", "MergeInputError", "MergePlan",
    "MergeRejected", "MergeScheduled", "MergeSucceeded", "MergeValidationError", "NoMergeJobs",
    "PairLabel", "PreparedRequest", "UnexpectedMergeResponse", "load_approvals", "load_labels",
    "load_snapshots", "merge_request", "parse_job_status_response", "parse_merge_response",
    "prepare_merge", "required_scope", "run_dry_run", "status_request", "write_report",
    "build_csv_manifest", "generate_approval_template", "validate_review_files",
]
