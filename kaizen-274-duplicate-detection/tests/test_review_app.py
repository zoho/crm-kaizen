"""Drives the real Streamlit script headlessly with ``streamlit.testing.v1.AppTest`` (no server, no browser)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import streamlit.config as streamlit_config
from streamlit.testing.v1 import AppTest

from review_support import (  # noqa: F401  (fixtures)
    EXACT, EXACT_WITH_FUZZY_NAME, PAIR_COUNT, POSSIBLE_UNRESOLVED, PROBABLE, ROOT, report_dir, review_template_run,
)

APP = ROOT / "src" / "zoho_dedupe" / "review" / "app.py"


@pytest.fixture
def loopback():
    streamlit_config.set_option("server.address", "127.0.0.1")
    yield
    streamlit_config.set_option("server.address", None)


@pytest.fixture
def app(report_dir: Path, tmp_path: Path, monkeypatch, loopback) -> AppTest:
    monkeypatch.setenv("ZOHO_DEDUPE_REVIEW_REPORT", str(report_dir))
    monkeypatch.setenv("ZOHO_DEDUPE_REVIEW_OUTPUT", str(tmp_path / "out"))
    return AppTest.from_file(str(APP), default_timeout=60).run()


def journal(tmp_path: Path) -> list[dict]:
    lines = (tmp_path / "out" / "review_events.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines[1:]]


def button(app: AppTest, label: str):
    return next(b for b in [*app.button, *app.sidebar.button] if b.label == label)


def table_with(app: AppTest, column: str):
    return next(d.value for d in app.dataframe if column in d.value.columns)


def save(app: AppTest, decision: str | None, reviewer: str = "reviewer.one", comment: str = "") -> AppTest:
    if decision is not None:
        app.radio[0].set_value(decision)
    app.text_input(key="reviewer_id").set_value(reviewer)
    app.text_area[0].set_value(comment)
    button(app, "Save decision").click()
    return app.run()


def test_the_screen_lists_every_candidate_without_filters(app: AppTest) -> None:
    assert not app.exception
    assert any(f"showing {PAIR_COUNT} of {PAIR_COUNT}" in s.value for s in app.subheader)
    table = table_with(app, "Pair ID")
    assert len(table) == PAIR_COUNT
    assert {"Pair ID", "Left record", "Right record", "Classification", "Score", "Coverage", "Review state",
            "Human decision", "Conflicts", "Group"} <= set(table.columns)
    assert set(table["Review state"]) == {"Unreviewed"} and set(table["Human decision"]) == {"— (not reviewed)"}
    assert any("never contacts Zoho CRM" in c.value for c in app.caption)


def test_filters_narrow_the_list_and_state_the_count(app: AppTest) -> None:
    app.sidebar.multiselect[0].set_value(["PROBABLE_DUPLICATE"]).run()
    assert any(f"showing 1 of {PAIR_COUNT}" in s.value for s in app.subheader)
    assert list(table_with(app, "Pair ID")["Pair ID"]) == [PROBABLE]
    app.sidebar.multiselect[0].set_value([]).run()
    app.sidebar.checkbox[0].check().run()
    assert 0 < len(table_with(app, "Pair ID")) < PAIR_COUNT
    app.sidebar.multiselect[0].set_value(["INSUFFICIENT_EVIDENCE"]).run()
    assert any("No candidates match" in i.value for i in app.info)


def test_the_detail_screen_shows_evidence_conflicts_and_group_context(app: AppTest) -> None:
    app.selectbox(key="selected_pair").select(PROBABLE).run()
    evidence = table_with(app, "Result")
    assert {"🟢 EXACT", "🟡 FUZZY", "🔴 DIFFERENT", "⚪ MISSING"} <= set(evidence["Result"])
    assert any("proposed group" in i.value and "does not approve the group" in i.value for i in app.info)
    assert any("no URLs" in c.value for c in app.caption)
    assert not any("http" in t.value for t in app.text)

    app.selectbox(key="selected_pair").select(POSSIBLE_UNRESOLVED).run()
    assert any("Unresolved personal identity conflict" in e.value for e in app.error)
    assert "YES" in set(table_with(app, "Unresolved")["Unresolved"])
    assert not any("proposed group" in i.value for i in app.info)


def test_navigation_buttons_step_through_the_list(app: AppTest) -> None:
    assert app.selectbox(key="selected_pair").value == EXACT
    button(app, "Next ▶").click().run()
    assert app.selectbox(key="selected_pair").value == "pair-result-000002"
    button(app, "◀ Previous").click().run()
    assert app.selectbox(key="selected_pair").value == EXACT
    assert button(app, "◀ Previous").disabled


def test_saving_a_duplicate_decision_requires_an_explicit_save(app: AppTest, tmp_path: Path) -> None:
    app.radio[0].set_value("DUPLICATE").run()
    app.text_input(key="reviewer_id").set_value("reviewer.one").run()
    assert not (tmp_path / "out" / "review_events.jsonl").read_text(encoding="utf-8").count("DECISION")

    app = save(app, "DUPLICATE", comment="same person")
    assert not app.exception
    events = journal(tmp_path)
    assert [(e["pair_id"], e["decision"], e["reviewer_id"], e["comment"]) for e in events] == [
        (EXACT, "DUPLICATE", "reviewer.one", "same person")]
    assert any("Saved DUPLICATE" in s.value for s in app.success)
    assert list(table_with(app, "Pair ID")["Human decision"])[0] == "DUPLICATE"
    history = table_with(app, "Decided at")
    assert list(history["Decision"]) == ["DUPLICATE"]


def test_saving_without_choosing_an_action_or_reviewer_writes_nothing(app: AppTest, tmp_path: Path) -> None:
    app = save(app, None)
    assert any("Choose DUPLICATE" in e.value for e in app.error)
    app = save(app, "DUPLICATE", reviewer="  ")
    assert any("reviewer identifier is required" in e.value for e in app.error)
    assert journal(tmp_path) == []


def test_not_duplicate_and_defer_are_recorded_and_defer_exports_no_label(app: AppTest, tmp_path: Path) -> None:
    app = save(app, "NOT_DUPLICATE", comment="different people")
    app.selectbox(key="selected_pair").select(EXACT_WITH_FUZZY_NAME).run()
    app = save(app, "DEFER", comment="ask the owner")
    assert [e["decision"] for e in journal(tmp_path)] == ["NOT_DUPLICATE", "DEFER"]
    states = dict(zip(table_with(app, "Pair ID")["Pair ID"], table_with(app, "Pair ID")["Review state"]))
    assert states[EXACT] == "Reviewed" and states[EXACT_WITH_FUZZY_NAME] == "Deferred" and states[PROBABLE] == "Unreviewed"

    button(app, "Export labels (new file)").click().run()
    exported = sorted((tmp_path / "out").glob("consolidated_labels_*.csv"))
    assert len(exported) == 1
    text = exported[0].read_text(encoding="utf-8")
    assert EXACT in text and EXACT_WITH_FUZZY_NAME not in text


def test_exporting_with_only_deferred_pairs_creates_no_file(app: AppTest, tmp_path: Path) -> None:
    app = save(app, "DEFER")
    button(app, "Export labels (new file)").click().run()
    assert any("no DUPLICATE or NOT_DUPLICATE" in e.value for e in app.sidebar.error)
    assert not list((tmp_path / "out").glob("consolidated_labels_*.csv"))


def test_a_reopened_pair_shows_its_history_and_a_new_decision_supersedes_the_old(app: AppTest, tmp_path: Path) -> None:
    save(app, "DUPLICATE", comment="first look")
    app = AppTest.from_file(str(APP), default_timeout=60).run()  # a fresh session reopens the saved review
    assert list(table_with(app, "Decided at")["Decision"]) == ["DUPLICATE"]
    app = save(app, "NOT_DUPLICATE", comment="second look")
    assert list(table_with(app, "Decided at")["Decision"]) == ["DUPLICATE", "NOT_DUPLICATE"]
    assert [(e["decision"], e["supersedes"]) for e in journal(tmp_path)] == [("DUPLICATE", None), ("NOT_DUPLICATE", 1)]


def test_the_screen_refuses_to_run_off_localhost(report_dir: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ZOHO_DEDUPE_REVIEW_REPORT", str(report_dir))
    monkeypatch.setenv("ZOHO_DEDUPE_REVIEW_OUTPUT", str(tmp_path / "out"))
    streamlit_config.set_option("server.address", "0.0.0.0")
    try:
        app = AppTest.from_file(str(APP), default_timeout=60).run()
    finally:
        streamlit_config.set_option("server.address", None)
    assert any("only runs on localhost" in e.value for e in app.error)
    assert not (tmp_path / "out").exists() and not app.dataframe


def test_a_broken_run_is_reported_without_a_traceback(report_dir: Path, tmp_path: Path, monkeypatch, loopback) -> None:
    (report_dir / "groups.csv").unlink()
    monkeypatch.setenv("ZOHO_DEDUPE_REVIEW_REPORT", str(report_dir))
    monkeypatch.setenv("ZOHO_DEDUPE_REVIEW_OUTPUT", str(tmp_path / "out"))
    app = AppTest.from_file(str(APP), default_timeout=60).run()
    assert not app.exception
    assert any("Cannot open this review run" in e.value and "groups.csv" in e.value for e in app.error)
    assert not app.dataframe


def test_the_launcher_validates_the_run_before_starting_anything(report_dir: Path, tmp_path: Path, capsys) -> None:
    from zoho_dedupe.review.__main__ import main

    (report_dir / "pair_details.csv").unlink()
    assert main(["--report", str(report_dir), "--output", str(tmp_path / "out")]) == 2
    assert "Cannot start the review" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()
