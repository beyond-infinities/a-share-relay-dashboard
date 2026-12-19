from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import duckdb

from src.experience_readonly import (
    _benchmark_index_for_code,
    build_home_relay_payload,
    build_anomaly_space_rows,
    build_cycle_observation,
    build_theme_observation_rows,
    load_anomaly_space_readonly,
    load_theme_observations_readonly,
    load_cycle_observation_readonly,
    payload_json,
)
from src.common.stock_codes import get_benchmark_for_code


def _sample() -> dict:
    return {
        "summary": {
            "trade_date": "20261219",
            "zt_count": 3,
            "max_height": 3,
            "emotion_phase": "分歧",
            "notes": "private",
        },
        "zt_pool": pd.DataFrame([
            {"code": "600001", "name": "甲", "industry": "软件", "lianban_count": 3,
             "amount": 100000000, "float_mv": 2000000000, "seal_amount": 50000000,
             "first_seal_time": "09:35", "last_seal_time": "14:00", "bomb_count": 1,
             "turnover_rate": 4.2, "limit_stat": "3/3", "_concept_list": ["人工智能"]},
            {"code": "000002", "name": "乙", "industry": "汽车", "lianban_count": 1,
             "amount": 50000000, "float_mv": 1000000000, "seal_amount": 25000000,
             "first_seal_time": "10:00", "last_seal_time": "10:00", "bomb_count": 0,
             "turnover_rate": 2.1, "limit_stat": "1/1", "_concept_list": ["新能源"]},
        ]),
        "prev_zt_pool": pd.DataFrame([
            {"code": "600009", "name": "丙", "industry": "软件", "yesterday_lianban": 2,
             "today_promoted": 0, "today_lianban": 0, "pct_chg": -3.0, "amount": 10000000},
        ]),
        "tier_promotions": pd.DataFrame([
            {"tier_label": "昨日2板", "from_count": 1, "promoted_count": 0,
             "promotion_rate": 0.0, "avg_pct": -3.0, "win_rate": 0.0,
             "promoted_stocks": []},
        ]),
        "zb_pool": pd.DataFrame(),
        "dt_pool": pd.DataFrame(),
    }


def test_payload_is_read_only_and_hides_personal_notes():
    data = _sample()
    original = data["zt_pool"].copy(deep=True)
    payload = build_home_relay_payload(data, "20261219", anomaly_badges={"600001": "高标"})
    assert payload["status"] == "ready"
    assert payload["read_only"] is True
    assert payload["home"]["emotion_phase"] == "分歧"
    assert "notes" not in payload["home"]
    assert payload["relay"]["ladder"][0]["anomaly_badge"] == "高标"
    assert payload["relay"]["risk"]["broken_high"][0]["code"] == "600009"
    assert payload["cycle_observation"]["status"] == "pending"
    pd.testing.assert_frame_equal(data["zt_pool"], original)
    json.dumps(payload, ensure_ascii=False, allow_nan=False)


def test_filters_and_first_board_state_are_preserved():
    payload = build_home_relay_payload(
        _sample(), "20261219", min_lianban=1, concept="新能源", show_first_board=True,
    )
    assert payload["filters"] == {
        "min_lianban": 1,
        "concept": "新能源",
        "industry": "",
        "board_shape": "",
        "show_first_board": True,
    }
    assert [row["code"] for row in payload["relay"]["ladder"]] == ["000002"]
    assert [row["code"] for row in payload["relay"]["first_board"]] == ["000002"]


def test_payload_marks_missing_yesterday_lianban_feedback_without_rewriting_summary():
    data = _sample()
    data["summary"] = dict(data["summary"], prev_lb_count=0, prev_lb_avg_pct=6.25, prev_lb_win_rate=100.0)
    data["prev_zt_pool"] = pd.DataFrame([
        {"code": "600009", "name": "首板", "yesterday_lianban": 1, "today_promoted": 0, "pct_chg": 6.25},
    ])
    payload = build_home_relay_payload(data, "20261219")
    assert payload["home"]["prev_lb_sample_status"] == "missing"
    assert payload["home"]["prev_lb_avg_pct"] is None
    assert data["summary"]["prev_lb_avg_pct"] == 6.25


def test_daily_attribution_is_optional_and_separate_from_concepts():
    payload = build_home_relay_payload(
        _sample() | {"daily_attribution": {"600001": ["算力扩散"]}},
        "20261219",
    )
    row = payload["relay"]["ladder"][0]
    assert row["concept_tags"] == ["人工智能"]
    assert row["daily_attribution"] == ["算力扩散"]

    blank = build_home_relay_payload(_sample(), "20261219")
    assert blank["relay"]["ladder"][0]["daily_attribution"] == []


def test_missing_or_mismatched_snapshot_keeps_frontend_shell():
    payload = build_home_relay_payload({}, "20261219")
    assert payload["status"] == "missing"
    assert payload["reason"] == "snapshot_missing_or_date_mismatch"
    assert payload["relay"]["ladder"] == []
    assert payload["relay"]["broken_summary"] is None
    mismatch = build_home_relay_payload({"summary": {"trade_date": "20261218"}}, "20261219")
    assert mismatch["status"] == "missing"
    assert mismatch["relay"]["broken_summary"] is None


def test_payload_json_is_canonical_and_stable():
    payload = build_home_relay_payload(_sample(), "20261219")
    text = payload_json(payload)
    assert text == payload_json(json.loads(text))
    assert '"kind":"home_relay_readonly"' in text


def test_cycle_observation_requires_continuity_before_confirming_main_rise():
    observation = build_cycle_observation(
        [{"trade_date": "20261218", "emotion_score": 58, "emotion_phase": "震荡分歧期", "max_height": 4, "lianban_count": 5, "dt_count": 2, "zb_rate": 20, "prev_lb_avg_pct": 1, "prev_lb_win_rate": 60},
         {"trade_date": "20261219", "emotion_score": 64, "emotion_phase": "主升发酵期", "max_height": 5, "lianban_count": 7, "dt_count": 1, "zb_rate": 15, "prev_lb_avg_pct": 2, "prev_lb_win_rate": 70}],
        "20261219",
    )
    market = observation["cycles"]["market"]
    assert market["phase"] == "主升"
    assert market["confirmed"] is False
    assert "主升需要至少连续两日同向证据" in market["unmet"]
    assert market["small_phase"] == "高潮"


def test_cycle_observation_keeps_old_and_new_theme_scopes_separate():
    observation = build_cycle_observation(
        [{"trade_date": "20261218", "emotion_score": 62, "emotion_phase": "主升发酵期", "max_height": 5, "lianban_count": 7, "dt_count": 0, "zb_rate": 10, "prev_lb_avg_pct": 2, "prev_lb_win_rate": 70},
         {"trade_date": "20261219", "emotion_score": 65, "emotion_phase": "主升发酵期", "max_height": 6, "lianban_count": 8, "dt_count": 0, "zb_rate": 8, "prev_lb_avg_pct": 3, "prev_lb_win_rate": 75}],
        "20261219",
        theme_rows=[
            {"concept_code": "OLD", "concept_name": "旧主线", "stage": "持续"},
            {"concept_code": "NEW", "concept_name": "新方向", "stage": "启动"},
        ],
    )
    assert observation["cycles"]["market"]["confirmed"] is True
    assert [row["concept_code"] for row in observation["cycles"]["old_cycle"]] == ["OLD"]
    assert [row["concept_code"] for row in observation["cycles"]["new_cycle_candidates"]] == ["NEW"]


def test_cycle_observation_marks_missing_evidence_pending():
    observation = build_cycle_observation(
        [{"trade_date": "20261219", "emotion_score": 50, "emotion_phase": "震荡分歧期"}],
        "20261219",
    )
    assert observation["status"] == "pending"
    assert "max_height" in observation["cycles"]["market"]["missing"]


def test_cycle_observation_reader_uses_target_date_without_future_backfill(tmp_path):
    history = tmp_path / "history.duckdb"
    conn = duckdb.connect(str(history))
    try:
        conn.execute("""
            CREATE TABLE hist_market_daily (
                trade_date VARCHAR, emotion_score DOUBLE, emotion_phase VARCHAR,
                max_height INTEGER, zt_count INTEGER, lianban_count INTEGER,
                dt_count INTEGER, zb_rate DOUBLE, prev_lb_avg_pct DOUBLE,
                prev_lb_win_rate DOUBLE, promo_lb_rate DOUBLE
            )
        """)
        conn.execute("INSERT INTO hist_market_daily VALUES ('20261218', 55, '震荡分歧期', 4, 20, 5, 2, 20, 1, 60, 30)")
        conn.execute("INSERT INTO hist_market_daily VALUES ('20261219', 64, '主升发酵期', 5, 25, 7, 1, 15, 2, 70, 40)")
    finally:
        conn.close()
    payload = load_cycle_observation_readonly("20261219", history)
    assert payload["status"] == "ready"
    assert payload["cycles"]["market"]["phase"] == "主升"
    assert payload["cycles"]["market"]["confirmed"] is False
    assert [row["trade_date"] for row in payload["rows"]] == ["20261218", "20261219"]


def test_theme_observation_keeps_active_outflow_and_marks_missing_funds():
    rows = build_theme_observation_rows(
        [
            {"concept_code": "A", "concept_name": "算力", "zt_count": 10, "lianban_count": 4,
             "max_height": 5, "member_count": 20, "avg_pct": 4.0, "rank_by_zt": 1,
             "funds_net": -2_000_000_000, "funds_source": "synthetic"},
            {"concept_code": "B", "concept_name": "机器人", "zt_count": 2, "lianban_count": 1,
             "max_height": 2, "member_count": 10, "rank_by_zt": 2},
        ],
        [{"wave_id": "wave-a", "concept_code": "A", "launch_date": "20261218", "end_date": "20261219", "status": "SUSTAINED"}],
        "20261219",
    )
    assert rows[0]["active"] is True
    assert rows[0]["funds"]["direction"] == "outflow"
    assert rows[0]["divergence"] is True
    assert rows[0]["stage"] == "持续"
    assert rows[1]["funds"]["status"] == "pending"
    assert rows[1]["missing"] == ["funds_net"]
    invalid = build_theme_observation_rows(
        [{"concept_code": "C", "concept_name": "无效样例", "zt_count": 1, "funds_net": "unknown"}], [], "20261219"
    )[0]
    assert invalid["funds"]["status"] == "pending"


def test_theme_observation_missing_history_is_explicit(tmp_path):
    payload = load_theme_observations_readonly("20261219", tmp_path / "missing.duckdb")
    assert payload["status"] == "missing"
    assert payload["reason"] == "history_snapshot_missing"


def test_theme_observation_reader_uses_duckdb_read_only(tmp_path):
    history = tmp_path / "history.duckdb"
    conn = duckdb.connect(str(history))
    try:
        conn.execute("""
            CREATE TABLE concept_daily (
                trade_date VARCHAR, concept_code VARCHAR, concept_name VARCHAR,
                member_count INTEGER, zt_count INTEGER, zt_20cm_count INTEGER,
                zt_10cm_count INTEGER, has_resonance INTEGER, lianban_count INTEGER,
                max_height INTEGER, zb_count INTEGER, zb_rate DOUBLE, avg_pct DOUBLE,
                up_ratio DOUBLE, total_amount DOUBLE, rank_by_zt INTEGER
            )
        """)
        conn.execute("CREATE TABLE theme_waves (wave_id VARCHAR, concept_code VARCHAR, concept_name VARCHAR, launch_date VARCHAR, end_date VARCHAR, status VARCHAR, duration_days INTEGER, sustained_3d INTEGER, launch_score DOUBLE, has_launch_resonance INTEGER, peak_zt_count INTEGER, peak_max_height INTEGER, divergence_dates_json VARCHAR)")
        conn.execute("INSERT INTO concept_daily VALUES ('20261219','A','算力',20,10,0,10,1,4,5,0,0,4.0,0.6,2000000000,1)")
        conn.execute("INSERT INTO theme_waves VALUES ('w1','A','算力','20261218','20261219','DIVERGENCE',2,1,1,1,10,5,'[]')")
    finally:
        conn.close()
    before = history.stat().st_mtime_ns
    payload = load_theme_observations_readonly("20261219", history)
    assert payload["status"] == "ready"
    assert payload["rows"][0]["stage"] == "分歧"
    assert history.stat().st_mtime_ns == before


def test_theme_observation_reader_does_not_fallback_to_previous_date(tmp_path):
    history = tmp_path / "history.duckdb"
    conn = duckdb.connect(str(history))
    try:
        conn.execute("CREATE TABLE concept_daily (trade_date VARCHAR, concept_code VARCHAR, concept_name VARCHAR, member_count INTEGER, zt_count INTEGER, zt_20cm_count INTEGER, zt_10cm_count INTEGER, has_resonance INTEGER, lianban_count INTEGER, max_height INTEGER, zb_count INTEGER, zb_rate DOUBLE, avg_pct DOUBLE, up_ratio DOUBLE, total_amount DOUBLE, rank_by_zt INTEGER)")
        conn.execute("INSERT INTO concept_daily VALUES ('20261218','A','旧日',20,10,0,10,1,4,5,0,0,4.0,0.6,2000000000,1)")
    finally:
        conn.close()
    payload = load_theme_observations_readonly("20261219", history)
    assert payload["status"] == "missing"
    assert payload["reason"] == "concept_sample_missing"


def test_anomaly_space_keeps_raw_distance_and_groups_untriggered_boards():
    payload = build_anomaly_space_rows(
        [
            {"code": "600001", "name": "甲", "lianban_count": 1, "dev_10d": 42.0, "dev_30d": 78.0,
             "close_distance_pct": 13.2, "close_pullback_pct": 1.1, "intraday_distance_pct": 15.5,
             "triggered_10d": False, "triggered_30d": False},
            {"code": "000002", "name": "乙", "lianban_count": 2, "dev_10d": 110.0, "dev_30d": 160.0,
             "close_distance_pct": -1.2, "triggered_10d": True, "triggered_30d": False},
        ],
        "20261219",
    )
    assert payload["status"] == "ready"
    assert payload["groups"]["first_board_untriggered"] == []  # no future path
    assert payload["rows"][0]["status"] == "pending"
    assert payload["groups"]["two_board_untriggered"] == []
    assert payload["rows"][0]["distance"]["intraday_pct"] == 15.5
    assert payload["rows"][1]["triggered_10d"] is True


def test_anomaly_space_pending_rows_are_not_untriggered_groups():
    payload = build_anomaly_space_rows(
        [{"code": "600003", "name": "缺证", "lianban_count": 1, "data_status": "pending"}],
        "20261219",
    )
    assert payload["rows"][0]["status"] == "pending"
    assert payload["groups"]["first_board_untriggered"] == []


def test_anomaly_space_maps_star_benchmark_before_shanghai_main_board():
    assert _benchmark_index_for_code("688001") == "sh000688"
    assert _benchmark_index_for_code("600001") == "sh000002"
    assert get_benchmark_for_code("300001")[2] == 20.0
    assert get_benchmark_for_code("688001")[2] == 20.0


def test_anomaly_space_reader_keeps_missing_target_date_pending(tmp_path):
    history = tmp_path / "history.duckdb"
    conn = duckdb.connect(str(history))
    try:
        conn.execute("CREATE TABLE daily_bars (trade_date VARCHAR, code VARCHAR, close DOUBLE, high DOUBLE, preclose DOUBLE, pct_chg DOUBLE)")
        conn.execute("CREATE TABLE index_daily_bars (trade_date VARCHAR, index_code VARCHAR, close DOUBLE)")
        conn.execute("INSERT INTO daily_bars VALUES ('20261218','600001',10,10.2,9.8,2.04)")
        conn.execute("INSERT INTO index_daily_bars VALUES ('20261218','sh000002',3000)")
    finally:
        conn.close()
    payload = load_anomaly_space_readonly(
        "20261219", [{"code": "600001", "name": "甲", "lianban_count": 1}], history,
    )
    assert len(payload["rows"]) == 1
    assert payload["rows"][0]["status"] == "pending"
    assert payload["rows"][0]["missing"]
    assert payload["groups"]["first_board_untriggered"] == []


def test_missing_sql_phase_cannot_confirm_market_even_with_other_evidence():
    day = "20261219"
    for phase in (None, "   "):
        market = build_cycle_observation([dict(
            trade_date=day, emotion_phase=phase, emotion_score=65, max_height=5, lianban_count=10,
            prev_lb_avg_pct=2, prev_lb_win_rate=50,
        )], day)["cycles"]["market"]
        assert market["status"] == "pending" and market["confirmed"] is False
        assert market["phase"] == "待核" and "emotion_phase" in market["missing"]

def test_relay_risk_is_independent_of_ladder_filters_and_preserves_nulls():
    data = _sample()
    data["prev_zt_pool"]["pct_chg"] = -8
    data["prev_zt_pool"]["_concept_list"] = [["甲题材", "乙题材"]]
    data["prev_zt_pool"]["turnover_rate"] = 6.2
    data["zb_pool"] = pd.DataFrame([{"code": "000001", "amount": 356000000}])
    data["dt_pool"] = pd.DataFrame([{"code": "000002", "seal_amount": None, "continuous_dt": 3,
                                    "open_count": 1, "last_seal_time": "14:30"}])
    relay = build_home_relay_payload(data, "20261219", industry="无匹配")["relay"]
    assert relay["ladder"] == []
    assert relay["funnel"][0]["promotion_rate"] == 0
    assert relay["risk"]["broken_high"][0]["concept_tags"] == ["甲题材", "乙题材"]
    assert relay["risk"]["broken_high"][0]["turnover_rate"] == 6.2
    assert relay["broken_summary"] == {"count": 1, "positive": 0, "down_8_or_more": 1}
    assert relay["risk"]["limit_up_failed"][0]["amount_yi"] == 3.56
    down = relay["risk"]["limit_down"][0]
    assert down["seal_yi"] is None and down["continuous_dt"] == 3 and down["open_count"] == 1
    assert "amount_yi" not in data["zb_pool"]


def test_relay_funnel_respects_missing_sample_and_zero_denominator():
    data = _sample()
    data["zt_pool"] = pd.DataFrame()
    data["tier_promotions"].loc[0, "from_count"] = 0
    tier = build_home_relay_payload(data, "20261219")["relay"]["funnel"][0]
    assert tier["promotion_rate"] is tier["avg_pct"] is tier["win_rate"] is None
    for field, value in (("yesterday_lianban", 1), ("today_promoted", None)):
        snapshot = _sample()
        snapshot["prev_zt_pool"][field] = value
        relay = build_home_relay_payload(snapshot, "20261219")["relay"]
        assert relay["funnel"] == [] and relay["risk"]["broken_high"] == []
        assert relay["broken_summary"] is None


def test_promoted_stock_details_are_whitelisted():
    data = _sample()
    data["tier_promotions"]["promoted_stocks"] = [[
        {"code": "600001", "name": "甲", "notes": "private"}, None, {"code": "not-a-code"},
    ]]
    stocks = build_home_relay_payload(data, "20261219")["relay"]["funnel"][0]["promoted_stocks"]
    assert len(stocks) == 1 and stocks[0]["code"] == "600001" and "notes" not in stocks[0]


def test_invalid_first_board_flag_does_not_clear_valid_broken_high():
    data = _sample()
    first = pd.DataFrame([{"code": "600002", "yesterday_lianban": 1, "today_promoted": 2}])
    data["prev_zt_pool"] = pd.concat([data["prev_zt_pool"], first], ignore_index=True)
    result = build_home_relay_payload(data, "20261219")
    assert result["home"]["prev_lb_sample_status"] == "ready"
    assert [row["code"] for row in result["relay"]["risk"]["broken_high"]] == ["600009"]
