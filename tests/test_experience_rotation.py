"""Offline tests for overlapping membership, independent history and date guards."""

from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import sqlite3
import threading

import duckdb

from scripts.experience_frontend import make_handler
from src.experience_rotation import load_rotation_readonly
from tests.test_experience_frontend import _seed_db


def test_multilabel_stocks_have_one_copy_and_no_future_heat(tmp_path):
    db, history = tmp_path / "m.db", tmp_path / "h.duckdb"
    _seed_db(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE daily_summary SET notes='hidden'")
        conn.execute("INSERT INTO daily_summary(trade_date,synced_at) VALUES ('20261218','')")
        conn.execute("INSERT INTO zt_pool(trade_date,name,code,industry) VALUES ('20261218','甲','600001','软件')")
    with duckdb.connect(str(history)) as conn:
        conn.execute("""CREATE TABLE stock_concepts AS SELECT * FROM (VALUES
            ('600001','A'),('600001','B'),('000002','B'),('000002','NOISE')) v(code,concept_code)""")
        conn.execute("""CREATE TABLE concept_meta AS SELECT * FROM (VALUES
            ('A','甲标签',0,20),('B','乙标签',0,10),('NOISE','无关',1,1))
            v(concept_code,concept_name,is_noise,member_count)""")
        conn.execute("""CREATE TABLE concept_daily AS SELECT '202612'||i::VARCHAR AS trade_date,
            '甲标签' AS concept_name, 1 AS zt_count FROM range(7,19) t(i)""")
        conn.execute("INSERT INTO concept_daily VALUES ('20261220','未来',20),('2026-12-25','异形',30)")
    stamps = [p.stat().st_mtime_ns for p in (db, history)]
    data = load_rotation_readonly("20261219", db, history)
    assert data["tagged_count"] == len(data["stocks"]) == 2
    assert data["stocks"][0]["concept_tags"] == ["乙标签", "甲标签"]
    groups = data["concept"]["groups"]
    assert groups[0]["codes"] == ["600001", "000002"] and groups[0]["boards"] == 1
    assert groups[1]["codes"] == ["600001"]
    assert data["industry"]["dates"] == ["20261218", "20261219"]
    assert data["concept"]["dates"] == [f"202612{i}" for i in range(10, 20)]
    assert data["concept"]["heat"][0]["values"] == [1] * 10
    assert all(key not in str(data) for key in ("hidden", "未来", "异形", "无关", "notes"))
    assert stamps == [p.stat().st_mtime_ns for p in (db, history)]


def test_zero_concept_day_and_incomplete_seal_total(tmp_path):
    db, history = tmp_path / "m.db", tmp_path / "h.duckdb"
    _seed_db(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE zt_pool SET seal_amount = NULL WHERE code='600001'")
        conn.execute("UPDATE zt_pool SET seal_amount = 0 WHERE code='000002'")
    with duckdb.connect(str(history)) as conn:
        conn.execute("CREATE TABLE stock_concepts AS SELECT '600001' AS code, 'A' AS concept_code")
        conn.execute("""CREATE TABLE concept_meta AS SELECT 'A' AS concept_code, '甲标签' AS concept_name,
                     0 AS is_noise, 1 AS member_count""")
        conn.execute("""CREATE TABLE concept_daily AS SELECT * FROM (VALUES
            ('20261218','甲标签',1),('20261219','甲标签',0),('20261219','无涨停',0))
            v(trade_date,concept_name,zt_count)""")
    payload = load_rotation_readonly("20261219", db, history)
    view = payload["concept"]
    assert view["groups"][0]["count"] == 1 and view["groups"][0]["seal_yi"] is None
    assert view["dates"] == ["20261218", "20261219"]
    assert view["heat"] == [{"name": "甲标签", "values": [1, 0]}]
    assert {g["seal_yi"] for g in payload["industry"]["groups"]} == {0, None}


def test_industry_ten_days_skip_summary_without_pool(tmp_path):
    db = tmp_path / "m.db"
    _seed_db(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        for i in range(9, 19):
            day = f"202612{i:02}"
            conn.execute("INSERT INTO daily_summary(trade_date,synced_at) VALUES (?, '')", (day,))
            if i != 12:
                conn.execute("INSERT INTO zt_pool(trade_date,name,code,industry) VALUES (?,'甲','600001','软件')", (day,))
    view = load_rotation_readonly("20261219", db, tmp_path / "missing.duckdb")["industry"]
    assert view["dates"] == [f"202612{i:02}" for i in range(9, 20) if i != 12]


def test_rotation_endpoint_does_not_create_missing_history_or_replace_dates(tmp_path):
    db, history = tmp_path / "m.db", tmp_path / "missing.duckdb"
    _seed_db(db)
    with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(db, history)) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for query in ("date=20260229", "date=20261219&date=", "date=20261219&market=1",
                          "date=20261218", "date=20261219"):
                with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=6)) as client:
                    client.request("GET", "/api/v1/rotation?" + query)
                    response = client.getresponse()
                    data = json.loads(response.read())
                    if query == "date=20261219":
                        assert data["status"] == "ready" and data["read_only"]
                        assert not data["concept"]["groups"] and len(data["industry"]["groups"]) == 2
                        assert len(data["industry"]["dates"]) == 1
                    elif query == "date=20261218":
                        assert data["status"] == "missing" and data["stocks"] == []
                    else:
                        assert response.status == 400 and data["error"] == "invalid_rotation_query"
        finally:
            server.shutdown()
            thread.join(timeout=5)
    assert not history.exists()
