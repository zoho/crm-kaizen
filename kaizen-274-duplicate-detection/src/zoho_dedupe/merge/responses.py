"""Typed handling of Find and Merge responses (design only: nothing is sent here).

Covers the four outcomes the specification defines for the merge POST
(synchronous SUCCESS, asynchronous SCHEDULED with a job_id, top-level API errors
and per-operation validation errors) and the status GET (job list or no jobs).
Bodies are validated against the schemas extracted from the specification and
server text is sanitised before it is stored, so a later live phase can plug the
existing client's transport and retry logic into these parsers unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..crm.sanitize import sanitize_text
from . import spec
from .schema import validate

_MAX_TEXT = 200
TERMINAL_JOB_STATES = frozenset({"COMPLETED", "FAILURE"})
JOB_STATES = ("RUNNING", "SCHEDULED", "COMPLETED", "FAILURE")


class UnexpectedMergeResponse(Exception):
    """The HTTP status or body does not match any documented response."""

    def __init__(self, http_status: int, reason: str) -> None:
        self.http_status = http_status
        self.reason = sanitize_text(reason, max_length=_MAX_TEXT)
        super().__init__(f"HTTP {http_status}: {self.reason}")


@dataclass(frozen=True)
class MergeSucceeded:
    """Synchronous completion (code SUCCESS)."""

    master_record_id: str
    message: str


@dataclass(frozen=True)
class MergeScheduled:
    """Asynchronous processing (code SCHEDULED); poll with the status GET."""

    job_id: str
    message: str


@dataclass(frozen=True)
class OperationError:
    code: str
    message: str
    api_name: str = ""
    json_path: str = ""


@dataclass(frozen=True)
class MergeRejected:
    """HTTP 400: a top-level API error and/or per-operation validation errors."""

    http_status: int
    code: str
    message: str
    operation_errors: tuple[OperationError, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class JobStatus:
    job_id: str
    status: str

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL_JOB_STATES


@dataclass(frozen=True)
class JobStatusReport:
    jobs: tuple[JobStatus, ...]

    def find(self, job_id: str) -> JobStatus | None:
        return next((j for j in self.jobs if j.job_id == job_id), None)


@dataclass(frozen=True)
class NoMergeJobs:
    """HTTP 204: no merge jobs exist for the master record."""


def _text(value: Any) -> str:
    return sanitize_text(value, max_length=_MAX_TEXT)


def _rejected(http_status: int, payload: Any, schema: dict) -> MergeRejected:
    problems = validate(payload, schema)
    if problems:
        raise UnexpectedMergeResponse(http_status, f"error body does not match the specification at {problems[0].path}")
    ops = tuple(
        OperationError(code=_text(o.get("code")), message=_text(o.get("message")),
                       api_name=_text(o.get("details", {}).get("api_name")),
                       json_path=_text(o.get("details", {}).get("json_path")))
        for o in payload.get("merge", ()))
    top_code = _text(payload.get("code")) or (ops[0].code if ops else "")
    top_message = _text(payload.get("message")) or (ops[0].message if ops else "")
    return MergeRejected(http_status, top_code, top_message, ops)


def parse_merge_response(http_status: int, payload: Any) -> MergeSucceeded | MergeScheduled | MergeRejected:
    """Interpret the merge POST response (201 SUCCESS/SCHEDULED, 400 errors)."""
    if http_status == 201:
        problems = validate(payload, spec.POST_201_SCHEMA)
        if problems:
            raise UnexpectedMergeResponse(http_status, f"201 body does not match the specification at {problems[0].path}")
        result = payload["merge"][0]
        if result["code"] == "SUCCESS":
            return MergeSucceeded(result["details"]["id"], _text(result["message"]))
        return MergeScheduled(result["details"]["job_id"], _text(result["message"]))
    if http_status == 400:
        return _rejected(http_status, payload, spec.POST_400_SCHEMA)
    raise UnexpectedMergeResponse(http_status, "status is not documented for this operation (handle via the client's retry/auth logic)")


def parse_job_status_response(http_status: int, payload: Any) -> JobStatusReport | NoMergeJobs | MergeRejected:
    """Interpret the status GET response (200 job list, 204 none, 400 errors)."""
    if http_status == 204:
        return NoMergeJobs()
    if http_status == 200:
        problems = validate(payload, spec.GET_200_SCHEMA)
        if problems:
            raise UnexpectedMergeResponse(http_status, f"200 body does not match the specification at {problems[0].path}")
        return JobStatusReport(tuple(JobStatus(j["job_id"], j["status"]) for j in payload["merge"]))
    if http_status == 400:
        return _rejected(http_status, payload, spec.GET_400_SCHEMA)
    raise UnexpectedMergeResponse(http_status, "status is not documented for this operation (handle via the client's retry/auth logic)")
