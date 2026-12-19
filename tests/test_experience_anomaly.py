"""Exercise the same price rules as Streamlit without initializing either store on GET."""

from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import sqlite3
import threading

import duckdb
import pytest

from scripts.experience_frontend import make_handler
from src import anomaly_monitor, experience_anomaly as scan
from src.db import init_db
from src.history_store import init_history_db


DAY = "20261215"


@pytest.fixture
def stores(tmp_path):
    market, history = tmp_path / "m.db", tmp_path / "h.duckdb"
    init_db(market)
    init_history_db(history)
    with closing(sqlite3.connect(market)) as db, db:
        db.execute("INSERT INTO daily_summary(trade_date, notes, synced_at) VALUES (?, 'private', '')", (DAY,))
        db.execute("""INSERT INTO zt_pool(trade_date, code, name, close_price, pct_chg)
                      VALUES (?, '600001', '甲', 20, 10)""", (DAY,))
    with duckdb.connect(str(history)) as c:
        for code, name, final in (("600001", "甲", 20), ("300002", "乙", 18), ("600003", "ST丙", 30)):
            c.execute("INSERT INTO stock_meta(code,bs_code,name,updated_at) VALUES (?, ?, ?, '')",
                      [code, "bs" + code, name])
            for i in range(8):
                day = str(20261208 + i)
                previous = 10 if i < 2 else 10 + (final - 10) * (i - 1) / 7
                px = 10 + (final - 10) * i / 7
                c.execute("""INSERT INTO daily_bars(trade_date, code, close, preclose, pct_chg, is_st)
                    VALUES (?, ?, ?, ?, ?, ?)""", [day, code, px, previous, (px / previous - 1) * 100, int("ST" in name)])
        for idx in anomaly_monitor.BENCHMARK_INDICES:
            c.execute("""INSERT INTO index_daily_bars SELECT i::VARCHAR, ?, 100, 0
                         FROM range(20261208,20261216) dates(i)""", [idx])
    return market, history


def test_matches_existing_metrics_order_and_totals_without_writing(stores, monkeypatch):
    m, h = stores
    old = anomaly_monitor.scan_market_severe_anomalies(as_of_date=DAY, db_path=m, history_db_path=h)
    stamps = [p.stat().st_mtime_ns for p in stores]

    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected write or external request")

    for attr in ("init_db", "init_history_db", "get_connection", "fetch_tx_spot_bars_batch"):
        monkeypatch.setattr(anomaly_monitor, attr, forbidden)
    calls = []
    original = scan.get_history_connection

    def counted(path, read_only):
        calls.append(read_only)
        return original(path, read_only=read_only)

    monkeypatch.setattr(scan, "get_history_connection", counted)
    data = scan.load_anomaly_readonly(DAY, m, h)
    assert calls == [True] and "private" not in json.dumps(data)
    # The second fixture is ChiNext: 18 * 1.20 reaches the same 20-unit projection.
    assert data["totals"] == dict(scanned=2, near10=2, near30=0, hit10=1, hit30=0, next_limit=2)
    assert data["totals"]["next_limit"] == old.zt_tomorrow_trigger_count
    assert [r["in_pool"] for r in data["rows"]] == [True, False]
    assert data["coverage"]["window_days"] == 8
    assert [r["code"] for r in data["rows"]] == old.alerts_df.code.tolist() == ["600001", "300002"]
    for new, prior in zip(data["rows"], old.alerts_df.to_dict("records")):
        for key in ("data_date", "dev_10d", "dev_30d", "dev_10d_days", "dev_30d_days", "close"):
            assert new[key] == prior[key]
        for i, step in enumerate(new["steps"], 1):
            assert step == {k: prior[f"t{i}_{k}"] for k in ("price", "ratio", "pct", "rule")}
    tighter = scan.load_anomaly_readonly(DAY, m, h, 100, 200)
    assert [r["code"] for r in tighter["rows"]] == ["600001"]
    assert stamps == [p.stat().st_mtime_ns for p in stores]


def test_cutoff_malformed_dates_and_st_cache(stores):
    m, h = stores
    before = scan.load_anomaly_readonly(DAY, m, h)
    with duckdb.connect(str(h)) as c:
        c.execute("""INSERT INTO recent_qfq_bars SELECT i::VARCHAR, '600003', 10+(i-20261208)*3
                     FROM range(20261208,20261216) days(i)""")
        for day in ("20261216", "2026-12-19", "20261200"):
            c.execute("INSERT INTO daily_bars(trade_date,code,close,preclose) VALUES (?,'600001',500,1)", [day])
            c.execute("INSERT INTO index_daily_bars VALUES (?,'sh000002',3,0)", [day])
            c.execute("INSERT INTO recent_qfq_bars VALUES (?,'600001',200)", [day])
    assert scan.load_anomaly_readonly(DAY, m, h) == before


def test_missing_benchmark_cannot_shift_window_or_fill_with_future_price(stores):
    m, h = stores
    with duckdb.connect(str(h)) as c:
        c.execute("DELETE FROM index_daily_bars WHERE index_code='sh000002' AND trade_date='20261214'")
    result = scan.load_anomaly_readonly(DAY, m, h)
    assert result["coverage"]["incomplete_indices"] == ["上证A指"]
    assert [r["code"] for r in result["rows"]] == ["300002"]
    with duckdb.connect(str(h)) as c:
        c.execute("DELETE FROM daily_bars WHERE trade_date=?", [DAY])
        c.execute("DELETE FROM index_daily_bars WHERE trade_date=? AND index_code='sh000002'", [DAY])
    result = scan.load_anomaly_readonly(DAY, m, h)
    assert result["coverage"]["missing_indices"] == ["上证A指"]
    assert result["coverage"]["blended_dates"] == [DAY]
    assert not any(r["code"] == "600001" for r in result["rows"])


def test_lagging_bars_pool_and_independent_qfq(stores):
    m, h = stores
    with duckdb.connect(str(h)) as c:
        c.execute("DELETE FROM daily_bars WHERE trade_date=?", [DAY])
        c.execute("""INSERT INTO recent_qfq_bars SELECT i::VARCHAR, '300002', 10+(i-20261208)*2
                     FROM range(20261208,20261216) days(i)""")
    data = scan.load_anomaly_readonly(DAY, m, h)
    assert data["coverage"]["daily_date"] == "20261214" and data["coverage"]["qfq_date"] == DAY
    assert data["coverage"]["blended_dates"] == [DAY]
    assert {r["code"]: (r["data_date"], r["close"]) for r in data["rows"]} == {
        "600001": (DAY, 20), "300002": (DAY, 24)}


def test_missing_stock_session_breaks_series_except_explicit_suspension(stores):
    m, h = stores
    with duckdb.connect(str(h)) as c:
        c.execute("DELETE FROM daily_bars WHERE trade_date='20261214' AND code='600001'")
    assert not any(r["in_pool"] for r in scan.load_anomaly_readonly(DAY, m, h)["rows"])
    with duckdb.connect(str(h)) as c:
        c.execute("INSERT INTO daily_bars(trade_date, code, tradestatus) VALUES ('20261214', '600001', 0)")
    assert any(r["in_pool"] for r in scan.load_anomaly_readonly(DAY, m, h)["rows"])


@pytest.mark.parametrize("flag", ["is_st=1", "tradestatus=0"])
def test_latest_status_is_checked_even_without_a_valid_close(stores, flag):
    m, h = stores
    with duckdb.connect(str(h)) as c:
        c.execute("DELETE FROM daily_bars WHERE trade_date=? AND code!='600001'", [DAY])
        c.execute(f"UPDATE daily_bars SET close=NULL, {flag} WHERE trade_date=?", [DAY])
    data = scan.load_anomaly_readonly(DAY, m, h)
    assert not any(r["code"] == "600001" for r in data["rows"])


def test_all_sources_contribute_dates_before_dropping_unknown_quotes(stores):
    m, h = stores
    with duckdb.connect(str(h)) as c:
        c.execute("DELETE FROM daily_bars WHERE trade_date='20261214'")
        c.execute("DELETE FROM index_daily_bars WHERE trade_date='20261214'")
        c.execute("""INSERT INTO recent_qfq_bars SELECT i::VARCHAR, '600001', 10+(i-20261208)*2
                     FROM range(20261208,20261216) days(i)""")
    data = scan.load_anomaly_readonly(DAY, m, h)
    assert "20261214" in data["coverage"]["missing_daily_dates"]
    assert data["rows"] == []


def test_calendar_recognizes_missing_session_known_only_to_a_pool(stores):
    m, h = stores
    with duckdb.connect(str(h)) as c:
        c.execute("DELETE FROM daily_bars WHERE trade_date='20261214'")
        c.execute("DELETE FROM index_daily_bars WHERE trade_date='20261214'")
    with closing(sqlite3.connect(m)) as db, db:
        db.execute("INSERT INTO zt_pool (trade_date, code, name) VALUES ('20261214', '600001', '甲')")
    data = scan.load_anomaly_readonly(DAY, m, h)
    assert "20261214" in data["coverage"]["missing_daily_dates"]
    assert not data["rows"] and data["totals"] is None


@pytest.mark.parametrize("earliest", [DAY, "20261208"])
def test_disconnected_benchmarks_are_not_a_zero_hit_scan(stores, earliest):
    m, h = stores
    with duckdb.connect(str(h)) as c:
        c.execute("DELETE FROM index_daily_bars WHERE trade_date NOT IN (?, ?)", [DAY, earliest])
    data = scan.load_anomaly_readonly(DAY, m, h)
    assert data["status"] == "missing" and data["totals"] is None
    assert len(data["coverage"]["incomplete_indices"]) == 4


def test_usable_but_below_prefilter_is_a_real_zero(stores):
    m, h = stores
    with duckdb.connect(str(h)) as c:
        c.execute("UPDATE daily_bars SET close=10, preclose=10, pct_chg=0")
    data = scan.load_anomaly_readonly(DAY, m, h)
    assert data["status"] == "ready" and data["totals"]["near10"] == 0 and not data["rows"]


def test_get_contract_unavailable_and_missing_paths(stores, tmp_path):
    m, h = stores
    absent = tmp_path / "absent" / "market.db"
    assert scan.load_anomaly_readonly(DAY, absent, absent)["status"] == "missing"
    assert scan.load_anomaly_readonly(DAY, absent, h)["coverage"]["pool_status"] == "missing"
    assert not absent.parent.exists()
    with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(m, h)) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for query in ("date=20260229", "date=20261215&min10=nan", "date=20261215&min30=201",
                          "date=20261215&min10=39", "date=20261215&date=", "date=20261215&sync=1",
                          "date=20261215&min10=40&min30=80"):
                with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=6)) as client:
                    client.request("GET", "/api/v1/anomaly?" + query)
                    res = client.getresponse()
                    data = json.loads(res.read())
                    if query.endswith("min30=80"):
                        assert res.status == 200 and data["read_only"] and data["trade_date"] == DAY
                        assert data["min10"] == 40 and data["min30"] == 80
                    else:
                        assert res.status == 400 and data["error"] == "invalid_anomaly_query"
        finally:
            server.shutdown()
            thread.join(timeout=5)
    with duckdb.connect(str(h)) as c:
        c.execute("DROP TABLE index_daily_bars")
    assert scan.load_anomaly_readonly(DAY, m, h)["status"] == "unavailable"
