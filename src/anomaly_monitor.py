"""A-Share Severe Abnormal Fluctuation (严重异动监管) engine & 5-day trigger forecast.

Implements official SSE / SZSE benchmark-adjusted rolling deviation rules:
- Shanghai Main Board (`60xxxx`): vs 上证A指 (`sh000002`)
- Shenzhen Main Board (`00xxxx`): vs 深证A指 (`sz399107`)
- ChiNext (`30xxxx`): vs 创业板综 (`sz399102`)
- STAR Market (`688/689`): vs 科创50 (`sh000688`)
Thresholds (excluding ST):
- 10 trading days rolling max deviation >= +100%
- 30 trading days rolling max deviation >= +200%
Also computes for T+1..T+5 (assuming flat future benchmark index) the exact trigger price,
ratio to today's close (`P_trig / Close_T`), and remaining headroom `%` to track "压异动" windows.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import akshare as ak
import numpy as np
import pandas as pd

from src.common.baostock_client import SourceUnavailable, baostock_session, read_with_retry
from src.common.stock_codes import (
    BENCHMARK_INDICES,
    get_benchmark_for_code,
    to_bs_code,
)
from src.common.tx_quotes import fetch_tx_spot_bars_batch
from src.db import DEFAULT_DB_PATH, get_connection, init_db
from src.fetcher import _retry_call
from src.history_store import (
    DEFAULT_HISTORY_DB_PATH,
    get_history_connection,
    init_history_db,
    upsert_index_daily_bars,
    upsert_recent_qfq_bars,
)


@dataclass
class AnomalyScanResult:
    as_of_date: str = ""
    duckdb_max_date: str = ""
    qfq_max_date: str = ""
    blended_dates: list[str] = field(default_factory=list)
    has_index_data: bool = False
    scanned_stocks: int = 0
    near_10d_count: int = 0
    triggered_10d_count: int = 0
    near_30d_count: int = 0
    triggered_30d_count: int = 0
    zt_tomorrow_trigger_count: int = 0
    alerts_df: pd.DataFrame = field(default_factory=pd.DataFrame)
    badge_map: dict[str, str] = field(default_factory=dict)


def _fetch_batch_tx_spot_closes(
    codes: list[str],
    *,
    bypass_proxy: bool = True,
    chunk_size: int = 50,
) -> list[tuple[str, str, float]]:
    """Only final, timestamped quotes may fill an absent closing price."""
    bars = fetch_tx_spot_bars_batch(
        codes, bypass_proxy=bypass_proxy, chunk_size=chunk_size, timeout=8.0, include_suspended=False,
    )
    result = []
    for bar in bars:
        hms = str(bar.get("quote_hms", ""))
        day = str(bar.get("trade_date", ""))
        try:
            if len(day) != 8 or len(hms) != 6 or datetime.strptime(day + hms, "%Y%m%d%H%M%S").hour < 15:
                continue
            price = float(bar["close"])
        except (ValueError, TypeError, KeyError):
            continue
        if np.isfinite(price) and price > 0:
            result.append((day, str(bar["code"]), price))
    return result


def _adjusted_series(bs, code: str, start: str, end: str) -> tuple[list[tuple[str, str, float]], bool]:
    """Validate the whole response before merging any part of this stock."""
    symbol = to_bs_code(code)
    df = read_with_retry(bs, lambda: bs.query_history_k_data_plus(
        symbol, "date,code,close,tradestatus", start_date=start, end_date=end,
        frequency="d", adjustflag="2",
    ))
    if df.empty:
        raise ValueError("候选前复权日线为空")
    rows = []
    seen = set()
    for day, ticker, close, status in df[["date", "code", "close", "tradestatus"]].itertuples(index=False, name=None):
        if (ticker != symbol or day in seen or not start <= day <= end
                or datetime.strptime(day, "%Y-%m-%d").date().isoformat() != day or str(status) not in ("0", "1")):
            raise ValueError("候选前复权代码、日期或交易状态异常")
        seen.add(day)
        if str(status) == "1":
            price = float(close)
            if not np.isfinite(price) or price <= 0:
                raise ValueError("候选前复权价格异常")
            rows.append((day.replace("-", ""), code, price))
    return rows, end in seen


def sync_anomaly_candidates_qfq(
    *,
    as_of_date: str | None = None,
    bypass_proxy: bool = True,
    db_path: Path | str = DEFAULT_DB_PATH,
    history_db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
    issues: list[str] | None = None,
) -> tuple[int, int]:
    """Fast-sync 45-day forward-adjusted (前复权) closes for high-momentum & recent ZT anomaly candidates.

    Validate each adjusted daily response, then top up missing target closes
    from final quotes. The counts describe writes, not historical coverage.
    """
    cand_codes: set[str] = set()
    halts = set()
    now = datetime.now(timezone(timedelta(hours=8)))
    bound = (now - timedelta(days=int(now.hour < 15))).date()
    end_dt = pd.to_datetime(as_of_date) if as_of_date else pd.Timestamp(bound)
    if end_dt.date() > bound:
        if issues is not None:
            issues.append("候选前复权目标日尚未收盘")
        return 0, 0
    cutoff = end_dt.strftime("%Y%m%d")

    if Path(history_db_path).exists():
        init_history_db(history_db_path)
        with get_history_connection(history_db_path, read_only=True) as conn:
            halts = set(conn.execute(
                "SELECT trade_date,code FROM daily_bars WHERE tradestatus=0 AND trade_date BETWEEN ? AND ?",
                [(end_dt - timedelta(days=75)).strftime("%Y%m%d"), cutoff],
            ).fetchall())
            d_rows = conn.execute(
                """SELECT DISTINCT trade_date FROM daily_bars
                   WHERE trade_date <= COALESCE(?, trade_date) ORDER BY trade_date DESC LIMIT 32""",
                [cutoff],
            ).fetchall()
            if d_rows:
                dates_desc = [str(r[0]) for r in d_rows]
                min_32d = dates_desc[-1]
                min_12d = dates_desc[min(11, len(dates_desc) - 1)]
                # Tight exact pre-filter: latest close >= 1.45x of 12d min OR >= 1.95x of 32d min (~40-120 stocks)
                rows = conn.execute(
                    """
                    WITH w AS (
                        SELECT trade_date, code, close, is_st
                        FROM daily_bars
                        WHERE trade_date BETWEEN ? AND ? AND tradestatus = 1
                    ),
                    agg AS (
                        SELECT code,
                               MAX(is_st) AS any_st,
                               ARG_MAX(close, trade_date) AS latest_close,
                               MIN(CASE WHEN trade_date >= ? THEN close ELSE NULL END) AS min_12d_close,
                               MIN(close) AS min_32d_close
                        FROM w
                        GROUP BY code
                    )
                    SELECT code
                    FROM agg
                    WHERE any_st = 0 AND latest_close > 0
                      AND (
                          (min_12d_close > 0 AND latest_close / min_12d_close >= 1.45)
                          OR (min_32d_close > 0 AND latest_close / min_32d_close >= 1.95)
                      )
                    """,
                    [min_32d, dates_desc[0], min_12d],
                ).fetchall()
                cand_codes.update(str(r[0]).zfill(6) for r in rows if r[0])

    if Path(db_path).exists():
        init_db(db_path)
        with get_connection(db_path) as conn:
            d_rows = conn.execute(
                """SELECT trade_date FROM daily_summary
                   WHERE trade_date <= COALESCE(?, trade_date) ORDER BY trade_date DESC LIMIT 3""",
                (cutoff,),
            ).fetchall()
            recent_ds = [str(r["trade_date"]) for r in d_rows]
            if recent_ds:
                ph = ", ".join(["?"] * len(recent_ds))
                q = conn.execute(
                    f"SELECT DISTINCT code FROM zt_pool WHERE trade_date IN ({ph}) AND lianban_count >= 2",
                    recent_ds,
                ).fetchall()
                cand_codes.update(str(r["code"]).zfill(6) for r in q if r["code"])

    valid_codes = sorted(c for c in cand_codes if get_benchmark_for_code(c) is not None)
    if not valid_codes:
        return 0, 0

    end_dash = end_dt.strftime("%Y-%m-%d")
    start_dash = (end_dt - timedelta(days=75)).strftime("%Y-%m-%d")

    all_rows: list[tuple[str, str, float]] = []
    verified_end = set()
    rejected = set()
    incomplete = set(valid_codes)
    try:
        with baostock_session(timeout=15.0, raise_on_login_error=False) as bs:
            if bs is not None:
                for code in valid_codes:
                    try:
                        rows, complete = _adjusted_series(bs, code, start_dash, end_dash)
                    except SourceUnavailable:
                        # The adapter has already attempted a reconnect. Do not
                        # repeat its timeout for the rest of the universe.
                        rejected.add(code)
                        break
                    except (TypeError, ValueError, OverflowError, KeyError):
                        rejected.add(code)
                        continue
                    if any((day, code) in halts for day, _, _ in rows):
                        # An older conflict must not turn an explicit end-day
                        # suspension into a missing close eligible for top-up.
                        rejected.add(code)
                        continue
                    all_rows.extend(rows)
                    incomplete.discard(code)
                    if complete:
                        verified_end.add(code)
    except Exception:
        # Keep stocks whose complete response has already been checked.
        pass

    # Tencent is an exact-day top-up only. Never overwrite a verified
    # adjustment or an explicitly suspended day with a live/older quote.
    wanted = set(valid_codes) - verified_end - rejected
    target = end_dt.strftime("%Y%m%d")
    if wanted:
        init_history_db(history_db_path)
        # A top-up is allowed to add a missing row, never to replace a
        # cached adjusted close when the primary response is lagging.
        with get_history_connection(history_db_path, read_only=True) as conn:
            cached = dict(conn.execute(
                "SELECT code, close FROM recent_qfq_bars WHERE trade_date=?", [target]).fetchall())
        try:
            quotes = _fetch_batch_tx_spot_closes(sorted(wanted), bypass_proxy=bypass_proxy)
        except Exception:
            quotes = []
        for day, code, price in quotes:
            if day == target and code in wanted and np.isfinite(price) and price > 0:
                if (day, code) in halts:
                    continue
                if code not in cached:
                    all_rows.append((day, code, price))
                elif cached[code] != price:
                    incomplete.add(code)
                wanted.remove(code)
    if issues is not None and (incomplete or wanted):
        issues.append(f"前复权历史待核 {len(incomplete)} 只，截止日缺证 {len(wanted)} 只")
    if not all_rows:
        return 0, 0
    df_qfq = pd.DataFrame(all_rows, columns=["trade_date", "code", "close"])
    written = upsert_recent_qfq_bars(df_qfq, db_path=history_db_path)
    return int(df_qfq["code"].nunique()), written


def _benchmark_closes(raw: pd.DataFrame) -> pd.DataFrame:
    if not {"date", "close"}.issubset(raw.columns):
        return pd.DataFrame(columns=["trade_date", "close"])
    df = pd.DataFrame({
        "trade_date": pd.to_datetime(raw["date"], errors="coerce").dt.strftime("%Y%m%d"),
        "close": pd.to_numeric(raw["close"], errors="coerce"),
    })
    return df[df["trade_date"].notna() & df["close"].gt(0) & np.isfinite(df["close"])].drop_duplicates(
        "trade_date", keep="last"
    )


def sync_benchmark_indices(
    *,
    days: int = 120,
    end_date: str | None = None,
    bypass_proxy: bool = True,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> tuple[int, list[str]]:
    """Fetch the 4 official exchange benchmark indices via Tencent (Sina fallback) into DuckDB."""
    init_history_db(db_path)
    end_dt = pd.to_datetime(end_date) if end_date else pd.Timestamp.now()
    end_ymd = end_dt.strftime("%Y%m%d")
    start_ymd = (end_dt - timedelta(days=max(60, int(days * 1.7)))).strftime("%Y%m%d")
    # Fetch a short lead-in across weekends and exchange holidays. Never write it.
    lead = (pd.Timestamp(start_ymd) - timedelta(days=21)).strftime("%Y%m%d")
    with get_history_connection(db_path, read_only=True) as conn:
        known = conn.execute(
            "SELECT trade_date, index_code, close, pct_chg FROM index_daily_bars WHERE trade_date BETWEEN ? AND ?",
            [lead, end_ymd],
        ).fetchall()
        sessions = {r[0] for r in conn.execute(
            "SELECT DISTINCT trade_date FROM daily_bars WHERE trade_date BETWEEN ? AND ?", [lead, end_ymd]
        ).fetchall()}
    previous = {(code, day): (price, pct) for day, code, price, pct in known}
    sessions.update(day for day, *_ in known)

    series: dict[str, pd.DataFrame] = {}
    invalid: dict[str, set[str]] = {}
    warnings: list[str] = []

    for idx_code, idx_name in BENCHMARK_INDICES.items():
        raw, warn_tx, failed = _retry_call(
            ak.index_zh_daily_tx,
            f"腾讯{idx_name}({idx_code})",
            bypass_proxy=bypass_proxy,
            symbol=idx_code, start_date=lead, end_date=end_ymd,
        )
        df = _benchmark_closes(raw if not failed else pd.DataFrame())
        invalid_days = set()
        if not failed and "date" in raw:
            requested = pd.to_datetime(raw["date"], errors="coerce").dt.strftime("%Y%m%d")
            invalid_days = set(requested[requested.between(lead, end_ymd)]) - set(df["trade_date"])
            sessions.update(invalid_days)
        if not df["trade_date"].between(start_ymd, end_ymd).any() or invalid_days or (
            end_date and end_ymd not in set(df["trade_date"])
        ):
            fallback, warn_sina, failed2 = _retry_call(
                ak.index_zh_daily_sina,
                f"新浪{idx_name}({idx_code})", symbol=idx_code,
                bypass_proxy=bypass_proxy,
            )
            if not failed2:
                extra = _benchmark_closes(fallback)
                if "date" in fallback:
                    dates = pd.to_datetime(fallback["date"], errors="coerce").dt.strftime("%Y%m%d")
                    invalid_days.update(set(dates[dates.between(lead, end_ymd)]) - set(extra["trade_date"]))
                    sessions.update(invalid_days)
                if df.empty:
                    df = extra
                else:
                    # Fill intervening sessions too, or a multi-session return would be stored as daily.
                    gap = extra["trade_date"].between(lead, end_ymd) & ~extra["trade_date"].isin(df["trade_date"])
                    df = pd.concat([df, extra[gap]], ignore_index=True)
            if df.empty:
                warnings.append(warn_sina or warn_tx or f"{idx_name}({idx_code}) 拉取失败")
                continue
            if end_date and end_ymd not in set(df["trade_date"]):
                warnings.append(f"{idx_name}({idx_code}) 缺少 {end_ymd} 有效收盘")
        prices = df[df["trade_date"].between(lead, end_ymd)].set_index("trade_date")
        sessions.update(prices.index)
        series[idx_code] = prices
        invalid[idx_code] = invalid_days - set(prices.index)

    frames: list[pd.DataFrame] = []
    calendar = sorted(sessions)
    prior = dict(zip(calendar[1:], calendar))
    for idx_code, prices in series.items():
        # Reindex before shifting. An absent quote must break the return series
        # even if it was silently omitted rather than supplied as a zero.
        df = prices.reindex(calendar)
        df["pct_chg"] = (df["close"].pct_change(fill_method=None) * 100.0).round(3)
        df = df.loc[start_ymd:end_ymd].dropna(subset=["close"]).reset_index()
        if df.empty:
            continue
        first = df.at[0, "trade_date"]
        old = previous.get((idx_code, first))
        if pd.isna(df.at[0, "pct_chg"]):
            # Only a truncated source can reuse the original first return.
            # Do not carry a stale value across a correction or an interior hole.
            if (old and first == prices.index.min() and prior.get(first) not in invalid[idx_code]
                    and old[0] == df.at[0, "close"]
                    and old[1] is not None and np.isfinite(old[1])):
                df.at[0, "pct_chg"] = old[1]
            elif old or first == start_ymd or first != calendar[0]:
                warnings.append(f"{idx_code} {first} 缺可核前收，首日涨跌幅待核")
        df["index_code"] = idx_code
        frames.append(df[["trade_date", "index_code", "close", "pct_chg"]])
        # Changing a close also changes the next return. If the provider
        # omitted that next session, retain its stored price and repair just
        # its return. Never fill the source gap for subsequent calculations.
        repairs = []
        for day, prev in prior.items():
            if prev < start_ymd or day in prices.index or prev not in prices.index:
                continue
            cached = previous.get((idx_code, day))
            before = previous.get((idx_code, prev))
            price = prices.at[prev, "close"]
            if not cached or (before and before[0] == price):
                continue
            if cached[0] and np.isfinite(cached[0]) and cached[0] > 0:
                pct = np.round((cached[0] / price - 1.0) * 100, 3)
                repairs.append((day, idx_code, cached[0], pct))
        if repairs:
            frames.append(pd.DataFrame(repairs, columns=["trade_date", "index_code", "close", "pct_chg"]))

    if not frames:
        return 0, warnings

    merged = pd.concat(frames, ignore_index=True)
    written = upsert_index_daily_bars(merged, db_path=db_path)
    return written, warnings


def _build_dividend_adjusted_closes(
    closes: np.ndarray,
    precloses: np.ndarray,
    pct_chgs: np.ndarray,
) -> np.ndarray:
    """Reconstruct backwards-adjusted close series anchored at actual close[T].

    Matches official exchange returns across ex-dividend/split days while keeping
    today's anchor price equal to the real current close price.
    """
    n = len(closes)
    adj = np.empty(n, dtype=float)
    adj[-1] = float(closes[-1])
    for i in range(n - 1, 0, -1):
        c_i = float(closes[i])
        pre_i = float(precloses[i]) if np.isfinite(precloses[i]) else 0.0
        if pre_i > 0 and c_i > 0:
            daily_factor = c_i / pre_i
        elif np.isfinite(pct_chgs[i]) and (1.0 + pct_chgs[i] / 100.0) > 0:
            daily_factor = 1.0 + float(pct_chgs[i]) / 100.0
        else:
            daily_factor = 1.0
        adj[i - 1] = adj[i] / daily_factor if daily_factor > 0 else adj[i]
    return adj


def compute_stock_anomaly_metrics(
    *,
    dates: list[str],
    closes: np.ndarray,
    precloses: np.ndarray,
    pct_chgs: np.ndarray,
    index_closes: np.ndarray,
    limit_pct: float = 10.0,
) -> dict[str, Any] | None:
    """Compute exact 10d/30d rolling max deviations and T+1..T+5 trigger price/ratio forecasts.

    Expects chronological arrays of length N >= 2 where the last element is today (T).
    Returns None if insufficient valid price/index data.
    """
    current = _deviations(closes, precloses, pct_chgs, index_closes)
    if current is None:
        return None
    adj, metrics = current
    return _with_forecast(adj, index_closes, limit_pct, metrics)


def _deviations(closes, precloses, pct_chgs, index_closes):
    """Compute both exact windows for every comparable stock before any threshold test."""
    n = len(closes)
    if n < 2 or closes[-1] <= 0 or not np.isfinite(closes[-1]):
        return None
    if not np.isfinite(index_closes[-1]) or index_closes[-1] <= 0:
        return None

    adj = _build_dividend_adjusted_closes(closes, precloses, pct_chgs)
    close_t = float(adj[-1])  # equals actual closes[-1]
    idx_t = float(index_closes[-1])
    t_idx = n - 1

    # 1. Current rolling max deviation across 1..10 trading days and 1..30 trading days
    # A k-day window ending at T uses base s = T - k (return of days T-k+1 .. T).
    best_10_dev = -999.0
    best_10_k = 0
    best_30_dev = -999.0
    best_30_k = 0

    max_k = min(30, t_idx)
    for k in range(1, max_k + 1):
        s = t_idx - k
        a_s = adj[s]
        i_s = index_closes[s]
        if a_s <= 0 or not np.isfinite(i_s) or i_s <= 0:
            continue
        dev_pct = ((close_t / a_s - 1.0) - (idx_t / i_s - 1.0)) * 100.0
        if k <= 10 and dev_pct > best_10_dev:
            best_10_dev = dev_pct
            best_10_k = k
        if dev_pct > best_30_dev:
            best_30_dev = dev_pct
            best_30_k = k

    if best_10_k == 0 and best_30_k == 0:
        return None

    best_10_dev = float(round(best_10_dev, 2)) if best_10_k > 0 else 0.0
    best_30_dev = float(round(best_30_dev, 2)) if best_30_k > 0 else 0.0
    triggered_10d = bool(best_10_dev >= 100.0)
    triggered_30d = bool(best_30_dev >= 200.0)
    return adj, {
        "close": round(close_t, 2),
        "dev_10d": best_10_dev,
        "dev_10d_days": best_10_k,
        "dev_30d": best_30_dev,
        "dev_30d_days": best_30_k,
        "triggered_10d": triggered_10d,
        "triggered_30d": triggered_30d,
    }


def _with_forecast(adj, index_closes, limit_pct, metrics):
    """Projections and labels cannot affect membership of either window."""
    close_t, idx_t, t_idx = float(adj[-1]), float(index_closes[-1]), len(adj) - 1
    best_10_dev, best_30_dev = metrics["dev_10d"], metrics["dev_30d"]
    triggered_10d, triggered_30d = metrics["triggered_10d"], metrics["triggered_30d"]

    # 2. Forecast T+1 .. T+5 trigger price, ratio (P_trig / Close_T), and headroom %
    # On future trading day T+d, assuming future index stays flat (I_{T+d} = I_T):
    # - 10-day window covers known bases s in [T+d-10, T]: P_trig_10(s) = A_s * (1.00 + I_T / I_s)
    # - 30-day window covers known bases s in [T+d-30, T]: P_trig_30(s) = A_s * (2.00 + I_T / I_s)
    forecast: dict[str, Any] = {}
    for d in range(1, 6):
        s_start_10 = max(0, t_idx + d - 10)
        s_start_30 = max(0, t_idx + d - 30)

        p10_min = np.inf
        for s in range(s_start_10, t_idx + 1):
            a_s = adj[s]
            i_s = index_closes[s]
            if a_s > 0 and np.isfinite(i_s) and i_s > 0:
                p_cand = a_s * (1.0 + idx_t / i_s)
                if p_cand < p10_min:
                    p10_min = p_cand

        p30_min = np.inf
        for s in range(s_start_30, t_idx + 1):
            a_s = adj[s]
            i_s = index_closes[s]
            if a_s > 0 and np.isfinite(i_s) and i_s > 0:
                p_cand = a_s * (2.0 + idx_t / i_s)
                if p_cand < p30_min:
                    p30_min = p_cand

        if p10_min <= p30_min:
            p_trig = float(p10_min)
            rule_lbl = "10日"
        else:
            p_trig = float(p30_min)
            rule_lbl = "30日"

        ratio = round(p_trig / close_t, 3)
        headroom_pct = round((p_trig / close_t - 1.0) * 100.0, 2)
        p_trig_round = round(p_trig, 2)
        sign = "+" if headroom_pct >= 0 else ""
        prefix = "🚨" if headroom_pct <= 0 else ("🔴" if headroom_pct < limit_pct else "")
        cell_lbl = f"{prefix}{ratio:.3f} ({sign}{headroom_pct:.2f}%) / ¥{p_trig_round:.2f} [{rule_lbl}]"

        forecast[f"t{d}_price"] = p_trig_round
        forecast[f"t{d}_ratio"] = ratio
        forecast[f"t{d}_pct"] = headroom_pct
        forecast[f"t{d}_rule"] = rule_lbl
        forecast[f"t{d}_label"] = cell_lbl

    # Check if tomorrow's standard limit-up price would hit or breach T+1 trigger
    next_zt_px = round(close_t * (1.0 + limit_pct / 100.0), 2)
    zt_tomorrow_triggers = bool(next_zt_px >= forecast["t1_price"] - 0.005)

    # Human-readable status & compact badge for Tab 1 relay ladder
    if triggered_10d and triggered_30d:
        status_lbl = "🚨 已双触发(10日+30日)"
        badge = "🚨 已触发双异动"
    elif triggered_10d:
        status_lbl = f"🚨 已触发10日异动({best_10_dev:.2f}%)"
        badge = f"🚨 已触发10日({best_10_dev:.2f}%)"
    elif triggered_30d:
        status_lbl = f"🚨 已触发30日异动({best_30_dev:.2f}%)"
        badge = f"🚨 已触发30日({best_30_dev:.2f}%)"
    elif zt_tomorrow_triggers:
        status_lbl = f"🔴 T+1涨停必异动(空间{forecast['t1_pct']:+.2f}%)"
        badge = f"🔴 明日涨停必异动({forecast['t1_pct']:+.2f}%)"
    else:
        status_lbl = f"🟠 临近异动(T+1空间{forecast['t1_pct']:+.2f}%)"
        badge = f"🟠 临近异动(10日{best_10_dev:.2f}%)"

    return {
        **metrics,
        "zt_tomorrow_triggers": zt_tomorrow_triggers,
        "status_label": status_lbl,
        "alert_badge": badge,
        **forecast,
    }


def _load_market_db_overlay_bars(
    after_date: str,
    up_to_date: str,
    db_path: Path | str,
) -> tuple[pd.DataFrame, list[str]]:
    """Load active limit-up/prev-zt/zb/dt pool closes from market.db for dates newer than DuckDB."""
    if not Path(db_path).exists() or not after_date or up_to_date <= after_date:
        return pd.DataFrame(), []
    init_db(db_path)
    frames: list[pd.DataFrame] = []
    with get_connection(db_path) as conn:
        for tbl in ("zt_pool", "prev_zt_pool", "zb_pool", "dt_pool"):
            q = pd.read_sql_query(
                f"""
                SELECT trade_date, code, name, close_price AS close, pct_chg
                FROM {tbl}
                WHERE trade_date > ? AND trade_date <= ? AND close_price IS NOT NULL AND close_price > 0
                """,
                conn,
                params=(after_date, up_to_date),
            )
            if not q.empty:
                frames.append(q)
    return _merge_overlay_bars(frames)


def _merge_overlay_bars(frames: list[pd.DataFrame]) -> tuple[pd.DataFrame, list[str]]:
    if not frames:
        return pd.DataFrame(), []
    merged = pd.concat(frames, ignore_index=True).drop_duplicates(subset=["trade_date", "code"], keep="first")
    merged["code"] = merged["code"].astype(str).str.zfill(6)
    merged["close"] = pd.to_numeric(merged["close"], errors="coerce")
    merged["pct_chg"] = pd.to_numeric(merged["pct_chg"], errors="coerce").fillna(0.0)
    merged["preclose"] = np.where(
        (1.0 + merged["pct_chg"] / 100.0) > 0,
        merged["close"] / (1.0 + merged["pct_chg"] / 100.0),
        merged["close"],
    )
    blended_dates = sorted(merged["trade_date"].astype(str).unique().tolist())
    return merged, blended_dates


def _scan_bars(conn, min_window_date: str, duck_cutoff_td: str) -> pd.DataFrame:
    """Only filter eligibility. Raw price ranges cannot bound adjusted relative returns."""
    return conn.execute(
        """
        WITH recent AS (
            SELECT b.trade_date, b.code, b.close, b.preclose, b.pct_chg, b.is_st, b.lianban_count
            FROM daily_bars b
            WHERE b.trade_date >= ? AND b.trade_date <= ? AND b.tradestatus = 1
              AND regexp_full_match(b.trade_date, '[0-9]{8}')
              AND try_strptime(b.trade_date, '%Y%m%d') IS NOT NULL
        ),
        cand AS (
            SELECT code
            FROM recent
            GROUP BY code
            HAVING MAX(is_st) = 0
               AND MIN(close) > 0
        )
        SELECT r.trade_date, r.code, COALESCE(m.name, '') AS name, COALESCE(m.industry, '') AS industry,
               r.close, r.preclose, r.pct_chg, r.lianban_count
        FROM recent r
        INNER JOIN cand c ON r.code = c.code
        LEFT JOIN stock_meta m ON r.code = m.code
        ORDER BY r.code ASC, r.trade_date ASC
        """,
        [min_window_date, duck_cutoff_td],
    ).df()


def scan_market_severe_anomalies(
    *,
    as_of_date: str | None = None,
    min_10d_dev: float = 65.0,
    min_30d_dev: float = 150.0,
    db_path: Path | str = DEFAULT_DB_PATH,
    history_db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> AnomalyScanResult:
    """Scan all non-ST A-share stocks for approaching/triggered 10d(100%) and 30d(200%) severe anomalies."""
    res = AnomalyScanResult()
    if not Path(history_db_path).exists():
        return res

    init_history_db(history_db_path)
    with get_history_connection(history_db_path, read_only=True) as conn:
        max_bar_td = conn.execute("SELECT MAX(trade_date) FROM daily_bars").fetchone()[0]
        if not max_bar_td:
            return res
        duckdb_max = str(max_bar_td)
        res.duckdb_max_date = duckdb_max

        target_td = str(as_of_date) if as_of_date else duckdb_max
        duck_cutoff_td = min(target_td, duckdb_max)
        res.as_of_date = target_td

        # Fetch last 45 trading days up to duck_cutoff_td (covers full 30-day window + buffer)
        d_rows = conn.execute(
            """
            SELECT DISTINCT trade_date FROM daily_bars
            WHERE trade_date <= ?
            ORDER BY trade_date DESC
            LIMIT 45
            """,
            [duck_cutoff_td],
        ).fetchall()
        if len(d_rows) < 2:
            return res
        min_window_date = str(d_rows[-1][0])

        bars_df = _scan_bars(conn, min_window_date, duck_cutoff_td)
        # A cache-only or blended row must not reintroduce a known ST security.
        st_codes = {r[0] for r in conn.execute("""
            SELECT DISTINCT code FROM daily_bars
            WHERE trade_date BETWEEN ? AND ? AND is_st != 0
              AND regexp_full_match(trade_date, '[0-9]{8}')
              AND try_strptime(trade_date, '%Y%m%d') IS NOT NULL
        """, [min_window_date, duck_cutoff_td]).fetchall()}

        tot_non_st = conn.execute(
            "SELECT COUNT(DISTINCT code) FROM daily_bars WHERE trade_date = ? AND is_st = 0 AND tradestatus = 1",
            [duck_cutoff_td],
        ).fetchone()[0]
        res.scanned_stocks = int(tot_non_st or 0)

        # Load index bars & cached forward-adjusted candidate bars on the SAME DuckDB connection
        idx_df = conn.execute(
            """
            SELECT trade_date, index_code, close, pct_chg
            FROM index_daily_bars
            WHERE trade_date >= ? AND trade_date <= ?
            ORDER BY index_code ASC, trade_date ASC
            """,
            [min_window_date, target_td],
        ).df()
        qfq_df = conn.execute(
            """
            SELECT trade_date, code, close
            FROM recent_qfq_bars
            WHERE trade_date >= ? AND trade_date <= ?
            ORDER BY code ASC, trade_date ASC
            """,
            [min_window_date, target_td],
        ).df()

        qfq_only_meta = pd.DataFrame()
        if not qfq_df.empty:
            qfq_only_codes = sorted(set(qfq_df["code"].astype(str).str.zfill(6).tolist()) - set(bars_df["code"].astype(str).tolist()))
            if qfq_only_codes:
                ph = ", ".join(["?"] * len(qfq_only_codes))
                qfq_only_meta = conn.execute(
                    f"SELECT code, name, industry FROM stock_meta WHERE code IN ({ph})",
                    qfq_only_codes,
                ).df()

    if idx_df.empty:
        res.has_index_data = False
        return res
    res.has_index_data = True

    # Build fast lookup {index_code: {trade_date: close}} with forward-fill support on exact date
    idx_map: dict[str, dict[str, float]] = {}
    for ic, grp in idx_df.groupby("index_code", sort=False):
        idx_map[str(ic)] = dict(zip(grp["trade_date"].astype(str), grp["close"].astype(float)))

    # Attach cached forward-adjusted (前复权) candidate bars up to target_td (exact same-day 15:35 closes)
    qfq_by_code: dict[str, pd.DataFrame] = {}
    if not qfq_df.empty:
        res.qfq_max_date = str(qfq_df["trade_date"].max())
        qfq_by_code = {str(c).zfill(6): g.sort_values("trade_date") for c, g in qfq_df.groupby("code", sort=False)}
        if not qfq_only_meta.empty:
            m_extra = qfq_only_meta.copy()
            m_extra["trade_date"] = duck_cutoff_td
            m_extra["close"] = np.nan
            m_extra["preclose"] = np.nan
            m_extra["pct_chg"] = 0.0
            m_extra["lianban_count"] = 0
            bars_df = pd.concat([bars_df, m_extra], ignore_index=True)

    # If selected market.db date is newer than DuckDB daily_bars (e.g., 15:35 before 17:30 Baostock),
    # blend active pool bars so today's consecutive-board stocks get live same-day anomaly metrics.
    overlay_df, blended_dates = _load_market_db_overlay_bars(duckdb_max, target_td, db_path=db_path)
    res.blended_dates = blended_dates
    if not overlay_df.empty:
        extra_codes = sorted(set(overlay_df["code"].tolist()) - set(bars_df["code"].astype(str).tolist()))
        if extra_codes:
            ph = ", ".join(["?"] * len(extra_codes))
            with get_history_connection(history_db_path, read_only=True) as conn:
                extra_bars = conn.execute(
                    f"""
                    SELECT b.trade_date, b.code, COALESCE(m.name, '') AS name, COALESCE(m.industry, '') AS industry,
                           b.close, b.preclose, b.pct_chg, b.lianban_count
                    FROM daily_bars b
                    LEFT JOIN stock_meta m ON b.code = m.code
                    WHERE b.trade_date >= ? AND b.trade_date <= ?
                      AND b.tradestatus = 1 AND b.is_st = 0 AND b.code IN ({ph})
                    ORDER BY b.code ASC, b.trade_date ASC
                    """,
                    [min_window_date, duck_cutoff_td, *extra_codes],
                ).df()
            if not extra_bars.empty:
                bars_df = pd.concat([bars_df, extra_bars], ignore_index=True)

        ind_lookup = (
            dict(zip(bars_df["code"].astype(str), bars_df["industry"].astype(str)))
            if not bars_df.empty
            else {}
        )
        ov_add = overlay_df.copy()
        ov_add["industry"] = ov_add["code"].map(lambda c: ind_lookup.get(c, ""))
        ov_add["lianban_count"] = 0
        bars_df = pd.concat(
            [bars_df, ov_add[["trade_date", "code", "name", "industry", "close", "preclose", "pct_chg", "lianban_count"]]],
            ignore_index=True,
        )
        bars_df = bars_df.drop_duplicates(subset=["trade_date", "code"], keep="last").sort_values(
            ["code", "trade_date"], ascending=True
        )

    if st_codes:
        bars_df = bars_df.loc[~bars_df.code.isin(st_codes)]
    if bars_df.empty:
        return res

    return _evaluate_candidates(res, bars_df, qfq_by_code, idx_map, min_10d_dev, min_30d_dev)


def _evaluate_candidates(
    res: AnomalyScanResult, bars_df: pd.DataFrame, qfq_by_code: dict[str, pd.DataFrame],
    idx_map: dict[str, dict[str, float]], min_10d_dev: float, min_30d_dev: float,
    *, calendar: list[str] | None = None, suspended: set[tuple[str, str]] | None = None,
) -> AnomalyScanResult:
    """Score and sort in one place. With a calendar use only continuous, dated evidence."""
    alert_rows: list[dict[str, Any]] = []
    badge_map: dict[str, str] = {}

    # Normalize once. Keep the original groups for metadata and QFQ-only
    # codes, including codes with no non-null daily close.
    daily = bars_df.dropna(subset=["close"]).sort_values(["code", "trade_date"])
    indices = daily.groupby("code", sort=False).indices
    dates = daily["trade_date"].astype(str).to_numpy()
    closes = pd.to_numeric(daily["close"], errors="coerce").to_numpy(dtype=float)
    pre = pd.to_numeric(daily["preclose"], errors="coerce").to_numpy(dtype=float)
    pct = pd.to_numeric(daily["pct_chg"], errors="coerce").fillna(0.0).to_numpy(dtype=float)

    for code_raw, rows in bars_df.groupby("code", sort=False).indices.items():
        code_s = str(code_raw).zfill(6)
        bench = get_benchmark_for_code(code_s)
        if bench is None:
            continue
        idx_code, idx_name, lim_pct = bench
        bench_series = idx_map.get(idx_code)
        if not bench_series:
            continue

        # Prefer exact Tencent forward-adjusted (前复权) series when cached and at least as fresh as DuckDB bars
        loc = indices.get(code_raw)
        max_bar_d = dates[loc[-1]] if loc is not None else ""
        qfq_g = qfq_by_code.get(code_s)
        use_qfq = (
            qfq_g is not None
            and len(qfq_g) >= 2
            and str(qfq_g["trade_date"].iloc[-1]) >= max_bar_d
        )

        if use_qfq:
            tds = qfq_g["trade_date"].astype(str).tolist()
            raw_closes = pd.to_numeric(qfq_g["close"], errors="coerce").to_numpy(dtype=float)
            raw_pre = np.concatenate(([raw_closes[0]], raw_closes[:-1]))
            raw_pct = np.where(raw_pre > 0, (raw_closes / raw_pre - 1.0) * 100.0, 0.0)
        else:
            if loc is None or len(loc) < 2:
                continue
            tds = dates[loc].tolist()
            raw_closes, raw_pre, raw_pct = closes[loc], pre[loc], pct[loc]

        # Align stock dates to available benchmark index dates
        idx_vals = np.array([bench_series.get(td, np.nan) for td in tds], dtype=float)
        if calendar is None and np.isnan(idx_vals[-1]) and tds[-1] in res.blended_dates:
            idx_vals[-1] = bench_series[max(bench_series)]
        valid_mask = np.isfinite(idx_vals) & (idx_vals > 0) & np.isfinite(raw_closes) & (raw_closes > 0)
        if calendar is not None:
            # Stop at the first unverified session. Dropping interior gaps changes rolling windows.
            positions = {td: i for i, td in enumerate(tds)}
            for td in reversed(calendar):
                if td > tds[-1] or (suspended and (code_s, td) in suspended):
                    continue
                pos = positions.get(td)
                if pos is None or not valid_mask[pos]:
                    valid_mask &= np.asarray(tds) > td
                    break
        if valid_mask.sum() < 2:
            continue

        tds_v = [td for td, ok in zip(tds, valid_mask) if ok]
        closes_v = raw_closes[valid_mask]
        pre_v = raw_pre[valid_mask]
        pct_v = raw_pct[valid_mask]
        idx_v = idx_vals[valid_mask]

        current = _deviations(closes_v, pre_v, pct_v, idx_v)
        if current is None:
            continue
        adj, m = current
        if calendar is not None:
            # The read-only adapter tracks evaluable candidates separately from universe size.
            res.scanned_stocks += 1

        near_10 = m["dev_10d"] >= float(min_10d_dev)
        near_30 = m["dev_30d"] >= float(min_30d_dev)
        if not (near_10 or near_30 or m["triggered_10d"] or m["triggered_30d"]):
            continue

        m = _with_forecast(adj, idx_v, lim_pct, m)
        if near_10 or m["triggered_10d"]:
            res.near_10d_count += 1
        if m["triggered_10d"]:
            res.triggered_10d_count += 1
        if near_30 or m["triggered_30d"]:
            res.near_30d_count += 1
        if m["triggered_30d"]:
            res.triggered_30d_count += 1
        if m["zt_tomorrow_triggers"]:
            res.zt_tomorrow_trigger_count += 1

        grp = bars_df.iloc[rows]
        name_vals = [str(v) for v in grp["name"].dropna().tolist() if str(v).strip()]
        ind_vals = [str(v) for v in grp["industry"].dropna().tolist() if str(v).strip()]
        name_s = name_vals[-1] if name_vals else ""
        ind_s = ind_vals[-1] if ind_vals else ""
        badge_map[code_s] = m["alert_badge"]

        urgency = (
            2 if (m["triggered_10d"] or m["triggered_30d"]) else (1 if m["zt_tomorrow_triggers"] else 0)
        )
        alert_rows.append(
            {
                "code": code_s,
                "name": name_s,
                "industry": ind_s,
                "benchmark": idx_name,
                "limit_pct": lim_pct,
                "data_date": tds_v[-1],
                **({"observations": len(tds_v)} if calendar is not None else {}),
                "urgency": urgency,
                **m,
            }
        )

    if alert_rows:
        alerts_df = pd.DataFrame(alert_rows).sort_values(
            ["urgency", "t1_pct", "dev_10d", "dev_30d"],
            ascending=[False, True, False, False],
        ).reset_index(drop=True)
        res.alerts_df = alerts_df
    res.badge_map = badge_map
    return res
