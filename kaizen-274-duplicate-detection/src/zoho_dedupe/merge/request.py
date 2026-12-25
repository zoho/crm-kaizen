"""Prepare (never execute) a Find and Merge request and its field-level preview.

Implements ``POST /{module}/{masterRecordId}/actions/merge`` request
construction per the published Zoho CRM v8.0 specification, for exactly one
master and one child. Nothing here sends a request: the result is plain data.

Rules enforced (each reported as an ``Issue`` code):
  * only pairs labelled DUPLICATE; NOT_DUPLICATE / INSUFFICIENT_INFORMATION rejected;
  * an explicit approval per merge (labels and their sources never authorise);
  * the master is explicitly selected, never inferred from order or score;
  * exactly one child; master != child; both belong to the labelled pair;
  * well-formed record IDs and a single, valid, identical module;
  * replacement fields explicitly selected (empty selection keeps the master's values).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

from ..crm.errors import CrmConfigurationError
from ..crm.settings import data_center_hosts
from . import spec
from .errors import Issue, MergeInputError, MergeValidationError
from .inputs import MergeApproval, PairLabel, is_valid_record_id
from .schema import validate

API_VERSION_PATH = "/crm/v8"
FIELD_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,99}")
_FIELDS_SCHEMA = (spec.REQUEST_BODY_SCHEMA["properties"]["merge"]["items"]["properties"]
                  ["data"]["items"]["properties"]["_fields"])
MAX_REPLACE_FIELDS = _FIELDS_SCHEMA["maxItems"]

# API names the specification says are auto-populated for Deals ("closing date,
# stage, probability and expected revenue ... should not be specified").
DEALS_AUTOPOPULATED = frozenset({"Closing_Date", "Stage", "Probability", "Expected_Revenue"})
# The specification's errors say Reporting To and Account must come from the same record.
CONTACT_LINKED = frozenset({"Reporting_To", "Account_Name"})
# Spec scope names are per module; Cases and Campaigns have none listed.
_SCOPE_KEY = {"Leads": "leads", "Contacts": "contacts", "Accounts": "accounts", "Deals": "potentials"}

PRECONDITIONS_NOT_VERIFIED = (
    "Records must not be locked or in an approval/review process (cannot be checked offline).",
    "Deals: only open deals can be merged (cannot be checked offline).",
    "A child with more than 1000 related records makes the API respond SCHEDULED (asynchronous) with a job_id instead of SUCCESS.",
    "Execution preflight checks Notes, Attachments, Tasks, Events and Calls only; other related lists are not enumerated, so full related-list coverage is not established.",
    "The preview uses a stored snapshot of the records, not live CRM values.",
)


def required_scope(module: str, operation: str) -> str | None:
    """Preferred documented OAuth scope for this module and operation, if supported."""
    alternatives = scope_alternatives(module, operation)
    return alternatives[0] if alternatives else None


def scope_alternatives(module: str, operation: str) -> tuple[str, ...]:
    """Documented scope alternatives; the package never requests or grants them."""
    key = _SCOPE_KEY.get(module)
    if key is None or operation not in ("POST", "GET"):
        return ()
    allowed = spec.POST_SCOPES if operation == "POST" else spec.GET_SCOPES
    return tuple(scope for scope in allowed if scope.startswith(f"ZohoCRM.modules.{key}."))


@dataclass(frozen=True)
class PreparedRequest:
    """A fully specified request that has NOT been sent."""

    method: str
    path: str
    query: tuple[tuple[str, str], ...] = ()
    body: dict | None = None

    def url(self, data_center: str | None) -> str | None:
        if data_center is None:
            return None
        try:
            host = data_center_hosts(data_center)[0]
        except CrmConfigurationError as exc:
            raise MergeInputError(f"unknown data centre {data_center!r}: {exc}") from None
        if host is None:
            return None
        from urllib.parse import urlencode
        suffix = f"?{urlencode(self.query)}" if self.query else ""
        return f"https://{host}{self.path}{suffix}"

    def as_dict(self, data_center: str | None = None) -> dict[str, Any]:
        return {"method": self.method, "path": self.path, "query": dict(self.query),
                "url": self.url(data_center), "body": self.body}


@dataclass(frozen=True)
class FieldPreview:
    field: str
    master_value: str | None
    child_value: str | None
    selected: bool
    note: str = ""

    @property
    def outcome(self) -> str:
        return "REPLACE_WITH_CHILD" if self.selected else "KEEP_MASTER"


@dataclass(frozen=True)
class MergePlan:
    pair_id: str
    module: str
    master_record_id: str
    child_record_id: str
    label: PairLabel
    approved_by: str
    approved_at: str
    request: PreparedRequest
    status_check: PreparedRequest
    fields: tuple[FieldPreview, ...]
    warnings: tuple[str, ...]
    required_scope_post: str | None
    required_scope_get: str | None

    @property
    def replace_fields(self) -> tuple[str, ...]:
        return tuple(f.field for f in self.fields if f.selected)

    @property
    def retained_fields(self) -> tuple[str, ...]:
        return tuple(f.field for f in self.fields if not f.selected)

    def as_dict(self, *, include_values: bool = True, data_center: str | None = None) -> dict[str, Any]:
        def row(f: FieldPreview) -> dict[str, Any]:
            out: dict[str, Any] = {"field": f.field, "outcome": f.outcome, "selected": f.selected}
            if include_values:
                out["master_value"], out["child_value"] = f.master_value, f.child_value
            if f.note:
                out["note"] = f.note
            return out
        return {
            "pair_id": self.pair_id, "module": self.module,
            "master_record_id": self.master_record_id, "child_record_id": self.child_record_id,
            "label": {"human_decision": self.label.human_decision, "label_source": self.label.label_source,
                      "owner_override": self.label.owner_override,
                      "engine_classification": self.label.engine_classification},
            "approval": {"approved_by": self.approved_by, "approved_at": self.approved_at},
            "request": self.request.as_dict(data_center),
            "status_check_template": self.status_check.as_dict(data_center),
            "fields_replaced_from_child": list(self.replace_fields),
            "fields_keeping_master_values": list(self.retained_fields),
            "field_preview": [row(f) for f in self.fields],
            "required_oauth_scopes": {"merge_post": self.required_scope_post, "status_get": self.required_scope_get},
            "oauth_scope_alternatives": {
                "merge_post": list(scope_alternatives(self.module, "POST")),
                "status_get": list(scope_alternatives(self.module, "GET")),
            },
            "warnings": list(self.warnings),
        }


def _check_path_params(operation: str, module: str, master_id: str) -> list[Issue]:
    parameters = spec.POST_PARAMETERS if operation == "POST" else spec.GET_PARAMETERS
    issues = []
    for name, value, label in (("module", module, "module"), ("masterRecordId", master_id, "masterRecordId")):
        for problem in validate(value, parameters[name]["schema"], f"path.{label}"):
            issues.append(Issue("MALFORMED_PATH_PARAMETER", problem.message, problem.path))
    return issues


def merge_request(module: str, master_id: str, child_id: str,
                  replace_fields: tuple[str, ...] | list[str] = ()) -> PreparedRequest:
    """Build the merge POST exactly as specified and validate it against the schema."""
    issues = _check_path_params("POST", module, master_id)
    child: dict[str, Any] = {"id": child_id}
    if replace_fields:
        child["_fields"] = [{"api_name": name} for name in replace_fields]
    body = {"merge": [{"data": [child]}]}
    issues += [Issue("SCHEMA_VIOLATION", p.message, p.path) for p in validate(body, spec.REQUEST_BODY_SCHEMA)]
    if issues:
        raise MergeValidationError(issues)
    return PreparedRequest("POST", f"{API_VERSION_PATH}/{module}/{master_id}/actions/merge", (), body)


def status_request(module: str, master_id: str, job_id: str | None = None) -> PreparedRequest:
    """Design of the later status check: ``GET /{module}/{masterRecordId}/actions/merge``."""
    issues = _check_path_params("GET", module, master_id)
    query: tuple[tuple[str, str], ...] = ()
    if job_id is not None:
        issues += [Issue("MALFORMED_QUERY_PARAMETER", p.message, "query.job_id")
                   for p in validate(job_id, spec.GET_PARAMETERS["job_id"]["schema"], "query.job_id")]
        query = (("job_id", job_id),)
    if issues:
        raise MergeValidationError(issues)
    return PreparedRequest("GET", f"{API_VERSION_PATH}/{module}/{master_id}/actions/merge", query, None)


def module_field_issues(module: str, fields: list[str]) -> list[Issue]:
    issues = []
    if module == "Deals":
        for name in fields:
            if name in DEALS_AUTOPOPULATED:
                issues.append(Issue("MODULE_FIELD_NOT_ALLOWED",
                                    f"{name} is auto-populated for Deals and must not be specified",
                                    f"replace_fields.{name}"))
    if module == "Contacts" and len(CONTACT_LINKED & set(fields)) == 1:
        issues.append(Issue("REPORTING_TO_ACCOUNT_MISMATCH",
                            "Reporting_To and Account_Name must come from the same record: select both or neither",
                            "replace_fields"))
    return issues


def build_preview(master: Mapping[str, str | None], child: Mapping[str, str | None],
                  selected: tuple[str, ...]) -> tuple[FieldPreview, ...]:
    names = list(master) + [n for n in child if n not in master]
    rows = []
    for name in names:
        m, c, chosen = master.get(name), child.get(name), name in selected
        note = ""
        if chosen and not (c or "").strip():
            note = "child value is empty; replacing may clear the master's value (API behaviour for empty child values is not specified)"
        elif chosen and (m or "") == (c or ""):
            note = "values are identical; replacement changes nothing"
        rows.append(FieldPreview(name, m, c, chosen, note))
    return tuple(rows)


def _parse_time(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except ValueError:
        return False


def prepare_merge(labels: Mapping[str, PairLabel], approval: MergeApproval,
                  snapshots: Mapping[str, Mapping[str, str | None]]) -> MergePlan:
    """Validate ``approval`` against the labels and build the dry-run plan.

    Raises ``MergeValidationError`` carrying every problem found. Never contacts the CRM.
    """
    issues: list[Issue] = []
    add = lambda code, message, path="": issues.append(Issue(code, message, path))

    # --- the labelled pair must be a DUPLICATE ------------------------------------
    label = labels.get(approval.pair_id) if isinstance(approval.pair_id, str) else None
    if label is None:
        add("LABEL_NOT_FOUND", "pair_id is missing or not in the consolidated labels", "pair_id")
    elif label.human_decision == "NOT_DUPLICATE":
        add("NOT_DUPLICATE_REJECTED", "the pair is labelled NOT_DUPLICATE and cannot be merged", "pair_id")
    elif label.human_decision == "INSUFFICIENT_INFORMATION":
        add("INSUFFICIENT_INFORMATION_REJECTED", "the pair is labelled INSUFFICIENT_INFORMATION and cannot be merged", "pair_id")
    elif label.human_decision != "DUPLICATE":
        add("DECISION_NOT_DUPLICATE", f"unsupported decision {label.human_decision!r}", "pair_id")
    if label is not None:
        ids = label.record_ids
        if not all(is_valid_record_id(i) for i in ids):
            add("MALFORMED_RECORD_ID", "a record ID in the labels is not a numeric string", "pair_id")
        elif ids[0] == ids[1]:
            add("SAME_RECORD", "the labelled pair contains the same record twice", "pair_id")

    # --- explicit human approval (labels and label sources never authorise) --------
    if approval.approved is not True:
        add("APPROVAL_MISSING", "explicit approval is required: approved must be true", "approved")
    if not (isinstance(approval.approved_by, str) and approval.approved_by.strip()):
        add("APPROVAL_INCOMPLETE", "approved_by (who approved) is required", "approved_by")
    if not _parse_time(approval.approved_at):
        add("APPROVAL_INCOMPLETE", "approved_at must be an ISO-8601 timestamp with a time zone", "approved_at")

    # --- explicit master and exactly one child -------------------------------------
    master = approval.master_record_id
    if master is None or master == "":
        add("MASTER_NOT_SELECTED", "the master record must be selected explicitly; it is never inferred", "master_record_id")
    elif not is_valid_record_id(master):
        add("MALFORMED_RECORD_ID", "master_record_id must be a numeric string of at most 50 digits", "master_record_id")
    children = approval.child_record_ids
    child = None
    if not isinstance(children, list) or not children:
        add("CHILD_NOT_SELECTED", "child_record_ids must be a list with exactly one record ID", "child_record_ids")
    else:
        if len(set(map(str, children))) != len(children):
            add("DUPLICATE_RECORD_IDS", "child_record_ids contains the same ID more than once", "child_record_ids")
        if len(children) > 1:
            add("MULTIPLE_CHILDREN_UNSUPPORTED", "only one child per merge is supported", "child_record_ids")
        else:
            child = children[0]
            if not is_valid_record_id(child):
                add("MALFORMED_RECORD_ID", "child record ID must be a numeric string of at most 50 digits", "child_record_ids[0]")
    master_ok = is_valid_record_id(master)
    child_ok = child is not None and is_valid_record_id(child)
    if master_ok and child_ok:
        if master == child:
            add("SAME_RECORD", "master and child are the same record", "child_record_ids[0]")
        elif label is not None and set(label.record_ids) != {master, child}:
            if master not in label.record_ids:
                add("MASTER_NOT_IN_PAIR", "the master is not one of the two records in the labelled pair", "master_record_id")
            if child not in label.record_ids:
                add("CHILD_NOT_IN_PAIR", "the child is not one of the two records in the labelled pair", "child_record_ids[0]")

    # --- one valid, identical module -----------------------------------------------
    modules = (approval.master_module, approval.child_module)
    for name, value in zip(("master_module", "child_module"), modules):
        if value is None or value == "":
            add("MODULE_NOT_SPECIFIED", f"{name} is required", name)
        elif value not in spec.MODULE_ENUM:
            add("INVALID_MODULE", f"{name} {value!r} is not supported; allowed: {list(spec.MODULE_ENUM)}", name)
    both = all(isinstance(m, str) and m in spec.MODULE_ENUM for m in modules)
    if both and modules[0] != modules[1]:
        add("MODULE_MISMATCH", f"master ({modules[0]}) and child ({modules[1]}) belong to different modules", "child_module")
    module = modules[0] if both and modules[0] == modules[1] else None

    # --- explicitly selected replacement fields ------------------------------------
    warnings: list[str] = []
    raw = approval.replace_fields
    selected: list[str] = []
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        add("INVALID_FIELD_SELECTION", "replace_fields must be a list of field API names", "replace_fields")
    else:
        for index, name in enumerate(raw):
            if not isinstance(name, str) or FIELD_NAME.fullmatch(name) is None:
                add("INVALID_FIELD_SELECTION",
                    "each selected field must be a plain API-name string (file/image fields with _data are not supported)",
                    f"replace_fields[{index}]")
            else:
                selected.append(name)
        if len(set(selected)) != len(selected):
            add("DUPLICATE_FIELD", "a field is selected more than once", "replace_fields")
        if len(selected) > MAX_REPLACE_FIELDS:
            add("TOO_MANY_FIELDS", f"at most {MAX_REPLACE_FIELDS} fields can be replaced", "replace_fields")
        if module is not None:
            issues.extend(module_field_issues(module, selected))
    if not selected:
        warnings.append("No replacement fields selected: the master record keeps all of its own values.")

    # --- snapshots needed for the preview -------------------------------------------
    master_values = snapshots.get(master) if master_ok else None
    child_values = snapshots.get(child) if child_ok else None
    for who, rid, values in (("master", master, master_values), ("child", child, child_values)):
        if is_valid_record_id(rid) and values is None:
            add("SNAPSHOT_MISSING", f"no stored values for the {who} record, so no preview can be shown", "snapshot")
    if child_values is not None:
        for name in selected:
            if name not in child_values:
                add("UNKNOWN_FIELD", f"{name} is not a field in the child record's stored values", f"replace_fields.{name}")

    if issues:
        raise MergeValidationError(issues)

    request = merge_request(module, master, child, selected)
    if label.label_source in ("owner_attested_bulk_confirmation", "simulated_owner_instruction"):
        warnings.append(f"Label source '{label.label_source}' is not independently verified review; it does not authorise a merge.")
    if label.owner_override:
        warnings.append("This label is an owner override of a simulated assessment.")
    preview = build_preview(master_values, child_values, tuple(selected))
    warnings += [f"{f.field}: {f.note}" for f in preview if f.note]
    return MergePlan(
        pair_id=label.pair_id, module=module, master_record_id=master, child_record_id=child,
        label=label, approved_by=approval.approved_by.strip(), approved_at=approval.approved_at,
        request=request, status_check=status_request(module, master),
        fields=preview, warnings=tuple(warnings),
        required_scope_post=required_scope(module, "POST"), required_scope_get=required_scope(module, "GET"),
    )
