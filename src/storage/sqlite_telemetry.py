"""SQLite persistence helpers for pure-local UI usage frequency telemetry."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from src.storage import sqlite_core
from src.storage.sqlite_core import DEFAULT_DB_PATH


def record_usage_event(
    page_name: str,
    action_name: str = "page_view",
    detail: str = "",
    db_path: Path | str = DEFAULT_DB_PATH,
) -> None:
    """Record a lightweight local-only UI usage event for frequency-driven optimization."""
    try:
        sqlite_core.init_db(db_path)
        now = datetime.now()
        with sqlite_core.get_connection(db_path) as conn:
            conn.execute(
                """
                INSERT INTO ui_usage_events (event_time, event_date, page_name, action_name, detail)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    now.strftime("%Y-%m-%d %H:%M:%S"),
                    now.strftime("%Y-%m-%d"),
                    str(page_name),
                    str(action_name),
                    str(detail)[:200],
                ),
            )
    except Exception:
        # Telemetry must never disrupt UI workflows
        pass


def load_usage_summary(
    days: int = 30,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """Summarize local UI page views and key feature clicks over the last N calendar days."""
    sqlite_core.init_db(db_path)
    cutoff = (datetime.now() - timedelta(days=max(1, int(days)))).strftime("%Y-%m-%d")
    with sqlite_core.get_connection(db_path) as conn:
        tot_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt, COUNT(DISTINCT event_date) AS active_days
            FROM ui_usage_events
            WHERE event_date >= ?
            """,
            (cutoff,),
        ).fetchone()
        by_page = pd.read_sql_query(
            """
            SELECT page_name AS 页面,
                   SUM(CASE WHEN action_name = 'page_view' THEN 1 ELSE 0 END) AS 切页次数,
                   SUM(CASE WHEN action_name != 'page_view' THEN 1 ELSE 0 END) AS 功能操作次数,
                   COUNT(DISTINCT event_date) AS 活跃天数,
                   MAX(event_time) AS 最近使用
            FROM ui_usage_events
            WHERE event_date >= ?
            GROUP BY page_name
            ORDER BY (切页次数 + 功能操作次数) DESC, 最近使用 DESC
            """,
            conn,
            params=(cutoff,),
        )
        by_action = pd.read_sql_query(
            """
            SELECT page_name AS 页面,
                   action_name AS 动作,
                   COUNT(*) AS 次数,
                   MAX(event_time) AS 最近触发
            FROM ui_usage_events
            WHERE event_date >= ? AND action_name != 'page_view'
            GROUP BY page_name, action_name
            ORDER BY 次数 DESC, 最近触发 DESC
            LIMIT 25
            """,
            conn,
            params=(cutoff,),
        )
        daily_trend = pd.read_sql_query(
            """
            SELECT event_date AS 日期, COUNT(*) AS 交互次数
            FROM ui_usage_events
            WHERE event_date >= ?
            GROUP BY event_date
            ORDER BY event_date ASC
            """,
            conn,
            params=(cutoff,),
        )
    return {
        "total_events": int(tot_row["cnt"] or 0),
        "active_days": int(tot_row["active_days"] or 0),
        "by_page": by_page,
        "by_action": by_action,
        "daily_trend": daily_trend,
    }


def clear_usage_events(db_path: Path | str = DEFAULT_DB_PATH) -> None:
    """Clear all local UI usage telemetry events."""
    sqlite_core.init_db(db_path)
    with sqlite_core.get_connection(db_path) as conn:
        conn.execute("DELETE FROM ui_usage_events")
