"""Launch the local review screen: ``python -m zoho_dedupe.review --report DIR [--output DIR]``.

The run and the decision journal are validated before the server starts, and the server is bound to
127.0.0.1 only.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .run import ReviewRunError, load_review_run
from .store import DecisionStore, ReviewStoreError

HOST = "127.0.0.1"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m zoho_dedupe.review",
        description="Local human-review screen for duplicate candidates. Review only: it never contacts the CRM "
                    "and cannot merge. Serves on 127.0.0.1 only.")
    parser.add_argument("--report", required=True, type=Path,
                        help="directory written by the matching pipeline (pair_details.csv, groups.csv, ...)")
    parser.add_argument("--output", type=Path,
                        help="private directory for this run's decisions (default: output/review_<run fingerprint>)")
    parser.add_argument("--port", type=int, default=8501)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        run = load_review_run(args.report)
        output = args.output or Path("output") / f"review_{run.fingerprint[:12]}"
        store = DecisionStore(run, output)
    except (ReviewRunError, ReviewStoreError) as exc:
        print(f"Cannot start the review: {exc}", file=sys.stderr)
        return 2
    print(f"Reviewing {len(run.candidates)} candidate pair(s) from {args.report} (run {run.fingerprint[:12]}).")
    print(f"Decisions are saved to {store.journal_path}")
    print(f"Open http://{HOST}:{args.port}  (Ctrl+C to stop)")

    os.environ["ZOHO_DEDUPE_REVIEW_REPORT"] = str(args.report)
    os.environ["ZOHO_DEDUPE_REVIEW_OUTPUT"] = str(output)
    from streamlit.web import cli

    cli.main(args=["run", str(Path(__file__).with_name("app.py")),
                   "--server.address", HOST, "--server.port", str(args.port), "--server.headless", "true",
                   "--browser.gatherUsageStats", "false", "--server.fileWatcherType", "none",
                   "--logger.level", "warning"],
             prog_name="streamlit")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
