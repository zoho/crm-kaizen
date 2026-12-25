from __future__ import annotations

import csv
import json
from dataclasses import fields
from pathlib import Path

import pytest

from zoho_dedupe.classification import (
    DEFAULT_CLASSIFICATION_THRESHOLDS,
    Classification,
)
from zoho_dedupe.config import load_config
from zoho_dedupe.evaluation import (
    NOT_CANDIDATE,
    OPERATING_POINTS,
    Confusion,
    EvaluationError,
    confusion,
    evaluation_config,
    format_summary,
    load_evaluation_dataset,
    load_labels,
    main,
    predicted_pairs,
    run_engine,
    run_evaluation,
    write_report,
)

ROOT = Path(__file__).parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
CSV_PATH = FIXTURES / "accuracy_eval_leads.csv"
LABELS_PATH = FIXTURES / "accuracy_eval_labels.json"
BASELINE_PATH = FIXTURES / "accuracy_eval_baseline.json"
CONFIG_PATH = ROOT / "config.example.json"


@pytest.fixture(scope="module")
def report() -> dict:
    return run_evaluation(CSV_PATH, LABELS_PATH, CONFIG_PATH)


@pytest.fixture(scope="module")
def labels():
    return load_labels(LABELS_PATH)


# --------------------------------------------------------------------------- #
# Metric arithmetic (independent of the engine)
# --------------------------------------------------------------------------- #


def test_confusion_metrics_are_computed_correctly() -> None:
    result = Confusion(tp=8, fp=2, fn=4, tn=86)

    assert result.total == 100
    assert result.precision == 0.8
    assert result.recall == 0.6667
    assert result.f1 == 0.7273
    assert result.accuracy == 0.94


def test_undefined_metrics_are_none_not_zero() -> None:
    assert Confusion().precision is None and Confusion().recall is None
    assert Confusion().f1 is None
    no_hits = Confusion(tp=0, fp=3, fn=2, tn=5)
    assert no_hits.precision == 0.0 and no_hits.recall == 0.0
    assert no_hits.f1 is None
    assert Confusion(tp=0, fp=0, fn=4, tn=6).precision is None


def test_confusion_counts_pairs_against_truth() -> None:
    pairs = [("a", "b"), ("a", "c"), ("b", "c"), ("c", "d")]
    truth = frozenset({("a", "b"), ("c", "d")})
    predicted = frozenset({("a", "b"), ("a", "c")})

    assert confusion(pairs, truth, predicted) == Confusion(tp=1, fp=1, fn=1, tn=1)


def test_operating_points_never_predict_insufficient_evidence() -> None:
    for classes in OPERATING_POINTS.values():
        assert Classification.INSUFFICIENT_EVIDENCE not in classes
    assert OPERATING_POINTS["exact_only"] < OPERATING_POINTS["exact_and_probable"]
    assert OPERATING_POINTS["exact_and_probable"] < OPERATING_POINTS["review_inclusive"]


# --------------------------------------------------------------------------- #
# Ground truth is hand-authored and internally consistent
# --------------------------------------------------------------------------- #


def test_labelled_dataset_has_the_authored_shape(labels) -> None:
    assert len(labels.record_ids) == 80
    assert len(set(labels.entity_by_id.values())) == 56
    assert len(labels.true_duplicate_pairs()) == 25
    assert len(labels.all_pairs()) == 80 * 79 // 2


def test_ground_truth_anchor_pairs(labels) -> None:
    duplicates = [("L001", "L002"), ("L003", "L005"), ("L006", "L007"),
                  ("L022", "L023"), ("L030", "L031"), ("L051", "L052"),
                  ("L053", "L054"), ("L063", "L064")]
    non_duplicates = [("L032", "L033"), ("L032", "L035"), ("L043", "L044"),
                      ("L045", "L046"), ("L049", "L050"), ("L065", "L066"),
                      ("L001", "L003")]
    assert all(labels.is_true_duplicate(p) for p in duplicates)
    assert not any(labels.is_true_duplicate(p) for p in non_duplicates)


def test_every_scenario_is_covered_with_enough_pairs(labels, report) -> None:
    by_category = report["by_category"]
    required_true_duplicates = {
        "exact_duplicates": 4,
        "formatting_differences": 6,
        "fuzzy_name_variants": 7,
        "conflicting_identity": 4,
        "incomplete_records": 4,
    }
    for category, minimum in required_true_duplicates.items():
        assert by_category[category]["true_duplicate_pairs"] >= minimum
    for category in ("common_name_collisions", "unrelated_records", "cross_cluster"):
        assert by_category[category]["true_duplicate_pairs"] == 0
    collisions = [r for r, c in labels.cluster_by_id.items()
                  if labels.category_by_cluster[c] == "common_name_collisions"]
    assert len(collisions) >= 15


def test_entities_never_span_scenario_clusters(labels) -> None:
    clusters_by_entity: dict[str, set[str]] = {}
    for record_id, entity in labels.entity_by_id.items():
        clusters_by_entity.setdefault(entity, set()).add(labels.cluster_by_id[record_id])
    assert all(len(clusters) == 1 for clusters in clusters_by_entity.values())


def test_labels_contain_no_engine_output() -> None:
    raw = json.loads(LABELS_PATH.read_text(encoding="utf-8"))
    assert set(raw) == {"schema_version", "purpose", "synthetic", "categories",
                        "entity_notes", "clusters"}
    record_keys = {key for cluster in raw["clusters"] for item in cluster["records"]
                   for key in item}
    assert record_keys == {"id", "entity"}
    engine_values = {c.value for c in Classification}
    strings = [item["id"] for cluster in raw["clusters"] for item in cluster["records"]]
    strings += [item["entity"] for cluster in raw["clusters"]
                for item in cluster["records"]]
    assert not engine_values & set(strings)
    assert {c["category"] for c in raw["clusters"]} <= set(raw["categories"])


def test_dataset_and_labels_must_agree(tmp_path, labels) -> None:
    broken = json.loads(LABELS_PATH.read_text(encoding="utf-8"))
    broken["clusters"][0]["records"].pop()
    path = tmp_path / "labels.json"
    path.write_text(json.dumps(broken), encoding="utf-8")
    config = evaluation_config(CONFIG_PATH)

    with pytest.raises(EvaluationError, match="disagree"):
        load_evaluation_dataset(CSV_PATH, load_labels(path), config)


def test_duplicate_labels_are_rejected(tmp_path) -> None:
    broken = json.loads(LABELS_PATH.read_text(encoding="utf-8"))
    broken["clusters"][0]["records"].append({"id": "L001", "entity": "E99"})
    path = tmp_path / "labels.json"
    path.write_text(json.dumps(broken), encoding="utf-8")

    with pytest.raises(EvaluationError, match="twice"):
        load_labels(path)


# --------------------------------------------------------------------------- #
# The evaluation uses the real, untuned configuration and thresholds
# --------------------------------------------------------------------------- #


def test_evaluation_uses_the_project_configuration_unchanged() -> None:
    project = load_config(CONFIG_PATH)
    evaluated = evaluation_config(CONFIG_PATH)

    assert evaluated.record_id_field == "Lead_ID"
    for field in fields(project):
        if field.name in {"record_id_field", "dataset_label"}:
            continue
        assert getattr(evaluated, field.name) == getattr(project, field.name), field.name
    assert evaluated.fuzzy_matching.enabled and evaluated.fuzzy_matching.threshold == 0.9
    assert not evaluation_config(CONFIG_PATH, fuzzy=False).fuzzy_matching.enabled


def test_default_classification_thresholds_are_unchanged() -> None:
    t = DEFAULT_CLASSIFICATION_THRESHOLDS
    assert (t.exact_score, t.exact_coverage, t.exact_min_identity_roles) == (90.0, 80.0, 2)
    assert (t.probable_score, t.probable_coverage, t.minimum_coverage) == (70.0, 60.0, 30.0)


# --------------------------------------------------------------------------- #
# Report invariants and baseline characterisation
# --------------------------------------------------------------------------- #


def test_report_is_internally_consistent(report) -> None:
    truth = report["dataset"]["true_duplicate_pairs"]
    total = report["dataset"]["total_pairs"]
    for name, metrics in report["metrics"].items():
        assert metrics["true_positives"] + metrics["false_negatives"] == truth, name
        assert sum(metrics[k] for k in (
            "true_positives", "false_positives", "false_negatives", "true_negatives"
        )) == total, name
    assert sum(row["pairs"] for row in report["by_classification"].values()) == total
    assert sum(row["true_duplicates"] for row in report["by_classification"].values()) == truth
    cg = report["candidate_generation"]
    assert cg["true_duplicates_found"] + cg["true_duplicates_missed"] == truth
    primary = report["metrics"][report["primary_operating_point"]]
    assert len(report["missed_duplicates"]) == primary["false_negatives"]
    assert len(report["false_positives"]) == primary["false_positives"]
    assert all(row["true_duplicate"] for row in report["missed_duplicates"])
    assert not any(row["true_duplicate"] for row in report["false_positives"])
    assert not any(row["true_duplicate"]
                   for row in report["possible_duplicate_false_positives"])


def test_candidate_generation_recall_bounds_every_operating_point(report) -> None:
    recall_ceiling = report["candidate_generation"]["candidate_generation_recall"]
    for metrics in report["metrics"].values():
        assert metrics["recall"] <= recall_ceiling


def test_evaluation_is_deterministic() -> None:
    first = run_evaluation(CSV_PATH, LABELS_PATH, CONFIG_PATH)
    second = run_evaluation(CSV_PATH, LABELS_PATH, CONFIG_PATH)

    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)


def _baseline_view(report: dict) -> dict:
    pairs = lambda rows: [[r["left"], r["right"], r["classification"]] for r in rows]
    keep = ("true_positives", "false_positives", "false_negatives", "precision",
            "recall", "f1")
    fuzzy = report["fuzzy_contribution"]
    return {
        "schema_version": 1,
        "purpose": None,
        "dataset": report["dataset"],
        "thresholds": report["thresholds"],
        "candidate_generation": report["candidate_generation"],
        "metrics": {n: {k: m[k] for k in (*keep[:3], "true_negatives", *keep[3:])}
                    for n, m in report["metrics"].items()},
        "by_classification": {
            n: {k: v[k] for k in ("pairs", "true_duplicates", "non_duplicates")}
            for n, v in report["by_classification"].items()},
        "missed_duplicates_at_exact_and_probable": pairs(report["missed_duplicates"]),
        "false_positives_at_exact_and_probable": pairs(report["false_positives"]),
        "possible_duplicate_false_positives":
            pairs(report["possible_duplicate_false_positives"]),
        "fuzzy": {
            "candidate_pairs_with_fuzzy": fuzzy["candidate_pairs_with_fuzzy"],
            "candidate_pairs_without_fuzzy": fuzzy["candidate_pairs_without_fuzzy"],
            "candidates_added_by_fuzzy": pairs(fuzzy["candidates_added_by_fuzzy"]),
            "classification_changed_by_fuzzy": [
                [r["left"], r["right"], r["classification_without_fuzzy"],
                 r["classification"]]
                for r in fuzzy["classification_changed_by_fuzzy"]],
            "pairs_with_fuzzy_identity_evidence":
                fuzzy["pairs_with_fuzzy_identity_evidence"],
            "fuzzy_evidence_non_duplicates": fuzzy["fuzzy_evidence_non_duplicates"],
            "metrics_without_fuzzy": {
                n: {k: m[k] for k in keep}
                for n, m in fuzzy["metrics_without_fuzzy"].items()},
        },
        "grouping": {k: report["grouping"][k] for k in (
            "group_count", "pure_group_count", "impure_groups",
            "entities_fully_grouped", "entities_not_grouped_at_all",
            "entities_partially_grouped")},
    }


def test_current_engine_behaviour_matches_the_recorded_baseline(report) -> None:
    baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    baseline["purpose"] = None

    assert _baseline_view(report) == baseline


def test_documented_limitations_are_what_the_evaluation_observed(report) -> None:
    missed = {(r["left"], r["right"]): r["classification"]
              for r in report["missed_duplicates"]}
    # Never proposed as candidates: no shared email/phone and no fuzzy name match.
    assert missed[("L022", "L023")] == NOT_CANDIDATE   # Katherine/Catherine (< 0.9)
    assert missed[("L030", "L031")] == NOT_CANDIDATE   # Elizabeth/Liz nickname
    # Common-name collisions are surfaced only as review-level POSSIBLE results.
    assert {r["classification"] for r in report["possible_duplicate_false_positives"]} \
        == {"POSSIBLE_DUPLICATE"}
    # INSUFFICIENT_EVIDENCE is unreachable here: every candidate has a personal
    # identity role whose configured weight already meets the coverage minimum.
    assert report["by_classification"]["INSUFFICIENT_EVIDENCE"]["pairs"] == 0


def test_fuzzy_matching_adds_evidence_without_adding_false_positives(report) -> None:
    fuzzy = report["fuzzy_contribution"]

    assert fuzzy["added_true_duplicates"] == 3 and fuzzy["added_non_duplicates"] == 0
    assert fuzzy["fuzzy_evidence_non_duplicates"] == 0
    assert fuzzy["metrics_with_fuzzy"]["exact_and_probable"]["recall"] \
        > fuzzy["metrics_without_fuzzy"]["exact_and_probable"]["recall"]
    assert fuzzy["metrics_with_fuzzy"]["review_inclusive"]["false_positives"] \
        == fuzzy["metrics_without_fuzzy"]["review_inclusive"]["false_positives"]


def test_disabling_fuzzy_only_removes_candidates() -> None:
    labels = load_labels(LABELS_PATH)
    config_on = evaluation_config(CONFIG_PATH)
    dataset = load_evaluation_dataset(CSV_PATH, labels, config_on)

    on = run_engine(dataset, config_on)
    off = run_engine(dataset, evaluation_config(CONFIG_PATH, fuzzy=False))

    pair = lambda c: (c.left_record_id, c.right_record_id)
    assert {pair(c) for c in off.candidates} < {pair(c) for c in on.candidates}


def test_groups_are_pure_and_never_merge_different_entities(report) -> None:
    grouping = report["grouping"]

    assert grouping["impure_groups"] == []
    assert grouping["group_count"] == grouping["pure_group_count"]
    assert grouping["entities_partially_grouped"] == []


def test_predicted_pairs_filters_by_classification(labels) -> None:
    config = evaluation_config(CONFIG_PATH)
    dataset = load_evaluation_dataset(CSV_PATH, labels, config)
    run = run_engine(dataset, config)

    exact = predicted_pairs(run.results, OPERATING_POINTS["exact_only"])
    both = predicted_pairs(run.results, OPERATING_POINTS["exact_and_probable"])

    assert exact < both and len(exact) == 11 and len(both) == 14


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #


def test_write_report_creates_files_and_refuses_to_overwrite(tmp_path, report) -> None:
    json_path, csv_path = write_report(report, tmp_path / "out")

    written = json.loads(json_path.read_text(encoding="utf-8"))
    assert written["metrics"] == report["metrics"]
    with csv_path.open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    findings = {row["finding"] for row in rows}
    assert findings <= {"missed_duplicate", "false_positive",
                        "possible_duplicate_false_positive"}
    assert len(rows) == (len(report["missed_duplicates"]) + len(report["false_positives"])
                         + len(report["possible_duplicate_false_positives"]))
    with pytest.raises(FileExistsError):
        write_report(report, tmp_path / "out")


def test_command_line_prints_a_summary(tmp_path, capsys) -> None:
    exit_code = main([
        "--data", str(CSV_PATH), "--labels", str(LABELS_PATH),
        "--config", str(CONFIG_PATH), "--output", str(tmp_path / "cli"),
    ])

    output = capsys.readouterr().out
    assert exit_code == 0
    assert "Candidate generation" in output and "EXACT_DUPLICATE" in output
    assert (tmp_path / "cli" / "accuracy_report.json").exists()


def test_format_summary_marks_the_primary_operating_point(report) -> None:
    summary = format_summary(report)

    assert "*exact_and_probable" in summary
