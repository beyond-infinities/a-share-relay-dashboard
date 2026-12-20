"""Selected-day execution facts. Never infer account identity or capital from fills."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
import re
import sqlite3

from src.experience_workspace import require
from src.storage.sqlite_market import effective_source_status
from src.trade_execution_evidence import _execution


def check_day(value):
    require(isinstance(value, str) and re.fullmatch("[0-9]{8}", value))
    try:
        datetime.strptime(value, "%Y%m%d")
    except ValueError:
        require(False)
    return value


def _labels(conn, day):
    labels = defaultdict(set)
    try:
        for item in conn.execute("SELECT * FROM zt_daily_attributions WHERE trade_date=?", (day,)):
            row = dict(item)
            if effective_source_status(row) == "available" and not row.get("user_correction"):
                topic = str(row.get("topic") or "").strip()
                if topic:
                    labels[row["code"]].add(topic)
    except sqlite3.Error:
        pass
    return labels


def _timeline(rows, labels):
    events = []
    skipped = 0
    for row in rows:
        try:
            if not re.fullmatch("[0-9]{6}", str(row["code"])):
                raise ValueError
            item = _execution(row)
        except (ValueError, TypeError, OverflowError):
            skipped += 1
            continue
        code = row["code"]
        events.append(dict(code=code, side=item["side"], time=item["time"], quantity=item["quantity"],
                           price=item["price"], topics=sorted(labels.get(code, ()))))
    counts = Counter(r["time"] for r in events)
    for event in events:
        event["same_stamp"] = bool(event["time"] and counts[event["time"]] > 1)
    return sorted(events, key=lambda item: item["time"] or "待核"), skipped


def _sequence(events, skipped):
    if skipped or any(not row["time"] for row in events):
        return "先后待核"
    first = {}
    for event in events:
        first.setdefault(event["side"], event["time"])
    if len(first) < 2:
        return "未见双向成交"
    if first["BUY"] == first["SELL"]:
        return "记录时间相同，实际成交先后待核"
    first_side = "买入" if first["BUY"] < first["SELL"] else "卖出"
    return first_side + "记录在前，实际成交先后待核"


def read_position(api, args):
    require(set(args) == {"date", "summary"} and type(args["summary"]) is bool)
    day = check_day(args["date"])
    summary = args["summary"]
    result = dict(date=day, read_only=True, summary=summary, status="unavailable", count=None,
                  skipped=None, sequence="先后待核", events=[], account=None, actual=None,
                  plan=None, cap=None, deviation=None)
    if not api.market.is_file():
        return result
    try:
        with closing(sqlite3.connect(api.market.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            rows = conn.execute("""
                SELECT id, trade_date, trade_time, side, code, price, quantity, amount,
                       commission, stamp_duty, transfer_fee
                FROM trade_executions WHERE trade_date=? ORDER BY id
            """, (day,)).fetchall()
            events, skipped = _timeline(rows, {} if summary else _labels(conn, day))
    except sqlite3.Error:
        return result
    if not rows:
        return result | {"status": "no_records"}
    return result | dict(status="partial" if skipped else "ready", count=len(events), skipped=skipped,
                         sequence=_sequence(events, skipped), events=[] if summary else events)
