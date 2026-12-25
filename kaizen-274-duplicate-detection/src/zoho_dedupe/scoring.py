"""Role-weighted scoring for candidate-pair comparison evidence."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from .candidate_matching import (
    CandidatePair,
    ComparisonStatus,
    ComparedValue,
    FieldComparison,
)
from .config import DedupeConfig, FieldSelection


class ScoringError(ValueError):
    """Raised when candidate evidence cannot be scored consistently."""


@dataclass(frozen=True)
class ValueConflict:
    role_path: str
    left_values: tuple[ComparedValue, ...]
    right_values: tuple[ComparedValue, ...]
    reason: str


@dataclass(frozen=True)
class RoleScore:
    role: str
    configured_weight: float
    available_weight: float
    agreement: float | None
    weighted_points: float
    evidence: tuple[FieldComparison, ...]
    conflicts: tuple[ValueConflict, ...]


@dataclass(frozen=True)
class CandidateScore:
    left_record_id: str
    right_record_id: str
    score: float | None
    evidence_coverage: float
    comparable_weight: float
    configured_weight: float
    roles: tuple[RoleScore, ...]


def _leaf_paths(selection: FieldSelection, path: str) -> tuple[str, ...]:
    if isinstance(selection, tuple):
        return (path,)
    return tuple(
        leaf
        for component, child in selection.items()
        for leaf in _leaf_paths(child, f"{path}.{component}")
    )


def _normalized_values(
    values: tuple[ComparedValue, ...],
) -> set[str]:
    return {
        value.normalized
        for value in values
        if value.normalized is not None
    }


def _comparison_agreement(
    comparison: FieldComparison,
) -> float | None:
    if comparison.status in {
        ComparisonStatus.MISSING,
        ComparisonStatus.NON_COMPARABLE,
    }:
        return None

    if comparison.status is ComparisonStatus.FUZZY_MATCH:
        if not comparison.similarity_evidence:
            return None
        return max(item.similarity for item in comparison.similarity_evidence)

    if comparison.role_path == "name.full":
        if comparison.status is ComparisonStatus.MATCH:
            return 1.0
        if comparison.status is ComparisonStatus.DIFFERENT:
            return 0.0

    left_values = _normalized_values(comparison.left_values)
    right_values = _normalized_values(comparison.right_values)
    if not left_values or not right_values:
        return None
    if comparison.status is ComparisonStatus.DIFFERENT:
        return 0.0

    common_values = left_values & right_values
    if not common_values:
        return 0.0
    left_coverage = len(common_values) / len(left_values)
    right_coverage = len(common_values) / len(right_values)
    return (left_coverage + right_coverage) / 2


def _conflict_for(comparison: FieldComparison) -> ValueConflict | None:
    if comparison.status in {
        ComparisonStatus.MISSING,
        ComparisonStatus.NON_COMPARABLE,
        ComparisonStatus.FUZZY_MATCH,
    }:
        return None

    if comparison.role_path == "name.full":
        return None

    shared = set(comparison.normalized_matches)
    left_unmatched = tuple(
        value
        for value in comparison.left_values
        if value.normalized is not None and value.normalized not in shared
    )
    right_unmatched = tuple(
        value
        for value in comparison.right_values
        if value.normalized is not None and value.normalized not in shared
    )
    if not left_unmatched and not right_unmatched:
        return None

    reason = (
        "different_comparable_values"
        if comparison.status is ComparisonStatus.DIFFERENT
        else "unmatched_values_within_role"
    )
    return ValueConflict(
        role_path=comparison.role_path,
        left_values=left_unmatched,
        right_values=right_unmatched,
        reason=reason,
    )


def _evidence_by_role(
    comparisons: tuple[FieldComparison, ...],
) -> dict[str, FieldComparison]:
    evidence: dict[str, FieldComparison] = {}
    for comparison in comparisons:
        if comparison.role_path in evidence:
            raise ScoringError(
                f"Duplicate comparison evidence for role path "
                f"{comparison.role_path!r}"
            )
        evidence[comparison.role_path] = comparison
    return evidence


def _role_comparisons(
    role: str,
    selection: FieldSelection,
    evidence: Mapping[str, FieldComparison],
) -> tuple[tuple[str, ...], tuple[FieldComparison, ...]]:
    all_paths = _leaf_paths(selection, role)
    role_evidence = tuple(
        comparison
        for role_path, comparison in evidence.items()
        if role_path == role or role_path.startswith(f"{role}.")
    )

    if role == "name" and "name.full" in evidence:
        complete_name = evidence["name.full"]
        if _comparison_agreement(complete_name) is not None:
            return all_paths, role_evidence
        return all_paths, tuple(
            evidence[path] for path in all_paths if path in evidence
        )

    return all_paths, tuple(
        evidence[path] for path in all_paths if path in evidence
    )


def _score_role(
    role: str,
    selection: FieldSelection,
    configured_weight: float,
    evidence: Mapping[str, FieldComparison],
) -> RoleScore:
    configured_paths, role_evidence = _role_comparisons(
        role,
        selection,
        evidence,
    )
    if not configured_paths:
        return RoleScore(
            role=role,
            configured_weight=configured_weight,
            available_weight=0.0,
            agreement=None,
            weighted_points=0.0,
            evidence=role_evidence,
            conflicts=tuple(
                conflict
                for comparison in role_evidence
                if (conflict := _conflict_for(comparison)) is not None
            ),
        )

    is_complete_name_used = (
        role == "name"
        and any(
            item.role_path == "name.full"
            and _comparison_agreement(item) is not None
            for item in role_evidence
        )
    )
    if is_complete_name_used:
        comparisons_to_score = tuple(
            item for item in role_evidence if item.role_path == "name.full"
        )
        weight_per_path = configured_weight
    else:
        comparisons_to_score = tuple(
            item for item in role_evidence if item.role_path in configured_paths
        )
        weight_per_path = configured_weight / len(configured_paths)

    available_weight = 0.0
    weighted_points = 0.0
    for comparison in comparisons_to_score:
        agreement = _comparison_agreement(comparison)
        if agreement is None:
            continue
        available_weight += weight_per_path
        weighted_points += weight_per_path * agreement

    aggregate_agreement = (
        weighted_points / available_weight if available_weight else None
    )
    return RoleScore(
        role=role,
        configured_weight=configured_weight,
        available_weight=available_weight,
        agreement=(
            round(aggregate_agreement, 4)
            if aggregate_agreement is not None
            else None
        ),
        weighted_points=round(weighted_points, 4),
        evidence=role_evidence,
        conflicts=tuple(
            conflict
            for comparison in role_evidence
            if (conflict := _conflict_for(comparison)) is not None
        ),
    )


def score_candidate_pair(
    candidate: CandidatePair,
    config: DedupeConfig,
) -> CandidateScore:
    """Score one candidate pair without classifying or grouping it.

    Direct multi-value roles use symmetric overlap: the fraction of unique
    normalized values shared from each side is averaged. Nested roles divide
    their configured weight equally across leaf paths. Complete names use the
    derived ``name.full`` comparison once; incomplete names fall back to the
    configured name components.
    """
    evidence = _evidence_by_role(candidate.comparisons)
    role_scores = tuple(
        _score_role(
            role,
            selection,
            config.role_weights[role],
            evidence,
        )
        for role, selection in config.field_roles.items()
    )

    configured_weight = sum(config.role_weights.values())
    comparable_weight = sum(item.available_weight for item in role_scores)
    weighted_points = sum(item.weighted_points for item in role_scores)
    score = (
        round(100 * weighted_points / comparable_weight, 2)
        if comparable_weight
        else None
    )
    coverage = (
        round(100 * comparable_weight / configured_weight, 2)
        if configured_weight
        else 0.0
    )
    return CandidateScore(
        left_record_id=candidate.left_record_id,
        right_record_id=candidate.right_record_id,
        score=score,
        evidence_coverage=coverage,
        comparable_weight=round(comparable_weight, 4),
        configured_weight=round(configured_weight, 4),
        roles=role_scores,
    )
