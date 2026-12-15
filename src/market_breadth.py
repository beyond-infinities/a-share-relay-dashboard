"""Read one review day's stored daily returns and reconcile them with the rebuilt counts."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from pathlib import Path

from src.history_store import DEFAULT_HISTORY_DB_PATH, get_history_connection


@dataclass(frozen=True)
class MarketBreadth:
    trade_date: str
    declines: tuple[tuple[str, float], ...] = ()
    zeros: tuple[tuple[str, float], ...] = ()
    advances: tuple[tuple[str, float], ...] = ()
    excluded_status_count: int = 0
    invalid_pct_count: int = 0
    rebuilt_counts: tuple[int, int] | None = None

    @property
    def sample_count(self) -> int:
        return len(self.declines) + len(self.zeros) + len(self.advances)

    @property
    def row_count(self) -> int:
        return self.sample_count + self.excluded_status_count + self.invalid_pct_count

    @property
    def summary_matches(self) -> bool | None:
        if not self.sample_count or self.rebuilt_counts is None:
            return None
        return self.rebuilt_counts == (len(self.advances), len(self.declines))


def load_market_breadth(
    trade_date: str, *, db_path: Path | str = DEFAULT_HISTORY_DB_PATH
) -> MarketBreadth:
    """Use only exact-date detail. Neither missing bars nor zero returns prove suspension."""
    if not trade_date or not Path(db_path).is_file():
        return MarketBreadth(trade_date)

    rows = []
    rebuilt = None
    with get_history_connection(db_path, read_only=True) as conn:
        tables = {name for (name,) in conn.execute("SHOW TABLES").fetchall()}
        if "daily_bars" in tables:
            rows = conn.execute(
                """
                SELECT code, tradestatus, pct_chg FROM daily_bars
                WHERE trade_date = ? ORDER BY pct_chg, code
                """,
                [trade_date],
            ).fetchall()
        if "hist_market_daily" in tables:
            rebuilt = conn.execute(
                "SELECT up_count, down_count FROM hist_market_daily WHERE trade_date = ?",
                [trade_date],
            ).fetchone()

    declines, zeros, advances = [], [], []
    excluded = invalid = 0
    for code, status, pct in rows:
        if status != 1:
            excluded += 1
        elif pct is None or not isfinite(pct):
            invalid += 1
        elif pct < 0:
            declines.append((code, pct))
        elif pct > 0:
            advances.append((code, pct))
        else:
            zeros.append((code, pct))

    return MarketBreadth(
        trade_date=trade_date,
        declines=tuple(declines),
        zeros=tuple(zeros),
        advances=tuple(advances),
        excluded_status_count=excluded,
        invalid_pct_count=invalid,
        rebuilt_counts=rebuilt,
    )
