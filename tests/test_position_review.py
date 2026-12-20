"""Private day review is opt-in and cannot infer holdings from transactions."""
from dataclasses import replace
from pathlib import Path
import sqlite3

import pytest

from src.config import load_local_config
from src.experience_workspace import Workspace, WorkspaceError
from src.storage.sqlite_core import init_db


@pytest.fixture()
def desk(tmp_path):
    cfg = replace(load_local_config(), market_db_path=tmp_path / "market.db",
                  history_db_path=tmp_path / "history.duckdb", data_dir=tmp_path, log_dir=tmp_path / "logs")
    return Workspace(cfg.market_db_path, cfg.history_db_path, cfg)


def _read(api, summary=False):
    return api.request("trade-position", dict(date="20240105", summary=summary))["data"]


def _fill(path: Path, entries):
    init_db(path)
    with sqlite3.connect(path) as conn:
        for index, (day, time, side, quantity) in enumerate(entries):
            conn.execute("""
                INSERT INTO trade_executions(exec_hash,trade_date,trade_time,code,side,quantity,
                  price,amount,order_id,imported_at) VALUES (?,?,?,'600001',?,?,10,1000,'private-ref','2024-01-08')
            """, (str(index), day, time, side, quantity))
    conn.close()


def test_day_is_private_and_default_summary_excludes_details(desk):
    assert "trade-position" in Workspace.posts - Workspace.writes
    assert _read(desk)["status"] == "unavailable" and not desk.market.exists()
    _fill(desk.market, [("20240105", "10:00:00", "BUY", 100), ("20240105", "09:31:00", "SELL", 10),
                         ("20240108", "10:00:00", "SELL", 30)])
    before = desk.market.read_bytes()
    summary = _read(desk, True)
    assert "600001" not in str(summary) and summary["events"] == []
    full = _read(desk)
    assert full["sequence"] == "卖出记录在前，实际成交先后待核" and full["count"] == 2
    assert [event["quantity"] for event in full["events"]] == [10, 100]
    assert "private-ref" not in str(full) and full["account"] is full["actual"] is full["deviation"] is None
    assert desk.market.read_bytes() == before


def test_same_second_unknown_time_and_invalid_rows(desk):
    _fill(desk.market, [("20240105", "10:00:00", side, 100) for side in ("BUY", "SELL")])
    row = _read(desk)
    assert "先后待核" in row["sequence"] and all(e["same_stamp"] for e in row["events"])
    with sqlite3.connect(desk.market) as conn:
        conn.execute("UPDATE trade_executions SET quantity=-1 WHERE side='SELL'")
        conn.execute("UPDATE trade_executions SET trade_time='00:00:00' WHERE side='BUY'")
    conn.close()
    partial = _read(desk)
    assert partial["skipped"] == 1 and partial["events"][0]["time"] is None
    assert partial["sequence"] == "先后待核"


def test_order_clock_and_minute_precision_cannot_prove_fill_order(desk):
    from src.trade_importer import normalize_trade_time
    _fill(desk.market, [("20240105", normalize_trade_time("09:31"), side, 100) for side in ("BUY", "SELL")])
    for summary in (True, False):
        response = _read(desk, summary)
        assert "实际成交先后待核" in response["sequence"]
        assert "记录时间相同" in response["sequence"]
    with sqlite3.connect(desk.market) as conn:
        conn.execute("UPDATE trade_executions SET trade_time='09:30:59' WHERE side='SELL'")
    conn.close()
    for summary in (True, False):
        assert _read(desk, summary)["sequence"] == "卖出记录在前，实际成交先后待核"


def test_unknown_coverage_not_zero_and_no_extra_args(desk):
    _fill(desk.market, [])
    assert _read(desk)["count"] is None and _read(desk)["status"] == "no_records"
    for args in ({"date": "20240230", "summary": True}, {"date": "20240105", "summary": 0},
                 {"date": "20240105", "summary": False, "path": "x"}):
        with pytest.raises(WorkspaceError):
            desk.request("trade-position", args)
