"""Workload preflight for candidate generation.

Counts what the configured strategies are about to do, using the same normalised identity extractors as the
exact-match strategy, and aborts with ``ResourceLimitError`` before any candidate pair is generated. Only counts
are kept: no pair is created and no record value leaves this module.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from .candidate_matching import (
    CandidateStrategy,
    ExactNormalizedIdentityStrategy,
    FuzzyNameStrategy,
    _complete_names,
    _identity_key_extractors,
    _name_components,
    _normalizer,
)
from .config import DedupeConfig
from .inputs import Dataset, Record
from .resource_limits import ResourceLimitError


@dataclass(frozen=True)
class WorkloadEstimate:
    records: int
    # Pair comparisons FuzzyNameStrategy will make: n(n-1)/2, or 0 when fuzzy matching is not in use.
    fuzzy_comparisons: int
    # Longest normalised value fuzzy matching will compare, and how many exceed the configured limit.
    max_fuzzy_name_length: int
    fuzzy_names_over_limit: int
    # Largest group of records sharing one normalised identity value, per exact role path.
    max_bucket_size_by_role: dict[str, int]
    max_bucket_size: int
    # Sum of k(k-1)/2 over every bucket. Pairs found through several roles (or several values of one role)
    # are counted once per occurrence, so this can only over-state the distinct pair count.
    exact_pair_upper_bound: int
    # Pairs inside the single largest bucket: all distinct, so the distinct total is at least this.
    exact_pair_lower_bound: int


def _pairs(size: int) -> int:
    return size * (size - 1) // 2


def fuzzy_comparison_count(records: int, config: DedupeConfig, strategies: Sequence[CandidateStrategy]) -> int:
    uses_fuzzy = config.fuzzy_matching.enabled and any(isinstance(s, FuzzyNameStrategy) for s in strategies)
    return _pairs(records) if uses_fuzzy else 0


def _fuzzy_values(record: Record, config: DedupeConfig) -> list[str]:
    """The normalised strings fuzzy name matching compares for ``record`` (nothing from other fields)."""
    values: list[str] = []
    for role_path in config.fuzzy_matching.role_paths:
        if role_path == "name.full":
            components = _name_components(config.field_roles.get("name"))
            if components is not None:
                values.extend(_complete_names(record, *components))
            continue
        try:
            fields = config.fields_for_path(role_path)
        except KeyError:
            continue
        normalizer = _normalizer(role_path)
        for field in fields:
            original = record.values.get(field)
            normalized = normalizer(original) if normalizer and original else None
            if normalized:
                values.append(normalized)
    return values


def measure_fuzzy_names(
    dataset: Dataset, config: DedupeConfig, strategies: Sequence[CandidateStrategy]
) -> tuple[int, int]:
    """Return (longest fuzzy value, number of values over ``max_fuzzy_name_length``); (0, 0) if unused."""
    if fuzzy_comparison_count(2, config, strategies) == 0:
        return 0, 0
    limit = config.resource_limits.max_fuzzy_name_length
    longest = over = 0
    for record in dataset.records:
        for value in _fuzzy_values(record, config):
            longest = max(longest, len(value))
            over += len(value) > limit
    return longest, over


def measure_exact_buckets(
    dataset: Dataset, config: DedupeConfig, strategies: Sequence[CandidateStrategy]
) -> tuple[dict[str, int], int, int]:
    """Return (largest bucket per exact role, pair upper bound, pair lower bound). Creates no pairs."""
    largest: dict[str, int] = {}
    upper = lower = 0
    for strategy in strategies:
        if not isinstance(strategy, ExactNormalizedIdentityStrategy):
            continue
        for extract in _identity_key_extractors(strategy.role_path, config):
            sizes: dict[str, int] = {}
            for record in dataset.records:
                for key in extract(record):
                    sizes[key] = sizes.get(key, 0) + 1
            biggest = max(sizes.values(), default=0)
            largest[strategy.role_path] = max(largest.get(strategy.role_path, 0), biggest)
            upper += sum(_pairs(size) for size in sizes.values())
            lower = max(lower, _pairs(biggest))
    return largest, upper, lower


def estimate_workload(
    dataset: Dataset, config: DedupeConfig, strategies: Sequence[CandidateStrategy]
) -> WorkloadEstimate:
    """Measure the workload without enforcing any limit (used for reporting and tests)."""
    records = len(dataset.records)
    longest, over = measure_fuzzy_names(dataset, config, strategies)
    by_role, upper, lower = measure_exact_buckets(dataset, config, strategies)
    return WorkloadEstimate(
        records=records,
        fuzzy_comparisons=fuzzy_comparison_count(records, config, strategies),
        max_fuzzy_name_length=longest,
        fuzzy_names_over_limit=over,
        max_bucket_size_by_role=by_role,
        max_bucket_size=max(by_role.values(), default=0),
        exact_pair_upper_bound=upper,
        exact_pair_lower_bound=lower,
    )


def preflight(
    dataset: Dataset, config: DedupeConfig, strategies: Sequence[CandidateStrategy]
) -> WorkloadEstimate:
    """Raise ``ResourceLimitError`` if the workload exceeds a configured limit; otherwise return the estimate.

    Checks run cheapest first, so an oversized input is rejected before any index is built.
    """
    limits = config.resource_limits
    records = len(dataset.records)
    if records > limits.max_input_records:
        raise ResourceLimitError(
            "max_input_records", limits.max_input_records, records, f"the input has {records} records"
        )

    comparisons = fuzzy_comparison_count(records, config, strategies)
    if comparisons > limits.max_fuzzy_comparisons:
        raise ResourceLimitError(
            "max_fuzzy_comparisons", limits.max_fuzzy_comparisons, comparisons,
            f"fuzzy name matching would compare {comparisons} record pairs",
        )

    longest, over = measure_fuzzy_names(dataset, config, strategies)
    if over:
        raise ResourceLimitError(
            "max_fuzzy_name_length", limits.max_fuzzy_name_length, longest,
            f"{over} normalised name value(s) used by fuzzy matching exceed the limit; "
            "other fields are not measured",
        )

    by_role, upper, lower = measure_exact_buckets(dataset, config, strategies)
    biggest_role, biggest = max(by_role.items(), key=lambda item: item[1], default=("", 0))
    if biggest > limits.max_bucket_size:
        raise ResourceLimitError(
            "max_bucket_size", limits.max_bucket_size, biggest,
            f"{biggest} records share one normalised '{biggest_role}' value",
        )
    if lower > limits.max_candidate_pairs:
        raise ResourceLimitError(
            "max_candidate_pairs", limits.max_candidate_pairs, lower,
            "one group of records sharing a value already implies more candidate pairs than the limit",
            observed_is_lower_bound=True,
        )
    return WorkloadEstimate(
        records=records,
        fuzzy_comparisons=comparisons,
        max_fuzzy_name_length=longest,
        fuzzy_names_over_limit=over,
        max_bucket_size_by_role=by_role,
        max_bucket_size=biggest,
        exact_pair_upper_bound=upper,
        exact_pair_lower_bound=lower,
    )
