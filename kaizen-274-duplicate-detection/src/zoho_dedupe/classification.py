"""Explainable classification for scored candidate pairs."""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import StrEnum

from .candidate_matching import (
    CandidatePair,
    ComparisonStatus,
    ComparedValue,
    FieldComparison,
)
from .scoring import CandidateScore, ValueConflict


class Classification(StrEnum):
    EXACT_DUPLICATE = "EXACT_DUPLICATE"
    PROBABLE_DUPLICATE = "PROBABLE_DUPLICATE"
    POSSIBLE_DUPLICATE = "POSSIBLE_DUPLICATE"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"


@dataclass(frozen=True)
class ClassificationThresholds:
    exact_score: float = 90.0
    exact_coverage: float = 80.0
    exact_min_identity_roles: int = 2
    probable_score: float = 70.0
    probable_coverage: float = 60.0
    minimum_coverage: float = 30.0

    def __post_init__(self) -> None:
        for name in (
            "exact_score",
            "exact_coverage",
            "probable_score",
            "probable_coverage",
            "minimum_coverage",
        ):
            value = getattr(self, name)
            if not math.isfinite(value) or not 0 <= value <= 100:
                raise ValueError(f"{name} must be between 0 and 100")
        if (
            isinstance(self.exact_min_identity_roles, bool)
            or not isinstance(self.exact_min_identity_roles, int)
            or self.exact_min_identity_roles < 1
        ):
            raise ValueError("exact_min_identity_roles must be a positive integer")


DEFAULT_CLASSIFICATION_THRESHOLDS = ClassificationThresholds()


@dataclass(frozen=True)
class ClassificationResult:
    left_record_id: str
    right_record_id: str
    classification: Classification
    score: float | None
    evidence_coverage: float
    score_details: CandidateScore
    comparison_evidence: tuple[FieldComparison, ...]
    identity_evidence: tuple[FieldComparison, ...]
    conflicts: tuple[ValueConflict, ...]
    unresolved_personal_conflicts: tuple[ValueConflict, ...]
    exact_identity_roles: tuple[str, ...]
    positive_identity_roles: tuple[str, ...]
    human_review_required: bool
    reasons: tuple[str, ...]


class ClassificationError(ValueError):
    """Raised when classification inputs refer to different candidate pairs."""


def _role_root(role_path: str) -> str:
    return role_path.partition(".")[0]


def _identity_roles(
    comparisons: tuple[FieldComparison, ...],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    positive: set[str] = set()
    exact: set[str] = set()
    for comparison in comparisons:
        if not comparison.personal_identifier:
            continue
        if comparison.status not in {
            ComparisonStatus.MATCH,
            ComparisonStatus.FUZZY_MATCH,
        }:
            continue
        role = _role_root(comparison.role_path)
        positive.add(role)
        if comparison.status is ComparisonStatus.MATCH:
            exact.add(role)
    return tuple(sorted(exact)), tuple(sorted(positive))


def _compatible_full_name(
    comparisons: tuple[FieldComparison, ...],
) -> FieldComparison | None:
    return next(
        (
            comparison
            for comparison in comparisons
            if comparison.role_path == "name.full"
            and comparison.status
            in {ComparisonStatus.MATCH, ComparisonStatus.FUZZY_MATCH}
        ),
        None,
    )


def _deduplicate_conflicts(
    conflicts: tuple[ValueConflict, ...],
) -> tuple[ValueConflict, ...]:
    unique: dict[
        tuple[str, tuple[ComparedValue, ...], tuple[ComparedValue, ...], str],
        ValueConflict,
    ] = {}
    for conflict in conflicts:
        key = (
            conflict.role_path,
            conflict.left_values,
            conflict.right_values,
            conflict.reason,
        )
        unique[key] = conflict
    return tuple(unique.values())


def _unresolved_personal_conflicts(
    score: CandidateScore,
    comparisons: tuple[FieldComparison, ...],
) -> tuple[ValueConflict, ...]:
    compatible_name = _compatible_full_name(comparisons)
    unresolved: list[ValueConflict] = []

    for role in score.roles:
        root = _role_root(role.role)
        if root == "phone":
            continue
        has_personal_evidence = root == "name" or any(
            comparison.personal_identifier for comparison in role.evidence
        )
        if not has_personal_evidence:
            continue

        if root == "name" and compatible_name is not None:
            continue
        unresolved.extend(role.conflicts)

    name = next(
        (
            comparison
            for comparison in comparisons
            if comparison.role_path == "name.full"
            and comparison.status is ComparisonStatus.DIFFERENT
        ),
        None,
    )
    if name is not None:
        unresolved.append(
            ValueConflict(
                role_path="name.full",
                left_values=name.left_values,
                right_values=name.right_values,
                reason="different_comparable_values",
            )
        )
    return _deduplicate_conflicts(tuple(unresolved))


def _all_conflicts(score: CandidateScore) -> tuple[ValueConflict, ...]:
    return tuple(conflict for role in score.roles for conflict in role.conflicts)


def classify_candidate_pair(
    candidate: CandidatePair,
    score: CandidateScore,
    thresholds: ClassificationThresholds = DEFAULT_CLASSIFICATION_THRESHOLDS,
) -> ClassificationResult:
    """Classify a candidate pair without forming groups or selecting records."""
    candidate_ids = (candidate.left_record_id, candidate.right_record_id)
    score_ids = (score.left_record_id, score.right_record_id)
    if candidate_ids != score_ids:
        raise ClassificationError(
            f"Candidate IDs {candidate_ids!r} do not match score IDs {score_ids!r}"
        )

    exact_roles, positive_roles = _identity_roles(candidate.comparisons)
    conflicts = _all_conflicts(score)
    unresolved_conflicts = _unresolved_personal_conflicts(
        score,
        candidate.comparisons,
    )
    coverage = score.evidence_coverage
    reasons: list[str] = []

    if not positive_roles:
        classification = Classification.INSUFFICIENT_EVIDENCE
        reasons.append(
            "No exact or qualifying fuzzy personal identity matches are present; "
            "company, website, and address evidence cannot establish identity."
        )
    elif score.score is None:
        classification = Classification.INSUFFICIENT_EVIDENCE
        reasons.append("No comparable weighted evidence is available for scoring.")
    elif coverage < thresholds.minimum_coverage:
        classification = Classification.INSUFFICIENT_EVIDENCE
        reasons.append(
            f"Evidence coverage {coverage:.2f}% is below the minimum "
            f"{thresholds.minimum_coverage:.2f}% for a useful comparison."
        )
    else:
        exact_qualifies = (
            score.score >= thresholds.exact_score
            and coverage >= thresholds.exact_coverage
            and len(exact_roles) >= thresholds.exact_min_identity_roles
            and not unresolved_conflicts
        )
        probable_qualifies = (
            score.score >= thresholds.probable_score
            and coverage >= thresholds.probable_coverage
            and bool(exact_roles)
            and len(positive_roles) >= 2
            and not unresolved_conflicts
        )

        if exact_qualifies:
            classification = Classification.EXACT_DUPLICATE
            reasons.append(
                "The score and coverage meet the exact thresholds, and "
                f"{len(exact_roles)} independent identity roles match exactly "
                f"({', '.join(exact_roles)})."
            )
            reasons.append("No unresolved material personal identity conflict exists.")
        elif probable_qualifies:
            classification = Classification.PROBABLE_DUPLICATE
            reasons.append(
                "The score and coverage meet the probable thresholds, with an "
                "exact personal identity match and an additional compatible "
                f"identity role ({', '.join(positive_roles)})."
            )
        else:
            classification = Classification.POSSIBLE_DUPLICATE
            reasons.append(
                "Positive personal identity evidence exists, but the exact or "
                "probable requirements are not all met."
            )
            if score.score < thresholds.probable_score:
                reasons.append(
                    f"Score {score.score:.2f} is below the probable threshold "
                    f"{thresholds.probable_score:.2f}."
                )
            if coverage < thresholds.probable_coverage:
                reasons.append(
                    f"Evidence coverage {coverage:.2f}% is below the probable "
                    f"threshold {thresholds.probable_coverage:.2f}%."
                )
            if not exact_roles:
                reasons.append("No personal identity role matches exactly.")
            elif len(positive_roles) < 2:
                reasons.append(
                    "Only one independent personal identity role has positive "
                    "evidence; a second compatible role is required for probable."
                )

    if unresolved_conflicts:
        conflict_roles = sorted(
            {conflict.role_path for conflict in unresolved_conflicts}
        )
        reasons.append(
            "Unresolved personal identity differences require human review: "
            f"{', '.join(conflict_roles)}."
        )
    if conflicts:
        personal_conflicts = tuple(
            conflict
            for conflict in conflicts
            if _role_root(conflict.role_path) in positive_roles
            or _role_root(conflict.role_path) == "phone"
        )
        if personal_conflicts and not unresolved_conflicts:
            phone_only = all(
                _role_root(conflict.role_path) == "phone"
                for conflict in personal_conflicts
            )
            if phone_only:
                reasons.append(
                    "Different phone values are retained for review; a phone "
                    "difference alone is not a definitive contradiction."
                )
            elif _compatible_full_name(candidate.comparisons) is not None:
                reasons.append(
                    "Name component differences are retained, but are "
                    "consistent with the complete-name match."
                )

    human_review_required = (
        classification is not Classification.EXACT_DUPLICATE
        or bool(unresolved_conflicts)
        or any(
            _role_root(conflict.role_path) == "phone"
            for conflict in conflicts
        )
    )
    if human_review_required:
        reasons.append("Human review is required before treating this result as confirmed.")
    return ClassificationResult(
        left_record_id=candidate.left_record_id,
        right_record_id=candidate.right_record_id,
        classification=classification,
        score=score.score,
        evidence_coverage=coverage,
        score_details=score,
        comparison_evidence=candidate.comparisons,
        identity_evidence=candidate.personal_identity_evidence,
        conflicts=conflicts,
        unresolved_personal_conflicts=unresolved_conflicts,
        exact_identity_roles=exact_roles,
        positive_identity_roles=positive_roles,
        human_review_required=human_review_required,
        reasons=tuple(reasons),
    )
