"""Bounded sync submissions, redacted job projections and local usage aggregates."""

from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from datetime import datetime, timedelta
import json
import re
import sqlite3

import duckdb

from src.common.stock_codes import is_a_share_bs_code, to_bs_code
from src.data_readiness import evaluate_data_readiness, get_starter_pack, get_starter_packs
from src.experience_readonly import market_reader
from src import history_backfill
from src.history_backfill import sync_clock
from src.workspace_contract import require
from src.history_sync import rebuild_historical_emotion
from src.job_logger import JOB_TYPE_LABELS, _METRIC_LABELS, checked_delta
from src.kline_engine import SingleStockGap, single_stock_window, sync_single_stock_recent_bars
from src.pipeline import PipelineOptions, PipelineReport, PipelineStepResult, VALID_HISTORY_MODES, quick_sync_options, run_single_day_refresh
from src.review_report import _valid_date
from src.storage.duckdb_core import is_history_busy
from src.sync_jobs import _lock_stores
from src.sync_meter import download_label, estimate_label, history_estimate, transfer_label
from src.trade_analytics import refresh_trade_round_trips

NAMES = dict(daily="每日盘后快同步", evening="晚间近 30 天回溯", deep="深度回溯 · 3 年底座", custom="自定义流水线",
             backfill="历史数据回补",
             waves="波段增量 30 日", full="全量波段重算", minutes="波段与剪枝 5 分钟",
             day="刷新单日盘后与归因", emotion="全量情绪重算", attribution="刷新交割单归因")
PAGES = dict(overview="行情总览", ladder="连板梯队", rotation="题材轮动", radar="龙头雷达", feedback="接力反馈",
             anomaly="异动扫描", space="异动空间", emotion="情绪周期", journal="简报与笔记", strategy="策略实验室",
             trades="交割单归因", library="精选题材库", sync="数据同步与任务", settings="使用频次与设置")
PRESETS = dict(daily=quick_sync_options(),
               evening=PipelineOptions(eod_days=3, history_mode="recent_n_days", concept_lookback_days=30,
                                       rebuild_waves=True, sync_5m=False),
               deep=PipelineOptions(eod_days=10, history_mode="full_market", concept_lookback_days=90,
                                    rebuild_waves=True, sync_5m=False, days_5m=90))
RANGES = dict(eod_days=range(1, 21), history_years=range(1, 6), history_lookback_days=(5, 7, 15, 30, 60, 90),
              concept_lookback_days=range(5, 181, 5), wave_incremental_days=range(10, 121, 10),
              days_5m=range(10, 181, 10))
STAGES = ["盘后行情与指数", "历史日线", "F10 多标签", "波段与龙头", "交割单归因"]


def _options(values):
    defaults = asdict(PipelineOptions())
    require(isinstance(values, dict) and values.keys() == defaults.keys())
    for name, default in defaults.items():
        v = values[name]
        require(type(v) is type(default))
        if name in RANGES:
            require(v in RANGES[name])
        elif name == "history_mode":
            require(v in VALID_HISTORY_MODES)
        elif name == "wave_mode":
            require(v in ("incremental", "full"))
        elif type(v) is not bool:
            require(v == default)
    o = PipelineOptions(**values)
    require(o.sync_eod or o.history_mode != "none" or o.sync_concepts or o.rebuild_waves or o.refresh_trades)
    # Batch sync never downloads intraday bars, including from stale clients.
    require(not o.sync_5m)
    return o


def _ready(api):
    return evaluate_data_readiness(db_path=api.market, history_db_path=api.history)


def _maintain(api, key, date, direct, cb):
    cb(NAMES[key], 0.3, "")
    warnings, metrics, ok = [], {}, True
    if key == "day":
        return run_single_day_refresh(date, db_path=api.market, history_db_path=api.history, bypass_proxy=direct)
    if key == "emotion":
        count = rebuild_historical_emotion(db_path=api.history)
        ok = count > 0
        summary = f"重算 {count} 个交易日"
    else:
        count = refresh_trade_round_trips(db_path=api.market, history_db_path=api.history)
        summary = f"刷新 {count} 笔交易回合"
    return PipelineReport([PipelineStepResult(NAMES[key], ok, summary, warnings, metrics)], warnings,
                          [] if ok else [summary])


def _stock_plan(api, code):
    require(isinstance(code, str) and re.fullmatch(r"[0-9]{6}", code) and
            is_a_share_bs_code(to_bs_code(code)), "unsupported_stock")
    api.check_write()
    require(not api.jobs.is_running(), "busy", 409)
    try:
        start, end = single_stock_window(code, api.history)
    except (OSError, ValueError, duckdb.Error):
        require(False, "stock_window_unavailable", 409)
    return dict(code=code, start=start, end=end)


def _submit_stock(api, args):
    require(set(args) == {"task", "code", "start", "end"})
    plan = _stock_plan(api, args["code"])
    require(all(plan[k] == args[k] for k in plan), "changed", 409)
    title = JOB_TYPE_LABELS["single_stock_kline"]

    def run(cb):
        cb(title, 0.2, "")
        try:
            api.check_write()
            count, last = sync_single_stock_recent_bars(
                plan["code"], db_path=api.history, expected_window=(plan["start"], plan["end"]))
        except SingleStockGap as gap:
            step = PipelineStepResult(title, False, str(gap), metrics={"missing_dates": gap.dates})
            return PipelineReport([step], errors=[str(gap)])
        except Exception:
            message = "单股日线操作未确认，请核对回查范围、行情和任务记录。"
            return PipelineReport([PipelineStepResult(title, False, message)], errors=[message])
        metrics = dict(bars_written=count, last_returned=last if count else "")
        summary = f"写入 {count} 行（含覆盖和标签更正）" if count else "未返回日线，未更新行情。"
        warnings = [] if count else [summary]
        return PipelineReport([PipelineStepResult(title, True, summary, warnings, metrics)], warnings)

    ok, job = api.jobs.submit_task(title, run, job_type="single_stock_kline",
                                   trigger_source="workspace_stock", params=plan)
    require(ok, "busy", 409)
    return dict(job=job.job_id)


def _submit(api, args):
    key, direct = args.get("task"), args.get("direct")
    if key == "stock":
        return _submit_stock(api, args)
    packs = {p.pack_id for p in get_starter_packs()}
    require(type(direct) is bool and isinstance(key, str) and (key in NAMES or key in packs))
    extra = {"day": {"date"}, "minutes": {"days"}, "custom": {"options"},
             "backfill": {"start", "end", "revision"}}.get(key, set())
    require(set(args) == {"task", "direct"} | extra)
    api.check_write()
    require(not api.jobs.is_running(), "busy", 409)
    source = "workspace_" + key
    if key == "backfill":
        start, end, revision = args["start"], args["end"], args["revision"]
        history_backfill.validate_range(start, end)
        require(isinstance(revision, str) and re.fullmatch("[0-9a-f]{64}", revision))
        require(api.backfill_preview == (start, end, direct, revision), "changed", 409)

        def run(cb):
            api.check_write()
            return history_backfill.run(api.market, api.history, start, end, direct, revision, cb)

        ok, job = api.jobs.submit_task(NAMES[key], run, job_type="pipeline", trigger_source=source,
                                       params=dict(start=start, end=end, bypass_proxy=direct, sync_5m=False))
        if ok:
            api.backfill_preview = None
    elif key in ("day", "emotion", "attribution"):
        day = args.get("date")
        if key == "day":
            require(isinstance(day, str) and _valid_date(day))
        if key == "emotion":
            require(_ready(api).metrics.daily_bars_count, "no_sample", 409)
        ok, job = api.jobs.submit_task(
            NAMES[key], lambda cb: _maintain(api, key, day, direct, cb), trigger_source=source,
            params={"trade_date": day} if day else {})
    else:
        kind = "pipeline"
        if key in packs:
            pack = get_starter_pack(key)
            title, options = pack.job_title, pack.options
        elif key in PRESETS:
            title, options = NAMES[key], replace(PRESETS[key])
        elif key == "custom":
            title, options = NAMES[key], _options(args["options"])
        else:
            n = args.get("days", 30)
            require(type(n) is int and n in RANGES["days_5m"])
            kind, title = "stage4", NAMES[key]
            options = PipelineOptions(sync_eod=False, sync_concepts=False, refresh_trades=False, rebuild_waves=True,
                                      wave_mode="full" if key == "full" else "incremental",
                                      sync_5m=key == "minutes", days_5m=n, wave_incremental_days=max(30, n))
        if options.rebuild_waves and not options.sync_concepts:
            require(_ready(api).metrics.active_concepts, "no_sample", 409)
        target = {}
        if key == "daily" or (key == "custom" and options == quick_sync_options()):
            clock = sync_clock()
            require(clock["daily_ready"], "daily_unavailable", 409)
            target["target_date"] = clock["today"]
        ok, job = api.jobs.submit_pipeline(title, options, bypass_proxy=direct, job_type=kind,
                                           trigger_source=source, **target)
    require(ok, "busy", 409)
    return dict(job=job.job_id)


def _text(val, pattern):
    return val if isinstance(val, str) and re.fullmatch(pattern, val) else ""


def _stage(stage):
    match = re.match(r"([1-5])\.", str(stage))
    if match:
        return STAGES[int(match[1]) - 1]
    return stage if stage in NAMES.values() or stage in ("交易日历", JOB_TYPE_LABELS["single_stock_kline"]) else "任务步骤"


def _mismatched_dates(step):
    days = set()
    for warning in step.get("warnings", []):
        match = re.match(r"^([0-9]{8}): 东财接口返回的是 [0-9]{8} 的数据", str(warning))
        if match and _valid_date(match[1]):
            days.add(match[1])
    return sorted(days)


def _step_issue(step, metrics, mismatched=None):
    """Whitelist actionable diagnoses, including for logs predating structured reasons."""
    if metrics.get("blocked_by") == "history":
        return "history_blocked", []
    if metrics.get("blocked_by") == "concepts":
        return "concepts_blocked", []
    issue = metrics.get("preflight_issue")
    if issue in ("preflight_failed", "history_busy", "later_data", "backfill_unavailable",
                 "backfill_changed", "backfill_calendar", "backfill_range", "backfill_no_sessions",
                 "backfill_empty", "busy"):
        return issue, []
    if is_history_busy(str(step.get("summary", ""))):
        return "history_busy", []
    if not step.get("ok") and str(step.get("stage", "")).startswith("3."):
        return "f10_incomplete", []
    missing = [d for d in metrics.get("missing_dates", []) if _valid_date(d)]
    if metrics.get("stopped_early") is True:
        return "source_unavailable", missing
    if missing:
        return "history_gap", missing
    mismatched = _mismatched_dates(step) if mismatched is None else mismatched
    failed = [d for d in metrics.get("failed_dates", []) if _valid_date(d)]
    if mismatched:
        return "date_mismatch", sorted(set(mismatched).union(failed))
    if metrics.get("failed_dates"):
        return "eod_incomplete", failed
    if metrics.get("qfq_incomplete") is True:
        return "qfq_incomplete", []
    if metrics.get("index_incomplete") is True:
        return "index_incomplete", []
    if not step.get("ok") and metrics.get("history_mode") in ("full_market", "recent_n_days", "smart_gap"):
        return "history_incomplete", []
    return "", []


def _job(record):
    # Historical records can contain third-party errors, URLs and personal details.
    # Rebuild a projection using only controlled labels, dates, counts and status.
    source = str(record.get("trigger_source", "")).removeprefix("workspace_")
    labels = {**NAMES, **{p.pack_id: p.title for p in get_starter_packs()}}
    title = labels.get(source, JOB_TYPE_LABELS.get(record["job_type"], "本地任务"))
    if source == "backfill":
        params = record.get("params") or {}
        if isinstance(params, dict):
            start, end = (_text(params.get(key), r"[0-9]{8}") for key in ("start", "end"))
            if start and end and _valid_date(start) and _valid_date(end) and start <= end:
                title += f" · {start} 至 {end}"
    checked = checked_delta(record["db_delta"])
    changes = checked.get("changes", {})
    unknown = checked.get("unavailable", [])
    unavailable = [v for k, v in _METRIC_LABELS.items() if k in unknown]
    steps, delta = [], []
    has_writes = False
    for key, label in _METRIC_LABELS.items():
        if key in changes:
            vals = [changes[key].get(k) for k in ("before", "after")]
            delta.append([label, *[v if type(v) is int else _text(v, r"\d{8}") for v in vals]])
    for step in record["steps"]:
        metrics = step.get("metrics") or {}
        dates = [d for d in metrics.get("synced_dates", []) if _text(d, r"\d{8}")]
        writes = ("bars_written", "rebuilt_days", "f10_new_stocks", "index_rows", "qfq_stocks")
        has_writes |= bool(dates) or any(type(metrics.get(k)) is int and metrics[k] > 0 for k in writes)
        skipped = (step.get("ok") is True and not dates and not any(metrics.get(k) for k in writes)
                   and bool(metrics.get("skipped_dates") or metrics.get("strategy_tier") in
                            ("skipped_intraday", "up_to_date")))
        if step.get("ok") is True and not dates and not any(metrics.get(k) for k in writes):
            skipped |= (metrics.get("history_mode") == "today_tx" and metrics.get("bars_written") == 0
                        or metrics.get("trips_refreshed") == 0
                        or not metrics and str(step.get("summary", "")).startswith((
                            "当前无交割单成交记录，已跳过", "暂无待打标股票", "DuckDB 历史底座尚未初始化，已跳过")))
        mismatched = _mismatched_dates(step)
        issue, missing = _step_issue(step, metrics, mismatched)
        steps.append(dict(stage=_stage(step.get("stage")), ok=step.get("ok") is True,
                          index_incomplete=metrics.get("index_incomplete") is True, mismatched_dates=mismatched,
                          qfq_incomplete=metrics.get("qfq_incomplete") is True,
                          issue=issue, missing=missing, transfer=transfer_label(metrics),
                          skipped=skipped or issue in {"history_blocked", "concepts_blocked"},
                          dates=dates, seconds=float(step.get("elapsed_sec", 0)), warnings=len(step.get("warnings", []))))
        if source == "stock" and record["job_type"] == "single_stock_kline" and step.get("ok") is True:
            count, last = metrics.get("bars_written"), metrics.get("last_returned")
            if type(count) is int and (count == 0 or count > 0 and _valid_date(last)):
                steps[-1]["daily_write"] = dict(rows=count, through=last if count else "")
    # A failed after-snapshot can produce zero counts. Never label a drop as a write.
    has_writes |= any(type(a) is int and type(b) is int and 0 <= a < b for _, a, b in delta)
    extra = record.get("extra") or {}
    return dict(audit_failed=extra.get("audit_failed") is True,
                awaiting_terminal=extra.get("awaiting_terminal") is True,
                id=_text(record["job_id"], r"[a-f0-9]{8,32}"), title=title, steps=steps, delta=delta,
                download=download_label(step.get("metrics") for step in record["steps"]),
                partial_write=record["status"] == "failed" and has_writes, unavailable=unavailable,
                started=_text(record["started_at"], r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d"),
                status=_text(record["status"], "failed|completed|running"), seconds=float(record["elapsed_sec"]),
                warnings=len(record["warnings"]), errors=len(record["errors"]))


def project_job(record):
    """Common bounded history/export projection, including partial legacy rows."""
    try:
        job = _job(record)
        json.dumps(job, allow_nan=False)
        return dict(job, partial=False)
    except (TypeError, ValueError, KeyError, OverflowError, AttributeError):
        return dict(_job(dict(record, steps=[], db_delta={}, elapsed_sec=0)), partial=True)


def _latest(api):
    snap = api.jobs.get_latest_snapshot()
    if not snap:
        return None
    report = snap.report or PipelineReport()
    return dict(**_job({**vars(snap), **asdict(report)}), progress=round(snap.progress * 100),
                stage=_stage(snap.stage))


@contextmanager
def _table_reader(api, table):
    with market_reader(api.market) as db:
        if db is None or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone():
            yield None
        else:
            yield db


def _read(conn, query, args):
    return [] if conn is None else [dict(r) for r in conn.execute(query, args)]


def _history(api, args):
    require(set(args) == {"kind", "status", "limit"})
    kind, status, limit = args["kind"], args["status"], args["limit"]
    require(kind in ("", *JOB_TYPE_LABELS) and status in ("", "completed", "failed") and limit in (20, 50, 100))
    with _table_reader(api, "sync_job_logs") as db:
        rows = _read(db, """
            SELECT job_id,job_type,trigger_source,status,started_at,elapsed_sec,steps_json,
                   warnings_json,errors_json,db_delta_json,extra_json,params_json FROM sync_job_logs
            WHERE (?='' OR job_type=?) AND (?='' OR status=?)
            ORDER BY started_at DESC,rowid DESC LIMIT ?
        """, (kind, kind, status, status, limit))
    jobs = []
    for row in rows:
        partial = False
        if row["trigger_source"] == "workspace_backfill":
            try:
                row["params"] = json.loads(row["params_json"])
            except (TypeError, ValueError, RecursionError):
                partial = True
        for key in ("steps", "warnings", "errors", "db_delta", "extra"):
            expected = dict if key in ("db_delta", "extra") else list
            try:
                row[key] = json.loads(row[key + "_json"])
                if not isinstance(row[key], expected):
                    raise ValueError
            except (TypeError, ValueError, RecursionError):
                partial = True
                row[key] = expected()
        job = project_job(row)
        job["partial"] |= partial
        jobs.append(job)
    return jobs


def _usage(api, days):
    require(days in (7, 14, 30, 90))
    today = datetime.now().date()
    limits = (str(today - timedelta(days=days - 1)), str(today))
    view = " FROM ui_usage_events WHERE event_date BETWEEN ? AND ?"
    with _table_reader(api, "ui_usage_events") as db:
        pages = _read(db, """
            SELECT page_name AS page,sum(action_name='page_view') AS views,
                   sum(action_name!='page_view') AS actions,count(DISTINCT event_date) AS days,max(event_time) AS recent
            """ + view + " GROUP BY page_name ORDER BY count(*) DESC,recent DESC", limits)
        actions = _read(db, """
            SELECT page_name AS page,action_name AS action,count(*) AS n,max(event_time) AS recent
            """ + view + """ AND action_name!='page_view' GROUP BY page_name,action_name
            ORDER BY n DESC,recent DESC LIMIT 25""", limits)
        totals = _read(db, "SELECT count(*) AS total,count(DISTINCT event_date) AS active" + view, limits)
    cfg = api.config
    target = "/".join(_text(v, r"[a-zA-Z0-9_.-]{1,50}") for v in (cfg.git_remote_name, cfg.git_default_branch))
    return dict(pages=pages, actions=actions, direct=cfg.bypass_proxy, configured=cfg.config_loaded,
                webhook=bool(cfg.webhook_url), target=target, **(totals[0] if totals else dict(total=0, active=0)))


def _record(api, page, action):
    if not api.market.is_file():
        return False
    try:
        api.check_write()
        with closing(sqlite3.connect(api.market.as_uri() + "?mode=rw", uri=True, timeout=0.2)) as conn, conn:
            now = datetime.now()
            conn.execute("""INSERT INTO ui_usage_events(event_time,event_date,page_name,action_name)
                            VALUES(?,?,?,?)""", (now.isoformat(" ", "seconds"), str(now.date()), PAGES[page], action))
        return True
    except Exception:
        # Telemetry is best effort and cannot change the business receipt.
        return False


def sync(api, action, args):
    if action == "sync-backfill-plan":
        require(set(args) == {"start", "end", "direct"})
        api.check_write()
        require(not api.jobs.is_running(), "busy", 409)
        plan, checked = history_backfill.plan(api.market, api.history, **args)
        api.backfill_preview = None
        if checked.holes or plan["snapshots"] or plan["rollups"]:
            api.backfill_preview = (plan["start"], plan["end"], plan["direct"], plan["revision"])
        return plan
    if action == "sync-stock-plan":
        require(set(args) == {"code"})
        return _stock_plan(api, args["code"])
    if action == "sync-launch":
        return _submit(api, args)
    if action == "sync-history":
        return _history(api, args)
    if action == "usage":
        require(set(args) == {"days"})
        return _usage(api, args["days"])
    if action == "usage-view":
        require(set(args) == {"page"} and isinstance(args["page"], str) and args["page"] in PAGES)
        return dict(recorded=_record(api, args["page"], "page_view"))
    if action == "usage-clear":
        require(args.get("confirm") is True and len(args) == 1)
        api.check_write()
        require(api.market.is_file(), "no_sample", 409)
        with _lock_stores(api.market), closing(sqlite3.connect(api.market.as_uri() + "?mode=rw", uri=True)) as conn, conn:
            return dict(count=conn.execute("DELETE FROM ui_usage_events").rowcount)
    require(not args)
    if action == "sync-current":
        return dict(latest=_latest(api))
    r = _ready(api)
    stocks = r.metrics.stock_meta_count
    windows = [*RANGES["history_lookback_days"], *(y * 250 for y in RANGES["history_years"])]
    return dict(metrics=asdict(r.metrics), gap=asdict(r.gap_status), direct=api.config.bypass_proxy,
                clock=sync_clock(),
                estimates={str(days): estimate_label(stocks, days) for days in windows},
                packs=[dict(key=p.pack_id, title=p.title, eta=p.eta_label, includes=p.includes,
                            estimate=history_estimate(stocks, p.options.history_mode, p.options.history_lookback_days,
                                                      p.options.history_years))
                       for p in get_starter_packs()], cold=r.is_cold_start, recommended=r.recommended_pack_id,
                presets={k: asdict(v) for k, v in PRESETS.items()}, labels=NAMES, kinds=JOB_TYPE_LABELS)
