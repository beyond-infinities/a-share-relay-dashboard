"""Crash-safe receipts must survive independently of the service that launched them."""

from contextlib import closing
import json
import sqlite3
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src import experience_sync, job_logger, sync_jobs
from src.job_logger import JobLogRecord, load_persisted_job_logs, persist_job_log, persist_job_start
from src.pipeline import PipelineReport
from tests.test_worker_recovery import finish, manager


def history(root):
    return experience_sync._history(SimpleNamespace(market=root / "test.db"),
                                    dict(kind="", status="", limit=20))


def test_start_is_visible_but_only_terminal_is_archived(tmp_path):
    service = manager(tmp_path)
    started, release = threading.Event(), threading.Event()

    def runner(cb):
        started.set()
        release.wait(10)
        return PipelineReport()

    try:
        ok, job = service.submit_task("private", runner)
        assert ok and started.wait(6)
        entry, = history(tmp_path)
        assert entry["id"] == job.job_id and entry["status"] == "running" and entry["awaiting_terminal"]
        assert "private" not in json.dumps(entry)
        assert not list(tmp_path.rglob("*.jsonl"))
        another = manager(tmp_path)
        assert another.get_latest_snapshot() is None and not another.submit_task("test", runner)[0]
    finally:
        release.set()
        finished = finish(service)
    assert finished.status == "completed" and not finished.extra.get("audit_failed")
    terminal, = history(tmp_path)
    assert terminal["id"] == job.job_id and terminal["status"] == "completed"
    assert not terminal["audit_failed"] and not terminal["awaiting_terminal"]
    logfile, = tmp_path.rglob("*.jsonl")
    line, = logfile.read_text(encoding="utf-8").splitlines()
    assert json.loads(line)["job_id"] == job.job_id
    assert json.loads(line)["extra"] == {}


def test_missing_terminal_is_not_reanimated_or_announced(tmp_path):
    db = tmp_path / "test.db"
    rec = JobLogRecord("abcde12345", "test", "running", "2025-01-10 15:00:00")
    persist_job_start(rec, db_path=db)
    service = manager(tmp_path)
    last = service.get_latest_snapshot()
    assert not service.is_running() and last.status == "failed" and last.extra["awaiting_terminal"]
    assert service.poll_notification() == (None, False)
    assert history(tmp_path)[0]["awaiting_terminal"]
    assert not list(tmp_path.rglob("*.jsonl"))
    assert service.submit_task("new", lambda cb: PipelineReport())[0]
    assert finish(service).status == "completed"
    assert len(history(tmp_path)) == 2


def test_legacy_record_without_end_is_not_a_pending_start(tmp_path):
    db = tmp_path / "test.db"
    for job_id in ("ffffffff00", "aaaaaaaa00"):
        rec = JobLogRecord(job_id, "test", "completed", "2025-01-10 15:00:00",
                           extra={"private": "private", "audit_failed": "private"})
        persist_job_log(rec, db_path=db, log_dir=tmp_path / "logs")
    last = manager(tmp_path).get_latest_snapshot()
    assert last.job_id == rec.job_id and last.status == "completed"
    records = history(tmp_path)
    assert records[0]["id"] == rec.job_id and not any(e["awaiting_terminal"] or e["audit_failed"] for e in records)
    assert "private" not in json.dumps(records)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE sync_job_logs SET extra_json='not_json' WHERE job_id=?", (rec.job_id,))
    assert history(tmp_path)[0]["partial"]


def test_failed_jsonl_remains_visible_after_restart(tmp_path):
    (tmp_path / "logs").touch()
    service = manager(tmp_path)
    assert service.submit_task("test", lambda cb: PipelineReport())[0]
    done = finish(service)
    assert done.status == "completed" and done.extra["audit_failed"]
    loaded = manager(tmp_path).get_latest_snapshot()
    assert loaded.status == "completed" and loaded.extra["audit_failed"]
    entry, = history(tmp_path)
    assert entry["audit_failed"] and not entry["awaiting_terminal"]
    rec, = load_persisted_job_logs(db_path=tmp_path / "test.db")
    assert "日志未完整确认" in rec.to_markdown()
    assert not list(tmp_path.rglob("*.jsonl"))


def test_missing_sqlite_terminal_is_not_silently_successful(tmp_path, monkeypatch):
    service = manager(tmp_path)
    monkeypatch.setattr(sync_jobs, "persist_job_log", Mock(side_effect=OSError("private")))
    assert service.submit_task("test", lambda cb: PipelineReport())[0]
    assert finish(service).extra["audit_failed"]
    assert history(tmp_path)[0]["awaiting_terminal"]
    assert manager(tmp_path).get_latest_snapshot().extra["awaiting_terminal"]


def test_failure_to_store_start_never_runs_the_action(tmp_path, monkeypatch):
    service = manager(tmp_path)
    runner = Mock(return_value=PipelineReport())
    monkeypatch.setattr(sync_jobs, "persist_job_start", Mock(side_effect=OSError("private")))
    assert service.submit_task("test", runner)[0]
    assert finish(service).status == "failed"
    runner.assert_not_called()
    entry, = history(tmp_path)
    assert entry["status"] == "failed" and "private" not in json.dumps(entry)


def test_crash_after_index_write_is_not_acknowledged(tmp_path, monkeypatch):
    db = tmp_path / "test.db"
    rec = JobLogRecord("abcde12345", "test", "completed", "2025-01-10 15:00:00")
    monkeypatch.setattr(job_logger, "_jsonl_path_for_timestamp", Mock(side_effect=SystemExit))
    with pytest.raises(SystemExit):
        persist_job_log(rec, db_path=db, log_dir=tmp_path / "logs")
    entry, = history(tmp_path)
    assert entry["audit_failed"] and entry["status"] == "completed"
    assert manager(tmp_path).get_latest_snapshot().extra["audit_failed"]


@pytest.mark.parametrize("started_only", [True, False])
def test_legacy_download_buttons_use_only_safe_fields(tmp_path, monkeypatch, started_only):
    from inspect import unwrap
    from tests.test_ui_smoke import _DummyStreamlit
    from ui import tab_sync

    rec = JobLogRecord("abcde12345", "private", "running" if started_only else "failed", "2025-01-10 15:00:00",
                       steps=[dict(stage="1. private", ok=False, summary="private", warnings=["private"])],
                       logs=["private"], errors=["private"], extra={"private": "private", "audit_failed": True})
    buttons = []
    ui = _DummyStreamlit()
    monkeypatch.setattr(ui, "download_button", lambda *a, **kw: buttons.append(kw))
    monkeypatch.setattr(tab_sync, "st", ui)
    monkeypatch.setattr(tab_sync, "load_local_config", lambda: SimpleNamespace(log_dir=tmp_path))
    monkeypatch.setattr(tab_sync, "get_sync_job_manager", lambda: SimpleNamespace(get_history=lambda: []))
    monkeypatch.setattr(tab_sync, "load_persisted_job_logs", lambda **kw: [rec])
    unwrap(tab_sync._render_live_job_history)()
    if started_only:
        assert not buttons and "无库体量变化" not in str(ui.messages)
        assert "写入范围待核" in str(ui.messages)
    else:
        assert len(buttons) == 2 and "private" not in str(buttons)
        assert json.loads(buttons[0]["data"])["audit_failed"]
        assert "任务日志未完整确认" in buttons[1]["data"]
