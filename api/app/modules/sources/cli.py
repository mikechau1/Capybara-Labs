"""Ingestion command. Card M2-04 owns this file.

    python -m app.modules.sources.cli --source finance-docs
    python -m app.modules.sources.cli --all
    python -m app.modules.sources.cli --all --full    # ignore stored cursors, fetch everything

Prints one summary line per source. Exits 0 if every source ingested (or was skipped because it
was already being synced), 1 if any failed. The scheduler service (card M4-10, scheduler.py)
does the same as --all on a schedule; the Sources page's "Sync now" runs one source.
"""

import argparse
import sys

from app.config import get_settings
from app.modules.sources import pipeline
from app.shared.logs import configure_logging


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ingest company data sources.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--source", help="name of one registered source")
    group.add_argument("--all", action="store_true", help="every registered source")
    parser.add_argument(
        "--full",
        action="store_true",
        help="ignore the stored cursor and fetch every item again (labels are re-derived for all)",
    )
    args = parser.parse_args(argv)
    configure_logging(get_settings().log_level)

    if args.all:
        reports = pipeline.run_all(full=args.full)
        if not reports:
            print("No sources registered. Run: python -m app.modules.sources.seed")
        for report in reports:
            print(report.summary(), file=sys.stdout if report.ok else sys.stderr)
        return 0 if all(report.ok for report in reports) else 1

    try:
        report = pipeline.run_ingest(args.source, full=args.full)
    except Exception as exc:  # noqa: BLE001 - one line for the operator; details are in the logs
        print(f"{args.source}: failed: {pipeline.safe_error(exc)}", file=sys.stderr)
        return 1
    print(report.summary())
    return 0


if __name__ == "__main__":
    sys.exit(main())
