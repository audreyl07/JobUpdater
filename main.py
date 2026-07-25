from __future__ import annotations

import argparse
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv() # loads .env from project root before anything else runs

from app.config.loader import ConfigLoader
from app.database import (
    CompanyRepository,
    DatabaseSessionManager,
    JobRepository,
    NotificationLogRepository,
    ScanHistoryRepository,
)
from app.database.exceptions import RepositoryError
from app.filters.engine import FilterEngine
from app.filters.loader import FilterConfigLoader
from app.notifications.discord import DiscordProvider
from app.notifications.exceptions import DiscordNotificationError
from app.notifications.models import Notification
from app.scanners.manager import ScannerManager
from app.scanners.workday import WorkdayScanner
from app.utils.logger import get_logger


logger = get_logger(__name__)

MAX_EMBEDS_PER_MESSAGE = 10


@dataclass(slots=True)
class ScanSummary:
    """Result of a single scan run — used by both the CLI and (later) the scheduler."""

    companies_scanned: int
    jobs_found: int
    jobs_accepted: int
    jobs_added: int
    jobs_existing: int
    notifications_sent: int
    filtered_jobs: list


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments. Pass argv=[] explicitly (e.g. from the scheduler)
    to force defaults regardless of the current process's sys.argv."""
    parser = argparse.ArgumentParser(description="Run Career Monitor scanners.")

    parser.add_argument("--config", type=Path, default=Path("config/companies.yaml"))
    parser.add_argument("--filters", type=Path, default=Path("config/filters.yaml"))
    parser.add_argument(
        "--database",
        type=str,
        default=os.environ.get("DATABASE_URL", "sqlite:///career_monitor.db"),
    )
    parser.add_argument("--page-size", type=int, default=20)
    parser.add_argument("--timeout", type=float, default=30.0)

    return parser.parse_args(argv)



def _build_notification(record, *, company_name: str, kind: str) -> Notification:
    """Build a provider-agnostic Notification for a new or changed job."""
    location = record.location or "Unknown (Workday does not reliably report location)"

    metadata = {
        "Company": company_name,
        "Location": location,
    }
    if record.employment_type:
        metadata["Employment Type"] = record.employment_type
    if record.remote is not None:
        metadata["Remote"] = "Yes" if record.remote else "No"

    if kind == "new":
        message = "New posting found."
    else:
        message = "Existing posting changed since last scan."

    return Notification(
        title=record.title,
        message=message,
        url=record.url,
        metadata=metadata,
    )


def _send_pending_notifications(
    pending: list[tuple[Notification, str, int]],
    *,
    notification_log_repo: NotificationLogRepository,
    discord_provider: DiscordProvider,
) -> int:
    """
    Send notifications in chunks, marking each chunk as sent only after
    it succeeds — so a failure partway through doesn't cause duplicate
    resends of postings that already went out.
    """
    sent_count = 0

    for start in range(0, len(pending), MAX_EMBEDS_PER_MESSAGE):
        chunk = pending[start : start + MAX_EMBEDS_PER_MESSAGE]

        try:
            discord_provider.send_batch([notification for notification, _, _ in chunk])
        except DiscordNotificationError:
            logger.exception(
                "discord_send_failed",
                extra={"chunk_size": len(chunk), "already_sent": sent_count},
            )
            # Stop here — don't attempt later chunks out of order, but keep
            # whatever succeeded so far. A Discord outage never blocks the scan.
            break

        for _, key, job_record_id in chunk:
            notification_log_repo.mark_sent(key, job_id=job_record_id)
        sent_count += len(chunk)

    return sent_count


def run_scan(args: argparse.Namespace) -> ScanSummary:
    """Run one full scan: scrape, filter, persist, and notify. No printing —
    the CLI entrypoint handles output; a scheduler can call this directly."""

    config = ConfigLoader().load(args.config)
    filter_config = FilterConfigLoader().load(args.filters)

    database = DatabaseSessionManager(args.database)
    database.create_tables()
    logger.info("Database initialized")

    scanner_factories = {
        "workday": lambda company: WorkdayScanner(
            company_name=company.name,
            base_url=company.url,
            page_size=args.page_size,
            timeout=args.timeout,
        )
    }
    manager = ScannerManager(scanner_factories)

    jobs = manager.run(config)
    filtered_jobs = FilterEngine.from_config(filter_config).filter_jobs(jobs)

    logger.info(
        "Filtering complete",
        extra={"found": len(jobs), "accepted": len(filtered_jobs)},
    )

    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL")
    discord_provider = DiscordProvider(webhook_url=webhook_url) if webhook_url else None
    if discord_provider is None:
        logger.warning("discord_not_configured", extra={"detail": "DISCORD_WEBHOOK_URL not set"})

    added = 0
    existing = 0
    notifications_sent = 0

    try:
        with database.session_scope() as session:
            company_repository = CompanyRepository(session)
            job_repository = JobRepository(session)
            history_repository = ScanHistoryRepository(session)
            notification_log_repo = NotificationLogRepository(session)

            company_ids: dict[str, int] = {}
            for company in config.companies:
                result = company_repository.get_or_create(
                    name=company.name, careers_url=company.url, scanner=company.scanner
                )
                company_ids[company.name] = result.record.id

            session.flush()

            pending_notifications: list[tuple[Notification, str, int]] = []

            for job in filtered_jobs:
                company_id = company_ids.get(job.company)
                if company_id is None:
                    logger.warning(
                        "job_skipped_unknown_company",
                        extra={"company": job.company, "job_id": job.job_id},
                    )
                    continue

                result = job_repository.save(job, company_id=company_id)

                if result.is_new:
                    added += 1
                    key = f"new_job:{result.record.id}"
                    if not notification_log_repo.is_sent(key):
                        pending_notifications.append(
                            (_build_notification(result.record, company_name=job.company, kind="new"), key, result.record.id)
                        )
                else:
                    existing += 1
                    if result.is_changed:
                        key = f"content_change:{result.record.id}:{result.record.content_hash}"
                        if not notification_log_repo.is_sent(key):
                            pending_notifications.append(
                                (_build_notification(result.record, company_name=job.company, kind="changed"), key, result.record.id)
                            )

            for company in config.companies:
                company_id = company_ids[company.name]
                history_repository.add(
                    type(
                        "ScanHistory",
                        (),
                        {
                            "company_id": company_id,
                            "jobs_found": len(jobs),
                            "jobs_added": added,
                            "jobs_updated": existing,
                            "jobs_removed": 0,
                            "status": "completed",
                        },
                    )()
                )

            if pending_notifications and discord_provider is not None:
                notifications_sent = _send_pending_notifications(
                    pending_notifications,
                    notification_log_repo=notification_log_repo,
                    discord_provider=discord_provider,
                )

    except RepositoryError:
        logger.exception("Database save failed")
        raise

    return ScanSummary(
        companies_scanned=len(config.companies),
        jobs_found=len(jobs),
        jobs_accepted=len(filtered_jobs),
        jobs_added=added,
        jobs_existing=existing,
        notifications_sent=notifications_sent,
        filtered_jobs=filtered_jobs,
    )


def main() -> int:
    args = parse_args()

    try:
        summary = run_scan(args)
    except RepositoryError:
        return 1

    print()
    print("============================")
    print("Career Monitor")
    print("============================")
    print(f"Companies scanned : {summary.companies_scanned}")
    print(f"Jobs found        : {summary.jobs_found}")
    print(f"Jobs accepted     : {summary.jobs_accepted}")
    print(f"Jobs added        : {summary.jobs_added}")
    print(f"Jobs existing     : {summary.jobs_existing}")
    print(f"Notifications sent: {summary.notifications_sent}")
    print()

    for job in summary.filtered_jobs:
        print(job.title)
        if job.url:
            print(f"  {job.url}")
        print()

    logger.info(
        "Completed scan: companies=%s found=%s accepted=%s added=%s existing=%s notified=%s",
        summary.companies_scanned,
        summary.jobs_found,
        summary.jobs_accepted,
        summary.jobs_added,
        summary.jobs_existing,
        summary.notifications_sent,
    )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())