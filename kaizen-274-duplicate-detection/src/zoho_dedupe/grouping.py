"""Conservative duplicate-group proposals from classified candidate pairs."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from .classification import Classification, ClassificationResult


class GroupingError(ValueError):
    """Raised when grouping receives invalid record or pair identities."""


@dataclass(frozen=True)
class DuplicateGroup:
    record_ids: tuple[str, ...]
    pair_results: tuple[ClassificationResult, ...]
    human_review_required: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class ReviewLink:
    left_record_id: str
    right_record_id: str
    pair_results: tuple[ClassificationResult, ...]
    reasons: tuple[str, ...]
    human_review_required: bool
    unverified: bool = False
    unverified_cross_pairs: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class GroupingResult:
    groups: tuple[DuplicateGroup, ...]
    review_links: tuple[ReviewLink, ...]
    unassigned_record_ids: tuple[str, ...]


_GROUPABLE_CLASSIFICATIONS = {
    Classification.EXACT_DUPLICATE,
    Classification.PROBABLE_DUPLICATE,
}


def _pair_key(left: str, right: str) -> tuple[str, str]:
    return tuple(sorted((left, right)))


def _unique_results(
    results: Iterable[ClassificationResult],
) -> tuple[ClassificationResult, ...]:
    unique: list[ClassificationResult] = []
    for result in results:
        if result not in unique:
            unique.append(result)
    return tuple(
        sorted(
            unique,
            key=repr,
        )
    )


def _eligible_for_grouping(result: ClassificationResult) -> bool:
    return (
        result.classification in _GROUPABLE_CLASSIFICATIONS
        and bool(result.identity_evidence)
        and not result.unresolved_personal_conflicts
    )


def _priority(result: ClassificationResult) -> int:
    return (
        2
        if result.classification is Classification.EXACT_DUPLICATE
        else 1
    )


def _review_reasons(
    results: tuple[ClassificationResult, ...],
    duplicate_disagreement: bool,
    blocked_by_competition: bool,
    contested_group: bool,
    unverified_cross_pairs: tuple[tuple[str, str], ...],
) -> tuple[str, ...]:
    reasons: list[str] = []
    if duplicate_disagreement:
        reasons.append(
            "Duplicate pair results disagree; the relationship requires review."
        )
    if any(result.unresolved_personal_conflicts for result in results):
        reasons.append(
            "Unresolved personal identity conflicts block group membership."
        )
    if any(
        result.classification is Classification.POSSIBLE_DUPLICATE
        for result in results
    ):
        reasons.append("Possible matches remain review links and do not form groups.")
    if any(
        result.classification is Classification.INSUFFICIENT_EVIDENCE
        for result in results
    ):
        reasons.append("Insufficient-evidence pairs do not form groups.")
    if any(
        result.classification in _GROUPABLE_CLASSIFICATIONS
        and not result.identity_evidence
        for result in results
    ):
        reasons.append(
            "The pair has no direct personal identity evidence for group membership."
        )
    if unverified_cross_pairs:
        missing_pairs = ", ".join(
            f"{left}-{right}" for left, right in unverified_cross_pairs
        )
        reasons.append(
            f"Direct pair results are missing for cross-pairs: {missing_pairs}."
        )
    elif blocked_by_competition:
        reasons.append(
            "Direct support is missing or unverified for one or more cross-pairs."
        )
    if contested_group:
        reasons.append(
            "Competing candidate relationships prevent assigning these records "
            "to one group automatically."
        )
    if not reasons:
        reasons.append("The relationship cannot be assigned safely to a group.")
    return tuple(reasons)


def group_classified_pairs(
    record_ids: Iterable[str],
    pair_results: Iterable[ClassificationResult],
) -> GroupingResult:
    """Build deterministic group proposals without inferring transitive matches.

    Exact and probable pairs can join groups only when every cross-pair has
    direct exact or probable identity evidence without unresolved conflicts.
    """
    records = tuple(record_ids)
    if any(
        not isinstance(record_id, str) or not record_id.strip()
        for record_id in records
    ):
        raise GroupingError("record IDs must be non-empty strings")
    if len(set(records)) != len(records):
        raise GroupingError("record IDs must be unique")
    record_set = set(records)

    pair_buckets: dict[tuple[str, str], list[ClassificationResult]] = {}
    for result in pair_results:
        left, right = result.left_record_id, result.right_record_id
        if left == right:
            raise GroupingError(f"Candidate pair cannot contain itself: {left!r}")
        if left not in record_set or right not in record_set:
            raise GroupingError(
                f"Candidate pair references an unknown record: {(left, right)!r}"
            )
        pair_buckets.setdefault(_pair_key(left, right), []).append(result)

    pair_results_by_key = {
        key: _unique_results(results)
        for key, results in pair_buckets.items()
    }
    eligible_by_key = {
        key: results[0]
        for key, results in pair_results_by_key.items()
        if len(results) == 1 and _eligible_for_grouping(results[0])
    }

    clusters: dict[str, set[str]] = {
        record_id: {record_id} for record_id in sorted(record_set)
    }
    cluster_by_record = {
        record_id: record_id for record_id in record_set
    }
    eligible_edges = sorted(
        eligible_by_key.items(),
        key=lambda item: (-_priority(item[1]), item[0]),
    )
    unverified_cross_pairs_by_source: dict[
        tuple[str, str], set[tuple[str, str]]
    ] = {}
    unverified_sources_by_pair: dict[
        tuple[str, str], set[tuple[str, str]]
    ] = {}

    def record_unverified_cross_pairs(
        source_pair: tuple[str, str],
        left_members: set[str],
        right_members: set[str],
    ) -> None:
        missing = {
            _pair_key(left, right)
            for left in left_members
            for right in right_members
            if _pair_key(left, right) not in pair_results_by_key
        }
        if not missing:
            return
        unverified_cross_pairs_by_source.setdefault(source_pair, set()).update(
            missing
        )
        for pair in missing:
            unverified_sources_by_pair.setdefault(pair, set()).add(source_pair)

    for (left, right), _ in eligible_edges:
        left_cluster_id = cluster_by_record[left]
        right_cluster_id = cluster_by_record[right]
        if left_cluster_id == right_cluster_id:
            continue

        left_cluster = clusters[left_cluster_id]
        right_cluster = clusters[right_cluster_id]
        directly_supported = all(
            _pair_key(left_member, right_member) in eligible_by_key
            for left_member in left_cluster
            for right_member in right_cluster
        )
        if not directly_supported:
            record_unverified_cross_pairs(
                (left, right),
                left_cluster,
                right_cluster,
            )
            continue

        merged = left_cluster | right_cluster
        merged_id = min(merged)
        del clusters[left_cluster_id]
        del clusters[right_cluster_id]
        clusters[merged_id] = merged
        for record_id in merged:
            cluster_by_record[record_id] = merged_id

    # Equal- or higher-strength blocked links make a seeded group ambiguous.
    contested_clusters: set[str] = set()
    for (left, right), result in eligible_edges:
        left_cluster_id = cluster_by_record[left]
        right_cluster_id = cluster_by_record[right]
        if left_cluster_id == right_cluster_id:
            continue

        for cluster_id, record_id in (
            (left_cluster_id, left),
            (right_cluster_id, right),
        ):
            cluster = clusters[cluster_id]
            if len(cluster) < 2:
                continue
            weakest_member_edge = min(
                _priority(eligible_by_key[_pair_key(a, b)])
                for a in cluster
                for b in cluster
                if a < b
            )
            if _priority(result) >= weakest_member_edge:
                contested_clusters.add(cluster_id)
        if left_cluster_id != right_cluster_id:
            record_unverified_cross_pairs(
                (left, right),
                clusters[left_cluster_id],
                clusters[right_cluster_id],
            )

    groups: list[DuplicateGroup] = []
    accepted_pair_keys: set[tuple[str, str]] = set()
    for cluster_id, members in clusters.items():
        if len(members) < 2 or cluster_id in contested_clusters:
            continue
        ordered_members = tuple(sorted(members))
        internal_keys = tuple(
            _pair_key(left, right)
            for index, left in enumerate(ordered_members)
            for right in ordered_members[index + 1 :]
        )
        results = tuple(eligible_by_key[key] for key in internal_keys)
        accepted_pair_keys.update(internal_keys)
        review_required = any(result.human_review_required for result in results)
        reasons = tuple(
            dict.fromkeys(
                reason
                for result in results
                if result.human_review_required
                for reason in result.reasons
            )
        )
        groups.append(
            DuplicateGroup(
                record_ids=ordered_members,
                pair_results=results,
                human_review_required=review_required,
                reasons=reasons,
            )
        )
    groups.sort(key=lambda group: group.record_ids)

    review_links: list[ReviewLink] = []
    for key, results in sorted(pair_results_by_key.items()):
        if key in accepted_pair_keys:
            continue

        duplicate_disagreement = len(results) > 1
        left_cluster_id = cluster_by_record[key[0]]
        right_cluster_id = cluster_by_record[key[1]]
        same_contested_group = (
            left_cluster_id == right_cluster_id
            and left_cluster_id in contested_clusters
        )
        contested_group = same_contested_group or any(
            cluster_id in contested_clusters
            for cluster_id in {left_cluster_id, right_cluster_id}
        )
        blocked_by_competition = (
            len(results) == 1
            and _eligible_for_grouping(results[0])
            and left_cluster_id != right_cluster_id
        )
        missing_cross_pairs = tuple(
            sorted(unverified_cross_pairs_by_source.get(key, ()))
        )
        review_links.append(
            ReviewLink(
                left_record_id=key[0],
                right_record_id=key[1],
                pair_results=results,
                reasons=_review_reasons(
                    results,
                    duplicate_disagreement,
                    blocked_by_competition,
                    contested_group,
                    missing_cross_pairs,
                ),
                human_review_required=True,
                unverified_cross_pairs=missing_cross_pairs,
            )
        )

    for pair, sources in sorted(unverified_sources_by_pair.items()):
        if pair in pair_results_by_key:
            continue
        source_pairs = ", ".join(
            f"{left}-{right}" for left, right in sorted(sources)
        )
        review_links.append(
            ReviewLink(
                left_record_id=pair[0],
                right_record_id=pair[1],
                pair_results=(),
                reasons=(
                    f"No classified pair result was supplied for "
                    f"{pair[0]}-{pair[1]}; this relationship is unverified.",
                    f"This missing comparison is required to assess: {source_pairs}.",
                ),
                human_review_required=True,
                unverified=True,
            )
        )
    review_links.sort(
        key=lambda link: (link.left_record_id, link.right_record_id, link.unverified)
    )

    grouped_record_ids = {
        record_id for group in groups for record_id in group.record_ids
    }
    return GroupingResult(
        groups=tuple(groups),
        review_links=tuple(review_links),
        unassigned_record_ids=tuple(sorted(record_set - grouped_record_ids)),
    )
