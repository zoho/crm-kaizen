"""Fail-closed resource-limit error shared by the engine and the command-line entry points."""

from __future__ import annotations

# Distinct from success (0), ordinary errors (1) and argument errors (2).
EXIT_CODE_RESOURCE_LIMIT = 3


class ResourceLimitError(RuntimeError):
    """A configured resource limit was exceeded, so the analysis was aborted.

    No results are produced when this is raised: nothing was skipped, truncated or classified as unique.
    The message names the limit and the observed count only. It never contains record values, record IDs
    or other personal data (``description`` must be built from counts and configured role names only).
    """

    def __init__(
        self,
        limit_name: str,
        limit: int,
        observed: int,
        description: str,
        *,
        observed_is_lower_bound: bool = False,
    ) -> None:
        self.limit_name = limit_name
        self.limit = limit
        self.observed = observed
        self.observed_is_lower_bound = observed_is_lower_bound
        qualifier = "at least " if observed_is_lower_bound else ""
        super().__init__(
            f"Resource limit exceeded: resource_limits.{limit_name} is {limit}, "
            f"observed {qualifier}{observed} ({description}). The analysis was aborted and no results "
            "were produced. Review the data; raise the limit in the configuration only if the workload "
            "is intended."
        )
