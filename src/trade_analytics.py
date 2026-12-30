"""Compatibility entry points for trade statistics and ledger refresh."""

from __future__ import annotations

from pathlib import Path

from src.storage.duckdb_connection import DEFAULT_HISTORY_DB_PATH
from src.storage.sqlite_core import DEFAULT_DB_PATH
from src.trade_matching import (
    compute_attribution_breakdown,
    diagnose_entry_bs,
    diagnose_exit_bs,
    match_round_trips,
    summarize_round_trips,
)


def refresh_trade_round_trips(
    db_path: Path | str = DEFAULT_DB_PATH,
    history_db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> int:
    """Recompute FIFO round trips and attach market emotion, sector heat, and BS diagnosis."""
    from src.trade_ledger import refresh_ledger

    return refresh_ledger(db_path, history_db_path)
