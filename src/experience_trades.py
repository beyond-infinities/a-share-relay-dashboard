"""Isolated ledger reads and atomic, versioned commands for the private workspace."""

from __future__ import annotations

import base64
from datetime import datetime
import json
import math
import re

import duckdb
import pandas as pd

from src import trade_analytics as analytics
from src.experience_kline import _continuous_bars, _market_bars
from src.experience_readonly import concept_tags_for_codes
from src.workspace_contract import WorkspaceError, require
from src.kline_engine import MA_WINDOWS, adjust_executions_to_qfq, compute_qfq_bars_and_mas
from src.storage.duckdb_core import get_history_connection
from src.trade_ledger import LedgerConflict, read_ledger, snapshot as _snapshot, write_ledger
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
        records, trips, rev = read_ledger(api.market)
        if rev == "empty":
            require(action not in ("trade-chart", "trade-review"), "changed", 409)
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
    if action == "trade-clear":
        require(args["confirm"] == "清空全部交割单")
    if action == "trade-delete":
        require(args["confirm"] == str(args["id"]))
    try:
        result = write_ledger(action, args["revision"], db_path=api.market, history_db_path=api.history,
                              records=imported, row_id=args.get("id"), confirm=args.get("confirm"),
                              tags=(args["strategy"], args["mistake"], args["note"]) if action == "trade-tags" else None)
    except LedgerConflict as exc:
        raise WorkspaceError(exc.code, 409) from None
    if "inserted" in result:
        result["skipped"] = skipped
    return result
