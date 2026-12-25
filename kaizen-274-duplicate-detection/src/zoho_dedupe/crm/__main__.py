"""Read-only CRM duplicate review: fetch Leads (default 20, at most 2,000) and write the standard reports.

Usage: ``python -m zoho_dedupe.crm --output DIR [--config FILE] [--limit N] [--group]
[--provenance | --provenance-only]``

``--provenance`` also writes ``provenance.csv`` (CRM id, Created_Time and a
content fingerprint, never used for matching). ``--provenance-only`` writes just
that file and skips matching and the duplicate-review reports.

Credentials come only from environment variables (see ``ZohoSettings.from_env``).
The reports contain the Lead field values needed for human review, so they hold
personal data and are written with owner-only permissions. Terminal output is
limited to counts, paths and a log of the HTTP requests that were sent.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import urllib.parse
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path

from ..candidate_matching import generate_candidates
from ..classification import classify_candidate_pair
from ..config import load_config
from ..grouping import group_classified_pairs
from ..reporting import (
    CSV_REPORT_FILENAMES,
    build_report,
    export_csv_report,
    report_to_json,
)
from ..resource_limits import EXIT_CODE_RESOURCE_LIMIT, ResourceLimitError
from ..scoring import score_candidate_pair
from ..secure_output import csv_safe_row, open_private_text
from . import (
    FINGERPRINT_COLUMN,
    PROVENANCE_FIELDS,
    CrmError,
    ZohoSettings,
    fetch_leads_dataset,
)
from .client import MAX_TOTAL_RECORDS
from .transport import HttpRequest, HttpResponse, Transport, urllib_transport

DEFAULT_LIMIT = 20
_JSON_REPORT_FILENAME = "report.json"
PROVENANCE_FILENAME = "provenance.csv"


def _write_provenance(path: Path, provenance) -> None:
    """One row per fetched Lead: CRM id, provenance fields, content fingerprint."""
    columns = ["record_id", *PROVENANCE_FIELDS, FINGERPRINT_COLUMN]
    with open_private_text(path, exclusive=True, newline="") as file:
        writer = csv.writer(file)
        writer.writerow(columns)
        for record_id in sorted(provenance):
            entry = provenance[record_id]
            writer.writerow(
                csv_safe_row([record_id, *(entry.get(c) or "" for c in columns[1:])])
            )


def _provenance_summary(provenance) -> dict[str, object]:
    """Counts only: Created_Time range and per-day counts, no Lead values."""
    stamps, unparseable = [], 0
    for entry in provenance.values():
        value = entry.get("Created_Time")
        try:
            stamps.append(datetime.fromisoformat(value))
        except (TypeError, ValueError):
            unparseable += 1
    days = Counter(stamp.date().isoformat() for stamp in stamps)
    return {
        "rows": len(provenance),
        "distinct_content_fingerprints": len(
            {e[FINGERPRINT_COLUMN] for e in provenance.values()}
        ),
        "created_time_min": min(stamps).isoformat() if stamps else None,
        "created_time_max": max(stamps).isoformat() if stamps else None,
        "created_time_missing_or_unparseable": unparseable,
        "created_per_day": dict(sorted(days.items())),
    }


def _write_private_json(path: Path, text: str) -> None:
    with open_private_text(path, exclusive=True, newline="\n") as file:
        file.write(text)
        file.write("\n")
    path.chmod(0o600)


def main(
    argv: Sequence[str] | None = None,
    *,
    transport: Transport | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        description=(
            f"Fetch Leads (read-only; default {DEFAULT_LIMIT}, at most "
            f"{MAX_TOTAL_RECORDS}) and write duplicate-review reports."
        )
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--config", type=Path, default=Path("config.example.json"))
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"Number of Leads to fetch, 1 to {MAX_TOTAL_RECORDS} "
        f"(default {DEFAULT_LIMIT})",
    )
    parser.add_argument(
        "--group", action="store_true", help="Add conservative group proposals"
    )
    parser.add_argument(
        "--provenance",
        action="store_true",
        help="Also request Created_Time and write provenance.csv (CRM id, "
        "Created_Time, content fingerprint). Never used for matching.",
    )
    parser.add_argument(
        "--provenance-only",
        action="store_true",
        help="Fetch and write provenance.csv only: no matching and no "
        "duplicate-review reports (implies --provenance).",
    )
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= MAX_TOTAL_RECORDS:
        parser.error(f"--limit must be between 1 and {MAX_TOTAL_RECORDS}")
    if args.provenance_only and args.group:
        parser.error("--group cannot be combined with --provenance-only")
    with_provenance = args.provenance or args.provenance_only

    # Refuse to overwrite before any CRM request is made.
    names = [] if args.provenance_only else [_JSON_REPORT_FILENAME, *CSV_REPORT_FILENAMES]
    if with_provenance:
        names.append(PROVENANCE_FILENAME)
    targets = [args.output / name for name in names]
    existing = [str(path) for path in targets if path.exists()]
    if existing:
        print("Refusing to overwrite existing report files: " + ", ".join(existing),
              file=sys.stderr)
        return 1

    config = load_config(args.config)
    settings = ZohoSettings.from_env(env)

    sent: list[dict[str, object]] = []
    inner = transport or urllib_transport()

    def logged(request: HttpRequest) -> HttpResponse:
        response = inner(request)
        parts = urllib.parse.urlsplit(request.url)
        sent.append({"method": request.method, "host": parts.netloc,
                     "path": parts.path, "status": response.status})
        return response

    try:
        fetched = fetch_leads_dataset(
            config, settings, limit=args.limit, transport=logged,
            provenance_fields=PROVENANCE_FIELDS if with_provenance else (),
        )
    except CrmError as exc:
        print(f"Retrieval failed ({type(exc).__name__}): {exc}", file=sys.stderr)
        return 1

    dataset = fetched.dataset
    output_existed = args.output.exists()
    args.output.mkdir(parents=True, exist_ok=True)
    args.output.chmod(0o700)
    written: list[Path] = []
    json_path: Path | None = None
    csv_paths: tuple[Path, ...] = ()
    candidates: tuple = ()
    results: tuple = ()
    report = None
    if not args.provenance_only:
        try:
            candidates = generate_candidates(dataset, config)
        except ResourceLimitError as error:
            # Fail closed: no reports, no provenance file, and no empty directory left behind.
            if not output_existed:
                try:
                    args.output.rmdir()
                except OSError:
                    pass
            print(f"Analysis aborted (no reports written): {error}", file=sys.stderr)
            return EXIT_CODE_RESOURCE_LIMIT
        results = tuple(
            classify_candidate_pair(
                candidate, score_candidate_pair(candidate, config), config.thresholds
            )
            for candidate in candidates
        )
        grouping = (
            group_classified_pairs([r.record_id for r in dataset.records], results)
            if args.group
            else None
        )
        report = build_report(dataset, results, grouping=grouping)
        json_path = args.output / _JSON_REPORT_FILENAME
        _write_private_json(json_path, report_to_json(report))
        csv_paths = export_csv_report(report, args.output)
        written = [json_path, *csv_paths]
    if with_provenance:
        provenance_path = args.output / PROVENANCE_FILENAME
        _write_provenance(provenance_path, fetched.provenance)
        written.append(provenance_path)
    for path in written:
        path.chmod(0o600)

    # Safety net: credentials must never end up in a report file.
    secrets = (settings.client_id, settings.client_secret, settings.refresh_token)
    leaked = [
        path.name
        for path in written
        if any(secret in path.read_text(encoding="utf-8") for secret in secrets)
    ]
    if leaked:
        for path in written:
            path.unlink()
        print("Report discarded: credentials found in " + ", ".join(leaked),
              file=sys.stderr)
        return 1

    api_host = settings.api_host
    output: dict[str, object] = {
        "records_retrieved": fetched.fetched_count,
        "records_in_dataset": len(dataset.records),
        "records_skipped": len(fetched.skipped_record_ids),
        "record_ids_all_strings": all(isinstance(r.record_id, str) for r in dataset.records),
        "limit": args.limit,
        # True means the org may hold more Leads than were fetched.
        "limit_reached": fetched.fetched_count >= args.limit,
        "granted_scope": fetched.granted_scope,
        "api_host": fetched.api_host,
        "crm_requests": sent,
        "crm_write_requests": sum(
            1 for r in sent if r["host"] == api_host and r["method"] != "GET"
        ),
        "report_files": [str(p) for p in written],
        "contains_personal_data": not args.provenance_only,
    }
    if report is not None:
        output.update(
            candidate_pairs=len(candidates),
            classification_counts=report["summary"]["classification_counts"],
            human_review_pairs=sum(r.human_review_required for r in results),
        )
    if with_provenance:
        output["provenance"] = _provenance_summary(fetched.provenance)
    print(json.dumps(output, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
