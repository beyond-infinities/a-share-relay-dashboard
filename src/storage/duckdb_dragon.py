"""DuckDB persistence helpers for theme waves, pruned dragon candidates, and divergence-day 5m bars."""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from src.storage import duckdb_core
from src.storage.duckdb_core import DEFAULT_HISTORY_DB_PATH


def upsert_bars_5m(df: pd.DataFrame, db_path: Path | str = DEFAULT_HISTORY_DB_PATH) -> int:
    """Upsert pruned 5-minute OHLCV bars into DuckDB."""
    duckdb_core.init_history_db(db_path)
    if df.empty:
        return 0
    cols = ["trade_date", "bar_time", "code", "open", "high", "low", "close", "volume", "amount"]
    payload = df[cols].drop_duplicates(subset=["trade_date", "bar_time", "code"], keep="last")
    with duckdb_core.get_history_connection(db_path) as conn:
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
    clean_codes = sorted({str(c).zfill(6) for c in codes if c})
    if not clean_codes:
        return pd.DataFrame()
    duckdb_core.init_history_db(db_path)
    c_ph = ", ".join(["?"] * len(clean_codes))
    with duckdb_core.get_history_connection(db_path, read_only=True) as conn:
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
    duckdb_core.init_history_db(db_path)
    with duckdb_core.get_history_connection(db_path, read_only=True) as conn:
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
    duckdb_core.init_history_db(db_path)
    where = "WHERE sustained_3d = 1" if sustained_only else ""
    with duckdb_core.get_history_connection(db_path, read_only=True) as conn:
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
    duckdb_core.init_history_db(db_path)
    ph = ", ".join(["?"] * len(clean_ids))
    with duckdb_core.get_history_connection(db_path, read_only=True) as conn:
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
