"""Identity-evidence candidate generation; no scoring or classification."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from enum import StrEnum
from itertools import combinations, product
from typing import Protocol

from .config import DedupeConfig, FieldSelection
from .countries import canonical_country_code
from .inputs import Dataset, Record
from .resource_limits import ResourceLimitError
from .normalization import (
    NormalizedPhone,
    normalize_address_component,
    normalize_city,
    normalize_company,
    normalize_email,
    normalize_phone,
    normalize_state,
    normalize_text,
    normalize_website,
)


class ComparisonStatus(StrEnum):
    MATCH = "match"
    FUZZY_MATCH = "fuzzy_match"
    DIFFERENT = "different"
    MISSING = "missing"
    NON_COMPARABLE = "non_comparable"


@dataclass(frozen=True)
class ComparedValue:
    field: str
    original: str | None
    normalized: str | None
    reason: str | None = None


@dataclass(frozen=True)
class SimilarityEvidence:
    left_normalized: str
    right_normalized: str
    similarity: float


@dataclass(frozen=True)
class FieldComparison:
    role_path: str
    status: ComparisonStatus
    left_values: tuple[ComparedValue, ...]
    right_values: tuple[ComparedValue, ...]
    normalized_matches: tuple[str, ...]
    personal_identifier: bool
    similarity_evidence: tuple[SimilarityEvidence, ...] = ()


@dataclass(frozen=True)
class CandidatePair:
    left_record_id: str
    right_record_id: str
    comparisons: tuple[FieldComparison, ...]

    @property
    def matching_evidence(self) -> tuple[FieldComparison, ...]:
        """Return matching field evidence, including organization corroboration."""
        return tuple(
            comparison
            for comparison in self.comparisons
            if comparison.status
            in {ComparisonStatus.MATCH, ComparisonStatus.FUZZY_MATCH}
        )

    @property
    def personal_identity_evidence(self) -> tuple[FieldComparison, ...]:
        """Return personal-identifier matches supporting this candidate pair."""
        return tuple(
            comparison
            for comparison in self.comparisons
            if comparison.status
            in {ComparisonStatus.MATCH, ComparisonStatus.FUZZY_MATCH}
            and comparison.personal_identifier
        )


class CandidateGenerationError(ValueError):
    """Raised when candidate generation receives invalid record identities."""


class CandidateStrategy(Protocol):
    """A strategy that proposes pairs from records and validated configuration."""

    def propose_pairs(
        self,
        records: Sequence[Record],
        config: DedupeConfig,
    ) -> set[tuple[str, str]]:
        """Return proposed record-ID pairs."""


def _leaf_selections(
    selection: FieldSelection,
    path: str,
) -> list[tuple[str, tuple[str, ...]]]:
    if isinstance(selection, tuple):
        return [(path, selection)]
    return [
        item
        for component, child in selection.items()
        for item in _leaf_selections(child, f"{path}.{component}")
    ]


def _normalizer(role_path: str):
    root, _, component = role_path.partition(".")
    if root == "email":
        return normalize_email
    if root == "phone":
        return None
    if root == "company":
        return normalize_company
    if root == "website":
        return normalize_website
    if root == "address" and component == "street":
        return normalize_address_component
    if root == "address" and component == "country":
        return canonical_country_code
    return normalize_text


_COUNTRY_AWARE_NORMALIZERS = {
    "address.state": normalize_state,
    "address.city": normalize_city,
}


def _record_country_code(record: Record, config: DedupeConfig) -> str | None:
    """ISO country code from this record's own configured ``address.country`` field, if recognised."""
    try:
        country_fields = config.fields_for_path("address.country")
    except KeyError:
        return None
    for field in country_fields:
        value = record.values.get(field)
        if isinstance(value, str) and value.strip():
            return canonical_country_code(value)
    return None


def _name_token_similarity(left: str, right: str) -> float:
    if left == right:
        return 1.0
    if len(left) == 1 and right.startswith(left):
        return 0.9
    if len(right) == 1 and left.startswith(right):
        return 0.9
    if min(len(left), len(right)) >= 3 and (
        left.startswith(right) or right.startswith(left)
    ):
        return 0.9
    return SequenceMatcher(None, left, right, autojunk=False).ratio()


def _name_similarity(left: str, right: str) -> float:
    left_tokens = left.split()
    right_tokens = right.split()
    if len(left_tokens) == len(right_tokens) and left_tokens:
        return min(
            _name_token_similarity(left_token, right_token)
            for left_token, right_token in zip(left_tokens, right_tokens)
        )
    return SequenceMatcher(None, left, right, autojunk=False).ratio()


def _add_fuzzy_similarity(
    comparison: FieldComparison,
    config: DedupeConfig,
) -> FieldComparison:
    fuzzy_config = config.fuzzy_matching
    if (
        not fuzzy_config.enabled
        or comparison.role_path not in fuzzy_config.role_paths
        or comparison.status is not ComparisonStatus.DIFFERENT
    ):
        return comparison

    def normalized_names(values: tuple[ComparedValue, ...]) -> set[str]:
        if comparison.role_path != "name.full":
            return {
                value.normalized
                for value in values
                if value.normalized is not None
            }

        selection = config.field_roles.get("name")
        if not isinstance(selection, dict):
            return set()
        given_fields = selection.get("given")
        family_fields = selection.get("family")
        if not isinstance(given_fields, tuple) or not isinstance(family_fields, tuple):
            return set()
        normalized_by_field = {
            value.field: value.normalized
            for value in values
            if value.normalized is not None
        }
        given = {
            normalized_by_field[field]
            for field in given_fields
            if field in normalized_by_field
        }
        family = {
            normalized_by_field[field]
            for field in family_fields
            if field in normalized_by_field
        }
        return {f"{first} {last}" for first, last in product(given, family)}

    left_values = normalized_names(comparison.left_values)
    right_values = normalized_names(comparison.right_values)
    if not left_values or not right_values:
        return comparison

    evidence = tuple(
        sorted(
            (
                SimilarityEvidence(
                    left_normalized=left,
                    right_normalized=right,
                    similarity=round(_name_similarity(left, right), 4),
                )
                for left, right in product(left_values, right_values)
            ),
            key=lambda item: (
                -item.similarity,
                item.left_normalized,
                item.right_normalized,
            ),
        )
    )
    if not evidence:
        return comparison

    status = (
        ComparisonStatus.FUZZY_MATCH
        if evidence[0].similarity >= fuzzy_config.threshold
        else comparison.status
    )
    return FieldComparison(
        role_path=comparison.role_path,
        status=status,
        left_values=comparison.left_values,
        right_values=comparison.right_values,
        normalized_matches=comparison.normalized_matches,
        personal_identifier=True,
        similarity_evidence=evidence,
    )


def _leaf_compared_values(
    role_path: str,
    fields: tuple[str, ...],
    record: Record,
    config: DedupeConfig,
) -> tuple[ComparedValue, ...]:
    root = role_path.split(".", maxsplit=1)[0]
    normalizer = _normalizer(role_path)
    country_aware = _COUNTRY_AWARE_NORMALIZERS.get(role_path)
    if country_aware is not None:
        country_code = _record_country_code(record, config)
        normalizer = lambda value: country_aware(value, country_code)  # noqa: E731
    values: list[ComparedValue] = []
    for field in fields:
        original = record.values.get(field)
        if original is None or not original.strip():
            values.append(ComparedValue(field, original, None, "missing"))
        elif root == "phone":
            phone: NormalizedPhone = normalize_phone(
                original, config, record.values
            )
            values.append(
                ComparedValue(
                    field,
                    original,
                    phone.value,
                    None if phone.comparable else phone.reason,
                )
            )
        else:
            normalized = normalizer(original) if normalizer else None
            reason = None if normalized is not None else "not_comparable"
            values.append(ComparedValue(field, original, normalized, reason))
    return tuple(values)


def _compare_leaf(
    role_path: str,
    fields: tuple[str, ...],
    left: Record,
    right: Record,
    config: DedupeConfig,
) -> FieldComparison:
    root = role_path.split(".", maxsplit=1)[0]
    is_personal = root in {"email", "phone"}

    left_values = _leaf_compared_values(role_path, fields, left, config)
    right_values = _leaf_compared_values(role_path, fields, right, config)
    left_keys = {value.normalized for value in left_values if value.normalized}
    right_keys = {value.normalized for value in right_values if value.normalized}
    matches = tuple(sorted(left_keys & right_keys))

    if matches:
        status = ComparisonStatus.MATCH
    elif not left_keys and not right_keys:
        if all(value.reason == "missing" for value in (*left_values, *right_values)):
            status = ComparisonStatus.MISSING
        else:
            status = ComparisonStatus.NON_COMPARABLE
    elif not left_keys or not right_keys:
        absent_values = right_values if left_keys else left_values
        if all(value.reason == "missing" for value in absent_values):
            status = ComparisonStatus.MISSING
        else:
            status = ComparisonStatus.NON_COMPARABLE
    else:
        status = ComparisonStatus.DIFFERENT

    return FieldComparison(
        role_path=role_path,
        status=status,
        left_values=left_values,
        right_values=right_values,
        normalized_matches=matches,
        personal_identifier=is_personal,
    )


def _name_components(
    selection: FieldSelection,
) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    if not isinstance(selection, dict):
        return None
    given = selection.get("given")
    family = selection.get("family")
    if not isinstance(given, tuple) or not isinstance(family, tuple):
        return None
    return given, family


def _complete_names(
    record: Record,
    given_fields: tuple[str, ...],
    family_fields: tuple[str, ...],
) -> set[str]:
    given_values = {
        normalize_text(record.values.get(field))
        for field in given_fields
    } - {None}
    family_values = {
        normalize_text(record.values.get(field))
        for field in family_fields
    } - {None}
    return {
        f"{given} {family}"
        for given, family in product(given_values, family_values)
    }


def _compare_full_name(
    selection: FieldSelection,
    left: Record,
    right: Record,
) -> FieldComparison | None:
    components = _name_components(selection)
    if components is None:
        return None
    given_fields, family_fields = components

    def values_for(record: Record) -> tuple[ComparedValue, ...]:
        values: list[ComparedValue] = []
        for field in (*given_fields, *family_fields):
            original = record.values.get(field)
            normalized = normalize_text(original)
            values.append(
                ComparedValue(
                    field,
                    original,
                    normalized,
                    None if normalized else "missing",
                )
            )
        return tuple(values)

    left_names = _complete_names(left, given_fields, family_fields)
    right_names = _complete_names(right, given_fields, family_fields)
    matches = tuple(sorted(left_names & right_names))
    if matches:
        status = ComparisonStatus.MATCH
    elif left_names and right_names:
        status = ComparisonStatus.DIFFERENT
    else:
        status = ComparisonStatus.MISSING

    return FieldComparison(
        role_path="name.full",
        status=status,
        left_values=values_for(left),
        right_values=values_for(right),
        normalized_matches=matches,
        personal_identifier=True,
    )


def compare_records(
    left: Record,
    right: Record,
    config: DedupeConfig,
) -> tuple[FieldComparison, ...]:
    """Compare configured fields for a pair without scoring or classifying it."""
    comparisons: list[FieldComparison] = []
    for role, selection in config.field_roles.items():
        for role_path, fields in _leaf_selections(selection, role):
            comparison = _compare_leaf(
                role_path, fields, left, right, config
            )
            comparisons.append(_add_fuzzy_similarity(comparison, config))
        if role == "name":
            full_name = _compare_full_name(selection, left, right)
            if full_name is not None:
                comparisons.append(_add_fuzzy_similarity(full_name, config))
    return tuple(comparisons)


def _leaf_identity_keys(
    role_path: str,
    fields: tuple[str, ...],
    config: DedupeConfig,
) -> Callable[[Record], set[str]]:
    def keys_for(record: Record) -> set[str]:
        return {
            value.normalized
            for value in _leaf_compared_values(role_path, fields, record, config)
            if value.normalized
        }

    return keys_for


def _identity_key_extractors(
    role_path: str,
    config: DedupeConfig,
) -> tuple[Callable[[Record], set[str]], ...]:
    """Return per-record key extractors for one personal-identity role.

    Two records share an exact personal-identity match for ``role_path`` in
    ``compare_records`` exactly when the key sets returned here intersect. The
    keys come from the same helpers ``compare_records`` uses, so missing and
    non-comparable values yield no key. A role that ``compare_records`` can
    never report as a personal-identity match yields no extractor.
    """
    extractors: list[Callable[[Record], set[str]]] = []
    if role_path == "name.full":
        components = _name_components(config.field_roles.get("name"))
        if components is not None:
            given_fields, family_fields = components
            extractors.append(
                lambda record: _complete_names(record, given_fields, family_fields)
            )
    if role_path.split(".", maxsplit=1)[0] in {"email", "phone"}:
        for role, selection in config.field_roles.items():
            for leaf_path, fields in _leaf_selections(selection, role):
                if leaf_path == role_path:
                    extractors.append(_leaf_identity_keys(leaf_path, fields, config))
    return tuple(extractors)


@dataclass(frozen=True)
class ExactNormalizedIdentityStrategy:
    """Propose pairs sharing one exact normalized personal-identity value.

    Records are indexed by their normalized identity values, and pairs are
    formed only among records that share a value, instead of comparing every
    pair of records.
    """

    role_path: str

    def propose_pairs(
        self,
        records: Sequence[Record],
        config: DedupeConfig,
    ) -> set[tuple[str, str]]:
        proposed: set[tuple[str, str]] = set()
        for extract_keys in _identity_key_extractors(self.role_path, config):
            index: dict[str, list[str]] = {}
            for record in records:
                for key in extract_keys(record):
                    index.setdefault(key, []).append(record.record_id)
            for record_ids in index.values():
                for left_id, right_id in combinations(record_ids, 2):
                    proposed.add(tuple(sorted((left_id, right_id))))
        return proposed


@dataclass(frozen=True)
class FuzzyNameStrategy:
    """Propose pairs whose configured personal name roles exceed a threshold."""

    def propose_pairs(
        self,
        records: Sequence[Record],
        config: DedupeConfig,
    ) -> set[tuple[str, str]]:
        if not config.fuzzy_matching.enabled:
            return set()

        proposed: set[tuple[str, str]] = set()
        configured_roles = set(config.fuzzy_matching.role_paths)
        for left, right in combinations(records, 2):
            comparisons = compare_records(left, right, config)
            if any(
                comparison.role_path in configured_roles
                and comparison.status is ComparisonStatus.FUZZY_MATCH
                and comparison.personal_identifier
                for comparison in comparisons
            ):
                proposed.add(tuple(sorted((left.record_id, right.record_id))))
        return proposed


DEFAULT_STRATEGIES: tuple[CandidateStrategy, ...] = (
    ExactNormalizedIdentityStrategy("email"),
    ExactNormalizedIdentityStrategy("phone"),
    ExactNormalizedIdentityStrategy("name.full"),
    FuzzyNameStrategy(),
)


def generate_candidates(
    dataset: Dataset,
    config: DedupeConfig,
    strategies: Sequence[CandidateStrategy] = DEFAULT_STRATEGIES,
) -> tuple[CandidatePair, ...]:
    """Generate deterministic candidate pairs with personal identity evidence.

    Company, website, and address comparisons are attached only as
    corroborating evidence; they never propose pairs by themselves. Different
    phone values are reported as ``different`` but are not treated as a hard
    identity conflict.
    """
    records_by_id: dict[str, Record] = {}
    for record in dataset.records:
        if record.record_id in records_by_id:
            raise CandidateGenerationError(
                f"Duplicate record ID: {record.record_id!r}"
            )
        records_by_id[record.record_id] = record

    # Fail closed before any pair is generated. Imported here because workload.py builds on this module.
    from .workload import preflight

    preflight(dataset, config, strategies)

    max_pairs = config.resource_limits.max_candidate_pairs
    proposed_pairs: set[tuple[str, str]] = set()
    for strategy in strategies:
        for pair in strategy.propose_pairs(dataset.records, config):
            if len(pair) != 2 or pair[0] == pair[1]:
                continue
            if pair[0] not in records_by_id or pair[1] not in records_by_id:
                raise CandidateGenerationError(
                    f"Strategy proposed unknown record pair: {pair!r}"
                )
            proposed_pairs.add(tuple(sorted(pair)))
            # Distinct pairs only: a pair found by several strategies counts once. Stop before any
            # CandidatePair (the memory-heavy object) is built for an over-limit workload.
            if len(proposed_pairs) > max_pairs:
                raise ResourceLimitError(
                    "max_candidate_pairs", max_pairs, len(proposed_pairs),
                    "distinct candidate pairs proposed so far",
                    observed_is_lower_bound=True,
                )

    candidates: list[CandidatePair] = []
    for left_id, right_id in sorted(proposed_pairs):
        comparisons = compare_records(
            records_by_id[left_id],
            records_by_id[right_id],
            config,
        )
        if not any(
            item.status
            in {ComparisonStatus.MATCH, ComparisonStatus.FUZZY_MATCH}
            and item.personal_identifier
            for item in comparisons
        ):
            continue
        candidates.append(
            CandidatePair(
                left_record_id=left_id,
                right_record_id=right_id,
                comparisons=comparisons,
            )
        )
    return tuple(candidates)
