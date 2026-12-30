"""Compatibility of workspace routes, independent imports and legacy revision values."""
from dataclasses import replace
from datetime import date
import json
from pathlib import Path
import subprocess
import sys

import pytest

from src import experience_workspace as workspace
from src.config import load_local_config


def test_pasted_position_evidence_has_no_database_or_dispatcher_dependency():
    # Fresh interpreter: pytest collection would otherwise preload both runtimes.
    script = """
import sys
sys.path.insert(0, sys.argv[1])
from src.position_evidence import read_evidence
from src.workspace_contract import WorkspaceError
try:
    read_evidence({"date": "20240230", "text": "{}"})
except WorkspaceError as exc:
    assert (exc.code, exc.status) == ("invalid", 400)
else:
    raise AssertionError("invalid date accepted")
heavy = {"src.experience_workspace", "src.storage", "src.pipeline", "src.sync_jobs", "sqlite3", "duckdb", "pandas"}
assert not heavy.intersection(sys.modules), heavy.intersection(sys.modules)
"""
    subprocess.run([sys.executable, "-I", "-B", "-S", "-c", script, str(Path(__file__).resolve().parents[1])],
                   check=True, timeout=20)


def test_use_cases_import_without_the_dispatcher():
    script = """
import sys
sys.path.insert(0, sys.argv[1])
from src import (event_calendar, experience_corrections, experience_strategy, experience_sync,
                 experience_themes, experience_trades, position_assets, position_evidence,
                 position_fields, position_review, trade_coach, trade_defense)
assert "src.experience_workspace" not in sys.modules
"""
    subprocess.run([sys.executable, "-I", "-B", "-c", script, str(Path(__file__).resolve().parents[1])],
                   check=True, timeout=60)


def test_legacy_objects_and_revision_are_stable():
    from src import workspace_contract as contract
    from src.position_fields import check_day
    from src.position_review import check_day as legacy_check

    assert legacy_check is check_day
    assert check_day("20240229") == "20240229"
    assert workspace.WorkspaceError is contract.WorkspaceError
    assert workspace.require is contract.require and workspace.version is contract.version
    # Fixed with the pre-split serializer, including key order, spaces, date conversion and UTF-8.
    stamp = workspace.version("题材", {"stocks": ["000001", None], "born": date(2024, 1, 3)}, 123)
    assert stamp == "3686b038893d9d24ede175f5439f56301d557810e317ed2a797a207612504b18"
    with pytest.raises(workspace.WorkspaceError) as error:
        contract.require(False, "changed", 409)
    assert (error.value.code, error.value.status, error.value.evidence_note) == ("changed", 409, "")


def test_workspace_methods_and_health_manifest():
    reads = set("calendar handbook strategies sync-current sync-info themes trade-sample trades".split())
    queries = set("""calendar-fed correction-read stock-search strategy-compare strategy-events sync-history sync-stock-plan sync-backfill-plan theme-preview
                     trade-chart trade-defense trade-filter trade-position trade-position-evidence trade-review usage""".split())
    writes = set("""calendar-save correction-save strategy-backtest strategy-probe strategy-save strategy-send
                    sync-launch theme-delete theme-save trade-add trade-clear trade-defense-save trade-delete
                    trade-import trade-tags usage-clear usage-view""".split())
    assert workspace.Workspace.reads == reads
    assert workspace.Workspace.posts == queries | writes
    assert workspace.Workspace.writes == writes


@pytest.fixture
def desk(tmp_path, monkeypatch):
    cfg = replace(load_local_config(), data_dir=tmp_path, repo_root=tmp_path, log_dir=tmp_path / "logs",
                  market_db_path=tmp_path / "test.db", history_db_path=tmp_path / "history.duckdb",
                  config_loaded=True, forbidden_legacy_paths=())
    monkeypatch.setattr(workspace, "load_local_config", lambda: cfg)
    return workspace.Workspace(cfg.market_db_path, cfg.history_db_path, cfg)


def test_background_completion_keeps_original_log_path(desk, monkeypatch):
    from threading import Event
    from src.pipeline import PipelineReport
    from tests.test_worker_recovery import finish

    cfg = desk.config
    other = cfg.data_dir / "other"
    started, resume = Event(), Event()

    def runner(callback):
        started.set()
        assert resume.wait(10)
        return PipelineReport()

    ok, job = desk.jobs.submit_task("模拟重算", runner)
    try:
        assert ok and started.wait(10)
        monkeypatch.setattr("src.job_logger.get_default_log_dir", lambda: other)
        monkeypatch.setattr(workspace, "load_local_config", lambda: replace(cfg, log_dir=other))
    finally:
        resume.set()
    assert finish(desk.jobs).status == "completed"
    assert not other.exists()
    assert job.job_id in next(cfg.log_dir.glob("*.jsonl")).read_text(encoding="utf-8")
    with pytest.raises(workspace.WorkspaceError) as error:
        desk.check_write()
    assert error.value.status == 403


@pytest.mark.parametrize("reason", ["startup", "history", "log"])
def test_write_checks_precede_theme_initialization_even_for_direct_calls(desk, reason, monkeypatch):
    cfg = desk.config
    if reason == "startup":
        monkeypatch.setattr(workspace, "load_local_config", lambda: replace(cfg, log_dir=cfg.data_dir / "new"))
    elif reason == "history":
        desk.history = cfg.data_dir / "other.duckdb"
    else:
        desk.config = replace(cfg, forbidden_legacy_paths=(str(cfg.log_dir),))
    assert desk.themes("themes", {}) == {"rows": [], "stocks": False}
    for invoke in (desk.request, desk.themes):
        with pytest.raises(workspace.WorkspaceError) as error:
            invoke("theme-delete", {"code": "CUSTOM_X", "revision": ""})
        assert (error.value.status, error.value.code) == (403, "unpaired")
    assert not desk.history.exists() and not desk.market.exists()


def test_facade_delegation_usage_and_failure(desk, monkeypatch):
    from src import event_calendar, experience_sync, trade_defense

    recorded = []
    monkeypatch.setattr(experience_sync, "_record", lambda api, page, action: recorded.append((page, action)))
    monkeypatch.setattr(desk, "correction", lambda action, args: args)
    monkeypatch.setattr(desk, "themes", lambda action, args: args)
    monkeypatch.setattr(event_calendar, "calendar", lambda api, action, args: args)
    monkeypatch.setattr(trade_defense, "defense", lambda api, args, save: args)
    for action in ("correction-read", "theme-preview", "correction-save", "theme-save",
                   "calendar-save", "trade-defense-save"):
        assert desk.request(action, {"example": 1}) == {
            "schema_version": 1, "kind": action, "data": {"example": 1}}
    assert recorded == [("ladder", "correction-save"), ("library", "theme-save")]
    monkeypatch.setattr(desk, "themes", lambda *args: workspace.require(False, "changed", 409))
    for action, args in (("theme-save", {}), ("unknown", {}), ("theme-delete", [])):
        with pytest.raises(workspace.WorkspaceError):
            desk.request(action, args)
    assert len(recorded) == 2


def test_workspace_http_errors_keep_their_status(desk, monkeypatch):
    from scripts import experience_frontend as http
    from tests.test_workbench_extension import serve

    monkeypatch.setattr(http, "load_local_config", lambda: desk.config)
    handler = http.make_handler(desk.market, desk.history)
    with serve(handler) as (client, origin):
        def expect(action, args, status, code):
            headers = {"Origin": origin, "Content-Type": "application/json", "X-Relay-Workspace": "1"}
            client.request("POST", http.WORKSPACE + action, json.dumps(args), headers)
            response = client.getresponse()
            assert response.status == status
            assert json.loads(response.read()) == {"error": code}

        expect("correction-read", {"date": "20240230", "code": "600001"}, 400, "invalid")
        expect("theme-preview", {"name": "ABC", "text": "600001"}, 409, "no_stocks")
        expect("sync-stock-plan", {"code": "600001", "days": 7}, 400, "invalid")
        expect("sync-launch", {"task": "stock", "code": "600001"}, 400, "invalid")
        client.request("POST", http.WORKSPACE + "sync-launch", json.dumps({"task": "stock"}),
                       {"Content-Type": "application/json", "X-Relay-Workspace": "1"})
        response = client.getresponse()
        assert response.status == 403 and json.loads(response.read())["error"] == "workspace_forbidden"
        handler.workspace.history = desk.config.data_dir / "wrong.duckdb"
        expect("sync-stock-plan", {"code": "600001"}, 403, "unpaired")
        expect("theme-delete", {"code": "CUSTOM_X", "revision": ""}, 403, "unpaired")
    assert not desk.market.exists() and not desk.history.exists()


def test_correction_failure_after_update_keeps_original_revision(desk, monkeypatch):
    from src import experience_corrections
    from tests.test_experience_frontend import _seed_db

    _seed_db(desk.market)
    scope = {"date": "20261219", "code": "600001"}
    original = desk.correction("correction-read", scope)
    append = experience_corrections._append_correction
    called = []

    def fail_after_update(*args):
        called.append(append(*args))
        raise ValueError("synthetic failure")

    monkeypatch.setattr(experience_corrections, "_append_correction", fail_after_update)
    save = dict(scope, topic="算力扩散", correction="示例", revision=original["revision"])
    with pytest.raises(workspace.WorkspaceError) as error:
        desk.request("correction-save", save)
    assert len(called) == 1 and (error.value.status, error.value.code) == (409, "changed")
    assert desk.request("correction-read", scope)["data"] == original
