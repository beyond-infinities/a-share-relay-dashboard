"""Verify derived DuckDB results before reusing a previous incremental calculation.

One small receipt per stage is kept. Recheck the source inside the transaction
that replaces the output, so a concurrent change cannot certify stale results.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from typing import NamedTuple
from uuid import uuid4

import duckdb

from src.storage.duckdb_core import get_history_connection


# Both EOD strategies and wave divergence need the immediately preceding
# market session. Lag before discarding sessions missing a derived summary.
MARKET_WITH_PREVIOUS = """
    WITH sessions AS (
        SELECT trade_date FROM daily_bars WHERE trade_date <= ?
        UNION SELECT trade_date FROM hist_market_daily WHERE trade_date <= ?
    )
    SELECT h.*,
           LAG(emotion_score) OVER (ORDER BY s.trade_date) AS prev_emotion_score,
           LAG(emotion_phase) OVER (ORDER BY s.trade_date) AS prev_emotion_phase
    FROM sessions s LEFT JOIN hist_market_daily h USING (trade_date)
"""


def market_totals(traded):
    """Shared by the historical writer and the evidence check before replacing a probe."""
    return {
        "zt_count": int(traded["is_zt"].sum()),
        "dt_count": int(traded["is_dt"].sum()),
        "zb_count": int(traded["touched_zt"].sum()),
        "lianban_count": int((traded["lianban_count"] >= 2).sum()),
        "max_height": int(traded["lianban_count"].max()) if not traded.empty else 0,
        "up_count": int((traded["pct_chg"] > 0).sum()),
        "down_count": int((traded["pct_chg"] < 0).sum()),
        "total_amount": round(float(traded["amount"].fillna(0.0).sum()), 2),
    }


@contextmanager
def derived_transaction(db_path):
    with get_history_connection(db_path) as conn:
        conn.execute("BEGIN TRANSACTION")
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise


class RefreshWindow(NamedTuple):
    stage: str
    version: int
    start: str
    cutoff: str
    params: tuple
    sources: tuple[str, ...]
    results: tuple[str, ...]

    def inputs(self, conn) -> str:
        return json.dumps([duckdb.__version__, self.version, self.start, self.cutoff, self.params,
                           _fingerprints(conn, self.sources, self.start)])

    def matches(self, conn, inputs: str) -> bool:
        row = conn.execute("SELECT inputs, outputs FROM derived_refresh_state WHERE stage = ?",
                           [self.stage]).fetchone()
        return bool(row and row[0] == inputs and row[1] == _fingerprints(conn, self.results, self.cutoff))

    def require_current(self, conn, inputs: str) -> None:
        if self.inputs(conn) != inputs:
            raise RuntimeError("重算期间数据有变化，请重新执行增量同步")

    def remember(self, conn, inputs: str) -> None:
        conn.execute("INSERT OR REPLACE INTO derived_refresh_state VALUES (?, ?, ?)",
                     [self.stage, inputs, _fingerprints(conn, self.results, self.cutoff)])


def _fingerprints(conn, queries: tuple[str, ...], day: str) -> str:
    # The fixed projections below include keys. Use order-independent aggregates
    # so a rewrite in a different physical order does not force a refresh.
    # Drain the single aggregate row before callers register a DataFrame on
    # the same connection. fetchone alone can leave a pending DuckDB result.
    rows = []
    for query in queries:
        rows.append(conn.execute(
            f"SELECT count(*), bit_xor(h), sum(hash(h)) FROM (SELECT hash(r) h FROM ({query}) r)",
            [day] * query.count("?"),
        ).fetchall()[0])
    return json.dumps(rows)


_DAILY_SEEDS = """
    SELECT code, arg_max(struct_pack(zt := is_zt, height := lianban_count), trade_date) AS prior
    FROM daily_bars WHERE trade_date < ? AND tradestatus = 1 GROUP BY code
"""


def daily_seeds(conn, start: str) -> dict[str, tuple[int, int]]:
    """Last traded, not last calendar, observation before a rolling window."""
    rows = conn.execute(f"SELECT code, prior.zt, prior.height FROM ({_DAILY_SEEDS})", [start])
    return {code: (zt or 0, height or 0) for code, zt, height in rows.fetchall()}


_STOCK_HISTORY = (
    "SELECT min(observed_at) FROM observation_batches",
    "SELECT v.*, b.observed_at FROM stock_meta_versions v JOIN observation_batches b USING (revision)",
)
_THEME_HISTORY = (
    "SELECT v.*, b.observed_at FROM concept_versions v JOIN observation_batches b USING (revision)",
)


def daily_window(start: str, cutoff: str, *, repairing: bool = False) -> RefreshWindow:
    sources = (
        *_STOCK_HISTORY,
        "SELECT * FROM daily_bars WHERE trade_date >= ?" + ("" if repairing else " AND tradestatus = 1"),
        _DAILY_SEEDS,
        "SELECT code, industry FROM stock_meta",
    )
    if repairing:
        # Corrections also read suspended rows and seed from the last stored
        # row, which need not be the last traded row used for market returns.
        sources += (
            "SELECT code, arg_max(lianban_count, trade_date) FROM daily_bars WHERE trade_date < ? GROUP BY code",
        )
    return RefreshWindow("daily", 4, start, cutoff, (), sources, (
        "SELECT * FROM hist_market_daily WHERE trade_date >= ?",
        "SELECT * FROM hist_industry_daily WHERE trade_date >= ?",
    ))


def prior_daily_dates_match(conn, cutoff: str) -> bool:
    """A missing or orphaned date in either rollup requires a wider rebuild."""
    return not conn.execute("""
        WITH dates AS (
            SELECT DISTINCT trade_date FROM daily_bars WHERE trade_date < ? AND tradestatus = 1
            UNION ALL SELECT trade_date FROM hist_market_daily WHERE trade_date < ?
            UNION ALL SELECT DISTINCT trade_date FROM hist_industry_daily WHERE trade_date < ?
        )
        SELECT trade_date FROM dates GROUP BY trade_date HAVING COUNT(*) <> 3 LIMIT 1
    """, [cutoff] * 3).fetchone()


def stale_daily_start(conn, target: str) -> str:
    """Check the last completed refresh, even when corrected prices leave turnover unchanged."""
    row = conn.execute("SELECT inputs FROM derived_refresh_state WHERE stage='daily'").fetchone()
    if not row:
        return target
    try:
        _, _, start, cutoff, _, _ = json.loads(row[0])
        if not all(isinstance(td, str) and (not td or (len(td) == 8 and td.isdigit()))
                   for td in (start, cutoff)) or not start <= cutoff <= target:
            return target
    except (TypeError, ValueError):
        return target
    receipt = daily_window(start, cutoff)
    if prior_daily_dates_match(conn, cutoff) and receipt.matches(conn, receipt.inputs(conn)):
        return ""
    return cutoff or conn.execute("SELECT min(trade_date) FROM daily_bars WHERE tradestatus=1").fetchone()[0] or target


def concept_window(start: str, min_members: int, max_members: int) -> RefreshWindow:
    return RefreshWindow("concepts", 2, start, start, (min_members, max_members), (
        *_STOCK_HISTORY, *_THEME_HISTORY,
        "SELECT trade_date, code, is_zt, lianban_count, touched_zt, pct_chg, amount "
        "FROM daily_bars WHERE trade_date >= ? AND tradestatus = 1 AND is_st = 0",
        "SELECT code, board FROM stock_meta",
        "SELECT concept_code, concept_name, member_count, is_noise FROM concept_meta",
        "SELECT concept_code, code FROM stock_concepts",
    ), ("SELECT * FROM concept_daily WHERE trade_date >= ?",))


class WaveRefresh(NamedTuple):
    start: str
    cutoff: str | None
    completed: str
    interrupted: bool

    @classmethod
    def plan(cls, conn, days: list[str], cutoff: str | None, prior_end: str | None, *, resume: bool):
        row = conn.execute("""
            SELECT completed_date, pending_start, pending_cutoff FROM wave_refresh_progress WHERE id=1
        """).fetchone()
        completed, pending_start, pending_cutoff = row or (prior_end or "", "", "")
        # A first attempt may have rolled back before inserting even one wave.
        # The retry still needs yesterday's state origin on a sliding horizon.
        start = min(days[0], pending_start) if resume and pending_start else days[0]
        if cutoff:
            # Quiet sessions can have no waves at all. A wave end date only
            # approximates completion on legacy databases without a checkpoint.
            first_new = next((day for day in days if day > completed), cutoff)
            cutoff = min(cutoff, first_new, pending_cutoff or cutoff)
            start = min(start, cutoff)
            # A sliding lookback can otherwise start in the middle of a
            # previous wave. Preserve the real launch as the replay anchor.
            anchor = conn.execute("""
                SELECT min(launch_date) FROM theme_waves WHERE launch_date < ? AND end_date >= ?
            """, [start, start]).fetchone()[0]
            start = anchor or start
        return cls(start, cutoff, completed, bool(pending_cutoff))

    def begin(self, conn) -> str:
        run_id = uuid4().hex
        conn.execute("INSERT OR REPLACE INTO wave_refresh_progress VALUES (1,?,?,?,?)",
                     [self.completed, self.start, self.cutoff or self.start, run_id])
        return run_id

    @staticmethod
    def finish(conn, run_id: str, target: str) -> None:
        changed = conn.execute("""
            UPDATE wave_refresh_progress
            SET completed_date=?, pending_start='', pending_cutoff='', run_id=''
            WHERE id=1 AND run_id=? RETURNING id
        """, [target, run_id]).fetchone()
        if not changed:
            raise RuntimeError("波段评分已有更新任务，保留最近一次成功的结果")


def wave_window(start: str, cutoff: str, min_launch_zt: int) -> RefreshWindow:
    return RefreshWindow("waves", 7, start, cutoff, (min_launch_zt,), (
        *_STOCK_HISTORY, *_THEME_HISTORY,
        "SELECT DISTINCT trade_date FROM daily_bars WHERE trade_date >= ?",
        "SELECT * FROM hist_market_daily WHERE trade_date >= ?",
        "SELECT * FROM concept_daily WHERE trade_date >= ?",
        "SELECT * FROM stock_concepts",
        "SELECT concept_code, is_noise FROM concept_meta",
        "SELECT code, name, limit_pct FROM stock_meta",
        "SELECT * FROM daily_bars WHERE trade_date >= ? AND tradestatus = 1 AND is_st = 0",
        "SELECT * FROM bars_5m WHERE trade_date >= ?",
    ), (
        "SELECT * FROM theme_waves",
        "SELECT * FROM dragon_candidates WHERE trade_date >= ? OR wave_id IN "
        "(SELECT wave_id FROM theme_waves WHERE end_date >= ?)",
    ))
