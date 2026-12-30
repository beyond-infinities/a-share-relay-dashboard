"""Resumable Baostock historical downloader, same-day TX incremental sync, smart gap backfill, and emotion engine."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any, Callable, Iterator

import numpy as np
import pandas as pd

from src.analytics import compute_emotion_score_and_phase
from src.common.price_limits import limit_prices
from src.common.baostock_client import (
    baostock_session,
    fetch_bs_table as _fetch_bs_table,
    LoginFailed,
    SourceUnavailable,
    read_with_retry,
)
from src.common.stock_codes import (
    classify_board_and_limit,
    is_a_share_bs_code as is_a_share_equity,
    normalize_code,
    to_bs_code,
)
from src.common.tx_quotes import daily_snapshot_rows, fetch_tx_spot_bars_batch
from src.config import get_default_bypass_proxy
from src.storage import availability
from src.storage.duckdb_bars import write_bar_labels
from src.storage.derived_state import (
    daily_seeds, daily_window, derived_transaction, market_totals, prior_daily_dates_match, stale_daily_start,
)
from src.db import DEFAULT_DB_PATH
from src.daily_coverage import DailyWindow, SmartRecovery, bulk_threshold, trading_window, validate_bars
from src.fetcher import get_recent_trade_dates
from src.history_store import (
    DEFAULT_HISTORY_DB_PATH,
    get_history_connection,
    init_history_db,
    load_daily_bars_coverage_summary,
    load_prev_lianban_map,
    load_stock_meta_codes,
    load_sync_checkpoints,
    upsert_daily_bars,
    upsert_stock_meta,
)

# Minimum extra prior trading days loaded during incremental emotion rebuild so
# per-stock shift(1) (prev_is_zt / prev_lianban) and 5-day rolling amount_ma5 match full rebuild.
_INCREMENTAL_EMOTION_WARMUP_DAYS = 15


@dataclass
class HistorySyncReport:
    total_stocks: int = 0
    synced_stocks: int = 0
    skipped_stocks: int = 0
    bars_written: int = 0
    rebuilt_days: int = 0
    errors: list[str] = field(default_factory=list)
    missing_dates: list[str] = field(default_factory=list)
    fetched_rows: int = 0
    overlap_rows: int = 0
    stopped_early: bool = False
    pending_snapshot_codes: list[str] = field(default_factory=list)


@dataclass
class DailyBarsGapStatus:
    target_date: str = ""
    duckdb_max_date: str = ""
    bulk_max_date: str = ""
    gap_trading_days: int = 0
    missing_dates: list[str] = field(default_factory=list)
    stock_meta_count: int = 0
    daily_bar_stock_count: int = 0
    latest_day_coverage: int = 0
    today_covered: bool = False
    needs_manual_backfill: bool = False
    suggested_backfill_days: int = 30
    strategy_tier: str = "up_to_date"


@dataclass
class DailyTxSyncReport:
    target_date: str = ""
    quote_date: str = ""
    skipped_reason: str = ""
    total_universe: int = 0
    fetched_quotes: int = 0
    active_written: int = 0
    suspended_written: int = 0
    bars_written: int = 0
    checkpoints_advanced: int = 0
    checkpoints_held_due_to_gap: int = 0
    meta_bootstrapped: int = 0
    rebuilt_days: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def failed(self) -> bool:
        if self.errors:
            return True
        if self.skipped_reason:
            return not self.skipped_reason.startswith("intraday")
        return not self.bars_written


@dataclass
class SmartGapSyncReport:
    target_date: str = ""
    strategy_tier: str = "up_to_date"
    gap_before: int = 0
    gap_after: int = 0
    missing_dates_before: list[str] = field(default_factory=list)
    missing_dates_after: list[str] = field(default_factory=list)
    tx_bars_written: int = 0
    bs_active_stocks_synced: int = 0
    bs_bars_written: int = 0
    rebuilt_days: int = 0
    needs_manual_backfill: bool = False
    suggested_backfill_days: int = 30
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    stopped_early: bool = False


def _shanghai_clock(value: datetime | None = None) -> datetime:
    zone = timezone(timedelta(hours=8))
    if value is None:
        return datetime.now(zone)
    return value.astimezone(zone) if value.tzinfo else value


def _norm_ymd(date_str: str | None) -> str:
    if not date_str:
        return ""
    return str(date_str).strip().replace("-", "").replace("/", "")[:8]


def _suggest_backfill_days(gap_days: int, default_days: int = 30) -> int:
    base = max(5, int(default_days))
    if gap_days <= base:
        return base
    if gap_days <= 60:
        return 60
    return 90


def _is_strict_next_weekday(prev_ymd: str, curr_ymd: str) -> bool:
    """Return True only when `prev_ymd` is the immediate non-holiday weekday before `curr_ymd`."""
    try:
        prev_dt = datetime.strptime(prev_ymd, "%Y%m%d")
        curr_dt = datetime.strptime(curr_ymd, "%Y%m%d")
    except ValueError:
        return False
    diff = (curr_dt - prev_dt).days
    if diff <= 0:
        return False
    if curr_dt.weekday() == 0:
        return diff <= 3
    return diff == 1


@contextmanager
def _connect_sqlite_readonly(db_path: Path | str) -> Iterator[sqlite3.Connection]:
    """Open SQLite in strict read-only URI mode so read helpers never acquire write locks or mutate WAL."""
    uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=15.0)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def annotate_bars_limit_and_lianban(
    df: pd.DataFrame,
    *,
    prev_lianban_map: dict[str, int] | None = None,
) -> pd.DataFrame:
    """Compute is_zt, is_dt, touched_zt (broken board), and consecutive lianban_count per stock.

    Optional `prev_lianban_map` seeds each stock's streak from the immediately preceding trading day
    so single-day or short-window syncs preserve accurate multi-board counts.
    """
    if df.empty:
        return df.copy()
    out = df.copy()
    out = out.sort_values(["code", "trade_date"], ascending=True).reset_index(drop=True)

    for col in ("open", "high", "low", "close", "preclose", "volume", "amount", "turnover", "pct_chg"):
        out[col] = pd.to_numeric(out[col], errors="coerce")
    out["is_st"] = pd.to_numeric(out.get("is_st", 0), errors="coerce").fillna(0).astype(int)
    out["tradestatus"] = pd.to_numeric(out.get("tradestatus", 1), errors="coerce").fillna(1).astype(int)

    board_limits = out["code"].astype(str).apply(lambda c: classify_board_and_limit(c)[1])
    eff_limit = np.where((out["is_st"] == 1) & (board_limits == 10.0), 5.0, board_limits)

    pre = out["preclose"].fillna(0.0).to_numpy(dtype=float)
    limit_up, limit_down = limit_prices(pre, eff_limit)

    close_arr = out["close"].fillna(0.0).to_numpy(dtype=float)
    high_arr = out["high"].fillna(0.0).to_numpy(dtype=float)

    valid = (out["tradestatus"].to_numpy() == 1) & np.isfinite(close_arr) & (close_arr > 0)
    is_zt = valid & (close_arr >= limit_up)
    is_dt = valid & (close_arr <= limit_down)
    touched_zt = valid & ~is_zt & np.isfinite(high_arr) & (high_arr >= limit_up)

    out["is_zt"] = is_zt.astype(int)
    out["is_dt"] = is_dt.astype(int)
    out["touched_zt"] = touched_zt.astype(int)

    # Compute consecutive limit-up streak per stock
    lianban = np.zeros(len(out), dtype=int)
    codes = out["code"].astype(str).to_numpy()
    zt_arr = out["is_zt"].to_numpy()
    streak = 0
    prev_code = ""
    for i in range(len(out)):
        c = codes[i]
        if c != prev_code:
            streak = int(prev_lianban_map.get(c, 0)) if prev_lianban_map else 0
            prev_code = c
        if zt_arr[i] == 1:
            streak += 1
        else:
            streak = 0
        lianban[i] = streak
    out["lianban_count"] = lianban
    return out


_BAR_LABELS = ["is_zt", "is_dt", "touched_zt", "lianban_count"]


def _label_corrections(conn, start: str) -> pd.DataFrame:
    """Recompute only derived labels, seeding streaks just before the repair window."""
    source = conn.execute(
        "SELECT * FROM daily_bars WHERE trade_date >= ? ORDER BY code, trade_date", [start]
    ).df()
    if source.empty:
        raise ValueError("判板修复窗口为空")
    seeds = dict(conn.execute(
        "SELECT code, arg_max(lianban_count, trade_date) FROM daily_bars WHERE trade_date < ? GROUP BY code",
        [start],
    ).fetchall())
    correct = annotate_bars_limit_and_lianban(source, prev_lianban_map=seeds)
    changed = source[_BAR_LABELS].ne(correct[_BAR_LABELS]).any(axis=1)
    return correct.loc[changed, ["code", "trade_date", *_BAR_LABELS]]


def summarize_traded_bars(bars: pd.DataFrame, seeds: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Derive the market and industry frames from code/date-ordered active bars."""
    bars = bars.copy()
    bars["prev_is_zt"] = bars.groupby("code")["is_zt"].shift(1).fillna(0).astype(int)
    bars["prev_lianban"] = bars.groupby("code")["lianban_count"].shift(1).fillna(0).astype(int)
    if seeds:
        # The warm-up is measured in market sessions. A suspension can be longer.
        first = ~bars["code"].duplicated()
        bars.loc[first, ["prev_is_zt", "prev_lianban"]] = np.asarray(
            [seeds.get(code, (0, 0)) for code in bars.loc[first, "code"]], dtype=int,
        )

    # 1. Industry daily strength + rank_by_zt
    bars["is_lianban"] = bars["lianban_count"] >= 2
    ind_daily = (
        bars.groupby(["trade_date", "industry"], as_index=False)
        .agg(
            zt_count=("is_zt", "sum"),
            lianban_count=("is_lianban", "sum"),
            max_height=("lianban_count", "max"),
            avg_pct=("pct_chg", "mean"),
            total_amount=("amount", "sum"),
        )
    )
    ind_daily["avg_pct"] = ind_daily["avg_pct"].fillna(0.0).round(2)
    ind_daily["total_amount"] = ind_daily["total_amount"].fillna(0.0)
    ind_daily = ind_daily.sort_values(
        ["trade_date", "zt_count", "lianban_count", "avg_pct", "industry"],
        ascending=[True, False, False, False, True],
    )
    ind_daily["rank_by_zt"] = ind_daily.groupby("trade_date").cumcount() + 1

    # 2. Market daily summary
    mkt_rows: list[dict[str, Any]] = []
    ind_top_map: dict[str, list[dict[str, Any]]] = {}
    for td, grp in ind_daily[ind_daily["zt_count"] > 0].groupby("trade_date"):
        top5 = grp.head(5)
        ind_top_map[str(td)] = [
            {"industry": str(r["industry"]), "zt_count": int(r["zt_count"]), "lianban_count": int(r["lianban_count"])}
            for _, r in top5.iterrows()
        ]

    for td, day_df in bars.groupby("trade_date", sort=True):
        td_str = str(td)
        totals = market_totals(day_df)
        denom = totals["zt_count"] + totals["zb_count"]
        zb_rate = round(totals["zb_count"] / denom * 100.0, 1) if denom > 0 else 0.0

        prev_zt = day_df[day_df["prev_is_zt"] == 1]
        prev_zt_avg_pct = round(float(prev_zt["pct_chg"].mean()), 2) if not prev_zt.empty else 0.0
        prev_zt_win_rate = round(float((prev_zt["pct_chg"] > 0).mean() * 100.0), 1) if not prev_zt.empty else 0.0

        prev_lb = day_df[day_df["prev_lianban"] >= 2]
        if not prev_lb.empty:
            prev_lb_avg_pct = round(float(prev_lb["pct_chg"].mean()), 2)
            promo_lb_rate = round(float((prev_lb["is_zt"] == 1).mean() * 100.0), 1)
        else:
            prev_lb_avg_pct = prev_zt_avg_pct
            promo_lb_rate = None

        t1 = day_df[day_df["prev_lianban"] == 1]
        promo_12 = round(float((t1["is_zt"] == 1).mean() * 100.0), 1) if not t1.empty else None
        t2 = day_df[day_df["prev_lianban"] == 2]
        promo_23 = round(float((t2["is_zt"] == 1).mean() * 100.0), 1) if not t2.empty else None

        metrics = {
            "max_height": totals["max_height"],
            "zt_count": totals["zt_count"],
            "dt_count": totals["dt_count"],
            "zb_rate": zb_rate,
            "prev_lb_avg_pct": prev_lb_avg_pct,
            "promo_lb_rate": promo_lb_rate,
            "promo_1_to_2_rate": promo_12,
        }
        score, phase = compute_emotion_score_and_phase(metrics)

        mkt_rows.append(
            {
                "trade_date": td_str,
                **totals,
                "zb_rate": zb_rate,
                "prev_zt_avg_pct": prev_zt_avg_pct,
                "prev_lb_avg_pct": prev_lb_avg_pct,
                "prev_zt_win_rate": prev_zt_win_rate,
                "promo_1_to_2_rate": promo_12,
                "promo_2_to_3_rate": promo_23,
                "promo_lb_rate": promo_lb_rate,
                "emotion_score": score,
                "emotion_phase": phase,
                "top_industries_json": json.dumps(ind_top_map.get(td_str, []), ensure_ascii=False),
            }
        )

    mkt_df = pd.DataFrame(mkt_rows).sort_values("trade_date").reset_index(drop=True)
    mkt_df["amount_ma5"] = mkt_df["total_amount"].rolling(5, min_periods=1).mean().round(2)
    mkt_df["amount_ratio_ma5"] = (
        (mkt_df["total_amount"] / mkt_df["amount_ma5"]).where(mkt_df["amount_ma5"] > 0, 1.0).round(2)
    )

    cols_mkt = [
        "trade_date",
        "zt_count",
        "lianban_count",
        "dt_count",
        "zb_count",
        "zb_rate",
        "max_height",
        "up_count",
        "down_count",
        "total_amount",
        "amount_ma5",
        "amount_ratio_ma5",
        "prev_zt_avg_pct",
        "prev_lb_avg_pct",
        "prev_zt_win_rate",
        "promo_1_to_2_rate",
        "promo_2_to_3_rate",
        "promo_lb_rate",
        "emotion_score",
        "emotion_phase",
        "top_industries_json",
    ]
    mkt_df = mkt_df[cols_mkt]
    return mkt_df, ind_daily


def rebuild_historical_emotion(
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
    *,
    incremental_days: int | None = None,
    reconcile_from: str | None = None,
    only_dates: list[str] | None = None,
) -> int:
    """Reconstruct hist_market_daily and hist_industry_daily from stored daily_bars in DuckDB.

    When `incremental_days` is provided (and existing `hist_market_daily` is non-empty with more history
    than `incremental_days`), only loads the recent `incremental_days + warmup` window and atomically
    replaces `trade_date >= target_start_td`. Explicit maintenance can reconcile stored daily labels
    and both rollups in the same transaction. Normal refreshes do not rewrite historical labels.
    """
    if only_dates is not None and (not only_dates or reconcile_from is not None):
        raise ValueError("定日汇总需要明确日期，不能同时重写判板标签")
    init_history_db(db_path)

    target_start_td: str | None = None
    load_start_td: str | None = None

    with get_history_connection(db_path) as conn:
        if incremental_days is not None and int(incremental_days) > 0:
            inc_n = int(incremental_days)
            existing_mkt_cnt = int(conn.execute("SELECT COUNT(*) FROM hist_market_daily").fetchone()[0] or 0)
            if existing_mkt_cnt > 0:
                td_rows = conn.execute(
                    """
                    SELECT DISTINCT trade_date
                    FROM daily_bars
                    WHERE tradestatus = 1
                    ORDER BY trade_date DESC
                    LIMIT ?
                    """,
                    [inc_n + _INCREMENTAL_EMOTION_WARMUP_DAYS],
                ).fetchall()
                recent_tds = sorted(str(r[0]) for r in td_rows if r[0])
                if len(recent_tds) > inc_n:
                    cand_target = recent_tds[-inc_n]
                    if prior_daily_dates_match(conn, cand_target):
                        target_start_td = cand_target
                        load_start_td = recent_tds[0]

        receipt = daily_window(load_start_td or "", target_start_td or "", repairing=reconcile_from is not None)
        inputs = receipt.inputs(conn)
        # Explicit repairs and forced full rebuilds never reuse a prior result.
        if (only_dates is None and reconcile_from is None and incremental_days
                and incremental_days > 0 and receipt.matches(conn, inputs)):
            return 0

        corrections = pd.DataFrame()
        if reconcile_from is not None:
            start = datetime.strptime(reconcile_from, "%Y%m%d").strftime("%Y%m%d")
            if target_start_td and start < target_start_td:
                raise ValueError("判板修复范围超出汇总窗口")
            corrections = _label_corrections(conn, start)

        seeds = daily_seeds(conn, load_start_td) if load_start_td else {}
        availability.install_views(conn)
        bars = conn.execute(
            """
            SELECT b.trade_date, b.code, b.close, b.preclose, b.amount, b.pct_chg,
                   b.tradestatus, b.is_zt, b.is_dt, b.touched_zt, b.lianban_count,
                   COALESCE(NULLIF(m.industry, ''), '未分类') AS industry
            FROM daily_bars b
            LEFT JOIN dated_stocks m ON b.code = m.code
                AND b.trade_date >= m.valid_from AND b.trade_date < m.valid_to
            WHERE b.tradestatus = 1 AND b.trade_date >= ?
            ORDER BY b.code ASC, b.trade_date ASC
            """, [load_start_td or ""],
        ).df()

    if bars.empty:
        if only_dates is not None:
            raise ValueError("没有可汇总的目标日行情")
        with derived_transaction(db_path) as conn:
            receipt.require_current(conn, inputs)
            if conn.execute("SELECT 1 FROM daily_bars WHERE tradestatus=1 LIMIT 1").fetchone():
                raise RuntimeError("重算期间日线范围发生变化")
            conn.execute("DELETE FROM hist_industry_daily")
            conn.execute("DELETE FROM hist_market_daily")
            conn.execute("DELETE FROM derived_refresh_state WHERE stage='daily'")
        return 0

    if not corrections.empty:
        keys = ["code", "trade_date"]
        bars = bars.set_index(keys)
        labels = corrections.set_index(keys)
        changed = bars.index.intersection(labels.index)
        bars.loc[changed, _BAR_LABELS] = labels.loc[changed, _BAR_LABELS].to_numpy(dtype=np.int32)
        bars = bars.reset_index()

    mkt_df, ind_daily = summarize_traded_bars(bars, seeds)

    if only_dates is not None:
        if not set(only_dates).issubset(mkt_df.trade_date):
            raise ValueError("汇总窗口未覆盖已核对日期")
        mkt_df = mkt_df[mkt_df.trade_date.isin(only_dates)].reset_index(drop=True)
        ind_daily = ind_daily[ind_daily.trade_date.isin(only_dates)].reset_index(drop=True)
        return _publish_daily_dates(db_path, only_dates, (mkt_df, ind_daily), receipt, inputs)
    elif target_start_td is not None:
        mkt_df = mkt_df[mkt_df["trade_date"] >= target_start_td].reset_index(drop=True)
        ind_daily = ind_daily[ind_daily["trade_date"] >= target_start_td].reset_index(drop=True)

    with get_history_connection(db_path) as conn:
        conn.execute("BEGIN TRANSACTION")
        try:
            receipt.require_current(conn, inputs)
            if not corrections.empty:
                write_bar_labels(conn, corrections)
            if target_start_td is not None:
                conn.execute("DELETE FROM hist_market_daily WHERE trade_date >= ?", [target_start_td])
            else:
                conn.execute("DELETE FROM hist_market_daily")
            conn.register("tmp_mkt", mkt_df)
            cols_mkt = list(mkt_df.columns)
            conn.execute(
                f"INSERT INTO hist_market_daily ({', '.join(cols_mkt)}) SELECT {', '.join(cols_mkt)} FROM tmp_mkt"
            )
            conn.unregister("tmp_mkt")

            if target_start_td is not None:
                conn.execute("DELETE FROM hist_industry_daily WHERE trade_date >= ?", [target_start_td])
            else:
                conn.execute("DELETE FROM hist_industry_daily")
            conn.register("tmp_ind", ind_daily)
            conn.execute(
                """
                INSERT INTO hist_industry_daily
                (trade_date, industry, zt_count, lianban_count, max_height, avg_pct, total_amount, rank_by_zt)
                SELECT trade_date, industry, zt_count, lianban_count, max_height, avg_pct, total_amount, rank_by_zt
                FROM tmp_ind
                """
            )
            conn.unregister("tmp_ind")
            if reconcile_from is None:
                receipt.remember(conn, inputs)
            else:
                conn.execute("DELETE FROM derived_refresh_state WHERE stage='daily'")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    return len(mkt_df)


def _publish_daily_dates(db_path, days, frames, receipt, inputs, *, expected=None):
    """Atomically publish only named rollups. A repair also pins the old rows and keeps pending work."""
    tables = ("hist_market_daily", "hist_industry_daily")
    if not days or len(frames) != 2 or any(set(frame.trade_date) != set(days) for frame in frames):
        raise ValueError("汇总结果与授权日期不符")
    with derived_transaction(db_path) as conn:
        receipt.require_current(conn, inputs)
        for i, table in enumerate(tables):
            where = " WHERE trade_date IN (SELECT unnest(?))"
            query = "SELECT * FROM " + table + where + " ORDER BY ALL"
            if expected is not None and not conn.execute(query, [days]).df().equals(expected[i]):
                raise ValueError("原汇总已变化，停止恢复")
            conn.register("rollup_rows", frames[i])
            conn.execute("DELETE FROM " + table + where, [days])
            conn.execute("INSERT INTO " + table + " BY NAME SELECT * FROM rollup_rows")
            conn.unregister("rollup_rows")
            if expected is not None and not conn.execute(query, [days]).df().equals(frames[i]):
                raise ValueError("汇总恢复结果未通过逐行核对")
        conn.execute("DELETE FROM derived_refresh_state WHERE stage='daily'")
        if expected is None:
            conn.execute("DELETE FROM derived_refresh_state WHERE stage IN (SELECT unnest(?))",
                         [["backfill:" + d for d in days]])
    return len(frames[0])


def sync_stock_meta(
    *,
    codes: list[str] | None = None,
    end_date: str | None = None,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
    bs_client: Any | None = None,
    timeout: float = 20.0,
    persist: bool = True,
) -> pd.DataFrame:
    """Read the roster as of the session. A preview must not initialize or write a store."""
    if persist:
        init_history_db(db_path)
    target_end_dt = pd.to_datetime(end_date).to_pydatetime() if end_date else _shanghai_clock()
    if not end_date and target_end_dt.hour < 15:
        target_end_dt = target_end_dt - timedelta(days=1)

    def _run_with_bs(bs: Any) -> pd.DataFrame:
        ind_df = read_with_retry(bs, bs.query_stock_industry)
        if ind_df.empty or not {"code", "industry"} <= set(ind_df):
            raise ValueError("行业数据不完整，保留原有元数据。")
        ind_map: dict[str, tuple[str, str]] = {}
        if not ind_df.empty:
            for r in ind_df.itertuples(index=False):
                ind_map[str(r.code)] = (str(getattr(r, "code_name", "")), str(r.industry))

        meta_rows: list[dict[str, Any]] = []
        roster_date = None
        if codes:
            bs_codes = sorted({to_bs_code(c) for c in codes if str(c or "").strip()})
            for bc in bs_codes:
                short_c = bc.split(".", 1)[1]
                board, lim = classify_board_and_limit(short_c)
                nm, ind = ind_map.get(bc, ("", ""))
                meta_rows.append(
                    {"code": short_c, "bs_code": bc, "name": nm, "industry": ind, "board": board, "limit_pct": lim}
                )
        else:
            probe_day = target_end_dt.strftime("%Y-%m-%d")

            def roster_query():
                nonlocal roster_date
                result = bs.query_all_stock(day=probe_day)
                if result.error_code == "0" and getattr(result, "day", probe_day) != probe_day:
                    raise ValueError("股票名单日期与目标交易日不符。")
                roster_date = probe_day.replace("-", "") if getattr(result, "day", None) == probe_day else None
                return result

            all_df = read_with_retry(bs, roster_query)
            if all_df.empty or "code" not in all_df or all_df["code"].duplicated().any():
                raise ValueError("目标交易日股票名单为空或有重复，保留原有元数据。")

            for r in all_df.itertuples(index=False):
                bc = str(r.code)
                if not is_a_share_equity(bc):
                    continue
                short_c = bc.split(".", 1)[1]
                board, lim = classify_board_and_limit(short_c)
                ind_name, ind = ind_map.get(bc, ("", ""))
                name = str(getattr(r, "code_name", "")) or ind_name
                meta_rows.append(
                    {"code": short_c, "bs_code": bc, "name": name, "industry": ind, "board": board, "limit_pct": lim}
                )

        if not meta_rows:
            return pd.DataFrame(columns=["code", "bs_code", "name", "industry", "board", "limit_pct"])
        meta_df = pd.DataFrame(meta_rows).drop_duplicates(subset=["code"]).reset_index(drop=True)
        if not codes:
            meta_df.attrs["market_date"] = probe_day.replace("-", "")
        if persist:
            upsert_stock_meta(meta_df, db_path=db_path, roster_date=roster_date,
                              source="baostock_targeted" if codes else "baostock_directory")
        return meta_df

    if bs_client is not None:
        return _run_with_bs(bs_client)
    with baostock_session(timeout=timeout) as bs:
        return _run_with_bs(bs)


def collect_active_core_codes(
    *,
    lookback_days: int = 7,
    db_path: Path | str = DEFAULT_DB_PATH,
    history_db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> list[str]:
    """Collect the high-priority active A-share universe (~200-550 stocks) for fast gap backfill.

    Includes recent non-ST ZT stocks in DuckDB (`lookback_days` calendar days), recent ZT/ZB/DT pools
    in SQLite (`min(lookback_days, 5)` trading days), severe-anomaly QFQ candidates,
    user `CUSTOM_*` curated themes, and user trade executions.
    """
    codes: set[str] = set()
    lb = max(1, int(lookback_days))

    if Path(history_db_path).exists():
        cov = load_daily_bars_coverage_summary(recent_limit=30, db_path=history_db_path)
        anchor_td = cov["bulk_max_date"] or cov["duckdb_max_date"]
        with get_history_connection(history_db_path, read_only=True) as conn:
            if anchor_td:
                cutoff = (datetime.strptime(str(anchor_td), "%Y%m%d") - timedelta(days=lb)).strftime("%Y%m%d")
                act_rows = conn.execute(
                    """
                    SELECT DISTINCT code
                    FROM daily_bars
                    WHERE trade_date >= ?
                      AND tradestatus = 1
                      AND is_zt = 1
                      AND is_st = 0
                    """,
                    [cutoff],
                ).fetchall()
                codes.update(normalize_code(str(r[0])) for r in act_rows if r[0])

            qfq_rows = conn.execute("SELECT DISTINCT code FROM recent_qfq_bars").fetchall()
            codes.update(normalize_code(str(r[0])) for r in qfq_rows if r[0])

            custom_rows = conn.execute(
                "SELECT DISTINCT code FROM stock_concepts WHERE concept_code LIKE 'CUSTOM_%'"
            ).fetchall()
            codes.update(normalize_code(str(r[0])) for r in custom_rows if r[0])

    if Path(db_path).exists():
        try:
            with _connect_sqlite_readonly(db_path) as conn:
                pool_days = min(lb, 5)
                try:
                    date_rows = conn.execute(
                        "SELECT trade_date FROM daily_summary ORDER BY trade_date DESC LIMIT ?",
                        [pool_days],
                    ).fetchall()
                    dates = [str(r["trade_date"]) for r in date_rows if r["trade_date"]]
                except sqlite3.OperationalError:
                    dates = []
                if dates:
                    ph = ", ".join(["?"] * len(dates))
                    for tbl in ("zt_pool", "prev_zt_pool", "zb_pool", "dt_pool"):
                        try:
                            rows = conn.execute(
                                f"SELECT DISTINCT code FROM {tbl} WHERE trade_date IN ({ph})",
                                dates,
                            ).fetchall()
                            codes.update(normalize_code(str(r["code"])) for r in rows if r["code"])
                        except sqlite3.OperationalError:
                            pass
                try:
                    tr_rows = conn.execute("SELECT DISTINCT code FROM trade_executions").fetchall()
                    codes.update(normalize_code(str(r["code"])) for r in tr_rows if r["code"])
                except sqlite3.OperationalError:
                    pass
        except sqlite3.Error:
            pass

    return sorted(c for c in codes if c.isdigit() and is_a_share_equity(to_bs_code(c)))


def _load_local_trade_dates_union(
    cov: dict[str, Any],
    *,
    market_db_path: Path | str = DEFAULT_DB_PATH,
    lookback_window: int = 40,
    as_of: str | None = None,
) -> list[str]:
    dates: set[str] = set()
    dates.update(str(d) for d in cov.get("recent_index_dates", []) if d)
    dates.update(str(d) for d in cov.get("day_counts", {}).keys() if d)
    if Path(market_db_path).exists():
        try:
            with _connect_sqlite_readonly(market_db_path) as conn:
                rows = conn.execute(
                    "SELECT trade_date FROM daily_summary WHERE trade_date <= ? ORDER BY trade_date DESC LIMIT ?",
                    [as_of or "99991231", max(10, int(lookback_window))],
                ).fetchall()
                dates.update(str(r["trade_date"]) for r in rows if r["trade_date"])
        except sqlite3.Error:
            pass
    return sorted(d for d in dates if len(d) == 8 and d.isdigit())


def compute_daily_bars_gap_from_coverage(
    cov: dict[str, Any],
    *,
    cal_dates: list[str] | None = None,
    target_date: str | None = None,
    lookback_window: int = 35,
    max_auto_gap_days: int = 7,
    default_backfill_days: int = 30,
) -> DailyBarsGapStatus:
    """Pure offline computation of `DailyBarsGapStatus` from a pre-fetched DuckDB coverage summary."""
    win = max(10, int(lookback_window))
    target_ymd = _norm_ymd(target_date)
    clean_cal = sorted({_norm_ymd(d) for d in (cal_dates or []) if _norm_ymd(d)})

    if target_ymd:
        clean_cal = [d for d in clean_cal if d <= target_ymd]
        if target_ymd not in clean_cal:
            clean_cal = sorted(set(clean_cal) | {target_ymd})
    else:
        target_ymd = clean_cal[-1] if clean_cal else _shanghai_clock().strftime("%Y%m%d")
        if target_ymd not in clean_cal:
            clean_cal = sorted(set(clean_cal) | {target_ymd})

    eval_cal = clean_cal[-win:]
    day_counts: dict[str, int] = cov.get("day_counts", {}) or {}
    threshold = max(1, int(cov.get("bulk_threshold", 1) or 1))
    bulk_min = str(cov.get("bulk_min_date") or "")
    bulk_max = str(cov.get("bulk_max_date") or "")
    bar_stock_cnt = int(cov.get("daily_bar_stock_count", 0) or 0)
    latest_cov = int(day_counts.get(target_ymd, 0))
    today_covered = bool(bar_stock_cnt > 0 and latest_cov >= threshold)

    if not bulk_min:
        missing_dates = [d for d in eval_cal if d <= target_ymd]
        gap_n = len(missing_dates)
        return DailyBarsGapStatus(
            target_date=target_ymd,
            duckdb_max_date=str(cov.get("duckdb_max_date") or ""),
            bulk_max_date="",
            gap_trading_days=gap_n,
            missing_dates=missing_dates,
            stock_meta_count=int(cov.get("stock_meta_count", 0) or 0),
            daily_bar_stock_count=bar_stock_cnt,
            latest_day_coverage=latest_cov,
            today_covered=False,
            needs_manual_backfill=True,
            suggested_backfill_days=_suggest_backfill_days(gap_n, default_backfill_days),
            strategy_tier="empty_init",
        )

    eval_dates = [d for d in eval_cal if bulk_min <= d <= target_ymd]
    missing_dates = [d for d in eval_dates if int(day_counts.get(d, 0)) < threshold]

    # Cold-start history-depth guard: if the database starts strictly after the calendar window
    # with > max_auto_gap_days missing leading trading days (e.g. Day 1, Day 2, ... after TX-only sync),
    # keep those leading dates in missing_dates so needs_manual_backfill remains True until backfilled.
    prior_before_bulk = [d for d in eval_cal if d < bulk_min]
    if len(prior_before_bulk) > int(max_auto_gap_days):
        missing_dates = sorted(set(prior_before_bulk) | set(missing_dates))

    gap_n = len(missing_dates)

    if gap_n == 0:
        tier = "up_to_date"
        needs_manual = False
    elif gap_n == 1 and not today_covered:
        tier = "tx_only"
        needs_manual = False
    elif gap_n <= int(max_auto_gap_days):
        tier = "up_to_date" if today_covered else "tx_plus_active_bs"
        needs_manual = False
    else:
        tier = "tx_only_warn_backfill"
        needs_manual = True

    return DailyBarsGapStatus(
        target_date=target_ymd,
        duckdb_max_date=str(cov.get("duckdb_max_date") or ""),
        bulk_max_date=bulk_max,
        gap_trading_days=gap_n,
        missing_dates=missing_dates,
        stock_meta_count=int(cov.get("stock_meta_count", 0) or 0),
        daily_bar_stock_count=bar_stock_cnt,
        latest_day_coverage=latest_cov,
        today_covered=today_covered,
        needs_manual_backfill=needs_manual,
        suggested_backfill_days=_suggest_backfill_days(gap_n, default_backfill_days),
        strategy_tier=tier,
    )


def detect_daily_bars_gap(
    *,
    target_date: str | None = None,
    recent_trade_dates: list[str] | None = None,
    lookback_window: int = 35,
    max_auto_gap_days: int = 7,
    default_backfill_days: int = 30,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
    market_db_path: Path | str = DEFAULT_DB_PATH,
    bypass_proxy: bool | None = None,
    allow_network_calendar: bool = False,
) -> DailyBarsGapStatus:
    """Inspect DuckDB `daily_bars` bulk coverage and classify missing trading-day gaps (offline-first).

    Uses a 50% universe coverage threshold per day so a handful of single-stock K-line syncs never mask
    a market-wide gap, and detects both trailing gaps and interior gaps left after a TX-only snapshot.
    """
    win = max(10, int(lookback_window))
    target_ymd = _norm_ymd(target_date)
    cov = load_daily_bars_coverage_summary(recent_limit=max(60, win + 15), db_path=db_path, as_of=target_ymd)

    cal_dates: list[str] = []
    if recent_trade_dates is not None:
        cal_dates = sorted({_norm_ymd(d) for d in recent_trade_dates if _norm_ymd(d)})
    else:
        if allow_network_calendar:
            bp = get_default_bypass_proxy() if bypass_proxy is None else bool(bypass_proxy)
            try:
                cal_dates = get_recent_trade_dates(count=win, end_date=target_ymd or None, bypass_proxy=bp)
            except Exception:
                cal_dates = []
        if not cal_dates:
            cal_dates = _load_local_trade_dates_union(
                cov,
                market_db_path=market_db_path,
                lookback_window=win,
                as_of=target_ymd,
            )

    return compute_daily_bars_gap_from_coverage(
        cov,
        cal_dates=cal_dates,
        target_date=target_ymd or None,
        lookback_window=win,
        max_auto_gap_days=max_auto_gap_days,
        default_backfill_days=default_backfill_days,
    )


def sync_daily_bars_today_tx(
    *,
    target_date: str | None = None,
    prev_trade_date: str | None = None,
    codes: list[str] | None = None,
    bypass_proxy: bool | None = None,
    chunk_size: int = 75,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
    rebuild_emotion: bool = True,
    now_dt: datetime | None = None,
    force_intraday: bool = False,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> DailyTxSyncReport:
    """Sync same-day whole-market OHLCV daily bars via zero-WAF batched `qt.gtimg.cn` (~70 HTTP calls).

    Enforces strict close-time guards (rejecting writes before 15:00 CST or intraday quote timestamps),
    suspended-stock zero-price guards (`tradestatus = 0` with positive ref price), single-SQL lianban
    continuation, and gap-aware `sync_checkpoint` advancement.
    """
    init_history_db(db_path)
    now = _shanghai_clock(now_dt)
    today_ymd = now.strftime("%Y%m%d")
    target_ymd = _norm_ymd(target_date) or today_ymd
    prev_td = _norm_ymd(prev_trade_date)
    report = DailyTxSyncReport(target_date=target_ymd)
    if target_ymd > today_ymd:
        report.skipped_reason = "future_target"
        return report

    # 1. Local clock pre-close guard (never write unclosed intraday prices to daily_bars)
    if (not force_intraday) and (target_ymd == today_ymd) and (now.hour < 15):
        report.skipped_reason = "intraday_before_close"
        return report

    # 2. Resolve universe (auto-bootstrap stock_meta on cold start)
    if codes is not None:
        universe_codes = sorted({normalize_code(c) for c in codes if str(c or "").strip()})
    else:
        meta_codes = load_stock_meta_codes(db_path=db_path)
        if not meta_codes:
            meta_df = sync_stock_meta(end_date=target_ymd, db_path=db_path)
            report.meta_bootstrapped = len(meta_df)
            meta_codes = sorted(meta_df["code"].astype(str).tolist()) if not meta_df.empty else []
        universe_codes = [c for c in meta_codes if is_a_share_equity(to_bs_code(c))]

    report.total_universe = len(universe_codes)
    if not universe_codes:
        report.skipped_reason = "empty_universe"
        return report

    # 3. Batched Tencent spot fetch (~70 HTTP calls for 5,200+ stocks, zero WAF)
    bp = get_default_bypass_proxy() if bypass_proxy is None else bool(bypass_proxy)
    raw_quotes = fetch_tx_spot_bars_batch(
        universe_codes,
        bypass_proxy=bp,
        chunk_size=chunk_size,
        include_suspended=True,
        errors_out=report.errors,
        progress_cb=progress_cb,
    )
    report.fetched_quotes = len(raw_quotes)
    if not raw_quotes:
        report.skipped_reason = "no_quotes_returned"
        return report

    # Only valid rows from the requested day and universe count toward coverage.
    effective_date, clean_rows, reason = daily_snapshot_rows(
        raw_quotes, universe_codes, target_ymd, allow_intraday=force_intraday,
        today=today_ymd, errors=report.errors,
    )
    report.quote_date = effective_date
    if reason:
        report.skipped_reason = reason
        return report

    # A quote snapshot must never turn a known trading session into a halt
    # or replace a verified halt with a live price.
    with get_history_connection(db_path, read_only=True) as conn:
        existing = dict(conn.execute("""
            SELECT code, tradestatus FROM daily_bars WHERE trade_date=?
              AND (tradestatus=0 OR (tradestatus=1 AND close>0 AND volume>0))
        """, [effective_date]).fetchall())
    bars_df = pd.DataFrame(clean_rows)
    prior = bars_df["code"].map(existing)
    conflict = prior.notna() & prior.ne(bars_df["tradestatus"])
    if conflict.any():
        report.errors.append(f"快照与已有交易状态冲突 {int(conflict.sum())} 只，保留原记录。")
        bars_df = bars_df.loc[~conflict]
    if len(bars_df) < bulk_threshold(report.total_universe):
        report.skipped_reason = "partial_batch_failure"
        return report

    report.active_written = int((bars_df["tradestatus"] == 1).sum())
    report.suspended_written = int((bars_df["tradestatus"] == 0).sum())

    # 7. Fast single-SQL lianban continuation + limit flags
    prev_lb_map = load_prev_lianban_map(
        effective_date,
        prev_trade_date=prev_td or None,
        strict_consecutive=not bool(prev_td),
        db_path=db_path,
    )
    annotated = annotate_bars_limit_and_lianban(bars_df, prev_lianban_map=prev_lb_map)

    # 8. Gap-aware checkpoint advancement (NEVER advance checkpoint across an unfilled multi-day gap)
    existing_cps = load_sync_checkpoints(db_path=db_path)
    cps_to_advance: list[tuple[str, str, int]] = []
    for code in annotated["code"].astype(str).tolist():
        last_done = existing_cps.get(code, "")
        if last_done >= effective_date:
            continue
        if prev_td:
            if last_done >= prev_td:
                cps_to_advance.append((code, effective_date, 1))
            else:
                report.checkpoints_held_due_to_gap += 1
        else:
            if last_done and _is_strict_next_weekday(last_done, effective_date):
                cps_to_advance.append((code, effective_date, 1))
            else:
                report.checkpoints_held_due_to_gap += 1

    report.bars_written = upsert_daily_bars(annotated, db_path=db_path, checkpoints=cps_to_advance,
                                            source="tx_daily")
    report.checkpoints_advanced = len(cps_to_advance)

    # 9. Fast incremental emotion rebuild
    if rebuild_emotion and report.bars_written > 0 and not report.errors:
        report.rebuilt_days = rebuild_historical_emotion(db_path=db_path, incremental_days=5)

    return report


def _load_existing_meta_subset(codes: list[str], db_path: Path | str) -> pd.DataFrame:
    if not codes or not Path(db_path).exists():
        return pd.DataFrame()
    ph = ", ".join(["?"] * len(codes))
    with get_history_connection(db_path, read_only=True) as conn:
        return conn.execute(
            f"SELECT code, bs_code, name, industry, board, limit_pct FROM stock_meta WHERE code IN ({ph})",
            codes,
        ).df()


def _flush_baostock_batch(
    batch_raw: list[pd.DataFrame],
    batch_bounds: list[tuple[str, str, str]],
    batch_cps: list[tuple[str, str, int]],
    *,
    report: HistorySyncReport,
    end_ymd: str,
    db_path: Path | str,
    source: str = "baostock_refresh",
) -> int:
    """Annotate and upsert a Baostock batch with exact prior-day lianban seeding and tail-bar re-annotation.

    Runs in ONE DuckDB read connection per batch (never per stock):
    1. Seeds each stock's streak from its immediate prior bar strictly `< first_td` (prevents overlap resets).
    2. Re-attach cached rows between holes and after the last gap to carry forward streaks.
    """
    if not batch_raw:
        return 0

    merged_raw = pd.concat(batch_raw, ignore_index=True)
    bounds_df = pd.DataFrame(batch_bounds, columns=["code", "first_td", "max_td"]).drop_duplicates(
        subset=["code"], keep="last"
    )
    first_map = {str(r["code"]): str(r["first_td"]) for _, r in bounds_df.iterrows()}

    prev_lb_map: dict[str, int] = {}
    tail_df = pd.DataFrame()
    if Path(db_path).exists():
        with get_history_connection(db_path, read_only=True) as conn:
            conn.register("tmp_bounds", bounds_df)
            prev_rows = conn.execute(
                """
                SELECT b.code, MAX(b.trade_date) AS prev_td, arg_max(b.lianban_count, b.trade_date) AS prev_lb
                FROM daily_bars b
                INNER JOIN tmp_bounds t ON b.code = t.code AND b.trade_date < t.first_td
                GROUP BY b.code
                """
            ).fetchall()
            tail_df = conn.execute(
                """
                SELECT b.trade_date, b.code, b.open, b.high, b.low, b.close, b.preclose,
                       b.volume, b.amount, b.turnover, b.pct_chg, b.is_st, b.tradestatus,
                       b.is_zt, b.is_dt, b.touched_zt, b.lianban_count
                FROM daily_bars b
                INNER JOIN tmp_bounds t ON b.code = t.code AND b.trade_date >= t.first_td AND b.trade_date <= ?
                ORDER BY b.code ASC, b.trade_date ASC
                """,
                [end_ymd],
            ).df()
            conn.unregister("tmp_bounds")

        for code_val, prev_td, prev_lb in prev_rows:
            c = str(code_val).zfill(6)
            lb_val = int(prev_lb or 0)
            if lb_val <= 0 or not prev_td:
                continue
            f_td = first_map.get(c, "")
            try:
                gap_cal = (datetime.strptime(f_td, "%Y%m%d") - datetime.strptime(str(prev_td), "%Y%m%d")).days
            except ValueError:
                gap_cal = 999
            if 0 < gap_cal <= 12:
                prev_lb_map[c] = lb_val

    keys = ["code", "trade_date"]
    remote = pd.MultiIndex.from_frame(merged_raw[keys])
    if not tail_df.empty:
        report.overlap_rows += len(merged_raw[keys].merge(tail_df[keys], on=keys))
        merged_raw = pd.concat([merged_raw, tail_df], ignore_index=True).drop_duplicates(
            subset=keys, keep="first",
        ).reset_index(drop=True)

    annotated = annotate_bars_limit_and_lianban(merged_raw, prev_lianban_map=prev_lb_map or None)
    # Only rewrite a cached tail row if the new predecessor changed its labels.
    corrections = None
    if len(merged_raw) > len(remote):
        cached = tail_df.set_index(keys)[_BAR_LABELS].reindex(annotated.set_index(keys).index)
        changed = annotated[_BAR_LABELS].ne(cached.reset_index(drop=True)).any(axis=1)
        fetched = cached.index.isin(remote)
        corrections = annotated.loc[changed & ~fetched, [*keys, *_BAR_LABELS]]
        annotated = annotated.loc[fetched]
    return upsert_daily_bars(annotated, db_path=db_path, checkpoints=batch_cps,
                             source=source, label_corrections=corrections)


def _valid_bs_symbol(code: object) -> bool:
    raw = str(code or "").strip()
    return raw.isascii() and raw.isdigit() and len(raw) == 6 and is_a_share_equity(to_bs_code(raw))


@dataclass
class ConfirmedWindow:
    """Internal, resolved again under the job reservation. Never accepted from the client."""
    meta: pd.DataFrame
    window: DailyWindow
    holes: dict[str, list[tuple[str, str]]]
    rollups: list[str]


def sync_baostock_history(
    *,
    years: int = 3,
    lookback_days: int | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    codes: list[str] | None = None,
    scope: str = "full_market",
    repair_gaps: bool = False,
    batch_size: int = 50,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
    market_db_path: Path | str = DEFAULT_DB_PATH,
    rebuild: bool = True,
    incremental_rebuild_days: int | None = None,
    requested_dates: list[str] | None = None,
    expected_session: str | None = None,
    defer_snapshot: bool = False,
    confirmed: ConfirmedWindow | None = None,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> HistorySyncReport:
    """Download/incrementally sync A-share daily OHLCV history from Baostock into DuckDB.

    Supports flexible N-day lookback (`lookback_days`), explicit `start_date`, targeted scopes
    (`"full_market"`, `"active_core"`, `"trades_only"`), and `repair_gaps=True` to heal missing windows.
    Checkpoints strictly advance only to the actual maximum trade_date fetched (`max_td`), never to `end_ymd`.
    """
    init_history_db(db_path)
    report = HistorySyncReport()

    target_end_dt = pd.to_datetime(end_date).to_pydatetime() if end_date else _shanghai_clock()
    if not end_date and (target_end_dt.hour < 15):
        target_end_dt = target_end_dt - timedelta(days=1)
    end_ymd = target_end_dt.strftime("%Y%m%d")

    is_windowed = (start_date is not None) or (lookback_days is not None)
    if start_date is not None:
        window_start_dt = pd.to_datetime(start_date).to_pydatetime()
    elif lookback_days is not None:
        lb = max(1, int(lookback_days))
        cal_span = max(lb, int(round(lb * 1.55)) + 5)
        window_start_dt = target_end_dt - timedelta(days=cal_span + 20)
    else:
        window_start_dt = target_end_dt - timedelta(days=int(years * 366))

    # Resolve scope -> explicit code list when codes is omitted
    resolved_codes: list[str] | None = None
    if codes is not None:
        if any(not _valid_bs_symbol(c) for c in codes):
            raise ValueError("指定股票代码必须是有效的沪深 A 股代码。")
        resolved_codes = sorted({normalize_code(c) for c in codes})
    elif scope == "trades_only":
        if Path(market_db_path).exists():
            try:
                with _connect_sqlite_readonly(market_db_path) as conn:
                    rows = conn.execute("SELECT DISTINCT code FROM trade_executions").fetchall()
                resolved_codes = sorted(
                    {
                        normalize_code(str(r["code"]))
                        for r in rows
                        if _valid_bs_symbol(r["code"])
                    }
                )
            except sqlite3.Error as exc:
                raise ValueError("无法读取本地成交记录，未执行个股回溯。") from exc
        else:
            resolved_codes = []
    elif scope == "active_core":
        resolved_codes = collect_active_core_codes(
            lookback_days=max(7, int(lookback_days or 7)),
            db_path=market_db_path,
            history_db_path=db_path,
        )
    elif scope != "full_market":
        raise ValueError(f"Unsupported scope: {scope!r} (expected 'full_market', 'active_core', or 'trades_only')")

    if resolved_codes is not None and len(resolved_codes) == 0:
        return report

    if confirmed is not None and (resolved_codes is not None or repair_gaps or not start_date
                                  or not expected_session or lookback_days is not None):
        raise ValueError("已确认的缺口仅适用于指定区间全市场增量补缺。")
    if defer_snapshot and (resolved_codes is None or rebuild or repair_gaps or not expected_session):
        raise ValueError("仅智能补缺允许延后核对当日快照。")
    checkpoints = load_sync_checkpoints(db_path=db_path)
    min_written_td = ""
    with baostock_session(timeout=20.0) as bs:
        days = trading_window(
            bs, window_start_dt.strftime("%Y%m%d"),
            end_ymd, lb if lookback_days is not None and start_date is None else None,
            requested_dates or [],
        )
        if expected_session and days[-1] != expected_session:
            raise ValueError("日线与盘后交易日历末日冲突，停止回溯")
        end_ymd = days[-1]
        if confirmed is not None:
            if days != confirmed.window.days or days != requested_dates:
                raise ValueError("交易日历已变化，请重新预览。")
            meta_df = confirmed.meta
        elif resolved_codes is not None:
            existing_meta = _load_existing_meta_subset(resolved_codes, db_path)
            existing_set = set(existing_meta["code"].astype(str).tolist()) if not existing_meta.empty else set()
            missing_meta_codes = [c for c in resolved_codes if c not in existing_set]
            if missing_meta_codes:
                added_meta = sync_stock_meta(codes=missing_meta_codes, end_date=end_ymd, db_path=db_path, bs_client=bs)
                meta_df = (
                    pd.concat([existing_meta, added_meta], ignore_index=True).drop_duplicates(subset=["code"])
                    if not existing_meta.empty
                    else added_meta
                )
            else:
                meta_df = existing_meta
            meta_df = meta_df.sort_values("code").reset_index(drop=True)
        else:
            meta_df = sync_stock_meta(codes=None, end_date=end_ymd, db_path=db_path, bs_client=bs)
        report.total_stocks = len(meta_df)
        if meta_df.empty:
            report.errors.append("股票名单为空，未能核对日线。")
            return report
        if resolved_codes is not None and (set(meta_df.code) != set(resolved_codes)
                or any(to_bs_code(c) != bc for c, bc in zip(meta_df.code, meta_df.bs_code))):
            raise ValueError("定向股票名单或市场代码不一致，未能核对日线。")
        window = confirmed.window if confirmed else DailyWindow.prepare(
            bs, db_path, meta_df, days, scoped=resolved_codes is not None)
        holes = window.gaps(db_path)
        if confirmed:
            if holes != confirmed.holes:
                raise ValueError("日线缺口已变化，请重新预览。")
            if holes:
                # If the process stops after a price batch but before aggregation,
                # even an unchanged turnover cannot certify later streaks or MA5.
                with derived_transaction(db_path) as conn:
                    conn.executemany("INSERT OR REPLACE INTO derived_refresh_state VALUES (?, ?, '')",
                                     [("backfill:" + d, d) for d in window.missing_days(holes)])
                    known = {r[0] for r in conn.execute("SELECT code FROM stock_meta").fetchall()}
                additions = meta_df[~meta_df.code.isin(known)]
                if not additions.empty:
                    upsert_stock_meta(additions, db_path=db_path, source="baostock_targeted")
        label_end = max(end_ymd, confirmed.rollups[-1]) if confirmed else end_ymd
        if holes and defer_snapshot:
            window.record_pending(db_path, holes)
        failures = 0

        fields = "date,code,open,high,low,close,preclose,volume,amount,turn,pctChg,isST,tradestatus"
        batch_raw: list[pd.DataFrame] = []
        batch_bounds: list[tuple[str, str, str]] = []
        batch_cps: list[tuple[str, str, int]] = []

        def _query_one_stock(bs_code: str, start_d: str, end_d: str) -> pd.DataFrame:
            return read_with_retry(bs, lambda: bs.query_history_k_data_plus(
                bs_code, fields, start_date=start_d, end_date=end_d, frequency="d", adjustflag="3",
            ), reader=_fetch_bs_table)

        planned = window.download_ranges(holes, repair_gaps=repair_gaps)
        pending = meta_df[meta_df["code"].isin(planned)]
        report.skipped_stocks = report.total_stocks - len(pending)
        if progress_cb and report.skipped_stocks:
            progress_cb(report.skipped_stocks, report.total_stocks, "已核对日线覆盖")

        for idx, row in enumerate(pending.itertuples(index=False), start=report.skipped_stocks + 1):
            short_c = str(row.code)
            bc = str(row.bs_code)
            last_done = checkpoints.get(short_c, "")
            spans = planned[short_c]
            ranges = [(pd.Timestamp(a).strftime("%Y-%m-%d"), pd.Timestamp(b).strftime("%Y-%m-%d")) for a, b in spans]
            if progress_cb and (idx % 10 == 0 or idx == 1 or idx == report.total_stocks):
                progress_cb(idx, report.total_stocks, f"拉取 {short_c} {row.name}")

            try:
                parts = []
                for a, b in ranges:
                    frame = _query_one_stock(bc, a, b)
                    failures = 0
                    first, last = a.replace("-", ""), b.replace("-", "")
                    if not frame.empty:
                        report.fetched_rows += len(frame)
                        validate_bars(frame, bc, first, last, window.days)
                        parts.append(frame)
                    if repair_gaps and len(frame) != sum(first <= d <= last for d in window.days):
                        report.errors.append(f"{bc}: 强制回溯未返回窗口内全部交易日。")
                raw = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
            except SourceUnavailable as exc:
                failures += 1
                report.errors.append(f"{bc}: {exc}")
                if isinstance(exc, LoginFailed) or failures >= 3:
                    report.stopped_early = True
                    report.errors.append("行情连接持续不可用，已停止请求并保留已提交批次。")
                    break
                continue
            except (ValueError, KeyError) as exc:
                failures = 0
                report.errors.append(f"{bc}: {exc}")
                continue

            if raw.empty:
                continue

            norm = pd.DataFrame(
                {
                    "trade_date": raw["date"].astype(str).str.replace("-", "", regex=False),
                    "code": short_c,
                    "open": raw["open"],
                    "high": raw["high"],
                    "low": raw["low"],
                    "close": raw["close"],
                    "preclose": raw["preclose"],
                    "volume": raw["volume"],
                    "amount": raw["amount"],
                    "turnover": raw["turn"],
                    "pct_chg": raw["pctChg"],
                    "is_st": raw["isST"],
                    "tradestatus": raw["tradestatus"],
                }
            )
            first_td = str(norm["trade_date"].min())
            max_td = str(norm["trade_date"].max())
            if not min_written_td or first_td < min_written_td:
                min_written_td = first_td

            batch_raw.append(norm)
            batch_bounds.append((short_c, first_td, max_td))

            # CRITICAL: advance checkpoint strictly to actual max_td (never jump to end_ymd!)
            new_cp = max(last_done, max_td) if last_done else max_td
            # An arbitrary subrange is not proof of continuous history since the old checkpoint.
            if confirmed is None:
                batch_cps.append((short_c, new_cp, len(norm)))
            report.synced_stocks += 1

            if len(batch_raw) >= batch_size:
                report.bars_written += _flush_baostock_batch(
                    batch_raw,
                    batch_bounds,
                    batch_cps,
                    report=report,
                    end_ymd=label_end,
                    db_path=db_path,
                )
                batch_raw.clear()
                batch_bounds.clear()
                batch_cps.clear()

        if batch_raw or batch_cps:
            report.bars_written += _flush_baostock_batch(
                batch_raw,
                batch_bounds,
                batch_cps,
                report=report,
                end_ymd=label_end,
                db_path=db_path,
            )

    if holes or repair_gaps:
        remaining = window.gaps(db_path)
        if defer_snapshot:
            report.pending_snapshot_codes = sorted(c for c, spans in remaining.items() if spans[-1][1] == end_ymd)
        report.missing_dates = [d for d in window.missing_days(remaining) if d != end_ymd or not defer_snapshot]
    if report.missing_dates:
        scope_label = "全市场" if resolved_codes is None else "定向"
        report.errors.append(f"{scope_label}日线覆盖待核，缺少或不完整的交易日共 {len(report.missing_dates)} 天。")
    if report.errors:
        return report
    if is_windowed:
        # Previously committed batches may predate every row fetched on this attempt.
        min_written_td = window.days[0]

    # Scoped callers can explicitly request aggregation. A prior attempt may
    # have committed all bars but failed before writing either rollup.
    if rebuild:
        inc_days = incremental_rebuild_days
        if is_windowed and min_written_td:
            with get_history_connection(db_path, read_only=True) as conn:
                affected_tds = int(
                    conn.execute(
                        "SELECT COUNT(DISTINCT trade_date) FROM daily_bars WHERE tradestatus = 1 AND trade_date >= ?",
                        [min_written_td],
                    ).fetchone()[0]
                    or 0
                )
            if not report.bars_written:
                inc_days = max(int(lookback_days or 1), affected_tds + 1, inc_days or 0)
            else:
                inc_days = max(5, affected_tds + 1, inc_days or 0) if affected_tds > 0 else None
        rebuild_args = {"only_dates": confirmed.rollups} if confirmed else {}
        report.rebuilt_days = rebuild_historical_emotion(db_path=db_path, incremental_days=inc_days, **rebuild_args)

    return report


def _target_needs_aggregation(db_path: Path | str, target: str) -> bool:
    """The bulk threshold alone can be met before a snapshot or its rollups finish."""
    with get_history_connection(db_path, read_only=True) as conn:
        actual, market, industry = conn.execute(
            """SELECT
               (SELECT round(fsum(coalesce(amount, 0)), 2) FROM daily_bars
                WHERE trade_date = ? AND tradestatus = 1),
               (SELECT total_amount FROM hist_market_daily WHERE trade_date = ?),
               (SELECT round(fsum(total_amount), 2) FROM hist_industry_daily WHERE trade_date = ?)""",
            [target, target, target],
        ).fetchone()
    return actual is None or market != actual or industry != actual


def _pending_target_codes(db_path: Path | str, target: str) -> list[str] | None:
    """Skip both prior committed batches and today's active-core rows."""
    meta_codes = load_stock_meta_codes(db_path=db_path)
    if not meta_codes:
        return None
    with get_history_connection(db_path, read_only=True) as conn:
        rows = conn.execute("SELECT code FROM daily_bars WHERE trade_date = ?", [target]).fetchall()
    present = {str(r[0]).zfill(6) for r in rows if r[0]}
    return [c for c in meta_codes if c not in present and is_a_share_equity(to_bs_code(c))]


def sync_recent_gap_smart(
    *,
    target_date: str | None = None,
    recent_trade_dates: list[str] | None = None,
    max_auto_gap_days: int = 7,
    default_backfill_days: int = 30,
    active_lookback_days: int = 7,
    bypass_proxy: bool | None = None,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
    market_db_path: Path | str = DEFAULT_DB_PATH,
    rebuild_emotion: bool = True,
    now_dt: datetime | None = None,
    force_intraday: bool = False,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> SmartGapSyncReport:
    """Layered minimum-API daily K-line incremental sync for post-close fast sync.

    - `gap == 0` with current rollups: 0 quote calls.
    - `gap == 1`: batched `qt.gtimg.cn` whole-market snapshot (~70 HTTP calls, 0 Baostock calls).
    - `2 <= gap <= 7`: Baostock gap backfill on `active_core` (~200-550 stocks) + whole-market TX snapshot
      (with lianban continuation and gap-held checkpoints for untouched cold stocks).
    - `gap > 7` or empty DB: whole-market TX snapshot for today only + `needs_manual_backfill=True`.
    """
    init_history_db(db_path)
    bp = get_default_bypass_proxy() if bypass_proxy is None else bool(bypass_proxy)
    now = _shanghai_clock(now_dt)
    today_ymd = now.strftime("%Y%m%d")
    explicit_target = _norm_ymd(target_date)

    # Short-circuit before any calendar HTTP call if explicit target_date is today before 15:00 close
    if (not force_intraday) and (explicit_target == today_ymd) and (now.hour < 15):
        return SmartGapSyncReport(
            target_date=today_ymd,
            strategy_tier="skipped_intraday",
            warnings=[f"当前时间 {now.strftime('%H:%M')} 尚未收盘（15:00 后开放写入日K），已跳过当日日K同步。"],
        )

    cal_dates: list[str] | None
    if recent_trade_dates is not None:
        cal_dates = sorted({_norm_ymd(d) for d in recent_trade_dates if _norm_ymd(d)})
    else:
        try:
            cal_dates = get_recent_trade_dates(
                count=40,
                end_date=explicit_target or None,
                bypass_proxy=bp,
            )
        except Exception:
            cal_dates = None

    if not cal_dates:
        cov = load_daily_bars_coverage_summary(recent_limit=60, db_path=db_path, as_of=explicit_target or None)
        cal_dates = _load_local_trade_dates_union(cov, market_db_path=market_db_path, as_of=explicit_target or None)
    status_before = detect_daily_bars_gap(
        target_date=explicit_target or None,
        recent_trade_dates=cal_dates,
        max_auto_gap_days=max_auto_gap_days,
        default_backfill_days=default_backfill_days,
        db_path=db_path,
        market_db_path=market_db_path,
        allow_network_calendar=False,
    )
    target_ymd = status_before.target_date or explicit_target or today_ymd
    recent = [d for d in cal_dates if d <= target_ymd][-max(1, int(max_auto_gap_days)):]
    recovery = SmartRecovery.read(db_path, recent[0] if recent else target_ymd, target_ymd)
    if recovery.missing:
        status_before.missing_dates = sorted(set(status_before.missing_dates) | {d for d, _ in recovery.missing})
        status_before.gap_trading_days = len(status_before.missing_dates)
    if cal_dates:
        prior_dates = [d for d in cal_dates if d < target_ymd]
        prev_trade_date = prior_dates[-1] if prior_dates else None
    else:
        prev_trade_date = None

    report = SmartGapSyncReport(
        target_date=target_ymd,
        strategy_tier=status_before.strategy_tier,
        gap_before=status_before.gap_trading_days,
        gap_after=status_before.gap_trading_days,
        missing_dates_before=list(status_before.missing_dates),
        missing_dates_after=list(status_before.missing_dates),
        needs_manual_backfill=status_before.needs_manual_backfill,
        suggested_backfill_days=status_before.suggested_backfill_days,
    )

    # An interrupted sync may have committed enough active names to meet the
    # bulk threshold without completing the snapshot or rebuilding either table.
    refresh_snapshot = rebuild_emotion and status_before.today_covered and _target_needs_aggregation(db_path, target_ymd)
    dirty_from = ""
    # Verify the prior window before the new day can move its first row
    # outside the refreshed tail and replace the only receipt.
    if rebuild_emotion:
        with get_history_connection(db_path, read_only=True) as conn:
            dirty_from = stale_daily_start(conn, target_ymd)
    recover = refresh_snapshot or bool(dirty_from and (status_before.today_covered or dirty_from < target_ymd))
    if status_before.gap_trading_days == 0 and not recover and not recovery.earliest:
        report.strategy_tier = "up_to_date"
        return report

    # Pre-close local clock guard before firing any network calls
    if (not force_intraday) and (target_ymd == today_ymd) and (now.hour < 15):
        report.strategy_tier = "skipped_intraday"
        report.warnings.append(f"当前时间 {now.strftime('%H:%M')} 尚未收盘（15:00 后开放写入日K），已跳过当日日K同步。")
        return report

    # All tiers defer aggregation until the target date has been verified.
    # Tier 1: Exact 1-day trailing gap -> TX batch only (0 Baostock calls)
    pending_snapshot = [c for day, c in recovery.missing if day == target_ymd]
    missing_active = []
    if not status_before.gap_trading_days or status_before.missing_dates == [target_ymd]:
        report.strategy_tier = "tx_only"

    # Tier 2: Short gap (2..7 trading days) -> Active-core Baostock FIRST (preserves 15:35 lianban) + TX today
    elif status_before.gap_trading_days <= int(max_auto_gap_days):
        active_codes = collect_active_core_codes(
            lookback_days=active_lookback_days,
            db_path=market_db_path,
            history_db_path=db_path,
        )
        active_codes = sorted(set(active_codes) | {c for _, c in recovery.missing})
        gap_start = status_before.missing_dates[0]
        check_days = sorted(set(status_before.missing_dates + [target_ymd]) |
                            {d for d in cal_dates or [] if gap_start <= d <= target_ymd})
        # A snapshot can advance a checkpoint without filling yesterday.
        # Check the small active roster locally before opening a network session.
        pending_active = sorted(DailyWindow(check_days, dict.fromkeys(active_codes, gap_start)).gaps(db_path))

        if status_before.today_covered and not pending_active and not recover and not recovery.earliest:
            report.strategy_tier = "up_to_date"
            return report

        report.strategy_tier = "tx_plus_active_bs"
        if pending_active:
            bs_rep = sync_baostock_history(
                start_date=gap_start,
                end_date=target_ymd,
                codes=pending_active,
                requested_dates=check_days,
                expected_session=target_ymd,
                defer_snapshot=True,
                db_path=db_path,
                market_db_path=market_db_path,
                rebuild=False,
                progress_cb=progress_cb,
            )
            report.bs_active_stocks_synced = bs_rep.synced_stocks
            report.bs_bars_written = bs_rep.bars_written
            pending_snapshot = bs_rep.pending_snapshot_codes
            missing_active = bs_rep.missing_dates
            report.stopped_early = bs_rep.stopped_early
            report.errors.extend(bs_rep.errors)

    # Tier 3: Long gap (> 7 trading days) or empty cold start -> TX today only + manual backfill warning
    else:
        report.strategy_tier = (
            "empty_init" if status_before.strategy_tier == "empty_init" else "tx_only_warn_backfill"
        )

    tx_codes: list[str] | None = []
    if refresh_snapshot:
        tx_codes = _pending_target_codes(db_path, target_ymd) or []
    elif not status_before.today_covered:
        tx_codes = _pending_target_codes(db_path, target_ymd) if report.strategy_tier == "tx_plus_active_bs" else None
    if pending_snapshot and tx_codes is not None:
        tx_codes = sorted(set(tx_codes).union(pending_snapshot))
    if tx_codes is None or tx_codes:
        tx_rep = sync_daily_bars_today_tx(
            target_date=target_ymd,
            prev_trade_date=prev_trade_date,
            codes=tx_codes,
            bypass_proxy=bp,
            db_path=db_path,
            rebuild_emotion=False,
            now_dt=now,
            force_intraday=force_intraday,
            progress_cb=progress_cb,
        )
        report.tx_bars_written = tx_rep.bars_written
        report.errors.extend(tx_rep.errors)
        if tx_rep.skipped_reason:
            if tx_rep.skipped_reason.startswith("intraday"):
                report.strategy_tier = "skipped_intraday"
                if not tx_rep.failed and tx_rep.skipped_reason != "intraday_quote_timestamp":
                    report.warnings.append("尚未收盘，已跳过当日日K同步。")
                    return report
            # Preserve any committed backfill and recheck its actual coverage.
            report.errors.append(f"当日腾讯快照跳过: {tx_rep.skipped_reason}")

    # Recompute post-sync coverage status
    status_after = detect_daily_bars_gap(
        target_date=target_ymd,
        recent_trade_dates=cal_dates,
        max_auto_gap_days=max_auto_gap_days,
        default_backfill_days=default_backfill_days,
        db_path=db_path,
        market_db_path=market_db_path,
        allow_network_calendar=False,
    )
    report.missing_dates_after = sorted(set(status_after.missing_dates + missing_active))
    report.needs_manual_backfill = status_after.needs_manual_backfill
    report.suggested_backfill_days = status_after.suggested_backfill_days
    if not status_after.today_covered or target_ymd in report.missing_dates_after:
        report.errors.append(f"目标日 {target_ymd} 日线覆盖不足。")
    if pending_snapshot and DailyWindow([target_ymd], dict.fromkeys(pending_snapshot, target_ymd)).gaps(db_path):
        report.errors.append("活跃股目标日行情仍有缺口。")
        report.missing_dates_after = sorted(set(report.missing_dates_after + [target_ymd]))
    if recovery.earliest or report.strategy_tier == "tx_plus_active_bs":
        recovery = SmartRecovery.read(db_path, recovery.first_target, target_ymd)
        if recovery.missing:
            if not report.errors:
                report.errors.append("上次补缺的活跃股仍未齐全。")
            report.missing_dates_after = sorted(set(report.missing_dates_after) | {d for d, _ in recovery.missing})
    report.gap_after = len(report.missing_dates_after)
    if report.errors:
        return report
    if rebuild_emotion and (report.bs_bars_written or report.tx_bars_written or recover or recovery.earliest):
        depth = max(10, report.gap_before + 5) if report.strategy_tier == "tx_plus_active_bs" else 5
        if recover or report.bs_bars_written or recovery.earliest:
            earliest = min(report.missing_dates_before, default=target_ymd)
            if recovery.earliest:
                earliest = min(earliest, recovery.earliest)
            if dirty_from:
                earliest = min(earliest, dirty_from)
            with get_history_connection(db_path, read_only=True) as conn:
                days = conn.execute(
                    "SELECT COUNT(DISTINCT trade_date) FROM daily_bars WHERE tradestatus = 1 AND trade_date >= ?",
                    [earliest],
                ).fetchone()[0]
            depth = max(depth, days + int(max_auto_gap_days))
        report.rebuilt_days = rebuild_historical_emotion(db_path=db_path, incremental_days=depth)
        if recover or recovery.earliest:
            with get_history_connection(db_path, read_only=True) as conn:
                stale = stale_daily_start(conn, target_ymd)
            if stale or _target_needs_aggregation(db_path, target_ymd):
                report.errors.append(f"目标日 {target_ymd} 情绪或行业汇总未完成。")
                return report
        if recover and not (report.bs_bars_written or report.tx_bars_written) and report.gap_after == 0:
            report.strategy_tier = "up_to_date"
    if recovery.earliest:
        recovery.finish(db_path)
    if report.needs_manual_backfill:
        report.warnings.append(
            f"历史日线底座存在 {report.gap_after} 个交易日断档（已快速补齐当日快照），"
            f"建议一键补充近 {report.suggested_backfill_days} 天缺口。"
        )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="同步 A 股历史日线到 DuckDB 并重建历史情绪与板块热度")
    parser.add_argument("--years", type=int, default=3, help="回溯年数（默认 3 年）")
    parser.add_argument("--days", type=int, default=None, help="灵活近 N 个交易日回溯（如 5/7/15/30/60/90）")
    parser.add_argument(
        "--scope",
        type=str,
        default="full_market",
        choices=["full_market", "active_core", "trades_only"],
        help="同步范围（默认 full_market）",
    )
    parser.add_argument("--repair-gaps", action="store_true", help="强制重拉整个窗口，包括已有日线")
    parser.add_argument("--today-tx", action="store_true", help="仅用腾讯批量接口快速同步当日全市场日K")
    parser.add_argument("--smart-gap", action="store_true", help="执行智能分层日K快同步（gap=0/1/2..7/>7）")
    parser.add_argument("--codes", type=str, default=None, help="仅同步指定股票代码（逗号分隔，如 000158,000766）")
    parser.add_argument("--trades-only", action="store_true", help="仅同步本地交割单中涉及的股票日线（秒级完成）")
    parser.add_argument("--rebuild-only", action="store_true", help="不拉新行情，仅重新计算历史情绪与板块热度")
    parser.add_argument("--incremental-days", type=int, default=None, help="与 --rebuild-only 联用，仅增量重算近 N 天情绪")
    args = parser.parse_args()
    if args.codes is not None and (args.today_tx or args.smart_gap or args.trades_only or args.rebuild_only
                                   or args.scope != "full_market"):
        parser.error("--codes 不能与其他同步范围或独立模式同时使用。")

    def _cb(idx: int, total: int, msg: str) -> None:
        print(f"[{idx}/{total}] {msg}", flush=True)

    if args.rebuild_only:
        days = rebuild_historical_emotion(incremental_days=args.incremental_days)
        print(f"已重建 {days} 个交易日的历史情绪与行业热度。")
        return

    if args.today_tx:
        rep_tx = sync_daily_bars_today_tx(progress_cb=_cb)
        print(
            f"当日腾讯日K同步: 日期={rep_tx.quote_date or rep_tx.target_date} | 写入 {rep_tx.bars_written} 条 "
            f"(正常 {rep_tx.active_written} / 停牌 {rep_tx.suspended_written}) | 推进断点 {rep_tx.checkpoints_advanced} | "
            f"保留断档断点 {rep_tx.checkpoints_held_due_to_gap} | 重建情绪 {rep_tx.rebuilt_days} 天 | "
            f"跳过原因={rep_tx.skipped_reason or '无'} | 错误 {len(rep_tx.errors)}"
        )
        if rep_tx.failed:
            print("快照未完成，已暂停依赖步骤。")
            raise SystemExit(1)
        return

    if args.smart_gap:
        rep_smart = sync_recent_gap_smart(progress_cb=_cb)
        print(
            f"智能分层日K同步: 策略={rep_smart.strategy_tier} | 缺口 {rep_smart.gap_before}→{rep_smart.gap_after} 天 | "
            f"腾讯写入 {rep_smart.tx_bars_written} 条 | 核心活跃股补齐 {rep_smart.bs_active_stocks_synced} 只 "
            f"({rep_smart.bs_bars_written} 条) | 重建情绪 {rep_smart.rebuilt_days} 天 | "
            f"需手动回溯={rep_smart.needs_manual_backfill} (建议 {rep_smart.suggested_backfill_days} 天)"
        )
        if rep_smart.warnings:
            print("提示:", " ; ".join(rep_smart.warnings))
        if rep_smart.errors:
            print(f"智能同步未完成，共 {len(rep_smart.errors)} 条错误。", *rep_smart.errors[:5])
            raise SystemExit(1)
        return

    code_list: list[str] | None = None
    scope = args.scope
    if args.trades_only:
        scope = "trades_only"
    elif args.codes is not None:
        code_list = [c.strip() for c in args.codes.split(",")]
        if not all(_valid_bs_symbol(c) for c in code_list):
            parser.error("--codes 必须为逗号分隔的六位沪深 A 股代码。")

    rep = sync_baostock_history(
        years=args.years,
        lookback_days=args.days,
        codes=code_list,
        scope=scope,
        repair_gaps=args.repair_gaps,
        rebuild=(code_list is None and scope == "full_market"),
        progress_cb=_cb,
    )
    status = "同步未完成" if rep.errors else "同步完成"
    print(
        f"{status}，总计 {rep.total_stocks} 只 | 新增/更新 {rep.synced_stocks} 只 | 跳过 {rep.skipped_stocks} 只 | "
        f"写入日线 {rep.bars_written} 条 | 重建市场情绪 {rep.rebuilt_days} 天 | 错误 {len(rep.errors)}"
    )
    if rep.errors:
        print("前 5 条错误:", rep.errors[:5])
        raise SystemExit(1)

    from src.trade_analytics import refresh_trade_round_trips

    trips = refresh_trade_round_trips()
    print(f"已自动刷新 {trips} 笔交割单回合的自动归因。")


if __name__ == "__main__":
    main()
