"""Offline accuracy evaluation of the duplicate-detection engine.

The evaluation consumes a hand-labelled synthetic dataset and the *existing*
candidate generation, scoring, classification and grouping functions. It never
changes thresholds, configuration defaults or engine behaviour, and it uses no
network access and no learned or AI-based matching.

Ground truth comes only from entity IDs in the labels file: two records are a
genuine duplicate if and only if they share an entity ID.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter
from dataclasses import dataclass
from itertools import combinations
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from .candidate_matching import CandidatePair, ComparisonStatus, generate_candidates
from .classification import (
    DEFAULT_CLASSIFICATION_THRESHOLDS,
    Classification,
    ClassificationResult,
    classify_candidate_pair,
)
from .config import DedupeConfig, config_from_dict
from .grouping import GroupingResult, group_classified_pairs
from .inputs import Dataset, load_csv
from .scoring import score_candidate_pair
from .resource_limits import EXIT_CODE_RESOURCE_LIMIT, ResourceLimitError
from .secure_output import csv_safe_row, ensure_private_directory, open_private_text

Pair = tuple[str, str]

EVALUATION_REPORT_VERSION = 1
NOT_CANDIDATE = "NOT_CANDIDATE"
CROSS_CLUSTER = "cross_cluster"
RECORD_ID_COLUMN = "Lead_ID"

# Which classifications count as "predicted duplicate" at each operating point.
# INSUFFICIENT_EVIDENCE and pairs that were never generated are never predicted.
OPERATING_POINTS: dict[str, frozenset[Classification]] = {
    "exact_only": frozenset({Classification.EXACT_DUPLICATE}),
    "exact_and_probable": frozenset(
        {Classification.EXACT_DUPLICATE, Classification.PROBABLE_DUPLICATE}
    ),
    "review_inclusive": frozenset(
        {
            Classification.EXACT_DUPLICATE,
            Classification.PROBABLE_DUPLICATE,
            Classification.POSSIBLE_DUPLICATE,
        }
    ),
}
PRIMARY_OPERATING_POINT = "exact_and_probable"


class EvaluationError(ValueError):
    """Raised when labels or datasets are inconsistent."""


def _pair(left: str, right: str) -> Pair:
    return (left, right) if left <= right else (right, left)


def _ratio(numerator: float, denominator: float) -> float | None:
    return None if denominator == 0 else round(numerator / denominator, 4)


# --------------------------------------------------------------------------- #
# Ground truth
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class LabelledData:
    entity_by_id: Mapping[str, str]
    cluster_by_id: Mapping[str, str]
    category_by_cluster: Mapping[str, str]

    @property
    def record_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self.entity_by_id))

    def category_of_pair(self, pair: Pair) -> str:
        left, right = pair
        cluster = self.cluster_by_id[left]
        if cluster != self.cluster_by_id[right]:
            return CROSS_CLUSTER
        return self.category_by_cluster[cluster]

    def is_true_duplicate(self, pair: Pair) -> bool:
        return self.entity_by_id[pair[0]] == self.entity_by_id[pair[1]]

    def all_pairs(self) -> tuple[Pair, ...]:
        return tuple(combinations(self.record_ids, 2))

    def true_duplicate_pairs(self) -> frozenset[Pair]:
        return frozenset(
            pair for pair in self.all_pairs() if self.is_true_duplicate(pair)
        )


def load_labels(path: str | Path) -> LabelledData:
    """Load ground-truth labels; no engine code is involved."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    entity_by_id: dict[str, str] = {}
    cluster_by_id: dict[str, str] = {}
    category_by_cluster: dict[str, str] = {}
    for cluster in raw["clusters"]:
        cluster_id, category = cluster["id"], cluster["category"]
        if cluster_id in category_by_cluster:
            raise EvaluationError(f"Duplicate cluster {cluster_id!r}")
        category_by_cluster[cluster_id] = category
        for item in cluster["records"]:
            record_id, entity = item["id"], item["entity"]
            if not entity:
                raise EvaluationError(f"Record {record_id!r} has no entity")
            if record_id in entity_by_id:
                raise EvaluationError(f"Record {record_id!r} labelled twice")
            entity_by_id[record_id] = entity
            cluster_by_id[record_id] = cluster_id
    return LabelledData(entity_by_id, cluster_by_id, category_by_cluster)


def evaluation_config(config_path: str | Path, *, fuzzy: bool = True) -> DedupeConfig:
    """Load the project configuration unchanged, except for the ID column.

    Field roles, weights, phone-region mapping and the fuzzy threshold are used
    exactly as configured. ``fuzzy=False`` omits the fuzzy section, which the
    engine treats as "fuzzy matching disabled".
    """
    raw = json.loads(Path(config_path).read_text(encoding="utf-8"))
    raw["dataset"] = {
        **raw["dataset"],
        "label": "accuracy_evaluation",
        "record_id_field": RECORD_ID_COLUMN,
    }
    if not fuzzy:
        raw.pop("fuzzy_matching", None)
    return config_from_dict(raw)


def load_evaluation_dataset(
    csv_path: str | Path, labels: LabelledData, config: DedupeConfig
) -> Dataset:
    dataset = load_csv(csv_path, config)
    csv_ids = {record.record_id for record in dataset.records}
    if csv_ids != set(labels.record_ids):
        raise EvaluationError(
            "Dataset and labels disagree: "
            f"unlabelled={sorted(csv_ids - set(labels.record_ids))}, "
            f"missing={sorted(set(labels.record_ids) - csv_ids)}"
        )
    return dataset


# --------------------------------------------------------------------------- #
# Running the existing engine
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class EngineRun:
    candidates: tuple[CandidatePair, ...]
    results: tuple[ClassificationResult, ...]
    grouping: GroupingResult

    def result_by_pair(self) -> dict[Pair, ClassificationResult]:
        return {
            _pair(r.left_record_id, r.right_record_id): r for r in self.results
        }


def run_engine(dataset: Dataset, config: DedupeConfig) -> EngineRun:
    """Run the unmodified pipeline stages with default thresholds."""
    candidates = generate_candidates(dataset, config)
    results = tuple(
        classify_candidate_pair(
            candidate,
            score_candidate_pair(candidate, config),
            DEFAULT_CLASSIFICATION_THRESHOLDS,
        )
        for candidate in candidates
    )
    grouping = group_classified_pairs(
        [record.record_id for record in dataset.records], results
    )
    return EngineRun(candidates, results, grouping)


# --------------------------------------------------------------------------- #
# Metrics
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Confusion:
    tp: int = 0
    fp: int = 0
    fn: int = 0
    tn: int = 0

    @property
    def total(self) -> int:
        return self.tp + self.fp + self.fn + self.tn

    @property
    def precision(self) -> float | None:
        return _ratio(self.tp, self.tp + self.fp)

    @property
    def recall(self) -> float | None:
        return _ratio(self.tp, self.tp + self.fn)

    @property
    def f1(self) -> float | None:
        precision, recall = self.precision, self.recall
        if precision is None or recall is None or precision + recall == 0:
            return None
        return round(2 * precision * recall / (precision + recall), 4)

    @property
    def accuracy(self) -> float | None:
        return _ratio(self.tp + self.tn, self.total)

    def as_dict(self) -> dict[str, Any]:
        return {
            "true_positives": self.tp,
            "false_positives": self.fp,
            "false_negatives": self.fn,
            "true_negatives": self.tn,
            "precision": self.precision,
            "recall": self.recall,
            "f1": self.f1,
            # Heavily imbalanced (most pairs are non-duplicates); informational only.
            "accuracy": self.accuracy,
        }


def confusion(
    pairs: Iterable[Pair], truth: frozenset[Pair], predicted: frozenset[Pair]
) -> Confusion:
    tp = fp = fn = tn = 0
    for pair in pairs:
        actual, guess = pair in truth, pair in predicted
        if actual and guess:
            tp += 1
        elif guess:
            fp += 1
        elif actual:
            fn += 1
        else:
            tn += 1
    return Confusion(tp, fp, fn, tn)


def predicted_pairs(
    results: Iterable[ClassificationResult], classes: frozenset[Classification]
) -> frozenset[Pair]:
    return frozenset(
        _pair(r.left_record_id, r.right_record_id)
        for r in results
        if r.classification in classes
    )


def _has_fuzzy_evidence(candidate: CandidatePair) -> bool:
    return any(
        c.status is ComparisonStatus.FUZZY_MATCH and c.personal_identifier
        for c in candidate.comparisons
    )


def _best_similarity(candidate: CandidatePair) -> float | None:
    values = [
        s.similarity for c in candidate.comparisons for s in c.similarity_evidence
    ]
    return max(values) if values else None


def _pair_row(
    pair: Pair,
    labels: LabelledData,
    result: ClassificationResult | None,
    candidate: CandidatePair | None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "left": pair[0],
        "right": pair[1],
        "true_duplicate": labels.is_true_duplicate(pair),
        "category": labels.category_of_pair(pair),
        "classification": result.classification.value if result else NOT_CANDIDATE,
    }
    if result is not None and candidate is not None:
        row.update(
            score=result.score,
            evidence_coverage=result.evidence_coverage,
            exact_identity_roles=list(result.exact_identity_roles),
            positive_identity_roles=list(result.positive_identity_roles),
            unresolved_personal_conflict_roles=sorted(
                {c.role_path for c in result.unresolved_personal_conflicts}
            ),
            fuzzy_evidence=_has_fuzzy_evidence(candidate),
            best_name_similarity=_best_similarity(candidate),
            human_review_required=result.human_review_required,
        )
    return row


def _group_summary(
    run: EngineRun, labels: LabelledData
) -> dict[str, Any]:
    groups = run.grouping.groups
    group_of: dict[str, int] = {
        record_id: index for index, g in enumerate(groups) for record_id in g.record_ids
    }
    impure = []
    for group in groups:
        entities = sorted({labels.entity_by_id[r] for r in group.record_ids})
        if len(entities) > 1:
            impure.append(
                {"records": list(group.record_ids), "entities": entities}
            )
    members: dict[str, list[str]] = {}
    for record_id, entity in labels.entity_by_id.items():
        members.setdefault(entity, []).append(record_id)
    multi = {e: sorted(r) for e, r in members.items() if len(r) > 1}
    fully = [e for e, r in multi.items() if len({group_of.get(x) for x in r}) == 1
             and group_of.get(r[0]) is not None]
    untouched = [e for e, r in multi.items() if all(x not in group_of for x in r)]
    return {
        "group_count": len(groups),
        "pure_group_count": len(groups) - len(impure),
        "impure_groups": impure,
        "multi_record_entities": len(multi),
        "entities_fully_grouped": sorted(fully),
        "entities_not_grouped_at_all": sorted(untouched),
        "entities_partially_grouped": sorted(
            set(multi) - set(fully) - set(untouched)
        ),
        "unassigned_record_count": len(run.grouping.unassigned_record_ids),
        "review_link_count": len(run.grouping.review_links),
    }


def _operating_point_report(
    labels: LabelledData, run: EngineRun
) -> dict[str, Any]:
    truth = labels.true_duplicate_pairs()
    pairs = labels.all_pairs()
    return {
        name: confusion(
            pairs, truth, predicted_pairs(run.results, classes)
        ).as_dict()
        for name, classes in OPERATING_POINTS.items()
    }


def evaluate(
    labels: LabelledData,
    run_with_fuzzy: EngineRun,
    run_without_fuzzy: EngineRun,
) -> dict[str, Any]:
    """Build the full, deterministic evaluation report."""
    truth = labels.true_duplicate_pairs()
    pairs = labels.all_pairs()
    results = run_with_fuzzy.result_by_pair()
    candidates = {
        _pair(c.left_record_id, c.right_record_id): c
        for c in run_with_fuzzy.candidates
    }
    candidate_pairs = frozenset(candidates)
    primary = OPERATING_POINTS[PRIMARY_OPERATING_POINT]
    primary_predicted = predicted_pairs(run_with_fuzzy.results, primary)

    # Candidate generation
    found = truth & candidate_pairs
    candidate_generation = {
        "total_pairs": len(pairs),
        "true_duplicate_pairs": len(truth),
        "candidate_pairs": len(candidate_pairs),
        "true_duplicates_found": len(found),
        "true_duplicates_missed": len(truth - candidate_pairs),
        "candidate_generation_recall": _ratio(len(found), len(truth)),
        "candidate_precision": _ratio(len(found), len(candidate_pairs)),
        "pair_reduction": _ratio(len(pairs) - len(candidate_pairs), len(pairs)),
    }

    # By classification (all candidates, plus never-generated pairs)
    by_classification: dict[str, Any] = {}
    for label in [c.value for c in Classification] + [NOT_CANDIDATE]:
        group = [
            p for p in pairs
            if (results[p].classification.value if p in results else NOT_CANDIDATE)
            == label
        ]
        dup = sum(1 for p in group if p in truth)
        by_classification[label] = {
            "pairs": len(group),
            "true_duplicates": dup,
            "non_duplicates": len(group) - dup,
            "share_of_all_true_duplicates": _ratio(dup, len(truth)),
            "fraction_that_are_true_duplicates": _ratio(dup, len(group)),
        }

    # By scenario category (primary operating point)
    by_category: dict[str, Any] = {}
    for category in sorted({labels.category_of_pair(p) for p in pairs}):
        scoped = [p for p in pairs if labels.category_of_pair(p) == category]
        scoped_truth = frozenset(p for p in scoped if p in truth)
        by_category[category] = {
            "pairs": len(scoped),
            "true_duplicate_pairs": len(scoped_truth),
            "candidate_generation_recall": _ratio(
                len(scoped_truth & candidate_pairs), len(scoped_truth)
            ),
            **confusion(scoped, truth, primary_predicted).as_dict(),
        }

    # Missed duplicates and false positives (primary operating point)
    missed = [
        _pair_row(p, labels, results.get(p), candidates.get(p))
        for p in sorted(truth - primary_predicted)
    ]
    false_positives = [
        _pair_row(p, labels, results[p], candidates[p])
        for p in sorted(primary_predicted - truth)
    ]
    review_false_positives = [
        _pair_row(p, labels, results[p], candidates[p])
        for p in sorted(
            predicted_pairs(run_with_fuzzy.results, OPERATING_POINTS["review_inclusive"])
            - primary_predicted
            - truth
        )
    ]

    # Fuzzy contribution
    results_off = run_without_fuzzy.result_by_pair()
    candidates_off = frozenset(results_off)
    added_by_fuzzy = sorted(candidate_pairs - candidates_off)
    changed = sorted(
        p for p in candidate_pairs & candidates_off
        if results[p].classification is not results_off[p].classification
    )
    fuzzy_evidence_pairs = sorted(p for p, c in candidates.items() if _has_fuzzy_evidence(c))
    fuzzy_truth = [p for p in fuzzy_evidence_pairs if p in truth]
    fuzzy = {
        "metrics_with_fuzzy": _operating_point_report(labels, run_with_fuzzy),
        "metrics_without_fuzzy": _operating_point_report(labels, run_without_fuzzy),
        "candidate_pairs_with_fuzzy": len(candidate_pairs),
        "candidate_pairs_without_fuzzy": len(candidates_off),
        "candidate_generation_recall_without_fuzzy": _ratio(
            len(truth & candidates_off), len(truth)
        ),
        "candidates_added_by_fuzzy": [
            _pair_row(p, labels, results[p], candidates[p]) for p in added_by_fuzzy
        ],
        "added_true_duplicates": sum(1 for p in added_by_fuzzy if p in truth),
        "added_non_duplicates": sum(1 for p in added_by_fuzzy if p not in truth),
        "classification_changed_by_fuzzy": [
            {
                **_pair_row(p, labels, results[p], candidates[p]),
                "classification_without_fuzzy": results_off[p].classification.value,
            }
            for p in changed
        ],
        "pairs_with_fuzzy_identity_evidence": len(fuzzy_evidence_pairs),
        "fuzzy_evidence_true_duplicates": len(fuzzy_truth),
        "fuzzy_evidence_non_duplicates": len(fuzzy_evidence_pairs) - len(fuzzy_truth),
    }

    return {
        "report_version": EVALUATION_REPORT_VERSION,
        "dataset": {
            "records": len(labels.record_ids),
            "entities": len(set(labels.entity_by_id.values())),
            "true_duplicate_pairs": len(truth),
            "total_pairs": len(pairs),
        },
        "thresholds": {
            name: getattr(DEFAULT_CLASSIFICATION_THRESHOLDS, name)
            for name in (
                "exact_score",
                "exact_coverage",
                "exact_min_identity_roles",
                "probable_score",
                "probable_coverage",
                "minimum_coverage",
            )
        },
        "primary_operating_point": PRIMARY_OPERATING_POINT,
        "operating_points": {
            name: sorted(c.value for c in classes)
            for name, classes in OPERATING_POINTS.items()
        },
        "candidate_generation": candidate_generation,
        "metrics": _operating_point_report(labels, run_with_fuzzy),
        "by_classification": by_classification,
        "by_category": by_category,
        "missed_duplicates": missed,
        "false_positives": false_positives,
        "possible_duplicate_false_positives": review_false_positives,
        "fuzzy_contribution": fuzzy,
        "grouping": _group_summary(run_with_fuzzy, labels),
    }


def run_evaluation(
    csv_path: str | Path, labels_path: str | Path, config_path: str | Path
) -> dict[str, Any]:
    labels = load_labels(labels_path)
    config = evaluation_config(config_path, fuzzy=True)
    dataset = load_evaluation_dataset(csv_path, labels, config)
    with_fuzzy = run_engine(dataset, config)
    without_fuzzy = run_engine(dataset, evaluation_config(config_path, fuzzy=False))
    return evaluate(labels, with_fuzzy, without_fuzzy)


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #


def format_summary(report: Mapping[str, Any]) -> str:
    def pct(value: float | None) -> str:
        return "n/a" if value is None else f"{value:.3f}"

    lines = []
    data = report["dataset"]
    lines.append(
        f"Records {data['records']} | entities {data['entities']} | "
        f"pairs {data['total_pairs']} | true duplicate pairs {data['true_duplicate_pairs']}"
    )
    cg = report["candidate_generation"]
    lines.append(
        f"Candidate generation: {cg['candidate_pairs']} candidates, found "
        f"{cg['true_duplicates_found']}/{cg['true_duplicate_pairs']} true duplicates "
        f"(recall {pct(cg['candidate_generation_recall'])}, "
        f"candidate precision {pct(cg['candidate_precision'])})"
    )
    lines.append("")
    lines.append(f"{'operating point':22} TP  FP  FN    TN  precision recall    F1")
    for name, m in report["metrics"].items():
        mark = "*" if name == report["primary_operating_point"] else " "
        lines.append(
            f"{mark}{name:21} {m['true_positives']:>2}  {m['false_positives']:>2}  "
            f"{m['false_negatives']:>2}  {m['true_negatives']:>4}  "
            f"{pct(m['precision']):>9} {pct(m['recall']):>6} {pct(m['f1']):>5}"
        )
    lines.append("")
    lines.append(f"{'classification':22} pairs  true-dup  non-dup")
    for label, row in report["by_classification"].items():
        lines.append(
            f"{label:22} {row['pairs']:>5}  {row['true_duplicates']:>8}  "
            f"{row['non_duplicates']:>7}"
        )
    return "\n".join(lines)


def write_report(report: Mapping[str, Any], output_directory: str | Path) -> tuple[Path, Path]:
    output = ensure_private_directory(output_directory)
    json_path = output / "accuracy_report.json"
    csv_path = output / "accuracy_pairs.csv"
    existing = [p for p in (json_path, csv_path) if p.exists()]
    if existing:
        raise FileExistsError(
            "Refusing to overwrite: " + ", ".join(str(p) for p in existing)
        )
    with open_private_text(json_path, exclusive=True) as json_file:
        json_file.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    rows = (
        [("missed_duplicate", r) for r in report["missed_duplicates"]]
        + [("false_positive", r) for r in report["false_positives"]]
        + [
            ("possible_duplicate_false_positive", r)
            for r in report["possible_duplicate_false_positives"]
        ]
    )
    columns = [
        "finding", "left", "right", "category", "true_duplicate",
        "classification", "score", "evidence_coverage",
        "exact_identity_roles", "positive_identity_roles",
        "unresolved_personal_conflict_roles", "fuzzy_evidence",
        "best_name_similarity",
    ]
    with open_private_text(csv_path, exclusive=True, newline="") as file:
        writer = csv.writer(file)
        writer.writerow(columns)
        for finding, row in rows:
            writer.writerow(
                csv_safe_row(
                    [finding]
                    + [
                        ";".join(row[c]) if isinstance(row.get(c), list) else row.get(c, "")
                        for c in columns[1:]
                    ]
                )
            )
    return json_path, csv_path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Evaluate duplicate detection against the labelled synthetic dataset."
    )
    parser.add_argument("--data", default="tests/fixtures/accuracy_eval_leads.csv")
    parser.add_argument("--labels", default="tests/fixtures/accuracy_eval_labels.json")
    parser.add_argument("--config", default="config.example.json")
    parser.add_argument("--output", help="Directory for accuracy_report.json and accuracy_pairs.csv")
    args = parser.parse_args(argv)

    try:
        report = run_evaluation(args.data, args.labels, args.config)
    except ResourceLimitError as error:
        print(f"Evaluation aborted (no report written): {error}", file=sys.stderr)
        return EXIT_CODE_RESOURCE_LIMIT
    print(format_summary(report))
    if args.output:
        json_path, csv_path = write_report(report, args.output)
        print(f"\nWrote {json_path} and {csv_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
