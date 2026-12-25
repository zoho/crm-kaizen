"""TEMPORARY TEST/BENCHMARK REFERENCE. Not part of the package and never used in production.

This is the original all-pairs implementation of ``ExactNormalizedIdentityStrategy`` (every pair of records is
passed through ``compare_records``). It exists only so tests and the benchmark can prove that the index-based
production strategy proposes exactly the same exact-match pairs. Delete it, together with the equivalence tests
that import it, once the optimisation is accepted and no longer needs this proof.
"""

from __future__ import annotations

from itertools import combinations

# Looked up through the module at call time so the benchmark can count compare_records calls.
import zoho_dedupe.candidate_matching as cm


class LegacyAllPairsExactStrategy:
    def __init__(self, role_path: str) -> None:
        self.role_path = role_path

    def propose_pairs(self, records, config):
        proposed: set[tuple[str, str]] = set()
        for left, right in combinations(records, 2):
            comparisons = cm.compare_records(left, right, config)
            if any(
                comparison.role_path == self.role_path
                and comparison.status is cm.ComparisonStatus.MATCH
                and comparison.personal_identifier
                for comparison in comparisons
            ):
                proposed.add(tuple(sorted((left.record_id, right.record_id))))
        return proposed
