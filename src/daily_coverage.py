"""Plan daily OHLCV reads against an independent session calendar and the as-of roster."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from src.common.baostock_client import read_with_retry
from src.storage.duckdb_core import get_history_connection


def _day(value) -> str:
    return datetime.strptime(str(value).replace("-", ""), "%Y%m%d").strftime("%Y%m%d")


def validate_bars(frame: pd.DataFrame, code: str, first: str, last: str, sessions: list[str] | None) -> None:
    """Reject corrupt responses before replacing any previously valid prices."""
    returned = frame["date"].astype(str).str.replace("-", "", regex=False)
    if (returned.duplicated().any() or not returned.between(first, last).all()
            or ("code" in frame and not frame.code.eq(code).all())
            or (sessions and not returned.isin(sessions).all())):
        raise ValueError("日线代码、日期或重复行异常")
    status = frame["tradestatus"].astype(str)
    if not status.isin(["0", "1"]).all():
        raise ValueError("日线交易状态缺失或无效")
    active = frame.loc[status.eq("1"), ["open", "high", "low", "close", "volume", "amount"]]
    values = active.apply(pd.to_numeric, errors="coerce").to_numpy(dtype=float)
    if not np.isfinite(values).all() or (values <= 0).any():
        raise ValueError("正常交易日价量缺失或无效")


def trading_window(bs, start: str, end: str, limit: int | None, requested: list[str]) -> list[str]:
    """Require the provider's complete daily calendar, including closed dates."""
    first = datetime.strptime(start, "%Y%m%d")
    last = datetime.strptime(end, "%Y%m%d")
    calendar = read_with_retry(bs, lambda: bs.query_trade_dates(
        start_date=first.strftime("%Y-%m-%d"), end_date=last.strftime("%Y-%m-%d")))
    if calendar.empty or not {"calendar_date", "is_trading_day"} <= set(calendar):
        raise ValueError("交易日历未取得，日线未执行。")
    days = [_day(d) for d in calendar.calendar_date]
    flags = calendar.is_trading_day.astype(str).tolist()
    required = [(first + timedelta(days=i)).strftime("%Y%m%d") for i in range((last - first).days + 1)]
    if days != required or not set(flags) <= {"0", "1"}:
        raise ValueError("交易日历不连续或状态不明，日线未执行。")
    sessions = [d for d, flag in zip(days, flags) if flag == "1"]
    if not sessions or (limit and len(sessions) < limit) or any(
        d not in sessions for d in requested if start <= d <= end
    ):
        raise ValueError("交易日历覆盖不足或与盘后日期冲突。")
    return sessions[-limit:] if limit else sessions


def _listing_dates(bs, missing: dict[str, str], target: str) -> dict[str, str]:
    if not missing:
        return {}
    # One directory read on a cold start, targeted lookups on an incremental run.
    queries = list(missing.values()) if len(missing) <= 8 else [""]
    listings = {}
    expected = set(missing.values())
    for code in queries:
        rows = read_with_retry(bs, lambda: bs.query_stock_basic(code=code))
        for row in rows.itertuples(index=False):
            if row.code not in expected:
                continue
            ipo = _day(row.ipoDate)
            out = str(getattr(row, "outDate", "") or "").strip()
            if ipo > target or (out and _day(out) <= target) or row.code in listings:
                raise ValueError("股票上市区间与目标日名单冲突。")
            listings[row.code] = ipo
    if listings.keys() != expected:
        raise ValueError("部分股票上市日期待核，无法确认回溯起点。")
    return {c: listings[bc] for c, bc in missing.items()}


@dataclass
class DailyWindow:
    days: list[str]
    starts: dict[str, str]

    @classmethod
    def prepare(cls, bs, db_path, meta: pd.DataFrame, days: list[str]):
        codes = dict(zip(meta.code, meta.bs_code))
        with get_history_connection(db_path, read_only=True) as conn:
            existing = {r[0] for r in conn.execute(
                "SELECT DISTINCT code FROM daily_bars WHERE trade_date <= ?", [days[0]]).fetchall()}
        dates = _listing_dates(bs, {k: v for k, v in codes.items() if k not in existing}, days[-1])
        return cls(days, {c: max(days[0], dates.get(c, days[0])) for c in codes})

    def gaps(self, db_path) -> dict[str, list[tuple[str, str]]]:
        """One anti join for all stocks. Group only adjacent missing sessions."""
        roster = pd.DataFrame(list(self.starts.items()), columns=["code", "first_day"])
        sessions = pd.DataFrame({"td": self.days, "pos": range(len(self.days))})
        with get_history_connection(db_path, read_only=True) as conn:
            conn.register("window_roster", roster)
            conn.register("window_sessions", sessions)
            rows = conn.execute("""
                WITH expected AS (
                    SELECT code, td, pos FROM window_roster JOIN window_sessions ON td >= first_day
                ), holes AS (
                    SELECT e.code, e.td, pos - row_number() OVER (PARTITION BY e.code ORDER BY pos) AS block_id
                    FROM expected e ANTI JOIN daily_bars b ON e.code=b.code AND e.td=b.trade_date
                      AND b.trade_date BETWEEN ? AND ?
                      AND (b.tradestatus = 0 OR (b.tradestatus = 1
                        AND b.open > 0 AND b.high > 0 AND b.low > 0 AND b.close > 0
                        AND isfinite(b.open) AND isfinite(b.high) AND isfinite(b.low) AND isfinite(b.close)
                        AND b.volume > 0 AND b.amount > 0 AND isfinite(b.volume) AND isfinite(b.amount)))
                )
                SELECT code, min(td), max(td) FROM holes GROUP BY code, block_id ORDER BY code, min(td)
            """, [self.days[0], self.days[-1]]).fetchall()
        result = {}
        for code, first, last in rows:
            result.setdefault(code, []).append((first, last))
        return result

    def missing_days(self, db_path) -> list[str]:
        spans = {span for gaps in self.gaps(db_path).values() for span in gaps}
        return [d for d in self.days if any(a <= d <= b for a, b in spans)]
