"""Offline tests for the separate local post-close draft chain."""

import json
from pathlib import Path
import time

import pandas as pd
from dataclasses import replace

from src.review_draft import generate_review_draft, load_review_draft
from src.config import load_local_config


DAY = "20261210"


def _day_data(count: int = 12) -> dict:
    return {
        "summary": {
            "trade_date": DAY,
            "zt_count": count,
            "dt_count": 2,
            "lianban_count": 5,
            "max_height": 4,
            "prev_lb_sample_status": "ready",
        },
        "zt_pool": pd.DataFrame(
            {
                "code": [f"000{index:03d}" for index in range(count)],
                "lianban_count": list(range(count, 0, -1)),
                "seal_amount": [float(index) for index in range(count, 0, -1)],
            }
        ),
        "prev_zt_pool": pd.DataFrame({"code": ["000001"], "yesterday_lianban": [2]}),
        "tier_promotions": pd.DataFrame({"from_tier": [1], "promotion_rate": [50.0]}),
    }


def test_generate_is_separate_idempotent_and_limits_intraday(tmp_path):
    report = tmp_path / "review_reports" / f"{DAY}.json"
    report.parent.mkdir()
    report.write_text("CONFIRMED_REPORT", encoding="utf-8")
    cache = tmp_path / "review_intraday" / DAY / "000000.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({"schema_version": 1, "trade_date": DAY, "code": "000000", "bars": [["09:31"]]}), encoding="utf-8")

    result = generate_review_draft(DAY, _day_data(), data_dir=tmp_path)
    assert result.status == "created"
    draft_path = tmp_path / "review_reports" / f"{DAY}.draft.json"
    assert draft_path.is_file() and report.read_text(encoding="utf-8") == "CONFIRMED_REPORT"
    draft = load_review_draft(DAY, data_dir=tmp_path)
    assert draft.status == "ready"
    assert [key for key, _ in draft.sections] == ["market", "relay", "themes", "trades", "outlook"]
    assert draft.intraday["limit"] == 10
    assert len(draft.intraday["requested_codes"]) == 10
    assert len(draft.intraday["overflow_codes"]) == 2
    assert "000000" in draft.intraday["missing_codes"]  # a partial cache is not proof

    before = draft_path.stat().st_mtime_ns
    time.sleep(0.01)
    repeated = generate_review_draft(DAY, _day_data(), data_dir=tmp_path)
    assert repeated.status == "deduped"
    assert draft_path.stat().st_mtime_ns == before


def test_missing_data_generates_five_sections_with_explicit_gaps(tmp_path):
    result = generate_review_draft(DAY, {}, data_dir=tmp_path)
    assert result.status == "created"
    draft = load_review_draft(DAY, data_dir=tmp_path)
    assert draft.status == "ready"
    assert len(draft.sections) == 5
    assert any("缺少当日盘后汇总" in warning for warning in draft.warnings)
    assert "待核" in dict(draft.sections)["market"]


def test_missing_or_invalid_draft_is_read_only(tmp_path):
    assert load_review_draft(DAY, data_dir=tmp_path).status == "missing"
    assert not list(tmp_path.iterdir())
    folder = tmp_path / "review_reports"
    folder.mkdir()
    (folder / f"{DAY}.draft.json").write_text("{}", encoding="utf-8")
    assert load_review_draft(DAY, data_dir=tmp_path).status == "invalid"


def test_date_mismatch_and_forbidden_default_path_are_rejected(tmp_path, monkeypatch):
    mismatch = _day_data(1)
    mismatch["summary"] = {**mismatch["summary"], "trade_date": "20261211"}
    assert generate_review_draft(DAY, mismatch, data_dir=tmp_path).status == "date_mismatch"

    cfg = load_local_config(tmp_path / "missing.toml", base_dir=tmp_path)
    blocked = replace(cfg, data_dir=tmp_path / "private", forbidden_legacy_paths=("private",))
    monkeypatch.setattr("src.review_draft.load_local_config", lambda: blocked)
    assert generate_review_draft(DAY, _day_data(1)).status == "failed"
    assert not (tmp_path / "private" / "review_reports" / f"{DAY}.draft.json").exists()


def test_corrupt_trade_store_keeps_draft_pending(tmp_path):
    (tmp_path / "market.db").write_bytes(b"not-a-sqlite-database")
    result = generate_review_draft(DAY, _day_data(1), data_dir=tmp_path)
    assert result.status == "created"
    draft = load_review_draft(DAY, data_dir=tmp_path)
    assert any("成交库读取失败" in warning for warning in draft.warnings)


def test_late_execution_refreshes_only_selected_day_without_writing_ledger(tmp_path):
    import sqlite3
    db = tmp_path / "market.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE trade_executions (trade_date,trade_time,code,side,price,quantity,amount)")
    data = _day_data(55)
    data["zt_pool"]["daily_attribution"] = "算力"
    data["zt_pool"]["industry"] = "软件"
    assert generate_review_draft(DAY, data, data_dir=tmp_path).status == "created"
    sections = dict(load_review_draft(DAY, data_dir=tmp_path).sections)
    assert "算力 55 家" in sections["themes"] and "软件" in sections["themes"]
    assert "不能据此认定无交易" in sections["trades"]
    assert "昨日连板样本待核" in sections["relay"]
    conn.execute("INSERT INTO trade_executions VALUES ('20261209','10:00','600001','BUY',3,300,900)")
    conn.commit()
    assert generate_review_draft(DAY, data, data_dir=tmp_path).status == "deduped"
    conn.execute("INSERT INTO trade_executions VALUES (?, '10:00','600001','BUY',3,200,600)", (DAY,))
    conn.commit()
    conn.close()
    stamp = db.stat().st_mtime_ns
    assert generate_review_draft(DAY, data, data_dir=tmp_path).status == "updated"
    assert db.stat().st_mtime_ns == stamp
    assert "买入 200 股" in dict(load_review_draft(DAY, data_dir=tmp_path).sections)["trades"]
    data["zt_pool"].loc[54, "seal_amount"] += 1
    assert generate_review_draft(DAY, data, data_dir=tmp_path).status == "updated"


def test_failed_replace_and_invalid_existing_draft_preserve_original(tmp_path, monkeypatch):
    original = generate_review_draft(DAY, _day_data(3), data_dir=tmp_path)
    old = original.path.read_bytes()

    def deny(*_):
        raise PermissionError()

    monkeypatch.setattr(Path, "replace", deny)
    assert generate_review_draft(DAY, _day_data(1), data_dir=tmp_path).status == "failed"
    assert original.path.read_bytes() == old
    assert set(original.path.parent.iterdir()) == {
        original.path, original.path.with_name(original.path.name + ".sync.lock")
    }
    original.path.write_bytes(b"broken")
    assert generate_review_draft(DAY, {}, data_dir=tmp_path).status == "invalid_existing"
    assert original.path.read_bytes() == b"broken"
    assert generate_review_draft("29990101", {}, data_dir=tmp_path).status == "not_closed"


def test_draft_respects_late_and_corrected_labels_when_page_only_provides_pool(tmp_path):
    import sqlite3
    db = sqlite3.connect(tmp_path / "market.db")
    db.execute("CREATE TABLE zt_daily_attributions (trade_date,code,topic,user_correction,source_status)")
    db.executemany("INSERT INTO zt_daily_attributions VALUES (?,?,?,?,?)", [
        (DAY, "000001", "旧题材", "用户纠正", "available"),
        (DAY, "000002", "晚到消息", "", "late"),
        ("20261209", "000000", "跨日标签", "", "available"),
    ])
    db.commit()
    db.close()
    data = _day_data(3)
    data["zt_pool"]["daily_attribution"] = ["当日原因", "旧题材", "晚到消息"]
    assert generate_review_draft(DAY, data, data_dir=tmp_path).status == "created"
    themes = dict(load_review_draft(DAY, data_dir=tmp_path).sections)["themes"]
    assert "用户纠正" in themes and "当日原因" in themes
    assert all(word not in themes for word in ("跨日标签", "旧题材", "晚到消息"))
