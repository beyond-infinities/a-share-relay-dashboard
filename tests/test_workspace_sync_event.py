"""An optional local completion callback must not change a task's result."""
import time

import pytest

from src.pipeline import PipelineReport
from src.sync_jobs import SyncJobManager, _lock_stores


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
