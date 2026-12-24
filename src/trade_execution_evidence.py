"""Read-only, per-trip evidence from one complete ledger snapshot."""

from __future__ import annotations

from datetime import datetime
import math
from numbers import Integral, Real
import re

import pandas as pd

from src.trade_analytics import match_round_trips


_SIGNATURE = ("entry_date", "status", "exit_date", "buy_qty", "sell_qty",
              "buy_amount", "sell_amount", "total_fees")
_FEES = ("commission", "stamp_duty", "transfer_fee")
_COLUMNS = ("id", "code", "trade_date", "trade_time", "side", "price", "quantity", "amount", *_FEES)
_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]")


def _signatures(trips):
    return {trip["trip_key"]: tuple(trip[key] for key in _SIGNATURE) for trip in trips}


def _number(value):
    return isinstance(value, Real) and not isinstance(value, bool) and math.isfinite(value)


def _execution(row):
    day, time = row["trade_date"], row["trade_time"]
    if not isinstance(day, str) or not re.fullmatch("[0-9]{8}", day) or row["side"] not in ("BUY", "SELL"):
        raise ValueError
    datetime.strptime(day, "%Y%m%d")
    if not isinstance(time, str) or time == "00:00:00" or not _TIME.fullmatch(time):
        time = None
    if not all(_number(row[k]) and row[k] > 0 for k in ("id", "quantity", "amount", "price")):
        raise ValueError
    if any(int(row[k]) != row[k] for k in ("id", "quantity")):
        raise ValueError
    parts = [row[k] for k in _FEES]
    if any(not _number(f) or f < 0 for f in parts if f is not None):
        raise ValueError
    # Keep match_round_trips' left-to-right arithmetic through the return
    # calculation. Even rounding a cent-denominated fee can shift a tie.
    fees = None
    if None not in parts:
        commission, stamp_duty, transfer_fee = map(float, parts)
        fees = commission + stamp_duty + transfer_fee
        if not math.isfinite(fees):
            raise ValueError
    return dict(day=day, time=time, side=row["side"], price=float(row["price"]),
                quantity=int(row["quantity"]), amount=float(row["amount"]), fees=fees)


def build_execution_evidence(executions: pd.DataFrame, trips: pd.DataFrame, trip_id: int) -> dict:
    """Expose only FIFO members when the entire stock's saved trips still agree."""
    return matched_execution_rows(executions, trips, trip_id, [])


def matched_execution_rows(executions, trips, trip_id, member_ids):
    """Keep internal identifiers separate from the public evidence rows."""
    unknown = {"state": "unknown", "rows": []}
    if not isinstance(trip_id, Integral) or isinstance(trip_id, bool) or trip_id <= 0:
        return unknown
    try:
        selected = trips[trips["id"] == trip_id]
        if len(selected) != 1:
            return unknown
        trip = selected.iloc[0]
        code = trip["code"]
        if not isinstance(code, str) or not code.strip():
            return unknown
        saved = trips.loc[trips["code"] == code, ["trip_key", *_SIGNATURE]]
        stock = executions[executions["code"] == code].reindex(columns=_COLUMNS)
        if stock.empty or stock["id"].duplicated().any() or saved["trip_key"].duplicated().any():
            return unknown

        # Keep the original sort keys for FIFO. Missing fee parts stay absent
        # on display even if the matcher can replay them with its zero default.
        stock = stock.astype(object).where(stock.notna(), None)
        by_id = {row["id"]: _execution(row) for row in stock.to_dict("records")}
        members = {}
        rebuilt = match_round_trips(stock, memberships=members)
        if len(saved) != len(rebuilt) or _signatures(saved.to_dict("records")) != _signatures(rebuilt):
            return unknown
        ids = members.get(trip["trip_key"])
        if not ids:
            return unknown

        # Only the closing sell can exceed the remaining matched volume.
        remaining = int(trip["sell_qty"])
        rows = []
        state = "matched"
        for member_id in ids:
            row = by_id[member_id]
            matched = row["quantity"]
            if row["side"] == "SELL":
                matched = min(matched, remaining)
                remaining -= matched
                if matched < row["quantity"]:
                    state = "partial"
            rows.append(dict(row, matchedQuantity=matched))
        member_ids.extend(ids)
        return {"state": state, "rows": rows}
    except (KeyError, TypeError, ValueError, OverflowError):
        return unknown
