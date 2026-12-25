from __future__ import annotations

import copy
import csv
import json
from dataclasses import replace
from pathlib import Path

import pytest

from zoho_dedupe import (
    Classification,
    ClassificationResult,
    Dataset,
    Record,
    ReportingError,
    build_report,
    classify_candidate_pair,
    generate_candidates,
    group_classified_pairs,
    load_config,
    load_csv,
    export_csv_report,
    report_to_json,
    score_candidate_pair,
)
from zoho_dedupe.grouping import GroupingResult, ReviewLink

ROOT = Path(__file__).parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "leads_synthetic.csv"
CONFIG = ROOT / "config.example.json"
CSV_FILENAMES = (
    "summary.csv",
    "groups.csv",
    "group_members.csv",
    "pair_details.csv",
    "review_links.csv",
    "unassigned_records.csv",
)


def _read_csv(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with path.open("r", encoding="utf-8", newline="") as file:
        reader = csv.DictReader(file)
        return list(reader.fieldnames or ()), list(reader)


@pytest.fixture(scope="module")
def synthetic_run() -> tuple[Dataset, GroupingResult]:
    config = load_config(CONFIG)
    dataset = load_csv(FIXTURE, config)
    pair_results = tuple(
        classify_candidate_pair(
            candidate,
            score_candidate_pair(candidate, config),
        )
        for candidate in generate_candidates(dataset, config)
    )
    grouping = group_classified_pairs(
        (record.record_id for record in dataset.records),
        pair_results,
    )
    return dataset, grouping


def test_report_generation_from_synthetic_dataset(
    synthetic_run: tuple[Dataset, GroupingResult],
) -> None:
    dataset, grouping = synthetic_run

    report = build_report(dataset, grouping)

    assert report["schema_version"] == "1.0"
    assert report["source"] == str(FIXTURE)
    assert report["summary"]["records_analyzed"] == 20
    assert report["summary"]["duplicate_group_count"] >= 2
    assert report["summary"]["classified_pair_count"] > 0
    assert report["summary"]["classification_result_count"] > 0
    assert len(report["unassigned_records"]) == report["summary"][
        "unassigned_record_count"
    ]


def test_report_includes_multiple_groups_and_member_source_values(
    synthetic_run: tuple[Dataset, GroupingResult],
) -> None:
    dataset, grouping = synthetic_run
    report = build_report(dataset, grouping)
    records_by_id = {record.record_id: record for record in dataset.records}

    assert len(report["groups"]) >= 2
    memberships = [
        record["record_id"]
        for group in report["groups"]
        for record in group["member_records"]
    ]
    assert len(memberships) == len(set(memberships))
    for group in report["groups"]:
        assert group["record_ids"] == [
            record["record_id"] for record in group["member_records"]
        ]
        for member in group["member_records"]:
            assert member["source_values"] == records_by_id[
                member["record_id"]
            ].values


def test_report_preserves_pair_level_evidence_and_values(
    synthetic_run: tuple[Dataset, GroupingResult],
) -> None:
    dataset, grouping = synthetic_run
    report = build_report(dataset, grouping)
    pair = next(
        pair
        for group in report["groups"]
        for pair in group["pair_results"]
        if {pair["left_record_id"], pair["right_record_id"]} == {"r01", "r02"}
    )

    assert pair["classification"] == "EXACT_DUPLICATE"
    assert pair["score"] == pair["score_details"]["score"]
    assert pair["evidence_coverage"] == pair["score_details"]["evidence_coverage"]
    email = next(
        item
        for item in pair["comparison_evidence"]
        if item["role_path"] == "email"
    )
    assert email["status"] == "match"
    assert email["left_values"][0]["original"] == "ava.johnson@northstar.example"
    assert email["left_values"][0]["normalized"] == "ava.johnson@northstar.example"
    # "California" vs "CA" with country United States: both originals are kept, both sides share one code,
    # and no conflict is raised.
    state = next(
        item for item in pair["comparison_evidence"] if item["role_path"] == "address.state"
    )
    assert state["status"] == "match"
    assert state["left_values"][0]["original"] == "California"
    assert state["left_values"][0]["normalized"] == "US-CA"
    assert state["right_values"][0]["original"] == "CA"
    assert state["right_values"][0]["normalized"] == "US-CA"
    assert not any(item["role_path"] == "address.state" for item in pair["conflicts"])

    # A conflict that remains after normalisation keeps both original and normalised values: the CamelCase
    # company name is split, but "Systems" and "System" stay different.
    company_pair = next(
        pair
        for group in report["groups"]
        for pair in group["pair_results"]
        if {pair["left_record_id"], pair["right_record_id"]} == {"r03", "r04"}
    )
    company_conflict = next(
        item for item in company_pair["conflicts"] if item["role_path"] == "company"
    )
    assert company_conflict["reason"] == "different_comparable_values"
    assert company_conflict["left_values"][0]["original"] == "BrightPath Systems"
    assert company_conflict["left_values"][0]["normalized"] == "bright path systems"
    assert company_conflict["right_values"][0]["original"] == "Bright Path System"
    assert company_conflict["right_values"][0]["normalized"] == "bright path system"

    fuzzy_pair = next(
        pair
        for group in report["groups"]
        for pair in group["pair_results"]
        if {pair["left_record_id"], pair["right_record_id"]} == {"r15", "r16"}
    )
    name = next(
        item
        for item in fuzzy_pair["comparison_evidence"]
        if item["role_path"] == "name.full"
    )
    assert name["status"] == "fuzzy_match"
    assert name["similarity_evidence"]
    assert name["similarity_evidence"][0]["similarity"] > 0


def test_report_includes_review_links_and_human_review_indicators(
    synthetic_run: tuple[Dataset, GroupingResult],
) -> None:
    dataset, grouping = synthetic_run

    report = build_report(dataset, grouping)

    assert report["review_links"]
    assert any(
        pair["classification"] == "POSSIBLE_DUPLICATE"
        for link in report["review_links"]
        for pair in link["pair_results"]
    )
    assert any(group["human_review_required"] for group in report["groups"])
    assert all(link["human_review_required"] for link in report["review_links"])
    assert report["summary"]["human_review_required_group_count"] == sum(
        group.human_review_required for group in grouping.groups
    )


def test_unverified_relationships_and_missing_cross_pair_ids_are_explicit() -> None:
    dataset = Dataset(
        records=(
            Record("A", {"Name": "Ada"}),
            Record("B", {"Name": "Bea"}),
            Record("C", {"Name": "Cal"}),
        ),
        source="synthetic.csv",
    )
    grouping = GroupingResult(
        groups=(),
        review_links=(
            ReviewLink(
                left_record_id="A",
                right_record_id="B",
                pair_results=(),
                reasons=("Missing cross-pair comparison: A-C.",),
                human_review_required=True,
                unverified_cross_pairs=(("A", "C"),),
            ),
            ReviewLink(
                left_record_id="A",
                right_record_id="C",
                pair_results=(),
                reasons=("No classified pair result was supplied for A-C.",),
                human_review_required=True,
                unverified=True,
            ),
        ),
        unassigned_record_ids=("A", "B", "C"),
    )

    report = build_report(dataset, grouping)

    assert report["summary"]["unverified_relationship_count"] == 1
    blocked_link, missing_link = report["review_links"]
    assert blocked_link["unverified_cross_pairs"] == [["A", "C"]]
    assert missing_link["unverified"]
    assert (missing_link["left_record_id"], missing_link["right_record_id"]) == (
        "A",
        "C",
    )
    assert missing_link["pair_results"] == []


def test_unassigned_records_include_selected_source_values(
    synthetic_run: tuple[Dataset, GroupingResult],
) -> None:
    dataset, _ = synthetic_run
    grouping = group_classified_pairs(
        (record.record_id for record in dataset.records),
        (),
    )

    report = build_report(dataset, grouping)
    records_by_id = {record.record_id: record for record in dataset.records}

    assert len(report["unassigned_records"]) == len(dataset.records)
    first = report["unassigned_records"][0]
    assert first["source_values"] == records_by_id[first["record_id"]].values


def test_empty_results_build_and_serialize() -> None:
    dataset = Dataset(records=(), source="empty.csv")
    grouping = group_classified_pairs((), ())

    report = build_report(dataset, grouping)
    json_report = report_to_json(report)
    loaded = json.loads(json_report)

    assert loaded["schema_version"] == "1.0"
    assert loaded["summary"]["records_analyzed"] == 0
    assert loaded["groups"] == []
    assert loaded["review_links"] == []
    assert loaded["unassigned_records"] == []
    assert loaded["summary"]["classification_counts"] == {
        "EXACT_DUPLICATE": 0,
        "PROBABLE_DUPLICATE": 0,
        "POSSIBLE_DUPLICATE": 0,
        "INSUFFICIENT_EVIDENCE": 0,
    }


def test_json_serialization_uses_enum_values_and_is_deterministic(
    synthetic_run: tuple[Dataset, GroupingResult],
) -> None:
    dataset, grouping = synthetic_run
    report = build_report(dataset, grouping)
    reordered_dataset = Dataset(
        records=tuple(reversed(dataset.records)),
        source=dataset.source,
    )
    reordered_report = build_report(reordered_dataset, grouping)

    json_report = report_to_json(report)

    assert json_report == report_to_json(report)
    assert json_report == report_to_json(reordered_report)
    loaded = json.loads(json_report)
    assert all(
        isinstance(pair["classification"], str)
        for group in loaded["groups"]
        for pair in group["pair_results"]
    )


def test_report_rejects_grouping_result_for_a_different_dataset() -> None:
    dataset = Dataset(records=(Record("A", {"Name": "Ada"}),), source="one.csv")
    grouping = GroupingResult(groups=(), review_links=(), unassigned_record_ids=())

    with pytest.raises(
        ReportingError,
        match="account for every dataset record",
    ):
        build_report(dataset, grouping)


def test_csv_export_creates_six_files_with_headers_and_expected_rows(
    synthetic_run: tuple[Dataset, GroupingResult],
    tmp_path: Path,
) -> None:
    dataset, grouping = synthetic_run
    report = build_report(dataset, grouping)

    paths = export_csv_report(report, tmp_path)

    assert tuple(path.name for path in paths) == CSV_FILENAMES
    assert all(path.is_file() for path in paths)
    expected_headers = {
        "summary.csv": ["metric", "value"],
        "groups.csv": [
            "group_id",
            "member_count",
            "human_review_required",
            "review_reasons",
        ],
        "group_members.csv": ["group_id", "record_id", "source_values"],
        "pair_details.csv": [
            "pair_result_id",
            "relationship_type",
            "group_id",
            "left_record_id",
            "right_record_id",
            "classification",
            "score",
            "evidence_coverage",
            "human_review_required",
            "reasons",
            "score_details",
            "comparison_evidence",
            "identity_evidence",
            "conflicts",
            "unresolved_personal_conflicts",
            "exact_identity_roles",
            "positive_identity_roles",
        ],
        "review_links.csv": [
            "review_link_id",
            "left_record_id",
            "right_record_id",
            "unverified",
            "human_review_required",
            "classification_result_count",
            "classifications",
            "pair_result_ids",
            "unverified_cross_pairs",
            "reasons",
        ],
        "unassigned_records.csv": ["record_id", "source_values"],
    }

    rows_by_name = {}
    for path in paths:
        headers, rows = _read_csv(path)
        assert headers == expected_headers[path.name]
        rows_by_name[path.name] = rows

    summary = {row["metric"]: row["value"] for row in rows_by_name["summary.csv"]}
    assert int(summary["records_analyzed"]) == len(dataset.records)
    assert int(summary["classification_count_EXACT_DUPLICATE"]) == report[
        "summary"
    ]["classification_counts"]["EXACT_DUPLICATE"]
    assert len(rows_by_name["groups.csv"]) == len(grouping.groups)
    assert all(
        row["human_review_required"] in {"true", "false"}
        for row in rows_by_name["groups.csv"]
    )
    assert any(
        row["human_review_required"] == "true"
        for row in rows_by_name["groups.csv"]
    )
    assert len(rows_by_name["group_members.csv"]) == report["summary"][
        "grouped_record_count"
    ]
    assert len(rows_by_name["pair_details.csv"]) == report["summary"][
        "classification_result_count"
    ]
    assert len(rows_by_name["review_links.csv"]) == len(grouping.review_links)
    assert all(
        row["human_review_required"] == "true"
        for row in rows_by_name["review_links.csv"]
    )
    assert len(rows_by_name["unassigned_records.csv"]) == len(
        grouping.unassigned_record_ids
    )


def test_empty_csv_export_keeps_headers_and_has_no_detail_rows(
    tmp_path: Path,
) -> None:
    report = build_report(
        Dataset(records=(), source="empty.csv"),
        group_classified_pairs((), ()),
    )

    paths = export_csv_report(report, tmp_path)

    assert tuple(path.name for path in paths) == CSV_FILENAMES
    for path in paths:
        headers, rows = _read_csv(path)
        assert headers
        if path.name != "summary.csv":
            assert rows == []


def test_pair_details_keep_multiple_results_for_one_pair(
    synthetic_run: tuple[Dataset, GroupingResult],
    tmp_path: Path,
) -> None:
    dataset, grouping = synthetic_run
    original = next(
        result
        for group in grouping.groups
        for result in group.pair_results
        if {result.left_record_id, result.right_record_id} == {"r01", "r02"}
    )
    alternative = replace(
        original,
        classification=Classification.POSSIBLE_DUPLICATE,
        human_review_required=True,
        reasons=("Alternative classified result.",),
    )
    custom_grouping = GroupingResult(
        groups=(),
        review_links=(
            ReviewLink(
                left_record_id=original.left_record_id,
                right_record_id=original.right_record_id,
                pair_results=(original, alternative),
                reasons=("Conflicting pair results.",),
                human_review_required=True,
            ),
        ),
        unassigned_record_ids=tuple(
            sorted(record.record_id for record in dataset.records)
        ),
    )
    report = build_report(dataset, custom_grouping)

    paths = export_csv_report(report, tmp_path)
    pair_rows = dict(zip(CSV_FILENAMES, paths, strict=True))["pair_details.csv"]
    _, rows = _read_csv(pair_rows)

    assert len(rows) == 2
    assert {(row["left_record_id"], row["right_record_id"]) for row in rows} == {
        (original.left_record_id, original.right_record_id)
    }
    assert {row["classification"] for row in rows} == {
        "EXACT_DUPLICATE",
        "POSSIBLE_DUPLICATE",
    }
    assert len({row["pair_result_id"] for row in rows}) == 2


def test_pair_details_preserve_both_comparison_sides_and_multiple_conflicts(
    synthetic_run: tuple[Dataset, GroupingResult],
    tmp_path: Path,
) -> None:
    dataset, grouping = synthetic_run
    report = build_report(dataset, grouping)
    # r03/r04 genuinely carries two conflicts (name.given and company); the report is not modified.
    pair = next(
        pair
        for group in report["groups"]
        for pair in group["pair_results"]
        if {pair["left_record_id"], pair["right_record_id"]} == {"r03", "r04"}
    )
    assert {item["role_path"] for item in pair["conflicts"]} == {"name.given", "company"}

    paths = export_csv_report(report, tmp_path)
    pair_rows_path = dict(zip(CSV_FILENAMES, paths, strict=True))[
        "pair_details.csv"
    ]
    _, rows = _read_csv(pair_rows_path)

    # Both sides of the comparison evidence keep their own original values (r01/r02 differ only in case).
    email_row = next(row for row in rows if row["left_record_id"] == "r01")
    email = next(
        item
        for item in json.loads(email_row["comparison_evidence"])
        if item["role_path"] == "email"
    )
    assert email["left_values"][0]["original"] == "ava.johnson@northstar.example"
    assert email["right_values"][0]["original"] == "AVA.JOHNSON@NORTHSTAR.EXAMPLE"

    # Every conflict of the pair is exported, with both sides' original and normalised values.
    pair_row = next(row for row in rows if row["left_record_id"] == "r03")
    conflicts = json.loads(pair_row["conflicts"])
    assert len(conflicts) == len(pair["conflicts"]) == 2
    assert conflicts == pair["conflicts"]
    by_role = {item["role_path"]: item for item in conflicts}
    assert by_role["name.given"]["left_values"][0]["original"] == "Jonathan"
    assert by_role["name.given"]["right_values"][0]["original"] == "Jon"
    assert by_role["company"]["left_values"][0]["original"] == "BrightPath Systems"
    assert by_role["company"]["left_values"][0]["normalized"] == "bright path systems"
    assert by_role["company"]["right_values"][0]["original"] == "Bright Path System"
    assert by_role["company"]["right_values"][0]["normalized"] == "bright path system"


def test_csv_export_includes_unverified_relationships_and_missing_cross_pairs(
    tmp_path: Path,
) -> None:
    dataset = Dataset(
        records=(
            Record("A", {"Name": "Ada"}),
            Record("B", {"Name": "Bea"}),
            Record("C", {"Name": "Cal"}),
        ),
        source="synthetic.csv",
    )
    grouping = GroupingResult(
        groups=(),
        review_links=(
            ReviewLink(
                left_record_id="A",
                right_record_id="B",
                pair_results=(),
                reasons=("Missing cross-pair comparison: A-C.",),
                human_review_required=True,
                unverified_cross_pairs=(("A", "C"),),
            ),
            ReviewLink(
                left_record_id="A",
                right_record_id="C",
                pair_results=(),
                reasons=("No classified pair result was supplied for A-C.",),
                human_review_required=True,
                unverified=True,
            ),
        ),
        unassigned_record_ids=("A", "B", "C"),
    )
    report = build_report(dataset, grouping)

    paths = export_csv_report(report, tmp_path)
    review_path = dict(zip(CSV_FILENAMES, paths, strict=True))["review_links.csv"]
    _, rows = _read_csv(review_path)

    assert len(rows) == 2
    unverified = next(row for row in rows if row["unverified"] == "true")
    assert (unverified["left_record_id"], unverified["right_record_id"]) == (
        "A",
        "C",
    )
    blocked = next(
        row
        for row in rows
        if row["left_record_id"] == "A" and row["right_record_id"] == "B"
    )
    assert json.loads(blocked["unverified_cross_pairs"]) == [["A", "C"]]


def test_csv_export_preserves_utf8_source_values(tmp_path: Path) -> None:
    dataset = Dataset(
        records=(Record("A", {"First_Name": "José"}),),
        source="unicode.csv",
    )
    report = build_report(
        dataset,
        group_classified_pairs(("A",), ()),
    )

    paths = export_csv_report(report, tmp_path)
    unassigned_path = dict(zip(CSV_FILENAMES, paths, strict=True))[
        "unassigned_records.csv"
    ]

    assert "José".encode("utf-8") in unassigned_path.read_bytes()
    _, rows = _read_csv(unassigned_path)
    assert json.loads(rows[0]["source_values"]) == {"First_Name": "José"}


def test_csv_export_is_deterministic_and_leaves_unrelated_files_untouched(
    synthetic_run: tuple[Dataset, GroupingResult],
    tmp_path: Path,
) -> None:
    dataset, grouping = synthetic_run
    report = build_report(dataset, grouping)
    reordered_report = copy.deepcopy(report)
    reordered_report["groups"].reverse()
    reordered_report["review_links"].reverse()
    reordered_report["unassigned_records"].reverse()
    for group in reordered_report["groups"]:
        group["member_records"].reverse()
        group["pair_results"].reverse()
    for link in reordered_report["review_links"]:
        link["pair_results"].reverse()

    first_directory = tmp_path / "first"
    second_directory = tmp_path / "second"
    first_directory.mkdir()
    sentinel = first_directory / "keep.txt"
    sentinel.write_text("leave this file unchanged", encoding="utf-8")

    first_paths = export_csv_report(report, first_directory)
    second_paths = export_csv_report(reordered_report, second_directory)

    assert tuple(path.name for path in first_paths) == CSV_FILENAMES
    assert tuple(path.name for path in second_paths) == CSV_FILENAMES
    assert [path.read_bytes() for path in first_paths] == [
        path.read_bytes() for path in second_paths
    ]
    assert sentinel.read_text(encoding="utf-8") == "leave this file unchanged"
    assert set(path.name for path in first_directory.iterdir()) == set(CSV_FILENAMES) | {
        "keep.txt"
    }


def _classification_results(grouping: GroupingResult) -> tuple[ClassificationResult, ...]:
    return tuple(
        result
        for relationship in (*grouping.groups, *grouping.review_links)
        for result in relationship.pair_results
    )


def test_pair_first_report_preserves_complete_evidence_without_grouping(
    synthetic_run: tuple[Dataset, GroupingResult],
) -> None:
    dataset, grouping = synthetic_run
    results = _classification_results(grouping)
    original_results = copy.deepcopy(results)
    legacy = build_report(dataset, grouping)

    report = build_report(dataset, iter(results))

    expected = [
        result
        for relationship in (*legacy["groups"], *legacy["review_links"])
        for result in relationship["pair_results"]
    ]
    assert sorted(report["pair_results"], key=json.dumps) == sorted(
        expected, key=json.dumps,
    )
    assert results == original_results
    assert report["schema_version"] == "1.1"
    assert report["reporting_mode"] == "pairs"
    assert report["groups"] == []
    assert report["summary"]["classification_result_count"] == len(results)
    assert report["summary"]["human_review_required_pair_count"] == sum(
        result.human_review_required for result in results
    )
    related_ids = {
        record_id
        for result in results
        for record_id in (result.left_record_id, result.right_record_id)
    }
    assert {
        record["record_id"] for record in report["no_candidate_records"]
    } == {record.record_id for record in dataset.records} - related_ids
    assert report["unassigned_records"] == report["no_candidate_records"]
    assert json.loads(report_to_json(report)) == report


@pytest.mark.parametrize("record_ids", [(), ("A",)])
def test_pair_first_empty_and_no_candidate_records(
    record_ids: tuple[str, ...], tmp_path: Path,
) -> None:
    dataset = Dataset(
        records=tuple(Record(record_id, {"Name": "Ada"}) for record_id in record_ids),
        source="no-candidates.csv",
    )
    report = build_report(dataset, ())

    assert report["pair_results"] == []
    assert report["review_links"] == []
    assert report["summary"]["no_candidate_record_count"] == len(record_ids)
    assert report["unassigned_records"] == [
        {"record_id": record_id, "source_values": {"Name": "Ada"}}
        for record_id in record_ids
    ]
    assert "unique" not in report_to_json(report).lower()
    paths = export_csv_report(report, tmp_path)
    assert len(paths) == 6
    for path in paths:
        headers, rows = _read_csv(path)
        assert headers
        if path.name not in {"summary.csv", "unassigned_records.csv"}:
            assert rows == []


def test_pair_first_conflicts_competition_and_repeated_results(
    synthetic_run: tuple[Dataset, GroupingResult], tmp_path: Path,
) -> None:
    dataset, grouping = synthetic_run
    results = _classification_results(grouping)
    original = next(
        result for result in results
        if result.classification is Classification.EXACT_DUPLICATE
    )
    conflicting = next(
        result for result in results if result.unresolved_personal_conflicts
    )
    competitor_id = next(
        record.record_id for record in dataset.records
        if record.record_id not in {original.left_record_id, original.right_record_id}
    )
    competing = replace(
        conflicting,
        left_record_id=original.left_record_id,
        right_record_id=competitor_id,
        score_details=replace(
            conflicting.score_details,
            left_record_id=original.left_record_id,
            right_record_id=competitor_id,
        ),
    )
    alternative = replace(
        original, classification=Classification.POSSIBLE_DUPLICATE,
        human_review_required=True, reasons=("Alternative result requires review.",),
    )
    supplied = (original, original, alternative, competing)
    report = build_report(dataset, supplied)

    assert len(report["pair_results"]) == 4
    assert report["summary"]["classified_pair_count"] == 2
    assert report["summary"]["human_review_required_pair_count"] == 2
    assert report["groups"] == []
    assert len(report["review_links"]) == 2
    competition = next(
        link for link in report["review_links"]
        if link["right_record_id"] == competitor_id
    )
    assert competition["pair_results"][0]["unresolved_personal_conflicts"]
    assert competition["pair_results"][0]["conflicts"]
    assert not competition["unverified"]
    assert competition["unverified_cross_pairs"] == []
    assert not any(
        {pair["left_record_id"], pair["right_record_id"]}
        == {original.right_record_id, competitor_id}
        for pair in report["pair_results"]
    )
    paths = export_csv_report(report, tmp_path)
    _, summary_rows = _read_csv(next(p for p in paths if p.name == "summary.csv"))
    assert {row["metric"]: row["value"] for row in summary_rows}[
        "reporting_mode"
    ] == "pairs"
    _, pair_rows = _read_csv(next(p for p in paths if p.name == "pair_details.csv"))
    assert len(pair_rows) == 4
    assert all(row["relationship_type"] == "pair" for row in pair_rows)
    _, links = _read_csv(next(p for p in paths if p.name == "review_links.csv"))
    pair_ids = {row["pair_result_id"] for row in pair_rows}
    assert all(
        set(json.loads(link["pair_result_ids"])) <= pair_ids for link in links
    )
    assert sorted(len(json.loads(link["pair_result_ids"])) for link in links) == [1, 3]
    csv_conflict = next(
        row for row in pair_rows if row["right_record_id"] == competitor_id
    )
    assert json.loads(csv_conflict["comparison_evidence"]) == (
        competition["pair_results"][0]["comparison_evidence"]
    )
    assert json.loads(csv_conflict["conflicts"]) == (
        competition["pair_results"][0]["conflicts"]
    )


def test_optional_grouping_retains_legacy_output_and_canonical_results(
    synthetic_run: tuple[Dataset, GroupingResult], tmp_path: Path,
) -> None:
    dataset, grouping = synthetic_run
    results = _classification_results(grouping)
    legacy = build_report(dataset, grouping)

    report = build_report(dataset, results, grouping=grouping)

    assert report["reporting_mode"] == "grouped"
    for key in ("groups", "review_links", "unassigned_records"):
        assert report[key] == legacy[key]
    assert report["pair_results"] == build_report(dataset, results)["pair_results"]
    assert build_report(dataset, grouping=grouping) == legacy
    paths = export_csv_report(report, tmp_path)
    _, rows = _read_csv(next(p for p in paths if p.name == "pair_details.csv"))
    assert len(rows) == len(results)
    assert any(row["group_id"] for row in rows)


def test_optional_grouping_preserves_unverified_cross_pairs(
    synthetic_run: tuple[Dataset, GroupingResult], tmp_path: Path,
) -> None:
    dataset, grouping = synthetic_run
    original = next(
        result for result in _classification_results(grouping)
        if result.classification is Classification.EXACT_DUPLICATE
    )
    third_id = next(
        record.record_id for record in dataset.records
        if record.record_id not in {original.left_record_id, original.right_record_id}
    )
    extension = replace(
        original, left_record_id=original.right_record_id, right_record_id=third_id,
        score_details=replace(
            original.score_details,
            left_record_id=original.right_record_id, right_record_id=third_id,
        ),
    )
    supplied = (original, extension, original)
    optional_grouping = group_classified_pairs(
        (record.record_id for record in dataset.records), supplied,
    )
    report = build_report(dataset, supplied, grouping=optional_grouping)

    assert report["summary"]["classification_result_count"] == 3
    assert report["summary"]["unverified_relationship_count"] == 1
    missing = next(link for link in report["review_links"] if link["unverified"])
    assert {missing["left_record_id"], missing["right_record_id"]} == {
        original.left_record_id, third_id,
    }
    assert missing["pair_results"] == []
    assert len(report["pair_results"]) == 3
    paths = export_csv_report(report, tmp_path)
    _, rows = _read_csv(next(p for p in paths if p.name == "pair_details.csv"))
    assert len(rows) == 3
    _, links = _read_csv(next(p for p in paths if p.name == "review_links.csv"))
    assert all(
        int(link["classification_result_count"])
        == len(json.loads(link["pair_result_ids"]))
        == len(json.loads(link["classifications"]))
        for link in links
    )
    unverified = next(link for link in links if link["unverified"] == "true")
    assert json.loads(unverified["pair_result_ids"]) == []


@pytest.mark.parametrize("grouped", [False, True])
def test_pair_first_output_is_deterministic(
    synthetic_run: tuple[Dataset, GroupingResult], tmp_path: Path, grouped: bool,
) -> None:
    dataset, grouping = synthetic_run
    results = _classification_results(grouping)
    optional_grouping = grouping if grouped else None
    first = build_report(dataset, results, grouping=optional_grouping)
    second = build_report(
        Dataset(records=tuple(reversed(dataset.records)), source=dataset.source),
        reversed(results), grouping=optional_grouping,
    )

    assert report_to_json(first) == report_to_json(second)
    first_paths = export_csv_report(first, tmp_path / "first")
    second_paths = export_csv_report(second, tmp_path / "second")
    assert [path.read_bytes() for path in first_paths] == [
        path.read_bytes() for path in second_paths
    ]


def test_pair_first_rejects_invalid_relationships_and_mismatched_grouping(
    synthetic_run: tuple[Dataset, GroupingResult],
) -> None:
    dataset, grouping = synthetic_run
    results = _classification_results(grouping)
    original = results[0]
    with pytest.raises(ReportingError, match="unknown record"):
        build_report(dataset, (replace(original, left_record_id="unknown"),))
    with pytest.raises(ReportingError, match="itself"):
        build_report(
            dataset, (replace(original, left_record_id=original.right_record_id),),
        )
    with pytest.raises(ReportingError, match="IDs must be unique"):
        build_report(
            Dataset(records=(dataset.records[0], dataset.records[0]), source="bad"),
            (),
        )
    with pytest.raises(ReportingError, match="preserve the supplied"):
        build_report(dataset, (), grouping=grouping)
    with pytest.raises(ReportingError, match="preserve the supplied"):
        build_report(
            dataset,
            tuple(replace(result, reasons=("Changed evidence.",)) for result in results),
            grouping=grouping,
        )
    with pytest.raises(ReportingError, match="only once"):
        build_report(dataset, grouping, grouping=grouping)
