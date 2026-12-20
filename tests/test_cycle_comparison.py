"""The two stored scores and the three pool membership checks are independent."""
from contextlib import closing
import json
import sqlite3

import duckdb
import pandas as pd
import pytest

from scripts.experience_frontend import build_api_payload
from src import experience_readonly
from src.analytics import compute_emotion_score_and_phase
from src.cycle_comparison import compare_sources
from src.experience_readonly import load_day_data_readonly, snapshot_cycle
from tests.test_experience_frontend import _seed_db

DAY, PREV = "20240108", "20240105"


def seed_pair(market, history):
    _seed_db(market)
    with closing(sqlite3.connect(market)) as conn, conn:
        for table in ("daily_summary", "zt_pool", "prev_zt_pool", "zb_pool", "dt_pool"):
            conn.execute(f"UPDATE {table} SET trade_date=?", (DAY,))
        conn.execute("UPDATE daily_summary SET emotion_score=51")
        conn.execute("INSERT INTO daily_summary(trade_date,emotion_score,emotion_phase,synced_at,notes,"
                     "zt_count,dt_count,zb_count) VALUES (?,55,'阶段甲','','HIDDEN',0,0,0)", (PREV,))
    with duckdb.connect(str(history)) as db:
        db.execute("CREATE TABLE hist_market_daily(trade_date VARCHAR,emotion_score DOUBLE,"
                   "emotion_phase VARCHAR,zt_count INT, dt_count INT, zb_count INT)")
        db.execute("INSERT INTO hist_market_daily VALUES (?,51,'阶段乙',3,0,1),"
                   "(?,49,'阶段丙',0,0,0),('20240109',98,'FUTURE',10,1,1)", [DAY, PREV])
        db.execute("CREATE TABLE daily_bars(trade_date VARCHAR, code VARCHAR, tradestatus INT, "
                   "is_st INT, preclose DOUBLE, close DOUBLE, high DOUBLE, is_zt INT, is_dt INT, touched_zt INT)")
        db.executemany("INSERT INTO daily_bars VALUES (?,?,?,?,?,?,?,?,?,?)", [
            (DAY, "600001", 1, 0, 10, 11, 11, 1, 0, 0),
            (DAY, "000002", 1, 0, 22.95, 25.24, 25.25, 1, 0, 0),
            (DAY, "600003", 1, 0, 22.95, 25.25, 25.25, 0, 0, 0),
            (DAY, "600004", 1, 1, 10, 10.5, 10.5, 1, 0, 0),
            (DAY, "300005", 1, 0, 10, 8, 9, 0, 0, 0),
            (DAY, "600006", 0, 0, 10, 11, 11, 1, 0, 0),
            (DAY, "600007", 1, None, 10, 11, 11, 0, 0, 0),
            (DAY, "600008", 1, 0, 0, 11, 11, 0, 0, 0),
            (DAY, "600009", None, 0, 10, 11, 11, 1, 0, 0),
            (PREV, "600001", 1, 0, 10, 10, 10, 0, 0, 0),
        ])


def test_equal_scores_can_move_in_opposite_directions_and_equal_counts_can_hide_differences(tmp_path):
    market, history = tmp_path / "market.db", tmp_path / "hist.duckdb"
    seed_pair(market, history)
    original = market.read_bytes(), history.read_bytes()
    packet = build_api_payload("date=" + DAY, market, history)
    cycle = packet["cycle_observation"]
    comparison = cycle["comparison"]
    assert comparison["relation"] == "方向相反" and comparison["prior_date"] == PREV
    assert comparison["snapshot"]["delta"] == cycle["axes"]["feedback"]["delta"] == -4
    assert comparison["history"]["delta"] == 2 and comparison["history"]["score_version"] is None
    assert comparison["snapshot"]["score"] == comparison["history"]["score"] == packet["home"]["emotion_score"]
    assert comparison["history"]["contributions"] is None
    today, previous = comparison["days"]
    assert (today["active"], today["suspended"], today["unresolved"]) == (7, 1, 1)
    zt = today["pools"]["zt"]
    assert zt == dict(snapshot_total=2, snapshot_rows=2, history_total=3, stored=3, marked=7, comparable=5,
                      before=3, after=3, added=["600003"], removed=["000002"], excluded_st=["600004"],
                      non_st=2, common=1, snapshot_only=["000002"], history_only=["600003"], unknown=[])
    assert today["pools"]["dt"]["added"] == ["300005"]
    assert today["pools"]["zb"]["added"] == ["000002"]
    assert previous["pools"]["zt"]["stored"] == 0
    assert previous["pools"]["zt"]["common"] == 0
    text = json.dumps(comparison, allow_nan=False)
    assert all(secret not in text for secret in ("HIDDEN", "FUTURE", "private note", "20240109"))
    filtered = build_api_payload("date=" + DAY + "&industry=neither&min_lianban=9", market, history)
    assert filtered["cycle_observation"] == cycle
    assert (market.read_bytes(), history.read_bytes()) == original


def test_missing_and_duplicate_members_are_not_zero_or_known_exclusions(tmp_path):
    market, history = tmp_path / "market.db", tmp_path / "hist.duckdb"
    seed_pair(market, history)
    data = load_day_data_readonly(DAY, market)
    with duckdb.connect(str(history)) as conn:
        conn.execute("INSERT INTO daily_bars SELECT * FROM daily_bars WHERE code='600001' AND trade_date=?", [DAY])

    def pool():
        return snapshot_cycle(data, DAY, [], history)["comparison"]["days"][0]["pools"]["zt"]

    check = pool()
    assert check["common"] is None and check["stored"] != check["history_total"]
    with duckdb.connect(str(history)) as conn:
        conn.execute("UPDATE hist_market_daily SET zt_count=2 WHERE trade_date=?", [DAY])
    check = pool()
    assert check["unknown"] == ["600001"]
    assert check["snapshot_only"] == ["000002"]
    for bad in (pd.DataFrame(), pd.DataFrame({"code": ["600001", "600001"]}),
                pd.DataFrame({"code": ["600001"], "trade_date": [PREV]})):
        data["zt_pool"] = bad
        assert pool()["common"] is None and pool()["history_only"] is None


def test_summary_mismatch_blocks_differences_on_both_dates_but_keeps_recalculation(tmp_path):
    market, history = tmp_path / "market.db", tmp_path / "hist.duckdb"
    seed_pair(market, history)
    data = load_day_data_readonly(DAY, market)
    data["comparison_prior"]["summary"]["zt_count"] = 1
    for kept in (1, 0):
        data["zt_pool"] = data["zt_pool"].iloc[:kept]
        days = snapshot_cycle(data, DAY, [], history)["comparison"]["days"]
        for day in days:
            pool = day["pools"]["zt"]
            assert pool["after"] is not None and pool["snapshot_rows"] != pool["snapshot_total"]
            assert all(pool[k] is None for k in ("common", "snapshot_only", "history_only", "unknown"))


def test_optional_table_error_does_not_release_snapshot_during_concurrent_update(tmp_path, monkeypatch):
    market, history = tmp_path / "market.db", tmp_path / "hist.duckdb"
    seed_pair(market, history)
    with closing(sqlite3.connect(market)) as conn, conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("DROP TABLE IF EXISTS zt_daily_attributions")
    original = experience_readonly._read_only_frame
    writes = []

    def interleave(reader, query, day):
        result = original(reader, query, day)
        if "zt_daily_attributions" in query and not writes:
            assert reader.in_transaction and result.empty
            with closing(sqlite3.connect(market)) as writer, writer:
                writer.execute("UPDATE daily_summary SET emotion_score=25 WHERE trade_date=?", (PREV,))
            writes.append(day)
        return result

    monkeypatch.setattr(experience_readonly, "_read_only_frame", interleave)
    data = load_day_data_readonly(DAY, market)
    result = snapshot_cycle(data, DAY, [], history)
    assert writes and result["comparison"]["snapshot"]["delta"] == result["axes"]["feedback"]["delta"] == -4
    assert load_day_data_readonly(DAY, market)["comparison_prior"]["summary"]["emotion_score"] == 25


def test_gaps_do_not_reuse_earlier_rows_or_change_the_primary_cycle(tmp_path):
    market, history = tmp_path / "market.db", tmp_path / "hist.duckdb"
    seed_pair(market, history)
    with duckdb.connect(str(history)) as conn:
        conn.execute("UPDATE hist_market_daily SET trade_date='20240104' WHERE trade_date=?", [PREV])
        conn.execute("DROP TABLE daily_bars")
    data = load_day_data_readonly(DAY, market)
    result = snapshot_cycle(data, DAY, [], history)
    check = result.pop("comparison")
    assert check["relation"] == "待核" and check["history"]["score"] == 51
    assert check["history"]["delta"] is None and check["snapshot"]["delta"] == -4
    assert check["days"][0]["pools"]["zt"]["stored"] is None
    path = tmp_path / "absent" / "other.duckdb"
    baseline = snapshot_cycle(data, DAY, [], path)
    assert baseline.pop("comparison")["history"]["score"] is None
    assert not path.parent.exists() and baseline == result
    data.pop("comparison_prior")
    assert snapshot_cycle(data, DAY, [], None)["comparison"]["snapshot"]["delta"] == -4


def test_points_reconcile_with_original_formula_and_never_relabel_a_fallback():
    row = dict(trade_date=PREV, max_height=4, zt_count=40, dt_count=10, prev_lb_avg_pct=1,
               prev_lb_count=1, promo_lb_rate=30, zb_rate=20, emotion_score=48.0)
    # 12.5 + 5 + 12.5 + 7.5 + 10.5
    assert compute_emotion_score_and_phase(row) == (48, "震荡分歧期")
    today = dict(row, trade_date=DAY, zt_count=45, max_height=5, emotion_score=52.1)
    data = {"comparison_prior": {"summary": row}}
    side = compare_sources(DAY, today, data, None)["snapshot"]
    assert side["contributions"] == dict(height=3.125, breadth=1, premium=0, promotion=0, seal=0)
    assert side["delta"] == pytest.approx(sum(side["contributions"].values()) + side["residual"])
    for changes in (dict(emotion_score=52), dict(prev_lb_count=0), dict(promo_lb_rate=None),
                    dict(prev_lb_sample_status="pending"), dict(zb_rate=float("nan"))):
        assert compare_sources(DAY, today | changes, data, None)["snapshot"]["contributions"] is None


def test_flat_zero_and_unverified_directions(tmp_path):
    history = tmp_path / "hist.duckdb"
    with duckdb.connect(str(history)) as conn:
        conn.execute("CREATE TABLE hist_market_daily(trade_date VARCHAR,emotion_score DOUBLE)")
        conn.execute("INSERT INTO hist_market_daily VALUES (?,0),(?,0)", [DAY, PREV])
    data = dict(comparison_prior=dict(summary=dict(trade_date=PREV, emotion_score=0)))
    for score, label in [(0, "方向一致"), (1, "一侧持平"), (None, "待核"), (101, "待核")]:
        result = compare_sources(DAY, dict(emotion_score=score), data, history)
        assert result["relation"] == label and result["history"]["direction"] == "持平"
    data["comparison_prior"]["summary"]["trade_date"] = "20240104"
    assert compare_sources(DAY, dict(emotion_score=20), data, history)["snapshot"]["delta"] is None
