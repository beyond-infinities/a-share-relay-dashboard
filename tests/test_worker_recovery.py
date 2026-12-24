"""Interruptions must never strand an active job or erase a verified result."""

from pathlib import Path
import time
from unittest.mock import Mock

import pytest

from src import sync_jobs
from src.job_logger import load_persisted_job_logs
from src.pipeline import PipelineReport, PipelineStepResult


def manager(root: Path):
    return sync_jobs.SyncJobManager(db_path=root / "test.db", history_db_path=root / "test.duckdb",
                                    log_dir=root / "logs")


def finish(service):
    end = time.monotonic() + 6
    while service.is_running() and time.monotonic() < end:
        time.sleep(.01)
    assert not service.is_running()
    return service.get_latest_snapshot()


@pytest.mark.parametrize("where", ["before", "runner", "after", "aggregate", "audit"])
def test_worker_interrupt_is_terminal_and_next_job_can_run(tmp_path, monkeypatch, where):
    service = manager(tmp_path)
    error = SystemExit("private")
    result = PipelineReport([PipelineStepResult("test", True, "ok", metrics={"bars_written": 2})])
    runner = Mock(return_value=result)
    observer = service.on_success = Mock()
    with monkeypatch.context() as patch:
        if where in ("before", "after"):
            original = sync_jobs.capture_db_state_snapshot
            calls = []

            def interrupt(*args):
                calls.append(None)
                if len(calls) == (1 if where == "before" else 2):
                    raise error
                return original(*args)
            patch.setattr(sync_jobs, "capture_db_state_snapshot", interrupt)
        elif where == "runner":
            runner.side_effect = error
        elif where == "aggregate":
            patch.setattr(sync_jobs, "_aggregate_step_metrics", Mock(side_effect=error))
        else:
            patch.setattr(sync_jobs, "persist_job_log", Mock(side_effect=error))
        ok, first = service.submit_task("test", runner)
        assert ok
        snapshot = finish(service)
        assert snapshot.job_id == first.job_id and "private" not in repr(snapshot)
        assert snapshot.finished_at and snapshot.status == ("completed" if where in ("after", "audit") else "failed")
        assert observer.call_count == int(snapshot.status == "completed")
        if where in ("aggregate", "audit"):
            assert snapshot.extra["audit_failed"]
        if where == "before":
            runner.assert_not_called()
        if where in ("after", "audit", "aggregate"):
            assert snapshot.report.steps[0].metrics["bars_written"] == 2
        if where == "after":
            assert snapshot.db_delta["unavailable"]
        if where in ("before", "runner", "after"):
            stored = load_persisted_job_logs(db_path=tmp_path / "test.db")[0]
            assert stored.status == snapshot.status and "private" not in repr(stored)
        assert service.poll_notification()[1]
        assert not service.poll_notification()[1]
    assert service.submit_task("retry", lambda cb: PipelineReport())[0]
    assert finish(service).status == "completed"
    another = manager(tmp_path)
    assert another.submit_task("retry", lambda cb: PipelineReport())[0]
    assert finish(another).status == "completed"


@pytest.mark.parametrize("invalid", ["none", "missing_steps", "broken_metrics"])
def test_invalid_runner_result_stops_and_releases_reservation(tmp_path, invalid):
    service = manager(tmp_path)
    report = PipelineReport()
    if invalid == "missing_steps":
        del report.steps
    elif invalid == "broken_metrics":
        report.steps.append(PipelineStepResult("test", True, "ok", metrics=1))
    else:
        report = None
    assert service.submit_task("invalid", lambda cb: report)[0]
    assert finish(service).status == "failed"
    assert service.poll_notification()[1]
    assert not service.poll_notification()[1]
    assert service.submit_task("retry", lambda cb: PipelineReport())[0]
    assert finish(service).status == "completed"
