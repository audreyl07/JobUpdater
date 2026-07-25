"""
app/scheduler.py

Runs the JobUpdater scan pipeline on a recurring interval.

Design notes
------------
- BlockingScheduler, not BackgroundScheduler: this module is meant to be the
  main entrypoint of a long-lived process (`python -m app.scheduler`), run
  under a process manager (systemd/Task Scheduler/pm2/whatever). There's
  nothing else happening on the main thread, so there's no reason to burn a
  second thread on BackgroundScheduler just to immediately block on it anyway.
  If you're instead planning to embed this inside something that already has
  its own event loop or main thread (a Flask/FastAPI app, a Discord bot,
  etc.), swap this for BackgroundScheduler and drop the final
  `scheduler.start()` blocking call accordingly — say the word and I'll
  produce that variant instead.
- max_instances=1 + coalesce=True: if a scan overruns the interval, APScheduler
  will skip queuing a second overlapping run and will not "catch up" by firing
  a backlog of missed runs back-to-back — it just fires once for whatever the
  most recent trigger was.
- PLAYWRIGHT_BROWSERS_PATH: this must be set in *this* process's environment
  before Playwright is ever imported/launched inside the scan pipeline. Under
  a process manager, environment variables from an interactive shell's `.env`
  loading won't necessarily be inherited, so we load `.env` explicitly here
  too (not just in main.py) and fail fast if the var is missing rather than
  silently falling back to Playwright's default (and possibly wrong) browser
  cache location.
- Decoupling: this file does not know how to scrape, filter, persist, or
  notify. It only knows how to call `run_scan()` and log around it. All scan
  logic stays in main.py / app.*.
"""

from __future__ import annotations

import logging
import os
import sys
import time
from datetime import datetime, timezone

from dotenv import load_dotenv

# --- Ensure environment is loaded before anything else (esp. Playwright) ---
load_dotenv()

REQUIRED_ENV_VARS = ("PLAYWRIGHT_BROWSERS_PATH",)


def _validate_environment() -> None:
    missing = [name for name in REQUIRED_ENV_VARS if not os.environ.get(name)]
    if missing:
        raise RuntimeError(
            f"Missing required environment variable(s): {', '.join(missing)}. "
            "These must be set (e.g. in .env) before the scheduler starts, "
            "since APScheduler jobs run in-process and inherit this process's "
            "environment, not an interactive shell's."
        )


# --- Logging setup -----------------------------------------------------------
logger = logging.getLogger("jobupdater.scheduler")


def _configure_logging() -> None:
    if logger.handlers:
        return  # avoid duplicate handlers if this module is imported twice
    logger.setLevel(logging.INFO)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    logger.addHandler(handler)


# --- The actual job -----------------------------------------------------------
def scheduled_scan_job() -> None:
    """
    Wraps main.run_scan(args) with timing/logging/error containment.

    main.parse_args() needs a one-line tweak to accept an optional argv list:
    `def parse_args(argv=None): ... return parser.parse_args(argv)`. We call
    it with argv=[] so the scheduler always gets main.py's defaults
    (config/companies.yaml, config/filters.yaml, DATABASE_URL from env,
    page_size=20, timeout=30.0) regardless of how this process itself was
    launched -- it never reads this process's own sys.argv.

    If you want the scheduler to run with different defaults than the CLI
    (e.g. a larger page-size for unattended runs), build the Namespace here
    directly instead of going through parse_args([]), e.g.:
        argparse.Namespace(config=Path(...), filters=Path(...), database=...,
                            page_size=20, timeout=30.0)
    """
    from main import RepositoryError, parse_args, run_scan  # local import:
    # keeps Playwright/DB imports out of this module until a scan actually fires

    start = time.monotonic()
    started_at = datetime.now(timezone.utc)
    logger.info("Scan starting (triggered at %s)", started_at.isoformat())

    args = parse_args(argv=[])

    try:
        summary = run_scan(args)
    except RepositoryError:
        # run_scan() already logs the underlying DB error via logger.exception
        # before re-raising; here we just make sure it doesn't kill the process.
        logger.error("Scan aborted due to a database error; will retry next interval")
        return
    except Exception:
        # Catch-all for anything else (scraper/network/Playwright errors etc.)
        # that isn't a RepositoryError -- a scan failure should never take
        # down the scheduler process.
        logger.exception("Scan run failed unexpectedly; will retry next interval")
        return

    duration = time.monotonic() - start
    logger.info(
        "Scan finished in %.1fs — companies=%d found=%d accepted=%d added=%d "
        "existing=%d notified=%d",
        duration,
        summary.companies_scanned,
        summary.jobs_found,
        summary.jobs_accepted,
        summary.jobs_added,
        summary.jobs_existing,
        summary.notifications_sent,
    )


def build_scheduler():
    from apscheduler.schedulers.background import BackgroundScheduler  # noqa: F401
    from apscheduler.schedulers.blocking import BlockingScheduler
    from apscheduler.triggers.interval import IntervalTrigger

    interval_minutes = int(os.environ.get("SCAN_INTERVAL_MINUTES", "60"))
    if interval_minutes <= 0:
        raise ValueError(
            f"SCAN_INTERVAL_MINUTES must be a positive integer, got {interval_minutes!r}"
        )

    scheduler = BlockingScheduler(timezone="UTC")
    scheduler.add_job(
        scheduled_scan_job,
        trigger=IntervalTrigger(minutes=interval_minutes),
        id="jobupdater_scan",
        name="JobUpdater career-site scan",
        max_instances=1,   # never let two scans run concurrently
        coalesce=True,     # if we fell behind, fire once, not once-per-missed-tick
        misfire_grace_time=60,  # tolerate up to 60s of scheduler lag before treating as a misfire
        next_run_time=datetime.now(timezone.utc),  # run once immediately on startup, then on interval
    )
    logger.info("Scheduler configured: interval=%d minute(s)", interval_minutes)
    return scheduler


def main() -> None:
    _configure_logging()
    _validate_environment()

    scheduler = build_scheduler()
    logger.info("Starting scheduler (Ctrl+C or SIGTERM to stop)")
    try:
        scheduler.start()  # blocks until interrupted
    except (KeyboardInterrupt, SystemExit):
        logger.info("Shutdown requested, stopping scheduler")
        scheduler.shutdown(wait=True)


if __name__ == "__main__":
    main()