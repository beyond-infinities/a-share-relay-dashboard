"""Offline checks for as-of chart rendering and the loopback market-only API."""

from datetime import date, timedelta
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import threading

import duckdb
import pytest

from scripts.experience_frontend import make_handler
from src.experience_kline import load_stock_chart_readonly
from src.history_store import init_history_db


def _day(index):
    return (date(2024, 1, 1) + timedelta(days=index)).strftime("%Y%m%d")


def _seed(path, length):
    init_history_db(path)
    with duckdb.connect(str(path)) as conn:
        conn.executemany(
            "INSERT INTO daily_bars (code,trade_date,open,high,low,close,preclose,amount,pct_chg,turnover) "
            "VALUES ('600001',?,9,11,8,10,10,123450000,0,3.5)",
            [(_day(i),) for i in range(length)],
        )


def test_selected_date_anchors_adjustment_without_future_bars(tmp_path, monkeypatch):
    path = tmp_path / "daily.duckdb"
    _seed(path, 270)

    def unexpected(*args, **kwargs):
        pytest.fail("must never load live bars, initialize stores or read executions")

    for name in ("fetch_tx_live_bar", "init_db", "init_history_db", "_load_stock_trades_from_sqlite"):
        monkeypatch.setattr("src.kline_engine." + name, unexpected)
    result = load_stock_chart_readonly("600001", _day(269), path)
    assert result["status"] == "ready" and not result["truncated"]
    with duckdb.connect(str(path)) as conn:
        conn.execute("INSERT INTO daily_bars (trade_date,code,open,high,low,close,preclose) "
                     "VALUES ('2024-12-31','600001',5,6,4,5,5)")
    assert load_stock_chart_readonly("600001", _day(269), path) == result
    assert result["bars"][248]["MA250"] is None and result["bars"][249]["MA250"] == 10
    assert result["bars"][-1]["amount_yi"] == 1.2345
    with duckdb.connect(str(path)) as conn:
        conn.execute("INSERT INTO daily_bars (trade_date,code,open,high,low,close,preclose) "
                     "VALUES (?,'600001',5,6,4,5,5)", [_day(270)])
    stamp = path.stat().st_mtime_ns
    assert load_stock_chart_readonly("600001", _day(269), path) == result
    later = load_stock_chart_readonly("600001", _day(270), path)
    assert later["bars"][0]["qfq_open"] == 4.5
    assert later["bars"][-1]["MA250"] == later["bars"][-1]["qfq_close"] == 5
    assert later["bars"][-1]["amount_yi"] is None
    assert path.stat().st_mtime_ns == stamp
    json.dumps(later, allow_nan=False)


def test_known_suspension_preserves_series_but_unknown_gap_breaks_it(tmp_path):
    path = tmp_path / "daily.duckdb"
    _seed(path, 10)
    with duckdb.connect(str(path)) as conn:
        conn.execute("UPDATE daily_bars SET tradestatus=0, close=0 WHERE trade_date=?", [_day(5)])
    result = load_stock_chart_readonly("600001", _day(5), path)
    assert result["status"] == "partial" and result["data_date"] == _day(4)
    assert len(load_stock_chart_readonly("600001", _day(9), path)["bars"]) == 9
    with duckdb.connect(str(path)) as conn:
        conn.execute("UPDATE daily_bars SET code='600002' WHERE trade_date=?", [_day(5)])
    result = load_stock_chart_readonly("600001", _day(9), path)
    assert result["truncated"] and result["bars"][0]["trade_date"] == _day(6)
    assert result["bars"][-1]["MA5"] is None
    with duckdb.connect(str(path)) as conn:
        conn.execute("UPDATE daily_bars SET preclose=NULL WHERE trade_date=?", [_day(8)])
        conn.execute("UPDATE daily_bars SET high='NaN' WHERE trade_date=?", [_day(9)])
    result = load_stock_chart_readonly("600001", _day(9), path)
    assert result["status"] == "partial" and result["truncated"]
    assert len(result["bars"]) == 1 and result["data_date"] == _day(8)


def test_lacking_history_does_not_initialize_or_disclose_paths(tmp_path):
    path = tmp_path / "missing.duckdb"
    assert load_stock_chart_readonly("600001", _day(0), path)["reason"] == "history_missing"
    assert not path.exists()
    path.write_bytes(b"invalid")
    result = load_stock_chart_readonly("600001", _day(0), path)
    assert result["reason"] == "history_unavailable" and result["bars"] == []
    assert "missing.duckdb" not in str(result)


def test_chart_endpoint_requires_exact_code_and_date(tmp_path):
    market = tmp_path / "private.db"
    history = tmp_path / "market.duckdb"
    _seed(history, 4)
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(market, history))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def request(query, expected):
        client = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        try:
            client.request("GET", "/api/v1/stock-kline?" + query)
            response = client.getresponse()
            assert response.status == expected
            return json.loads(response.read())
        finally:
            client.close()

    try:
        for q in ("date=20240101", "code=600001&date=20240231", "code=600001&date=20240102&code=0",
                  "code=600001&date=20240102&notes=1", "code=../1&date=20240102"):
            assert request(q, 400) == {"error": "invalid_chart_query"}
        result = request("code=600001&date=20240103", 200)
        assert result["read_only"] and result["trade_date"] == result["data_date"] == _day(2)
        assert len(result["bars"]) == 3 and "trades" not in result
        assert request("code=600002&date=20240103", 200)["bars"] == []
        assert not market.exists()
    finally:
        server.shutdown()
        server.server_close()
