"""Stored wave and intraday evidence stay on their own dates, including over HTTP."""

from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import threading

import duckdb
import pytest

from scripts.experience_frontend import make_handler
from src.experience_radar import load_radar_day_readonly, load_radar_readonly
from src.history_store import init_history_db

DAY = "20261215"
EARLIER = "20261214"


@pytest.fixture
def history(tmp_path):
    path = tmp_path / "history.duckdb"
    init_history_db(path)
    with duckdb.connect(str(path)) as c:
        c.execute("""
            INSERT INTO theme_waves (wave_id, concept_code, concept_name, launch_date, end_date, status,
                sustained_3d, launch_score, divergence_dates_json) VALUES
                ('a','A','甲','20261211','20261215','SUSTAINED',1,70,'["20261214"]'),
                ('b','B','乙','20261210','20261214','ENDED',1,80,'oops'),
                ('c','C','丙','20261210','20261216','SUSTAINED',1,90,'[]'),
                ('bad','C','异形','20260101','2026-12-20','ENDED',1,99,'[]')
        """)
        c.execute("""
            INSERT INTO dragon_candidates (wave_id, concept_code, concept_name, trade_date, code, name,
                is_divergence_day, total_dragon_score, intraday_5m_score) VALUES
                ('a','A','甲','20261214','600001','重叠',1,66,16),
                ('a','A','甲','20261214','600002','无前收',0,40,NULL),
                ('a','A','甲','20261215','600003','次日',0,40,NULL),
                ('a','A','甲','20261209','600003','过早',0,40,NULL),
                ('b','B','乙','20261214','600001','重叠',0,45,NULL),
                ('b','B','乙','20261215','600004','过晚',0,85,NULL),
                ('c','C','丙','20261214','600001','未来波段',1,99,39)
        """)
        c.execute("""INSERT INTO bars_5m (trade_date,code,bar_time,open,close,amount,volume) VALUES
            ('20261214','600001','09:35',10,10,0,0),
            ('20261214','600001','09:40',10,11,1050,100),
            ('20261214','600001','09:45',11,12,1150,100),
            ('20261214','600001','09:55',12,12,1200,100),
            ('20261214','600002','09:35',5,5.5,NULL,10),
            ('20261215','600001','09:35',100,101,1010,10)
        """)
        c.execute("DROP TABLE daily_bars")
        c.execute("""CREATE TABLE daily_bars AS SELECT * FROM (VALUES
            ('20261214','600001',10),('20261215','600002',12)) v(trade_date,code,preclose)""")
    return path


def test_catalog_omits_later_wave_before_ranking_and_prunes_dates(history):
    before = history.stat().st_mtime_ns
    waves = load_radar_readonly(DAY, history)["waves"]
    assert [w["wave_id"] for w in waves] == ["a", "b"]
    assert waves[0]["days"] == [[DAY, False], [EARLIER, True]]
    assert waves[0]["divergence_count"] == 1
    assert waves[1]["days"] == [[EARLIER, False]] and waves[1]["divergence_count"] is None
    assert [w["wave_id"] for w in load_radar_readonly(EARLIER, history)["waves"]] == ["b"]
    assert load_radar_day_readonly(DAY, EARLIER, ["c"], history)["status"] == "missing"
    assert load_radar_day_readonly(DAY, DAY, ["b"], history)["rows"] == []
    assert history.stat().st_mtime_ns == before


def test_wave_id_round_trip_at_length_limit(history):
    key = "x" * 128
    with duckdb.connect(str(history)) as c:
        c.execute("UPDATE theme_waves SET wave_id=? WHERE wave_id='a'", [key])
        c.execute("UPDATE dragon_candidates SET wave_id=? WHERE wave_id='a'", [key])
        c.execute("UPDATE theme_waves SET wave_id=? WHERE wave_id='b'", [key + " "])
    ids = [w["wave_id"] for w in load_radar_readonly(DAY, history)["waves"]]
    assert ids == [key]
    assert load_radar_day_readonly(DAY, EARLIER, ids, history)["status"] == "ready"


def test_catalog_keeps_120_per_filter(history):
    with duckdb.connect(str(history)) as c:
        c.execute("""INSERT INTO theme_waves (wave_id,concept_code,concept_name,launch_date,end_date,status,
            sustained_3d,launch_score) SELECT 'wave'||i, 'T'||i, '板块', '20261210','20261215','LAUNCH',
            CASE WHEN i<130 THEN 1 ELSE 0 END, i+100 FROM range(260) t(i)""")
    waves = load_radar_readonly(DAY, history)["waves"]
    assert len(waves) == 240 and waves[119]["wave_id"] == "wave140"
    assert waves[120]["wave_id"] == "wave129" and waves[-1]["wave_id"] == "wave10"


def test_scorecard_keeps_theme_identity_and_deduplicates_curves(history):
    before = history.stat().st_mtime_ns
    view = load_radar_day_readonly(DAY, EARLIER, ["a", "b"], history)
    assert [r["wave_id"] for r in view["rows"]] == ["a", "b", "a"]
    assert view["rows"][1]["intraday_5m_score"] is None and view["rows"][1]["total_dragon_score"] == 45
    assert view["rows"][1]["is_divergence_day"] == 0
    assert view["times"][23:25] == ["11:30", "13:05"] and len(view["times"]) == 48
    first, second = view["peers"]
    assert first["code"] == "600001" and first["basis"] == "preclose"
    assert first["changes"][:5] == [0, 10, 20, None, 20]
    assert first["vwap"][:5] == [None, 10.5, 11, None, None]
    assert second["basis"] == "open" and second["changes"][0] == 10 and second["vwap"][0] is None
    assert history.stat().st_mtime_ns == before


def test_radar_partial_tables_and_missing_directories(history, tmp_path):
    missing = tmp_path / "empty" / "h.duckdb"
    assert load_radar_readonly(DAY, missing)["status"] == "missing"
    assert load_radar_day_readonly(DAY, DAY, ["a"], missing)["status"] == "missing"
    assert not missing.parent.exists()
    with duckdb.connect(str(history)) as c:
        c.execute("DROP TABLE bars_5m")
        c.execute("DROP TABLE concept_meta")
    data = load_radar_day_readonly(DAY, EARLIER, ["a"], history)
    assert data["rows"] and not data["minutes_available"] and not data["peers"]
    with duckdb.connect(str(history)) as c:
        c.execute("DROP TABLE dragon_candidates")
    result = load_radar_readonly(DAY, history)
    assert result["waves"] and not result["dates_available"]
    assert load_radar_day_readonly(DAY, DAY, ["a"], history)["status"] == "unavailable"


def test_radar_http_validates_dates_wave_selection_and_response(history, tmp_path):
    with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(tmp_path / "missing.db", history)) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for suffix in ("?date=20260229", "?date=20261215&foo=1", "?date=20261215&date=20261215",
                           "-day?date=20261215&day=20261216&wave=a", "-day?date=20261215&day=20261214&wave=",
                           "-day?date=20261215&day=20261214&wave=a&wave=a",
                           "-day?date=20261215&day=20261214" + "&wave=a" * 121,
                           "?date=20261215", "-day?date=20261215&day=20261214&wave=a&wave=b"):
                with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as client:
                    client.request("GET", "/api/v1/radar" + suffix)
                    res = client.getresponse()
                    data = json.loads(res.read())
                    if suffix.endswith("&wave=b"):
                        assert res.status == 200 and data["read_only"] and len(data["rows"]) == 3
                    elif suffix == "?date=20261215":
                        assert res.status == 200 and data["kind"] == "radar_readonly"
                    else:
                        assert res.status == 400 and data["error"] == "invalid_radar_query"
        finally:
            server.shutdown()
            thread.join(timeout=5)
