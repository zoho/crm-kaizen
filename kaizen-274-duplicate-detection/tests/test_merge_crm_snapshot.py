from __future__ import annotations

import csv
import json
import stat
from pathlib import Path

import pytest

from zoho_dedupe.merge.approval_csv import TEMPLATE_COLUMNS
from zoho_dedupe.merge.crm_snapshot import main, prepare_crm_snapshot
from zoho_dedupe.merge.errors import MergeInputError, MergeValidationError
from zoho_dedupe.merge.inputs import load_snapshots
from zoho_dedupe.merge.mcp_results import ReadKind, parse_record_read

ORG_ID = "440000000000001"


def _label(pair_id: str, left: str, right: str, source: str = "local_review_ui") -> dict[str, str]:
    return {
        "pair_id": pair_id,
        "left_record_id": left,
        "right_record_id": right,
        "engine_classification": "EXACT_DUPLICATE",
        "engine_score": "100",
        "human_decision": "DUPLICATE",
        "label_source": source,
        "reviewer_comments": "",
        "owner_override": "false",
    }


def _inputs(
    directory: Path,
    pairs: list[tuple[str, str, str]],
    *,
    source: str = "local_review_ui",
) -> tuple[Path, Path, dict[str, dict[str, str]]]:
    report_dir = directory / "source-report"
    report_dir.mkdir(parents=True, exist_ok=True)
    labels_path = report_dir / "labels.csv"
    label_rows = [_label(pair_id, left, right, source) for pair_id, left, right in pairs]
    with labels_path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(label_rows[0]))
        writer.writeheader()
        writer.writerows(label_rows)

    details_path = report_dir / "pair_details.csv"
    evidence_by_pair: dict[str, dict[str, str]] = {}
    with details_path.open("w", encoding="utf-8", newline="") as file:
        fields = [
            "pair_result_id", "left_record_id", "right_record_id", "classification", "score",
            "comparison_evidence",
        ]
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        for pair_id, left_id, right_id in pairs:
            left = {
                "First_Name": "Alex",
                "Last_Name": "Example",
                "Email": f"{pair_id}@example.test",
                "Phone": "+1 415 555 0100",
                "Company": "Example Company",
            }
            right = {
                "First_Name": "Alex",
                "Last_Name": "Example",
                "Email": f"{pair_id}@example.test",
                "Phone": "+1 415 555 0100",
                "Company": "Example Company",
            }
            evidence_by_pair[pair_id] = {"left": left, "right": right}
            comparisons = [
                {
                    "field": name,
                    "left_values": [{"field": name, "original": left[name]}],
                    "right_values": [{"field": name, "original": right[name]}],
                    "status": "match",
                }
                for name in left
            ]
            writer.writerow({
                "pair_result_id": pair_id,
                "left_record_id": left_id,
                "right_record_id": right_id,
                "classification": "EXACT_DUPLICATE",
                "score": "100.0",
                "comparison_evidence": json.dumps(comparisons),
            })
    return labels_path, details_path, evidence_by_pair


def _record(record_id: str, values: dict[str, object] | None = None) -> dict[str, object]:
    return {
        "id": record_id,
        "First_Name": "Alex",
        "Last_Name": "Example",
        "Email": "p1@example.test",
        "Phone": "+1 415 555 0100",
        "Company": "Example Company",
        "Title": "Engineer",
        "Locked__s": False,
        "$locked_for_me": False,
        "$in_merge": False,
        "$process_flow": False,
        "$orchestration": False,
        "$pathfinder": False,
        "$approval_state": "approved",
        "$approval": {"approved": False},
        "$review_process": {},
        "$review": None,
        **(values or {}),
    }


def _record_response(record: dict[str, object]) -> dict[str, object]:
    return {"status": "success", "data": {"data": [record], "info": {"more_records": False}}}


def _empty_response() -> dict[str, object]:
    return {
        "status": "success",
        "data": {
            "message": "Empty response received from API. Service - CRM, Tool - ZohoCRM_getRelatedRecords, With Status - 204."
        },
    }


def _related_for(record_ids: list[str], *, incomplete: bool = False) -> dict[str, object]:
    result: dict[str, object] = {}
    for record_id in record_ids:
        lists = {name: [_empty_response()] for name in ("Notes", "Attachments", "Tasks", "Events", "Calls")}
        if incomplete:
            lists["Notes"] = [
                {"status": "success", "data": {"data": [{"id": "900"}], "info": {"more_records": True}}}
            ]
        result[record_id] = lists
    return result


def _metadata(data_type: str = "text", *, writable: bool = True) -> dict[str, object]:
    return {
        "status": "success",
        "data": {
            "fields": [{
                "api_name": "Title",
                "data_type": data_type,
                "read_only": not writable,
                "operation_type": {"api_update": writable},
            }]
        },
    }


def _bound_metadata(response: dict[str, object] | None = None) -> dict[str, object]:
    return {"organisation_id": ORG_ID, "module": "Leads", "response": response or _metadata()}


def _bound_related(records: dict[str, object]) -> dict[str, object]:
    return {"organisation_id": ORG_ID, "module": "Leads", "records": records}


def _approval_csv(path: Path, pairs: list[tuple[str, str, str]], source: str = "local_review_ui") -> Path:
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=TEMPLATE_COLUMNS)
        writer.writeheader()
        for pair_id, left, right in pairs:
            writer.writerow({
                "pair_id": pair_id,
                "left_record_id": left,
                "right_record_id": right,
                "label_source": source,
                "engine_classification": "EXACT_DUPLICATE",
                "engine_score": "100",
                "master_record_id": left,
                "child_record_id": right,
                "replace_fields": "Title",
                "approved": "true",
                "approved_by": "self-declared",
                "approved_at": "2026-03-01T12:00:00+00:00",
                "duplicate_confirmed": "true",
                "acknowledge_empty_child_fields": "",
            })
    return path


def _responses(
    pairs: list[tuple[str, str, str]],
    evidence: dict[str, dict[str, str]],
    *,
    override: dict[str, dict[str, object]] | None = None,
) -> tuple[dict[str, object], dict[str, object]]:
    record_reads: dict[str, object] = {}
    all_ids: list[str] = []
    for pair_id, left_id, right_id in pairs:
        all_ids.extend([left_id, right_id])
        for side, record_id in (("left", left_id), ("right", right_id)):
            values = dict(evidence[pair_id][side])
            if override and record_id in override:
                values.update(override[record_id])
            # The fixture evidence is per pair, while this helper keeps each ID lookup independent.
            if record_id not in record_reads:
                record = _record(record_id, values)
                record_reads[record_id] = {
                    "organisation_id": ORG_ID,
                    "module": "Leads",
                    "response": _record_response(record),
                }
    return record_reads, _related_for(all_ids)


def _run(
    tmp_path: Path,
    pairs: list[tuple[str, str, str]],
    *,
    source: str = "local_review_ui",
    approval: bool = True,
    override: dict[str, dict[str, object]] | None = None,
    metadata: dict[str, object] | None = None,
    related: dict[str, object] | None = None,
    org: dict[str, object] | None = None,
) -> tuple[dict[str, object], Path, Path, dict[str, dict[str, str]]]:
    labels, details, evidence = _inputs(tmp_path, pairs, source=source)
    record_reads, default_related = _responses(pairs, evidence, override=override)
    approval_path = _approval_csv(tmp_path / "approval.csv", pairs, source) if approval else None
    report = prepare_crm_snapshot(
        labels,
        details,
        target_organisation_id=ORG_ID,
        organisation_response=org or {"status": "success", "data": {"org": [{"id": ORG_ID}]}},
        record_reads=record_reads,
        field_metadata_response=_bound_metadata(metadata or _metadata()),
        related_responses=_bound_related(related or default_related),
        approval_csv=approval_path,
        output_dir=tmp_path / "crm-output",
    )
    return report, labels, details, evidence


def test_matching_organisation_writes_private_loadable_snapshot_and_blank_template(tmp_path: Path) -> None:
    pairs = [("pair-1", "101", "102")]
    report, _, _, _ = _run(tmp_path, pairs)

    assert report["organisation"]["verified"] is True
    assert report["eligible_for_crm_lookup"] == 1
    assert report["pairs_with_both_records_found"] == 1
    assert report["pairs_with_all_required_fields"] == 1
    assert report["ready_for_human_approval_review"] == 1
    assert report["blocked_pairs"] == 0
    assert report["metadata_validation_failure_count"] == 0
    assert report["related_list_query_results"] == {"queries": 10, "complete": 10, "incomplete": 0}
    snapshot_path = Path(report["snapshot"]["path"])
    snapshot = load_snapshots(snapshot_path)
    assert set(snapshot) == {"101", "102"}
    assert snapshot["101"]["Email"] == "pair-1@example.test"
    assert snapshot["101"]["Title"] == "Engineer"
    assert "$approval" not in snapshot["101"]
    assert stat.S_IMODE(snapshot_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(snapshot_path.parent.stat().st_mode) == 0o700
    assert report["snapshot"]["sha256"] == __import__("hashlib").sha256(snapshot_path.read_bytes()).hexdigest()
    assert "pair-1@example.test" not in json.dumps(report)

    with Path(report["approval_template"]["path"]).open(encoding="utf-8", newline="") as file:
        row = next(csv.DictReader(file))
    assert row["pair_id"] == "pair-1"
    assert all(not row[name] for name in (
        "master_record_id", "child_record_id", "replace_fields", "approved", "approved_by",
        "approved_at", "duplicate_confirmed", "acknowledge_empty_child_fields",
    ))
    assert report["pairs"]["pair-1"]["label_provenance"]["reviewer_id_authenticated"] is False
    assert "all Lead relationships" in report["related_list_scope_note"]
    assert parse_record_read(_record_response(_record("101"))).kind is ReadKind.FOUND


def test_snapshot_outputs_are_never_overwritten(tmp_path: Path) -> None:
    pairs = [("pair-1", "101", "102")]
    report, labels, details, evidence = _run(tmp_path, pairs)
    record_reads, related = _responses(pairs, evidence)

    with pytest.raises(MergeInputError, match="refusing to overwrite"):
        prepare_crm_snapshot(
            labels,
            details,
            target_organisation_id=ORG_ID,
            organisation_response={"status": "success", "data": {"org": [{"id": ORG_ID}]}},
            record_reads=record_reads,
            field_metadata_response=_bound_metadata(),
            related_responses=_bound_related(related),
            approval_csv=_approval_csv(tmp_path / "second-approval.csv", pairs),
            output_dir=Path(report["snapshot"]["path"]).parent,
        )


@pytest.mark.parametrize(
    ("organisation", "expected_reason"),
    [
        ({"status": "success", "data": {"org": [{"id": "440000000000002", "company_name": "Same Name"}]}},
         "returned organisation ID"),
        ({"status": "success", "data": [{"name": "No ID"}]}, "did not contain"),
        ({"status": "failure", "data": {}}, "did not contain"),
    ],
)
def test_mismatched_or_missing_organisation_blocks_before_record_processing(
    tmp_path: Path, organisation: dict[str, object], expected_reason: str
) -> None:
    pairs = [("pair-1", "101", "102")]
    labels, details, _ = _inputs(tmp_path, pairs)
    report = prepare_crm_snapshot(
        labels,
        details,
        target_organisation_id=ORG_ID,
        organisation_response=organisation,
        record_reads={"101": object(), "102": object()},
        output_dir=tmp_path / "crm-output",
    )

    assert report["organisation"]["verified"] is False
    assert expected_reason in report["organisation"]["reason"]
    assert report["pairs_with_both_records_found"] == 0
    assert report["snapshot"]["path"] is None
    assert report["approval_template"]["path"] is None
    assert not (tmp_path / "crm-output" / "crm_snapshot.json").exists()


def test_cli_does_not_open_record_evidence_after_organisation_mismatch(tmp_path: Path, capsys) -> None:
    labels, details, _ = _inputs(tmp_path, [("pair-1", "101", "102")])
    organisation = tmp_path / "organization.json"
    organisation.write_text(
        json.dumps({"status": "success", "data": {"org": [{"id": "440000000000002"}]}}),
        encoding="utf-8",
    )
    missing_record_file = tmp_path / "not-created-record-reads.json"

    code = main([
        "--labels", str(labels),
        "--pair-details", str(details),
        "--target-organisation-id", ORG_ID,
        "--organisation-response", str(organisation),
        "--record-reads", str(missing_record_file),
        "--field-metadata", str(tmp_path / "not-created-fields.json"),
        "--related-responses", str(tmp_path / "not-created-related.json"),
        "--evidence-kind", "mocked",
        "--output-dir", str(tmp_path / "crm-output"),
    ])

    assert code == 2
    assert "440000000000002" in capsys.readouterr().out
    assert not (tmp_path / "crm-output" / "crm_snapshot.json").exists()


def test_changed_identity_and_new_personal_conflict_block_without_rewriting_label(tmp_path: Path) -> None:
    pairs = [("pair-1", "101", "102")]
    report, _, _, _ = _run(
        tmp_path,
        pairs,
        override={
            "101": {
                "Email": "changed@example.test",
                "Phone": "+1 415 555 0199",
                "First_Name": "Avery",
                "Company": "Changed Company",
            }
        },
    )

    assert report["changed_identity_fields"] == {
        "pair-1": ["Company", "Email", "First_Name", "Phone"]
    }
    assert report["new_personal_conflicts"] == {"pair-1": ["Email", "First_Name", "Phone"]}
    assert report["pairs"]["pair-1"]["status"] == "BLOCKED"
    assert report["snapshot"]["path"] is None


@pytest.mark.parametrize(
    ("missing_id", "expected_side", "approval_count"),
    [
        ("101", "left", "approved_master"),
        ("102", "right", "approved_child"),
    ],
)
def test_missing_record_blocks_pair_and_is_counted(
    tmp_path: Path, missing_id: str, expected_side: str, approval_count: str
) -> None:
    pairs = [("pair-1", "101", "102")]
    labels, details, evidence = _inputs(tmp_path, pairs)
    record_reads, related = _responses(pairs, evidence)
    record_reads[missing_id] = {
        "organisation_id": ORG_ID,
        "module": "Leads",
        "response": {
            "status": "success",
            "data": {
                "message": "Empty response received from API. Service - CRM, Tool - ZohoCRM_getRecord, With Status - 204."
            },
        },
    }
    report = prepare_crm_snapshot(
        labels,
        details,
        target_organisation_id=ORG_ID,
        organisation_response={"status": "success", "data": [{"id": ORG_ID}]},
        record_reads=record_reads,
        field_metadata_response=_bound_metadata(),
        related_responses=_bound_related(related),
        approval_csv=_approval_csv(tmp_path / "approval.csv", pairs),
        output_dir=tmp_path / "crm-output",
    )
    assert report["missing_records"][expected_side] == 1
    assert report["missing_records"][approval_count] == 1
    assert report["pairs"]["pair-1"]["status"] == "BLOCKED"


@pytest.mark.parametrize(
    ("metadata", "failure_code"),
    [
        ({"status": "success", "data": {"fields": []}}, "missing_or_unrecognised"),
        (_metadata(writable=False), "not_writable"),
        (_metadata(data_type="imageupload"), "unsupported_type"),
        (_metadata(data_type="made_up"), "unsupported_or_unknown_type"),
    ],
)
def test_proposed_replacement_field_must_pass_current_metadata(
    tmp_path: Path, metadata: dict[str, object], failure_code: str
) -> None:
    report, _, _, _ = _run(tmp_path, [("pair-1", "101", "102")], metadata=metadata)

    assert report["metadata_validation_failures"]["pair-1"][failure_code] == ["Title"]
    assert report["pairs"]["pair-1"]["status"] == "BLOCKED"


def test_incomplete_related_list_pagination_blocks_pair(tmp_path: Path) -> None:
    pairs = [("pair-1", "101", "102")]
    report, _, _, _ = _run(
        tmp_path,
        pairs,
        related=_related_for(["101", "102"], incomplete=True),
    )

    assert report["pairs"]["pair-1"]["status"] == "BLOCKED"
    assert report["pairs"]["pair-1"]["related_lists"]["left.Notes"]["complete"] is False


def test_missing_current_record_field_is_not_filled_from_report_evidence(tmp_path: Path) -> None:
    pairs = [("pair-1", "101", "102")]
    labels, details, evidence = _inputs(tmp_path, pairs)
    record_reads, related = _responses(pairs, evidence)
    record_reads["101"]["response"]["data"]["data"][0].pop("Email")
    report = prepare_crm_snapshot(
        labels,
        details,
        target_organisation_id=ORG_ID,
        organisation_response={"status": "success", "data": {"org": [{"id": ORG_ID}]}},
        record_reads=record_reads,
        field_metadata_response=_bound_metadata(),
        related_responses=_bound_related(related),
        approval_csv=_approval_csv(tmp_path / "approval.csv", pairs),
        output_dir=tmp_path / "crm-output",
    )

    assert report["pairs_with_both_records_found"] == 1
    assert report["pairs_with_all_required_fields"] == 0
    assert report["pairs_with_missing_required_fields"]["pair-1"] == {"left": ["Email"]}
    assert report["pairs"]["pair-1"]["status"] == "BLOCKED"
    assert report["snapshot"]["path"] is None


def test_record_must_be_retrieved_from_leads_module(tmp_path: Path) -> None:
    pairs = [("pair-1", "101", "102")]
    labels, details, evidence = _inputs(tmp_path, pairs)
    record_reads, related = _responses(pairs, evidence)
    record_reads["101"]["module"] = "Contacts"
    report = prepare_crm_snapshot(
        labels,
        details,
        target_organisation_id=ORG_ID,
        organisation_response={"status": "success", "data": {"org": [{"id": ORG_ID}]}},
        record_reads=record_reads,
        field_metadata_response=_bound_metadata(),
        related_responses=_bound_related(related),
        output_dir=tmp_path / "crm-output",
    )

    assert report["pairs"]["pair-1"]["status"] == "BLOCKED"
    assert report["inaccessible_or_incomplete_record_reads"] == 1


def test_record_evidence_from_another_organisation_is_not_mixed_into_snapshot(tmp_path: Path) -> None:
    pairs = [("pair-1", "101", "102")]
    labels, details, evidence = _inputs(tmp_path, pairs)
    record_reads, related = _responses(pairs, evidence)
    record_reads["101"]["organisation_id"] = "440000000000002"
    report = prepare_crm_snapshot(
        labels,
        details,
        target_organisation_id=ORG_ID,
        organisation_response={"status": "success", "data": {"org": [{"id": ORG_ID}]}},
        record_reads=record_reads,
        field_metadata_response=_bound_metadata(),
        related_responses=_bound_related(related),
        output_dir=tmp_path / "crm-output",
    )

    assert report["pairs"]["pair-1"]["status"] == "BLOCKED"
    assert report["inaccessible_or_incomplete_record_reads"] == 1
    assert report["snapshot"]["path"] is None


def test_complete_multi_page_related_list_is_accepted(tmp_path: Path) -> None:
    pairs = [("pair-1", "101", "102")]
    related = _related_for(["101", "102"])
    related["101"]["Notes"] = [
        {"status": "success", "data": {"data": [{"id": "900"}], "info": {"more_records": True}}},
        {"status": "success", "data": {"data": [{"id": "901"}], "info": {"more_records": False}}},
    ]
    report, _, _, _ = _run(tmp_path, pairs, related=related)

    assert report["pairs"]["pair-1"]["related_lists"]["left.Notes"] == {
        "complete": True, "records": 2, "reason": None
    }
    assert report["pairs"]["pair-1"]["status"] == "READY_FOR_HUMAN_APPROVAL_REVIEW"


def test_multiple_pairs_are_retrieved_independently(tmp_path: Path) -> None:
    pairs = [("pair-1", "101", "102"), ("pair-2", "201", "202")]
    report, _, _, _ = _run(tmp_path, pairs, approval=False)

    assert report["ready_for_human_approval_review"] == 2
    assert set(load_snapshots(report["snapshot"]["path"])) == {"101", "102", "201", "202"}
    assert report["approval_template"]["path"] is not None


def test_approval_csv_provenance_mismatch_is_rejected(tmp_path: Path) -> None:
    pairs = [("pair-1", "101", "102")]
    labels, details, _ = _inputs(tmp_path, pairs)
    approval_path = _approval_csv(tmp_path / "approval.csv", pairs)
    with approval_path.open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    rows[0]["label_source"] = "changed-provenance"
    with approval_path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=TEMPLATE_COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    with pytest.raises(MergeValidationError, match="APPROVAL_PROVENANCE_MISMATCH"):
        prepare_crm_snapshot(
            labels,
            details,
            target_organisation_id=ORG_ID,
            organisation_response={"status": "success", "data": [{"id": ORG_ID}]},
            approval_csv=approval_path,
            output_dir=tmp_path / "crm-output",
        )


def test_duplicate_record_assignments_are_excluded(tmp_path: Path) -> None:
    pairs = [("pair-1", "101", "102"), ("pair-2", "101", "102")]
    report, _, _, _ = _run(tmp_path, pairs, approval=False)

    assert report["eligible_for_crm_lookup"] == 0
    assert report["pairs_with_both_records_found"] == 0
    assert report["blocked_pairs"] == 2
    assert report["snapshot"]["path"] is None


def test_group_of_three_and_conflicting_decision_are_excluded(tmp_path: Path) -> None:
    labels, details, _ = _inputs(
        tmp_path,
        [("pair-1", "101", "102"), ("pair-2", "102", "103"), ("pair-3", "101", "103")],
    )
    report = prepare_crm_snapshot(
        labels,
        details,
        target_organisation_id=ORG_ID,
        organisation_response={"status": "success", "data": {"org": [{"id": ORG_ID}]}},
        output_dir=tmp_path / "crm-output",
    )
    assert report["eligible_for_crm_lookup"] == 0
    assert report["pairs_with_both_records_found"] == 0
    assert report["blocked_pairs"] == 3

    labels, details, _ = _inputs(tmp_path / "conflict", [("pair-1", "201", "202")])
    with labels.open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
        fieldnames = list(rows[0])
    conflict = dict(rows[0], pair_id="pair-2", human_decision="NOT_DUPLICATE")
    with labels.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows([rows[0], conflict])
    with details.open(encoding="utf-8", newline="") as file:
        detail_rows = list(csv.DictReader(file))
        detail_fields = list(detail_rows[0])
    detail_rows.append(dict(detail_rows[0], pair_result_id="pair-2"))
    with details.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=detail_fields)
        writer.writeheader()
        writer.writerows(detail_rows)
    report = prepare_crm_snapshot(
        labels,
        details,
        target_organisation_id=ORG_ID,
        organisation_response={"status": "success", "data": {"org": [{"id": ORG_ID}]}},
        output_dir=tmp_path / "conflict-output",
    )
    assert report["reviewed_duplicate_pairs"] == 1
    assert report["eligible_for_crm_lookup"] == 0
    assert report["pairs"]["pair-1"]["status"] == "BLOCKED"


def test_cross_report_mismatch_and_historical_label_are_not_approvals(tmp_path: Path) -> None:
    pairs = [("pair-1", "101", "102")]
    labels, details, evidence = _inputs(tmp_path, pairs, source="simulated_owner_instruction")
    with details.open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
        fieldnames = list(rows[0])
    rows[0]["left_record_id"] = "999"
    with details.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    record_reads, related = _responses(pairs, evidence)
    with pytest.raises(MergeValidationError):
        prepare_crm_snapshot(
            labels,
            details,
            target_organisation_id=ORG_ID,
            organisation_response={"status": "success", "data": [{"id": ORG_ID}]},
            record_reads=record_reads,
            field_metadata_response=_bound_metadata(),
            related_responses=_bound_related(related),
            output_dir=tmp_path / "crm-output",
        )


def test_historical_simulated_label_is_not_an_independently_verified_approval(tmp_path: Path) -> None:
    report, _, _, _ = _run(
        tmp_path,
        [("pair-1", "101", "102")],
        source="simulated_owner_instruction",
        approval=False,
    )

    provenance = report["pairs"]["pair-1"]["label_provenance"]
    assert provenance["historical_simulated_source"] is True
    assert provenance["approval_authority"] is False
    with Path(report["approval_template"]["path"]).open(encoding="utf-8", newline="") as file:
        row = next(csv.DictReader(file))
    assert row["approved"] == ""
