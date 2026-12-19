from __future__ import annotations

import json

import pandas as pd

from src.experience_readonly import build_home_relay_payload, payload_json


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
    mismatch = build_home_relay_payload({"summary": {"trade_date": "20261218"}}, "20261219")
    assert mismatch["status"] == "missing"


def test_payload_json_is_canonical_and_stable():
    payload = build_home_relay_payload(_sample(), "20261219")
    text = payload_json(payload)
    assert text == payload_json(json.loads(text))
    assert '"kind":"home_relay_readonly"' in text
