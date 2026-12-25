"""Reviewed labels -> approval CSV -> existing approval JSON -> existing dry run (offline, synthetic data only)."""

from __future__ import annotations

import csv
import hashlib
import json
import stat
from pathlib import Path

import pytest
from test_merge import no_network  # noqa: F401  (fixture: any network attempt fails the test)

from zoho_dedupe.merge import (
    MergeInputError,
    MergeValidationError,
    load_approvals,
    load_labels,
    load_snapshots,
    prepare_merge,
)
from zoho_dedupe.merge.approval_csv import (
    TEMPLATE_COLUMNS,
    approval_to_object,
    build_approval,
    convert_approval_csv,
    generate_template,
    load_merge_snapshots,
    main,
    prepare_from_approval_csv,
    read_approval_csv,
    write_approval_json,
    write_template,
)
from zoho_dedupe.merge.inputs import APPROVAL_KEYS

FIXTURES = Path(__file__).parent / "fixtures" / "merge"
LABELS_PATH = FIXTURES / "consolidated_labels.csv"
SNAPSHOT_PATH = FIXTURES / "snapshot.json"
LABELS = load_labels(LABELS_PATH)
SNAPSHOTS = load_snapshots(SNAPSHOT_PATH)
CHILD, MASTER = "9000000000000000001", "9000000000000000002"  # pair-synth-001: left is the child, right the master
APPROVED_AT = "2026-12-20T16:30:00+05:30"
REVIEWER_COLUMNS = TEMPLATE_COLUMNS[6:]


def completed(**overrides) -> dict[str, str]:
    row = {column: "" for column in TEMPLATE_COLUMNS}
    row.update(
        pair_id="pair-synth-001", left_record_id=CHILD, right_record_id=MASTER,
        label_source="simulated_owner_instruction", engine_classification="EXACT_DUPLICATE", engine_score="100.0",
        master_record_id=MASTER, child_record_id=CHILD, replace_fields="Company", approved="true",
        approved_by="Synthetic Reviewer", approved_at=APPROVED_AT, duplicate_confirmed="true",
    )
    row.update(overrides)
    return row


def write_rows(path: Path, rows, columns=TEMPLATE_COLUMNS) -> Path:
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
    return path


def codes(*rows: dict[str, str]) -> set[str]:
    with pytest.raises(MergeValidationError) as caught:
        build_approval(list(rows), LABELS, SNAPSHOTS)
    return {issue.code for issue in caught.value.issues}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ------------------------------------------------------------------ template ---


def test_template_has_the_documented_columns_and_only_duplicate_pairs() -> None:
    rows = generate_template(LABELS)

    assert TEMPLATE_COLUMNS == (
        "pair_id", "left_record_id", "right_record_id", "label_source", "engine_classification", "engine_score",
        "master_record_id", "child_record_id", "replace_fields", "approved", "approved_by", "approved_at",
        "duplicate_confirmed", "acknowledge_empty_child_fields",
    )
    assert [row["pair_id"] for row in rows] == ["pair-synth-001", "pair-synth-004"]
    assert all(list(row) == list(TEMPLATE_COLUMNS) for row in rows)


def test_not_duplicate_and_insufficient_information_decisions_never_appear() -> None:
    present = {row["pair_id"] for row in generate_template(LABELS)}
    assert {"pair-synth-002", "pair-synth-003"}.isdisjoint(present)
    for excluded in ("pair-synth-002", "pair-synth-003", "pair-unknown"):
        with pytest.raises(MergeInputError, match="no DUPLICATE label"):
            generate_template(LABELS, [excluded])


def test_nothing_is_selected_filled_in_or_pre_approved() -> None:
    for row in generate_template(LABELS):
        assert all(row[column] == "" for column in REVIEWER_COLUMNS)


def test_ids_and_label_provenance_are_preserved_and_visible() -> None:
    first, second = generate_template(LABELS)

    assert (first["left_record_id"], first["right_record_id"]) == (CHILD, MASTER)
    assert (first["label_source"], first["engine_classification"], first["engine_score"]) == (
        "simulated_owner_instruction", "EXACT_DUPLICATE", "100.0")
    assert second["label_source"] == "owner_attested_bulk_confirmation"
    assert (second["left_record_id"], second["right_record_id"]) == ("9000000000000000007", "9000000000000000008")


def test_pair_id_filter_limits_the_template() -> None:
    assert [r["pair_id"] for r in generate_template(LABELS, ["pair-synth-004"])] == ["pair-synth-004"]


def test_written_template_is_private_never_overwritten_and_leaves_the_labels_untouched(tmp_path) -> None:
    before = sha256(LABELS_PATH)
    path = write_template(generate_template(LABELS), tmp_path / "new_dir" / "template.csv")

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    with path.open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    assert list(rows[0]) == list(TEMPLATE_COLUMNS) and len(rows) == 2
    with pytest.raises(MergeInputError, match="refusing to overwrite"):
        write_template(generate_template(LABELS), path)
    assert sha256(LABELS_PATH) == before


def test_an_unedited_template_cannot_produce_an_approval(tmp_path) -> None:
    path = write_template(generate_template(LABELS), tmp_path / "t.csv")
    with pytest.raises(MergeValidationError) as caught:
        build_approval(read_approval_csv(path), LABELS, SNAPSHOTS)
    assert {i.code for i in caught.value.issues} == {"NO_APPROVED_ROW"}


# ---------------------------------------------------------------- conversion ---


def test_one_approved_row_becomes_exactly_the_existing_approval_json(tmp_path) -> None:
    approval = build_approval([completed(replace_fields="Company; City")], LABELS, SNAPSHOTS)
    obj = approval_to_object(approval)

    assert obj == {"approvals": [{
        "pair_id": "pair-synth-001", "master_record_id": MASTER, "child_record_ids": [CHILD],
        "master_module": "Leads", "child_module": "Leads", "replace_fields": ["Company", "City"],
        "approved": True, "approved_by": "Synthetic Reviewer", "approved_at": APPROVED_AT,
    }]}
    assert list(obj["approvals"][0]) == list(APPROVAL_KEYS)
    path = write_approval_json(approval, tmp_path / "approval.json")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert load_approvals(path) == [approval]  # read back by the unchanged loader
    with pytest.raises(MergeInputError, match="refusing to overwrite"):
        write_approval_json(approval, path)


def test_only_the_approved_row_is_used_when_other_template_rows_stay_blank(tmp_path) -> None:
    rows = [completed(), {**completed(pair_id="pair-synth-004"), **{c: "" for c in REVIEWER_COLUMNS}}]
    approval = convert_approval_csv(write_rows(tmp_path / "c.csv", rows), LABELS, SNAPSHOTS)
    assert approval.pair_id == "pair-synth-001"


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (completed(pair_id="pair-missing"), {"LABEL_NOT_FOUND"}),
        (completed(pair_id="pair-synth-002", left_record_id="9000000000000000003", right_record_id="9000000000000000004",
                   master_record_id="9000000000000000004", child_record_id="9000000000000000003"), {"NOT_DUPLICATE_REJECTED"}),
        (completed(pair_id="pair-synth-003", left_record_id="9000000000000000005", right_record_id="9000000000000000006",
                   master_record_id="9000000000000000006", child_record_id="9000000000000000005"),
         {"INSUFFICIENT_INFORMATION_REJECTED"}),
        (completed(left_record_id="9000000000000000003"), {"PAIR_ID_MISMATCH"}),
        (completed(right_record_id="9000000000000000009"), {"PAIR_ID_MISMATCH"}),
        (completed(master_record_id="MASTER-1"), {"MALFORMED_RECORD_ID"}),
        (completed(child_record_id="9.0e18"), {"MALFORMED_RECORD_ID"}),
        (completed(master_record_id="9000000000000000009"), {"MASTER_NOT_IN_PAIR"}),
        (completed(child_record_id="9000000000000000009"), {"CHILD_NOT_IN_PAIR"}),
        (completed(child_record_id=MASTER), {"SAME_RECORD"}),
        (completed(master_record_id=""), {"MASTER_NOT_SELECTED"}),
        (completed(child_record_id=""), {"CHILD_NOT_SELECTED"}),
        (completed(master_record_id="", child_record_id=""), {"MASTER_NOT_SELECTED", "CHILD_NOT_SELECTED"}),
    ],
)
def test_pair_label_and_master_child_problems_are_rejected(row, expected) -> None:
    assert expected <= codes(row)


def test_master_and_child_are_never_inferred_from_the_other_record() -> None:
    assert "CHILD_NOT_SELECTED" in codes(completed(child_record_id=""))   # master chosen, the other record is not assumed
    assert "MASTER_NOT_SELECTED" in codes(completed(master_record_id=""))  # child chosen, the other is not assumed


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (completed(approved=""), {"NO_APPROVED_ROW"}),
        (completed(approved="false"), {"NO_APPROVED_ROW"}),
        (completed(approved="yes"), {"APPROVED_VALUE_INVALID"}),
        (completed(approved="1"), {"APPROVED_VALUE_INVALID"}),
        (completed(approved_by=""), {"APPROVAL_INCOMPLETE"}),
        (completed(approved_at=""), {"APPROVAL_INCOMPLETE"}),
        (completed(approved_at="2026-12-20T16:30:00"), {"APPROVAL_INCOMPLETE"}),   # no time zone
        (completed(approved_at="2026-12-20"), {"APPROVAL_INCOMPLETE"}),
        (completed(approved_at="tomorrow"), {"APPROVAL_INCOMPLETE"}),
        (completed(duplicate_confirmed=""), {"DUPLICATE_NOT_CONFIRMED"}),
        (completed(duplicate_confirmed="false"), {"DUPLICATE_NOT_CONFIRMED"}),
    ],
)
def test_missing_or_invalid_approval_details_are_rejected(row, expected) -> None:
    assert expected <= codes(row)


@pytest.mark.parametrize(
    ("replace_fields", "expected"),
    [
        ("", {"REPLACE_FIELDS_EMPTY"}),
        (" ; ", {"REPLACE_FIELDS_EMPTY", "REPLACE_FIELDS_MALFORMED"}),
        ("Company;;City", {"REPLACE_FIELDS_MALFORMED"}),
        ("Company;", {"REPLACE_FIELDS_MALFORMED"}),
        ("Company;Company", {"DUPLICATE_FIELD"}),
        ("Company;bad-name", {"INVALID_FIELD_SELECTION"}),
        ("1Company", {"INVALID_FIELD_SELECTION"}),
        ("Company,City", {"INVALID_FIELD_SELECTION"}),   # a comma is not the separator
        ("Not_A_Field", {"UNKNOWN_FIELD"}),
    ],
)
def test_empty_duplicate_malformed_and_unknown_field_selections_are_rejected(replace_fields, expected) -> None:
    assert expected <= codes(completed(replace_fields=replace_fields))


def test_replacing_with_an_empty_child_value_needs_an_explicit_acknowledgement() -> None:
    assert "EMPTY_CHILD_VALUE_NOT_ACKNOWLEDGED" in codes(completed(replace_fields="Mobile"))
    assert "EMPTY_CHILD_VALUE_NOT_ACKNOWLEDGED" in codes(completed(replace_fields="Company;Website"))

    approval = build_approval([completed(replace_fields="Company;Mobile", acknowledge_empty_child_fields="Mobile")],
                              LABELS, SNAPSHOTS)
    assert approval.replace_fields == ["Company", "Mobile"]
    plan = prepare_merge(LABELS, approval, SNAPSHOTS)
    assert any("child value is empty" in warning for warning in plan.warnings)  # the risk stays visible in the report


def test_acknowledgements_must_match_the_selection() -> None:
    assert "ACKNOWLEDGED_FIELD_NOT_SELECTED" in codes(completed(acknowledge_empty_child_fields="Mobile"))
    assert "ACKNOWLEDGED_FIELDS_MALFORMED" in codes(
        completed(replace_fields="Mobile", acknowledge_empty_child_fields="Mobile;"))
    assert "EMPTY_CHILD_VALUE_NOT_ACKNOWLEDGED" in codes(
        completed(replace_fields="Mobile;Website", acknowledge_empty_child_fields="Mobile"))


def test_more_than_one_approved_row_is_rejected() -> None:
    second = completed(pair_id="pair-synth-004", left_record_id="9000000000000000007", right_record_id="9000000000000000008",
                       master_record_id="9000000000000000008", child_record_id="9000000000000000007",
                       label_source="owner_attested_bulk_confirmation", engine_classification="EXACT_DUPLICATE",
                       engine_score="99.0", replace_fields="Website")
    assert codes(completed(), second) == {"MULTIPLE_APPROVED_ROWS"}


def test_a_pair_listed_twice_is_rejected() -> None:
    assert "DUPLICATE_PAIR_ROW" in codes(completed(), completed(approved=""))


@pytest.mark.parametrize(
    "columns",
    [TEMPLATE_COLUMNS[:-1], (*TEMPLATE_COLUMNS, "notes"), (*TEMPLATE_COLUMNS, "approved")],
)
def test_the_approval_csv_header_must_match_the_template(tmp_path, columns) -> None:
    path = tmp_path / "bad.csv"
    path.write_text(",".join(columns) + "\n", encoding="utf-8")
    with pytest.raises(MergeInputError):
        read_approval_csv(path)
    with pytest.raises(MergeInputError, match="cannot read"):
        read_approval_csv(tmp_path / "missing.csv")


def test_a_row_with_extra_cells_is_rejected(tmp_path) -> None:
    path = write_rows(tmp_path / "c.csv", [completed()])
    path.write_text(path.read_text(encoding="utf-8").rstrip("\n") + ",unexpected\n", encoding="utf-8")
    with pytest.raises(MergeInputError, match="more cells"):
        read_approval_csv(path)


# ------------------------------------------------------------------ snapshots ---


def test_a_review_queue_or_labels_csv_is_not_accepted_as_a_snapshot(tmp_path) -> None:
    queue = tmp_path / "review_queue.csv"
    queue.write_text("pair_id,left_record_id,right_record_id,left_Company,right_Company,human_decision\n"
                     f"p,{CHILD},{MASTER},A,B,DUPLICATE\n", encoding="utf-8")
    for not_a_snapshot in (queue, LABELS_PATH):
        with pytest.raises(MergeInputError, match="not a snapshot"):
            load_merge_snapshots(not_a_snapshot)
    assert load_merge_snapshots(SNAPSHOT_PATH) == SNAPSHOTS


def test_pair_details_csv_remains_a_supported_snapshot(tmp_path) -> None:
    def evidence(field: str, left: str | None, right: str | None) -> str:
        return json.dumps([{"role_path": field.lower(), "left_values": [{"field": field, "original": left}],
                            "right_values": [{"field": field, "original": right}]}])
    path = tmp_path / "pair_details.csv"
    write_rows(path, [{"left_record_id": CHILD, "right_record_id": MASTER,
                       "comparison_evidence": evidence("Company", "Example Works", "Example Works Inc")}],
               columns=("left_record_id", "right_record_id", "comparison_evidence"))

    snapshots = load_merge_snapshots(path)
    assert snapshots[CHILD] == {"Company": "Example Works"} and snapshots[MASTER] == {"Company": "Example Works Inc"}
    approval = build_approval([completed()], LABELS, snapshots)
    assert approval.replace_fields == ["Company"]


# ------------------------------------------------------------------- dry run ---


def test_a_valid_row_yields_the_validated_request_and_the_existing_dry_run_report(no_network, tmp_path) -> None:  # noqa: F811
    approval_csv = write_rows(tmp_path / "completed.csv", [completed()])

    report, approval = prepare_from_approval_csv(LABELS_PATH, approval_csv, SNAPSHOT_PATH, data_center="com")

    assert no_network.calls == 0
    assert (report["mode"], report["executed"], report["network_calls"], report["crm_modified"],
            report["credentials_used"]) == ("DRY_RUN_ONLY", False, 0, False, False)
    plan = report["result"]["plan"]
    assert report["result"]["status"] == "VALID"
    assert plan["request"]["method"] == "POST"
    assert plan["request"]["path"] == f"/crm/v8/Leads/{MASTER}/actions/merge"
    assert plan["request"]["url"] == f"https://www.zohoapis.com/crm/v8/Leads/{MASTER}/actions/merge"
    assert plan["request"]["body"] == {"merge": [{"data": [{"id": CHILD, "_fields": [{"api_name": "Company"}]}]}]}
    assert plan["fields_replaced_from_child"] == ["Company"] and "Email" in plan["fields_keeping_master_values"]
    assert plan["module"] == "Leads" and approval.master_record_id == MASTER
    # The result is identical to running the unchanged merge package on the equivalent approval.
    from zoho_dedupe.merge import run_dry_run
    assert report == run_dry_run(LABELS, [approval], SNAPSHOTS, data_center="com")


def test_label_provenance_is_carried_into_the_report_and_never_authorises_the_merge(tmp_path) -> None:
    report, _ = prepare_from_approval_csv(
        LABELS_PATH, write_rows(tmp_path / "c.csv", [completed()]), SNAPSHOT_PATH)
    plan = report["result"]["plan"]

    assert plan["label"]["label_source"] == "simulated_owner_instruction"
    assert plan["label"]["human_decision"] == "DUPLICATE"
    assert plan["approval"] == {"approved_by": "Synthetic Reviewer", "approved_at": APPROVED_AT}
    assert any("does not authorise a merge" in w for w in plan["warnings"])


def test_the_flow_leaves_labels_snapshot_and_existing_reports_unchanged(tmp_path) -> None:
    before = (sha256(LABELS_PATH), sha256(SNAPSHOT_PATH))
    template = write_template(generate_template(LABELS), tmp_path / "template.csv")
    approval_csv = write_rows(tmp_path / "completed.csv", [completed()])
    report, approval = prepare_from_approval_csv(LABELS_PATH, approval_csv, SNAPSHOT_PATH)
    write_approval_json(approval, tmp_path / "approval.json")

    assert (sha256(LABELS_PATH), sha256(SNAPSHOT_PATH)) == before
    assert template.exists() and report["result"]["status"] == "VALID"


# ------------------------------------------------------------------------ CLI ---


def test_cli_end_to_end_template_convert_and_prepare(tmp_path, capsys, no_network) -> None:  # noqa: F811
    labels = str(LABELS_PATH)
    template = tmp_path / "template.csv"
    assert main(["template", "--labels", labels, "--output", str(template), "--pair-id", "pair-synth-001"]) == 0
    assert "Reviewer columns are blank; nothing is approved." in capsys.readouterr().out
    with template.open(encoding="utf-8", newline="") as file:
        (row,) = list(csv.DictReader(file))
    assert row["approved"] == row["master_record_id"] == row["child_record_id"] == ""

    completed_csv = write_rows(tmp_path / "completed.csv", [completed()])
    approval_json = tmp_path / "approval.json"
    assert main(["convert", "--labels", labels, "--approval-csv", str(completed_csv), "--snapshot", str(SNAPSHOT_PATH),
                 "--output", str(approval_json)]) == 0
    capsys.readouterr()
    assert json.loads(approval_json.read_text(encoding="utf-8"))["approvals"][0]["master_record_id"] == MASTER

    report_dir = tmp_path / "reports"
    assert main(["prepare", "--labels", labels, "--approval-csv", str(completed_csv), "--snapshot", str(SNAPSHOT_PATH),
                 "--report-dir", str(report_dir), "--data-center", "com"]) == 0
    out = capsys.readouterr().out
    assert "DRY RUN ONLY" in out and f"POST /crm/v8/Leads/{MASTER}/actions/merge" in out
    assert '"api_name": "Company"' in out
    for value in ("alex@example.test", "Example Works", "Springfield"):
        assert value not in out
    assert no_network.calls == 0 and len(list(report_dir.glob("dry_run_*.json"))) == 1


def test_cli_reports_every_problem_and_uses_distinct_exit_codes(tmp_path, capsys) -> None:
    base = ["--labels", str(LABELS_PATH), "--snapshot", str(SNAPSHOT_PATH)]
    bad = write_rows(tmp_path / "bad.csv", [completed(approved_by="", replace_fields="", duplicate_confirmed="")])

    assert main(["convert", *base, "--approval-csv", str(bad), "--output", str(tmp_path / "a.json")]) == 2
    out = capsys.readouterr().out
    for code in ("APPROVAL_INCOMPLETE", "REPLACE_FIELDS_EMPTY", "DUPLICATE_NOT_CONFIRMED"):
        assert code in out
    assert not (tmp_path / "a.json").exists()
    assert main(["prepare", *base, "--approval-csv", str(bad), "--report-dir", str(tmp_path / "r")]) == 2
    assert not (tmp_path / "r").exists()
    capsys.readouterr()
    assert main(["prepare", *base, "--approval-csv", str(tmp_path / "missing.csv"), "--report-dir", str(tmp_path / "r")]) == 1
    assert main(["template", "--labels", str(tmp_path / "none.csv"), "--output", str(tmp_path / "t.csv")]) == 1
