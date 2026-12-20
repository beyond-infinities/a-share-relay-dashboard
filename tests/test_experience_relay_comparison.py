"""Cross-store, read-only comparison with synthetic market dates and no network access."""

from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import sqlite3
from threading import Thread

import duckdb

from scripts.experience_frontend import make_handler
from src.db import init_db
from src.experience_relay_comparison import load_relay_comparison
from src.storage.duckdb_core import init_history_db


DAY = "20261214"
PREV = "20261211"


def seed(market, history):
    init_db(market)
    with closing(sqlite3.connect(market)) as conn, conn:
        conn.execute("""INSERT INTO daily_summary
            (trade_date, zt_count, lianban_count, synced_at, notes)
            VALUES (?, 4, 4, 'test', 'private')""", (PREV,))
        conn.execute("""INSERT INTO daily_summary
            (trade_date, zt_count, lianban_count, prev_zt_count, prev_lb_count, prev_lb_avg_pct,
             prev_lb_win_rate, promo_lb_rate, emotion_score, synced_at, notes)
            VALUES (?, 1, 1, 1, 1, 5, 100, 0, 49, 'test', 'private')""", (DAY,))
        conn.executemany("INSERT INTO zt_pool(trade_date,code,name,lianban_count) VALUES (?,?,?,2)",
                         [(PREV, f"60000{i}", "合成") for i in range(1, 5)])
        conn.execute("INSERT INTO zt_pool(trade_date,code,name,lianban_count) VALUES (?,'600001','合成',3)", (DAY,))
        conn.execute("""INSERT INTO prev_zt_pool
            (trade_date,code,name,yesterday_lianban,pct_chg,today_promoted)
            VALUES (?,'600002','合成',2,5,0)""", (DAY,))
    init_history_db(history)
    with duckdb.connect(str(history)) as conn:
        conn.executemany("""INSERT INTO daily_bars
            (trade_date,code,tradestatus,is_zt,lianban_count,preclose,close,pct_chg)
            VALUES (?,?,?,?,?,?,?,?)""", [
            *[(PREV, f"60000{i}", 1, 1, 2, 10, 11, 10) for i in range(1, 5)],
            (PREV, "600005", 0, 0, 0, 10, 10, 0),
            (DAY, "600001", 1, 1, 3, 11, 12.1, 10),
            (DAY, "600002", 1, 0, 0, 11, 9.9, -10),
            (DAY, "600003", 0, 0, 0, 11, 11, 0),
            (DAY, "600005", 1, 0, 0, 10, 10, 0),
        ])


def test_comparison_only_uses_common_market_sample(tmp_path):
    market, history = tmp_path / "market.db", tmp_path / "history.duckdb"
    seed(market, history)
    before = [p.stat().st_mtime_ns for p in (market, history)]
    result = load_relay_comparison(DAY, market, history)
    sample = result["sample"]
    assert sample["previous_date"] == PREV and sample["source"] == "snapshot"
    assert [sample[k] for k in ("raw_count", "comparable", "suspended", "missing", "resumed")] == [4, 2, 1, 1, 1]
    assert sample["avg_pct"] == 0 and sample["win_rate"] == sample["promo_rate"] == 50
    assert result["delta"] == dict(avg_pct=-5, win_rate=-50, promo_rate=50)
    assert "private" not in json.dumps(result, allow_nan=False)
    assert before == [p.stat().st_mtime_ns for p in (market, history)]
    assert load_relay_comparison(DAY, market, tmp_path / "absent")["legacy"] == result["legacy"]
    assert not (tmp_path / "absent").exists()


def test_comparison_http_is_date_bound_and_does_not_create_databases(tmp_path):
    market, history = tmp_path / "missing.db", tmp_path / "missing.duckdb"
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(market, history))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        for query in ["date=20260229", "date=bad", "date=20261214&date=20261213",
                      "date=20261214&path=elsewhere", "date=20261214"]:
            with closing(HTTPConnection(*server.server_address, timeout=5)) as conn:
                conn.request("GET", "/api/v1/relay-comparison?" + query)
                response = conn.getresponse()
                if query == "date=20261214":
                    assert response.status == 200 and response.getheader("Cache-Control") == "no-store"
                    data = json.loads(response.read())
                    assert data["trade_date"] == DAY and data["read_only"] is True
                    assert data["sample"]["status"] == "pending"
                    assert all(n is None for n in data["delta"].values())
                else:
                    assert response.status == 400
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert not market.exists() and not history.exists()
