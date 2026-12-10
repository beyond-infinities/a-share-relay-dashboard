"""Thread-safe DuckDB connection locking and versioned table initialization for `data/history.duckdb`."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import threading
from typing import Iterator

import duckdb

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
