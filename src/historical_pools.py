"""Evidence for missing historical snapshots when the provider stamps today's date."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from math import isfinite
from pathlib import Path
import re

from src.common.http_client import http_session
from src.common.stock_codes import classify_board_and_limit
from src.storage.duckdb_core import get_history_connection
from src.storage.sqlite_core import get_connection


class EvidenceGap(ValueError):
    """Controlled, public reason for declining a historical snapshot."""


def shanghai_today() -> str:
    return datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d")


def _beijing_closes(code, start, end, bypass_proxy):
    """BaoStock's Shanghai/Shenzhen daily store does not cover Beijing listings."""
    symbol = f"bj{code}"
    param = f"{symbol},day,{start.isoformat()},{end.isoformat()},65,"
    with http_session(bypass_proxy) as client:
        response = client.get("https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get",
                              params={"param": param}, timeout=(4, 7), allow_redirects=False)
        response.raise_for_status()
        rows = response.json()["data"][symbol]["day"]
    seen = set()
    for row in rows:
        day = datetime.strptime(row[0], "%Y-%m-%d").date()
        if start <= day <= end:
            if day in seen or not isfinite(float(row[2])) or float(row[2]) <= 0:
                raise EvidenceGap("北交所日线不完整")
            seen.add(day)
            # A dated positive-volume bar can establish trading. Absence cannot establish suspension.
            if float(row[5]) > 0:
                yield day.strftime("%Y%m%d"), code, float(row[2]), 1


class HistoricalPools:
    """One missing day, one set of raw receipts. No mutation of either database."""

    def __init__(self, day: str, market: Path | str, history: Path | str, previous_trade_date: str | None):
        self.day = day
        self.previous_trade_date = previous_trade_date
        self.market = market
        self.history = Path(history)
        self.prices: dict[str, dict[str, float]] = {}
        self.verified = False

    def eligible(self, stamp: str) -> bool:
        today = shanghai_today()
        if stamp != today or not re.fullmatch(r"[0-9]{8}", self.day) or self.day >= today:
            return False
        age = datetime.strptime(today, "%Y%m%d") - datetime.strptime(self.day, "%Y%m%d")
        return age.days <= 30 and self.history.is_file()

    def observe(self, name, payload):
        """Inspect the actual response parsed by AKShare, never a second copy fetched later."""
        data = payload.get("data") or {}
        rows = data.get("pool")
        if (payload.get("rc") != 0 or str(data.get("qdate")) != shanghai_today()
                or not isinstance(rows, list) or not rows
                or type(data.get("tc")) is not int or data["tc"] != len(rows)):
            raise EvidenceGap("四池日期、总数或分页不完整")
        prices = {}
        for row in rows:
            code, price = row["c"], row["p"]
            if (not re.fullmatch(r"[0-9]{6}", code) or code in prices
                    or type(price) not in (int, float) or not isfinite(price) or price <= 0):
                raise EvidenceGap("池内代码或价格无效")
            prices[code] = price / 1000
        self.prices[name] = prices

    def verify(self, frames, bypass_proxy):
        """Require every pool to match this session uniquely in nearby unadjusted bars."""
        if len(self.prices) != 4 or frames.keys() != self.prices.keys():
            raise EvidenceGap("四池回执不齐")
        for name, frame in frames.items():
            if (len(frame) != len(self.prices[name])
                    or dict(zip(frame.code, frame.close_price)) != self.prices[name]):
                raise EvidenceGap("池内代码或价格解析不一致")

        codes = set().union(*self.prices.values())
        target = datetime.strptime(self.day, "%Y%m%d").date()
        start, end = target - timedelta(days=30), target + timedelta(days=30)
        end = min(end, datetime.strptime(shanghai_today(), "%Y%m%d").date())
        with get_history_connection(self.history, read_only=True) as conn:
            prior = conn.execute("SELECT max(trade_date) FROM daily_bars WHERE trade_date < ?",
                                 [self.day]).fetchone()[0]
            rows = conn.execute("""
                SELECT trade_date, code, close, tradestatus FROM daily_bars
                WHERE trade_date BETWEEN ? AND ? AND (
                    code IN (SELECT unnest(?))
                    OR (tradestatus = 0 AND trade_date IN (?, ?))
                )
            """, [start.strftime("%Y%m%d"), end.strftime("%Y%m%d"),
                  sorted(codes), self.day, prior]).fetchall()
        present = {code for day, code, _, _ in rows if day == self.day}
        for code in sorted(codes - present):
            if classify_board_and_limit(code)[0] != "BSE":
                raise EvidenceGap("缺目标日日线")
            rows.extend(_beijing_closes(code, start, end, bypass_proxy))

        daily = {}
        suspended = set()
        for day, code, close, status in rows:
            if day == self.day and status not in (0, 1):
                raise EvidenceGap("交易状态缺失")
            if status == 0:
                suspended.add((day, code))
            daily.setdefault(day, {})[code] = close
        if not prior or prior != self.previous_trade_date or not codes.intersection(daily.get(prior, {})):
            raise EvidenceGap("缺少相邻日线对照")
        for prices in self.prices.values():
            matches = [day for day, bars in daily.items()
                       if all(bars.get(code) == price for code, price in prices.items())]
            if matches != [self.day]:
                raise EvidenceGap("四池价格未唯一对应目标日")

        with get_connection(self.market) as conn:
            previous = {row[0] for row in conn.execute(
                "SELECT code FROM zt_pool WHERE trade_date = ?", (prior,))}
        if previous:
            required = {c for c in previous if (prior, c) not in suspended and (self.day, c) not in suspended}
            if not required <= self.prices["prev_zt_pool"].keys() <= previous:
                raise EvidenceGap("昨日涨停池衔接不符")
        return {code for day, code in suspended if day == self.day}
