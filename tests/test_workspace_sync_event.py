"""An optional local completion callback must not change a task's result."""
import time
from threading import Event, get_ident

import pytest

from src.pipeline import PipelineReport
from src.sync_jobs import SyncJobManager, _lock_stores


def test_observer_runs_after_audit_while_another_writer_can_reserve_both_stores(tmp_path, monkeypatch):
    paths = tmp_path / "sample.db", tmp_path / "sample.duckdb"
    manager = SyncJobManager(db_path=paths[0], history_db_path=paths[1], log_dir=tmp_path / "logs",
                             persist=True, restore_history=False)
    entered, release = Event(), Event()
    events = []

    def run(cb):
        events.append(("runner", get_ident()))
        return PipelineReport()

    def fail_audit(*args, **kwargs):
        events.append(("audit", get_ident()))
        raise OSError("synthetic audit failure")

    def observe():
        events.append(("observer", get_ident()))
        entered.set()
        release.wait(10)
        raise RuntimeError("synthetic observer failure")

    monkeypatch.setattr("src.sync_jobs.persist_job_log", fail_audit)
    manager.on_success = observe
    assert manager.submit_task("sample", run)[0]
    try:
        assert entered.wait(10)
        with _lock_stores(*paths):
            assert manager.get_latest_snapshot().status == "running"
            assert manager.poll_notification()[1] is False
    finally:
        release.set()
    deadline = time.monotonic() + 10
    while manager.is_running() and time.monotonic() < deadline:
        time.sleep(0.01)
    final = manager.get_latest_snapshot()
    assert final.status == "completed" and final.extra["audit_failed"] and final.extra["observer_failed"]
    assert manager.poll_notification()[1] and not manager.poll_notification()[1]
    history = manager.get_history()
    assert len(history) == 1 and "synthetic observer failure" not in repr(history)
    assert [name for name, _ in events] == ["runner", "audit", "observer"]
    assert len({thread for _, thread in events}) == 1 and events[0][1] != get_ident()


@pytest.mark.parametrize("mode", ["complete", "failed", "observer_error", "observer_exit"])
def test_completion_outside_locks_with_independent_outcome(tmp_path, mode):
    paths = (tmp_path / "demo.db", tmp_path / "demo.duckdb")
    manager = SyncJobManager(db_path=paths[0], history_db_path=paths[1], persist=False)
    events = []

    def callback():
        with _lock_stores(*paths):
            events.append(manager.is_running())
        if mode == "observer_error":
            raise OSError("private extension")
        if mode == "observer_exit":
            raise SystemExit(1)

    manager.on_success = callback
    assert SyncJobManager(persist=False).on_success is None
    ok, _ = manager.submit_task("test", lambda cb: PipelineReport(errors=["failed"] if mode == "failed" else []))
    assert ok
    deadline = time.monotonic() + 10
    while manager.is_running() and time.monotonic() < deadline:
        time.sleep(0.02)
    latest = manager.get_latest_snapshot()
    assert latest.status == ("failed" if mode == "failed" else "completed")
    assert events == ([] if mode == "failed" else [True])
    assert bool(latest.extra.get("observer_failed")) == mode.startswith("observer_")
    assert "private extension" not in str(latest)
    assert not manager.is_running()
    if mode == "observer_exit":
        manager.on_success = None
        assert manager.submit_task("next", lambda cb: PipelineReport())[0]
        while manager.is_running() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert manager.get_latest_snapshot().status == "completed"
