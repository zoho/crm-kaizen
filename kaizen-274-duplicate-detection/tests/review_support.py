"""Synthetic review-run fixtures built by the real matching pipeline (engine unchanged)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from zoho_dedupe.pipeline import run_pipeline

ROOT = Path(__file__).parents[1]
FIXTURE = ROOT / "tests" / "fixtures" / "leads_synthetic.csv"
CONFIG = ROOT / "config.example.json"

# What the pipeline produces for the synthetic leads (see tests/test_pipeline.py): seven candidate pairs.
EXACT = "pair-result-000001"
EXACT_WITH_FUZZY_NAME = "pair-result-000002"
EXACT_WITH_CONFLICT = "pair-result-000004"
POSSIBLE_UNRESOLVED = "pair-result-000005"
PROBABLE = "pair-result-000007"
PAIR_COUNT = 7


@pytest.fixture(scope="session")
def review_template_run(tmp_path_factory: pytest.TempPathFactory) -> Path:
    directory = tmp_path_factory.mktemp("review_template") / "report"
    run_pipeline(FIXTURE, CONFIG, directory, include_grouping=True)
    return directory


@pytest.fixture
def report_dir(review_template_run: Path, tmp_path: Path) -> Path:
    """A private, writable copy of the synthetic report set for one test."""
    target = tmp_path / "report"
    shutil.copytree(review_template_run, target)
    return target
