"""Date-bound recovery through the public workspace, isolated from live stores."""
from contextlib import closing
from dataclasses import replace
import sqlite3

import pytest

from src import experience_sync as sync
from src.config import load_local_config
from src.db import init_db
from src.experience_workspace import Workspace, WorkspaceError
from src.history_store import get_history_connection, init_history_db


@pytest.fixture
def api(tmp_path):
    cfg = replace(load_local_config(), data_dir=tmp_path, log_dir=tmp_path / "logs",
                  market_db_path=tmp_path / "market.db", history_db_path=tmp_path / "history.duckdb")
    return Workspace(cfg.market_db_path, cfg.history_db_path, cfg)


def test_daily_intraday_guard_never_submits(api, monkeypatch):
    monkeypatch.setattr(api.jobs, "submit_pipeline", lambda *a, **kw: pytest.fail("queued before close"))
    monkeypatch.setattr(sync, "sync_clock", lambda: {"today": "20260610", "daily_ready": False}, raising=False)
    with pytest.raises(WorkspaceError) as err:
        api.request("sync-launch", {"task": "daily", "direct": True})
    assert err.value.code == "daily_unavailable"
    assert not api.market.exists() and not api.history.exists()


def test_bad_range_does_not_create_a_store(api):
    with pytest.raises(WorkspaceError) as err:
        api.request("sync-backfill-plan", {"start": "20260699", "end": "20260609", "direct": True})
    assert err.value.code == "backfill_range"
    assert not api.market.exists() and not api.history.exists()


@pytest.fixture
def sample(api, monkeypatch):
    from contextlib import nullcontext
    from tests.test_sync_integrity import Source
    from src import history_backfill as bf, history_sync as history
    source = Source()
    days = [d.replace("-", "") for d in source.days]
    init_db(api.market)
    init_history_db(api.history)
    monkeypatch.setattr(bf, "sync_clock", lambda: dict(earliest="20261120", upper="20261218"))
    monkeypatch.setattr(bf, "get_trade_calendar", lambda direct: days)
    for module in (history, bf):
        monkeypatch.setattr(module, "baostock_session", lambda **kw: nullcontext(source))
    return source, days, dict(start=days[0], end=days[-1], direct=True)


def test_preview_is_read_only_and_job_runs_daily_before_snapshot(api, sample, monkeypatch):
    from src import history_backfill as bf
    from src.sync import SyncResult
    from tests.test_experience_sync import finished
    source, days, args = sample
    with closing(sqlite3.connect(api.market)) as db, db:
        db.execute("INSERT INTO daily_summary(trade_date,sh_index_close,synced_at,notes) VALUES (?,3000,'s','keep')",
                   [days[0]])
    def snapshot(dates, **kwargs):
        assert dates == days[1:] and kwargs["missing_only"] and not kwargs["refresh_trades"]
        assert not bf._rollup_gaps(api.history, days)
        with closing(sqlite3.connect(api.market)) as db, db:
            db.executemany("INSERT INTO daily_summary(trade_date,sh_index_close,synced_at) VALUES (?,3001,'s')",
                           [(d,) for d in dates])
        return SyncResult(synced_dates=dates)
    monkeypatch.setattr(bf, "sync_trade_dates", snapshot)
    info = api.request("sync-backfill-plan", args)["data"]
    assert info["dates"] == days and info["snapshots"] == days[1:]
    assert list(info["daily"].values()) == [1, 1, 2, 2, 2] and not source.requests
    with get_history_connection(api.history, read_only=True) as db:
        assert db.execute("SELECT count(*) FROM stock_meta").fetchone() == (0,)
    launch = dict(args, task="backfill", revision=info["revision"])
    for patch in [{"sync_5m": True}, {"force": True}, {"revision": ""}, {"direct": 1},
                  {"revision": "a"*64}, {"direct": False}]:
        with pytest.raises(WorkspaceError):
            api.request("sync-launch", {**launch, **patch})
    api.request("sync-launch", launch)
    job = finished(api)
    assert job["status"] == "completed", job
    assert job["steps"][-1]["dates"] == days[1:]
    records = api.request("sync-history", {"kind":"pipeline", "status":"", "limit":20})["data"]
    assert records[0]["title"] == job["title"] == "历史数据回补 · 20261211 至 20261218"
    assert len(source.requests) == 2
    again = api.request("sync-backfill-plan", args)["data"]
    assert not any(again["daily"].values()) and not again["snapshots"] and not again["rollups"]
    with pytest.raises(WorkspaceError):
        api.request("sync-launch", dict(launch, revision=again["revision"]))
    with closing(sqlite3.connect(api.market)) as db:
        assert db.execute("SELECT notes FROM daily_summary WHERE trade_date=?", [days[0]]).fetchone() == ("keep",)


def test_late_change_and_calendar_disagreement_block_writes(api, sample, monkeypatch):
    from src import history_backfill as bf
    from tests.test_experience_sync import finished
    source, days, args = sample
    info = api.request("sync-backfill-plan", args)["data"]
    with closing(sqlite3.connect(api.market)) as db, db:
        db.execute("INSERT INTO daily_summary(trade_date,synced_at,notes) VALUES (?,'s','retain')", [days[0]])
    api.request("sync-launch", dict(args, task="backfill", revision=info["revision"]))
    result = finished(api)
    assert result["status"] == "failed" and result["steps"][0]["issue"] == "backfill_changed"
    assert not source.requests
    assert api.request("sync-backfill-plan", args)["data"]["protected"] == days[:1]
    monkeypatch.setattr(bf, "get_trade_calendar", lambda direct: days[:2] + days[3:])
    with pytest.raises(WorkspaceError) as err:
        api.request("sync-backfill-plan", args)
    assert err.value.code == "backfill_calendar"


@pytest.mark.parametrize("when,allowed,upper", [
    ("2026-12-18 09:29", False, "20261217"),
    ("2026-12-18 14:59", False, "20261217"),
    ("2026-12-18 15:00", True, "20261218"),
    ("2026-12-19 15:00", False, "20261219"),
])
def test_shanghai_cutoff(monkeypatch, when, allowed, upper):
    from src import history_backfill as bf
    from datetime import datetime, timedelta
    class Shanghai(datetime):
        @classmethod
        def now(cls, tz):
            assert tz.utcoffset(None) == timedelta(hours=8)
            return cls.fromisoformat(when).replace(tzinfo=tz)
    monkeypatch.setattr(bf, "datetime", Shanghai)
    clock = bf.sync_clock()
    assert clock["daily_ready"] is allowed and clock["upper"] == upper and clock["refresh_in"] > 0
    for pair in [("20261218", "20261217"), ("20261217", "20261220"), ("20260101", upper)]:
        with pytest.raises(WorkspaceError):
            bf.validate_range(*pair)


def test_pool_count_conflict_and_orphan_are_protected(api, sample):
    _, days, args = sample
    with closing(sqlite3.connect(api.market)) as db, db:
        db.execute("INSERT INTO daily_summary(trade_date,sh_index_close,zt_count,synced_at) VALUES (?,100,1,'s')",
                   [days[0]])
        db.execute("INSERT INTO zt_pool(trade_date,code,name) VALUES (?,'000001','示例')", [days[1]])
    plan = api.request("sync-backfill-plan", args)["data"]
    assert plan["protected"] == days[:2] and plan["snapshots"] == days[2:]


def test_partial_source_cannot_jump_checkpoint_or_submit_snapshots(api, sample, monkeypatch):
    from src import history_backfill as bf
    from tests.test_experience_sync import finished
    source, days, args = sample
    fetch = source.query_history_k_data_plus
    def omit_first(code, *a, **kw):
        result = fetch(code, *a, **kw)
        if code == source.codes[0]:
            result.rows.pop(0)
        return result
    monkeypatch.setattr(source, "query_history_k_data_plus", omit_first)
    monkeypatch.setattr(bf, "sync_trade_dates", lambda *a, **kw: pytest.fail("must block snapshots"))
    with get_history_connection(api.history) as db:
        db.execute("INSERT INTO sync_checkpoint VALUES ('000001','20261210',1,'2026-12-10 00:00:00')")
    info = api.request("sync-backfill-plan", args)["data"]
    api.request("sync-launch", dict(args, task="backfill", revision=info["revision"]))
    job = finished(api)
    assert job["status"] == "failed" and job["steps"][0]["missing"] == days[:1]
    with get_history_connection(api.history, read_only=True) as db:
        assert db.execute("SELECT last_synced_date FROM sync_checkpoint").fetchall() == [("20261210",)]
        assert db.execute("SELECT min(trade_date) FROM daily_bars").fetchone()[0] == days[1]
    assert list(api.request("sync-backfill-plan", args)["data"]["daily"].values()) == [1, 0, 0, 0, 0]


def test_one_missing_rollup_preserves_other_days_and_labels(api, sample, monkeypatch):
    from src import history_sync as history
    from tests.test_experience_sync import finished
    source, days, args = sample
    assert not history.sync_baostock_history(start_date=days[0], end_date=days[-1],
                                              db_path=api.history, market_db_path=api.market).errors
    source.requests.clear()
    with closing(sqlite3.connect(api.market)) as db, db:
        db.executemany("INSERT INTO daily_summary(trade_date,sh_index_close,synced_at) VALUES (?,100,'s')",
                       [(d,) for d in days])
    with get_history_connection(api.history) as db:
        db.execute("DELETE FROM hist_industry_daily WHERE trade_date=?", [days[2]])
        db.execute("UPDATE daily_bars SET lianban_count=123 WHERE trade_date=?", [days[-1]])
        db.execute("UPDATE hist_market_daily SET max_height=111 WHERE trade_date=?", [days[0]])
    info = api.request("sync-backfill-plan", args)["data"]
    assert info["rollups"] == [days[2]] and not any(info["daily"].values())
    api.request("sync-launch", dict(args, task="backfill", revision=info["revision"]))
    assert finished(api)["status"] == "completed" and not source.requests
    with get_history_connection(api.history, read_only=True) as db:
        assert db.execute("SELECT min(lianban_count) FROM daily_bars WHERE trade_date=?", [days[-1]]).fetchone()[0] == 123
        assert db.execute("SELECT max_height FROM hist_market_daily WHERE trade_date=?", [days[0]]).fetchone()[0] == 111
        assert db.execute("SELECT count(*) FROM hist_industry_daily WHERE trade_date=?", [days[2]]).fetchone()[0] > 0


def test_concept_days_use_existing_members_without_reclassification(api, sample):
    from src import history_sync as history
    from src.history_store import upsert_concept_members
    from src.concept_sync import backfill_concept_daily
    source, days, args = sample
    upsert_concept_members("CUSTOM_EXAMPLE", "示例", ["000001","000002"], db_path=api.history)
    assert not history.sync_baostock_history(start_date=days[0],end_date=days[-1],
                                             db_path=api.history,market_db_path=api.market).errors
    assert backfill_concept_daily(api.history, days[1:3]) == days[1:3]
    with get_history_connection(api.history) as db:
        db.execute("UPDATE concept_daily SET rank_by_zt=23 WHERE trade_date=?", [days[1]])
    assert backfill_concept_daily(api.history, days[1:4]) == days[3:4]
    with get_history_connection(api.history,read_only=True) as db:
        assert db.execute("SELECT trade_date,rank_by_zt FROM concept_daily ORDER BY 1").fetchall() == [
            (days[1],23), (days[2],1), (days[3],1)]
        assert db.execute("SELECT is_noise FROM concept_meta").fetchone() == (0,)


def test_resume_rebuilds_later_days_after_price_commit_without_replacing_directory(api, sample, monkeypatch):
    from src import history_sync as history, history_backfill as bf
    from src.history_store import upsert_stock_meta
    from tests.test_experience_sync import finished
    import pandas as pd
    source, days, args = sample
    meta = pd.DataFrame([dict(code="000001",bs_code="sz.000001",name="已核对",industry="现有",
                              board="MAIN",limit_pct=10)])
    upsert_stock_meta(meta, db_path=api.history, roster_date="20261219")
    def broken(**kw):
        raise RuntimeError("interruption before aggregation")
    with monkeypatch.context() as patch:
        patch.setattr(history, "rebuild_historical_emotion", broken)
        plan = api.request("sync-backfill-plan", args)["data"]
        api.request("sync-launch", dict(args,task="backfill",revision=plan["revision"]))
        assert finished(api)["status"] == "failed"
    with get_history_connection(api.history, read_only=True) as db:
        assert db.execute("SELECT name FROM stock_meta WHERE code='000001'").fetchone()[0] == "已核对"
        assert db.execute("SELECT count(*) FROM derived_refresh_state WHERE stage LIKE 'backfill:%'").fetchone()[0]
    # Simulate a later market summary whose turnover is still correct but promotion counts are stale.
    assert history.rebuild_historical_emotion(api.history)
    with get_history_connection(api.history) as db:
        db.execute("UPDATE hist_market_daily SET max_height=99 WHERE trade_date=?", [days[-1]])
    with closing(sqlite3.connect(api.market)) as db, db:
        db.executemany("INSERT INTO daily_summary(trade_date,sh_index_close,synced_at) VALUES (?,100,'s')",
                       [(d,) for d in days])
    # A narrower retry must still disclose and recover the subsequent summaries.
    from tests.test_sync_integrity import Cursor
    monkeypatch.setattr(source, "query_all_stock", lambda day: Cursor("code,code_name", [[c, c] for c in source.codes]))
    retry = dict(args, end=days[2])
    assert not bf._rollup_gaps(api.history,days)
    renewed = api.request("sync-backfill-plan", retry)["data"]
    assert not any(renewed["daily"].values()) and renewed["rollups"] == days
    api.request("sync-launch", dict(retry,task="backfill",revision=renewed["revision"]))
    assert finished(api)["status"] == "completed"
    with get_history_connection(api.history,read_only=True) as db:
        assert db.execute("SELECT max_height FROM hist_market_daily WHERE trade_date=?", [days[-1]]).fetchone()[0] != 99
        assert not db.execute("SELECT count(*) FROM derived_refresh_state WHERE stage LIKE 'backfill:%'").fetchone()[0]


def test_missing_only_stops_on_save_error_without_losing_receipt_or_refreshing_trades(api, monkeypatch):
    from src import sync as eod
    from unittest.mock import Mock
    import pandas as pd
    days = ["20261214", "20261215", "20261216"]
    init_db(api.market)
    monkeypatch.setattr(eod, "fetch_index_series", lambda **kw: {d:{"sh_index_close":3001} for d in days})
    monkeypatch.setattr(eod, "fetch_day_pools", lambda *a, **kw: (
        {p:pd.DataFrame() for p in ("zt_pool","dt_pool","prev_zt_pool","zb_pool")}, [], False))
    monkeypatch.setattr(eod, "annotate_prev_zt_promotions", lambda *a: pd.DataFrame())
    monkeypatch.setattr(eod, "compute_tier_promotions", lambda *a: pd.DataFrame())
    monkeypatch.setattr(eod, "build_daily_summary", lambda **kw: {})
    def save(trade_date, db_path, missing_only, **kw):
        assert missing_only
        if trade_date == days[1]:
            raise sqlite3.Error("private diagnostic")
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("INSERT INTO daily_summary(trade_date,sh_index_close,synced_at) VALUES (?,3001,'s')",
                       [trade_date])
        return True
    monkeypatch.setattr(eod, "save_day_snapshot", save)
    refresh = Mock()
    monkeypatch.setattr(eod, "refresh_trade_round_trips", refresh)
    result = eod.sync_trade_dates(days, db_path=api.market, missing_only=True)
    assert result.synced_dates == days[:1] and result.failed_dates == result.skipped_dates == days[1:]
    assert eod.list_synced_dates(api.market) == days[:1] and "private" not in str(result)
    refresh.assert_not_called()
    with pytest.raises(ValueError):
        eod.sync_trade_dates(days, db_path=api.market, missing_only=True, force=True)


def test_exact_rollup_repair_guard_rolls_back_both_tables(api, sample):
    from src import history_sync as history
    from src.storage.derived_state import daily_window
    source, days, args = sample
    assert not history.sync_baostock_history(start_date=days[0], end_date=days[-1],
                                              db_path=api.history, market_db_path=api.market).errors
    requested = days[1:3]
    receipt = daily_window("", requested[0])
    def read():
        with get_history_connection(api.history, read_only=True) as db:
            return [db.execute("SELECT * FROM " + t + " WHERE trade_date IN (SELECT unnest(?)) ORDER BY ALL",
                               [requested]).df() for t in ("hist_market_daily", "hist_industry_daily")]
    original = read()
    with get_history_connection(api.history) as db:
        db.execute("UPDATE hist_market_daily SET max_height=81 WHERE trade_date=?", [requested[0]])
        db.execute("UPDATE hist_industry_daily SET rank_by_zt=88 WHERE trade_date=?", [requested[1]])
        db.execute("INSERT INTO derived_refresh_state VALUES ('backfill:20261214','20261214','')")
        inputs = receipt.inputs(db)
    current = read()
    with pytest.raises(ValueError, match="原汇总已变化"):
        history._publish_daily_dates(api.history, requested, original, receipt, inputs,
                                     expected=(current[0], original[1]))
    assert all(a.equals(b) for a, b in zip(read(), current))
    assert history._publish_daily_dates(api.history, requested, original, receipt, inputs, expected=current) == 2
    assert all(a.equals(b) for a, b in zip(read(), original))
    with get_history_connection(api.history, read_only=True) as db:
        assert db.execute("SELECT count(*) FROM derived_refresh_state WHERE stage='backfill:20261214'").fetchone()[0]
    with pytest.raises(ValueError):
        history._publish_daily_dates(api.history, requested, original, receipt, inputs, expected=current)
