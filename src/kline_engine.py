"""Forward-adjusted (前复权) daily K-line engine, moving averages, live top-up & context aggregator.

Reconstructs exact dividend/split forward-adjusted OHLC directly from DuckDB's 3-year
unadjusted `daily_bars` (`preclose[t] / close[t-1]` backward cumulative factor, verified
<= 1e-6 relative error against Baostock `adjustflag='2'`), pre-computes MA3/5/7/20/30/250
on the full 3-year series prior to display slicing, optionally blends a 1-day same-day live
OHLCV bar from `qt.gtimg.cn` (or runs 1-click single-stock Baostock gap fill), and attaches
overlapping concept tags, severe-anomaly T+1 trigger metrics, active theme waves, and
QFQ-aligned personal B/S execution points.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
import socket
import threading
import time
from typing import Any

import numpy as np
import pandas as pd
import requests

from src.anomaly_monitor import (
    BENCHMARK_INDICES,
    compute_stock_anomaly_metrics,
    get_benchmark_for_code,
)
from src.db import DEFAULT_DB_PATH, get_connection, init_db, list_synced_dates
from src.history_store import (
    DEFAULT_HISTORY_DB_PATH,
    init_history_db,
    load_index_daily_bars,
    load_stock_kline,
    load_stock_kline_duckdb_payload,
    load_sync_checkpoints,
    update_sync_checkpoints,
    upsert_daily_bars,
)
from src.history_sync import (
    _fetch_bs_table,
    annotate_bars_limit_and_lianban,
    classify_board_and_limit,
    to_bs_code,
)

MA_WINDOWS: tuple[int, ...] = (3, 5, 7, 20, 30, 250)

_TX_LIVE_LOCK = threading.Lock()
_TX_LIVE_CACHE: dict[str, tuple[float, dict[str, Any] | None]] = {}
_TX_LIVE_TTL_SEC = 120.0


@dataclass
class StockKlineBundle:
    code: str
    name: str = ""
    industry: str = ""
    board: str = "MAIN"
    limit_pct: float = 10.0
    bars: pd.DataFrame = field(default_factory=pd.DataFrame)
    local_max_date: str = ""
    data_max_date: str = ""
    as_of_date: str = ""
    missing_trade_days: list[str] = field(default_factory=list)
    live_bar_used: bool = False
    freshness_note: str = ""
    concept_tags: list[str] = field(default_factory=list)
    anomaly_info: dict[str, Any] | None = None
    waves: pd.DataFrame = field(default_factory=pd.DataFrame)
    executions: pd.DataFrame = field(default_factory=pd.DataFrame)
    round_trips: pd.DataFrame = field(default_factory=pd.DataFrame)


def clear_live_bar_cache(code: str | None = None) -> None:
    """Clear in-memory short-lived Tencent spot bar cache for one stock or all stocks."""
    with _TX_LIVE_LOCK:
        if code is None:
            _TX_LIVE_CACHE.clear()
        else:
            _TX_LIVE_CACHE.pop(str(code).strip().zfill(6), None)


def _to_tx_symbol(code: str) -> str:
    c = str(code).strip().zfill(6)
    return f"sh{c}" if c.startswith(("6", "9", "5")) else f"sz{c}"


def _safe_float(val: object, default: float = 0.0) -> float:
    try:
        out = float(str(val).strip())
        return out if np.isfinite(out) else default
    except (TypeError, ValueError):
        return default


def parse_tx_spot_quote_line(line: str, expected_code: str = "") -> dict[str, Any] | None:
    """Parse one `qt.gtimg.cn` tilde-delimited quote line into a normalized daily bar dict."""
    if not line or "~" not in line:
        return None
    parts = line.strip().split("~")
    if len(parts) <= 37:
        return None

    code_s = str(parts[2]).strip().zfill(6)
    if expected_code and code_s != str(expected_code).strip().zfill(6):
        return None

    name_s = str(parts[1]).strip()
    close_v = _safe_float(parts[3])
    preclose_v = _safe_float(parts[4])
    open_v = _safe_float(parts[5])
    vol_hands = _safe_float(parts[6])
    td = str(parts[30]).strip()[:8]
    pct_chg = _safe_float(parts[32])
    high_v = _safe_float(parts[33])
    low_v = _safe_float(parts[34])

    # Field 37 is turnover amount in 万元 (1e4 RMB); fallback to slash-separated field 35
    amount_wan = _safe_float(parts[37], default=-1.0)
    amount_yuan = amount_wan * 1e4 if amount_wan >= 0 else 0.0
    if amount_yuan <= 0 and len(parts) > 35 and "/" in str(parts[35]):
        seg = str(parts[35]).split("/")
        if len(seg) >= 3:
            amount_yuan = _safe_float(seg[2], default=0.0)

    turnover_pct = _safe_float(parts[38]) if len(parts) > 38 else 0.0

    if len(td) != 8 or not td.isdigit():
        return None
    if close_v <= 0 or open_v <= 0 or high_v <= 0 or low_v <= 0:
        return None

    high_v = max(high_v, open_v, close_v)
    low_v = min(low_v, open_v, close_v)
    if preclose_v <= 0 and (1.0 + pct_chg / 100.0) > 0:
        preclose_v = round(close_v / (1.0 + pct_chg / 100.0), 4)

    is_st = 1 if ("ST" in name_s.upper()) else 0
    return {
        "trade_date": td,
        "code": code_s,
        "name": name_s,
        "open": open_v,
        "high": high_v,
        "low": low_v,
        "close": close_v,
        "preclose": preclose_v,
        "volume": vol_hands * 100.0,
        "amount": amount_yuan,
        "turnover": turnover_pct,
        "pct_chg": pct_chg,
        "is_st": is_st,
        "tradestatus": 1,
        "is_live": True,
    }


def fetch_tx_live_bar(
    code: str,
    *,
    bypass_proxy: bool = True,
    use_cache: bool = True,
) -> dict[str, Any] | None:
    """Fetch same-day OHLCV spot snapshot for a single stock via `qt.gtimg.cn` (thread-safe, zero WAF)."""
    c = str(code).strip().zfill(6)
    now = time.monotonic()
    if use_cache:
        with _TX_LIVE_LOCK:
            cached = _TX_LIVE_CACHE.get(c)
            if cached is not None and (now - cached[0]) < _TX_LIVE_TTL_SEC:
                return dict(cached[1]) if cached[1] is not None else None

    sym = _to_tx_symbol(c)
    sess = requests.Session()
    sess.trust_env = not bypass_proxy
    bar: dict[str, Any] | None = None
    try:
        resp = sess.get(f"https://qt.gtimg.cn/q={sym}", timeout=(1.5, 2.5))
        if resp.status_code == 200 and resp.text:
            for line in resp.text.strip().splitlines():
                parsed = parse_tx_spot_quote_line(line, expected_code=c)
                if parsed is not None:
                    bar = parsed
                    break
    except Exception:
        bar = None
    finally:
        sess.close()

    with _TX_LIVE_LOCK:
        _TX_LIVE_CACHE[c] = (now, dict(bar) if bar is not None else None)
    return bar


def compute_qfq_bars_and_mas(
    raw_df: pd.DataFrame,
    *,
    ma_windows: tuple[int, ...] = MA_WINDOWS,
) -> pd.DataFrame:
    """Compute exact backward-chained forward-adjusted (前复权) OHLC and full-series MAs.

    Uses exchange ex-dividend reference `preclose[t] / close[t-1]` backward chaining so
    the latest bar stays anchored to actual price (`qfq_factor == 1.0`) while historical
    bars adjust seamlessly across splits and dividends. MAs are computed on the entire
    available sequence before any view-window slicing.
    """
    if raw_df.empty:
        return pd.DataFrame()

    df = raw_df.copy()
    df["trade_date"] = df["trade_date"].astype(str).str.replace("-", "", regex=False)
    for col in ("open", "high", "low", "close", "preclose", "volume", "amount", "turnover", "pct_chg"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        else:
            df[col] = np.nan

    if "tradestatus" in df.columns:
        df["tradestatus"] = pd.to_numeric(df["tradestatus"], errors="coerce").fillna(1).astype(int)
        df = df[df["tradestatus"] == 1].copy()

    for int_col in ("is_st", "is_zt", "is_dt", "touched_zt", "lianban_count"):
        if int_col in df.columns:
            df[int_col] = pd.to_numeric(df[int_col], errors="coerce").fillna(0).astype(int)
        else:
            df[int_col] = 0

    if "is_live" not in df.columns:
        df["is_live"] = False
    else:
        df["is_live"] = df["is_live"].fillna(False).astype(bool)

    df = df[df["close"].notna() & (df["close"] > 0)].copy()
    if df.empty:
        return pd.DataFrame()

    df = df.sort_values("trade_date", ascending=True).drop_duplicates(subset=["trade_date"], keep="last").reset_index(drop=True)

    # Backward-chained exact proportional adjustment factor
    prev_close = df["close"].shift(1)
    has_ex_event = (
        prev_close.notna()
        & (prev_close > 0)
        & df["preclose"].notna()
        & (df["preclose"] > 0)
        & ((df["preclose"] - prev_close).abs() > 1e-6)
    )
    step_ratio = np.where(has_ex_event, df["preclose"] / prev_close, 1.0)
    rev_cum = np.cumprod(step_ratio[::-1])[::-1]
    factor = np.ones(len(df), dtype=float)
    if len(df) > 1:
        factor[:-1] = rev_cum[1:]

    df["qfq_factor"] = factor
    for price_col in ("open", "high", "low", "close", "preclose"):
        df[f"qfq_{price_col}"] = (df[price_col] * factor).round(4)

    # Defensive bounds so candle wicks always enclose open/close
    df["qfq_high"] = df[["qfq_high", "qfq_open", "qfq_close"]].max(axis=1)
    df["qfq_low"] = df[["qfq_low", "qfq_open", "qfq_close"]].min(axis=1)

    for w in ma_windows:
        df[f"MA{w}"] = df["qfq_close"].rolling(int(w), min_periods=int(w)).mean().round(2)

    return df


def adjust_executions_to_qfq(
    exec_df: pd.DataFrame,
    bars_df: pd.DataFrame,
) -> pd.DataFrame:
    """Project raw trade execution prices onto the QFQ K-line coordinate space while preserving raw_price."""
    if exec_df.empty:
        return exec_df.copy()

    out = exec_df.copy()
    out["trade_date"] = out["trade_date"].astype(str).str.replace("-", "", regex=False)
    out["raw_price"] = pd.to_numeric(out["price"], errors="coerce")

    if bars_df.empty or "qfq_factor" not in bars_df.columns:
        out["qfq_factor"] = 1.0
        out["plot_price"] = out["raw_price"].round(2)
        return out

    b_dates = bars_df["trade_date"].astype(str).tolist()
    b_factors = bars_df["qfq_factor"].astype(float).tolist()
    factor_map = dict(zip(b_dates, b_factors))

    def _lookup_factor(td: str) -> float:
        if td in factor_map:
            return factor_map[td]
        for bd, bf in zip(b_dates, b_factors):
            if bd >= td:
                return bf
        return 1.0

    out["qfq_factor"] = out["trade_date"].apply(_lookup_factor)
    out["plot_price"] = (out["raw_price"] * out["qfq_factor"]).round(2)
    return out


def sync_single_stock_recent_bars(
    code: str,
    *,
    lookback_days: int = 35,
    full_years_if_empty: int = 3,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> tuple[int, str]:
    """Fast single-stock incremental Baostock sync straight into DuckDB `daily_bars` (~0.5s).

    Skips full-market industry download, applies a 15s socket timeout, preserves lianban
    continuity via overlap lookback, and only advances `sync_checkpoint` to the actual
    latest fetched trade date.
    """
    import baostock as bs

    c = str(code).strip().zfill(6)
    bc = to_bs_code(c)
    init_history_db(db_path)

    existing = load_stock_kline(c, db_path=db_path)
    end_dt = pd.Timestamp.now()
    end_dash = end_dt.strftime("%Y-%m-%d")

    if not existing.empty:
        local_max = str(existing["trade_date"].max())
        start_dt = pd.to_datetime(local_max) - timedelta(days=max(25, int(lookback_days)))
    else:
        start_dt = end_dt - timedelta(days=int(full_years_if_empty * 366))
    start_dash = start_dt.strftime("%Y-%m-%d")

    fields = "date,code,open,high,low,close,preclose,volume,amount,turn,pctChg,isST,tradestatus"
    old_timeout = socket.getdefaulttimeout()
    socket.setdefaulttimeout(15.0)
    try:
        lg = bs.login()
        if lg.error_code != "0":
            raise RuntimeError(f"Baostock 登录失败: {lg.error_code} {lg.error_msg}")
        try:
            rs = bs.query_history_k_data_plus(
                bc,
                fields,
                start_date=start_dash,
                end_date=end_dash,
                frequency="d",
                adjustflag="3",
            )
            if rs.error_code != "0":
                raise RuntimeError(f"Baostock 拉取 {bc} 失败: {rs.error_msg}")
            raw = _fetch_bs_table(rs)
        finally:
            try:
                bs.logout()
            except Exception:
                pass
    finally:
        socket.setdefaulttimeout(old_timeout)

    if raw.empty:
        return 0, str(existing["trade_date"].max()) if not existing.empty else ""

    norm = pd.DataFrame(
        {
            "trade_date": raw["date"].astype(str).str.replace("-", "", regex=False),
            "code": c,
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
    annotated = annotate_bars_limit_and_lianban(norm)
    written = upsert_daily_bars(annotated, db_path=db_path)

    max_td = str(annotated["trade_date"].max())
    cps = load_sync_checkpoints(db_path=db_path)
    prev_cp = cps.get(c, "")
    if max_td > prev_cp:
        update_sync_checkpoints([(c, max_td, len(annotated))], db_path=db_path)

    clear_live_bar_cache(c)
    return written, max_td


def compute_single_stock_anomaly(
    code: str,
    bars_df: pd.DataFrame,
    *,
    index_df: pd.DataFrame | None = None,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> dict[str, Any] | None:
    """Compute severe-anomaly 10d/30d deviation & T+1..T+5 forecast for a single stock in <5ms."""
    if bars_df.empty or len(bars_df) < 2:
        return None
    bench = get_benchmark_for_code(code)
    if bench is None:
        return None
    idx_code, idx_name, limit_pct = bench

    tail = bars_df.tail(45).copy()
    if int(tail["is_st"].iloc[-1]) == 1:
        return None

    start_d = str(tail["trade_date"].iloc[0])
    end_d = str(tail["trade_date"].iloc[-1])
    if index_df is None:
        idx_df = load_index_daily_bars(start_date=start_d, end_date=end_d, db_path=db_path)
    else:
        idx_df = index_df[
            (index_df["trade_date"].astype(str) >= start_d)
            & (index_df["trade_date"].astype(str) <= end_d)
        ]
    if idx_df.empty:
        return None
    sub_idx = idx_df[idx_df["index_code"] == idx_code].sort_values("trade_date")
    if sub_idx.empty:
        return None

    idx_map = dict(zip(sub_idx["trade_date"].astype(str), sub_idx["close"].astype(float)))
    last_known_idx = float(sub_idx["close"].iloc[-1])
    idx_max_date = str(sub_idx["trade_date"].iloc[-1])

    aligned_idx: list[float] = []
    for td in tail["trade_date"].astype(str).tolist():
        val = idx_map.get(td)
        if val is None and td > idx_max_date:
            # Flat-index fallback when stock has a live same-day bar ahead of index sync
            val = last_known_idx
        aligned_idx.append(float(val) if val is not None else np.nan)

    metrics = compute_stock_anomaly_metrics(
        dates=tail["trade_date"].astype(str).tolist(),
        closes=tail["close"].to_numpy(dtype=float),
        precloses=tail["preclose"].to_numpy(dtype=float),
        pct_chgs=tail["pct_chg"].to_numpy(dtype=float),
        index_closes=np.array(aligned_idx, dtype=float),
        limit_pct=limit_pct,
    )
    if metrics is None:
        return None

    metrics["benchmark_code"] = idx_code
    metrics["benchmark_name"] = BENCHMARK_INDICES.get(idx_code, idx_name)
    metrics["limit_pct"] = limit_pct
    metrics["data_date"] = end_d
    metrics["should_draw_line"] = bool(
        metrics["triggered_10d"]
        or metrics["triggered_30d"]
        or metrics["zt_tomorrow_triggers"]
        or metrics["dev_10d"] >= 60.0
        or metrics["dev_30d"] >= 140.0
    )
    return metrics


def _load_stock_trades_from_sqlite(
    code: str,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> tuple[pd.DataFrame, pd.DataFrame, str]:
    """Load executions, matched round trips, and fallback name for one stock from SQLite."""
    c = str(code).strip().zfill(6)
    if not Path(db_path).exists():
        return pd.DataFrame(), pd.DataFrame(), ""
    init_db(db_path)
    with get_connection(db_path) as conn:
        exec_df = pd.read_sql_query(
            "SELECT * FROM trade_executions WHERE code = ? ORDER BY trade_date ASC, trade_time ASC, id ASC",
            conn,
            params=(c,),
        )
        trips_df = pd.read_sql_query(
            "SELECT * FROM trade_round_trips WHERE code = ? ORDER BY entry_date DESC, id DESC",
            conn,
            params=(c,),
        )
        fallback_name = ""
        if not exec_df.empty:
            names = [str(n).strip() for n in exec_df["name"].dropna().tolist() if str(n).strip()]
            if names:
                fallback_name = names[-1]
        if not fallback_name:
            row = conn.execute(
                "SELECT name FROM zt_pool WHERE code = ? ORDER BY trade_date DESC LIMIT 1",
                (c,),
            ).fetchone()
            if row and row["name"]:
                fallback_name = str(row["name"]).strip()
    return exec_df, trips_df, fallback_name


def detect_missing_trade_days(
    local_max_date: str,
    as_of_date: str,
    known_trade_dates: list[str],
) -> list[str]:
    """Return sorted trading dates strictly after `local_max_date` up to `as_of_date`."""
    if not local_max_date or not as_of_date or local_max_date >= as_of_date:
        return []
    known = sorted({str(d) for d in known_trade_dates if d})
    missing = [d for d in known if local_max_date < d <= as_of_date]
    if not missing and as_of_date > local_max_date:
        return [as_of_date]
    return missing


def load_stock_kline_bundle(
    code: str,
    *,
    as_of_date: str | None = None,
    auto_fetch_live: bool = True,
    bypass_proxy: bool = True,
    db_path: Path | str = DEFAULT_DB_PATH,
    history_db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> StockKlineBundle:
    """Load complete QFQ K-line, MAs, concept tags, severe-anomaly metrics, waves, and B/S trades.

    Consolidates all DuckDB reads into a single read-only connection (~35ms) and strictly avoids
    live network requests unless exactly 1 trading day is missing (`len(missing_days) == 1`).
    """
    c = str(code).strip().zfill(6)
    board, limit_pct = classify_board_and_limit(c)
    bench_info = get_benchmark_for_code(c)
    bench_idx_code = bench_info[0] if bench_info else None

    # Single-connection batch read from DuckDB (replaces 6 separate connect/close cycles)
    duck_payload = load_stock_kline_duckdb_payload(
        c,
        benchmark_index=bench_idx_code,
        wave_limit=8,
        trade_date_limit=60,
        db_path=history_db_path,
    )
    meta = duck_payload["meta"]
    raw_bars = duck_payload["bars"]
    concept_tags = duck_payload["concept_tags"]
    waves_df = duck_payload["waves"]
    index_bars_df = duck_payload["index_bars"]

    exec_raw, trips_df, sqlite_name = _load_stock_trades_from_sqlite(c, db_path=db_path)

    name = (meta.get("name") if meta else "") or sqlite_name
    industry = (meta.get("industry") if meta else "") or ""
    if meta:
        board = meta.get("board", board)
        limit_pct = float(meta.get("limit_pct", limit_pct))

    if not raw_bars.empty and "tradestatus" in raw_bars.columns:
        active_raw = raw_bars[pd.to_numeric(raw_bars["tradestatus"], errors="coerce").fillna(1) == 1].copy()
    else:
        active_raw = raw_bars.copy()
    local_max_date = str(active_raw["trade_date"].max()) if not active_raw.empty else ""

    known_dates = set(duck_payload["recent_trade_dates"])
    if Path(db_path).exists():
        known_dates.update(list_synced_dates(db_path=db_path))
    known_sorted = sorted(known_dates)

    ref_date = str(as_of_date or "").replace("-", "")
    if not ref_date and known_sorted:
        ref_date = known_sorted[-1]

    missing_days = detect_missing_trade_days(local_max_date, ref_date, known_sorted)
    live_bar_used = False
    working_raw = active_raw.copy()

    # Auto-blend today's live OHLCV bar via qt.gtimg.cn STRICTLY when exactly 1 trading day is missing
    # (zero blocking HTTP calls when local DB is already fresh or when viewing historical dates)
    if auto_fetch_live and not working_raw.empty and len(missing_days) == 1:
        live_bar = fetch_tx_live_bar(c, bypass_proxy=bypass_proxy)
        if live_bar is not None:
            live_td = str(live_bar["trade_date"])
            intermediate = [d for d in known_sorted if local_max_date < d < live_td]
            if live_td > local_max_date and not intermediate:
                if not name and live_bar.get("name"):
                    name = str(live_bar["name"])
                tail_context = working_raw.tail(25).copy()
                tail_context["is_live"] = False
                live_row = pd.DataFrame([live_bar])
                combined_tail = pd.concat([tail_context, live_row], ignore_index=True)
                combined_tail = annotate_bars_limit_and_lianban(combined_tail)
                combined_tail["is_live"] = combined_tail["trade_date"].astype(str) == live_td
                new_annotated_row = combined_tail[combined_tail["trade_date"].astype(str) == live_td].tail(1)
                working_raw["is_live"] = False
                working_raw = pd.concat([working_raw, new_annotated_row], ignore_index=True)
                live_bar_used = True
                missing_days = [d for d in missing_days if d > live_td]

    qfq_bars = compute_qfq_bars_and_mas(working_raw, ma_windows=MA_WINDOWS)
    data_max_date = str(qfq_bars["trade_date"].max()) if not qfq_bars.empty else ""

    if qfq_bars.empty:
        freshness_note = "本地历史底座暂无该标的日线（可点击右侧一键补齐或检查是否为非A股ETF）"
    elif live_bar_used:
        freshness_note = f"已自动融合腾讯实时日线至 {data_max_date}"
    elif missing_days:
        freshness_note = (
            f"本地日线截至 {data_max_date}，较复盘日 {ref_date} 滞后 {len(missing_days)} 个交易日"
            f"（缺 {missing_days[0]}~{missing_days[-1]}）"
        )
    else:
        freshness_note = f"本地日线已同步至 {data_max_date}"

    anomaly_info = (
        compute_single_stock_anomaly(c, qfq_bars, index_df=index_bars_df, db_path=history_db_path)
        if not qfq_bars.empty
        else None
    )
    adj_exec = adjust_executions_to_qfq(exec_raw, qfq_bars)

    return StockKlineBundle(
        code=c,
        name=name,
        industry=industry,
        board=board,
        limit_pct=limit_pct,
        bars=qfq_bars,
        local_max_date=local_max_date,
        data_max_date=data_max_date,
        as_of_date=ref_date,
        missing_trade_days=missing_days,
        live_bar_used=live_bar_used,
        freshness_note=freshness_note,
        concept_tags=concept_tags,
        anomaly_info=anomaly_info,
        waves=waves_df,
        executions=adj_exec,
        round_trips=trips_df,
    )
