import json
import sqlite3

import pandas as pd
import pytest

from scripts.experience_frontend import build_api_payload
from src.analytics import build_broken_high_boards, prepare_prev_lianban_display
from src.experience_context import read_snapshot
from src.experience_readonly import build_theme_observation_rows


def test_navigation_is_not_a_calendar_and_compact_matches_home(tmp_path):
    path = tmp_path / "market.db"
    with sqlite3.connect(path) as db:
        db.execute("create table daily_summary(trade_date text, notes text, zt_count int)")
        db.executemany("insert into daily_summary values(?, 'private', 3)",
                       [(d,) for d in ("20240229", "20240304", "20240399", "x")])
        db.execute("create table zt_pool(trade_date, code, lianban_count, first_seal_time)")
    compact, _ = read_snapshot(path, "")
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
    compact, _ = read_snapshot(path, "")
    for response in (compact, full):
        assert "涨停池条数待核" in response["pool_issues"]
        assert "昨连汇总 2 家，明细 1 家" in response["pool_issues"]
        assert response["home"]["prev_lb_sample_status"] == "pending"
    assert full["relay"]["broken_summary"] is None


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
