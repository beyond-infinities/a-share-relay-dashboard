"""SQLite persistence helpers for daily EOD snapshots, limit-board pools, notes, and industry heat."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

import pandas as pd

from src.limit_reasons import review_records
from src.storage import sqlite_core
from src.storage.sqlite_core import DEFAULT_DB_PATH


_ATTRIBUTION_COLUMNS = (
    "trade_date",
    "code",
    "topic",
    "raw_reason",
    "source_name",
    "source_ref",
    "source_time",
    "limit_up_time",
    "evidence_time",
    "source_status",
    "ai_judgment",
    "user_correction",
    "correction_history_json",
    "corrected_at",
    "updated_at",
)


def _split_attribution_topics(value: Any) -> list[str]:
    """Split a source reason into labels while preserving its original raw text."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return []
    text = str(value).strip()
    if not text:
        return []
    return [item for item in (part.strip() for part in re.split(r"[、,，;；|/]+", text)) if item]


def _source_attribution_records(trade_date: str, zt_df: pd.DataFrame) -> list[dict[str, Any]]:
    """Create source-only records from the raw limit-up pool without inventing AI labels."""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    records: list[dict[str, Any]] = []
    for row in zt_df.to_dict(orient="records"):
        code = str(row.get("code", "")).strip().zfill(6)
        if not code or code == "000000":
            continue
        raw_reason = str(row.get("daily_attribution", "") or "").strip()
        topics = _split_attribution_topics(raw_reason) or [""]
        for topic in topics:
            records.append(
                {
                    "trade_date": trade_date,
                    "code": code,
                    "topic": topic,
                    "raw_reason": raw_reason,
                    "source_name": "涨停池接口",
                    "source_ref": "",
                    "source_time": "",
                    "limit_up_time": str(row.get("first_seal_time", "") or ""),
                    "evidence_time": now,
                    "source_status": "available" if raw_reason else "missing",
                    "ai_judgment": "",
                }
            )
    return records


def _upsert_daily_attribution_rows(
    conn: sqlite3.Connection,
    records: list[dict[str, Any]],
) -> None:
    """Upsert source and AI fields while retaining any existing user correction history."""
    if not records:
        return
    sql = """
        INSERT INTO zt_daily_attributions
            (trade_date, code, topic, raw_reason, source_name, source_ref,
             source_time, limit_up_time, evidence_time, source_status, ai_judgment, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(trade_date, code, topic) DO UPDATE SET
            raw_reason = excluded.raw_reason,
            source_name = excluded.source_name,
            source_ref = excluded.source_ref,
            source_time = excluded.source_time,
            limit_up_time = excluded.limit_up_time,
            evidence_time = excluded.evidence_time,
            source_status = excluded.source_status,
            ai_judgment = CASE
                WHEN excluded.ai_judgment <> '' THEN excluded.ai_judgment
                ELSE zt_daily_attributions.ai_judgment
            END,
            updated_at = excluded.updated_at
        WHERE excluded.source_status <> 'post_close'
           OR zt_daily_attributions.source_status IN ('post_close', 'missing')
    """
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rows = []
    for record in records:
        rows.append(
            (
                str(record.get("trade_date", "")),
                str(record.get("code", "")).strip().zfill(6),
                str(record.get("topic", "") or "").strip(),
                str(record.get("raw_reason", "") or ""),
                str(record.get("source_name", "") or ""),
                str(record.get("source_ref", "") or ""),
                str(record.get("source_time", "") or ""),
                str(record.get("limit_up_time", "") or ""),
                str(record.get("evidence_time", "") or now),
                effective_source_status(record),
                str(record.get("ai_judgment", "") or ""),
                now,
            )
        )
    conn.executemany(sql, rows)


def effective_source_status(record: dict[str, Any]) -> str:
    status = str(record.get("source_status", "pending") or "pending")
    source_time = str(record.get("source_time", "") or "").strip()
    limit_up_time = str(record.get("limit_up_time", "") or "").strip()
    dated = re.match(r"^(\d{4})-?(\d{2})-?(\d{2})(?:[T\s]|$)", source_time)
    trade_date = str(record.get("trade_date") or "")
    if dated and trade_date:
        source_day = "".join(dated.groups())
        if source_day != trade_date:
            return "late" if source_day > trade_date else status
    source_key = _clock_seconds(source_time)
    limit_key = _clock_seconds(limit_up_time)
    if source_key is not None and limit_key is not None and source_key > limit_key:
        return "late"
    return status


def _clock_seconds(value: str) -> int | None:
    match = re.search(r"(?:^|[T\s])(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\s|$)", value)
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    second = int(match.group(3) or 0)
    if hour > 23 or minute > 59 or second > 59:
        return None
    return hour * 3600 + minute * 60 + second


def save_daily_attributions(
    records: list[dict[str, Any]],
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    """Persist source/AI attribution records without overwriting scoped corrections."""
    sqlite_core.init_db(db_path)
    with sqlite_core.get_connection(db_path) as conn:
        _upsert_daily_attribution_rows(conn, records)


def load_daily_attributions(
    trade_date: str,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> pd.DataFrame:
    """Load all attribution evidence for a date, including blank pending records."""
    sqlite_core.init_db(db_path)
    with sqlite_core.get_connection(db_path) as conn:
        return pd.read_sql_query(
            "SELECT * FROM zt_daily_attributions WHERE trade_date = ? ORDER BY code, rowid",
            conn,
            params=(trade_date,),
        )


def record_daily_attribution_correction(
    trade_date: str,
    code: str,
    topic: str,
    correction: str,
    *,
    actor: str = "user",
    db_path: Path | str = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """Record one scoped correction and append an auditable history entry."""
    clean_date = str(trade_date).strip()
    clean_code = str(code).strip().zfill(6)
    clean_topic = str(topic or "").strip()
    clean_correction = str(correction or "").strip()
    if not clean_date or not clean_code or clean_code == "000000" or not clean_topic:
        raise ValueError("trade_date, code and topic are required")
    sqlite_core.init_db(db_path)
    with sqlite_core.get_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        return _append_correction(conn, clean_date, clean_code, clean_topic, clean_correction, actor)


def _append_correction(conn, clean_date, clean_code, clean_topic, clean_correction, actor="user"):
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    row = conn.execute(
        "SELECT * FROM zt_daily_attributions WHERE trade_date = ? AND code = ? AND topic = ?",
        (clean_date, clean_code, clean_topic),
    ).fetchone()
    previous = str(row["user_correction"] or "") if row else ""
    history = json.loads(row["correction_history_json"]) if row else []
    if not isinstance(history, list) or not all(isinstance(item, dict) for item in history):
        raise ValueError("invalid correction history")
    history.append(
        {
            "at": now,
            "actor": str(actor or "user"),
            "previous": previous,
            "correction": clean_correction,
        }
    )
    if row is None:
        conn.execute(
            """
            INSERT INTO zt_daily_attributions
                (trade_date, code, topic, source_status, user_correction,
                 correction_history_json, corrected_at, updated_at)
            VALUES (?, ?, ?, 'missing', ?, ?, ?, ?)
            """,
            (clean_date, clean_code, clean_topic, clean_correction, json.dumps(history, ensure_ascii=False), now, now),
        )
    else:
        conn.execute(
            """
            UPDATE zt_daily_attributions
            SET user_correction = ?, correction_history_json = ?, corrected_at = ?, updated_at = ?
            WHERE trade_date = ? AND code = ? AND topic = ?
            """,
            (clean_correction, json.dumps(history, ensure_ascii=False), now, now, clean_date, clean_code, clean_topic),
        )
    result = conn.execute(
        "SELECT * FROM zt_daily_attributions WHERE trade_date = ? AND code = ? AND topic = ?",
        (clean_date, clean_code, clean_topic),
    ).fetchone()
    return dict(result) if result else {}


def _replace_pool_rows(
    conn: sqlite3.Connection,
    table: str,
    trade_date: str,
    df: pd.DataFrame,
    columns: list[str],
) -> None:
    """Replace all rows for a single trade_date in a pool table."""
    conn.execute(f"DELETE FROM {table} WHERE trade_date = ?", (trade_date,))
    if df.empty:
        return
    records = df.copy()
    records["trade_date"] = trade_date
    ordered_cols = ["trade_date", *columns]
    for col in ordered_cols:
        if col not in records.columns:
            records[col] = None
    placeholders = ", ".join(["?"] * len(ordered_cols))
    col_sql = ", ".join(ordered_cols)
    rows = records[ordered_cols].where(pd.notna(records[ordered_cols]), None).values.tolist()
    conn.executemany(
        f"INSERT OR REPLACE INTO {table} ({col_sql}) VALUES ({placeholders})",
        rows,
    )


def save_day_snapshot(
    trade_date: str,
    summary: dict[str, Any],
    zt_df: pd.DataFrame,
    prev_zt_df: pd.DataFrame,
    zb_df: pd.DataFrame,
    dt_df: pd.DataFrame,
    promotions_df: pd.DataFrame,
    db_path: Path | str = DEFAULT_DB_PATH,
    *,
    missing_only: bool = False,
) -> bool:
    """Persist one trading day's pools, tier promotions, and summary while preserving user notes."""
    sqlite_core.init_db(db_path)
    with sqlite_core.get_connection(db_path) as conn:
        if missing_only:
            # Check under the same write lock as the replacement. Include orphan
            # rows so an interrupted snapshot cannot silently lose its evidence.
            conn.execute("BEGIN IMMEDIATE")
            for table in ("daily_summary", "zt_pool", "prev_zt_pool", "zb_pool",
                          "dt_pool", "tier_promotions", "zt_daily_attributions"):
                if conn.execute(f"SELECT 1 FROM {table} WHERE trade_date=? LIMIT 1", (trade_date,)).fetchone():
                    return False
        zt_to_save = zt_df.copy()
        if "daily_attribution" not in zt_to_save.columns:
            zt_to_save["daily_attribution"] = ""
        else:
            zt_to_save["daily_attribution"] = zt_to_save["daily_attribution"].fillna("").astype(str)

        _replace_pool_rows(
            conn,
            "zt_pool",
            trade_date,
            zt_to_save,
            [
                "code",
                "name",
                "pct_chg",
                "close_price",
                "amount",
                "float_mv",
                "total_mv",
                "turnover_rate",
                "seal_amount",
                "first_seal_time",
                "last_seal_time",
                "bomb_count",
                "limit_stat",
                "lianban_count",
                "industry",
                "daily_attribution",
            ],
        )
        _upsert_daily_attribution_rows(conn, _source_attribution_records(trade_date, zt_to_save))
        if "post_close_reason" in zt_to_save:
            _upsert_daily_attribution_rows(conn, review_records(trade_date, zt_to_save))
        _replace_pool_rows(
            conn,
            "prev_zt_pool",
            trade_date,
            prev_zt_df,
            [
                "code",
                "name",
                "pct_chg",
                "close_price",
                "limit_up_price",
                "amount",
                "float_mv",
                "total_mv",
                "turnover_rate",
                "speed",
                "amplitude",
                "yesterday_seal_time",
                "yesterday_lianban",
                "limit_stat",
                "industry",
                "today_promoted",
                "today_lianban",
            ],
        )
        _replace_pool_rows(
            conn,
            "zb_pool",
            trade_date,
            zb_df,
            [
                "code",
                "name",
                "pct_chg",
                "close_price",
                "limit_up_price",
                "amount",
                "float_mv",
                "total_mv",
                "turnover_rate",
                "speed",
                "first_seal_time",
                "bomb_count",
                "limit_stat",
                "amplitude",
                "industry",
            ],
        )
        _replace_pool_rows(
            conn,
            "dt_pool",
            trade_date,
            dt_df,
            [
                "code",
                "name",
                "pct_chg",
                "close_price",
                "amount",
                "float_mv",
                "total_mv",
                "pe_dynamic",
                "turnover_rate",
                "seal_amount",
                "last_seal_time",
                "board_amount",
                "continuous_dt",
                "open_count",
                "industry",
            ],
        )
        _replace_pool_rows(
            conn,
            "tier_promotions",
            trade_date,
            promotions_df,
            [
                "from_tier",
                "tier_label",
                "from_count",
                "promoted_count",
                "promotion_rate",
                "avg_pct",
                "win_rate",
                "promoted_stocks_json",
            ],
        )

        # Pool replacements have now acquired the write lock. Reading before
        # the first DELETE could restore an old note over a concurrent save.
        existing_note_row = conn.execute(
            "SELECT notes FROM daily_summary WHERE trade_date = ?", (trade_date,)
        ).fetchone()
        payload = dict(summary)
        payload["trade_date"] = trade_date
        payload["notes"] = existing_note_row["notes"] if existing_note_row else ""
        payload["synced_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cols = list(payload.keys())
        placeholders = ", ".join(["?"] * len(cols))
        conn.execute(
            f"INSERT OR REPLACE INTO daily_summary ({', '.join(cols)}) VALUES ({placeholders})",
            [payload[c] for c in cols],
        )
    return True


class NoteConflict(Exception):
    """The displayed note is no longer current."""


def note_revision(day: str, note: str) -> str:
    return sha256((day + "\n" + note).encode()).hexdigest()


def save_versioned_note(day: str, note: str, revision: str, db_path: Path | str = DEFAULT_DB_PATH) -> str:
    """Compare and replace an existing day only. Never recreate a moved store."""
    new_revision = note_revision(day, note)
    uri = Path(db_path).resolve().as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=15)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT notes FROM daily_summary WHERE trade_date=?", (day,)).fetchone()
        if row is None:
            raise KeyError(day)
        if note_revision(day, row[0] or "") != revision:
            raise NoteConflict
        changed = conn.execute("UPDATE daily_summary SET notes=? WHERE trade_date=?", (note, day))
        if changed.rowcount != 1:
            raise NoteConflict
    return new_revision


def update_daily_note(trade_date: str, notes: str, db_path: Path | str = DEFAULT_DB_PATH) -> None:
    """Update the user's post-close review note for a synced trading day."""
    with sqlite_core.get_connection(db_path) as conn:
        conn.execute(
            "UPDATE daily_summary SET notes = ? WHERE trade_date = ?",
            (notes, trade_date),
        )


def list_synced_dates(db_path: Path | str = DEFAULT_DB_PATH) -> list[str]:
    """Return synced trade dates ordered from newest to oldest."""
    sqlite_core.init_db(db_path)
    with sqlite_core.get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT trade_date FROM daily_summary ORDER BY trade_date DESC"
        ).fetchall()
    return [r["trade_date"] for r in rows]


def load_daily_summaries(
    limit: int = 60, db_path: Path | str = DEFAULT_DB_PATH
) -> pd.DataFrame:
    """Load recent daily summary rows ordered ascending by trade_date."""
    sqlite_core.init_db(db_path)
    with sqlite_core.get_connection(db_path) as conn:
        df = pd.read_sql_query(
            """
            SELECT * FROM (
                SELECT * FROM daily_summary ORDER BY trade_date DESC LIMIT ?
            ) sub ORDER BY trade_date ASC
            """,
            conn,
            params=(limit,),
        )
    return df


def load_day_data(
    trade_date: str, db_path: Path | str = DEFAULT_DB_PATH
) -> dict[str, Any]:
    """Load summary and all four stock pools + promotion stats for a given trade date."""
    sqlite_core.init_db(db_path)
    with sqlite_core.get_connection(db_path) as conn:
        summary_row = conn.execute(
            "SELECT * FROM daily_summary WHERE trade_date = ?", (trade_date,)
        ).fetchone()
        summary = dict(summary_row) if summary_row else {}
        zt_df = pd.read_sql_query(
            "SELECT * FROM zt_pool WHERE trade_date = ? ORDER BY lianban_count DESC, first_seal_time ASC",
            conn,
            params=(trade_date,),
        )
        prev_zt_df = pd.read_sql_query(
            "SELECT * FROM prev_zt_pool WHERE trade_date = ? ORDER BY yesterday_lianban DESC, pct_chg DESC",
            conn,
            params=(trade_date,),
        )
        zb_df = pd.read_sql_query(
            "SELECT * FROM zb_pool WHERE trade_date = ? ORDER BY pct_chg DESC",
            conn,
            params=(trade_date,),
        )
        dt_df = pd.read_sql_query(
            "SELECT * FROM dt_pool WHERE trade_date = ? ORDER BY continuous_dt DESC, seal_amount DESC",
            conn,
            params=(trade_date,),
        )
        promo_df = pd.read_sql_query(
            "SELECT * FROM tier_promotions WHERE trade_date = ? ORDER BY from_tier ASC",
            conn,
            params=(trade_date,),
        )
    if not promo_df.empty and "promoted_stocks_json" in promo_df.columns:
        promo_df["promoted_stocks"] = promo_df["promoted_stocks_json"].apply(
            lambda x: json.loads(x) if isinstance(x, str) and x else []
        )
    return {
        "summary": summary,
        "zt_pool": zt_df,
        "prev_zt_pool": prev_zt_df,
        "zb_pool": zb_df,
        "dt_pool": dt_df,
        "tier_promotions": promo_df,
    }


def load_recent_zt_industries(
    end_date: str, days: int = 10, db_path: Path | str = DEFAULT_DB_PATH
) -> pd.DataFrame:
    """Load industry limit-up counts across the last N synced days ending at end_date."""
    sqlite_core.init_db(db_path)
    with sqlite_core.get_connection(db_path) as conn:
        dates_rows = conn.execute(
            "SELECT trade_date FROM daily_summary WHERE trade_date <= ? ORDER BY trade_date DESC LIMIT ?",
            (end_date, days),
        ).fetchall()
        dates = [r["trade_date"] for r in dates_rows]
        if not dates:
            return pd.DataFrame()
        placeholders = ", ".join(["?"] * len(dates))
        df = pd.read_sql_query(
            f"""
            SELECT trade_date, COALESCE(NULLIF(industry, ''), '未分类') AS industry,
                   COUNT(*) AS zt_count,
                   SUM(CASE WHEN lianban_count >= 2 THEN 1 ELSE 0 END) AS lianban_count,
                   MAX(lianban_count) AS max_height
            FROM zt_pool
            WHERE trade_date IN ({placeholders})
            GROUP BY trade_date, industry
            ORDER BY trade_date ASC, zt_count DESC
            """,
            conn,
            params=dates,
        )
    return df
