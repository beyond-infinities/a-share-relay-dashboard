"""Offline checks for the two independent timelines on the emotion page."""

from contextlib import closing
from datetime import date, timedelta
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import sqlite3
import threading

import duckdb
import pytest

from scripts.experience_frontend import make_handler
from src.experience_emotion import load_emotion_readonly
from src.experience_readonly import payload_json
from src.history_store import init_history_db
from tests.test_experience_frontend import _seed_db


def test_window_preserves_latest_sixty_and_selected_distribution(tmp_path):
    market, history = tmp_path / "market.db", tmp_path / "history.duckdb"
    _seed_db(market)
    days = [(date(2026, 1, 1) + timedelta(days=i)).strftime("%Y%m%d") for i in range(61)]
    with closing(sqlite3.connect(market)) as conn, conn:
        conn.executemany(
            "INSERT INTO daily_summary(trade_date, synced_at, notes, prev_lb_count, emotion_score) "
            "VALUES (?, '', 'must_not_leave_db', 1, 0)",
            [(d,) for d in days + ["20269999", "2026-12-20"]],
        )
    init_history_db(history)
    with duckdb.connect(str(history)) as conn:
        conn.execute("""
            INSERT INTO daily_bars (trade_date, code, tradestatus, pct_chg) VALUES
            ('20260101','000002',1,0), ('20260101','000004',1,0.00012),
            ('20260101','000001',1,-2), ('20260101','000003',0,NULL),
            ('20260101','000005',1,'nan'), ('20261219','000006',1,1)
        """)
        conn.execute("INSERT INTO hist_market_daily(trade_date,up_count,down_count) VALUES ('20260101',2,1)")
    stamps = [p.stat().st_mtime_ns for p in (market, history)]
    result = load_emotion_readonly(days[0], market, history)
    assert [p.stat().st_mtime_ns for p in (market, history)] == stamps
    assert "must_not_leave_db" not in payload_json(result) and "notes" not in payload_json(result)
    assert result["breadth"] == {
        "status": "ready", "trade_date": days[0], "row_count": 5, "sample_count": 3,
        "excluded_status_count": 1, "invalid_pct_count": 1, "declines": 1, "advances": 1, "zeros": 1,
        "samples": [("000001", -2), ("000002", 0), ("000004", 0.00012)],
        "rebuilt_counts": (2, 1), "summary_matches": False,
    }
    rows = result["history"]["rows"]
    assert [r["trade_date"] for r in rows] == days[2:] + ["20261219"]
    assert rows[0]["prev_lb_sample_status"] == "ready" and rows[0]["prev_lb_avg_pct"] == 0
    assert rows[0]["emotion_score"] == 0 and rows[0]["sh_index_close"] is None


@pytest.mark.parametrize("change,state", [
    ("UPDATE prev_zt_pool SET yesterday_lianban=2, pct_chg=0, today_promoted=0", "ready"),
    ("UPDATE prev_zt_pool SET yesterday_lianban=2, pct_chg=NULL", "pending"),
    ("UPDATE prev_zt_pool SET trade_date='20261218'", "missing"),
    ("DROP TABLE prev_zt_pool", "pending"),
])
def test_selected_day_uses_actual_pool_instead_of_old_count(tmp_path, change, state):
    market = tmp_path / "market.db"
    _seed_db(market)
    with closing(sqlite3.connect(market)) as conn, conn:
        conn.execute("UPDATE daily_summary SET promo_1_to_2_rate=0, promo_2_to_3_rate=20")
        conn.execute(change)
    result = load_emotion_readonly("20261219", market, tmp_path / "absent")
    row, = result["history"]["rows"]
    assert row["prev_lb_sample_status"] == state and row["emotion_score"] == 62
    actual = (row["prev_lb_avg_pct"], row["promo_1_to_2_rate"], row["promo_2_to_3_rate"])
    assert actual == ((2.1, 0, 20) if state == "ready" else (None, None, None))
    assert result["breadth"]["status"] == "missing" and not (tmp_path / "absent").exists()


def test_independent_failures_and_no_substitution_from_rebuilt_totals(tmp_path):
    market, history = tmp_path / "broken.db", tmp_path / "history.duckdb"
    market.write_bytes(b"invalid")
    init_history_db(history)
    with duckdb.connect(str(history)) as conn:
        conn.execute("INSERT INTO hist_market_daily(trade_date,up_count,down_count) VALUES ('20261219',6,5)")
        conn.execute("INSERT INTO daily_bars(trade_date, code, tradestatus, pct_chg) VALUES "
                     "('20261218','000001',0,1), ('20261217','000001',1,0)")
    result = load_emotion_readonly("20261219", market, history)
    assert result["history"] == {"status": "unavailable", "rows": []}
    breadth = result["breadth"]
    assert breadth["status"] == "missing" and breadth["summary_matches"] is None
    assert not breadth["samples"] and breadth["rebuilt_counts"] == (6, 5)
    assert load_emotion_readonly("20261218", market, history)["breadth"]["status"] == "empty"
    single = load_emotion_readonly("20261217", market, history)["breadth"]
    assert single["zeros"] == single["sample_count"] == 1 and single["status"] == "ready"
    legacy = tmp_path / "legacy.db"
    with closing(sqlite3.connect(legacy)) as conn, conn:
        conn.execute("CREATE TABLE daily_summary(trade_date TEXT, emotion_score REAL)")
        conn.execute("INSERT INTO daily_summary VALUES ('20261219', ?)", (float("inf"),))
    result = load_emotion_readonly("20261219", legacy, market)
    assert result["breadth"]["status"] == "unavailable"
    assert result["history"]["rows"][0]["emotion_score"] is None
    assert "broken.db" not in payload_json(result)


@pytest.mark.parametrize("column", ["'bad'", "1.2::DECIMAL(8, 2)"])
def test_unexpected_bar_type_does_not_hide_trends(tmp_path, column):
    market, history = tmp_path / "market.db", tmp_path / "history.duckdb"
    _seed_db(market)
    with closing(sqlite3.connect(market)) as conn, conn:
        conn.execute("UPDATE daily_summary SET emotion_phase=?", (b"invalid",))
    with duckdb.connect(str(history)) as conn:
        conn.execute("CREATE TABLE daily_bars AS SELECT '20261219' trade_date, '000001' code,"
                     f" 1 tradestatus, {column} pct_chg")
    result = load_emotion_readonly("20261219", market, history)
    assert result["history"]["status"] == "ready"
    assert result["history"]["rows"][0]["emotion_phase"] == ""
    assert result["breadth"]["status"] == "unavailable"
    payload_json(result)


def test_unreadable_market_path_does_not_hide_breadth(tmp_path, monkeypatch):
    market, history = tmp_path / "market.db", tmp_path / "history.duckdb"
    init_history_db(history)
    with duckdb.connect(str(history)) as conn:
        conn.execute("INSERT INTO daily_bars(trade_date, code, tradestatus, pct_chg) "
                     "VALUES ('20261219','000001',1,0)")
    original = type(market).is_file

    def denied(path):
        if path == market:
            raise PermissionError("private")
        return original(path)

    monkeypatch.setattr(type(market), "is_file", denied)
    result = load_emotion_readonly("20261219", market, history)
    assert result["history"]["status"] == "unavailable"
    assert result["breadth"]["status"] == "ready"


def test_emotion_only_accepts_one_valid_day_and_never_creates_databases(tmp_path):
    market, history = tmp_path / "market.db", tmp_path / "history.duckdb"
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(market, history))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for query in ("", "date=20260230", "date=2026121", "date=20261219&notes=",
                      "date=20261219&date=20261219", "date=20261219"):
            with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as client:
                client.request("GET", "/api/v1/emotion?" + query)
                response = client.getresponse()
                body = json.loads(response.read())
                if query == "date=20261219":
                    assert response.status == 200 and body["read_only"] and body["kind"] == "emotion_readonly"
                    assert body["trade_date"] == body["breadth"]["trade_date"] == "20261219"
                    assert body["history"]["status"] == body["breadth"]["status"] == "missing"
                else:
                    assert response.status == 400 and body == {"error": "invalid_emotion_query"}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
    assert not market.exists() and not history.exists()
