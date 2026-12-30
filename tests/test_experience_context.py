import json
import sqlite3

import pandas as pd
import pytest

from scripts.experience_frontend import build_api_payload
from src.analytics import build_broken_high_boards, prepare_prev_lianban_display
from src.experience_context import read_snapshot
from src.experience_readonly import build_theme_observation_rows


def test_compact_context_matches_home_without_unrelated_reads(tmp_path, monkeypatch):
    from contextlib import closing

    market = tmp_path / "market.db"
    connect = sqlite3.connect
    with closing(connect(market)) as db, db:
        db.execute("CREATE TABLE daily_summary(trade_date, zt_count, dt_count, zb_count, prev_zt_count, notes)")
        db.execute("INSERT INTO daily_summary VALUES('20240229', 1, 0, 2, 1, 'private')")
        db.execute("CREATE TABLE zt_pool(trade_date, code, lianban_count, first_seal_time)")
        db.execute("INSERT INTO zt_pool VALUES('20240229', '600001', 2, '09:31')")
        db.execute("CREATE TABLE prev_zt_pool(trade_date, code, yesterday_lianban, pct_chg, today_promoted)")
        db.execute("INSERT INTO prev_zt_pool VALUES('20240229','600001',2,10,1)")
    expected, full = read_snapshot(market, "")
    assert full is not None and "cycle_history" in full
    queries = []

    def trace(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.set_trace_callback(queries.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", trace)
    context, unused = read_snapshot(market, "", context_only=True)
    assert context == expected and unused is None and "private" not in json.dumps(context)
    assert any("FROM prev_zt_pool" in line for line in queries)
    assert not any(term in line for line in queries for term in ("tier_promotions", "zt_daily_attributions", "LIMIT 29"))


def test_navigation_is_not_a_calendar_and_compact_matches_home(tmp_path):
    path = tmp_path / "market.db"
    with sqlite3.connect(path) as db:
        db.execute("create table daily_summary(trade_date text, notes text, zt_count int)")
        db.executemany("insert into daily_summary values(?, 'private', 3)",
                       [(d,) for d in ("20240229", "20240304", "20240399", "x")])
        db.execute("create table zt_pool(trade_date, code, lianban_count, first_seal_time)")
    compact, _ = read_snapshot(path, "", context_only=True)
    assert compact["navigation"] == {"latest": "20240304", "previous": "20240229", "next": ""}
    assert "涨停池汇总 3 家，明细 0 家" in compact["pool_issues"]
    assert "private" not in json.dumps(compact) and "anomaly_space" not in compact
    full = build_api_payload("min_lianban=4", path, tmp_path / "missing.duckdb")
    assert full["home"] == compact["home"] and full["pool_issues"] == compact["pool_issues"]
    gap, _ = read_snapshot(path, "20240301")
    assert gap["status"] == "missing" and gap["navigation"]["next"] == "20240304"
    with pytest.raises(ValueError):
        read_snapshot(path, "20240230")


def test_unidentifiable_rows_and_conflicting_counts_are_not_valid_zero(tmp_path):
    path = tmp_path / "market.db"
    with sqlite3.connect(path) as db:
        db.execute("create table daily_summary(trade_date, zt_count, prev_zt_count, prev_lb_count)")
        db.execute("insert into daily_summary values ('20240229', 1, 2, 2)")
        db.execute("create table zt_pool(trade_date, lianban_count, first_seal_time)")
        db.execute("insert into zt_pool values ('20240229', 1, '10:00')")
        db.execute("create table prev_zt_pool(trade_date, code, yesterday_lianban, pct_chg, today_promoted)")
        db.execute("insert into prev_zt_pool values ('20240229','600001',1,0,0),('20240229','600002',2,10,1)")
    full = build_api_payload("", path, tmp_path / "missing.duckdb")
    compact, _ = read_snapshot(path, "", context_only=True)
    for response in (compact, full):
        assert "涨停池条数待核" in response["pool_issues"]
        assert "昨连汇总 2 家，明细 1 家" in response["pool_issues"]
        assert response["home"]["prev_lb_sample_status"] == "pending"
    assert full["relay"]["broken_summary"] is None


def test_navigation_and_home_share_one_read_snapshot_and_one_sample(tmp_path, monkeypatch):
    import socket
    from contextlib import closing
    from src import experience_context as context, experience_readonly as readonly

    market, history = tmp_path / "market.db", tmp_path / "absent.duckdb"
    with closing(sqlite3.connect(market)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE daily_summary(trade_date TEXT, emotion_score REAL, notes TEXT)")
        db.execute("INSERT INTO daily_summary VALUES ('20240229', 10, 'private')")
        db.execute("CREATE TABLE prev_zt_pool(trade_date, code, yesterday_lianban, pct_chg, today_promoted)")
    original = context._navigation
    prepare = readonly.prepare_prev_lianban_display
    samples = []
    readers = []

    def interleaved(conn, day):
        nav = original(conn, day)
        assert conn.in_transaction and conn.execute("PRAGMA query_only").fetchone()[0] == 1
        if not readers:
            with closing(sqlite3.connect(market)) as writer, writer:
                writer.execute("UPDATE daily_summary SET emotion_score=90")
                writer.execute("INSERT INTO daily_summary VALUES ('20240301', 80, 'private')")
                writer.execute("INSERT INTO prev_zt_pool VALUES ('20240229','600001',2,0,0)")
        readers.append(conn)
        return nav

    def counted(summary, pool):
        samples.append(summary["trade_date"])
        return prepare(summary, pool)

    monkeypatch.setattr(context, "_navigation", interleaved)
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("unexpected network request"))
    monkeypatch.setattr(readonly, "prepare_prev_lianban_display", counted)
    result = build_api_payload("", market, history)
    assert samples == ["20240229"] and len(readers) == 1
    assert result["trade_date"] == result["navigation"]["latest"] == "20240229"
    assert (result["home"]["emotion_score"], result["home"]["prev_lb_sample_status"]) == (10, "missing")
    assert "private" not in json.dumps(result) and "_selected_display" not in json.dumps(result)
    assert not history.exists()
    newer = build_api_payload("date=20240229", market, history)
    assert newer["navigation"]["next"] == "20240301"
    assert (newer["home"]["emotion_score"], newer["home"]["prev_lb_sample_status"]) == (90, "ready")
    assert build_api_payload("", market, history)["home"]["emotion_score"] == 80
    assert samples == ["20240229", "20240229", "20240301"]


@pytest.mark.parametrize("missing", ["table", "code", "pct_chg", "today_promoted"])
def test_old_schema_cannot_prove_empty_or_ready_pool(tmp_path, missing):
    from src.experience_emotion import load_emotion_readonly

    market, history = tmp_path / "old.db", tmp_path / "absent.duckdb"
    day = "20240229"
    with sqlite3.connect(market) as conn:
        conn.execute("CREATE TABLE daily_summary(trade_date, prev_lb_count, prev_lb_avg_pct, emotion_score)")
        conn.execute("INSERT INTO daily_summary VALUES (?,1,8,42)", (day,))
        if missing != "table":
            fields = dict(trade_date=day, code="600001", yesterday_lianban=2, pct_chg=8, today_promoted=0)
            del fields[missing]
            conn.execute(f"CREATE TABLE prev_zt_pool({','.join(fields)})")
            conn.execute("INSERT INTO prev_zt_pool VALUES (?,?,?,?)", list(fields.values()))
    before = market.read_bytes()
    compact = read_snapshot(market, day, context_only=True)[0]["home"]
    full = build_api_payload("date=" + day, market, history)["home"]
    row, = load_emotion_readonly(day, market, history)["history"]["rows"]
    for view in (compact, full, row):
        assert view["prev_lb_sample_status"] == "pending" and view["prev_lb_sample_count"] is None
        assert view["prev_lb_avg_pct"] is None and view["emotion_score"] == 42
    assert market.read_bytes() == before and not history.exists()


def test_summary_only_cycle_differs_from_failed_pool_query():
    from src.experience_readonly import selected_display
    row = dict(prev_lb_count=1, prev_lb_avg_pct=1.2)
    assert selected_display(row, None)["prev_lb_avg_pct"] == 1.2
    assert selected_display(row, pd.DataFrame())["prev_lb_avg_pct"] is None


def test_busy_optional_read_does_not_look_like_missing_data(tmp_path, monkeypatch):
    from src import experience_readonly as readonly
    from src import experience_emotion as emotion

    day = "20240229"
    market, history = tmp_path / "market.db", tmp_path / "hist.duckdb"
    with sqlite3.connect(market) as db:
        db.execute("CREATE TABLE daily_summary(trade_date, emotion_score)")
        db.execute("INSERT INTO daily_summary VALUES (?, 45)", (day,))

    class Locked(sqlite3.Connection):
        def execute(self, query, *args):
            if "FROM prev_zt_pool" in query:
                raise sqlite3.OperationalError("database is locked")
            return super().execute(query, *args)

    connect = sqlite3.connect
    with monkeypatch.context() as patch:
        patch.setattr(readonly.sqlite3, "connect", lambda *a, **k: connect(*a, **k, factory=Locked))
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            build_api_payload("", market, history)
        result = emotion.load_emotion_readonly(day, market, history)
        assert result["history"]["status"] == "unavailable" and result["breadth"]["status"] == "missing"

    def busy(*a, **k):
        raise OSError("busy")

    monkeypatch.setattr(emotion, "load_market_breadth", busy)
    result = emotion.load_emotion_readonly(day, market, history)
    assert result["history"]["status"] == "ready" and result["breadth"]["status"] == "unavailable"
    assert not history.exists()


def test_home_reuses_one_history_handle_with_identical_public_json(tmp_path, monkeypatch):
    from contextlib import nullcontext
    from scripts import experience_frontend as server
    from src.storage import duckdb_connection as core
    from tests.benchmark_baseline import scenarios

    scenarios(tmp_path)
    market, history = tmp_path / "market.db", tmp_path / "history.duckdb"
    before = history.stat().st_mtime_ns
    original = core.duckdb.connect
    opens = []

    def count(*args, **kwargs):
        opens.append(kwargs.get("read_only"))
        return original(*args, **kwargs)

    monkeypatch.setattr(core.duckdb, "connect", count)
    with monkeypatch.context() as patch:
        patch.setattr(server, "history_read_request", lambda path: nullcontext())
        control = server.build_api_payload("", market, history)
    assert len(opens) > 1 and all(opens)
    opens.clear()
    for _ in range(2):
        result = server.build_api_payload("", market, history)
        assert json.dumps(result, sort_keys=True, allow_nan=False) == json.dumps(control, sort_keys=True, allow_nan=False)
    assert opens == [True, True] and before == history.stat().st_mtime_ns

    with monkeypatch.context() as patch:
        patch.setattr(core, "reserved_elsewhere", lambda path: True)
        unavailable = server.build_api_payload("", market, history)
        assert unavailable["home"] == control["home"] and opens == [True, True]
    assert server.build_api_payload("", market, history) == control


def test_history_request_respects_new_reservations_and_never_reuses_a_write_handle(tmp_path, monkeypatch):
    from src.storage import duckdb_connection as core
    path = tmp_path / "sample.duckdb"
    with core.history_read_request(path):
        assert not path.exists()
        with core.get_history_connection(path) as writer:
            writer.execute("CREATE TABLE probe AS SELECT 1 AS value")
        with core.get_history_connection(path, read_only=True) as first:
            assert first.execute("SELECT * FROM probe").fetchone() == (1,)
        monkeypatch.setattr(core, "reserved_elsewhere", lambda path: True)
        with pytest.raises(core.HistoryBusyError):
            with core.get_history_connection(path, read_only=True):
                pytest.fail("new reservation bypassed")


def test_history_request_isolates_failed_transactions_and_releases_writer(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import duckdb
    from src.storage.duckdb_core import get_history_connection, history_read_request

    path = tmp_path / "sample.duckdb"
    with get_history_connection(path) as db:
        db.execute("CREATE TABLE probe AS SELECT 1 AS value")
    started = Event()

    def update():
        started.set()
        with get_history_connection(path) as writer:
            writer.execute("UPDATE probe SET value = 2")

    with ThreadPoolExecutor(max_workers=1) as workers:
        with pytest.raises(RuntimeError, match="request failed"):
            with history_read_request(path):
                with pytest.raises(duckdb.Error):
                    with get_history_connection(path, read_only=True) as first:
                        first.execute("BEGIN")
                        first.execute("SELECT * FROM absent")
                with get_history_connection(path, read_only=True) as second:
                    second.execute("BEGIN")
                    assert second.execute("SELECT value FROM probe").fetchone() == (1,)
                future = workers.submit(update)
                assert started.wait(timeout=5) and not future.done()
                raise RuntimeError("request failed")
        future.result(timeout=5)
    with history_read_request(path):
        with get_history_connection(path, read_only=True) as fresh:
            assert fresh.execute("SELECT value FROM probe").fetchone() == (2,)
        other = tmp_path / "other.duckdb"
        with get_history_connection(other) as writer:
            writer.execute("CREATE TABLE other AS SELECT 3 AS value")
        with get_history_connection(other, read_only=True) as isolated:
            assert isolated.execute("SELECT value FROM other").fetchone() == (3,)


def test_broken_high_checks_the_same_cohort_as_brief():
    rows = pd.DataFrame({"yesterday_lianban": [1, 2], "today_promoted": [2, 0], "pct_chg": [0, -9]})
    assert prepare_prev_lianban_display({}, rows)["prev_lb_sample_status"] == "ready"
    assert build_broken_high_boards(rows)["pct_chg"].tolist() == [-9]
    rows.loc[1, "today_promoted"] = 2
    assert prepare_prev_lianban_display({}, rows)["prev_lb_sample_status"] == "pending"
    assert build_broken_high_boards(rows).empty


def test_historical_stage_excludes_future_wave_and_wrong_day():
    concept = dict(concept_code="C", concept_name="例", zt_count=1)
    wave = dict(concept_code="C", launch_date="20240102", end_date="20240104", status="ENDED")
    rows = build_theme_observation_rows([concept, dict(concept, trade_date="20240104")], [wave], "20240103")
    assert len(rows) == 1 and rows[0]["wave"]["status"] == "MISSING"
    assert build_theme_observation_rows([concept], [wave], "20240104")[0]["wave"]["status"] == "ENDED"
