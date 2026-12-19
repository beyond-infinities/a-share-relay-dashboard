"""Exercise workspace jobs with isolated stores and no external network."""

from contextlib import closing
from dataclasses import replace
import json
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from src import experience_sync as sync, sync_jobs
from src.config import load_local_config
from src.db import init_db
from src.experience_workspace import Workspace, WorkspaceError
from src.job_logger import JobLogRecord, persist_job_log

FILTER = {"kind": "", "status": "", "limit": 20}


@pytest.fixture()
def api(tmp_path):
    cfg = replace(load_local_config(), data_dir=tmp_path, log_dir=tmp_path / "logs", webhook_url="private",
                  market_db_path=tmp_path / "market.db", history_db_path=tmp_path / "history.duckdb")
    return Workspace(cfg.market_db_path, cfg.history_db_path, cfg)


def test_empty_and_legacy_reads_are_side_effect_free(api):
    for i in (0, 1):
        assert len(api.request("sync-info", {})["data"]["packs"]) == 3
        assert not api.request("sync-current", {})["data"]["latest"]
        assert not api.request("sync-history", FILTER)["data"]
        assert not api.request("usage", dict(days=30))["data"]["total"]
        assert not api.request("usage-view", dict(page="library"))["data"]["recorded"]
        assert api.market.exists() == bool(i) and not api.history.exists()
        with closing(sqlite3.connect(api.market)) as conn:
            assert conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == i
            conn.execute("CREATE TABLE IF NOT EXISTS legacy(n)")


def test_usage_confirmation_and_scope(api):
    init_db(api.market)
    with closing(sqlite3.connect(api.market)) as conn, conn:
        conn.execute("CREATE TABLE sentinel(n)")
        conn.execute("INSERT INTO sentinel VALUES(1)")
        conn.execute("INSERT INTO ui_usage_events(event_time,event_date,page_name,action_name) "
                     "VALUES('old','2000-01-01','old','page_view')")
    api.request("usage-view", {"page": "strategy"})
    for _ in range(3):
        api.request("sync-current", {})
    usage = api.request("usage", dict(days=7))["data"]
    assert usage["total"] == usage["pages"][0]["views"] == 1 and "private" not in json.dumps(usage)
    with pytest.raises(WorkspaceError):
        api.request("usage-clear", {"confirm": 1})
    assert api.request("usage-clear", {"confirm": True})["data"]["count"] == 2
    with closing(sqlite3.connect(api.market)) as conn:
        assert conn.execute("SELECT n FROM sentinel").fetchone()[0] == 1


def test_presets_and_strict_inputs(api, monkeypatch):
    calls = []
    def fake(title, o, **kw):
        calls.append((o, kw))
        return True, SimpleNamespace(job_id="aaaabbbbcc")
    monkeypatch.setattr(api.jobs, "submit_pipeline", fake)
    info = api.request("sync-info", {})["data"]
    daily = info["presets"]["daily"]
    for task in ["daily", "evening", "deep", *(p["key"] for p in info["packs"])]:
        api.request("sync-launch", dict(task=task, direct=False))
    assert calls[0][0] == sync.quick_sync_options() and not calls[0][1]["bypass_proxy"]
    assert calls[2][0].days_5m == 90 and calls[1][0].wave_incremental_days == 30
    for patch in [{"sync_eod": 1}, {"eod_days": 21}, {"concept_workers": 10}, {"history_mode": "other"},
                  {"sync_eod": False, "sync_concepts": False, "refresh_trades": False, "history_mode": "none"}]:
        with pytest.raises(WorkspaceError):
            api.request("sync-launch", dict(task="custom", direct=True, options={**daily, **patch}))
    with pytest.raises(WorkspaceError):
        api.request("sync-launch", dict(task="minutes", direct=True, days=90))
    monkeypatch.setattr(sync, "_ready", lambda api: SimpleNamespace(metrics=SimpleNamespace(active_concepts=5)))
    api.request("sync-launch", dict(task="minutes", direct=True, days=90))
    assert calls[-1][0].sync_5m and calls[-1][0].wave_incremental_days == 90


def finished(api):
    for _ in range(200):
        job = api.request("sync-current", {})["data"]["latest"]
        if job and job["status"] != "running":
            return job
        time.sleep(.05)
    pytest.fail("background worker timeout")


def test_concurrency_and_failed_day(api, monkeypatch):
    event = threading.Event()
    def no_day(dates, **kw):
        assert kw["db_path"] == api.market and not kw["refresh_trades"]
        event.wait(5)
        return SimpleNamespace(synced_dates=[], warnings=["private"])
    monkeypatch.setattr(sync, "sync_trade_dates", no_day)
    args = dict(task="day", direct=False, date="20261012")
    launched = api.request("sync-launch", args)["data"]
    try:
        with pytest.raises(WorkspaceError):
            api.request("sync-launch", args)
        with pytest.raises(WorkspaceError):
            Workspace(api.market, api.history, api.config).request("sync-launch", args)
    finally:
        event.set()
    result = finished(api)
    assert result["id"] == launched["job"] and result["status"] == "failed" and result["warnings"] == 1
    logs = api.request("sync-history", dict(FILTER, status="failed"))["data"]
    assert logs[0]["errors"] == 1 and "private" not in json.dumps([logs, result])


def test_audit_failure_and_explicit_pair(api, monkeypatch):
    pairs = []
    monkeypatch.setattr(sync, "refresh_trade_round_trips", lambda **kw: pairs.append(kw) or 2)
    monkeypatch.setattr(sync_jobs, "persist_job_log", lambda *a, **kw: 1 / 0)
    api.request("sync-launch", dict(task="attribution", direct=True))
    assert finished(api)["audit_failed"]
    assert pairs == [dict(db_path=api.market, history_db_path=api.history)]


def test_historical_export_does_not_expose_free_text(api):
    secret = "private"
    rec = JobLogRecord("aaaabbbbcc", secret, "completed", "2026-01-01 11:12:13", warnings=[secret],
                       logs=[secret], errors=[secret], trigger_source=secret, params={"url": secret},
                       steps=[dict(stage=secret, ok=True, summary=secret, warnings=[secret])],
                       db_delta={"changes": {"market_days": {"label": secret, "after": secret, "before": 2}}})
    persist_job_log(rec, db_path=api.market, log_dir=api.config.log_dir)
    logs = api.request("sync-history", FILTER)["data"]
    assert logs[0]["warnings"] == 1 and secret not in json.dumps(logs)
    assert api.request("sync-current", {})["data"]["latest"] is None


def test_partial_refresh_retains_market_receipt(api, monkeypatch):
    monkeypatch.setattr(sync, "sync_trade_dates", lambda dates, **kw:
                        SimpleNamespace(synced_dates=dates, warnings=["private"]))
    monkeypatch.setattr(sync, "refresh_trade_round_trips", lambda **kw: 1 / 0)
    api.request("sync-launch", dict(task="day", date="20261012", direct=True))
    current = finished(api)
    for j in (current, api.request("sync-history", FILTER)["data"][0]):
        assert j["status"] == "failed" and j["warnings"] == 1
        assert j["steps"][0]["ok"] and j["steps"][0]["dates"] == ["20261012"]
        assert not j["steps"][1]["ok"]


def test_partial_log_does_not_break_adjacent_history(api):
    for i in range(3):
        rec = JobLogRecord(f"abcdef123{i}", "title", "completed", "2026-01-01 11:12:13",
                           steps=[dict(stage="2. 日线", ok=True, summary="跳过最新 0 只", metrics={"bars_written": 10}),
                                  dict(stage="3. F10", ok=True, summary="命中缓存跳过 0 只", metrics={"f10_new_stocks": 1})])
        persist_job_log(rec, db_path=api.market, log_dir=api.config.log_dir)
    with closing(sqlite3.connect(api.market)) as conn, conn:
        conn.execute("UPDATE sync_job_logs SET steps_json='[private' WHERE job_id='abcdef1231'")
    logs = api.request("sync-history", FILTER)["data"]
    assert [j["partial"] for j in logs] == [False, True, False] and "private" not in json.dumps(logs)
    assert all(not s["skipped"] for j in logs for s in j["steps"])


def test_intraday_and_no_trips_are_skipped_and_failure_wins(api):
    rec = JobLogRecord("abcdef1230", "test", "failed", "2026-01-01 11:12:13",
                       steps=[dict(stage="2. 日线", ok=True, metrics=dict(history_mode="today_tx", bars_written=0)),
                              dict(stage="5. 归因", ok=True, metrics=dict(trips_refreshed=0)),
                              dict(stage="2. 日线", ok=False, metrics=dict(history_mode="today_tx", bars_written=0))])
    persist_job_log(rec, db_path=api.market, log_dir=api.config.log_dir)
    steps = api.request("sync-history", FILTER)["data"][0]["steps"]
    assert [s["skipped"] for s in steps] == [True, True, False]
