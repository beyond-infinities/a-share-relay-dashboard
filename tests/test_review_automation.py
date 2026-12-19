from dataclasses import replace
from datetime import datetime
import json
import sqlite3

import pytest

from src import review_automation as auto
from src.config import load_local_config
from src.review_draft import generate_review_draft, load_review_draft
from src.review_schedule import CST, STAGES, due_dates
from src.sync_jobs import _lock_stores

FRI, MON, TUE = "20240105", "20240108", "20240109"
NOW = datetime(2024, 1, 8, 15, 35, tzinfo=CST)


def receipt(day):
    return dict(target_date=day, job_id="job" + day, job_status="completed", missing=[], warnings=[],
                steps=[dict(stage=key, ok=True) for key in STAGES])


@pytest.fixture()
def offline(tmp_path, monkeypatch):
    cfg = replace(load_local_config(), data_dir=tmp_path, market_db_path=tmp_path / "market.db",
                  history_db_path=tmp_path / "history.duckdb", log_dir=tmp_path / "logs")
    with sqlite3.connect(cfg.market_db_path) as db:
        db.execute("create table daily_summary (trade_date, notes)")
        db.execute("insert into daily_summary values ('20240105', 'private'), ('20240108', '')")
    monkeypatch.setattr(auto, "read_target_evidence", lambda day, *_: dict(
        eod=dict(date=day, snapshot=True, sh_index=True, missing_benchmarks=[]),
        history=dict(date=day, covered=True), concepts=dict(date=day, daily_rows=1)))
    calls = []
    monkeypatch.setattr(auto, "get_trade_calendar", lambda bypass: [FRI, MON, TUE])
    monkeypatch.setattr(auto, "sync_day", lambda cfg, day: calls.append(day) or receipt(day))
    return cfg, calls


def test_closed_only_gaps_and_calendar_edges():
    assert due_dates(FRI, [FRI, MON], NOW.replace(minute=34)) == [FRI]
    assert due_dates(FRI, [FRI, MON], NOW) == [FRI, MON]
    for calendar in ([], [FRI], [MON, TUE], [FRI, MON, MON], [FRI, "20240199"]):
        with pytest.raises(ValueError):
            due_dates(FRI, calendar, NOW)


def test_catch_up_serially_preserves_reports_and_deduplicates(offline):
    cfg, calls = offline
    reports = cfg.data_dir / "review_reports"
    reports.mkdir()
    original = reports / (FRI + ".json")
    original.write_text("confirmed", encoding="utf8")
    assert [r["state"] for r in auto.run(cfg, FRI, NOW)] == ["drafted", "drafted"]
    current = load_review_draft(FRI, config=cfg)
    assert len(current.sections) == 5 and "未核对" in dict(current.sections)["trades"]
    assert [r["state"] for r in auto.run(cfg, FRI, NOW)] == ["skipped", "skipped"]
    assert original.read_text("utf8") == "confirmed" and calls == [FRI, MON]
    assert "private" not in (reports / (FRI + ".automation.json")).read_text("utf8")


@pytest.mark.parametrize("case", ["wrong_day", "missing", "audit", "crash", "wrong_job", "busy"])
def test_uncertain_sync_requires_scoped_retry(offline, monkeypatch, case):
    cfg, calls = offline

    def bad(config, day):
        calls.append(day)
        if case == "crash":
            raise RuntimeError("private")
        patch = {"wrong_day": dict(target_date=FRI), "missing": dict(missing=["daily_summary"]),
                 "audit": dict(warnings=["audit_failed"]), "wrong_job": dict(job_id=""),
                 "busy": dict(job_status="not_started")}
        return dict(receipt(day), **patch[case])

    with monkeypatch.context() as local:
        local.setattr(auto, "sync_day", bad)
        assert "private" not in json.dumps(auto.run(cfg, MON, NOW))
    assert auto.run(cfg, MON, NOW)[0]["state"] == "check_sync"
    assert load_review_draft(MON, config=cfg).status == "missing"
    assert auto.run(cfg, FRI, NOW, retry=MON)[0]["state"] == "drafted"
    assert calls == [MON, MON]


def test_synced_resume_without_repeating_sync(offline, monkeypatch):
    cfg, calls = offline
    with monkeypatch.context() as local:
        local.setattr(auto, "load_day_data_readonly", lambda *args: {"summary": {"trade_date": FRI}})
        assert auto.run(cfg, MON, NOW)[0]["state"] == "check_snapshot"
    with monkeypatch.context() as local:
        local.setattr(auto, "read_target_evidence", lambda *args: dict(eod={}, history={}, concepts={}))
        row = auto.run(cfg, MON, NOW)[0]
        assert row["state"] == "check_snapshot" and "daily_bars" in row["issues"]
    with _lock_stores(cfg.data_dir / "review_reports" / (MON + ".draft.json")):
        assert auto.run(cfg, MON, NOW)[0]["state"] == "check_draft"
        assert generate_review_draft(MON, {}, config=cfg).status == "failed"
    assert auto.run(cfg, MON, NOW)[0]["state"] == "drafted" and calls == [MON]


def test_attribution_failure_reported_but_market_draft_continues(offline, monkeypatch):
    cfg, _ = offline
    partial = dict(receipt(MON), job_status="failed", warnings=["attribution_failed"])
    partial["steps"][-1]["ok"] = False
    monkeypatch.setattr(auto, "sync_day", lambda *args: partial)
    row = auto.run(cfg, MON, NOW)[0]
    assert row["state"] == "drafted" and row["issues"] == ["attribution_failed"]
    monkeypatch.setattr(auto, "sync_day", lambda *args: dict(receipt(MON), job_id="recovered"))
    assert auto.run(cfg, MON, NOW)[0]["state"] == "skipped"
    again = auto.run(cfg, MON, NOW, retry=MON)[0]
    assert again["state"] == "drafted" and not again["issues"]
    path = cfg.data_dir / "review_reports" / (MON + ".automation.json")
    assert json.loads(path.read_bytes())["prior_jobs"] == ["job" + MON]


def test_lock_and_corrupt_checkpoint(offline):
    cfg, calls = offline
    with _lock_stores(cfg.data_dir / "review_reports" / "automation"):
        with pytest.raises(OSError):
            auto.run(cfg, FRI, NOW)
    path = cfg.data_dir / "review_reports" / (FRI + ".automation.json")
    path.write_bytes(b"{}")
    assert auto.run(cfg, FRI, NOW)[0]["state"] == "unverified"
    assert path.read_bytes() == b"{}" and not calls
