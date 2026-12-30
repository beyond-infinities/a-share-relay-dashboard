"""Create and migrate historical tables. Retain the original connection entry points."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import threading

from src.migrations import run_duckdb_migrations
from src.storage.duckdb_connection import (
    BUSY_MESSAGE, DEFAULT_HISTORY_DB_PATH, HistoryBusyError, _get_db_lock,
    get_history_connection, history_read_request, is_history_busy,
)

_CACHE_GUARD = threading.Lock()
_INITIALIZED_DB_KEYS: dict[str, tuple[int, ...]] = {}


def reset_history_db_init_cache(db_path: Path | str | None = None) -> None:
    """Drop one file's validated state, or all states when no path is given."""
    with _CACHE_GUARD:
        if db_path is None:
            _INITIALIZED_DB_KEYS.clear()
        else:
            _INITIALIZED_DB_KEYS.pop(str(Path(db_path).resolve()), None)


def _stamp(path: Path) -> tuple[int, ...] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    # A concurrent writer may have committed only to the WAL. The main file's
    # attributes then cannot tell us whether the checked schema is still valid.
    try:
        path.with_name(path.name + ".wal").stat()
    except FileNotFoundError:
        return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size
    except OSError:
        return None
    return None


def init_history_db(db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> None:
    """Check the current file, including restores that keep its creation time."""
    path = Path(db_path).resolve()
    with _get_db_lock(path):
        current = _stamp(path)
        with _CACHE_GUARD:
            if current is not None and _INITIALIZED_DB_KEYS.get(str(path)) == current:
                return
        with _initialized_writer(path):
            pass


@contextmanager
def _initialized_writer(db_path: Path | str):
    """Only for internal data writes that never change the schema or migration log."""
    path = Path(db_path).resolve()
    with _get_db_lock(path):
        with _CACHE_GUARD:
            previous = _INITIALIZED_DB_KEYS.pop(str(path), None)
        with get_history_connection(path) as conn:
            opened = _stamp(path)
            if opened is None or opened != previous:
                _ensure_schema(conn)
            yield conn
        # A failed check, transaction or close must leave the next caller uncached.
        closed = _stamp(path)
        if opened and closed and opened[:2] == closed[:2]:
            with _CACHE_GUARD:
                _INITIALIZED_DB_KEYS[str(path)] = closed


def _ensure_schema(conn) -> None:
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
    from src.storage.availability import check_tables

    check_tables(conn)
