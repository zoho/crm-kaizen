"""Bulk dry-run manifest for independently approved Lead merge pairs (offline, synthetic data only)."""

from __future__ import annotations

import copy
import csv
import hashlib
import json
import stat
from dataclasses import replace
from pathlib import Path

import pytest
from test_merge import no_network  # noqa: F401  (fixture: any network attempt fails the test)

from zoho_dedupe.merge import (
    MergeInputError,
    MergeValidationError,
    load_labels,
    load_snapshots,
    prepare_merge,
)
from zoho_dedupe.merge import bulk_plan
from zoho_dedupe.merge.approval_csv import TEMPLATE_COLUMNS, build_approval, read_approval_csv
from zoho_dedupe.merge.bulk_plan import (
    BLOCKED,
    MCP_TOOL,
    PLANNED,
    build_bulk_manifest,
    canonical_json,
    duplicate_components,
    generate_bulk_template,
    independent_pair_ids,
    load_manifest,
    main,
    mcp_arguments,
    plan_from_files,
    seal,
    sha256_hex,
    validate_mcp_arguments,
    validate_pair_details,
    verify_manifest,
    write_manifest,
)

FIXTURES = Path(__file__).parent / "fixtures" / "merge"
LABELS_PATH = FIXTURES / "consolidated_labels.csv"
SNAPSHOT_PATH = FIXTURES / "snapshot.json"
LABELS = load_labels(LABELS_PATH)
SNAPSHOTS = load_snapshots(SNAPSHOT_PATH)
APPROVED_AT = "2026-12-20T16:30:00+05:30"
CREATED_AT = "2026-12-21T07:00:00+05:30"
HEADER = "pair_id,left_record_id,right_record_id,engine_classification,engine_score,human_decision,label_source,reviewer_comments,owner_override\n"
A, B = "9000000000000000001", "9000000000000000002"  # pair-synth-001: A is the child, B the master
G, H = "9000000000000000007", "9000000000000000008"  # pair-synth-004: G is the child, H the master


def approved_row(pair_id: str, left: str, right: str, master: str, child: str, *, fields: str = "Company",
                 source: str = "simulated_owner_instruction", classification: str = "EXACT_DUPLICATE",
                 score: str = "100.0", **overrides: str) -> dict[str, str]:
    row = {column: "" for column in TEMPLATE_COLUMNS}
    row.update(
        pair_id=pair_id, left_record_id=left, right_record_id=right, label_source=source,
        engine_classification=classification, engine_score=score, master_record_id=master, child_record_id=child,
        replace_fields=fields, approved="true", approved_by="Synthetic Reviewer", approved_at=APPROVED_AT,
        duplicate_confirmed="true",
    )
    row.update(overrides)
    return row


def _with_overrides(row: dict[str, str], overrides: dict[str, str]) -> dict[str, str]:
    overrides = dict(overrides)
    if "fields" in overrides:  # shorthand for the replace_fields column
        overrides["replace_fields"] = overrides.pop("fields")
    row.update(overrides)
    return row


def row_001(**overrides: str) -> dict[str, str]:
    return _with_overrides(approved_row("pair-synth-001", A, B, B, A), overrides)


def row_004(**overrides: str) -> dict[str, str]:
    row = approved_row("pair-synth-004", G, H, H, G, source="owner_attested_bulk_confirmation", score="99.0")
    return _with_overrides(row, overrides)


def manifest_for(*rows: dict[str, str], labels=LABELS, snapshots=SNAPSHOTS, created_at: str = CREATED_AT) -> dict:
    return build_bulk_manifest(labels, list(rows), snapshots, created_at=created_at)


def write_rows(path: Path, rows) -> Path:
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=TEMPLATE_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    return path


def labels_from(tmp_path: Path, rows: list[str]):
    path = tmp_path / "labels.csv"
    path.write_text(HEADER + "".join(rows), encoding="utf-8")
    return load_labels(path)


def label_line(pair_id: str, left: str, right: str, decision: str = "DUPLICATE") -> str:
    return f"{pair_id},{left},{right},EXACT_DUPLICATE,100.0,{decision},simulated_owner_instruction,,false\n"


def snapshot_for(*ids: str) -> dict[str, dict[str, str | None]]:
    return {rid: {"Company": f"Company {rid}", "Phone": "+1 555-0100", "Mobile": None} for rid in ids}


def op_codes(op: dict) -> set[str]:
    return {issue["code"] for issue in op["validation_issues"]}


def test_pair_details_cross_check_accepts_the_binding_pair(tmp_path: Path) -> None:
    pair_details = tmp_path / "pair_details.csv"
    pair_details.write_text(
        "pair_result_id,left_record_id,right_record_id,classification,score\n"
        "pair-synth-001,9000000000000000001,9000000000000000002,EXACT_DUPLICATE,100.0\n",
        encoding="utf-8",
    )
    issues = validate_pair_details({"pair-synth-001": LABELS["pair-synth-001"]}, pair_details)
    assert issues == []


def test_pair_details_cross_check_rejects_mismatched_ids(tmp_path: Path) -> None:
    pair_details = tmp_path / "pair_details.csv"
    pair_details.write_text(
        "pair_result_id,left_record_id,right_record_id,classification,score\n"
        "pair-synth-001,9000000000000000001,9000000000000099999,EXACT_DUPLICATE,100.0\n",
        encoding="utf-8",
    )
    issues = validate_pair_details(LABELS, pair_details)
    assert "PAIR_ID_MISMATCH" in {issue.code for issue in issues}


def test_local_review_provenance_is_not_treated_as_authentication() -> None:
    row = row_001(source="local_review_ui")
    labels = copy.deepcopy(LABELS)
    local_label = labels["pair-synth-001"]
    labels["pair-synth-001"] = replace(local_label, label_source="local_review_ui")
    operation = build_bulk_manifest(labels, [row], SNAPSHOTS, created_at=CREATED_AT)["operations"][0]
    assert operation["approval"]["label_verification"] == "SELF_DECLARED_REVIEWER_NOT_AUTHENTICATED"


def test_target_organisation_is_sealed_and_mismatch_is_rejected() -> None:
    manifest = build_bulk_manifest(
        LABELS, [row_001()], SNAPSHOTS, created_at=CREATED_AT,
        target_organisation_id="123456789", runtime_organisation_id="123456789")
    assert manifest["target_organisation_id"] == "123456789"
    assert verify_manifest(manifest) == []
    with pytest.raises(MergeInputError, match="does not match"):
        build_bulk_manifest(
            LABELS, [row_001()], SNAPSHOTS, created_at=CREATED_AT,
            target_organisation_id="123456789", runtime_organisation_id="987654321")


# ------------------------------------------------------- independent pairs ---


def test_two_independent_pairs_become_two_planned_operations() -> None:
    manifest = manifest_for(row_001(), row_004())

    assert [op["operation_id"] for op in manifest["operations"]] == ["op-0001", "op-0002"]
    assert [op["sequence"] for op in manifest["operations"]] == [1, 2]
    assert [op["planning_status"] for op in manifest["operations"]] == [PLANNED, PLANNED]
    assert [op["pair_id"] for op in manifest["operations"]] == ["pair-synth-001", "pair-synth-004"]
    first, second = manifest["operations"]
    assert (first["master_record_id"], first["child_record_id"], first["replace_fields"]) == (B, A, ["Company"])
    assert (second["master_record_id"], second["child_record_id"], second["replace_fields"]) == (H, G, ["Company"])
    assert first["mcp_arguments"] == {
        "path_variables": {"module": "Leads", "masterRecordId": B},
        "body": {"merge": [{"data": [{"id": A, "_fields": [{"api_name": "Company"}]}]}]},
    }
    assert first["mcp_tool"] == second["mcp_tool"] == MCP_TOOL == "ZohoCRM_mergeRecords"
    assert first["request_sha256"] != second["request_sha256"]
    assert manifest["summary"] == {
        "csv_rows": 2, "approved_rows": 2, "not_approved_rows": 0, "operations": 2, "planned": 2, "blocked": 0,
        "issue_codes": {},
    }
    assert verify_manifest(manifest) == []


def test_request_hash_uses_the_canonical_rule_of_the_executed_synthetic_merge() -> None:
    known = {
        "path_variables": {"module": "Leads", "masterRecordId": "9300000000000000001"},
        "body": {"merge": [{"data": [{"id": "9300000000000000002", "_fields": [{"api_name": "Designation"}]}]}]},
    }
    assert sha256_hex(canonical_json(known)) == "6e5838f0d5b37c3b1d91ef09b7e7eb013f4c617afc54a42b101a7a74100c3cfe"
    operation = manifest_for(row_001())["operations"][0]
    assert operation["request_sha256"] == sha256_hex(canonical_json(operation["mcp_arguments"]))


def test_mcp_arguments_are_copied_from_the_existing_merge_plan() -> None:
    row = row_001()
    plan = prepare_merge(LABELS, build_approval([row], LABELS, SNAPSHOTS), SNAPSHOTS)
    operation = manifest_for(row)["operations"][0]

    assert operation["mcp_arguments"] == {
        "path_variables": {"module": plan.module, "masterRecordId": plan.master_record_id},
        "body": plan.request.body,
    }
    text = json.dumps(operation["mcp_arguments"])
    for forbidden in ("feature", "_data", "master_record_fields", "query_params"):
        assert forbidden not in text
    assert operation["dry_run"]["status"] == "VALID"
    assert (operation["dry_run"]["executed"], operation["dry_run"]["network_calls"],
            operation["dry_run"]["crm_modified"]) == (False, 0, False)
    assert operation["dry_run"]["schema_validation"] == {"valid": True, "issues": []}
    assert operation["dry_run"]["required_oauth_scopes"] == {
        "merge_post": "ZohoCRM.modules.leads.WRITE",
        "status_get": "ZohoCRM.modules.leads.READ",
    }
    assert operation["dry_run"]["oauth_scope_alternatives"] == {
        "merge_post": ["ZohoCRM.modules.leads.WRITE", "ZohoCRM.modules.leads.ALL"],
        "status_get": ["ZohoCRM.modules.leads.READ", "ZohoCRM.modules.leads.ALL"],
    }


def test_snapshot_fingerprint_covers_only_the_pair_and_changes_with_the_snapshot() -> None:
    operation = manifest_for(row_001())["operations"][0]
    assert operation["snapshot_fingerprint"] == sha256_hex(canonical_json({B: SNAPSHOTS[B], A: SNAPSHOTS[A]}))

    changed = copy.deepcopy(SNAPSHOTS)
    changed[A]["Company"] = "Changed Co"
    assert manifest_for(row_001(), snapshots=changed)["operations"][0]["snapshot_fingerprint"] != operation["snapshot_fingerprint"]
    other = copy.deepcopy(SNAPSHOTS)
    other[G]["Company"] = "Unrelated change"
    assert manifest_for(row_001(), snapshots=other)["operations"][0]["snapshot_fingerprint"] == operation["snapshot_fingerprint"]


def test_operations_are_planned_independently_of_each_other() -> None:
    alone = manifest_for(row_001())["operations"][0]
    together = manifest_for(row_001(), row_004())["operations"][0]
    reversed_order = manifest_for(row_004(), row_001())["operations"][1]
    for field in ("mcp_arguments", "request_sha256", "snapshot_fingerprint", "dry_run"):
        assert alone[field] == together[field] == reversed_order[field]


def test_blocked_row_is_reported_and_does_not_affect_unrelated_pairs() -> None:
    alone = manifest_for(row_001())["operations"][0]
    manifest = manifest_for(row_001(), row_004(master_record_id=""))

    good, bad = manifest["operations"]
    assert good["planning_status"] == PLANNED and good["request_sha256"] == alone["request_sha256"]
    assert bad["planning_status"] == BLOCKED
    assert "MASTER_NOT_SELECTED" in op_codes(bad)
    assert (bad["mcp_tool"], bad["mcp_arguments"], bad["request_sha256"], bad["snapshot_fingerprint"]) == (None,) * 4
    assert manifest["summary"]["planned"] == 1 and manifest["summary"]["blocked"] == 1
    assert manifest["summary"]["issue_codes"]["MASTER_NOT_SELECTED"] == 1
    assert verify_manifest(manifest) == []


def test_unapproved_rows_are_listed_and_never_planned() -> None:
    manifest = manifest_for(row_001(), row_004(approved="false"))
    assert [op["pair_id"] for op in manifest["operations"]] == ["pair-synth-001"]
    assert manifest["not_approved_rows"] == [{"csv_row": 3, "pair_id": "pair-synth-004"}]
    assert manifest["summary"]["not_approved_rows"] == 1


def test_no_approved_row_is_an_error_not_an_empty_manifest() -> None:
    with pytest.raises(MergeInputError, match="no row has approved=true"):
        manifest_for(row_001(approved=""), row_004(approved="false"))


# ------------------------------------------------------- invalid approvals ---


@pytest.mark.parametrize(("row", "code"), [
    (row_001(approved="yes"), "APPROVED_VALUE_INVALID"),
    (row_001(approved_by=""), "APPROVAL_INCOMPLETE"),
    (row_001(approved_at="2026-12-20T16:30:00"), "APPROVAL_INCOMPLETE"),
    (row_001(approved_at=""), "APPROVAL_INCOMPLETE"),
    (row_001(duplicate_confirmed=""), "DUPLICATE_NOT_CONFIRMED"),
    (row_001(master_record_id=""), "MASTER_NOT_SELECTED"),
    (row_001(child_record_id=""), "CHILD_NOT_SELECTED"),
    (row_001(master_record_id="9000000000000000005"), "MASTER_NOT_IN_PAIR"),
    (row_001(child_record_id=B), "SAME_RECORD"),
    (row_001(child_record_id=f"{A};{B}"), "MALFORMED_RECORD_ID"),
    (row_001(left_record_id=B, right_record_id=A), "PAIR_ID_MISMATCH"),
    (row_001(fields=""), "REPLACE_FIELDS_EMPTY"),
    (row_001(fields="Company;"), "REPLACE_FIELDS_MALFORMED"),
    (row_001(fields="Company;Company"), "DUPLICATE_FIELD"),
    (row_001(fields="Nickname"), "UNKNOWN_FIELD"),
    (row_001(fields="bad-name"), "INVALID_FIELD_SELECTION"),
    (row_001(fields="Mobile"), "EMPTY_CHILD_VALUE_NOT_ACKNOWLEDGED"),
    (row_001(label_source="independent_review"), "PROVENANCE_MISMATCH"),
    (row_001(engine_classification="POSSIBLE_DUPLICATE"), "PROVENANCE_MISMATCH"),
    (row_001(pair_id="pair-missing"), "LABEL_NOT_FOUND"),
    (approved_row("pair-synth-002", "9000000000000000003", "9000000000000000004", "9000000000000000004",
                  "9000000000000000003", classification="PROBABLE_DUPLICATE", score="95.45"), "NOT_DUPLICATE_REJECTED"),
    (approved_row("pair-synth-003", "9000000000000000005", "9000000000000000006", "9000000000000000006",
                  "9000000000000000005", classification="PROBABLE_DUPLICATE", score="96.0", fields="First_Name"),
     "INSUFFICIENT_INFORMATION_REJECTED"),
])
def test_invalid_approval_rows_are_blocked_with_the_reason(row: dict[str, str], code: str) -> None:
    manifest = manifest_for(row)
    operation = manifest["operations"][0]
    assert operation["planning_status"] == BLOCKED
    assert code in op_codes(operation)
    assert operation["mcp_arguments"] is None and operation["request_sha256"] is None
    assert verify_manifest(manifest) == []


def test_empty_child_value_can_be_acknowledged_explicitly_and_is_then_planned() -> None:
    operation = manifest_for(row_001(fields="Mobile", acknowledge_empty_child_fields="Mobile"))["operations"][0]
    assert operation["planning_status"] == PLANNED
    assert operation["approval"]["acknowledged_empty_child_fields"] == ["Mobile"]
    assert any("child value is empty" in warning for warning in operation["dry_run"]["warnings"])


def test_score_formatting_by_a_spreadsheet_does_not_cause_a_provenance_mismatch() -> None:
    assert manifest_for(row_001(engine_score="100"))["operations"][0]["planning_status"] == PLANNED


def test_provenance_is_kept_visible_and_never_presented_as_verified() -> None:
    first, second = manifest_for(row_001(), row_004())["operations"]
    assert first["approval"]["label_source"] == "simulated_owner_instruction"
    assert second["approval"]["label_source"] == "owner_attested_bulk_confirmation"
    for op in (first, second):
        assert op["approval"]["label_verification"] == "NOT_INDEPENDENTLY_VERIFIED"
        assert op["approval"]["duplicate_confirmed"] is True
        assert "never merge authorisation" in op["approval"]["authorisation"]
        assert any("does not authorise a merge" in warning for warning in op["dry_run"]["warnings"])
    assert (first["approval"]["approved_by"], first["approval"]["approved_at"]) == ("Synthetic Reviewer", APPROVED_AT)


def test_a_label_alone_never_creates_an_operation() -> None:
    blank = row_001(approved="", approved_by="", approved_at="", duplicate_confirmed="")
    with pytest.raises(MergeInputError):
        manifest_for(blank)
    assert manifest_for(row_001(), blank)["summary"]["operations"] == 1


# -------------------------------------------------- groups and conflicts ---


def test_groups_of_three_are_blocked_but_independent_pairs_are_planned(tmp_path: Path) -> None:
    labels = labels_from(tmp_path, [
        label_line("g-1", "101", "102"), label_line("g-2", "101", "103"), label_line("g-3", "102", "103"),
        label_line("p-1", "201", "202"),
    ])
    snapshots = snapshot_for("101", "102", "103", "201", "202")
    rows = [
        approved_row("g-1", "101", "102", "101", "102"), approved_row("g-2", "101", "103", "101", "103"),
        approved_row("g-3", "102", "103", "102", "103"), approved_row("p-1", "201", "202", "201", "202"),
    ]
    manifest = manifest_for(*rows, labels=labels, snapshots=snapshots)

    group_ops = manifest["operations"][:3]
    assert all(op["planning_status"] == BLOCKED and "GROUP_NOT_SUPPORTED" in op_codes(op) for op in group_ops)
    assert all("group of 3 records" in op["validation_issues"][0]["message"] for op in group_ops)
    assert manifest["operations"][3]["planning_status"] == PLANNED
    assert verify_manifest(manifest) == []


def test_a_chain_with_missing_cross_pair_decisions_is_blocked(tmp_path: Path) -> None:
    labels = labels_from(tmp_path, [label_line("c-1", "301", "302"), label_line("c-2", "302", "303")])
    manifest = manifest_for(
        approved_row("c-1", "301", "302", "301", "302"), labels=labels, snapshots=snapshot_for("301", "302", "303"))
    operation = manifest["operations"][0]
    assert operation["planning_status"] == BLOCKED
    assert "GROUP_NOT_SUPPORTED" in op_codes(operation)
    assert "missing or non-DUPLICATE cross-pair decisions" in operation["validation_issues"][0]["message"]


def test_group_with_a_not_duplicate_cross_pair_is_still_blocked(tmp_path: Path) -> None:
    labels = labels_from(tmp_path, [
        label_line("n-1", "401", "402"), label_line("n-2", "402", "403"), label_line("n-3", "401", "403", "NOT_DUPLICATE"),
    ])
    components = duplicate_components(labels)
    assert [(c.size, c.fully_cross_labelled) for c in components] == [(3, False)]
    manifest = manifest_for(
        approved_row("n-1", "401", "402", "401", "402"), labels=labels, snapshots=snapshot_for("401", "402", "403"))
    assert "GROUP_NOT_SUPPORTED" in op_codes(manifest["operations"][0])


def test_conflicting_decisions_for_the_same_record_pair_block_the_row(tmp_path: Path) -> None:
    labels = labels_from(tmp_path, [label_line("x-1", "501", "502"), label_line("x-2", "502", "501", "NOT_DUPLICATE")])
    manifest = manifest_for(
        approved_row("x-1", "501", "502", "501", "502"), labels=labels, snapshots=snapshot_for("501", "502"))
    assert op_codes(manifest["operations"][0]) == {"LABEL_CONFLICT"}
    assert independent_pair_ids(labels) == []


def test_a_record_cannot_take_part_in_two_operations(tmp_path: Path) -> None:
    labels = labels_from(tmp_path, [label_line("d-1", "601", "602"), label_line("d-2", "602", "601"), label_line("ok", "701", "702")])
    snapshots = snapshot_for("601", "602", "701", "702")
    manifest = manifest_for(
        approved_row("d-1", "601", "602", "601", "602"), approved_row("d-2", "602", "601", "602", "601"),
        approved_row("ok", "701", "702", "701", "702"), labels=labels, snapshots=snapshots)

    first, second, third = manifest["operations"]
    assert "RECORD_IN_MULTIPLE_OPERATIONS" in op_codes(first) and "op-0002" in first["validation_issues"][-1]["message"]
    assert "RECORD_IN_MULTIPLE_OPERATIONS" in op_codes(second)
    assert third["planning_status"] == PLANNED


def test_the_same_pair_in_two_rows_blocks_both_rows() -> None:
    manifest = manifest_for(row_001(), row_001(fields="Website"))
    for operation in manifest["operations"]:
        assert operation["planning_status"] == BLOCKED
        assert {"DUPLICATE_PAIR_ROW", "RECORD_IN_MULTIPLE_OPERATIONS"} <= op_codes(operation)


def test_duplicate_components_and_independent_pairs(tmp_path: Path) -> None:
    labels = labels_from(tmp_path, [
        label_line("g-1", "101", "102"), label_line("g-2", "101", "103"), label_line("g-3", "102", "103"),
        label_line("p-1", "201", "202"), label_line("n-1", "301", "302", "NOT_DUPLICATE"),
        label_line("i-1", "401", "402", "INSUFFICIENT_INFORMATION"),
    ])
    assert [(c.records, c.fully_cross_labelled) for c in duplicate_components(labels)] == [
        (("101", "102", "103"), True), (("201", "202"), True)]
    assert independent_pair_ids(labels) == ["p-1"]


# ---------------------------------------------------------------- template ---


def test_bulk_template_lists_only_independent_duplicate_pairs_with_blank_reviewer_columns(tmp_path: Path) -> None:
    labels = labels_from(tmp_path, [
        label_line("g-1", "101", "102"), label_line("g-2", "101", "103"), label_line("g-3", "102", "103"),
        label_line("p-1", "201", "202"), label_line("n-1", "301", "302", "NOT_DUPLICATE"),
        label_line("i-1", "401", "402", "INSUFFICIENT_INFORMATION"),
    ])
    rows, excluded = generate_bulk_template(labels)

    assert [row["pair_id"] for row in rows] == ["p-1"]
    assert [item["pair_id"] for item in excluded] == ["g-1", "g-2", "g-3"]
    assert all("group of 3 records" in item["reason"] for item in excluded)
    row = rows[0]
    assert (row["left_record_id"], row["right_record_id"], row["label_source"], row["engine_classification"],
            row["engine_score"]) == ("201", "202", "simulated_owner_instruction", "EXACT_DUPLICATE", "100.0")
    for column in TEMPLATE_COLUMNS[6:]:
        assert row[column] == ""
    everything, none_excluded = generate_bulk_template(labels, include_group_pairs=True)
    assert [r["pair_id"] for r in everything] == ["g-1", "g-2", "g-3", "p-1"] and none_excluded == []


def test_bulk_template_fails_when_no_independent_pair_exists(tmp_path: Path) -> None:
    labels = labels_from(tmp_path, [label_line("g-1", "101", "102"), label_line("g-2", "102", "103")])
    with pytest.raises(MergeInputError, match="no independent two-record DUPLICATE pair"):
        generate_bulk_template(labels)


def test_template_command_writes_a_private_template_that_the_planner_can_read(tmp_path: Path, capsys) -> None:
    out = tmp_path / "out" / "bulk_approval.csv"
    assert main(["template", "--labels", str(LABELS_PATH), "--output", str(out)]) == 0
    assert "Wrote 2 independent DUPLICATE pair(s)" in capsys.readouterr().out
    assert stat.S_IMODE(out.stat().st_mode) == 0o600 and stat.S_IMODE(out.parent.stat().st_mode) == 0o700
    rows = read_approval_csv(out)
    assert [row["pair_id"] for row in rows] == ["pair-synth-001", "pair-synth-004"]
    assert all(row["approved"] == "" and row["master_record_id"] == "" for row in rows)
    with pytest.raises(MergeInputError):  # nothing is approved, so there is nothing to plan
        build_bulk_manifest(LABELS, rows, SNAPSHOTS)
    assert main(["template", "--labels", str(LABELS_PATH), "--output", str(out)]) == 1  # never overwrites


# ----------------------------------------------- determinism and the seal ---


def test_manifest_is_deterministic_and_sealed() -> None:
    first = manifest_for(row_001(), row_004())
    second = manifest_for(row_001(), row_004())
    assert first == second and first["manifest_sha256"] == second["manifest_sha256"]
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    body = {key: value for key, value in first.items() if key != "manifest_sha256"}
    assert first["manifest_sha256"] == hashlib.sha256(canonical_json(body).encode()).hexdigest()
    assert manifest_for(row_001(), row_004(), created_at="2026-12-21T08:00:00+05:30")["manifest_sha256"] != first["manifest_sha256"]
    assert (first["mode"], first["manifest_version"], first["executed"], first["network_calls"], first["crm_modified"],
            first["credentials_used"], first["mcp_invoked"]) == ("DRY_RUN_MANIFEST", 1, False, 0, False, False, False)


def test_created_at_needs_a_time_zone() -> None:
    with pytest.raises(MergeInputError, match="time zone"):
        manifest_for(row_001(), created_at="2026-12-21T07:00:00")


def test_any_modification_of_the_manifest_is_detected() -> None:
    manifest = manifest_for(row_001(), row_004())

    def issues(mutate) -> set[str]:
        changed = copy.deepcopy(manifest)
        mutate(changed)
        return {issue.code for issue in verify_manifest(changed)}

    assert "MANIFEST_HASH_MISMATCH" in issues(lambda m: m["operations"][0].update(replace_fields=["Website"]))
    assert "MANIFEST_HASH_MISMATCH" in issues(lambda m: m["operations"][0]["mcp_arguments"]["path_variables"].update(masterRecordId="1"))
    assert "MANIFEST_NOT_DRY_RUN" in issues(lambda m: m.update(executed=True))
    assert "MANIFEST_NOT_DRY_RUN" in issues(lambda m: m.update(network_calls=1))
    assert "MANIFEST_NOT_DRY_RUN" in issues(lambda m: m.update(mcp_invoked=True))

    def forge(m) -> None:  # re-sealed, so only the request hash can catch it
        m["operations"][0]["mcp_arguments"]["body"]["merge"][0]["data"][0]["_fields"] = [{"api_name": "Website"}]
        m["operations"][0]["replace_fields"] = ["Website"]
        m.update(seal(m))
    assert "REQUEST_HASH_MISMATCH" in issues(forge)

    def unblock(m) -> None:
        m["operations"][0]["planning_status"] = "EXECUTED"
        m.update(seal(m))
    assert "MANIFEST_MALFORMED" in issues(unblock)


def test_a_resealed_manifest_cannot_smuggle_unsupported_mcp_arguments() -> None:
    manifest = manifest_for(row_001())
    for mutate in (
        lambda args: args.update(query_params={"feature": "web_record_approval"}),
        lambda args: args["body"]["merge"][0].update(master_record_fields=[{"api_name": "Company"}]),
        lambda args: args["body"]["merge"][0]["data"][0]["_fields"][0].update(_data=None),
        lambda args: args["body"]["merge"][0]["data"].append({"id": "9000000000000000009", "_fields": [{"api_name": "Company"}]}),
        lambda args: args["path_variables"].update(module="Contacts"),
    ):
        forged = copy.deepcopy(manifest)
        mutate(forged["operations"][0]["mcp_arguments"])
        forged["operations"][0]["request_sha256"] = sha256_hex(canonical_json(forged["operations"][0]["mcp_arguments"]))
        forged.update(seal(forged))
        assert "MCP_ARGUMENTS_INVALID" in {issue.code for issue in verify_manifest(forged)}


@pytest.mark.parametrize("mutate", [
    lambda a: a["body"]["merge"][0]["data"][0].update(_fields=[]),
    lambda a: a["body"]["merge"][0]["data"][0].update(id=a["path_variables"]["masterRecordId"]),
    lambda a: a["body"]["merge"][0]["data"][0]["_fields"].append({"api_name": "Company"}),
    lambda a: a["path_variables"].update(masterRecordId="abc"),
    lambda a: a["body"]["merge"].append({"data": []}),
])
def test_mcp_argument_validation_rejects_unsupported_shapes(mutate) -> None:
    arguments = copy.deepcopy(manifest_for(row_001())["operations"][0]["mcp_arguments"])
    assert validate_mcp_arguments(arguments) == []
    mutate(arguments)
    assert validate_mcp_arguments(arguments)


def test_an_operation_whose_mcp_arguments_fail_validation_is_blocked_without_a_request(monkeypatch) -> None:
    monkeypatch.setattr(bulk_plan, "validate_mcp_arguments", lambda arguments: [bulk_plan.Issue("MCP_ARGUMENTS_INVALID", "forced")])
    manifest = manifest_for(row_001())
    operation = manifest["operations"][0]
    assert operation["planning_status"] == BLOCKED and op_codes(operation) == {"MCP_ARGUMENTS_INVALID"}
    assert (operation["mcp_tool"], operation["mcp_arguments"], operation["request_sha256"], operation["dry_run"]) == (None,) * 4


def test_mcp_arguments_function_only_copies_the_plan() -> None:
    plan = {"module": "Leads", "master_record_id": B, "request": {"body": {"merge": [{"data": [{"id": A}]}]}}}
    arguments = mcp_arguments(plan)
    arguments["body"]["merge"][0]["data"][0]["id"] = "changed"
    assert plan["request"]["body"]["merge"][0]["data"][0]["id"] == A


# -------------------------------------------------------- files and limits ---


def test_plan_from_files_records_source_hashes_and_leaves_the_inputs_untouched(tmp_path: Path) -> None:
    approval = write_rows(tmp_path / "approval.csv", [row_001(), row_004()])
    inputs = {"labels": LABELS_PATH, "approval_csv": approval, "snapshot": SNAPSHOT_PATH}
    before = {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in inputs.items()}

    manifest = plan_from_files(LABELS_PATH, approval, SNAPSHOT_PATH, created_at=CREATED_AT)

    assert {name: manifest["sources"][name]["sha256"] for name in inputs} == before
    assert {name: manifest["sources"][name]["file"] for name in inputs} == {name: path.name for name, path in inputs.items()}
    assert {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in inputs.items()} == before
    assert str(tmp_path) not in json.dumps(manifest)
    assert manifest == plan_from_files(LABELS_PATH, approval, SNAPSHOT_PATH, created_at=CREATED_AT)


def test_review_queue_csv_is_refused_as_a_snapshot(tmp_path: Path) -> None:
    approval = write_rows(tmp_path / "approval.csv", [row_001()])
    with pytest.raises(MergeInputError, match="not a snapshot"):
        plan_from_files(LABELS_PATH, approval, LABELS_PATH)


def test_bulk_planning_limit_fails_closed(monkeypatch) -> None:
    monkeypatch.setattr(bulk_plan, "MAX_BULK_OPERATIONS", 1)
    with pytest.raises(MergeInputError, match="exceed the bulk planning limit"):
        manifest_for(row_001(), row_004())


def test_manifest_is_written_private_read_only_and_never_overwritten(tmp_path: Path) -> None:
    manifest = manifest_for(row_001(), row_004())
    path = write_manifest(manifest, tmp_path / "bulk" / "manifest.json")

    assert stat.S_IMODE(path.stat().st_mode) == 0o400 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert load_manifest(path) == manifest
    with pytest.raises(MergeInputError, match="refusing to overwrite"):
        write_manifest(manifest, path)
    text = path.read_text(encoding="utf-8")
    for unexpected in ("http", "Authorization", "access_token", "client_secret", "refresh_token", "@"):
        assert unexpected not in text
    forged = copy.deepcopy(manifest)
    forged["executed"] = True
    with pytest.raises(MergeValidationError):
        write_manifest(forged, tmp_path / "bulk" / "forged.json")


def test_a_tampered_manifest_file_is_refused_when_loaded(tmp_path: Path) -> None:
    path = write_manifest(manifest_for(row_001()), tmp_path / "manifest.json")
    path.chmod(0o600)
    path.write_text(path.read_text(encoding="utf-8").replace('"Company"', '"Website"'), encoding="utf-8")
    with pytest.raises(MergeValidationError) as caught:
        load_manifest(path)
    assert "MANIFEST_HASH_MISMATCH" in {issue.code for issue in caught.value.issues}


# ------------------------------------------------------------ boundaries ---


def test_planning_makes_no_network_calls_and_executes_nothing(no_network, tmp_path: Path, capsys) -> None:
    approval = write_rows(tmp_path / "approval.csv", [row_001(), row_004()])
    out = tmp_path / "bulk" / "manifest.json"

    assert main(["plan", "--labels", str(LABELS_PATH), "--approval-csv", str(approval), "--snapshot", str(SNAPSHOT_PATH),
                 "--output", str(out), "--created-at", CREATED_AT]) == 0
    assert main(["verify", "--manifest", str(out)]) == 0

    assert no_network.calls == 0
    manifest = json.loads(out.read_text(encoding="utf-8"))
    assert (manifest["executed"], manifest["network_calls"], manifest["mcp_invoked"], manifest["crm_modified"]) == (False, 0, False, False)
    printed = capsys.readouterr().out
    assert "nothing was sent to the CRM" in printed and "PLANNED: 2  BLOCKED: 0" in printed


def test_there_is_no_execution_entry_point() -> None:
    public = {name for name in dir(bulk_plan) if not name.startswith("_")}
    assert not {name for name in public if name.startswith(("execute", "invoke", "send", "run_merge", "post_"))}
    with pytest.raises(SystemExit):
        main(["execute"])
    assert "future_execution_requirements" in manifest_for(row_001())
    assert any("never an automatic retry" in item for item in manifest_for(row_001())["future_execution_requirements"])
    requirements = manifest_for(row_001())["future_execution_requirements"]
    assert any("modules.leads.WRITE" in item and "modules.leads.ALL" in item for item in requirements)
    assert any("complete related-list coverage" in item for item in requirements)


def test_plan_command_writes_the_manifest_even_when_a_row_is_blocked(tmp_path: Path, capsys) -> None:
    approval = write_rows(tmp_path / "approval.csv", [row_001(), row_004(fields="Nickname")])
    out = tmp_path / "manifest.json"
    code = main(["plan", "--labels", str(LABELS_PATH), "--approval-csv", str(approval), "--snapshot", str(SNAPSHOT_PATH),
                 "--output", str(out), "--created-at", CREATED_AT])
    printed = capsys.readouterr().out

    assert code == 2 and out.exists()
    assert "PLANNED: 1  BLOCKED: 1" in printed and "UNKNOWN_FIELD" in printed
    manifest = load_manifest(out)
    assert [op["planning_status"] for op in manifest["operations"]] == [PLANNED, BLOCKED]
    assert main(["plan", "--labels", str(LABELS_PATH), "--approval-csv", str(approval), "--snapshot", str(SNAPSHOT_PATH),
                 "--output", str(out)]) == 1  # never overwrites a sealed manifest


def test_verify_command_rejects_a_modified_manifest(tmp_path: Path, capsys) -> None:
    path = write_manifest(manifest_for(row_001()), tmp_path / "manifest.json")
    path.chmod(0o600)
    path.write_text(path.read_text(encoding="utf-8").replace('"executed": false', '"executed": true'), encoding="utf-8")
    assert main(["verify", "--manifest", str(path)]) == 2
    assert "MANIFEST_NOT_DRY_RUN" in capsys.readouterr().out
