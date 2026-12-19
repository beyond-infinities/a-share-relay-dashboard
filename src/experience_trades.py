"""Isolated ledger reads and atomic, versioned commands for the private workspace."""

from __future__ import annotations

import base64
from contextlib import closing
from datetime import datetime
import json
import math
import re
import sqlite3

import duckdb
import pandas as pd

from src import trade_analytics as analytics
from src.experience_kline import _continuous_bars, _market_bars
from src.experience_readonly import concept_tags_for_codes
from src.experience_workspace import WorkspaceError, require, version
from src.kline_engine import MA_WINDOWS, adjust_executions_to_qfq, compute_qfq_bars_and_mas
from src.storage import sqlite_core, sqlite_trades
from src.storage.duckdb_core import get_history_connection
from src.sync_jobs import _lock_stores
from src.trade_execution_evidence import build_execution_evidence
from src.trade_importer import CSVExcelTradeAdapter, build_execution_record, generate_sample_csv_bytes
from src.trade_result_evidence import build_result_evidence

DIMENSIONS = ("entry_emotion_phase", "entry_tier_label", "entry_bs_diagnosis", "exit_bs_diagnosis", "strategy_tag")
FIELDS = {
    "trades": set(), "trade-filter": {"tag"}, "trade-sample": set(),
    "trade-chart": {"revision", "id"}, "trade-delete": {"revision", "id", "confirm"},
    "trade-review": {"revision", "id"},
    "trade-clear": {"revision", "confirm"}, "trade-tags": {"revision", "id", "strategy", "mistake", "note"},
    "trade-import": {"revision", "file", "extension", "columns"},
    "trade-add": {"revision", "trade_date", "trade_time", "code", "name", "price", "quantity", "side", "fees", "notes"},
}


def _snapshot(conn):
    executions = pd.read_sql_query("SELECT * FROM trade_executions ORDER BY trade_date,trade_time,id", conn)
    trips = pd.read_sql_query("SELECT * FROM trade_round_trips ORDER BY entry_date DESC,id DESC", conn)
    return executions, trips, version(executions.to_json(), trips.to_json())


def _rows(frame):
    return json.loads(frame.to_json(orient="records"))


def _report(api, executions, trips, revision, tag):
    tags = {}
    if not trips.empty and api.history.is_file():
        try:
            with get_history_connection(api.history, read_only=True) as conn:
                tags = concept_tags_for_codes(conn, trips["code"].unique().tolist())
        except (duckdb.Error, OSError):
            pass
    options = {}
    if not trips.empty:
        trips["tags"] = trips["code"].map(lambda code: tags.get(code, []))
        for labels in trips["tags"]:
            for label in labels:
                options[label] = options.get(label, 0) + 1
        if tag:
            trips = trips[trips["tags"].map(lambda labels: tag in labels)]
    history = []
    if not trips.empty:
        closed = trips[trips["status"] == "CLOSED"].sort_values(["exit_date", "id"]).copy()
        closed["cumulative"] = closed["net_pnl"].cumsum()
        history = _rows(closed[["exit_date", "name", "code", "net_pnl", "cumulative"]])
    return dict(revision=revision, tag=tag, tags=options,
                executions=_rows(executions.filter(items=["id", "trade_date", "trade_time", "code", "name", "side",
                                                           "price", "quantity", "amount", "commission", "stamp_duty", "source"])),
                trips=_rows(trips.drop(columns=["trip_key"], errors="ignore")),
                kpi=analytics.summarize_round_trips(trips), history=history,
                groups={k: _rows(analytics.compute_attribution_breakdown(trips, k)) for k in DIMENSIONS})


def _chart(api, trip, executions):
    code = trip["code"]
    trades = executions[executions["code"] == code]
    result = dict(code=code, id=int(trip["id"]), bars=[], points=[], missing=len(trades))
    if not api.history.is_file():
        return result
    with get_history_connection(api.history, read_only=True) as db:
        raw = _market_bars(db, code, datetime.now().strftime("%Y%m%d"))
    valid, truncated = _continuous_bars(raw)
    if valid.empty:
        return result
    bars = compute_qfq_bars_and_mas(valid)
    bars["amount_yi"] = bars["amount"] / 1e8
    visible = trades[trades.trade_date.isin(bars.trade_date)]
    points = adjust_executions_to_qfq(visible, bars)
    return dict(result, truncated=bool(truncated), missing=len(trades) - len(points),
                points=_rows(points.filter(items=["trade_date", "side", "plot_price", "quantity"])),
                bars=_rows(bars[["trade_date", "qfq_open", "qfq_close", "qfq_low", "qfq_high",
                                 "pct_chg", "turnover", "amount_yi", *(f"MA{w}" for w in MA_WINDOWS)]]))


def _parse(action, args):
    if action == "trade-import":
        require(args["extension"] in ("csv", "xls", "xlsx") and isinstance(args["columns"], dict))
        require(not set(args["columns"]) - {"trade_date", "side", "code", "price", "quantity"}
                and all(isinstance(v, str) for v in args["columns"].values()))
        columns = {k: v.strip() for k, v in args["columns"].items() if v.strip()}
        try:
            parsed = CSVExcelTradeAdapter().load_executions(
                file_bytes=base64.b64decode(args["file"], validate=True),
                filename="statement." + args["extension"], column_overrides=columns)
        except Exception:
            raise WorkspaceError("invalid_file") from None
        require(all(parsed.detected_columns.get(k) == v for k, v in columns.items()), "invalid_file")
        records, skipped = parsed.records, parsed.skipped_rows
    else:
        require(args["side"] in ("BUY", "SELL") and re.fullmatch(r"[0-9]{6}", args["code"]))
        try:
            datetime.strptime(args["trade_date"], "%Y-%m-%d")
            datetime.strptime(args["trade_time"], "%H:%M:%S")
        except ValueError:
            raise WorkspaceError("invalid") from None
        require(type(args["quantity"]) is int and args["quantity"] >= 100)
        require(all(type(args[k]) in (float, int) and math.isfinite(args[k]) for k in ("fees", "price"))
                and args["fees"] >= 0 and args["price"] > 0)
        records = [build_execution_record(**{k: v for k, v in args.items() if k not in ("revision", "fees")},
                                          source="manual", commission=args["fees"])]
        skipped = 0
    for r in records:
        require(r["price"] > 0 and r["amount"] > 0 and all(math.isfinite(r[k]) for k in
                ("price", "amount", "commission", "stamp_duty", "transfer_fee", "net_cash_flow")))
    return records, skipped


def _rebuild(conn, before, trips, history):
    after = pd.read_sql_query("SELECT * FROM trade_executions ORDER BY trade_date,trade_time,id", conn)
    old, new = {}, {}
    tagged = [r for r in trips.to_dict("records") if r["strategy_tag"] or r["mistake_tag"] or r["review_note"]]
    if tagged:
        # A legacy import may have committed executions but not refreshed trips.
        # Compare the full sequence for each annotated stock before trusting keys.
        codes = {r["code"] for r in tagged}
        columns = ("trip_key", "status", "exit_date", "buy_qty", "sell_qty", "buy_amount", "sell_amount", "total_fees")
        def signature(rows):
            return sorted(tuple(r[k] for k in columns) for r in rows if r["code"] in codes)
        rebuilt = analytics.match_round_trips(before, memberships=old)
        require(signature(rebuilt) == signature(trips.to_dict("records")), "tag_conflict", 409)
    context = sqlite_trades._market_context(conn, after.trade_date.tolist())
    result = analytics._enrich_trips(after, *context, history, memberships=new) if not after.empty else []
    for row in tagged:
        key = row["trip_key"]
        ids = old.get(key)
        require(ids and new.get(key, [])[:len(ids)] == ids, "tag_conflict", 409)
    sqlite_trades._replace_trips(conn, result)
    return len(result)


def trades(api, action, args):
    require(set(args) == FIELDS[action])
    if "id" in args:
        require(type(args["id"]) is int and args["id"] > 0)
    for key in set(args) - {"id", "columns", "fees", "price", "quantity"}:
        require(isinstance(args[key], str) and "\0" not in args[key])
        args[key].encode()
    if action == "trade-sample":
        return {"csv": base64.b64encode(generate_sample_csv_bytes()).decode()}
    if action in ("trades", "trade-filter", "trade-chart", "trade-review"):
        if not api.market.is_file():
            require(action not in ("trade-chart", "trade-review"), "changed", 409)
            return _report(api, pd.DataFrame(), pd.DataFrame(), "empty", args.get("tag", ""))
        with closing(sqlite3.connect(api.market.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.execute("BEGIN")
            records, trips, rev = _snapshot(conn)
        if action in ("trade-chart", "trade-review"):
            selected = trips[trips.id == args["id"]]
            require(args["revision"] == rev and len(selected) == 1, "changed", 409)
            if action == "trade-review":
                # The review depends on the ledger snapshot alone, even when the market chart is unavailable.
                trip = selected.to_dict("records")[0]
                execution = build_execution_evidence(records, trips, args["id"])
                return dict(id=args["id"], revision=rev, code=trip["code"], execution=execution,
                            result=build_result_evidence(trip, execution))
            return _chart(api, selected.iloc[0], records)
        return _report(api, records, trips, rev, args.get("tag", ""))

    api.check_write()
    adding = action in ("trade-add", "trade-import")
    imported, skipped = _parse(action, args) if adding else ([], 0)
    with _lock_stores(api.market, api.history):
        require(api.market.is_file() or (adding and args["revision"] == "empty"), "changed", 409)
        if not api.market.is_file():
            sqlite_core.init_db(api.market)
        with sqlite_core.get_connection(api.market) as conn:
            conn.execute("BEGIN IMMEDIATE")
            records, trips, rev = _snapshot(conn)
            require(args["revision"] == rev or (args["revision"] == "empty" and records.empty and trips.empty),
                    "changed", 409)
            if action == "trade-tags":
                cur = conn.execute("UPDATE trade_round_trips SET strategy_tag=?,mistake_tag=?,review_note=? WHERE id=?",
                                   (args["strategy"], args["mistake"], args["note"], args["id"]))
                require(cur.rowcount == 1, "changed", 409)
                return dict(saved=True)
            if action == "trade-clear":
                require(args["confirm"] == "清空全部交割单")
                conn.execute("DELETE FROM trade_executions")
                conn.execute("DELETE FROM trade_round_trips")
                return dict(cleared=True)
            if adding:
                inserted, duplicates = sqlite_trades._insert_records(conn, imported)
            else:
                require(args["confirm"] == str(args["id"]))
                cur = conn.execute("DELETE FROM trade_executions WHERE id=?", (args["id"],))
                require(cur.rowcount == 1, "changed", 409)
                inserted = duplicates = 0
            count = _rebuild(conn, records, trips, api.history)
            return dict(inserted=inserted, duplicates=duplicates, skipped=skipped, trips=count)
