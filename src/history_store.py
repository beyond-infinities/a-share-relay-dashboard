"""DuckDB historical market store for 2-3 year full-market daily bars, emotion, and sector heat."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
import threading
from typing import Any, Iterator

import duckdb
import pandas as pd

from src.config import get_default_history_db_path
from src.migrations import run_duckdb_migrations

DEFAULT_HISTORY_DB_PATH = get_default_history_db_path()

_LOCKS_GUARD = threading.Lock()
_DB_LOCKS: dict[str, threading.RLock] = {}
_INITIALIZED_DB_KEYS: set[tuple[str, int]] = set()


def _get_db_lock(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _LOCKS_GUARD:
        lock = _DB_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _DB_LOCKS[key] = lock
        return lock


@contextmanager
def get_history_connection(
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
    read_only: bool = False,
) -> Iterator[duckdb.DuckDBPyConnection]:
    """Yield a thread-safe DuckDB connection serialized per DB file to prevent mixed read/write lock conflicts."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = _get_db_lock(path)
    with lock:
        conn = duckdb.connect(str(path), read_only=read_only)
        try:
            yield conn
        finally:
            conn.close()


def reset_history_db_init_cache(db_path: Path | str | None = None) -> None:
    """Clear cached initialization keys (primarily for tests replacing DB files at the same path)."""
    with _LOCKS_GUARD:
        if db_path is None:
            _INITIALIZED_DB_KEYS.clear()
        else:
            target = str(Path(db_path).resolve())
            _INITIALIZED_DB_KEYS.difference_update({k for k in _INITIALIZED_DB_KEYS if k[0] == target})


def init_history_db(db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> None:
    """Create all DuckDB tables for historical bars, checkpoints, and reconstructed emotion (cached per file)."""
    path = Path(db_path)
    if path.exists():
        try:
            cache_key = (str(path.resolve()), path.stat().st_ctime_ns)
            if cache_key in _INITIALIZED_DB_KEYS:
                return
        except OSError:
            pass
    with get_history_connection(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS stock_meta (
                code VARCHAR PRIMARY KEY,
                bs_code VARCHAR NOT NULL,
                name VARCHAR NOT NULL DEFAULT '',
                industry VARCHAR NOT NULL DEFAULT '',
                board VARCHAR NOT NULL DEFAULT 'MAIN',
                limit_pct DOUBLE NOT NULL DEFAULT 10.0,
                updated_at VARCHAR NOT NULL
            );

            CREATE TABLE IF NOT EXISTS daily_bars (
                trade_date VARCHAR NOT NULL,
                code VARCHAR NOT NULL,
                open DOUBLE,
                high DOUBLE,
                low DOUBLE,
                close DOUBLE,
                preclose DOUBLE,
                volume DOUBLE,
                amount DOUBLE,
                turnover DOUBLE,
                pct_chg DOUBLE,
                is_st INTEGER NOT NULL DEFAULT 0,
                tradestatus INTEGER NOT NULL DEFAULT 1,
                is_zt INTEGER NOT NULL DEFAULT 0,
                is_dt INTEGER NOT NULL DEFAULT 0,
                touched_zt INTEGER NOT NULL DEFAULT 0,
                lianban_count INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (trade_date, code)
            );

            CREATE TABLE IF NOT EXISTS sync_checkpoint (
                code VARCHAR PRIMARY KEY,
                last_synced_date VARCHAR NOT NULL,
                row_count INTEGER NOT NULL DEFAULT 0,
                updated_at VARCHAR NOT NULL
            );

            CREATE TABLE IF NOT EXISTS hist_market_daily (
                trade_date VARCHAR PRIMARY KEY,
                zt_count INTEGER NOT NULL DEFAULT 0,
                lianban_count INTEGER NOT NULL DEFAULT 0,
                dt_count INTEGER NOT NULL DEFAULT 0,
                zb_count INTEGER NOT NULL DEFAULT 0,
                zb_rate DOUBLE NOT NULL DEFAULT 0.0,
                max_height INTEGER NOT NULL DEFAULT 0,
                up_count INTEGER NOT NULL DEFAULT 0,
                down_count INTEGER NOT NULL DEFAULT 0,
                total_amount DOUBLE NOT NULL DEFAULT 0.0,
                amount_ma5 DOUBLE,
                amount_ratio_ma5 DOUBLE,
                prev_zt_avg_pct DOUBLE NOT NULL DEFAULT 0.0,
                prev_lb_avg_pct DOUBLE NOT NULL DEFAULT 0.0,
                prev_zt_win_rate DOUBLE NOT NULL DEFAULT 0.0,
                promo_1_to_2_rate DOUBLE,
                promo_2_to_3_rate DOUBLE,
                promo_lb_rate DOUBLE,
                emotion_score DOUBLE NOT NULL DEFAULT 50.0,
                emotion_phase VARCHAR NOT NULL DEFAULT '',
                top_industries_json VARCHAR NOT NULL DEFAULT '[]'
            );

            CREATE TABLE IF NOT EXISTS hist_industry_daily (
                trade_date VARCHAR NOT NULL,
                industry VARCHAR NOT NULL,
                zt_count INTEGER NOT NULL DEFAULT 0,
                lianban_count INTEGER NOT NULL DEFAULT 0,
                max_height INTEGER NOT NULL DEFAULT 0,
                avg_pct DOUBLE NOT NULL DEFAULT 0.0,
                total_amount DOUBLE NOT NULL DEFAULT 0.0,
                rank_by_zt INTEGER NOT NULL DEFAULT 999,
                PRIMARY KEY (trade_date, industry)
            );

            CREATE TABLE IF NOT EXISTS concept_meta (
                concept_code VARCHAR PRIMARY KEY,
                concept_name VARCHAR NOT NULL,
                member_count INTEGER NOT NULL DEFAULT 0,
                is_noise INTEGER NOT NULL DEFAULT 0,
                updated_at VARCHAR NOT NULL
            );

            CREATE TABLE IF NOT EXISTS stock_concepts (
                concept_code VARCHAR NOT NULL,
                concept_name VARCHAR NOT NULL,
                code VARCHAR NOT NULL,
                PRIMARY KEY (concept_code, code)
            );

            CREATE TABLE IF NOT EXISTS concept_daily (
                trade_date VARCHAR NOT NULL,
                concept_code VARCHAR NOT NULL,
                concept_name VARCHAR NOT NULL,
                member_count INTEGER NOT NULL DEFAULT 0,
                zt_count INTEGER NOT NULL DEFAULT 0,
                zt_20cm_count INTEGER NOT NULL DEFAULT 0,
                zt_10cm_count INTEGER NOT NULL DEFAULT 0,
                has_resonance INTEGER NOT NULL DEFAULT 0,
                lianban_count INTEGER NOT NULL DEFAULT 0,
                max_height INTEGER NOT NULL DEFAULT 0,
                zb_count INTEGER NOT NULL DEFAULT 0,
                zb_rate DOUBLE NOT NULL DEFAULT 0.0,
                avg_pct DOUBLE NOT NULL DEFAULT 0.0,
                up_ratio DOUBLE NOT NULL DEFAULT 0.0,
                total_amount DOUBLE NOT NULL DEFAULT 0.0,
                rank_by_zt INTEGER NOT NULL DEFAULT 999,
                PRIMARY KEY (trade_date, concept_code)
            );

            CREATE TABLE IF NOT EXISTS theme_waves (
                wave_id VARCHAR PRIMARY KEY,
                concept_code VARCHAR NOT NULL,
                concept_name VARCHAR NOT NULL,
                launch_date VARCHAR NOT NULL,
                end_date VARCHAR NOT NULL,
                status VARCHAR NOT NULL,
                duration_days INTEGER NOT NULL DEFAULT 1,
                sustained_3d INTEGER NOT NULL DEFAULT 0,
                launch_score DOUBLE NOT NULL DEFAULT 0.0,
                has_launch_resonance INTEGER NOT NULL DEFAULT 0,
                peak_zt_count INTEGER NOT NULL DEFAULT 0,
                peak_max_height INTEGER NOT NULL DEFAULT 0,
                divergence_dates_json VARCHAR NOT NULL DEFAULT '[]'
            );

            CREATE TABLE IF NOT EXISTS dragon_candidates (
                wave_id VARCHAR NOT NULL,
                trade_date VARCHAR NOT NULL,
                code VARCHAR NOT NULL,
                concept_code VARCHAR NOT NULL,
                concept_name VARCHAR NOT NULL,
                name VARCHAR NOT NULL DEFAULT '',
                wave_day_num INTEGER NOT NULL DEFAULT 1,
                cum_ret_since_launch DOUBLE NOT NULL DEFAULT 0.0,
                gain_rank_in_theme INTEGER NOT NULL DEFAULT 999,
                lianban_count INTEGER NOT NULL DEFAULT 0,
                is_divergence_day INTEGER NOT NULL DEFAULT 0,
                daily_initiative_score DOUBLE NOT NULL DEFAULT 0.0,
                intraday_5m_score DOUBLE,
                total_dragon_score DOUBLE NOT NULL DEFAULT 0.0,
                evidence_tags VARCHAR NOT NULL DEFAULT '',
                close_above_vwap INTEGER,
                above_vwap_ratio DOUBLE,
                intraday_div_to_zt INTEGER,
                first_mover_rank INTEGER,
                PRIMARY KEY (wave_id, trade_date, code)
            );

            CREATE TABLE IF NOT EXISTS bars_5m (
                trade_date VARCHAR NOT NULL,
                bar_time VARCHAR NOT NULL,
                code VARCHAR NOT NULL,
                open DOUBLE,
                high DOUBLE,
                low DOUBLE,
                close DOUBLE,
                volume DOUBLE,
                amount DOUBLE,
                PRIMARY KEY (trade_date, bar_time, code)
            );

            CREATE TABLE IF NOT EXISTS stock_f10_checkpoint (
                code VARCHAR PRIMARY KEY,
                tag_count INTEGER NOT NULL DEFAULT 0,
                updated_at VARCHAR NOT NULL
            );

            CREATE TABLE IF NOT EXISTS index_daily_bars (
                trade_date VARCHAR NOT NULL,
                index_code VARCHAR NOT NULL,
                close DOUBLE NOT NULL,
                pct_chg DOUBLE,
                PRIMARY KEY (trade_date, index_code)
            );

            CREATE TABLE IF NOT EXISTS recent_qfq_bars (
                trade_date VARCHAR NOT NULL,
                code VARCHAR NOT NULL,
                close DOUBLE NOT NULL,
                PRIMARY KEY (trade_date, code)
            );

            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                name VARCHAR NOT NULL,
                applied_at VARCHAR NOT NULL,
                notes VARCHAR NOT NULL DEFAULT ''
            );
            """
        )
        run_duckdb_migrations(conn)
    try:
        cache_key = (str(path.resolve()), path.stat().st_ctime_ns)
        with _LOCKS_GUARD:
            _INITIALIZED_DB_KEYS.add(cache_key)
    except OSError:
        pass


def upsert_stock_meta(df: pd.DataFrame, db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> int:
    """Upsert stock metadata rows into DuckDB."""
    init_history_db(db_path)
    if df.empty:
        return 0
    payload = df.copy()
    if "updated_at" not in payload.columns:
        payload["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cols = ["code", "bs_code", "name", "industry", "board", "limit_pct", "updated_at"]
    payload = payload[cols].drop_duplicates(subset=["code"], keep="last")
    with get_history_connection(db_path) as conn:
        conn.register("tmp_meta", payload)
        conn.execute(
            """
            INSERT OR REPLACE INTO stock_meta (code, bs_code, name, industry, board, limit_pct, updated_at)
            SELECT code, bs_code, name, industry, board, limit_pct, updated_at FROM tmp_meta
            """
        )
        conn.unregister("tmp_meta")
    return len(payload)


def upsert_daily_bars(df: pd.DataFrame, db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> int:
    """Upsert normalized daily OHLCV bars into DuckDB."""
    init_history_db(db_path)
    if df.empty:
        return 0
    cols = [
        "trade_date",
        "code",
        "open",
        "high",
        "low",
        "close",
        "preclose",
        "volume",
        "amount",
        "turnover",
        "pct_chg",
        "is_st",
        "tradestatus",
        "is_zt",
        "is_dt",
        "touched_zt",
        "lianban_count",
    ]
    payload = df.copy()
    for col in cols:
        if col not in payload.columns:
            payload[col] = 0
    payload = payload[cols].drop_duplicates(subset=["trade_date", "code"], keep="last")
    with get_history_connection(db_path) as conn:
        conn.register("tmp_bars", payload)
        conn.execute(
            f"""
            INSERT OR REPLACE INTO daily_bars ({", ".join(cols)})
            SELECT {", ".join(cols)} FROM tmp_bars
            """
        )
        conn.unregister("tmp_bars")
    return len(payload)


def update_sync_checkpoints(
    checkpoints: list[tuple[str, str, int]],
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> None:
    """Persist per-stock sync checkpoints (code, last_synced_date, row_count)."""
    if not checkpoints:
        return
    init_history_db(db_path)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cp_df = pd.DataFrame(
        [(code, last_date, int(cnt), now_str) for code, last_date, cnt in checkpoints],
        columns=["code", "last_synced_date", "row_count", "updated_at"],
    )
    with get_history_connection(db_path) as conn:
        conn.register("tmp_cp", cp_df)
        conn.execute(
            """
            INSERT OR REPLACE INTO sync_checkpoint (code, last_synced_date, row_count, updated_at)
            SELECT code, last_synced_date, row_count, updated_at FROM tmp_cp
            """
        )
        conn.unregister("tmp_cp")


def load_sync_checkpoints(db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> dict[str, str]:
    """Return {code: last_synced_date} map for resumable incremental sync."""
    if not Path(db_path).exists():
        return {}
    init_history_db(db_path)
    with get_history_connection(db_path) as conn:
        rows = conn.execute("SELECT code, last_synced_date FROM sync_checkpoint").fetchall()
    return {str(r[0]): str(r[1]) for r in rows}


def get_history_stats(db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> dict[str, Any]:
    """Return high-level coverage stats for the local DuckDB history store."""
    path = Path(db_path)
    if not path.exists():
        return {
            "exists": False,
            "stock_count": 0,
            "bar_count": 0,
            "min_date": "",
            "max_date": "",
            "rebuilt_days": 0,
        }
    init_history_db(db_path)
    with get_history_connection(db_path) as conn:
        bar_row = conn.execute(
            "SELECT COUNT(DISTINCT code), COUNT(*), MIN(trade_date), MAX(trade_date) FROM daily_bars"
        ).fetchone()
        mkt_row = conn.execute("SELECT COUNT(*) FROM hist_market_daily").fetchone()
    return {
        "exists": True,
        "stock_count": int(bar_row[0] or 0),
        "bar_count": int(bar_row[1] or 0),
        "min_date": str(bar_row[2] or ""),
        "max_date": str(bar_row[3] or ""),
        "rebuilt_days": int(mkt_row[0] or 0),
    }


def load_stock_kline(
    code: str,
    start_date: str | None = None,
    end_date: str | None = None,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> pd.DataFrame:
    """Load daily OHLCV bars for one stock ordered ascending by trade_date."""
    if not Path(db_path).exists():
        return pd.DataFrame()
    init_history_db(db_path)
    clauses = ["code = ?"]
    params: list[Any] = [str(code).zfill(6)]
    if start_date:
        clauses.append("trade_date >= ?")
        params.append(start_date)
    if end_date:
        clauses.append("trade_date <= ?")
        params.append(end_date)
    where_sql = " AND ".join(clauses)
    with get_history_connection(db_path, read_only=True) as conn:
        df = conn.execute(
            f"""
            SELECT trade_date, code, open, high, low, close, preclose, volume, amount,
                   turnover, pct_chg, is_st, tradestatus, is_zt, is_dt, touched_zt, lianban_count
            FROM daily_bars
            WHERE {where_sql}
            ORDER BY trade_date ASC
            """,
            params,
        ).df()
    return df


def load_hist_context_for_trades(
    codes: list[str],
    dates: list[str],
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> tuple[dict[str, dict[str, Any]], dict[tuple[str, str], dict[str, Any]], dict[tuple[str, str], dict[str, Any]]]:
    """Load reconstructed market summaries, stock daily bars, and sector heat ranks for trades.

    Returns:
      - market_map: {trade_date: hist_market_daily dict}
      - bar_map: {(trade_date, code): daily_bars + industry dict}
      - industry_rank_map: {(trade_date, industry): hist_industry_daily dict}
    """
    if not Path(db_path).exists() or not dates:
        return {}, {}, {}
    init_history_db(db_path)
    clean_dates = sorted({str(d) for d in dates if d})
    clean_codes = sorted({str(c).zfill(6) for c in codes if c})
    if not clean_dates:
        return {}, {}, {}

    d_ph = ", ".join(["?"] * len(clean_dates))
    with get_history_connection(db_path) as conn:
        mkt_df = conn.execute(
            f"SELECT * FROM hist_market_daily WHERE trade_date IN ({d_ph})",
            clean_dates,
        ).df()

        if clean_codes:
            c_ph = ", ".join(["?"] * len(clean_codes))
            bar_df = conn.execute(
                f"""
                SELECT b.*, COALESCE(m.industry, '') AS industry, COALESCE(m.name, '') AS meta_name
                FROM daily_bars b
                LEFT JOIN stock_meta m ON b.code = m.code
                WHERE b.trade_date IN ({d_ph}) AND b.code IN ({c_ph})
                """,
                [*clean_dates, *clean_codes],
            ).df()
        else:
            bar_df = pd.DataFrame()

        ind_df = conn.execute(
            f"SELECT * FROM hist_industry_daily WHERE trade_date IN ({d_ph})",
            clean_dates,
        ).df()

    market_map = {str(r["trade_date"]): r.to_dict() for _, r in mkt_df.iterrows()}
    bar_map = {(str(r["trade_date"]), str(r["code"])): r.to_dict() for _, r in bar_df.iterrows()}
    ind_map = {(str(r["trade_date"]), str(r["industry"])): r.to_dict() for _, r in ind_df.iterrows()}
    return market_map, bar_map, ind_map


def load_post_exit_bars(
    code: str,
    exit_date: str,
    days_after: int = 3,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> pd.DataFrame:
    """Load up to `days_after` trading days of bars strictly after `exit_date` for one stock."""
    if not Path(db_path).exists() or not exit_date:
        return pd.DataFrame()
    init_history_db(db_path)
    with get_history_connection(db_path) as conn:
        return conn.execute(
            """
            SELECT trade_date, open, high, low, close, pct_chg, is_zt, is_dt
            FROM daily_bars
            WHERE code = ? AND trade_date > ?
            ORDER BY trade_date ASC
            LIMIT ?
            """,
            [str(code).zfill(6), str(exit_date), int(days_after)],
        ).df()


def upsert_concept_members(
    concept_code: str,
    concept_name: str,
    member_codes: list[str],
    is_noise: int = 0,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> int:
    """Save one concept's metadata and member stock codes into DuckDB."""
    init_history_db(db_path)
    clean_codes = sorted({str(c).zfill(6) for c in member_codes if c})
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with get_history_connection(db_path) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO concept_meta (concept_code, concept_name, member_count, is_noise, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            [concept_code, concept_name, len(clean_codes), int(is_noise), now_str],
        )
        conn.execute("DELETE FROM stock_concepts WHERE concept_code = ?", [concept_code])
        if clean_codes:
            df = pd.DataFrame(
                [(concept_code, concept_name, c) for c in clean_codes],
                columns=["concept_code", "concept_name", "code"],
            )
            conn.register("tmp_sc", df)
            conn.execute(
                "INSERT OR REPLACE INTO stock_concepts (concept_code, concept_name, code) SELECT concept_code, concept_name, code FROM tmp_sc"
            )
            conn.unregister("tmp_sc")
    return len(clean_codes)


def upsert_bars_5m(df: pd.DataFrame, db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> int:
    """Upsert pruned 5-minute OHLCV bars into DuckDB."""
    init_history_db(db_path)
    if df.empty:
        return 0
    cols = ["trade_date", "bar_time", "code", "open", "high", "low", "close", "volume", "amount"]
    payload = df[cols].drop_duplicates(subset=["trade_date", "bar_time", "code"], keep="last")
    with get_history_connection(db_path) as conn:
        conn.register("tmp_5m", payload)
        conn.execute(
            f"INSERT OR REPLACE INTO bars_5m ({', '.join(cols)}) SELECT {', '.join(cols)} FROM tmp_5m"
        )
        conn.unregister("tmp_5m")
    return len(payload)


def load_bars_5m(
    codes: list[str],
    trade_date: str,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> pd.DataFrame:
    """Load 5-minute bars for one or more stocks on a single trading date."""
    if not Path(db_path).exists() or not codes or not trade_date:
        return pd.DataFrame()
    init_history_db(db_path)
    clean_codes = sorted({str(c).zfill(6) for c in codes if c})
    c_ph = ", ".join(["?"] * len(clean_codes))
    with get_history_connection(db_path, read_only=True) as conn:
        return conn.execute(
            f"""
            SELECT trade_date, bar_time, code, open, high, low, close, volume, amount
            FROM bars_5m
            WHERE trade_date = ? AND code IN ({c_ph})
            ORDER BY code ASC, bar_time ASC
            """,
            [str(trade_date), *clean_codes],
        ).df()


def get_dragon_stats(db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> dict[str, int]:
    """Return counts of synced concepts, theme waves, dragon candidates, and pruned 5m bars."""
    if not Path(db_path).exists():
        return {"concepts": 0, "active_concepts": 0, "waves": 0, "sustained_waves": 0, "candidates": 0, "bars_5m_pairs": 0}
    init_history_db(db_path)
    with get_history_connection(db_path, read_only=True) as conn:
        c_tot, c_act = conn.execute(
            "SELECT COUNT(*), SUM(CASE WHEN is_noise = 0 THEN 1 ELSE 0 END) FROM concept_meta"
        ).fetchone()
        w_tot, w_sus = conn.execute(
            "SELECT COUNT(*), SUM(CASE WHEN sustained_3d = 1 THEN 1 ELSE 0 END) FROM theme_waves"
        ).fetchone()
        cand_cnt = conn.execute("SELECT COUNT(*) FROM dragon_candidates").fetchone()[0]
        pairs_5m = conn.execute("SELECT COUNT(*) FROM (SELECT DISTINCT trade_date, code FROM bars_5m)").fetchone()[0]
    return {
        "concepts": int(c_tot or 0),
        "active_concepts": int(c_act or 0),
        "waves": int(w_tot or 0),
        "sustained_waves": int(w_sus or 0),
        "candidates": int(cand_cnt or 0),
        "bars_5m_pairs": int(pairs_5m or 0),
    }


def load_theme_waves(
    sustained_only: bool = False,
    limit: int = 100,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> pd.DataFrame:
    """Load detected theme waves ordered newest launch first."""
    if not Path(db_path).exists():
        return pd.DataFrame()
    init_history_db(db_path)
    where = "WHERE sustained_3d = 1" if sustained_only else ""
    with get_history_connection(db_path, read_only=True) as conn:
        return conn.execute(
            f"""
            SELECT * FROM theme_waves
            {where}
            ORDER BY end_date DESC, launch_score DESC
            LIMIT ?
            """,
            [int(limit)],
        ).df()


def load_dragon_candidates_for_waves(
    wave_ids: list[str],
    trade_date: str | None = None,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> pd.DataFrame:
    """Load flat (theme x dragon) candidate scores across 1 or more selected waves (no deduplication across themes)."""
    clean_ids = [str(w) for w in wave_ids if w]
    if not clean_ids or not Path(db_path).exists():
        return pd.DataFrame()
    init_history_db(db_path)
    ph = ", ".join(["?"] * len(clean_ids))
    with get_history_connection(db_path, read_only=True) as conn:
        if trade_date:
            return conn.execute(
                f"""
                SELECT * FROM dragon_candidates
                WHERE wave_id IN ({ph}) AND trade_date = ?
                ORDER BY total_dragon_score DESC, concept_name ASC, gain_rank_in_theme ASC
                """,
                [*clean_ids, str(trade_date)],
            ).df()
        return conn.execute(
            f"""
            SELECT * FROM dragon_candidates
            WHERE wave_id IN ({ph})
            ORDER BY trade_date DESC, total_dragon_score DESC, concept_name ASC, gain_rank_in_theme ASC
            """,
            clean_ids,
        ).df()


def load_dragon_candidates_for_wave(
    wave_id: str,
    trade_date: str | None = None,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> pd.DataFrame:
    """Load dragon candidate scores for a specific wave (optionally filtered to one date)."""
    return load_dragon_candidates_for_waves([wave_id], trade_date=trade_date, db_path=db_path)


def load_f10_tagged_codes(db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> set[str]:
    """Return stock codes already incrementally tagged via Eastmoney F10."""
    if not Path(db_path).exists():
        return set()
    init_history_db(db_path)
    with get_history_connection(db_path, read_only=True) as conn:
        rows = conn.execute("SELECT code FROM stock_f10_checkpoint").fetchall()
    return {str(r[0]).zfill(6) for r in rows}


def upsert_f10_stock_concepts(
    stock_boards_map: dict[str, list[tuple[str, str]]],
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> int:
    """Batch upsert per-stock F10 concept tags (prefix EM_) and checkpoints without touching CUSTOM_ themes."""
    init_history_db(db_path)
    if not stock_boards_map:
        return 0

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    codes = sorted(stock_boards_map.keys())
    link_rows: list[tuple[str, str, str]] = []
    cp_rows: list[tuple[str, int, str]] = []
    for code, boards in stock_boards_map.items():
        c_norm = str(code).zfill(6)
        seen_bc: set[str] = set()
        for b_code, b_name in boards:
            cc = f"EM_{b_code}"
            if cc in seen_bc:
                continue
            seen_bc.add(cc)
            link_rows.append((cc, b_name, c_norm))
        cp_rows.append((c_norm, len(seen_bc), now_str))

    with get_history_connection(db_path) as conn:
        c_ph = ", ".join(["?"] * len(codes))
        conn.execute(
            f"DELETE FROM stock_concepts WHERE concept_code LIKE 'EM_%' AND code IN ({c_ph})",
            codes,
        )
        if link_rows:
            link_df = pd.DataFrame(link_rows, columns=["concept_code", "concept_name", "code"])
            conn.register("tmp_f10_sc", link_df)
            conn.execute(
                "INSERT OR REPLACE INTO stock_concepts (concept_code, concept_name, code) SELECT concept_code, concept_name, code FROM tmp_f10_sc"
            )
            conn.unregister("tmp_f10_sc")

        cp_df = pd.DataFrame(cp_rows, columns=["code", "tag_count", "updated_at"])
        conn.register("tmp_f10_cp", cp_df)
        conn.execute(
            "INSERT OR REPLACE INTO stock_f10_checkpoint (code, tag_count, updated_at) SELECT code, tag_count, updated_at FROM tmp_f10_cp"
        )
        conn.unregister("tmp_f10_cp")

        # Refresh concept_meta member counts for all EM_ concepts
        conn.execute("DELETE FROM concept_meta WHERE concept_code LIKE 'EM_%'")
        conn.execute(
            """
            INSERT INTO concept_meta (concept_code, concept_name, member_count, is_noise, updated_at)
            SELECT concept_code, MIN(concept_name), COUNT(DISTINCT code), 0, ?
            FROM stock_concepts
            WHERE concept_code LIKE 'EM_%'
            GROUP BY concept_code
            """,
            [now_str],
        )
    return len(link_rows)


def disable_legacy_sina_concepts(db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> None:
    """Mark coarse Sina gn_* concepts as noise once finer EM_ F10 concepts are populated."""
    if not Path(db_path).exists():
        return
    init_history_db(db_path)
    with get_history_connection(db_path) as conn:
        conn.execute("UPDATE concept_meta SET is_noise = 1 WHERE concept_code LIKE 'gn_%'")


def resolve_stock_tokens(
    tokens: list[str],
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> tuple[list[str], list[str]]:
    """Resolve mixed Chinese stock names or 6-digit codes into (matched_codes, unmatched_tokens)."""
    if not Path(db_path).exists():
        return [], tokens
    init_history_db(db_path)
    with get_history_connection(db_path, read_only=True) as conn:
        meta_rows = conn.execute("SELECT code, name FROM stock_meta").fetchall()

    valid_codes = {str(r[0]).zfill(6) for r in meta_rows}
    name_to_code: dict[str, str] = {}
    for code, name in meta_rows:
        c = str(code).zfill(6)
        n = str(name or "").strip()
        if n:
            name_to_code[n] = c
            # Also match stripped ST/*ST prefix
            clean_n = n.replace("*ST", "").replace("ST", "").replace(" ", "")
            name_to_code.setdefault(clean_n, c)

    matched: list[str] = []
    unmatched: list[str] = []
    seen: set[str] = set()
    for raw in tokens:
        t = str(raw or "").strip()
        if not t:
            continue
        digits = "".join(ch for ch in t if ch.isdigit())
        code = ""
        if len(digits) == 6 and digits in valid_codes:
            code = digits
        elif t in name_to_code:
            code = name_to_code[t]
        else:
            clean_t = t.replace("*ST", "").replace("ST", "").replace(" ", "")
            if clean_t in name_to_code:
                code = name_to_code[clean_t]
        if code:
            if code not in seen:
                seen.add(code)
                matched.append(code)
        else:
            unmatched.append(t)
    return matched, unmatched


def save_custom_theme(
    theme_name: str,
    tokens: list[str],
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> tuple[str, list[str], list[str]]:
    """Save a user/Kaipanla curated theme (prefix CUSTOM_) into DuckDB, resolving stock names to codes."""
    import hashlib

    clean_name = str(theme_name or "").strip()
    if not clean_name:
        raise ValueError("题材名称不能为空")
    matched_codes, unmatched = resolve_stock_tokens(tokens, db_path=db_path)
    if not matched_codes:
        raise ValueError("未能匹配到任何有效 A 股代码或名称")
    h = hashlib.md5(clean_name.encode("utf-8")).hexdigest()[:8]
    c_code = f"CUSTOM_{h}"
    upsert_concept_members(c_code, clean_name, matched_codes, is_noise=0, db_path=db_path)
    return c_code, matched_codes, unmatched


def load_custom_themes(db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> pd.DataFrame:
    """List all user/Kaipanla curated custom themes."""
    if not Path(db_path).exists():
        return pd.DataFrame()
    init_history_db(db_path)
    with get_history_connection(db_path, read_only=True) as conn:
        return conn.execute(
            """
            SELECT cm.concept_code, cm.concept_name, cm.member_count, cm.updated_at,
                   STRING_AGG(COALESCE(sm.name, sc.code), '、') AS sample_members
            FROM concept_meta cm
            LEFT JOIN stock_concepts sc ON cm.concept_code = sc.concept_code
            LEFT JOIN stock_meta sm ON sc.code = sm.code
            WHERE cm.concept_code LIKE 'CUSTOM_%'
            GROUP BY cm.concept_code, cm.concept_name, cm.member_count, cm.updated_at
            ORDER BY cm.updated_at DESC
            """
        ).df()


def delete_custom_theme(concept_code: str, db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> None:
    """Delete a custom theme by its CUSTOM_* concept_code."""
    if not concept_code.startswith("CUSTOM_") or not Path(db_path).exists():
        return
    init_history_db(db_path)
    with get_history_connection(db_path) as conn:
        conn.execute("DELETE FROM stock_concepts WHERE concept_code = ?", [concept_code])
        conn.execute("DELETE FROM concept_meta WHERE concept_code = ?", [concept_code])


def load_stock_concept_tags_map(
    codes: list[str] | None = None,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> dict[str, list[str]]:
    """Return {code: [concept_name1, concept_name2, ...]} preserving all overlapping active tags.

    Custom Kaipanla themes (`CUSTOM_*`) are sorted first, followed by active `EM_*` concepts.
    """
    if not Path(db_path).exists():
        return {}
    init_history_db(db_path)
    with get_history_connection(db_path, read_only=True) as conn:
        if codes:
            clean = sorted({str(c).zfill(6) for c in codes if c})
            if not clean:
                return {}
            ph = ", ".join(["?"] * len(clean))
            rows = conn.execute(
                f"""
                SELECT sc.code, cm.concept_name,
                       CASE WHEN cm.concept_code LIKE 'CUSTOM_%' THEN 0 ELSE 1 END AS prio,
                       cm.member_count
                FROM stock_concepts sc
                INNER JOIN concept_meta cm ON sc.concept_code = cm.concept_code AND cm.is_noise = 0
                WHERE sc.code IN ({ph})
                ORDER BY sc.code ASC, prio ASC, cm.member_count ASC, cm.concept_name ASC
                """,
                clean,
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT sc.code, cm.concept_name,
                       CASE WHEN cm.concept_code LIKE 'CUSTOM_%' THEN 0 ELSE 1 END AS prio,
                       cm.member_count
                FROM stock_concepts sc
                INNER JOIN concept_meta cm ON sc.concept_code = cm.concept_code AND cm.is_noise = 0
                ORDER BY sc.code ASC, prio ASC, cm.member_count ASC, cm.concept_name ASC
                """
            ).fetchall()

    tag_map: dict[str, list[str]] = {}
    for code, cname, _, _ in rows:
        c = str(code).zfill(6)
        name = str(cname)
        lst = tag_map.setdefault(c, [])
        if name not in lst:
            lst.append(name)
    return tag_map


def load_recent_concept_heat(
    end_date: str,
    days: int = 10,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> pd.DataFrame:
    """Load multi-label concept_daily limit-up counts across the last N dates ending at end_date."""
    if not Path(db_path).exists():
        return pd.DataFrame()
    init_history_db(db_path)
    with get_history_connection(db_path, read_only=True) as conn:
        d_rows = conn.execute(
            "SELECT DISTINCT trade_date FROM concept_daily WHERE trade_date <= ? ORDER BY trade_date DESC LIMIT ?",
            [str(end_date), int(days)],
        ).fetchall()
        dates = [str(r[0]) for r in d_rows]
        if not dates:
            return pd.DataFrame()
        ph = ", ".join(["?"] * len(dates))
        return conn.execute(
            f"""
            SELECT trade_date, concept_code, concept_name, zt_count, lianban_count,
                   max_height, has_resonance, avg_pct, rank_by_zt
            FROM concept_daily
            WHERE trade_date IN ({ph}) AND zt_count > 0
            ORDER BY trade_date ASC, zt_count DESC, has_resonance DESC
            """,
            dates,
        ).df()


def load_f10_stats(db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> dict[str, int]:
    """Return count of F10-tagged stocks and custom themes for the Sync Center status board."""
    if not Path(db_path).exists():
        return {"f10_stocks": 0, "custom_themes": 0}
    init_history_db(db_path)
    with get_history_connection(db_path, read_only=True) as conn:
        f10_cnt = conn.execute("SELECT COUNT(*) FROM stock_f10_checkpoint").fetchone()[0]
        cust_cnt = conn.execute("SELECT COUNT(*) FROM concept_meta WHERE concept_code LIKE 'CUSTOM_%'").fetchone()[0]
    return {"f10_stocks": int(f10_cnt or 0), "custom_themes": int(cust_cnt or 0)}


def upsert_index_daily_bars(
    df: pd.DataFrame,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> int:
    """Upsert benchmark index daily close bars (e.g., sh000002, sz399107, sz399102, sh000688) into DuckDB."""
    init_history_db(db_path)
    if df.empty:
        return 0
    payload = df[["trade_date", "index_code", "close", "pct_chg"]].copy()
    payload["trade_date"] = payload["trade_date"].astype(str)
    payload["index_code"] = payload["index_code"].astype(str)
    payload["close"] = pd.to_numeric(payload["close"], errors="coerce")
    payload["pct_chg"] = pd.to_numeric(payload["pct_chg"], errors="coerce")
    payload = payload.dropna(subset=["close"]).drop_duplicates(subset=["trade_date", "index_code"], keep="last")
    if payload.empty:
        return 0
    with get_history_connection(db_path) as conn:
        conn.register("tmp_idx", payload)
        conn.execute(
            """
            INSERT OR REPLACE INTO index_daily_bars (trade_date, index_code, close, pct_chg)
            SELECT trade_date, index_code, close, pct_chg FROM tmp_idx
            """
        )
        conn.unregister("tmp_idx")
    return len(payload)


def load_index_daily_bars(
    start_date: str | None = None,
    end_date: str | None = None,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> pd.DataFrame:
    """Load cached benchmark index daily closes from DuckDB."""
    if not Path(db_path).exists():
        return pd.DataFrame()
    init_history_db(db_path)
    clauses: list[str] = []
    params: list[Any] = []
    if start_date:
        clauses.append("trade_date >= ?")
        params.append(str(start_date))
    if end_date:
        clauses.append("trade_date <= ?")
        params.append(str(end_date))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with get_history_connection(db_path, read_only=True) as conn:
        return conn.execute(
            f"""
            SELECT trade_date, index_code, close, pct_chg
            FROM index_daily_bars
            {where}
            ORDER BY index_code ASC, trade_date ASC
            """,
            params,
        ).df()


def upsert_recent_qfq_bars(
    df: pd.DataFrame,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> int:
    """Upsert recent forward-adjusted (前复权) daily closes for active anomaly candidate stocks."""
    init_history_db(db_path)
    if df.empty:
        return 0
    payload = df[["trade_date", "code", "close"]].copy()
    payload["trade_date"] = payload["trade_date"].astype(str)
    payload["code"] = payload["code"].astype(str).str.zfill(6)
    payload["close"] = pd.to_numeric(payload["close"], errors="coerce")
    payload = payload.dropna(subset=["close"]).drop_duplicates(subset=["trade_date", "code"], keep="last")
    if payload.empty:
        return 0
    with get_history_connection(db_path) as conn:
        conn.register("tmp_rqfq", payload)
        conn.execute(
            """
            INSERT OR REPLACE INTO recent_qfq_bars (trade_date, code, close)
            SELECT trade_date, code, close FROM tmp_rqfq
            """
        )
        conn.unregister("tmp_rqfq")
    return len(payload)


def load_recent_qfq_bars(
    start_date: str | None = None,
    end_date: str | None = None,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> pd.DataFrame:
    """Load cached forward-adjusted (前复权) recent daily closes."""
    if not Path(db_path).exists():
        return pd.DataFrame()
    init_history_db(db_path)
    clauses: list[str] = []
    params: list[Any] = []
    if start_date:
        clauses.append("trade_date >= ?")
        params.append(str(start_date))
    if end_date:
        clauses.append("trade_date <= ?")
        params.append(str(end_date))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with get_history_connection(db_path, read_only=True) as conn:
        return conn.execute(
            f"""
            SELECT trade_date, code, close
            FROM recent_qfq_bars
            {where}
            ORDER BY code ASC, trade_date ASC
            """,
            params,
        ).df()


def load_stock_search_catalog(
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> pd.DataFrame:
    """Load stock metadata catalog for global code/name fuzzy search."""
    if not Path(db_path).exists():
        return pd.DataFrame(columns=["code", "name", "industry", "board", "limit_pct"])
    init_history_db(db_path)
    with get_history_connection(db_path, read_only=True) as conn:
        return conn.execute(
            """
            SELECT code, name, industry, board, limit_pct
            FROM stock_meta
            ORDER BY code ASC
            """
        ).df()


def load_stock_meta_one(
    code: str,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> dict[str, Any] | None:
    """Load stock_meta record for a single 6-digit stock code."""
    if not Path(db_path).exists():
        return None
    init_history_db(db_path)
    c = str(code).strip().zfill(6)
    with get_history_connection(db_path, read_only=True) as conn:
        row = conn.execute(
            """
            SELECT code, bs_code, name, industry, board, limit_pct
            FROM stock_meta
            WHERE code = ?
            """,
            [c],
        ).fetchone()
    if not row:
        return None
    return {
        "code": str(row[0]),
        "bs_code": str(row[1]),
        "name": str(row[2] or ""),
        "industry": str(row[3] or ""),
        "board": str(row[4] or "MAIN"),
        "limit_pct": float(row[5] or 10.0),
    }


def load_stock_dragon_waves(
    code: str,
    *,
    limit: int = 8,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> pd.DataFrame:
    """Load recent theme waves in which the given stock appeared as a pruned dragon candidate."""
    cols = [
        "wave_id",
        "concept_code",
        "concept_name",
        "launch_date",
        "end_date",
        "status",
        "peak_max_height",
        "sustained_3d",
        "max_dragon_score",
        "best_gain_rank",
        "appearance_days",
    ]
    if not Path(db_path).exists():
        return pd.DataFrame(columns=cols)
    init_history_db(db_path)
    c = str(code).strip().zfill(6)
    with get_history_connection(db_path, read_only=True) as conn:
        return conn.execute(
            """
            SELECT
                w.wave_id,
                w.concept_code,
                w.concept_name,
                w.launch_date,
                w.end_date,
                w.status,
                w.peak_max_height,
                w.sustained_3d,
                MAX(d.total_dragon_score) AS max_dragon_score,
                MIN(d.gain_rank_in_theme) AS best_gain_rank,
                COUNT(*) AS appearance_days
            FROM dragon_candidates d
            JOIN theme_waves w ON d.wave_id = w.wave_id
            WHERE d.code = ?
            GROUP BY
                w.wave_id, w.concept_code, w.concept_name,
                w.launch_date, w.end_date, w.status,
                w.peak_max_height, w.sustained_3d
            ORDER BY
                CASE WHEN w.concept_code LIKE 'CUSTOM_%' THEN 0 ELSE 1 END ASC,
                w.end_date DESC,
                MAX(d.total_dragon_score) DESC
            LIMIT ?
            """,
            [c, int(limit)],
        ).df()


def load_recent_market_trade_dates(
    limit: int = 40,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> list[str]:
    """Return recent known A-share trade dates (ascending) from index_daily_bars (fast) or daily_bars."""
    if not Path(db_path).exists():
        return []
    init_history_db(db_path)
    with get_history_connection(db_path, read_only=True) as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT trade_date
            FROM index_daily_bars
            ORDER BY trade_date DESC
            LIMIT ?
            """,
            [int(limit)],
        ).fetchall()
        if not rows:
            rows = conn.execute(
                """
                SELECT DISTINCT trade_date
                FROM daily_bars
                ORDER BY trade_date DESC
                LIMIT ?
                """,
                [int(limit)],
            ).fetchall()
    return sorted(str(r[0]) for r in rows if r and r[0])


def load_stocks_preclose_on_date(
    codes: list[str],
    trade_date: str,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> dict[str, float]:
    """Batch-load `preclose` for multiple stocks on one trading date in a single DuckDB connection."""
    clean = sorted({str(c).strip().zfill(6) for c in codes if c})
    if not clean or not trade_date or not Path(db_path).exists():
        return {}
    init_history_db(db_path)
    ph = ", ".join(["?"] * len(clean))
    with get_history_connection(db_path, read_only=True) as conn:
        rows = conn.execute(
            f"""
            SELECT code, preclose
            FROM daily_bars
            WHERE trade_date = ? AND code IN ({ph}) AND preclose IS NOT NULL AND preclose > 0
            """,
            [str(trade_date), *clean],
        ).fetchall()
    return {str(r[0]).zfill(6): float(r[1]) for r in rows}


def load_stock_kline_duckdb_payload(
    code: str,
    *,
    benchmark_index: str | None = None,
    wave_limit: int = 8,
    trade_date_limit: int = 60,
    db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> dict[str, Any]:
    """Fetch all DuckDB data needed by the K-line viewer in ONE single read-only connection (~35ms).

    Consolidates 6 queries (stock_meta, daily_bars, recent trade dates, active concept tags,
    recent dragon waves, and optional benchmark index series) to avoid repeated file open/close overhead.
    """
    wave_cols = [
        "wave_id",
        "concept_code",
        "concept_name",
        "launch_date",
        "end_date",
        "status",
        "peak_max_height",
        "sustained_3d",
        "max_dragon_score",
        "best_gain_rank",
        "appearance_days",
    ]
    empty_payload: dict[str, Any] = {
        "meta": None,
        "bars": pd.DataFrame(),
        "recent_trade_dates": [],
        "concept_tags": [],
        "waves": pd.DataFrame(columns=wave_cols),
        "index_bars": pd.DataFrame(columns=["trade_date", "index_code", "close", "pct_chg"]),
    }
    if not Path(db_path).exists():
        return empty_payload

    init_history_db(db_path)
    c = str(code).strip().zfill(6)
    with get_history_connection(db_path, read_only=True) as conn:
        meta_row = conn.execute(
            """
            SELECT code, bs_code, name, industry, board, limit_pct
            FROM stock_meta
            WHERE code = ?
            """,
            [c],
        ).fetchone()
        meta = (
            {
                "code": str(meta_row[0]),
                "bs_code": str(meta_row[1]),
                "name": str(meta_row[2] or ""),
                "industry": str(meta_row[3] or ""),
                "board": str(meta_row[4] or "MAIN"),
                "limit_pct": float(meta_row[5] or 10.0),
            }
            if meta_row
            else None
        )

        bars = conn.execute(
            """
            SELECT trade_date, code, open, high, low, close, preclose, volume, amount,
                   turnover, pct_chg, is_st, tradestatus, is_zt, is_dt, touched_zt, lianban_count
            FROM daily_bars
            WHERE code = ?
            ORDER BY trade_date ASC
            """,
            [c],
        ).df()

        td_rows = conn.execute(
            """
            SELECT DISTINCT trade_date
            FROM index_daily_bars
            ORDER BY trade_date DESC
            LIMIT ?
            """,
            [int(trade_date_limit)],
        ).fetchall()
        if not td_rows:
            td_rows = conn.execute(
                """
                SELECT DISTINCT trade_date
                FROM daily_bars
                ORDER BY trade_date DESC
                LIMIT ?
                """,
                [int(trade_date_limit)],
            ).fetchall()
        recent_dates = sorted(str(r[0]) for r in td_rows if r and r[0])

        tag_rows = conn.execute(
            """
            SELECT cm.concept_name,
                   CASE WHEN cm.concept_code LIKE 'CUSTOM_%' THEN 0 ELSE 1 END AS prio,
                   cm.member_count
            FROM stock_concepts sc
            INNER JOIN concept_meta cm ON sc.concept_code = cm.concept_code AND cm.is_noise = 0
            WHERE sc.code = ?
            ORDER BY prio ASC, cm.member_count ASC, cm.concept_name ASC
            """,
            [c],
        ).fetchall()
        concept_tags: list[str] = []
        seen_tags: set[str] = set()
        for r in tag_rows:
            nm = str(r[0])
            if nm and nm not in seen_tags:
                seen_tags.add(nm)
                concept_tags.append(nm)

        waves = conn.execute(
            """
            SELECT
                w.wave_id,
                w.concept_code,
                w.concept_name,
                w.launch_date,
                w.end_date,
                w.status,
                w.peak_max_height,
                w.sustained_3d,
                MAX(d.total_dragon_score) AS max_dragon_score,
                MIN(d.gain_rank_in_theme) AS best_gain_rank,
                COUNT(*) AS appearance_days
            FROM dragon_candidates d
            JOIN theme_waves w ON d.wave_id = w.wave_id
            WHERE d.code = ?
            GROUP BY
                w.wave_id, w.concept_code, w.concept_name,
                w.launch_date, w.end_date, w.status,
                w.peak_max_height, w.sustained_3d
            ORDER BY
                CASE WHEN w.concept_code LIKE 'CUSTOM_%' THEN 0 ELSE 1 END ASC,
                w.end_date DESC,
                MAX(d.total_dragon_score) DESC
            LIMIT ?
            """,
            [c, int(wave_limit)],
        ).df()

        if benchmark_index:
            index_bars = conn.execute(
                """
                SELECT trade_date, index_code, close, pct_chg
                FROM index_daily_bars
                WHERE index_code = ?
                ORDER BY trade_date ASC
                """,
                [str(benchmark_index)],
            ).df()
        else:
            index_bars = empty_payload["index_bars"]

    return {
        "meta": meta,
        "bars": bars,
        "recent_trade_dates": recent_dates,
        "concept_tags": concept_tags,
        "waves": waves,
        "index_bars": index_bars,
    }
