"""Backward-compatible facade re-exporting all SQLite persistence functions from `src.storage.sqlite_*`."""

from __future__ import annotations

from src.storage.sqlite_core import DEFAULT_DB_PATH, get_connection, init_db
from src.storage.sqlite_market import (
    _replace_pool_rows,
    list_synced_dates,
    load_daily_summaries,
    load_day_data,
    load_recent_zt_industries,
    save_day_snapshot,
    update_daily_note,
)
from src.storage.sqlite_strategy import (
    load_strategy_runs,
    load_strategy_signals,
    save_strategy_run,
    save_strategy_signals,
)
from src.storage.sqlite_telemetry import (
    clear_usage_events,
    load_usage_summary,
    record_usage_event,
)
from src.storage.sqlite_trades import (
    clear_all_trades,
    delete_trade_execution,
    insert_trade_executions,
    load_market_context_for_dates,
    load_round_trips,
    load_trade_executions,
    replace_round_trips,
    update_round_trip_tags,
)

__all__ = [
    "DEFAULT_DB_PATH",
    "get_connection",
    "init_db",
    "_replace_pool_rows",
    "save_day_snapshot",
    "update_daily_note",
    "list_synced_dates",
    "load_daily_summaries",
    "load_day_data",
    "load_recent_zt_industries",
    "insert_trade_executions",
    "load_trade_executions",
    "delete_trade_execution",
    "clear_all_trades",
    "load_market_context_for_dates",
    "replace_round_trips",
    "load_round_trips",
    "update_round_trip_tags",
    "save_strategy_run",
    "load_strategy_runs",
    "save_strategy_signals",
    "load_strategy_signals",
    "record_usage_event",
    "load_usage_summary",
    "clear_usage_events",
]
