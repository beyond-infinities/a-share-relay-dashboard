"""Frozen cohorts, price anchors and coverage for the independent emotion view."""

import sqlite3

import pytest

from src.history_store import get_history_connection, init_history_db
from src.short_feedback import load_short_feedback

DAY = "20240110"


def _history(tmp_path):
    path = tmp_path / "prices.duckdb"
    init_history_db(path)
    with get_history_connection(path) as conn:
        conn.execute("""
            INSERT INTO daily_bars(trade_date, code, open, high, low, close, preclose, amount)
            SELECT d, c, 10, 10, 10, 10, 10, 10000
            FROM (VALUES ('20240102'),('20240103'),('20240104'),('20240105'),
                         ('20240108'),('20240109'),('20240110'),('20240111')) AS days(d)
            CROSS JOIN (VALUES ('000001'),('000002'),('000003'),('000004'),('000005'),
                               ('000006'),('000007'),('600008'),('600009')) AS stocks(c)
        """)
        conn.execute("""
            UPDATE daily_bars SET high=11 WHERE trade_date='20240109';
            UPDATE daily_bars SET close=11, is_zt=1, lianban_count=1
            WHERE trade_date='20240109' AND code<>'000002';
            UPDATE daily_bars SET is_zt=1, lianban_count=1
            WHERE trade_date='20240108' AND code IN ('000003','000004','000005');
            UPDATE daily_bars SET lianban_count=2 WHERE trade_date='20240109'
            AND code IN ('000003','000004','000005');
            UPDATE daily_bars SET tradestatus=0 WHERE code='000004' AND trade_date='20240110';
            DELETE FROM daily_bars WHERE code='000005' AND trade_date='20240110';
            UPDATE daily_bars SET preclose=11 WHERE trade_date='20240110' AND code<>'000002';
            UPDATE daily_bars SET high=11, close=10.5 WHERE trade_date='20240110' AND code='000002';
            UPDATE daily_bars SET open=9.9,high=9.9,low=9.9,close=9.9,is_dt=1
            WHERE code='000003' AND trade_date='20240110';
            UPDATE daily_bars SET low=11,open=11 WHERE trade_date='20240109' AND code='000006';
            UPDATE daily_bars SET tradestatus=0 WHERE trade_date='20240108' AND code='000007';
            UPDATE daily_bars SET high=11.01 WHERE trade_date='20240109' AND code='600008';
            UPDATE daily_bars SET is_st=1 WHERE trade_date='20240110' AND code='600009';
        """)
    return path


def test_price_and_status_are_fixed_before_feedback(tmp_path):
    path = _history(tmp_path)
    row = load_short_feedback(DAY, None, path)
    assert row["status"] == "ready" and row["previous_date"] == "20240109"
    assert row["excluded"] == dict(locked=1, resumed=1, unverified=1)
    sealed, broken, relay = (row["groups"][k] for k in ("sealed", "broken", "relay"))
    assert (sealed["total"], sealed["comparable"], sealed["missing"]) == (2, 1, 1)
    assert sealed["tail"] == sealed["opening"] == -9.09
    assert (broken["opening"], broken["gap"], broken["intraday"]) == (-9.09, 0, 5)
    assert (broken["closing"], broken["revisited"], broken["recovered"]) == (-4.55, 100, 0)
    assert (relay["total"], relay["suspended"], relay["missing"], relay["comparable"]) == (3, 1, 1, 1)
    assert relay["limit_down"] == 100 and relay["locked_down"] == relay["failed"] == 1
    with get_history_connection(path) as conn:
        conn.execute("DELETE FROM daily_bars WHERE trade_date > ?", [DAY])
    assert load_short_feedback(DAY, None, path) == row


def test_no_future_substitution_and_incomplete_daily_quotes(tmp_path):
    path = _history(tmp_path)
    with get_history_connection(path) as conn:
        conn.execute("UPDATE daily_bars SET preclose=100 WHERE trade_date=?", [DAY])
        conn.execute("DELETE FROM daily_bars WHERE trade_date='20240102'")
    row = load_short_feedback(DAY, None, path)
    assert row["status"] == "pending" and row["groups"]["sealed"]["total"] is None
    assert row["groups"]["relay"]["missing"] == 2
    assert row["groups"]["relay"]["failed"] is None
    assert all(g["opening"] is None and g["locked_down"] is None for g in row["groups"].values())
    with get_history_connection(path) as conn:
        conn.execute("DELETE FROM daily_bars WHERE trade_date='20240109'")
    assert load_short_feedback(DAY, None, path)["previous_date"] is None


def test_weekend_does_not_prove_five_market_days(tmp_path):
    path = _history(tmp_path)
    with get_history_connection(path) as conn:
        conn.execute("UPDATE daily_bars SET trade_date='20240106' WHERE trade_date='20240102'")
    assert load_short_feedback(DAY, None, path)["groups"]["sealed"]["total"] is None


def test_index_gap_cannot_bridge_a_known_snapshot(tmp_path):
    path = _history(tmp_path)
    market = tmp_path / "market.db"
    with get_history_connection(path) as conn:
        conn.execute("DELETE FROM daily_bars WHERE trade_date='20240109'")
        conn.execute("INSERT INTO index_daily_bars VALUES ('20240108','a',10,0),('20240110','a',10,0)")
    assert load_short_feedback(DAY, market, path)["previous_date"] == "20240108"
    with sqlite3.connect(market) as conn:
        conn.execute("CREATE TABLE daily_summary(trade_date TEXT)")
        conn.execute("INSERT INTO daily_summary VALUES ('20240109')")
    conn.close()
    assert load_short_feedback(DAY, market, path)["previous_date"] is None


def test_unavailable_history_stays_unavailable(tmp_path):
    path = tmp_path / "absent.duckdb"
    assert load_short_feedback(DAY, None, path)["groups"] == {}
    assert not path.exists()
    with pytest.raises(ValueError):
        load_short_feedback("20240231", None, path)
