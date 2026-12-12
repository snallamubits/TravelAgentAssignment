"""
worker.py - Standalone background price checker (APScheduler).

Runs independently of the Streamlit UI, so checks continue while the browser is
closed. Start it with start_worker.bat or register it in Windows Task Scheduler
(see README.md).

    python worker.py            # run forever on the configured interval
    python worker.py --once     # one search cycle, then exit (handy for Task Scheduler "repeat" triggers)

Every 30 s the worker:
  * writes a heartbeat to SQLite (the UI shows "Worker running")
  * picks up "Ask worker to run now" requests from the UI
  * re-reads the configured check interval and reschedules if it changed
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import threading
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from typing import Any, Callable

import database as db
import notifier
import scraper

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(BASE_DIR, "logs")
LOCK_PATH = os.path.join(BASE_DIR, "data", "worker.lock")

log = logging.getLogger("worker")
_cycle_lock = threading.Lock()


def setup_logging() -> None:
    os.makedirs(LOG_DIR, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fh = RotatingFileHandler(os.path.join(LOG_DIR, "worker.log"), maxBytes=2_000_000, backupCount=5,
                             encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if sys.stdout is not None:  # pythonw.exe (silent Task Scheduler mode) has no console
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        root.addHandler(sh)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)


# --------------------------------------------------------------------------- #
# One search cycle (shared by the worker AND the UI's "Run Search Now")
# --------------------------------------------------------------------------- #
def execute_search_cycle(source: str,
                         cfg: dict[str, Any] | None = None,
                         progress: Callable[[int, int, str], None] | None = None,
                         send_alerts: bool = True) -> dict[str, Any]:
    """Search -> store price history -> e-mail new (non-duplicate) deals."""
    if not _cycle_lock.acquire(blocking=False):
        return {"status": "busy", "message": "A search is already running in this process."}
    run_id = None
    try:
        cfg = cfg or db.get_config()
        run_id = db.start_run(source)
        db.set_status("current_run", {"run_id": run_id, "source": source,
                                      "started": datetime.now().isoformat(timespec="seconds")})
        log.info("Run #%d (%s) started: %d queries planned", run_id, source, len(scraper.build_plan(cfg)))

        outcome = scraper.run_search(cfg, progress=progress)
        db.record_itineraries(run_id, (it.to_record() for it in outcome.itineraries))

        deals = outcome.deals
        new_deals = [d for d in deals if not db.already_alerted(d.fare_hash)]
        alerts_sent, alert_msg = 0, ""
        if new_deals and send_alerts and cfg.get("alerts_enabled", True):
            if notifier.smtp_configured():
                try:
                    notifier.send_deal_alert(new_deals, cfg)
                    for d in new_deals:
                        db.mark_alerted(d.fare_hash, f"{d.origin}->{d.destination} {d.currency} {d.price:,.0f}")
                    alerts_sent = len(new_deals)
                except Exception as exc:  # noqa: BLE001
                    alert_msg = f"Email failed: {exc}"
                    log.error(alert_msg)
            else:
                alert_msg = "SMTP not configured - deals stored but no e-mail sent"
                log.warning(alert_msg)

        if outcome.blocked:
            status = "blocked"
        else:
            status = "ok" if outcome.queries and len(outcome.errors) < outcome.queries else "error"
        msg_parts = [alert_msg] + outcome.errors[:10]
        db.finish_run(run_id, status, outcome.queries, len(outcome.itineraries), len(deals), alerts_sent,
                      " | ".join(p for p in msg_parts if p))
        db.set_status("last_run", {"run_id": run_id, "source": source, "status": status,
                                   "finished": datetime.now().isoformat(timespec="seconds"),
                                   "queries": outcome.queries, "flights": len(outcome.itineraries),
                                   "deals": len(deals), "new_deals": len(new_deals), "alerts_sent": alerts_sent,
                                   "errors": len(outcome.errors)})
        log.info("Run #%d done: %d queries, %d flights, %d deals (%d new), %d alerted, %d errors",
                 run_id, outcome.queries, len(outcome.itineraries), len(deals), len(new_deals),
                 alerts_sent, len(outcome.errors))
        return {"status": status, "run_id": run_id, "queries": outcome.queries,
                "flights": len(outcome.itineraries), "deals": len(deals), "new_deals": len(new_deals),
                "alerts_sent": alerts_sent, "errors": outcome.errors, "alert_message": alert_msg}
    except Exception as exc:  # noqa: BLE001
        log.exception("Search cycle failed")
        if run_id:
            db.finish_run(run_id, "error", message=str(exc))
        db.set_status("last_error", {"time": datetime.now().isoformat(timespec="seconds"), "error": str(exc)})
        return {"status": "error", "run_id": run_id, "message": str(exc)}
    finally:
        db.set_status("current_run", None)
        _cycle_lock.release()


# --------------------------------------------------------------------------- #
# Single-instance lock (Windows + POSIX)
# --------------------------------------------------------------------------- #
class SingleInstance:
    def __init__(self, path: str):
        self.path = path
        self.fh = None

    def acquire(self) -> bool:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.fh = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False


# --------------------------------------------------------------------------- #
# Scheduler
# --------------------------------------------------------------------------- #
def main() -> int:
    parser = argparse.ArgumentParser(description="Flight Deal Tracker background worker")
    parser.add_argument("--once", action="store_true", help="run one search cycle and exit")
    args = parser.parse_args()

    setup_logging()
    db.init_db()

    if args.once:
        result = execute_search_cycle("scheduled")
        log.info("Single run result: %s", {k: v for k, v in result.items() if k != "errors"})
        return 0 if result.get("status") in ("ok", "busy") else 1

    lock = SingleInstance(LOCK_PATH)
    if not lock.acquire():
        log.error("Another worker instance is already running - exiting.")
        return 2

    from apscheduler.schedulers.blocking import BlockingScheduler
    from apscheduler.triggers.interval import IntervalTrigger

    scheduler = BlockingScheduler(job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 3600})
    state = {"interval": float(db.get_config().get("check_interval_hours", 6))}

    def scheduled_job() -> None:
        execute_search_cycle("scheduled")

    def manual_job() -> None:
        execute_search_cycle("manual-worker")

    def heartbeat() -> None:
        try:
            job = scheduler.get_job("price_check")
            nxt = job.next_run_time.isoformat(timespec="seconds") if job and job.next_run_time else None
            db.set_status("heartbeat", {"pid": os.getpid(), "time": datetime.now().isoformat(timespec="seconds"),
                                        "next_run": nxt, "interval_hours": state["interval"]})
            if db.pop_worker_run_request():
                log.info("Manual run requested from UI")
                scheduler.add_job(manual_job, id="manual_run", replace_existing=True)
            new_interval = float(db.get_config().get("check_interval_hours", 6))
            if abs(new_interval - state["interval"]) > 1e-6 and new_interval > 0:
                log.info("Check interval changed %.2fh -> %.2fh; rescheduling", state["interval"], new_interval)
                state["interval"] = new_interval
                scheduler.reschedule_job("price_check", trigger=IntervalTrigger(hours=new_interval))
        except Exception:  # noqa: BLE001
            log.exception("Heartbeat failed")

    scheduler.add_job(scheduled_job, IntervalTrigger(hours=state["interval"]), id="price_check",
                      next_run_time=datetime.now() + timedelta(seconds=20))
    scheduler.add_job(heartbeat, IntervalTrigger(seconds=30), id="heartbeat", next_run_time=datetime.now())

    log.info("Worker started (pid %d). Checking every %.2f h. DB: %s", os.getpid(), state["interval"], db.DB_PATH)
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        log.info("Worker stopping")
    finally:
        db.set_status("heartbeat", None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
