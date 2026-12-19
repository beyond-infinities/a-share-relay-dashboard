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
    assert "000000" in draft.intraday["cached_codes"]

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
