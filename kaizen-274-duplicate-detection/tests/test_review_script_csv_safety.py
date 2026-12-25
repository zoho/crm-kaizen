from __future__ import annotations

import ast
import csv
import importlib.util
import io
import sys
from pathlib import Path

import pytest

from zoho_dedupe.secure_output import csv_safe, csv_safe_mapping, csv_safe_row

ROOT = Path(__file__).parents[1]
SAFE_HELPERS = {"csv_safe", "csv_safe_row", "csv_safe_mapping"}

# Script -> minimum number of row-writing calls that must go through a csv_safe helper.
SCRIPTS = {
    "output/phase15_clean_evaluation/make_evaluation.py": 2,
    "output/phase17_human_validation/make_queue.py": 1,
    "output/phase18_human_labels/make_labels.py": 2,
    "output/phase19_human_validation_probable/make_queue.py": 2,
    "output/phase20_consolidated_labels/make_labels.py": 1,
}

QUEUE_COLUMNS = [
    "pair_id", "left_record_id", "right_record_id", "classification", "score", "evidence_coverage",
    "left_First_Name", "left_Company", "left_Email", "left_Phone", "left_Mobile",
    "right_First_Name", "right_Company", "right_Email", "right_Phone", "right_Mobile",
    "matching_roles", "human_decision", "reviewer_comments",
]


def _script(relative: str) -> Path:
    path = ROOT / relative
    if not path.exists():
        pytest.skip(f"{relative} is not present (output/ is not part of a fresh checkout)")
    return path


def _calls_helper(node: ast.AST) -> bool:
    return any(
        isinstance(child, ast.Call)
        and isinstance(child.func, ast.Name)
        and child.func.id in SAFE_HELPERS
        for child in ast.walk(node)
    )


def _is_header(argument: ast.AST) -> bool:
    """A header row: a literal list of strings, or the `cols` list of column names."""
    if isinstance(argument, ast.Name):
        return argument.id == "cols"
    return isinstance(argument, ast.List) and all(
        isinstance(item, ast.Constant) and isinstance(item.value, str) for item in argument.elts
    )


# --- every CSV write in the scripts goes through the shared helpers -----------------

@pytest.mark.parametrize("relative", sorted(SCRIPTS))
def test_every_row_write_is_wrapped_by_a_shared_csv_safe_helper(relative: str) -> None:
    tree = ast.parse(_script(relative).read_text(encoding="utf-8"))

    imports_helper = any(
        isinstance(node, ast.ImportFrom)
        and node.module == "zoho_dedupe.secure_output"
        and {alias.name for alias in node.names} & SAFE_HELPERS
        for node in ast.walk(tree)
    )
    writes = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"writerow", "writerows"}
    ]
    unsafe = [
        node.lineno for node in writes
        if not _calls_helper(node.args[0]) and not _is_header(node.args[0])
    ]
    safe = [node for node in writes if _calls_helper(node.args[0])]

    assert imports_helper, "the script must reuse zoho_dedupe.secure_output"
    assert not unsafe, f"row writes without csv_safe at lines {unsafe}"
    assert len(safe) >= SCRIPTS[relative]


@pytest.mark.parametrize("relative", sorted(SCRIPTS))
def test_scripts_do_not_define_their_own_escaping(relative: str) -> None:
    source = _script(relative).read_text(encoding="utf-8")

    assert "def csv_safe" not in source and "def _escape" not in source
    assert source.count("zoho_dedupe.secure_output") == 1


@pytest.mark.parametrize("relative", sorted(SCRIPTS))
def test_scripts_still_import_and_expose_the_helpers(relative: str) -> None:
    path = _script(relative)
    previous_limit = csv.field_size_limit()
    try:
        spec = importlib.util.spec_from_file_location("review_script_under_test", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules.pop("review_script_under_test", None)
        spec.loader.exec_module(module)  # top-level only; main() is guarded by __name__
    finally:
        csv.field_size_limit(previous_limit)
        sys.modules.pop("review_script_under_test", None)

    assert any(hasattr(module, name) for name in SAFE_HELPERS)
    assert callable(module.main)


# --- behaviour of the export boundary on queue-shaped rows --------------------------

def _queue_row(**overrides) -> dict[str, str]:
    row = {
        "pair_id": "pair-result-000001", "left_record_id": "1234567890123456789",
        "right_record_id": "1234567890123456790", "classification": "EXACT_DUPLICATE",
        "score": "100.0", "evidence_coverage": "96.0",
        "left_First_Name": "Ana", "left_Company": "Example Works", "left_Email": "ana@example.test",
        "left_Phone": "+1 415 555 0101", "left_Mobile": "",
        "right_First_Name": "Ana", "right_Company": "EXAMPLE WORKS", "right_Email": "ANA@EXAMPLE.TEST",
        "right_Phone": "+91-80-4567-8901", "right_Mobile": "080 4567 8901",
        "matching_roles": '["email", "name"]', "human_decision": "", "reviewer_comments": "",
    }
    row.update(overrides)
    return row


def _round_trip(rows: list[dict[str, str]], transform) -> list[dict[str, str]]:
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=QUEUE_COLUMNS)
    writer.writeheader()
    writer.writerows(transform(row) for row in rows)
    return list(csv.DictReader(io.StringIO(buffer.getvalue(), newline="")))


def test_phone_numbers_starting_with_plus_are_escaped_and_recoverable() -> None:
    original = [_queue_row()]

    [written] = _round_trip(original, csv_safe_mapping)

    assert written["left_Phone"] == "'+1 415 555 0101"
    assert written["right_Phone"] == "'+91-80-4567-8901"
    assert written["left_Phone"][1:] == original[0]["left_Phone"]
    assert written["right_Mobile"] == "080 4567 8901"  # national format: no trigger, unchanged


@pytest.mark.parametrize(
    "value",
    ["=HYPERLINK(\"http://x.invalid\")", "-cmd", "@SUM(1)", "+1", "  =x", "\t=x", "\r=x", "\n+x",
     "\u00a0=x", "\u200b@x", "\ufeff-x", "＝x"],
)
def test_formula_like_and_prefixed_values_in_text_columns_are_neutralised(value: str) -> None:
    [written] = _round_trip(
        [_queue_row(left_Company=value, left_First_Name=value, reviewer_comments=value)], csv_safe_mapping
    )

    for column in ("left_Company", "left_First_Name", "reviewer_comments"):
        assert written[column] == "'" + value


def test_ordinary_values_ids_json_cells_and_blank_decisions_are_unchanged() -> None:
    original = _queue_row(left_Company="Smith-Jones & Co", left_Email="a-b@example.test",
                          reviewer_comments="Looks like the same person")

    [written] = _round_trip([original], csv_safe_mapping)

    for column in ("pair_id", "left_record_id", "right_record_id", "classification", "score",
                   "evidence_coverage", "left_First_Name", "left_Company", "left_Email",
                   "matching_roles", "human_decision", "reviewer_comments", "right_Email"):
        assert written[column] == original[column], column


def test_original_rows_are_not_modified_by_the_export() -> None:
    rows = [_queue_row(), _queue_row(left_Company="=cmd")]
    snapshot = [dict(row) for row in rows]

    _round_trip(rows, csv_safe_mapping)

    assert rows == snapshot  # the in-memory data keeps the original values


def test_rewriting_an_already_escaped_queue_does_not_double_escape() -> None:
    # make_labels.py reads a queue back and writes a completed copy, so escaping must be idempotent.
    first = _round_trip([_queue_row(left_Company="=cmd")], csv_safe_mapping)
    second = _round_trip(first, csv_safe_mapping)

    assert first == second
    assert second[0]["left_Phone"] == "'+1 415 555 0101"
    assert second[0]["left_Company"] == "'=cmd"


def test_list_rows_use_the_same_rules() -> None:
    row = ["pair-result-000001", "=x", "", "+91 80 4567 8901", 12, -3.5]

    assert csv_safe_row(row) == ["pair-result-000001", "'=x", "", "'+91 80 4567 8901", 12, -3.5]
    assert csv_safe("") == ""
