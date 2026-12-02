"""Runs ingestion on a schedule. Card M4-10 owns this file.

    python -m app.modules.sources.scheduler

The Compose `scheduler` service runs this. It ingests every registered source (the same as
`python -m app.modules.sources.cli --all`), waits, and goes again, every SYNC_INTERVAL_SECONDS
(default 300) from the start of one run to the start of the next. A run that takes longer than
the interval is followed straight away by the next one; two runs never overlap.

- One failing source doesn't stop the others; its error is stored on the source and shown on
  the Sources page.
- A source already being synced (someone pressed "Sync now") is skipped this time round. The
  source lock in the pipeline means two runs of one source can never interleave.
- If a whole run fails (the database is down, say), it is logged and tried again next time.
- Stopping the container (SIGTERM) stops at once. A run cut short keeps every item it had
  committed, and its source shows "the last sync stopped before finishing" until the next run.
"""

import logging
import signal
import sys
import time
from collections.abc import Callable

from app.config import get_settings
from app.modules.sources import pipeline
from app.shared.logs import configure_logging

log = logging.getLogger(__name__)


def run_once(run_all: Callable[[], list[pipeline.IngestReport]] = pipeline.run_all) -> None:
    """One scheduled run. Never raises, so the schedule keeps going whatever happens."""
    try:
        reports = run_all()
    except Exception as exc:  # noqa: BLE001 - logged; the next run tries again
        log.error("scheduled ingest failed", extra={"error": pipeline.safe_error(exc)})
        return
    for report in reports:
        if report.ok:
            log.info(report.summary())
        else:
            log.warning(report.summary())


def run_forever(
    interval: float,
    *,
    run: Callable[[], None] = run_once,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    runs: int | None = None,
) -> None:
    """Call `run` every `interval` seconds, start to start. `runs` stops it early (tests)."""
    done = 0
    while runs is None or done < runs:
        started = clock()
        run()
        done += 1
        if runs is not None and done >= runs:
            break
        sleep(max(0.0, interval - (clock() - started)))


def _stop(signum: int, frame: object) -> None:
    # PID 1 in a container ignores SIGTERM unless it handles it, so without this
    # `docker compose stop` would wait 10 s and then kill the process anyway.
    sys.exit(0)


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    # httpx logs every Discord request at INFO: about 20 lines a run, every few minutes, which
    # buries the one summary line per source. Its warnings still come through; LOG_LEVEL=DEBUG
    # shows every request again.
    if settings.log_level != "DEBUG":
        logging.getLogger("httpx").setLevel(logging.WARNING)
    signal.signal(signal.SIGTERM, _stop)
    log.info("scheduler started", extra={"interval_seconds": settings.sync_interval_seconds})
    run_forever(settings.sync_interval_seconds)


if __name__ == "__main__":
    main()
