"""Streamlit review screen. All logic lives in ``run`` and ``store``; this file only renders and collects input.

Review only: it never contacts the CRM, builds no merge request and renders no record text as HTML. Record
values are shown with ``st.text`` / ``st.dataframe`` so they are displayed literally.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import streamlit as st

from zoho_dedupe.review.run import (
    CLASSIFICATIONS, DEFERRED, UNREVIEWED, ReviewRunError, conflict_rows, evidence_rows, filter_candidates,
    load_review_run, neighbours, record_value_rows, review_state, score_rows,
)
from zoho_dedupe.review.store import ACTIONS, DecisionStore, ReviewStoreError

REPORT_ENV = "ZOHO_DEDUPE_REVIEW_REPORT"
OUTPUT_ENV = "ZOHO_DEDUPE_REVIEW_OUTPUT"
LOOPBACK = ("127.0.0.1", "localhost", "::1")
RESULT_MARKERS = {"EXACT": "🟢 EXACT", "FUZZY": "🟡 FUZZY", "DIFFERENT": "🔴 DIFFERENT",
                  "MISSING": "⚪ MISSING", "NOT COMPARABLE": "⚫ NOT COMPARABLE"}
STATUS_MARKERS = {UNREVIEWED: "⬜ UNREVIEWED", "DUPLICATE": "✅ DUPLICATE", "NOT_DUPLICATE": "❌ NOT_DUPLICATE",
                  DEFERRED: "⏸ DEFERRED"}
_MARKDOWN_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|~<>$:])")


def _plain(text: object) -> str:
    """Escape markdown so IDs and report text are displayed literally."""
    return _MARKDOWN_SPECIAL.sub(r"\\\1", str(text))


def _conflict_marker(candidate) -> str:
    if candidate.unresolved_personal_conflicts:
        return "🔴 UNRESOLVED"
    return "🟠 recorded" if candidate.conflicts else "none"


def _human_decision(status: str, event) -> str:
    if event is None:
        return "— (not reviewed)"
    return "DEFER (no label)" if status == DEFERRED else event.decision


def _stop_with(message: str) -> None:
    st.error(message)
    st.stop()


def _select(pair_id: str) -> None:
    st.session_state["selected_pair"] = pair_id


def main() -> None:
    st.set_page_config(page_title="Duplicate review (local)", layout="wide")
    if st.get_option("server.address") not in LOOPBACK:
        _stop_with("This review screen only runs on localhost. Start it with `python -m zoho_dedupe.review`, "
                   "which binds to 127.0.0.1.")
    report_dir, output_dir = os.environ.get(REPORT_ENV), os.environ.get(OUTPUT_ENV)
    if not report_dir or not output_dir:
        _stop_with("No review run was supplied. Start the app with `python -m zoho_dedupe.review --report DIR`.")

    try:
        run = _cached_run(report_dir)
        store = DecisionStore(run, output_dir)
        statuses = store.statuses()
    except (ReviewRunError, ReviewStoreError) as exc:
        _stop_with(f"Cannot open this review run: {exc}")
        return

    st.title("Duplicate candidate review")
    st.caption("Review only. This app never contacts Zoho CRM and cannot merge, update or delete records. "
               "A duplicate decision is not a merge approval.")
    details = [f"Report set: {Path(report_dir).name}", f"Run fingerprint: {run.fingerprint[:12]}",
               f"Candidates: {len(run.candidates)}", f"Decision journal: {store.journal_path}"]
    details += [f"{key}: {value}" for key, value in run.metadata.items()]
    st.text("\n".join(details))

    if flash := st.session_state.pop("flash", None):
        st.success(flash)

    # --- sidebar: filters and export ---
    with st.sidebar:
        st.header("Filters")
        st.caption("Nothing selected means all candidates are shown.")
        classifications = st.multiselect("Engine classification", CLASSIFICATIONS)
        review_states = st.multiselect("Review state", ["Unreviewed", "Reviewed", "Deferred"])
        conflicts_only = st.checkbox("Has conflicts")
        st.header("Export")
        st.caption("Writes a new consolidated-labels CSV with the current DUPLICATE / NOT_DUPLICATE decisions. "
                   "Deferred pairs are never exported. Existing files are never overwritten.")
        if st.button("Export labels (new file)"):
            try:
                st.success(f"Exported {store.export_labels()}")
            except ReviewStoreError as exc:
                st.error(str(exc))

    shown = filter_candidates(run.candidates, statuses, classifications=classifications,
                              review_states=review_states, conflicts_only=conflicts_only)
    counts = {name: sum(1 for s in statuses.values() if review_state(s) == name)
              for name in ("Unreviewed", "Reviewed", "Deferred")}
    st.subheader(f"Candidates: showing {len(shown)} of {len(run.candidates)}")
    st.text("  ".join(f"{name}: {count}" for name, count in counts.items()))

    latest = {}
    for event in store.events():
        latest[event.pair_id] = event
    st.dataframe([{
        "Pair ID": c.pair_id, "Left record": c.left_record_id, "Right record": c.right_record_id,
        "Classification": c.classification, "Score": c.score, "Coverage": c.evidence_coverage,
        "Engine: review required": "yes" if c.human_review_required else "no",
        "Review state": review_state(statuses[c.pair_id]),
        "Human decision": _human_decision(statuses[c.pair_id], latest.get(c.pair_id)),
        "Conflicts": _conflict_marker(c), "Group": c.group_id or "—",
    } for c in shown], hide_index=True, width="stretch")

    if not shown:
        st.info("No candidates match the current filters. Clear a filter to see them.")
        return

    pair_ids = [c.pair_id for c in shown]
    if st.session_state.get("selected_pair") not in pair_ids:
        st.session_state["selected_pair"] = pair_ids[0]
    st.selectbox("Open candidate", pair_ids, key="selected_pair",
                 format_func=lambda pid: f"{pid}  ·  {STATUS_MARKERS[statuses[pid]]}")
    pair_id = st.session_state["selected_pair"]
    previous_id, next_id = neighbours(pair_ids, pair_id)
    back, forward, _ = st.columns([1, 1, 6])
    back.button("◀ Previous", disabled=previous_id is None, on_click=_select, args=(previous_id,))
    forward.button("Next ▶", disabled=next_id is None, on_click=_select, args=(next_id,))

    _detail(run, store, pair_id, statuses, latest)


def _detail(run, store, pair_id, statuses, latest) -> None:
    candidate = run.candidate(pair_id)
    st.divider()
    st.subheader(f"Pair {_plain(pair_id)}")
    cols = st.columns(4)
    cols[0].metric("Engine classification", candidate.classification)
    cols[1].metric("Match score", "—" if candidate.score is None else f"{candidate.score:g}")
    cols[2].metric("Evidence coverage", f"{candidate.evidence_coverage:g}")
    cols[3].metric("Engine: human review required", "yes" if candidate.human_review_required else "no")
    for reason in candidate.reasons:
        st.text(f"• {reason}")

    left, right = st.columns(2)
    left.text(f"Left record ID:  {candidate.left_record_id}")
    right.text(f"Right record ID: {candidate.right_record_id}")
    st.caption("CRM links: the report's review_links.csv contains record IDs and review metadata but no URLs, and "
               "this app does not construct them. Open both records in your CRM by ID.")
    for link in run.review_links_for(candidate):
        st.text(f"Review link {link.review_link_id}: unverified={link.unverified}, "
                f"records {link.left_record_id} / {link.right_record_id}, "
                f"{len(link.pair_result_ids)} classification result(s)")
        for reason in link.reasons:
            st.text(f"  • {reason}")
    for other in run.pair_ids_sharing_record_pair(candidate):
        st.warning(f"Pair {_plain(other)} compares the same two records. Both pair IDs must carry the same "
                   "decision before labels can be exported.")

    group = run.group_for(candidate)
    if group:
        st.info(f"This pair belongs to proposed group {_plain(group.group_id)} "
                f"({group.member_count} records). A DUPLICATE decision on this pair does not approve the group or "
                "any other pair, and groups of three or more records are not supported for merging.")
        st.text("Group members: " + ", ".join(group.members))
        for reason in group.reasons:
            st.text(f"  • {reason}")
        others = [c for c in run.pairs_in_group(group.group_id) if c.pair_id != pair_id]
        if others:
            st.text("Other pairs in this group: " + ", ".join(
                f"{c.pair_id} [{statuses[c.pair_id]}]" for c in others))

    st.markdown("**Evidence**  ·  🟢 exact  🟡 fuzzy  🔴 different  ⚪ missing  ⚫ not comparable")
    evidence = [{**row, "Result": RESULT_MARKERS[row["Result"]]} for row in evidence_rows(candidate)]
    st.dataframe(evidence, hide_index=True, width="stretch")
    st.text("Exact identity roles: " + (", ".join(candidate.exact_identity_roles) or "none")
            + "\nPositive identity roles: " + (", ".join(candidate.positive_identity_roles) or "none"))

    conflicts = conflict_rows(candidate)
    if candidate.unresolved_personal_conflicts:
        st.error("Unresolved personal identity conflict: the engine could not reconcile these values.")
    if conflicts:
        st.dataframe(conflicts, hide_index=True, width="stretch")
    else:
        st.text("No conflicts recorded for this pair.")

    with st.expander("Score breakdown"):
        st.dataframe(score_rows(candidate), hide_index=True, width="stretch")
    values = record_value_rows(group, candidate) if group else []
    with st.expander("Record values"):
        if values:
            st.dataframe(values, hide_index=True, width="stretch")
        else:
            st.text("The report does not include full record values for this pair; only the compared fields "
                    "above are available. Open the records in the CRM for anything else.")

    _decision_panel(store, pair_id, latest.get(pair_id), statuses[pair_id])


def _decision_panel(store, pair_id, current, status) -> None:
    st.divider()
    st.subheader("Human decision")
    st.text(f"Current status: {STATUS_MARKERS[status]}")
    history = store.history(pair_id)
    if history:
        st.dataframe([{"Seq": e.seq, "Decided at": e.decided_at, "Decision": e.decision, "Reviewer": e.reviewer_id,
                       "Comment": e.comment, "Supersedes": "—" if e.supersedes is None else e.supersedes}
                      for e in history], hide_index=True, width="stretch")
    else:
        st.text("No decision recorded for this pair yet.")

    with st.form(f"decision_form_{pair_id}_{current.seq if current else 'none'}"):
        st.caption("DUPLICATE: both records are the same entity. NOT_DUPLICATE: they are different entities. "
                   "DEFER: revisit later; creates no label. Do not paste record contents or credentials here.")
        decision = st.radio("Decision", ACTIONS, index=None)
        reviewer = st.text_input("Reviewer identifier", key="reviewer_id")
        comment = st.text_area("Comment (optional)")
        submitted = st.form_submit_button("Save decision")
    if submitted:
        if decision is None:
            st.error("Choose DUPLICATE, NOT_DUPLICATE or DEFER before saving.")
            return
        try:
            event = store.record(pair_id, decision, reviewer, comment, expected_seq=current.seq if current else None)
        except ReviewStoreError as exc:
            st.error(str(exc))
            return
        st.session_state["flash"] = f"Saved {event.decision} for {pair_id} (event {event.seq})."
        st.rerun()


@st.cache_resource(show_spinner=False)
def _cached_run(report_dir: str):
    return load_review_run(report_dir)


main()
