"""Shared sidebar submission and one-shot, explicitly authorized quick-sync CLI."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import json
import os
import sys
import time

from src.config import DEFAULT_CONFIG_PATH, LocalConfig, load_local_config
from src.pipeline import CALENDAR_UNAVAILABLE, TARGET_NOT_IN_CALENDAR, quick_sync_options
from src.sync_jobs import SyncJobManager, SyncJobSnapshot
from src.sync_meter import aggregate_traffic
from src.sync_target import check_target_date


def submit_quick_sync(
    manager: SyncJobManager, *, bypass_proxy: bool, target_date: str | None = None,
) -> tuple[bool, SyncJobSnapshot | str]:
    return manager.submit_pipeline(
        "⚡ 每日盘后快同步", quick_sync_options(), bypass_proxy=bypass_proxy,
        job_type="pipeline", trigger_source="sidebar_quick_sync" if target_date is None else "skill_quick_sync",
        target_date=target_date,
    )


def _checked_config() -> LocalConfig:
    cfg = load_local_config()
    override = os.environ.get("ASHARE_CONFIG_PATH", "").strip()
    if not cfg.config_loaded:
        if override:
            raise ValueError("指定的本机配置未加载")
        try:
            DEFAULT_CONFIG_PATH.lstat()
        except FileNotFoundError:
            pass
        else:
            raise ValueError("已有本机配置未加载")
    for blocked in cfg.forbidden_legacy_paths:
        forbidden = (cfg.repo_root / blocked).resolve()
        if any(p.resolve().is_relative_to(forbidden) for p in (
            cfg.market_db_path, cfg.history_db_path, cfg.data_dir, cfg.log_dir,
        )):
            raise ValueError("写入位置与本机禁止回写目录冲突")
    return cfg


def coverage_gaps(day: str, snapshot: dict, bars: dict, daily: dict) -> list[str]:
    """Same minimum market evidence for the job receipt and a later draft-only resume."""
    missing = []
    if snapshot.get("date") != day or not snapshot.get("snapshot"):
        missing.append("daily_summary")
    if not snapshot.get("sh_index"):
        missing.append("sh_index")
    if snapshot.get("missing_benchmarks") != []:
        missing.append("benchmarks")
    if bars.get("date") != day or not bars.get("covered"):
        missing.append("daily_bars")
    if daily.get("date") != day or not daily.get("daily_rows"):
        missing.append("concept_daily")
    return missing


def _result(day: str, job: SyncJobSnapshot) -> dict:
    """Only expose stage facts and known reason codes, never raw exceptions or trade details."""
    report = job.report
    result = dict(target_date=day, job_id=job.job_id, job_status=job.status, imported_trades=False,
                  steps=[], missing=[], warnings=[])
    missing, warnings = result["missing"], result["warnings"]
    if report and (totals := aggregate_traffic(step.metrics for step in report.steps)):
        result["downloads"] = totals
    if job.extra.get("audit_failed"):
        warnings.append("audit_failed")
    if not report or len(report.steps) != 4:
        missing.append("pipeline")
        if report and CALENDAR_UNAVAILABLE in report.errors:
            warnings.append("calendar_unavailable")
        elif report and TARGET_NOT_IN_CALENDAR in report.errors:
            warnings.append("date_not_in_calendar")
        return result

    for key, step in zip(("eod", "history", "concepts", "attribution"), report.steps):
        result["steps"].append(dict(stage=key, ok=step.ok, warning_count=len(step.warnings), metrics=step.metrics))
        if not step.ok or step.warnings:
            warnings.append(key + ("_failed" if not step.ok else "_warning"))
    eod, history, concepts, trades = (s.metrics for s in report.steps)
    snapshot = eod.get("target_eod", {})
    bars = history.get("target_history", {})
    daily = concepts.get("target_concepts", {})
    if day not in eod.get("synced_dates", []):
        missing.append("eod_refresh")
    missing.extend(coverage_gaps(day, snapshot, bars, daily))
    if not snapshot.get("qfq_rows"):
        warnings.append("no_target_qfq")
    if history.get("history_target_date") != day or history.get("strategy_tier") == "skipped_intraday":
        missing.append("history_target")
    if history.get("needs_manual_backfill"):
        warnings.append("manual_backfill")
    if report.steps[-1].ok and not trades.get("trips_refreshed"):
        warnings.append("no_local_trips")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="按指定交易日执行一次侧栏快同步", allow_abbrev=False)
    parser.add_argument("--date", required=True, metavar="YYYYMMDD")
    parser.add_argument("--sync", required=True, action="store_true", help="已获授权联网并写入本机双库")
    args = parser.parse_args(argv)
    try:
        check_target_date(args.date)
    except ValueError:
        parser.error("请提供已收盘的有效日期 YYYYMMDD")
    try:
        cfg = _checked_config()
    except (OSError, RuntimeError, ValueError):
        print("本机配置或禁止回写路径检查失败，未同步。", file=sys.stderr)
        return 1
    manager = SyncJobManager(db_path=cfg.market_db_path, history_db_path=cfg.history_db_path,
                             log_dir=cfg.log_dir, persist=True, restore_history=False)
    # Some data providers print their own progress. Keep stdout machine-readable.
    with redirect_stdout(sys.stderr):
        ok, submitted = submit_quick_sync(manager, bypass_proxy=cfg.bypass_proxy, target_date=args.date)
        while ok and manager.is_running():
            time.sleep(0.05)
    if not ok:
        print(json.dumps(dict(target_date=args.date, job_status="not_started", reason=submitted)))
        return 1
    job = manager.get_latest_snapshot()
    if not job or job.job_id != submitted.job_id:
        print("无法核实本次任务结果。", file=sys.stderr)
        return 1
    result = _result(args.date, job)
    print(json.dumps(result, allow_nan=False))
    return int(job.status != "completed" or bool(result["missing"]) or job.extra.get("audit_failed", False))


if __name__ == "__main__":
    raise SystemExit(main())
