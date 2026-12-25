"""Errors and small shared types for the merge-preparation layer."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable


class MergeError(Exception):
    """Base class for merge-preparation failures."""


class MergeInputError(MergeError):
    """Raised when an input file is unreadable or structurally invalid."""


@dataclass(frozen=True)
class Issue:
    """One reason a merge request cannot be prepared."""

    code: str
    message: str
    path: str = ""

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message, **({"path": self.path} if self.path else {})}


class MergeValidationError(MergeError):
    """Raised when a merge request fails validation; carries every issue found."""

    def __init__(self, issues: Iterable[Issue]) -> None:
        self.issues = tuple(issues)
        super().__init__("; ".join(f"{i.code}: {i.message}" for i in self.issues))
