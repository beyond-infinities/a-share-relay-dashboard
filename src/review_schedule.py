"""Trading-day selection and checked receipts for the local post-close runner."""
from datetime import datetime, timedelta, timezone
import time

from src.config import LocalConfig
from src.quick_sync import _result, submit_quick_sync
from src.review_report import _valid_date
from src.sync_jobs import SyncJobManager

CST = timezone(timedelta(hours=8))
STAGES = ["eod", "history", "concepts", "attribution"]


def due_dates(start: str, calendar: list[str], now: datetime) -> list[str]:
    if not _valid_date(start) or now.tzinfo is None:
        raise ValueError("invalid_start")
    local = now.astimezone(CST)
    end = (local.date() - timedelta(days=int((local.hour, local.minute) < (15, 35)))).strftime("%Y%m%d")
    if start > end:
        return []
    # Absence at the calendar's right edge cannot establish a holiday.
    if (not calendar or not all(map(_valid_date, calendar)) or calendar != sorted(set(calendar))
            or calendar[0] > start or calendar[-1] < end):
        raise ValueError("calendar_unverified")
    return [d for d in calendar if start <= d <= end]


def sync_day(cfg: LocalConfig, day: str) -> dict:
    manager = SyncJobManager(db_path=cfg.market_db_path, history_db_path=cfg.history_db_path,
                             log_dir=cfg.log_dir, persist=True, restore_history=False)
    ok, submitted = submit_quick_sync(manager, bypass_proxy=cfg.bypass_proxy, target_date=day)
    if not ok:
        return {"job_status": "not_started"}
    while manager.is_running():
        time.sleep(0.1)
    job = manager.get_latest_snapshot()
    if not job or job.job_id != submitted.job_id:
        raise RuntimeError("unverified_job")
    return _result(day, job)


def verified(day: str, result: dict) -> bool:
    steps = result.get("steps", [])
    if (result.get("target_date") != day or not result.get("job_id") or result.get("missing") != []
            or "audit_failed" in result["warnings"] or [s["stage"] for s in steps] != STAGES
            or not all(s["ok"] for s in steps[:3])):
        return False
    # A failed refresh of local trade attribution must not erase market evidence.
    return (result["job_status"] == "completed" if steps[-1]["ok"] else
            result["job_status"] in ("completed", "failed") and "attribution_failed" in result["warnings"])
