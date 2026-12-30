"""Local strategy controls. Only server-held results may be saved or notified."""

from __future__ import annotations

from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timedelta
import json
import secrets
import sqlite3
from urllib.parse import urlsplit

from src.data_readiness import evaluate_data_readiness
from src.workspace_contract import WorkspaceError, require
from src.notifier import format_probe_markdown, send_webhook_notification
from src.research_evidence import describe, saved_summary
from src import research_events, research_runs
from src.review_report import _valid_date
from src.storage.sqlite_strategy import probe_is_current, save_strategy_run, store_probe
from src.strategies import STRATEGY_REGISTRY
from src.strategy_engine import ENGINE_VERSION, BacktestConfig, load_strategy_tags, run_backtest, run_eod_probe
from src.sync_jobs import _lock_stores

OPTIONS = {"start_date", "end_date", "entry_mode", "exit_mode", "hold_days", "max_positions",
           "max_open_gap_pct", "keep_holding_if_zt"}


def _limits(api):
    report = evaluate_data_readiness(db_path=api.market, history_db_path=api.history)
    m, hint = report.metrics, report.get_hint("strategy")
    enabled = bool(hint and hint.status in ("partial", "ready") and m.history_db_exists
                   and m.rebuilt_emotion_days >= 5 and m.daily_bars_bulk_days
                   and _valid_date(m.daily_bars_min_date) and _valid_date(m.daily_bars_max_date))
    start, end = m.daily_bars_min_date, m.daily_bars_max_date
    default = max(start, (datetime.strptime(end, "%Y%m%d") - timedelta(days=365)).strftime("%Y%m%d")) if enabled else ""
    return dict(enabled=enabled, hint=hint.title if hint else "", start=start, end=end, default=default,
                stocks=m.daily_bar_stock_count, bars=m.daily_bars_count, days=m.rebuilt_emotion_days)


def _records(path, ids=()):
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='strategy_runs'").fetchone():
            return []
        query = """
            SELECT run_id,strategy_name,start_date,end_date,created_at,total_return_pct,win_rate,
                   profit_factor,max_drawdown_pct,trade_count,params_json,equity_curve_json
            FROM strategy_runs
        """
        if ids:
            # Use the same 20-record window without reading every other run's payload.
            query += " WHERE run_id IN (SELECT run_id FROM strategy_runs ORDER BY created_at DESC,rowid DESC LIMIT 20)"
            query += " AND run_id IN (" + ",".join("?" for _ in ids) + ")"
        else:
            query += " ORDER BY created_at DESC,rowid DESC LIMIT 20"
        return [dict(row) for row in conn.execute(query, ids)]


def _runs(path):
    rows = _records(path)
    for row in rows:
        data = research_runs.read_archive(row)
        row.pop("equity_curve_json")
        row["params_json"] = research_runs.display_params(row["params_json"])
        row["evidence_label"] = saved_summary(row["params_json"])
        row["comparable"] = data is not None
        row["metric_display"] = research_runs.metric_display(data["replay"] if data else None)
        if data:
            row["open_positions"] = data["replay"]["open_positions"]
            row["event_count"] = data["replay"].get("events", {}).get("count")
    return rows


def _archives(path, *ids):
    require(all(isinstance(key, str) and key for key in ids) and len(set(ids)) == len(ids))
    records = {r["run_id"]: r for r in _records(path, ids)}
    require(all(key in records for key in ids), "changed", 409)
    archives = [research_runs.read_archive(records[key]) for key in ids]
    require(all(archives), "invalid_archive", 409)
    return archives


def _events(api, args):
    source = set(args) - {"code", "day", "offset"}
    require(source in ({"token"}, {"run_id"}))
    code, day, offset = args.get("code", ""), args.get("day", ""), args.get("offset", 0)
    require(research_events.valid_filter(code, day))
    require(type(offset) is int and offset >= 0 and offset % research_events.PAGE_SIZE == 0)
    if "token" in args:
        current = api.last_test
        require(current and args["token"] == current[0], "changed", 409)
        trace = current[1].replay
    else:
        archived, = _archives(api.market, args["run_id"])
        trace = archived["replay"]
    if "events" not in trace:
        return dict(recorded=False)
    page = research_events.unpack(trace, code=code, day=day, offset=offset)
    require(page is not None, "invalid_archive", 409)
    return dict(recorded=True, **page)


def _table(api, frame, columns, *, day=None):
    if frame.empty:
        return []
    tags = load_strategy_tags(frame, day, history_db_path=api.history)
    items = json.loads(frame.filter(items=columns).to_json(orient="records"))
    for item, labels in zip(items, tags, strict=True):
        item["tags"] = labels
    return items


def _model(args):
    require(isinstance(args["name"], str) and args["name"] in STRATEGY_REGISTRY)
    strategy, params = STRATEGY_REGISTRY[args["name"]], args["params"]
    require(research_runs.valid_parameters(strategy, params))
    return strategy, params


def _checked_payload(data):
    # Validate transport before replacing a usable result or committing a signal.
    json.dumps(data, ensure_ascii=False, allow_nan=False, sort_keys=True).encode("utf-8")
    return data


def _backtest(api, args, limits):
    baseline = None
    if set(args) == {"run_id"}:
        baseline, = _archives(api.market, args["run_id"])
        settings = research_runs.replay_settings(baseline, limits["start"], limits["end"])
        require(settings, "invalid_archive", 409)
        model, params, cfg = settings
        config = {key: getattr(cfg, key) for key in OPTIONS}
    else:
        require(set(args) == {"name", "params", "config"})
        model, params = _model(args)
        config = args["config"]
        require(isinstance(config, dict) and set(config) == OPTIONS)
        cfg = BacktestConfig(**config)
        require(research_runs.valid_config(cfg, limits["start"], limits["end"]))
    result = run_backtest(model, params, cfg, history_db_path=api.history)
    if result.equity_curve.empty:
        raise WorkspaceError("no_sample", 409, evidence_note=describe(result.evidence))
    token = secrets.token_hex(16)
    comparison = research_runs.compare(baseline, result.saved_params()) if baseline else None
    report = dict(token=token, title=model.title, config=config, params=params, metrics=result.metrics,
                  event_count=result.replay.get("events", {}).get("count"),
                  metric_display=research_runs.metric_display(result.replay),
                  engine_version=result.engine_version, research_basis=result.research_basis, evidence=result.evidence,
                  execution_note=research_runs.execution_note(result.replay, cfg), comparison=comparison,
                  skipped=result.skipped_signals, curve=json.loads(result.equity_curve[
                      ["trade_date", "cum_return_pct", "drawdown_pct"]].to_json(orient="records")),
                  rows=_table(api, result.trades, ["code", "name", "entry_date", "exit_date", "signal_date",
                                                   "entry_price", "exit_price", "shares", "holding_days", "reason",
                                                   "entry_reference", "exit_reference", "entry_slippage", "exit_slippage",
                                                   "entry_emotion_phase", "entry_sector_rank", "net_pnl", "return_pct"]))
    _checked_payload(report)
    api.last_test = (token, result)
    return report


def _probe(api, model, params, date):
    require(date == "" or _valid_date(date))
    day, market, frame = run_eod_probe(model, params, date or None, top_n=15, history_db_path=api.history)
    require(_valid_date(day) and (not date or date == day), "no_sample", 409)
    if not market.get("sample_ready"):
        raise WorkspaceError("no_sample", 409, evidence_note=f"{day} " + describe(market.get("evidence")))
    require(market.get("trade_date") == day, "no_sample", 409)
    summary = {k: market.get(k) for k in ("emotion_phase", "emotion_score", "zt_count", "dt_count", "zb_rate")}
    preview = format_probe_markdown(day, model.title, market, frame)
    rows = _table(api, frame, ["code", "name", "score", "reason", "lianban_count", "close", "pct_chg",
                               "industry", "rank_by_zt", "turnover", "amount"], day=day)
    token = secrets.token_hex(16)
    result = _checked_payload(dict(
        token=token, day=day, title=model.title, preview=preview, rows=rows, market=summary,
        engine_version=ENGINE_VERSION, research_basis=market["research_basis"], evidence=market["evidence"],
    ))
    signature = store_probe(day, model.name, frame, db_path=api.market)
    api.last_probe = (token, day, model.name, preview, signature)
    return result


def _send(api, args):
    require(set(args) == {"token", "confirm", "url"} and args["confirm"] is True and isinstance(args["url"], str))
    require(api.last_probe and args["token"] == api.last_probe[0], "changed", 409)
    _, day, name, preview, signature = api.last_probe
    url = args["url"].strip() or api.config.webhook_url
    target = urlsplit(url)
    require(url and (url == api.config.webhook_url or
                     (target.scheme == "https" and target.hostname in
                      {"open.feishu.cn", "qyapi.weixin.qq.com", "oapi.dingtalk.com"} and not target.username)))
    require(probe_is_current(day, name, signature, db_path=api.market), "changed", 409)
    api.last_probe = None
    title = STRATEGY_REGISTRY[name].title
    ok, _ = send_webhook_notification(url, title=f"{day} {title}", markdown_body=preview)
    if not ok:
        return dict(sent=False, marked=False)
    return dict(sent=True, marked=probe_is_current(day, name, signature, mark=True, db_path=api.market))


def strategy(api, action, args):
    if action == "strategies":
        require(not args)
        return dict(**_limits(api), runs=_runs(api.market), configured=bool(api.config.webhook_url),
                    models=[dict(name=m.name, title=m.title, description=m.description,
                                 specs=[asdict(s) for s in m.param_specs]) for m in STRATEGY_REGISTRY.values()])
    if action == "strategy-compare":
        require(set(args) == {"before", "after"})
        return research_runs.compare(*_archives(api.market, args["before"], args["after"]))
    if action == "strategy-events":
        return _events(api, args)
    api.check_write()
    with _lock_stores(api.market, api.history):
        if action == "strategy-save":
            current = api.last_test
            require(set(args) == {"token"} and current and args["token"] == current[0], "changed", 409)
            token, r = current
            run_id = r.strategy_name + "_" + token
            save_strategy_run(run_id=run_id, strategy_name=r.strategy_name,
                              params=r.saved_params(),
                              start_date=r.config.start_date, end_date=r.config.end_date, metrics=r.metrics,
                              equity_curve=r.equity_curve, db_path=api.market)
            api.last_test = None
            # The archive has committed. A failed catalog refresh cannot undo it.
            try:
                runs = _checked_payload(_runs(api.market))
            except Exception:
                return dict(saved=True, run_id=run_id, runs=[], catalog_available=False)
            return dict(saved=True, run_id=run_id, runs=runs)
        if action == "strategy-send":
            return _send(api, args)
        limits = _limits(api)
        require(limits["enabled"], "no_sample", 409)
        if action == "strategy-backtest":
            return _backtest(api, args, limits)
        require(action == "strategy-probe" and set(args) == {"name", "params", "date"})
        model, params = _model(args)
        return _probe(api, model, params, args["date"])
