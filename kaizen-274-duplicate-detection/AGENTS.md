# Agent guide

## Purpose

This Python project detects and reviews possible duplicate Zoho CRM Leads from
CSV data. It normalizes configured fields, proposes candidate pairs, scores
and classifies them, and writes reports for human review. Group proposals are
conservative. Primary-record selection is never automatic.

## Start here

- Read `README.md` for setup, usage, architecture, and limitations.
- Read `MERGE_EXECUTION_RUNBOOK.md` before changing or discussing the controlled
  merge workflow.
- Run commands from this project directory, the one containing `pyproject.toml`.
  It may be nested inside a larger repository.

## Development

- Requires Python 3.11 or newer.
- Install development and review dependencies with
  `python -m pip install -e ".[dev,review]"`.
- Run focused tests for changed behavior, then the full offline suite with
  `python -m pytest`.
- Tests use synthetic fixtures under `tests/fixtures/`. `sample_data/` is
  optional demonstration data.

## Safety boundaries

- Do not add CRM exports, credentials, tokens, MCP configuration, or generated
  reports to the project. Keep real CRM data and local configuration outside
  shared folders.
- Do not make live CRM or MCP calls, or execute a merge, unless the user
  explicitly requests the operation and its required approvals are in place.
- The Python package's merge workflows prepare and validate offline artifacts;
  they do not themselves call MCP tools or execute merges. Preserve that
  boundary unless the user explicitly requests a scoped change.
