"""Read-only loading and presentation helpers for one matching run.

A review run is the directory written by the pipeline (``pair_details.csv``, ``groups.csv``,
``group_members.csv``, ``review_links.csv`` and optionally ``report.json``). Pair IDs exist only in
``pair_details.csv`` (they are assigned when the CSVs are exported), so the CSV set is the source of truth.

Nothing here writes a file or recreates matching evidence: every value shown comes from the report.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..reporting import _CSV_HEADERS

csv.field_size_limit(sys.maxsize)

REQUIRED_FILES = ("pair_details.csv", "groups.csv", "group_members.csv", "review_links.csv")
CLASSIFICATIONS = ("EXACT_DUPLICATE", "PROBABLE_DUPLICATE", "POSSIBLE_DUPLICATE", "INSUFFICIENT_EVIDENCE")
RELATIONSHIPS = ("pair", "group", "review_link")
COMPARISON_STATUSES = ("match", "fuzzy_match", "different", "missing", "non_comparable")
STATUS_LABELS = {
    "match": "EXACT",
    "fuzzy_match": "FUZZY",
    "different": "DIFFERENT",
    "missing": "MISSING",
    "non_comparable": "NOT COMPARABLE",
}

UNREVIEWED = "UNREVIEWED"
DEFERRED = "DEFERRED"
REVIEWED_DECISIONS = ("DUPLICATE", "NOT_DUPLICATE")


class ReviewRunError(ValueError):
    """The report files are missing, malformed or inconsistent. Messages never contain record values."""


@dataclass(frozen=True, eq=False)
class Candidate:
    pair_id: str
    relationship_type: str
    group_id: str
    left_record_id: str
    right_record_id: str
    classification: str
    score: float | None
    score_text: str
    evidence_coverage: float
    human_review_required: bool
    reasons: tuple[str, ...]
    score_details: dict[str, Any]
    comparison_evidence: tuple[dict[str, Any], ...]
    identity_evidence: tuple[dict[str, Any], ...]
    conflicts: tuple[dict[str, Any], ...]
    unresolved_personal_conflicts: tuple[dict[str, Any], ...]
    exact_identity_roles: tuple[str, ...]
    positive_identity_roles: tuple[str, ...]

    @property
    def has_conflicts(self) -> bool:
        return bool(self.conflicts or self.unresolved_personal_conflicts)

    @property
    def record_pair(self) -> tuple[str, str]:
        return tuple(sorted((self.left_record_id, self.right_record_id)))  # type: ignore[return-value]


@dataclass(frozen=True, eq=False)
class Group:
    group_id: str
    member_count: int
    human_review_required: bool
    reasons: tuple[str, ...]
    members: dict[str, dict[str, Any]]


@dataclass(frozen=True, eq=False)
class ReviewLink:
    review_link_id: str
    left_record_id: str
    right_record_id: str
    unverified: bool
    human_review_required: bool
    classifications: tuple[str, ...]
    pair_result_ids: tuple[str, ...]
    unverified_cross_pairs: tuple[Any, ...]
    reasons: tuple[str, ...]


@dataclass(frozen=True, eq=False)
class ReviewRun:
    directory: Path
    fingerprint: str
    candidates: tuple[Candidate, ...]
    groups: dict[str, Group]
    review_links: tuple[ReviewLink, ...]
    metadata: dict[str, str]

    def candidate(self, pair_id: str) -> Candidate:
        for candidate in self.candidates:
            if candidate.pair_id == pair_id:
                return candidate
        raise KeyError(pair_id)

    def group_for(self, candidate: Candidate) -> Group | None:
        return self.groups.get(candidate.group_id) if candidate.group_id else None

    def pairs_in_group(self, group_id: str) -> tuple[Candidate, ...]:
        return tuple(c for c in self.candidates if c.group_id == group_id)

    def review_links_for(self, candidate: Candidate) -> tuple[ReviewLink, ...]:
        return tuple(link for link in self.review_links if candidate.pair_id in link.pair_result_ids)

    def pair_ids_sharing_record_pair(self, candidate: Candidate) -> tuple[str, ...]:
        """Other pair IDs that compare the same two records (their decisions must agree to export)."""
        return tuple(c.pair_id for c in self.candidates
                     if c.record_pair == candidate.record_pair and c.pair_id != candidate.pair_id)


def _read_csv(directory: Path, name: str) -> tuple[bytes, list[dict[str, str]]]:
    path = directory / name
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ReviewRunError(f"cannot read {name} in the report directory: {exc.strerror or 'error'}") from exc
    try:
        reader = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""))
        missing = [column for column in _CSV_HEADERS[name] if column not in (reader.fieldnames or ())]
        if missing:
            raise ReviewRunError(f"{name} is missing columns {missing}")
        rows = list(reader)
    except (UnicodeDecodeError, csv.Error) as exc:
        raise ReviewRunError(f"{name} is not a readable CSV report: {type(exc).__name__}") from exc
    for number, row in enumerate(rows, start=2):
        if None in row or any(value is None for value in row.values()):
            raise ReviewRunError(f"{name} line {number} has the wrong number of cells")
    return data, rows


def _json_cell(row: Mapping[str, str], column: str, kind: type, where: str) -> Any:
    try:
        value = json.loads(row[column])
    except ValueError as exc:
        raise ReviewRunError(f"{where}: column {column} is not valid JSON") from exc
    if not isinstance(value, kind):
        raise ReviewRunError(f"{where}: column {column} must be a JSON {kind.__name__}")
    return value


def _boolean(row: Mapping[str, str], column: str, where: str) -> bool:
    if row[column] not in ("true", "false"):
        raise ReviewRunError(f"{where}: column {column} must be 'true' or 'false'")
    return row[column] == "true"


def _number(text: str, column: str, where: str) -> float:
    try:
        value = float(text)
    except ValueError as exc:
        raise ReviewRunError(f"{where}: column {column} is not a number") from exc
    if not math.isfinite(value):
        raise ReviewRunError(f"{where}: column {column} is not a finite number")
    return value


def _strings(values: list[Any], column: str, where: str) -> tuple[str, ...]:
    if not all(isinstance(item, str) for item in values):
        raise ReviewRunError(f"{where}: column {column} must contain only text")
    return tuple(values)


def _dicts(values: list[Any], column: str, where: str) -> tuple[dict[str, Any], ...]:
    if not all(isinstance(item, dict) for item in values):
        raise ReviewRunError(f"{where}: column {column} must contain only objects")
    return tuple(values)


def _comparison_evidence(values: list[Any], where: str) -> tuple[dict[str, Any], ...]:
    comparisons = _dicts(values, "comparison_evidence", where)
    for comparison in comparisons:
        if (not isinstance(comparison.get("role_path"), str)
                or comparison.get("status") not in COMPARISON_STATUSES
                or not isinstance(comparison.get("left_values"), list)
                or not isinstance(comparison.get("right_values"), list)):
            raise ReviewRunError(f"{where}: comparison_evidence has an unrecognised structure")
    return comparisons


def _candidate(row: dict[str, str], number: int) -> Candidate:
    pair_id = row["pair_result_id"]
    where = f"pair_details.csv line {number}"
    if not pair_id.strip():
        raise ReviewRunError(f"{where}: blank pair_result_id")
    where = f"pair_details.csv pair {pair_id}"
    left, right = row["left_record_id"], row["right_record_id"]
    if not left or not right or left == right:
        raise ReviewRunError(f"{where}: left and right record IDs must be two different records")
    if row["classification"] not in CLASSIFICATIONS:
        raise ReviewRunError(f"{where}: unknown classification")
    if row["relationship_type"] not in RELATIONSHIPS:
        raise ReviewRunError(f"{where}: unknown relationship_type")
    score = None if row["score"] == "" else _number(row["score"], "score", where)
    return Candidate(
        pair_id=pair_id,
        relationship_type=row["relationship_type"],
        group_id=row["group_id"],
        left_record_id=left,
        right_record_id=right,
        classification=row["classification"],
        score=score,
        score_text=row["score"],
        evidence_coverage=_number(row["evidence_coverage"], "evidence_coverage", where),
        human_review_required=_boolean(row, "human_review_required", where),
        reasons=_strings(_json_cell(row, "reasons", list, where), "reasons", where),
        score_details=_json_cell(row, "score_details", dict, where),
        comparison_evidence=_comparison_evidence(_json_cell(row, "comparison_evidence", list, where), where),
        identity_evidence=_dicts(_json_cell(row, "identity_evidence", list, where), "identity_evidence", where),
        conflicts=_dicts(_json_cell(row, "conflicts", list, where), "conflicts", where),
        unresolved_personal_conflicts=_dicts(
            _json_cell(row, "unresolved_personal_conflicts", list, where), "unresolved_personal_conflicts", where),
        exact_identity_roles=_strings(_json_cell(row, "exact_identity_roles", list, where), "exact_identity_roles", where),
        positive_identity_roles=_strings(
            _json_cell(row, "positive_identity_roles", list, where), "positive_identity_roles", where),
    )


def _metadata(directory: Path, candidate_count: int) -> dict[str, str]:
    path = directory / "report.json"
    if not path.exists():
        return {}
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ReviewRunError("report.json is not readable JSON") from exc
    if not isinstance(report, dict):
        raise ReviewRunError("report.json must be a JSON object")
    pair_results = report.get("pair_results")
    if isinstance(pair_results, list) and len(pair_results) != candidate_count:
        raise ReviewRunError(
            f"report.json has {len(pair_results)} pair results but pair_details.csv has {candidate_count}; "
            "the report set is incomplete or inconsistent")
    metadata = {key: str(report[key]) for key in ("reporting_mode", "schema_version")
                if isinstance(report.get(key), (str, int, float))}
    source = report.get("source")
    if isinstance(source, str) and source:
        metadata["source"] = Path(source).name
    return metadata


def load_review_run(directory: str | Path) -> ReviewRun:
    """Load one matching run. Files are only read; any inconsistency raises ``ReviewRunError``."""
    root = Path(directory)
    if not root.is_dir():
        raise ReviewRunError(f"report directory {root} does not exist")
    raw: dict[str, bytes] = {}
    rows: dict[str, list[dict[str, str]]] = {}
    for name in REQUIRED_FILES:
        raw[name], rows[name] = _read_csv(root, name)

    digest = hashlib.sha256()
    for name in sorted(REQUIRED_FILES):
        digest.update(name.encode() + b"\0" + hashlib.sha256(raw[name]).digest())

    candidates: list[Candidate] = []
    seen: set[str] = set()
    for number, row in enumerate(rows["pair_details.csv"], start=2):
        candidate = _candidate(row, number)
        if candidate.pair_id in seen:
            raise ReviewRunError(f"pair_details.csv has the pair_result_id {candidate.pair_id} more than once")
        seen.add(candidate.pair_id)
        candidates.append(candidate)
    if not candidates:
        raise ReviewRunError("pair_details.csv has no candidate pairs to review")

    members: dict[str, dict[str, dict[str, Any]]] = {}
    for number, row in enumerate(rows["group_members.csv"], start=2):
        where = f"group_members.csv line {number}"
        values = _json_cell(row, "source_values", dict, where)
        group_members = members.setdefault(row["group_id"], {})
        if not row["record_id"] or row["record_id"] in group_members:
            raise ReviewRunError(f"{where}: blank or repeated record_id within a group")
        group_members[row["record_id"]] = values

    groups: dict[str, Group] = {}
    for number, row in enumerate(rows["groups.csv"], start=2):
        where = f"groups.csv line {number}"
        group_id = row["group_id"]
        if not group_id or group_id in groups:
            raise ReviewRunError(f"{where}: blank or repeated group_id")
        try:
            count = int(row["member_count"])
        except ValueError as exc:
            raise ReviewRunError(f"{where}: member_count is not an integer") from exc
        group_members = members.pop(group_id, {})
        if count != len(group_members):
            raise ReviewRunError(f"{where}: member_count does not match group_members.csv")
        groups[group_id] = Group(
            group_id=group_id, member_count=count,
            human_review_required=_boolean(row, "human_review_required", where),
            reasons=_strings(_json_cell(row, "review_reasons", list, where), "review_reasons", where),
            members=group_members)
    if members:
        raise ReviewRunError("group_members.csv refers to a group that is not in groups.csv")
    for candidate in candidates:
        if candidate.group_id and candidate.group_id not in groups:
            raise ReviewRunError(f"pair {candidate.pair_id} refers to a group that is not in groups.csv")

    links: list[ReviewLink] = []
    link_ids: set[str] = set()
    for number, row in enumerate(rows["review_links.csv"], start=2):
        where = f"review_links.csv line {number}"
        if not row["review_link_id"] or row["review_link_id"] in link_ids:
            raise ReviewRunError(f"{where}: blank or repeated review_link_id")
        link_ids.add(row["review_link_id"])
        pair_ids = _strings(_json_cell(row, "pair_result_ids", list, where), "pair_result_ids", where)
        if any(pair_id not in seen for pair_id in pair_ids):
            raise ReviewRunError(f"{where}: refers to a pair_result_id that is not in pair_details.csv")
        links.append(ReviewLink(
            review_link_id=row["review_link_id"], left_record_id=row["left_record_id"],
            right_record_id=row["right_record_id"], unverified=_boolean(row, "unverified", where),
            human_review_required=_boolean(row, "human_review_required", where),
            classifications=_strings(_json_cell(row, "classifications", list, where), "classifications", where),
            pair_result_ids=pair_ids,
            unverified_cross_pairs=tuple(_json_cell(row, "unverified_cross_pairs", list, where)),
            reasons=_strings(_json_cell(row, "reasons", list, where), "reasons", where)))

    return ReviewRun(directory=root, fingerprint=digest.hexdigest(), candidates=tuple(candidates), groups=groups,
                     review_links=tuple(links), metadata=_metadata(root, len(candidates)))


# --- candidate list ---------------------------------------------------------------------------------------

def review_state(status: str) -> str:
    """Collapse a candidate status into the filter groups Unreviewed / Reviewed / Deferred."""
    if status == UNREVIEWED:
        return "Unreviewed"
    if status == DEFERRED:
        return "Deferred"
    return "Reviewed"


def filter_candidates(candidates: Sequence[Candidate], statuses: Mapping[str, str], *,
                      classifications: Sequence[str] = (), review_states: Sequence[str] = (),
                      conflicts_only: bool = False) -> list[Candidate]:
    """Return the candidates matching every active filter; an empty selection means "all"."""
    selected = []
    for candidate in candidates:
        if classifications and candidate.classification not in classifications:
            continue
        if review_states and review_state(statuses.get(candidate.pair_id, UNREVIEWED)) not in review_states:
            continue
        if conflicts_only and not candidate.has_conflicts:
            continue
        selected.append(candidate)
    return selected


def neighbours(pair_ids: Sequence[str], current: str) -> tuple[str | None, str | None]:
    """Previous and next pair ID within ``pair_ids`` (None at the ends or when ``current`` is not listed)."""
    if current not in pair_ids:
        return None, None
    index = list(pair_ids).index(current)
    return (pair_ids[index - 1] if index > 0 else None,
            pair_ids[index + 1] if index + 1 < len(pair_ids) else None)


# --- evidence presentation (formatting only; no new matching logic) ----------------------------------------

def _text(value: Any) -> str:
    return "—" if value is None else str(value)


def _originals(values: Sequence[Any]) -> str:
    items = [f"{_text(v.get('field'))}: {_text(v.get('original'))}" for v in values if isinstance(v, dict)]
    return " | ".join(items) if items else "—"


def _normalised(values: Sequence[Any]) -> str:
    items = []
    for value in values:
        if not isinstance(value, dict):
            continue
        shown = _text(value.get("normalized"))
        if value.get("normalized") is None and value.get("reason"):
            shown += f" ({value['reason']})"
        items.append(shown)
    return " | ".join(items) if items else "—"


def evidence_rows(candidate: Candidate) -> list[dict[str, str]]:
    """One row per compared role from the report's ``comparison_evidence``."""
    rows = []
    for comparison in candidate.comparison_evidence:
        similarities = [f"{item['similarity']:.3f}" for item in comparison.get("similarity_evidence", [])
                        if isinstance(item, dict) and isinstance(item.get("similarity"), (int, float))]
        rows.append({
            "Role": comparison["role_path"],
            "Result": STATUS_LABELS[comparison["status"]],
            "Left (original)": _originals(comparison["left_values"]),
            "Left (normalised)": _normalised(comparison["left_values"]),
            "Right (original)": _originals(comparison["right_values"]),
            "Right (normalised)": _normalised(comparison["right_values"]),
            "Similarity": ", ".join(similarities) or "—",
            "Personal identity": "yes" if comparison.get("personal_identifier") else "no",
        })
    return rows


def conflict_rows(candidate: Candidate) -> list[dict[str, str]]:
    """Every recorded conflict, marking those the engine left unresolved."""
    ordered = list(candidate.conflicts) + [c for c in candidate.unresolved_personal_conflicts
                                           if c not in candidate.conflicts]
    return [{
        "Role": _text(conflict.get("role_path")),
        "Unresolved": "YES" if conflict in candidate.unresolved_personal_conflicts else "no",
        "Left (original)": _originals(conflict.get("left_values", [])),
        "Right (original)": _originals(conflict.get("right_values", [])),
        "Reason": _text(conflict.get("reason")),
    } for conflict in ordered]


def score_rows(candidate: Candidate) -> list[dict[str, str]]:
    roles = candidate.score_details.get("roles", [])
    return [{
        "Role": _text(role.get("role")), "Configured weight": _text(role.get("configured_weight")),
        "Available weight": _text(role.get("available_weight")), "Agreement": _text(role.get("agreement")),
        "Weighted points": _text(role.get("weighted_points")),
    } for role in roles if isinstance(role, dict)]


def record_value_rows(group: Group, candidate: Candidate) -> list[dict[str, str]]:
    """Side-by-side raw values for the two records, available only when the report lists them as group members."""
    left = group.members.get(candidate.left_record_id)
    right = group.members.get(candidate.right_record_id)
    if left is None or right is None:
        return []
    return [{"Field": field, "Left": _text(left.get(field)), "Right": _text(right.get(field))}
            for field in sorted(set(left) | set(right))]
