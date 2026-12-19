"""Local strategy controls. Only server-held results may be saved or notified."""

from __future__ import annotations

from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timedelta
import json
import math
import secrets
import sqlite3
from urllib.parse import urlsplit

from src.data_readiness import evaluate_data_readiness
from src.experience_readonly import concept_tags_for_codes
from src.experience_workspace import require, version
from src.history_store import get_history_connection
from src.notifier import format_probe_markdown, send_webhook_notification
from src.review_report import _valid_date
from src.storage.sqlite_strategy import save_strategy_run, save_strategy_signals
from src.strategies import STRATEGY_REGISTRY
from src.strategy_engine import BacktestConfig, run_backtest, run_eod_probe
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


def _runs(path):
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='strategy_runs'").fetchone():
            return []
        return [dict(row) for row in conn.execute("""
            SELECT strategy_name,start_date,end_date,created_at,total_return_pct,win_rate,
                   profit_factor,max_drawdown_pct,trade_count,params_json
            FROM strategy_runs ORDER BY created_at DESC,rowid DESC LIMIT 20
        """)]


def _table(api, frame, columns):
    if frame.empty:
        return []
    with get_history_connection(api.history, read_only=True) as conn:
        tags = concept_tags_for_codes(conn, frame.code.unique().tolist())
    items = json.loads(frame.filter(items=columns).to_json(orient="records"))
    for item in items:
        item["tags"] = tags.get(item["code"], [])
    return items


def _number(v, low, high, integer=False):
    return type(v) in ((int,) if integer else (int, float)) and math.isfinite(v) and low <= v <= high


def _model(args):
    require(isinstance(args["name"], str) and args["name"] in STRATEGY_REGISTRY)
    strategy, params = STRATEGY_REGISTRY[args["name"]], args["params"]
    require(isinstance(params, dict) and params.keys() == strategy.default_params().keys())
    for spec in strategy.param_specs:
        v = params[spec.name]
        require(type(v) is bool if spec.kind == "bool" else _number(
            v, spec.min_val if spec.min_val is not None else 0,
            spec.max_val if spec.max_val is not None else 999, spec.kind == "int"))
    return strategy, params


def _backtest(api, model, params, config, limits):
    require(isinstance(config, dict) and set(config) == OPTIONS)
    cfg = BacktestConfig(**config)
    require(_valid_date(cfg.start_date) and _valid_date(cfg.end_date)
            and limits["start"] <= cfg.start_date <= cfg.end_date <= limits["end"]
            and cfg.entry_mode in ("next_open", "signal_close") and cfg.exit_mode in ("open", "close")
            and _number(cfg.hold_days, 1, 10, True) and _number(cfg.max_positions, 1, 10, True)
            and _number(cfg.max_open_gap_pct, -5, 20) and type(cfg.keep_holding_if_zt) is bool)
    result = run_backtest(model, params, cfg, history_db_path=api.history)
    require(not result.equity_curve.empty, "no_sample", 409)
    token = secrets.token_hex(16)
    api.last_test = (token, result)
    return dict(token=token, title=model.title, config=config, params=params, metrics=result.metrics,
                skipped=result.skipped_signals, curve=json.loads(result.equity_curve[
                    ["trade_date", "cum_return_pct", "drawdown_pct"]].to_json(orient="records")),
                rows=_table(api, result.trades, ["code", "name", "entry_date", "exit_date", "signal_date",
                                                 "entry_price", "exit_price", "shares", "holding_days", "reason",
                                                 "entry_emotion_phase", "entry_sector_rank", "net_pnl", "return_pct"]))


def _signals(conn, date, name):
    return version(conn.execute("SELECT * FROM strategy_signals WHERE trade_date=? AND strategy_name=? ORDER BY code",
                                (date, name)).fetchall())


def _probe(api, model, params, date):
    require(date == "" or _valid_date(date))
    day, market, frame = run_eod_probe(model, params, date or None, top_n=15, history_db_path=api.history)
    require(_valid_date(day) and (not date or date == day) and market.get("trade_date") == day, "no_sample", 409)
    with get_history_connection(api.history, read_only=True) as conn:
        if model.name == "dragon_initiative":
            query = """SELECT 1 FROM dragon_candidates dc JOIN theme_waves w USING(wave_id)
                       WHERE dc.trade_date=? AND dc.total_dragon_score IS NOT NULL LIMIT 1"""
        else:
            query = """SELECT 1 FROM daily_bars b LEFT JOIN stock_meta m USING(code)
                       LEFT JOIN hist_industry_daily i
                         ON i.trade_date=b.trade_date AND i.industry=coalesce(nullif(m.industry,''),'未分类')
                       WHERE b.trade_date=? AND b.tradestatus=1
                       HAVING count(*) > 0 AND count(*)=count(i.rank_by_zt)"""
        require(conn.execute(query, [day]).fetchone() and _number(market.get("emotion_score"), 0, 100),
                "no_sample", 409)
    summary = {k: market.get(k) for k in ("emotion_phase", "emotion_score", "zt_count", "dt_count", "zb_rate")}
    preview = format_probe_markdown(day, model.title, market, frame)
    rows = _table(api, frame, ["code", "name", "score", "reason", "lianban_count", "close", "pct_chg",
                               "industry", "rank_by_zt", "turnover", "amount"])
    save_strategy_signals(day, model.name, frame, db_path=api.market)
    with closing(sqlite3.connect(api.market.as_uri() + "?mode=ro", uri=True)) as conn:
        signature = _signals(conn, day, model.name)
    token = secrets.token_hex(16)
    api.last_probe = (token, day, model.name, preview, signature)
    return dict(token=token, day=day, title=model.title, preview=preview, rows=rows, market=summary)


def _send(api, args):
    require(set(args) == {"token", "confirm", "url"} and args["confirm"] is True and isinstance(args["url"], str))
    require(api.last_probe and args["token"] == api.last_probe[0], "changed", 409)
    _, day, name, preview, signature = api.last_probe
    url = args["url"].strip() or api.config.webhook_url
    target = urlsplit(url)
    require(url and (url == api.config.webhook_url or
                     (target.scheme == "https" and target.hostname in
                      {"open.feishu.cn", "qyapi.weixin.qq.com", "oapi.dingtalk.com"} and not target.username)))
    with closing(sqlite3.connect(api.market.as_uri() + "?mode=rw", uri=True)) as conn:
        require(_signals(conn, day, name) == signature, "changed", 409)
        api.last_probe = None
        title = STRATEGY_REGISTRY[name].title
        ok, _ = send_webhook_notification(url, title=f"{day} {title}", markdown_body=preview)
        if not ok:
            return dict(sent=False, marked=False)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if _signals(conn, day, name) != signature:
                return dict(sent=True, marked=False)
            conn.execute("UPDATE strategy_signals SET notified=1 WHERE trade_date=? AND strategy_name=?", (day, name))
    return dict(sent=True, marked=True)


def strategy(api, action, args):
    if action == "strategies":
        require(not args)
        return dict(**_limits(api), runs=_runs(api.market), configured=bool(api.config.webhook_url),
                    models=[dict(name=m.name, title=m.title, description=m.description,
                                 specs=[asdict(s) for s in m.param_specs]) for m in STRATEGY_REGISTRY.values()])
    api.check_write()
    with _lock_stores(api.market, api.history):
        if action == "strategy-save":
            require(set(args) == {"token"} and api.last_test and args["token"] == api.last_test[0], "changed", 409)
            token, r = api.last_test
            save_strategy_run(run_id=r.strategy_name + "_" + token, strategy_name=r.strategy_name,
                              params={**r.params, **{k: getattr(r.config, k) for k in OPTIONS}},
                              start_date=r.config.start_date, end_date=r.config.end_date, metrics=r.metrics,
                              equity_curve=r.equity_curve, db_path=api.market)
            api.last_test = None
            return dict(saved=True, runs=_runs(api.market))
        if action == "strategy-send":
            return _send(api, args)
        test = action == "strategy-backtest"
        require(set(args) == {"name", "params", "config" if test else "date"})
        limits = _limits(api)
        require(limits["enabled"], "no_sample", 409)
        model, params = _model(args)
        if test:
            return _backtest(api, model, params, args["config"], limits)
        return _probe(api, model, params, args["date"])
