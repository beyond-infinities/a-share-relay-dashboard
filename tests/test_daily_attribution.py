"""D16 daily attribution evidence, correction, and rerun contract tests."""

from pathlib import Path

import pandas as pd

from src.db import init_db, save_day_snapshot
from src.experience_readonly import build_home_relay_payload, load_day_data_readonly
from src.storage.sqlite_market import (
    load_daily_attributions,
    record_daily_attribution_correction,
    save_daily_attributions,
)


def _snapshot(db: Path, reason: str = "算力扩散、液冷服务器") -> None:
    save_day_snapshot(
        "20261219",
        {"zt_count": 1, "lianban_count": 1, "max_height": 3, "synced_at": ""},
        pd.DataFrame(
            [
                {
                    "code": "600001",
                    "name": "甲公司",
                    "industry": "软件",
                    "lianban_count": 3,
                    "daily_attribution": reason,
                }
            ]
        ),
        pd.DataFrame(),
        pd.DataFrame(),
        pd.DataFrame(),
        pd.DataFrame(),
        db_path=db,
    )


def test_source_records_are_many_to_many_and_correction_survives_rerun(tmp_path: Path):
    db = tmp_path / "market.db"
    init_db(db)
    _snapshot(db)
    rows = load_daily_attributions("20261219", db)
    assert list(rows["topic"]) == ["算力扩散", "液冷服务器"]
    assert set(rows["source_status"]) == {"available"}

    record_daily_attribution_correction("20261219", "600001", "算力扩散", "AI服务器", db_path=db)
    _snapshot(db, "算力扩散、液冷服务器")
    rows = load_daily_attributions("20261219", db)
    corrected = rows.loc[rows["topic"] == "算力扩散"].iloc[0]
    assert corrected["user_correction"] == "AI服务器"
    assert len(corrected["correction_history_json"]) > 2
    assert rows.loc[rows["topic"] == "液冷服务器", "user_correction"].iloc[0] == ""

    data = load_day_data_readonly("20261219", db)
    payload = build_home_relay_payload(data, "20261219")
    row = payload["relay"]["ladder"][0]
    assert row["daily_attribution"] == ["AI服务器", "液冷服务器"]
    assert row["daily_attribution_evidence"][0]["user_correction"] == "AI服务器"


def test_missing_source_is_pending_and_raw_field_is_not_invented(tmp_path: Path):
    db = tmp_path / "market.db"
    init_db(db)
    _snapshot(db, "")
    data = load_day_data_readonly("20261219", db)
    payload = build_home_relay_payload(data, "20261219")
    row = payload["relay"]["ladder"][0]
    assert row["daily_attribution"] == []
    assert row["daily_attribution_evidence"][0]["source_status"] == "missing"
    assert row["daily_attribution_evidence"][0]["raw_reason"] == ""


def test_explicit_ai_record_is_preserved_when_raw_sync_repeats(tmp_path: Path):
    db = tmp_path / "market.db"
    init_db(db)
    save_daily_attributions(
        [
            {
                "trade_date": "20261219",
                "code": "600001",
                "topic": "机器人",
                "raw_reason": "机器人",
                "source_name": "公开消息",
                "source_time": "09:20",
                "source_status": "available",
                "ai_judgment": "同日初判",
            }
        ],
        db,
    )
    _snapshot(db, "算力扩散")
    rows = load_daily_attributions("20261219", db)
    ai_row = rows.loc[rows["topic"] == "机器人"].iloc[0]
    assert ai_row["ai_judgment"] == "同日初判"


def test_late_message_is_kept_as_evidence_but_not_used_as_same_day_label(tmp_path: Path):
    db = tmp_path / "market.db"
    init_db(db)
    _snapshot(db, "")
    save_daily_attributions(
        [
            {
                "trade_date": "20261219",
                "code": "600001",
                "topic": "晚间消息题材",
                "raw_reason": "晚间消息题材",
                "source_name": "公开消息",
                "source_time": "15:10",
                "limit_up_time": "09:35",
                "source_status": "available",
                "ai_judgment": "不得倒推",
            }
        ],
        db,
    )
    data = load_day_data_readonly("20261219", db)
    payload = build_home_relay_payload(data, "20261219")
    row = payload["relay"]["ladder"][0]
    evidence = next(item for item in row["daily_attribution_evidence"] if item["topic"] == "晚间消息题材")
    assert row["daily_attribution"] == []
    assert evidence["source_status"] == "late"
    record_daily_attribution_correction("20261219", "600001", "晚间消息题材", "用户修正", db_path=db)
    refreshed = build_home_relay_payload(load_day_data_readonly("20261219", db), "20261219")
    refreshed_row = refreshed["relay"]["ladder"][0]
    late_evidence = next(item for item in refreshed_row["daily_attribution_evidence"] if item["topic"] == "晚间消息题材")
    assert refreshed_row["daily_attribution"] == []
    assert late_evidence["user_correction"] == "用户修正"
