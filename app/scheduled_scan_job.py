# quick manual test — run from a separate script or a REPL
import os
os.environ["SCAN_INTERVAL_MINUTES"] = "1"
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", "E:\\playwright-browsers")

from app import scheduler as sched

def fake_job():
    sched.logger.info("fake scan ran")

sched.scheduled_scan_job = fake_job
sched.main()