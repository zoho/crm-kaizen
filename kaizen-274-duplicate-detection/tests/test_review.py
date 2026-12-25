from __future__ import annotations

import ast
import csv
import hashlib
import json
import os
import socket
from datetime import datetime, timezone
from pathlib import Path

import pytest

from review_support import (  # noqa: F401  (fixtures)
    EXACT, EXACT_WITH_CONFLICT, EXACT_WITH_FUZZY_NAME, PAIR_COUNT, POSSIBLE_UNRESOLVED, PROBABLE, ROOT, report_dir, review_template_run,
)
from zoho_dedupe.merge.inputs import load_labels
from zoho_dedupe.review.run import (
    ReviewRunError, conflict_rows, evidence_rows, filter_candidates, load_review_run, neighbours,
    record_value_rows, review_state, score_rows,
)
from zoho_dedupe.review.store import (
    EXPORT_COLUMNS, JOURNAL_NAME, LABEL_SOURCE, DecisionStore, ReviewStoreError,
)

REVIEW_PACKAGE = ROOT / "src" / "zoho_dedupe" / "review"


@pytest.fixture
def run(report_dir: Path):
    return load_review_run(report_dir)


@pytest.fixture
def store(run, tmp_path: Path) -> DecisionStore:
    return DecisionStore(run, tmp_path / "review_out")


def snapshot(directory: Path) -> dict[str, tuple[str, int]]:
    return {p.name: (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in sorted(directory.iterdir())}


def edit_csv(directory: Path, name: str, edit) -> None:
    path = directory / name
    rows = list(csv.DictReader(path.open(encoding="utf-8", newline="")))
    fields = list(rows[0].keys())
    edit(rows)
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


# --- loading -----------------------------------------------------------------------------------------------

def test_a_valid_run_loads_with_every_candidate_group_and_link(run, report_dir: Path) -> None:
    assert len(run.candidates) == PAIR_COUNT
    assert {c.classification for c in run.candidates} == {"EXACT_DUPLICATE", "PROBABLE_DUPLICATE", "POSSIBLE_DUPLICATE"}
    assert run.groups and run.review_links
    assert run.metadata["reporting_mode"] == "grouped"
    assert load_review_run(report_dir).fingerprint == run.fingerprint
    assert run.candidate(EXACT).left_record_id == "r01"


@pytest.mark.parametrize("name", ["pair_details.csv", "groups.csv", "group_members.csv", "review_links.csv"])
def test_a_missing_report_file_is_refused(report_dir: Path, name: str) -> None:
    (report_dir / name).unlink()
    with pytest.raises(ReviewRunError, match=name):
        load_review_run(report_dir)


def test_a_missing_report_directory_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ReviewRunError):
        load_review_run(tmp_path / "nope")


def test_missing_columns_are_named(report_dir: Path) -> None:
    path = report_dir / "pair_details.csv"
    lines = path.read_text(encoding="utf-8").splitlines()
    lines[0] = lines[0].replace("comparison_evidence,", "")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(ReviewRunError, match="comparison_evidence"):
        load_review_run(report_dir)


@pytest.mark.parametrize("column, value, message", [
    ("comparison_evidence", "not json", "not valid JSON"),
    ("comparison_evidence", "{}", "must be a JSON list"),
    ("comparison_evidence", '[{"role_path": 1}]', "unrecognised structure"),
    ("human_review_required", "maybe", "'true' or 'false'"),
    ("classification", "SORT_OF_DUPLICATE", "unknown classification"),
    ("score", "not-a-number", "not a number"),
    ("score", "nan", "finite"),
    ("relationship_type", "family", "relationship_type"),
])
def test_malformed_pair_details_are_refused_without_echoing_values(report_dir: Path, column: str, value: str,
                                                                   message: str) -> None:
    def edit(rows):
        rows[0][column] = value
    edit_csv(report_dir, "pair_details.csv", edit)
    with pytest.raises(ReviewRunError, match=message) as info:
        load_review_run(report_dir)
    assert value not in str(info.value)


def test_non_utf8_and_ragged_csv_files_are_refused(report_dir: Path) -> None:
    (report_dir / "groups.csv").write_bytes(b"group_id,member_count\n\xff\xfe\n")
    with pytest.raises(ReviewRunError):
        load_review_run(report_dir)


def test_ragged_rows_are_refused(report_dir: Path) -> None:
    path = report_dir / "review_links.csv"
    path.write_text(path.read_text(encoding="utf-8") + "review-9999,r1\n", encoding="utf-8")
    with pytest.raises(ReviewRunError, match="wrong number of cells"):
        load_review_run(report_dir)


def test_duplicate_pair_ids_are_refused(report_dir: Path) -> None:
    def edit(rows):
        rows[1]["pair_result_id"] = rows[0]["pair_result_id"]
    edit_csv(report_dir, "pair_details.csv", edit)
    with pytest.raises(ReviewRunError, match="more than once"):
        load_review_run(report_dir)


def test_a_pair_comparing_a_record_with_itself_is_refused(report_dir: Path) -> None:
    def edit(rows):
        rows[0]["right_record_id"] = rows[0]["left_record_id"]
    edit_csv(report_dir, "pair_details.csv", edit)
    with pytest.raises(ReviewRunError, match="two different records"):
        load_review_run(report_dir)


def test_inconsistent_group_and_link_references_are_refused(report_dir: Path, tmp_path: Path) -> None:
    import shutil
    for name, edit, message in (
            ("groups.csv", lambda rows: rows.pop(0), "group that is not in groups.csv"),
            ("review_links.csv", lambda rows: rows[0].update(pair_result_ids='["pair-result-999999"]'),
             "not in pair_details.csv"),
            ("groups.csv", lambda rows: rows[0].update(member_count="9"), "member_count")):
        copy = tmp_path / f"copy_{message[:6]}"
        shutil.copytree(report_dir, copy)
        edit_csv(copy, name, edit)
        with pytest.raises(ReviewRunError, match=message):
            load_review_run(copy)


def test_a_report_json_that_disagrees_with_the_csv_files_is_refused(report_dir: Path) -> None:
    report = json.loads((report_dir / "report.json").read_text(encoding="utf-8"))
    report["pair_results"].pop()
    (report_dir / "report.json").write_text(json.dumps(report), encoding="utf-8")
    with pytest.raises(ReviewRunError, match="incomplete or inconsistent"):
        load_review_run(report_dir)


def test_a_malformed_report_json_is_refused(report_dir: Path) -> None:
    (report_dir / "report.json").write_text("{broken", encoding="utf-8")
    with pytest.raises(ReviewRunError, match="report.json"):
        load_review_run(report_dir)


def test_a_run_without_candidates_is_refused(report_dir: Path) -> None:
    edit_csv(report_dir, "pair_details.csv", lambda rows: rows.clear())
    with pytest.raises(ReviewRunError):
        load_review_run(report_dir)


# --- navigation and filtering --------------------------------------------------------------------------------

def test_filters_never_silently_drop_candidates(run, store: DecisionStore) -> None:
    store.record(EXACT, "DUPLICATE", "rev", expected_seq=None)
    store.record(EXACT_WITH_FUZZY_NAME, "NOT_DUPLICATE", "rev", expected_seq=None)
    store.record(POSSIBLE_UNRESOLVED, "DEFER", "rev", expected_seq=None)
    statuses = store.statuses()
    everything = filter_candidates(run.candidates, statuses)
    assert [c.pair_id for c in everything] == [c.pair_id for c in run.candidates]

    def ids(**kw):
        return {c.pair_id for c in filter_candidates(run.candidates, statuses, **kw)}

    assert ids(classifications=["PROBABLE_DUPLICATE"]) == {PROBABLE}
    assert ids(classifications=["POSSIBLE_DUPLICATE", "PROBABLE_DUPLICATE"]) == {
        c.pair_id for c in run.candidates if c.classification != "EXACT_DUPLICATE"}
    assert ids(classifications=["INSUFFICIENT_EVIDENCE"]) == set()
    assert ids(review_states=["Reviewed"]) == {EXACT, EXACT_WITH_FUZZY_NAME}
    assert ids(review_states=["Deferred"]) == {POSSIBLE_UNRESOLVED}
    assert ids(review_states=["Unreviewed"]) == {c.pair_id for c in run.candidates} - {
        EXACT, EXACT_WITH_FUZZY_NAME, POSSIBLE_UNRESOLVED}
    assert ids(conflicts_only=True) == {c.pair_id for c in run.candidates if c.has_conflicts}
    assert EXACT not in ids(conflicts_only=True)
    assert ids(classifications=["EXACT_DUPLICATE"], review_states=["Unreviewed"], conflicts_only=True) == {
        EXACT_WITH_CONFLICT}


def test_an_unreviewed_pair_is_distinct_from_one_marked_not_duplicate(run, store: DecisionStore) -> None:
    store.record(EXACT, "NOT_DUPLICATE", "rev", expected_seq=None)
    statuses = store.statuses()
    assert statuses[EXACT] == "NOT_DUPLICATE" and statuses[EXACT_WITH_FUZZY_NAME] == "UNREVIEWED"
    assert review_state(statuses[EXACT]) == "Reviewed" and review_state(statuses[EXACT_WITH_FUZZY_NAME]) == "Unreviewed"


def test_navigation_moves_within_the_filtered_list() -> None:
    ids = ["a", "b", "c"]
    assert neighbours(ids, "a") == (None, "b")
    assert neighbours(ids, "b") == ("a", "c")
    assert neighbours(ids, "c") == ("b", None)
    assert neighbours(ids, "zzz") == (None, None)


# --- evidence display ------------------------------------------------------------------------------------------

def test_evidence_rows_show_exactly_what_the_report_contains(run, report_dir: Path) -> None:
    raw = {row["pair_result_id"]: row for row in csv.DictReader((report_dir / "pair_details.csv").open(encoding="utf-8"))}
    for candidate in run.candidates:
        rows = evidence_rows(candidate)
        expected = json.loads(raw[candidate.pair_id]["comparison_evidence"])
        assert [r["Role"] for r in rows] == [e["role_path"] for e in expected]
        for row, comparison in zip(rows, expected):
            assert row["Result"] == {"match": "EXACT", "fuzzy_match": "FUZZY", "different": "DIFFERENT",
                                     "missing": "MISSING", "non_comparable": "NOT COMPARABLE"}[comparison["status"]]
            for value in comparison["left_values"]:
                if value["original"] is not None:
                    assert value["original"] in row["Left (original)"]

    fuzzy = {r["Role"]: r for r in evidence_rows(run.candidate(EXACT_WITH_FUZZY_NAME))}["name.full"]
    assert fuzzy["Result"] == "FUZZY" and fuzzy["Similarity"] != "—"
    kinds = {r["Result"] for r in evidence_rows(run.candidate(PROBABLE))}
    assert {"EXACT", "FUZZY", "DIFFERENT", "MISSING"} <= kinds


def test_conflicts_and_unresolved_comparisons_are_shown(run) -> None:
    unresolved = conflict_rows(run.candidate(POSSIBLE_UNRESOLVED))
    assert unresolved and any(r["Unresolved"] == "YES" for r in unresolved)
    recorded = conflict_rows(run.candidate(EXACT_WITH_CONFLICT))
    assert recorded and all(r["Unresolved"] == "no" for r in recorded)
    assert conflict_rows(run.candidate(EXACT)) == []
    assert {r["Role"] for r in score_rows(run.candidate(EXACT))} >= {"name", "email", "phone"}


def test_record_values_are_shown_only_when_the_report_lists_them(run) -> None:
    grouped = run.candidate(PROBABLE)
    values = record_value_rows(run.group_for(grouped), grouped)
    assert values and set(values[0]) == {"Field", "Left", "Right"}
    members = run.group_for(grouped).members
    assert {row["Field"] for row in values} == set(members[grouped.left_record_id]) | set(members[grouped.right_record_id])
    assert run.group_for(run.candidate(POSSIBLE_UNRESOLVED)) is None


def test_group_membership_is_explained_by_the_report(run) -> None:
    candidate = run.candidate(PROBABLE)
    group = run.group_for(candidate)
    assert group.group_id == candidate.group_id and set(group.members) == {candidate.left_record_id, candidate.right_record_id}
    assert [c.pair_id for c in run.pairs_in_group(group.group_id)] == [PROBABLE]
    assert run.review_links_for(run.candidate(POSSIBLE_UNRESOLVED))


# --- decisions -----------------------------------------------------------------------------------------------

def test_a_duplicate_decision_is_saved_and_exports_a_loadable_label(store: DecisionStore, run) -> None:
    moment = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
    event = store.record(EXACT, "DUPLICATE", "reviewer.one", "same person", expected_seq=None, now=moment)
    assert (event.seq, event.decision, event.supersedes) == (1, "DUPLICATE", None)
    assert event.decided_at == "2026-12-21T09:00:00+00:00"

    labels = load_labels(store.export_labels(now=moment))
    label = labels[EXACT]
    candidate = run.candidate(EXACT)
    assert (label.human_decision, label.label_source, label.reviewer_comments) == ("DUPLICATE", LABEL_SOURCE, "same person")
    assert (label.left_record_id, label.right_record_id) == (candidate.left_record_id, candidate.right_record_id)
    assert (label.engine_classification, label.engine_score, label.owner_override) == (
        candidate.classification, candidate.score_text, False)


def test_a_not_duplicate_decision_is_saved_and_exported(store: DecisionStore) -> None:
    store.record(POSSIBLE_UNRESOLVED, "NOT_DUPLICATE", "rev", "different people", expected_seq=None)
    labels = load_labels(store.export_labels())
    assert labels[POSSIBLE_UNRESOLVED].human_decision == "NOT_DUPLICATE"


def test_defer_never_creates_a_label(store: DecisionStore) -> None:
    store.record(EXACT, "DEFER", "rev", "ask the owner", expected_seq=None)
    assert store.statuses()[EXACT] == "DEFERRED"
    with pytest.raises(ReviewStoreError, match="no DUPLICATE or NOT_DUPLICATE"):
        store.export_labels()
    store.record(EXACT_WITH_FUZZY_NAME, "DUPLICATE", "rev", expected_seq=None)
    assert set(load_labels(store.export_labels())) == {EXACT_WITH_FUZZY_NAME}


def test_changing_a_decision_keeps_the_history(store: DecisionStore) -> None:
    first = store.record(EXACT, "DUPLICATE", "rev-a", "looks the same", expected_seq=None)
    second = store.record(EXACT, "NOT_DUPLICATE", "rev-b", "checked the CRM", expected_seq=first.seq)
    third = store.record(EXACT, "DEFER", "rev-b", "unsure", expected_seq=second.seq)
    history = store.history(EXACT)
    assert [(e.seq, e.decision, e.supersedes) for e in history] == [(1, "DUPLICATE", None), (2, "NOT_DUPLICATE", 1), (3, "DEFER", 2)]
    assert store.current(EXACT) == third and store.statuses()[EXACT] == "DEFERRED"
    lines = store.journal_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 4  # header + three events, nothing rewritten
    with pytest.raises(ReviewStoreError, match="no DUPLICATE or NOT_DUPLICATE"):
        store.export_labels()  # the latest event withdrew the label; the earlier ones stay in the journal


def test_the_latest_decision_is_the_one_exported(store: DecisionStore) -> None:
    first = store.record(EXACT, "DUPLICATE", "rev", expected_seq=None)
    store.record(EXACT, "NOT_DUPLICATE", "rev", expected_seq=first.seq)
    assert load_labels(store.export_labels())[EXACT].human_decision == "NOT_DUPLICATE"


def test_a_stale_screen_or_double_save_cannot_write(store: DecisionStore) -> None:
    store.record(EXACT, "DUPLICATE", "rev", "c", expected_seq=None)
    before = store.journal_path.read_bytes()
    with pytest.raises(ReviewStoreError, match="changed since it was opened"):
        store.record(EXACT, "NOT_DUPLICATE", "rev", "c", expected_seq=None)
    with pytest.raises(ReviewStoreError, match="already the current decision"):
        store.record(EXACT, "DUPLICATE", "rev", "c", expected_seq=1)
    assert store.journal_path.read_bytes() == before


@pytest.mark.parametrize("decision, reviewer, comment, message", [
    ("INSUFFICIENT_INFORMATION", "rev", "", "decision must be one of"),
    ("MERGE", "rev", "", "decision must be one of"),
    ("duplicate", "rev", "", "decision must be one of"),
    ("DUPLICATE", "", "", "reviewer identifier is required"),
    ("DUPLICATE", "   ", "", "reviewer identifier is required"),
    ("DUPLICATE", "a" * 101, "", "longer than"),
    ("DUPLICATE", "bad\x00id", "", "control characters"),
    ("DUPLICATE", "two\nlines", "", "single line"),
    ("DUPLICATE", "rev", "x" * 2001, "longer than"),
    ("DUPLICATE", "rev", "esc\x1b[31m", "control characters"),
])
def test_invalid_decisions_are_rejected_and_nothing_is_written(store: DecisionStore, decision, reviewer, comment,
                                                               message: str) -> None:
    before = store.journal_path.read_bytes()
    with pytest.raises(ReviewStoreError, match=message):
        store.record(EXACT, decision, reviewer, comment, expected_seq=None)
    assert store.journal_path.read_bytes() == before


def test_unknown_pairs_and_naive_timestamps_are_rejected(store: DecisionStore) -> None:
    with pytest.raises(ReviewStoreError, match="not in this report set"):
        store.record("pair-result-999999", "DUPLICATE", "rev", expected_seq=None)
    with pytest.raises(ReviewStoreError, match="time zone"):
        store.record(EXACT, "DUPLICATE", "rev", expected_seq=None, now=datetime(2026, 1, 1))


def test_the_journal_holds_ids_and_decisions_but_no_record_values(store: DecisionStore) -> None:
    store.record(EXACT, "DUPLICATE", "rev", "ok", expected_seq=None)
    store.record(PROBABLE, "NOT_DUPLICATE", "rev", expected_seq=None)
    text = store.journal_path.read_text(encoding="utf-8")
    labels = store.export_labels().read_text(encoding="utf-8")
    with (ROOT / "tests" / "fixtures" / "leads_synthetic.csv").open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    values = {row[column] for row in rows for column in ("Email", "Company", "Last_Name", "Phone") if len(row[column]) > 3}
    assert len(values) > 10
    for value in values:
        assert value not in text and value not in labels


# --- journal integrity -----------------------------------------------------------------------------------------

def test_a_journal_bound_to_another_run_is_refused(run, store: DecisionStore, report_dir: Path, tmp_path: Path) -> None:
    store.record(EXACT, "DUPLICATE", "rev", expected_seq=None)
    edit_csv(report_dir, "groups.csv", lambda rows: rows[0].update(human_review_required="true"))
    other = load_review_run(report_dir)
    assert other.fingerprint != run.fingerprint
    with pytest.raises(ReviewStoreError, match="different report set"):
        DecisionStore(other, store.output_directory)


def test_editing_removing_or_reordering_journal_lines_is_detected(store: DecisionStore, run) -> None:
    store.record(EXACT, "DUPLICATE", "rev", expected_seq=None)
    store.record(EXACT_WITH_FUZZY_NAME, "NOT_DUPLICATE", "rev", expected_seq=None)
    original = store.journal_path.read_text(encoding="utf-8")
    lines = original.splitlines()
    variants = {
        "edited": [lines[0], lines[1].replace("DUPLICATE", "NOT_DUPLICATE", 1), lines[2]],
        "removed": [lines[0], lines[2]],
        "reordered": [lines[0], lines[2], lines[1]],
    }
    for name, changed in variants.items():
        store.journal_path.write_text("\n".join(changed) + "\n", encoding="utf-8")
        os.chmod(store.journal_path, 0o600)
        with pytest.raises(ReviewStoreError):
            DecisionStore(run, store.output_directory)
        with pytest.raises(ReviewStoreError):
            store.statuses()
    store.journal_path.write_text(original, encoding="utf-8")
    assert DecisionStore(run, store.output_directory).statuses()[EXACT] == "DUPLICATE"


def test_an_incomplete_last_line_and_foreign_events_are_refused(store: DecisionStore, run) -> None:
    store.record(EXACT, "DUPLICATE", "rev", expected_seq=None)
    good = store.journal_path.read_text(encoding="utf-8")
    store.journal_path.write_text(good + '{"seq":2', encoding="utf-8")
    with pytest.raises(ReviewStoreError, match="incomplete line"):
        store.statuses()
    store.journal_path.write_text(good, encoding="utf-8")
    event = json.loads(good.splitlines()[1])
    event["pair_id"] = "pair-result-999999"
    last_hash = __import__("hashlib").sha256(good.splitlines()[0].encode()).hexdigest()
    event.update(seq=1, prev_sha256=last_hash)
    store.journal_path.write_text(good.splitlines()[0] + "\n" + json.dumps(event, sort_keys=True) + "\n", encoding="utf-8")
    with pytest.raises(ReviewStoreError, match="not in this report set"):
        store.statuses()


# --- output safety -----------------------------------------------------------------------------------------------

def test_output_files_and_directories_are_private(store: DecisionStore) -> None:
    store.record(EXACT, "DUPLICATE", "rev", expected_seq=None)
    exported = store.export_labels()
    assert oct(store.output_directory.stat().st_mode & 0o777) == "0o700"
    assert oct(store.journal_path.stat().st_mode & 0o777) == "0o600"
    assert oct(exported.stat().st_mode & 0o777) == "0o600"


def test_a_group_or_world_readable_journal_is_refused(store: DecisionStore) -> None:
    os.chmod(store.journal_path, 0o644)
    with pytest.raises(ReviewStoreError, match="private regular file"):
        store.statuses()


def test_symlinked_journal_and_output_directory_are_refused(run, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir()
    link = tmp_path / "linked_out"
    link.symlink_to(target)
    with pytest.raises(ReviewStoreError, match="symbolic link"):
        DecisionStore(run, link)

    out = tmp_path / "real_out"
    store = DecisionStore(run, out)
    stolen = tmp_path / "stolen.jsonl"
    stolen.write_text(store.journal_path.read_text(encoding="utf-8"), encoding="utf-8")
    os.chmod(stolen, 0o600)
    store.journal_path.unlink()
    store.journal_path.symlink_to(stolen)
    with pytest.raises(ReviewStoreError):
        store.statuses()
    with pytest.raises(ReviewStoreError):
        store.record(EXACT, "DUPLICATE", "rev", expected_seq=None)


def test_the_output_cannot_be_inside_or_equal_to_the_report_directory(run, report_dir: Path) -> None:
    for place in (report_dir, report_dir / "review"):
        with pytest.raises(ReviewStoreError, match="outside the report directory"):
            DecisionStore(run, place)


def test_exports_never_overwrite_an_existing_file(store: DecisionStore) -> None:
    store.record(EXACT, "DUPLICATE", "rev", expected_seq=None)
    moment = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
    first = store.export_labels(now=moment)
    first_bytes = first.read_bytes()
    second = store.export_labels(now=moment)
    assert first != second and first.read_bytes() == first_bytes and second.exists()
    planted = store.output_directory / "consolidated_labels_20261221T090001Z.csv"
    planted.write_text("historical label file", encoding="utf-8")
    third = store.export_labels(now=datetime(2026, 12, 21, 9, 0, 1, tzinfo=timezone.utc))
    assert planted.read_text(encoding="utf-8") == "historical label file" and third != planted


def test_comments_that_look_like_formulas_are_neutralised_in_the_export(store: DecisionStore) -> None:
    store.record(EXACT, "DUPLICATE", "=cmd|' /C calc'!A0", "=HYPERLINK(\"http://x\")", expected_seq=None)
    path = store.export_labels()
    row = next(csv.DictReader(path.open(encoding="utf-8", newline="")))
    assert row["reviewer_comments"].startswith("'=") and row["reviewer_id"].startswith("'=")
    assert list(row)[:len(EXPORT_COLUMNS)] == list(EXPORT_COLUMNS)
    assert EXACT in load_labels(path)


def test_the_same_two_records_under_two_pair_ids_must_agree_to_export(report_dir: Path, tmp_path: Path) -> None:
    def edit(rows):
        clone = dict(rows[0])
        clone["pair_result_id"] = "pair-result-000099"
        rows.append(clone)
    edit_csv(report_dir, "pair_details.csv", edit)
    (report_dir / "report.json").unlink()
    run = load_review_run(report_dir)
    store = DecisionStore(run, tmp_path / "out")
    assert run.pair_ids_sharing_record_pair(run.candidate(EXACT)) == ("pair-result-000099",)

    store.record(EXACT, "DUPLICATE", "rev", expected_seq=None)
    store.record("pair-result-000099", "NOT_DUPLICATE", "rev", expected_seq=None)
    with pytest.raises(ReviewStoreError, match="conflicting decisions"):
        store.export_labels()
    store.record("pair-result-000099", "DUPLICATE", "rev", expected_seq=2)
    assert set(load_labels(store.export_labels())) == {EXACT, "pair-result-000099"}


# --- the source report is never modified ---------------------------------------------------------------------------

def test_the_source_report_is_read_only_for_the_whole_workflow(report_dir: Path, tmp_path: Path) -> None:
    before = snapshot(report_dir)
    os.chmod(report_dir, 0o500)
    for path in report_dir.iterdir():
        os.chmod(path, 0o400)
    try:
        run = load_review_run(report_dir)
        store = DecisionStore(run, tmp_path / "out")
        first = store.record(EXACT, "DUPLICATE", "rev", expected_seq=None)
        store.record(EXACT, "NOT_DUPLICATE", "rev", expected_seq=first.seq)
        store.export_labels()
        store.statuses()
        assert {n: h for n, (h, _) in snapshot(report_dir).items()} == {n: h for n, (h, _) in before.items()}
        assert {n: m for n, (_, m) in snapshot(report_dir).items()} == {n: m for n, (_, m) in before.items()}
    finally:
        os.chmod(report_dir, 0o700)
        for path in report_dir.iterdir():
            os.chmod(path, 0o600)


# --- no CRM access, no merge ---------------------------------------------------------------------------------------

FORBIDDEN_IMPORTS = ("socket", "ssl", "http", "urllib", "requests", "httpx", "subprocess", "ftplib", "smtplib",
                     "crm", "live_preflight")
# The only merge-package modules the review code may read: label parsing (to prove exports load) and its error type.
ALLOWED_MERGE_MODULES = ("merge.inputs", "merge.errors")


def _imported_modules(path: Path) -> set[str]:
    """Dotted module names imported by a file, with package prefix and relative dots removed."""
    modules: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            modules.update(alias.name.removeprefix("zoho_dedupe.") for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            modules.add((node.module or "").removeprefix("zoho_dedupe."))
    return modules


def test_the_review_package_cannot_reach_the_crm_or_the_merge_code() -> None:
    files = sorted(REVIEW_PACKAGE.glob("*.py"))
    assert {f.name for f in files} >= {"run.py", "store.py", "app.py", "__main__.py"}
    for path in files:
        for module in _imported_modules(path):
            top = module.split(".")[0]
            assert top not in FORBIDDEN_IMPORTS, (path.name, module)
            if top == "merge":
                assert module in ALLOWED_MERGE_MODULES, (path.name, module)
        text = path.read_text(encoding="utf-8")
        for word in ("mergeRecords", "ZohoCRM_", "Authorization", "refresh_token", "access_token", "client_secret",
                     "invokeurl", "urlopen", "execution_cli", "bulk_plan", "prepare_merge"):
            assert word not in text, (path.name, word)
    assert {m for p in files for m in _imported_modules(p) if m.split(".")[0] == "merge"} == set(ALLOWED_MERGE_MODULES)


def test_review_workflow_makes_no_network_calls(report_dir: Path, tmp_path: Path, monkeypatch) -> None:
    calls = []

    def blocked(*args, **kwargs):
        calls.append(args)
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    run = load_review_run(report_dir)
    store = DecisionStore(run, tmp_path / "out")
    store.record(EXACT, "DUPLICATE", "rev", expected_seq=None)
    store.export_labels()
    assert calls == []
