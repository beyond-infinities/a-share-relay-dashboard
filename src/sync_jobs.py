"""In-process asynchronous single-queue SyncJobManager for non-blocking Streamlit UI sync."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
import threading
import time
import uuid
from typing import Callable

from src.db import DEFAULT_DB_PATH
from src.history_store import DEFAULT_HISTORY_DB_PATH
from src.pipeline import (
    PipelineOptions,
    PipelineReport,
    PipelineStepResult,
    run_unified_sync_pipeline,
)


@dataclass
class SyncJobSnapshot:
    job_id: str
    title: str
    status: str  # "running" | "completed" | "failed"
    stage: str = "准备中"
    progress: float = 0.0
    detail: str = ""
    logs: list[str] = field(default_factory=list)
    started_at: str = ""
    finished_at: str | None = None
    elapsed_sec: float = 0.0
    report: PipelineReport | None = None
    error: str | None = None


class SyncJobManager:
    """Thread-safe single-worker background job manager.

    Prevents concurrent DuckDB/Baostock conflicts while keeping the Streamlit UI completely
    responsive during long sync jobs, exposing live snapshots for `@st.fragment` polling.
    """

    def __init__(self, max_history: int = 10) -> None:
        self._lock = threading.Lock()
        self._max_history = max(1, int(max_history))
        self._active_job: SyncJobSnapshot | None = None
        self._active_start_ts: float = 0.0
        self._history: list[SyncJobSnapshot] = []

    def is_running(self) -> bool:
        with self._lock:
            return self._active_job is not None and self._active_job.status == "running"

    def _clone(self, snap: SyncJobSnapshot) -> SyncJobSnapshot:
        elapsed = snap.elapsed_sec
        if snap.status == "running" and self._active_start_ts > 0:
            elapsed = max(0.0, time.perf_counter() - self._active_start_ts)
        return SyncJobSnapshot(
            job_id=snap.job_id,
            title=snap.title,
            status=snap.status,
            stage=snap.stage,
            progress=snap.progress,
            detail=snap.detail,
            logs=list(snap.logs),
            started_at=snap.started_at,
            finished_at=snap.finished_at,
            elapsed_sec=round(elapsed, 1),
            report=snap.report,
            error=snap.error,
        )

    def get_latest_snapshot(self) -> SyncJobSnapshot | None:
        with self._lock:
            if self._active_job is not None:
                return self._clone(self._active_job)
            if self._history:
                return self._clone(self._history[0])
            return None

    def get_history(self) -> list[SyncJobSnapshot]:
        with self._lock:
            out: list[SyncJobSnapshot] = []
            if self._active_job is not None:
                out.append(self._clone(self._active_job))
            out.extend(self._clone(h) for h in self._history)
            return out[: self._max_history]

    def _update_progress(self, job_id: str, stage: str, pct: float, detail: str) -> None:
        now_hms = datetime.now().strftime("%H:%M:%S")
        with self._lock:
            if self._active_job is None or self._active_job.job_id != job_id:
                return
            self._active_job.stage = stage
            self._active_job.progress = max(0.0, min(1.0, float(pct)))
            self._active_job.detail = detail
            entry = f"[{now_hms}] {stage}: {detail}"
            if not self._active_job.logs or self._active_job.logs[-1] != entry:
                self._active_job.logs.append(entry)
                if len(self._active_job.logs) > 60:
                    self._active_job.logs = self._active_job.logs[-60:]

    def _finalize(
        self,
        job_id: str,
        *,
        status: str,
        report: PipelineReport | None = None,
        error: str | None = None,
    ) -> None:
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock:
            if self._active_job is None or self._active_job.job_id != job_id:
                return
            snap = self._active_job
            snap.status = status
            snap.progress = 1.0 if status == "completed" else snap.progress
            snap.finished_at = now_str
            snap.elapsed_sec = round(max(0.0, time.perf_counter() - self._active_start_ts), 1)
            snap.report = report
            snap.error = error
            if status == "completed":
                snap.stage = "已完成"
                snap.detail = f"全部执行完毕（耗时 {snap.elapsed_sec:.1f}s）"
            elif error:
                snap.stage = "执行异常"
                snap.detail = error
            self._history.insert(0, self._clone(snap))
            self._history = self._history[: self._max_history]
            self._active_job = None
            self._active_start_ts = 0.0

    def submit_task(
        self,
        title: str,
        runner: Callable[[Callable[[str, float, str], None]], PipelineReport],
    ) -> tuple[bool, SyncJobSnapshot | str]:
        """Submit a background sync callable if no job is currently running."""
        with self._lock:
            if self._active_job is not None and self._active_job.status == "running":
                return False, f"后台已有任务「{self._active_job.title}」正在运行，请等待其完成后再启动新任务。"
            job_id = uuid.uuid4().hex[:10]
            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            snap = SyncJobSnapshot(
                job_id=job_id,
                title=title,
                status="running",
                stage="启动中",
                progress=0.02,
                detail="后台任务已加入执行线程...",
                logs=[f"[{now_str[11:]}] 已启动后台任务：{title}"],
                started_at=now_str,
            )
            self._active_job = snap
            self._active_start_ts = time.perf_counter()
            initial_copy = self._clone(snap)

        def _worker() -> None:
            try:
                cb = lambda stage, pct, msg: self._update_progress(job_id, stage, pct, msg)
                rep = runner(cb)
                final_status = "completed" if rep.all_ok else "failed"
                err_msg = "; ".join(rep.errors) if rep.errors else None
                self._finalize(job_id, status=final_status, report=rep, error=err_msg)
            except Exception as exc:
                err_txt = str(exc)
                rep = PipelineReport(
                    steps=[PipelineStepResult(title, False, err_txt)],
                    errors=[err_txt],
                )
                self._finalize(job_id, status="failed", report=rep, error=err_txt)

        t = threading.Thread(target=_worker, name=f"sync-job-{job_id}", daemon=True)
        t.start()
        return True, initial_copy

    def submit_pipeline(
        self,
        title: str,
        options: PipelineOptions,
        *,
        bypass_proxy: bool = True,
        db_path: Path | str = DEFAULT_DB_PATH,
        history_db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
    ) -> tuple[bool, SyncJobSnapshot | str]:
        """Submit a PipelineOptions execution asynchronously on the background thread."""
        return self.submit_task(
            title,
            lambda cb: run_unified_sync_pipeline(
                options,
                bypass_proxy=bypass_proxy,
                db_path=db_path,
                history_db_path=history_db_path,
                status_cb=cb,
            ),
        )
