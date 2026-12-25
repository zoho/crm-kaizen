"""Classification of Zoho CRM MCP tool results (offline: parses supplied responses, never calls anything).

An MCP tool result has two layers that must not be confused:

* the **tool call** envelope (``status`` of ``success`` or ``failure``), and
* what **Zoho CRM** says about the merge itself (``data.merge[0].code``).

An outer ``status: success`` alone never proves that a merge happened. A merge is classified ``MERGE_SUCCEEDED`` only
for the shape actually observed through the connected MCP server (Phase 27): ``status: success`` and
``data.merge[0].code: SUCCESS`` with the planned master ID in ``details.id``. Shapes that are only *documented* for the
REST API but have not been observed through MCP are labelled ``DOCUMENTED_NOT_OBSERVED``, and everything else is
``UNKNOWN``. Nothing here invents Zoho fields, job states or error codes.

The official API documents asynchronous merge jobs and their status values. A scheduled response is never completion;
job-status results are recorded as status evidence, and ``COMPLETED`` still requires the existing post-merge reads.
Malformed or unrecognised status results fail closed.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from ..crm.sanitize import sanitize_text
from . import spec
from .inputs import is_valid_record_id
from .schema import validate

OBSERVED = "OBSERVED_MCP_RESPONSE"
DOCUMENTED = "DOCUMENTED_NOT_OBSERVED"
NO_BASIS = "NONE"
_MAX_TEXT = 200
# The text the connected server returns for an HTTP 204 (no content) result, as observed for record and related reads.
_EMPTY_RESULT = re.compile(r"Empty response received from API\. Service - CRM, Tool - [A-Za-z_]+, With Status - 204\.")


class MergeKind(StrEnum):
    MERGE_SUCCEEDED = "MERGE_SUCCEEDED"
    MERGE_SCHEDULED = "MERGE_SCHEDULED"
    SCHEDULED_UNVERIFIED = "SCHEDULED_UNVERIFIED"
    MERGE_REJECTED = "MERGE_REJECTED"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class MergeOutcome:
    """What a ``ZohoCRM_mergeRecords`` result proves. ``kind`` is the only field the state machine acts on."""

    kind: MergeKind
    tool_call_status: str  # success | failure | missing | unrecognised
    crm_merge_result: str  # SUCCESS | SCHEDULED | ERROR | ABSENT | UNRECOGNISED
    evidence_basis: str
    reason: str
    master_record_id: str | None = None
    job_id_hint: str | None = None
    error_code: str | None = None
    message: str = ""

    def as_detail(self) -> dict[str, Any]:
        """The journal-safe form: classification and short sanitised text, never record contents."""
        return {
            "kind": self.kind.value, "tool_call_status": self.tool_call_status, "crm_merge_result": self.crm_merge_result,
            "evidence_basis": self.evidence_basis, "reason": self.reason, "master_record_id": self.master_record_id,
            "job_id_hint": self.job_id_hint, "error_code": self.error_code, "message": self.message,
        }


def _text(value: Any) -> str:
    return sanitize_text(value, max_length=_MAX_TEXT)


def _unknown(tool_call_status: str, reason: str, crm: str = "ABSENT") -> MergeOutcome:
    return MergeOutcome(MergeKind.UNKNOWN, tool_call_status, crm, NO_BASIS, reason)


def classify_merge_response(response: Any, *, expected_master_id: str) -> MergeOutcome:
    """Classify the result of one ``ZohoCRM_mergeRecords`` call. ``None`` means no result (timeout, crash)."""
    if response is None:
        return _unknown("missing", "no response was received (timeout, crash or transport failure)")
    if not isinstance(response, Mapping) or response.get("status") not in ("success", "failure"):
        return _unknown("unrecognised", "the result is not a tool envelope with status success or failure", "UNRECOGNISED")
    outer = response["status"]
    data = response.get("data")

    if outer == "failure":
        if isinstance(data, Mapping) and not validate(data, spec.POST_400_SCHEMA):
            item = data["merge"][0] if isinstance(data.get("merge"), list) and data["merge"] else data
            return MergeOutcome(
                MergeKind.MERGE_REJECTED, "failure", "ERROR", DOCUMENTED, "the tool reported failure with a documented Zoho error body",
                error_code=_text(item.get("code")), message=_text(item.get("message")))
        return _unknown("failure", "the tool reported failure without a recognised Zoho error body (the merge may or may not have run)")

    merge = data.get("merge") if isinstance(data, Mapping) else None
    if not isinstance(merge, list) or len(merge) != 1 or not isinstance(merge[0], Mapping):
        return _unknown("success", "status success without exactly one data.merge[0] result: the merge is not confirmed")
    code = merge[0].get("code")
    if code not in ("SUCCESS", "SCHEDULED"):
        return _unknown("success", "status success but data.merge[0].code is not a recognised confirmation", "UNRECOGNISED")
    problems = validate(data, spec.POST_201_SCHEMA)
    if problems:
        return _unknown("success", f"the {code} body does not match the documented schema at {problems[0].path}", "UNRECOGNISED")
    details = merge[0]["details"]
    if code == "SUCCESS":
        if details["id"] != expected_master_id:
            return _unknown("success", "SUCCESS reports a master ID that differs from the planned master", "SUCCESS")
        return MergeOutcome(
            MergeKind.MERGE_SUCCEEDED, "success", "SUCCESS", OBSERVED, "Zoho confirmed the merge in the observed MCP shape",
            master_record_id=details["id"], message=_text(merge[0]["message"]))
    return MergeOutcome(
        MergeKind.MERGE_SCHEDULED, "success", "SCHEDULED", DOCUMENTED,
        "Zoho scheduled the merge; the job ID is not completion and requires a status read",
        job_id_hint=details["job_id"], message=_text(merge[0]["message"]))


@dataclass(frozen=True)
class JobStatusOutcome:
    kind: str
    reason: str
    job_id: str | None = None
    status: str | None = None

    def as_detail(self) -> dict[str, Any]:
        return {"kind": self.kind, "reason": self.reason, "job_id": self.job_id, "status": self.status}


def classify_job_status_response(response: Any, *, expected_job_id: str | None) -> JobStatusOutcome:
    """Classify a documented status GET result wrapped in the MCP tool envelope."""
    unknown = lambda reason: JobStatusOutcome("UNKNOWN", reason)
    if not is_valid_record_id(expected_job_id):
        return unknown("the scheduled merge has no valid recorded job ID")
    if not isinstance(response, Mapping) or response.get("status") != "success":
        return unknown("the status read is not a successful MCP tool result")
    data = response.get("data")
    if not isinstance(data, Mapping):
        return unknown("the status read has no response data")
    problems = validate(data, spec.GET_200_SCHEMA)
    if problems:
        return unknown(f"the status body does not match the documented schema at {problems[0].path}")
    jobs = data.get("merge")
    if not isinstance(jobs, list):
        return unknown("the status read did not return a job list")
    matches = [job for job in jobs if job["job_id"] == expected_job_id]
    if len(matches) != 1:
        return unknown("the status read did not return exactly one matching job ID")
    job = matches[0]
    return JobStatusOutcome(job["status"], f"Zoho reports job status {job['status']}", job["job_id"], job["status"])


class ReadKind(StrEnum):
    FOUND = "FOUND"
    EMPTY = "EMPTY"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class RecordRead:
    """A record-read result: records by ID, an observed 204 empty result, or something unrecognised."""

    kind: ReadKind
    records: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    more_records: bool | None = None
    reason: str = ""


def parse_record_read(response: Any) -> RecordRead:
    """Interpret a ``getRecord``, ``getRecords`` or ``getRelatedRecords`` envelope."""
    if not isinstance(response, Mapping) or response.get("status") != "success" or not isinstance(response.get("data"), Mapping):
        return RecordRead(ReadKind.UNKNOWN, reason="not a successful tool envelope")
    data = response["data"]
    items = data.get("data")
    if isinstance(items, list) and items and all(isinstance(item, Mapping) and isinstance(item.get("id"), str) for item in items):
        records = {item["id"]: item for item in items}
        if len(records) != len(items):
            return RecordRead(ReadKind.UNKNOWN, reason="the result repeats a record ID")
        info = data.get("info")
        more = info.get("more_records") if isinstance(info, Mapping) and isinstance(info.get("more_records"), bool) else None
        return RecordRead(ReadKind.FOUND, records, more)
    message = data.get("message")
    if set(data) == {"message"} and isinstance(message, str) and _EMPTY_RESULT.fullmatch(message):
        return RecordRead(ReadKind.EMPTY)
    return RecordRead(ReadKind.UNKNOWN, reason="the result is neither records nor the observed empty result")


def parse_field_metadata(response: Any) -> dict[str, Mapping[str, Any]] | None:
    """The ``getFields`` result by field API name, or None when the envelope is not recognised."""
    if not isinstance(response, Mapping) or response.get("status") != "success" or not isinstance(response.get("data"), Mapping):
        return None
    fields = response["data"].get("fields")
    if not isinstance(fields, list) or not all(isinstance(f, Mapping) and isinstance(f.get("api_name"), str) for f in fields):
        return None
    return {f["api_name"]: f for f in fields}
