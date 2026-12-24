"""Offline quick-sync acceptance checks. All workers use disposable stores."""

from contextlib import nullcontext
import json
import subprocess
import sys
import threading
import time
from unittest.mock import Mock, patch

import pandas as pd
import pytest

from src import anomaly_monitor, fetcher, quick_sync
from src.common.stock_codes import BENCHMARK_INDICES
from src.concept_sync import ConceptSyncReport
from src.config import load_local_config
from src.db import (
    get_connection, init_db, insert_trade_executions, load_round_trips, load_trade_executions,
    update_round_trip_tags,
)
from src.history_store import (
    get_history_connection, init_history_db, load_custom_themes, save_custom_theme, upsert_stock_meta,
)
from src.history_sync import SmartGapSyncReport, rebuild_historical_emotion
from src.job_logger import load_persisted_job_logs
from src.pipeline import PipelineOptions, PipelineReport, quick_sync_options
from src.sync_jobs import SyncJobManager
from src.trade_analytics import refresh_trade_round_trips
from src.trade_importer import build_execution_record


DAY = "20241210"
OTHER = "20241211"


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    path = tmp_path / "synthetic.toml"
    path.write_text("[network]\nbypass_proxy = false\n", encoding="utf-8")
    monkeypatch.setenv("ASHARE_CONFIG_PATH", str(path))
    monkeypatch.setenv("ASHARE_DATA_DIR", str(tmp_path / "stores"))
    config = load_local_config()
    assert config.market_db_path.is_relative_to(tmp_path) and config.history_db_path.is_relative_to(tmp_path)
    return config


def _manager(cfg, **kwargs):
    return SyncJobManager(db_path=cfg.market_db_path, history_db_path=cfg.history_db_path,
                          log_dir=cfg.log_dir, **kwargs)


def _wait(manager):
    deadline = time.monotonic() + 10
    while manager.is_running() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not manager.is_running()
    return manager.get_latest_snapshot()


def _invoke(capsys):
    code = quick_sync.main(["--date", DAY, "--sync"])
    return code, json.loads(capsys.readouterr().out)


def _seed(cfg, date=DAY):
    sql, duck = cfg.market_db_path, cfg.history_db_path
    init_db(sql)
    with get_connection(sql) as conn:
        conn.execute("INSERT INTO daily_summary(trade_date,notes,synced_at) VALUES (?,?,?)", (date, "笔记", "old"))
    init_history_db(duck)
    upsert_stock_meta(pd.DataFrame([
        dict(code="600001", bs_code="sh.600001", name="样本", industry="测试", board="MAIN", limit_pct=10.0),
    ]), db_path=duck)
    save_custom_theme("样本题材", ["600001"], db_path=duck)
    with get_history_connection(duck) as conn:
        conn.execute("INSERT INTO daily_bars(trade_date,code,close) VALUES (?, '600001', 10)", [date])
        conn.executemany("INSERT INTO index_daily_bars VALUES (?,?,100,0)", [(date, i) for i in BENCHMARK_INDICES])
        conn.execute("INSERT INTO recent_qfq_bars VALUES (?, '600001', 10)", [date])
        conn.execute("INSERT INTO concept_daily(trade_date,concept_code,concept_name) VALUES (?, 'A','样本')", [date])
    record = build_execution_record(trade_date=date, trade_time="10:00:00", code="600001",
                                    name="样本", side="BUY", price=10.0, quantity=100)
    insert_trade_executions([record], db_path=sql)
    refresh_trade_round_trips(db_path=sql, history_db_path=duck)
    trip_id = int(load_round_trips(db_path=sql).iloc[0]["id"])
    update_round_trip_tags(trip_id, "策略", "偏差", "复盘", db_path=sql)


@pytest.fixture
def offline(monkeypatch):
    pools = {key: pd.DataFrame() for key in ("zt_pool", "prev_zt_pool", "zb_pool", "dt_pool")}
    fakes = {
        "pipeline.get_recent_trade_dates": [DAY],
        "sync.get_recent_trade_dates": [DAY],
        "history_sync.get_recent_trade_dates": [DAY],
        "sync.fetch_index_series": {DAY: {"sh_index_close": 100.0}},
        "sync.fetch_day_pools": (pools, [], False),
        "pipeline.sync_benchmark_indices": (4, []),
        "pipeline.sync_anomaly_candidates_qfq": (1, 1),
        "pipeline.sync_f10_incremental_concepts": ConceptSyncReport(total_boards=1, skipped_cached=1),
        "pipeline.sync_pruned_5m_bars": None,
        "pipeline.build_theme_waves_and_dragons": None,
        "sync.refresh_trade_round_trips": None,
        "history_sync.fetch_tx_spot_bars_batch": [],
        "history_sync.sync_baostock_history": None,
    }
    calls = {key: Mock(return_value=value) for key, value in fakes.items()}
    for name, fake in calls.items():
        monkeypatch.setattr("src." + name, fake)
    return calls


def test_skill_and_sidebar_match_stages_preset_and_audit(cfg, offline, capsys):
    _seed(cfg)
    # Both entry points must start with the same rollups. Otherwise the first
    # call repairs the missing summaries and the second sees an up-to-date DB.
    assert rebuild_historical_emotion(db_path=cfg.history_db_path) == 1
    assert quick_sync_options() == PipelineOptions(eod_force=True, history_mode="smart_gap")
    manager = _manager(cfg)
    ok, _ = quick_sync.submit_quick_sync(manager, bypass_proxy=False)
    assert ok
    sidebar = _wait(manager)
    assert sidebar.status == "completed"
    assert sidebar.report.steps[1].metrics["rebuilt_days"] == 0
    code, result = _invoke(capsys)
    assert code == 0 and result["missing"] == result["warnings"] == []
    assert result["job_id"] != sidebar.job_id and not result["imported_trades"]
    assert [s["stage"] for s in result["steps"]] == ["eod", "history", "concepts", "attribution"]
    for ui, cli in zip(sidebar.report.steps, result["steps"], strict=True):
        assert ui.ok == cli["ok"] and len(ui.warnings) == cli["warning_count"]
        assert ui.metrics.items() <= cli["metrics"].items()
    logs = load_persisted_job_logs(db_path=cfg.market_db_path)
    by_source = {r.trigger_source: r for r in logs}
    params = by_source["skill_quick_sync"].params.copy()
    assert params.pop("target_date") == DAY
    assert params == by_source["sidebar_quick_sync"].params and not params["bypass_proxy"]
    assert len(next(cfg.log_dir.glob("*.jsonl")).read_text(encoding="utf-8").splitlines()) == 2
    assert offline["pipeline.sync_benchmark_indices"].call_args.kwargs["end_date"] == DAY
    assert offline["pipeline.sync_anomaly_candidates_qfq"].call_args.kwargs["as_of_date"] == DAY
    assert offline["sync.fetch_day_pools"].call_count == 2
    for name in ("pipeline.sync_pruned_5m_bars", "pipeline.build_theme_waves_and_dragons",
                 "sync.refresh_trade_round_trips", "history_sync.fetch_tx_spot_bars_batch"):
        offline[name].assert_not_called()
    _assert_preserved(cfg)


def _assert_preserved(cfg):
    with get_connection(cfg.market_db_path) as conn:
        assert conn.execute("SELECT notes FROM daily_summary WHERE trade_date=?", (DAY,)).fetchone()[0] == "笔记"
    assert len(load_trade_executions(db_path=cfg.market_db_path)) == 1
    trip = load_round_trips(db_path=cfg.market_db_path).iloc[0]
    assert (trip.strategy_tag, trip.mistake_tag, trip.review_note) == ("策略", "偏差", "复盘")
    assert load_custom_themes(db_path=cfg.history_db_path).iloc[0].concept_name == "样本题材"


def test_failed_attribution_preserves_verified_market_and_user_data(cfg, offline, capsys):
    _seed(cfg)
    with patch("src.pipeline.refresh_trade_round_trips", side_effect=RuntimeError("private_detail")):
        code, result = _invoke(capsys)
    assert code == 1 and result["job_status"] == "failed"
    assert result["missing"] == [] and result["warnings"] == ["attribution_failed"]
    assert [s["ok"] for s in result["steps"]] == [True, True, True, False]
    assert "private_detail" not in str(result)
    assert result["steps"][0]["metrics"]["synced_dates"] == [DAY]
    assert result["steps"][1]["metrics"]["target_history"]["covered"]
    _assert_preserved(cfg)


@pytest.mark.parametrize("existing", [DAY, OTHER])
def test_skipped_eod_and_wrong_day_cannot_be_reported_as_success(cfg, offline, capsys, existing):
    _seed(cfg, existing)
    offline["sync.fetch_day_pools"].return_value = ({}, ["unavailable"], True)
    with patch("src.pipeline.sync_recent_gap_smart", return_value=SmartGapSyncReport(target_date=OTHER)) as smart:
        code, result = _invoke(capsys)
    assert smart.call_args.kwargs["target_date"] == DAY
    assert code == 1 and "history_target" in result["missing"] and "eod_refresh" in result["missing"]
    assert result["steps"][0]["metrics"]["target_eod"]["snapshot"] == (existing == DAY)
    if existing != DAY:
        assert {"daily_summary", "daily_bars", "benchmarks", "concept_daily"} <= set(result["missing"])
    call = offline["sync.fetch_day_pools"]
    call.assert_called_once()
    assert call.call_args.args == (DAY,) and call.call_args.kwargs["bypass_proxy"] is False
    backfill = call.call_args.kwargs.get("backfill")
    if existing == DAY:
        assert backfill is None
    else:
        assert backfill.day == DAY and backfill.history == cfg.history_db_path


@pytest.mark.parametrize("calendar", [[OTHER], RuntimeError("private")])
def test_calendar_failure_stops_before_stage_one(cfg, offline, capsys, calendar):
    with patch("src.pipeline.get_recent_trade_dates", side_effect=[calendar]):
        code, result = _invoke(capsys)
    assert code == 1 and result["steps"] == [] and result["missing"] == ["pipeline"]
    assert result["warnings"] == ["date_not_in_calendar" if isinstance(calendar, list) else "calendar_unavailable"]
    offline["sync.fetch_day_pools"].assert_not_called()
    assert not cfg.history_db_path.exists()


def test_wrong_quote_date_never_fills_the_target(cfg, offline, capsys):
    _seed(cfg, "20241209")
    offline["pipeline.get_recent_trade_dates"].return_value = ["20241209", DAY]
    quotes = offline["history_sync.fetch_tx_spot_bars_batch"]
    quotes.return_value = [dict(code="600001", trade_date=OTHER, close=11)]
    code, result = _invoke(capsys)
    quotes.assert_called_once()
    assert code == 1 and "daily_bars" in result["missing"]
    assert result["steps"][1]["metrics"]["target_history"]["bar_count"] == 0
    with get_history_connection(cfg.history_db_path, read_only=True) as conn:
        assert conn.execute("SELECT trade_date FROM daily_bars").fetchall() == [("20241209",)]


@pytest.mark.parametrize("case", ["expired", "no_qdate", "timeout", "wrong_qdate", "bad_zb", "empty_dt",
                                  "nonempty_dt_failure", "unobserved_dt_failure"])
def test_pool_verification_before_forced_replacement(cfg, offline, capsys, monkeypatch, case):
    _seed(cfg)
    with get_connection(cfg.market_db_path) as conn:
        conn.execute("UPDATE daily_summary SET zb_count=1, dt_count=1")
        for table in ("zb_pool", "dt_pool"):
            conn.execute(f"INSERT INTO {table}(trade_date,code,name) VALUES (?, '600001', '样本')", (DAY,))

    offline["sync.fetch_day_pools"].side_effect = fetcher.fetch_day_pools
    response = Mock()
    data = {"pool": [], "qdate": OTHER if case == "wrong_qdate" else DAY}
    if case == "no_qdate":
        data.pop("qdate")
    response.json.return_value = {"data": data}
    get = Mock(return_value=response, side_effect=TimeoutError() if case == "timeout" else None)
    monkeypatch.setattr("requests.Session.get", get)
    monkeypatch.setattr(fetcher, "time", Mock())
    api = Mock()
    monkeypatch.setattr(fetcher, "ak", api)
    for call in (api.stock_zt_pool_em, api.stock_zt_pool_previous_em,
                 api.stock_zt_pool_zbgc_em, api.stock_zt_pool_dtgc_em):
        call.return_value = pd.DataFrame()
    if case == "expired":
        api.stock_zt_pool_zbgc_em.side_effect = ValueError("过期")
        api.stock_zt_pool_dtgc_em.side_effect = ValueError("过期")
    if case == "bad_zb":
        api.stock_zt_pool_zbgc_em.side_effect = TypeError("NoneType")
    if case in ("empty_dt", "nonempty_dt_failure", "unobserved_dt_failure"):
        api.stock_zt_pool_dtgc_em.side_effect = TypeError("NoneType")

        def observe_dt(fn, *, observe, **kw):
            if fn is api.stock_zt_pool_dtgc_em and case != "unobserved_dt_failure":
                data = None if case == "empty_dt" else {"tc": 1, "qdate": DAY, "pool": [{"c": "600001"}]}
                observe({"rc": 0, "data": data})
            return fn()

        monkeypatch.setattr(fetcher, "read_ak", observe_dt)
    code, result = _invoke(capsys)
    metrics = result["steps"][0]["metrics"]
    if case == "empty_dt":
        assert code == 0 and metrics["synced_dates"] == [DAY]
        return
    if case in ("no_qdate", "timeout", "wrong_qdate"):
        api.stock_zt_pool_em.assert_not_called()
    assert code == 1 and "eod_refresh" in result["missing"]
    assert metrics["skipped_dates"] == [DAY] and metrics["synced_dates"] == []
    with get_connection(cfg.market_db_path) as conn:
        row = conn.execute("SELECT zb_count,dt_count,notes,synced_at FROM daily_summary").fetchone()
        assert tuple(row) == (1, 1, "笔记", "old")
        for table in ("zb_pool", "dt_pool"):
            assert conn.execute(f"SELECT code FROM {table} WHERE trade_date=?", (DAY,)).fetchone()[0] == "600001"


def test_as_of_candidates_exclude_later_pool_and_price_data(cfg):
    _seed(cfg)
    with get_connection(cfg.market_db_path) as conn:
        for day in (OTHER, "20241212", "20241213"):
            conn.execute("INSERT INTO daily_summary(trade_date,synced_at) VALUES (?, 'new')", (day,))
        conn.executemany("INSERT INTO zt_pool(trade_date,code,name,lianban_count) VALUES (?,?,'样本',2)",
                         [(DAY, "600001"), (OTHER, "600002")])
    with get_history_connection(cfg.history_db_path) as conn:
        conn.executemany("INSERT INTO daily_bars(trade_date,code,close) VALUES (?,?,?)", [
            ("20241209", "600003", 10), (DAY, "600003", 16), (OTHER, "600003", 10),
            (DAY, "600004", 10), (OTHER, "600004", 16),
        ])
    with patch("src.anomaly_monitor.baostock_session", return_value=nullcontext(None)), \
            patch("src.anomaly_monitor._fetch_batch_tx_spot_closes", return_value=[]) as quotes:
        for cutoff, expected in ((DAY, ["600001", "600003"]), (None, ["600002", "600004"])):
            anomaly_monitor.sync_anomaly_candidates_qfq(
                as_of_date=cutoff, db_path=cfg.market_db_path, history_db_path=cfg.history_db_path,
            )
            assert quotes.call_args.args[0] == expected


def test_sparse_history_is_not_bulk_coverage(cfg, offline, capsys):
    _seed(cfg)
    with get_history_connection(cfg.history_db_path) as conn:
        conn.executemany("INSERT INTO daily_bars(trade_date,code) VALUES (?,?)",
                         [("20241209", str(600000 + n)) for n in range(2, 5)])
    with patch("src.pipeline.sync_recent_gap_smart", return_value=SmartGapSyncReport(target_date=DAY)):
        code, result = _invoke(capsys)
    assert code == 1 and result["missing"] == ["daily_bars"]
    assert result["steps"][1]["metrics"]["target_history"] == dict(
        date=DAY, bar_count=1, bulk_threshold=2, covered=False,
    )


def test_audit_failure_keeps_market_evidence_and_reports_no_local_trips(cfg, offline, capsys):
    _seed(cfg)
    with patch("src.sync_jobs.persist_job_log", side_effect=OSError("private")), \
            patch("src.pipeline.refresh_trade_round_trips", return_value=0):
        code, result = _invoke(capsys)
    assert code == 1 and result["missing"] == []
    assert result["warnings"] == ["audit_failed", "no_local_trips"]
    assert not result["imported_trades"] and result["steps"][0]["metrics"]["target_eod"]["snapshot"]


def test_cli_rejects_invalid_or_unauthorized_execution_before_writes(cfg):
    for args in (["--date", DAY], ["--date", "20240231", "--sync"], ["--date", "29990101", "--sync"]):
        with pytest.raises(SystemExit) as exc:
            quick_sync.main(args)
        assert exc.value.code == 2
    for invalid in ("[bad", f'[paths]\nforbidden_legacy_paths = ["{cfg.data_dir.as_posix()}"]'):
        cfg.config_file.write_text(invalid, encoding="utf-8")
        assert quick_sync.main(["--date", DAY, "--sync"]) == 1
    assert not cfg.data_dir.exists()


def test_independent_process_rejected_before_any_db_access(cfg):
    gate = threading.Event()
    manager = _manager(cfg, persist=False)

    def wait_for_release(cb):
        gate.wait(timeout=45)
        return PipelineReport()

    ok, _ = manager.submit_task("running", wait_for_release)
    assert ok
    try:
        # Use a fresh interpreter and the real skill entry point. Even a broken guard
        # cannot contact a provider, as the calendar boundary is stubbed to fail.
        program = (
            "import sys; from unittest.mock import patch; from src.quick_sync import main; "
            "patch('src.pipeline.get_recent_trade_dates', return_value=[]).start(); sys.exit(main())"
        )
        child = subprocess.run([sys.executable, "-B", "-c", program, "--date", DAY, "--sync"],
                               capture_output=True, timeout=35, text=True, check=False)
        assert child.returncode == 1 and json.loads(child.stdout)["job_status"] == "not_started", child.stderr
        assert not cfg.market_db_path.exists() and not cfg.history_db_path.exists() and not cfg.log_dir.exists()
        for field in ("db_path", "history_db_path"):
            contender = _manager(cfg, persist=False)
            ok, _ = contender.submit_task("overlap", Mock(), **{field: cfg.data_dir / "different"})
            assert not ok and not contender.is_running()
    finally:
        gate.set()
        _wait(manager)
    other = _manager(cfg, persist=False)
    assert other.submit_task("retry", lambda cb: PipelineReport())[0]
    assert _wait(other).status == "completed"


def test_start_and_snapshot_failures_release_locks(cfg):
    manager = _manager(cfg)
    runner = Mock(return_value=PipelineReport())
    with patch("threading.Thread.start", side_effect=RuntimeError):
        assert not manager.submit_task("start", runner)[0] and not manager.is_running()
    with patch("src.sync_jobs.capture_db_state_snapshot", side_effect=RuntimeError):
        assert manager.submit_task("snapshot", runner)[0]
        assert _wait(manager).status == "failed"
    runner.assert_not_called()
    other = _manager(cfg)
    assert other.submit_task("retry", runner)[0]
    assert _wait(other).status == "completed"
