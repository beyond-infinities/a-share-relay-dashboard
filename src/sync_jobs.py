"""Async job manager with per-store process locks and dual-persistence audit logging."""

from __future__ import annotations

from contextlib import ExitStack
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
import threading
import time
import uuid
from typing import Any, Callable

from src.db import DEFAULT_DB_PATH
from src.history_store import DEFAULT_HISTORY_DB_PATH
from src.sync_meter import aggregate_traffic
from src.storage.store_locks import reserve_stores as _lock_stores
from src.job_logger import (
    JobLogRecord,
    _METRIC_LABELS,
    capture_db_state_snapshot,
    compute_db_delta,
    load_persisted_job_logs,
    persist_job_log,
    persist_job_start,
)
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
    job_type: str = "pipeline"
    trigger_source: str = "ui"
    params: dict[str, Any] = field(default_factory=dict)
    updates_summary: str = ""
    db_delta: dict[str, Any] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)


def _snapshot_from_log_record(rec: JobLogRecord) -> SyncJobSnapshot:
    # This conversion is only used for history loaded under the audit store
    # reservation. Restored starts never own a worker or publish notifications.
    if rec.status == "running":
        rec = replace(rec, status="failed", errors=["未收到结束回执，执行结果待核。"],
                      extra={**rec.extra, "awaiting_terminal": True})
    steps = [
        PipelineStepResult(
            stage=str(s.get("stage", "")),
            ok=bool(s.get("ok", True)),
            summary=str(s.get("summary", "")),
            warnings=list(s.get("warnings") or []),
            metrics=dict(s.get("metrics") or {}),
            elapsed_sec=float(s.get("elapsed_sec") or 0.0),
        )
        for s in rec.steps
    ]
    rep = PipelineReport(steps=steps, warnings=list(rec.warnings), errors=list(rec.errors)) if (steps or rec.warnings or rec.errors) else None
    return SyncJobSnapshot(
        job_id=rec.job_id,
        title=rec.title,
        status=rec.status,
        stage="已完成" if rec.status == "completed" else "执行异常",
        progress=1.0 if rec.status == "completed" else 0.0,
        detail=rec.updates_summary or (rec.errors[0] if rec.errors else f"耗时 {rec.elapsed_sec:.1f}s"),
        logs=list(rec.logs),
        started_at=rec.started_at,
        finished_at=rec.finished_at,
        elapsed_sec=rec.elapsed_sec,
        report=rep,
        error="; ".join(rec.errors) if rec.errors else None,
        job_type=rec.job_type,
        trigger_source=rec.trigger_source,
        params=dict(rec.params),
        updates_summary=rec.updates_summary,
        db_delta=dict(rec.db_delta),
        extra=dict(rec.extra),
    )


def _aggregate_step_metrics(report: PipelineReport | None) -> dict[str, Any]:
    if report is None:
        return {}
    agg: dict[str, Any] = {}
    synced_dates: list[str] = []
    updated_tables: list[str] = []
    updated_codes: list[str] = []
    for step in report.steps:
        m = step.metrics or {}
        for k, v in m.items():
            if k == "synced_dates" and isinstance(v, list):
                synced_dates.extend(str(x) for x in v if x)
            elif k == "updated_tables" and isinstance(v, list):
                updated_tables.extend(str(x) for x in v if x)
            elif k == "updated_codes" and isinstance(v, list):
                updated_codes.extend(str(x) for x in v if x)
            elif k not in ("traffic", "http_traffic"):
                agg[k] = v
    agg.update(aggregate_traffic(step.metrics for step in report.steps))
    if synced_dates:
        agg["synced_dates"] = sorted(set(synced_dates))
    if updated_tables:
        agg["updated_tables"] = list(dict.fromkeys(updated_tables))
    if updated_codes:
        agg["updated_codes"] = sorted(set(updated_codes))
    return agg


class SyncJobManager:
    """Thread-safe single-worker background job manager with optional SQLite + JSONL persistence.

    Serializes DuckDB/Baostock work while exposing live snapshots for polling and
    recording structured before/after DB change deltas on completion.
    """

    def __init__(
        self,
        max_history: int = 15,
        *,
        db_path: Path | str | None = None,
        history_db_path: Path | str | None = None,
        log_dir: Path | str | None = None,
        persist: bool | None = None,
        restore_history: bool = True,
    ) -> None:
        self._lock = threading.Lock()
        self._max_history = max(1, int(max_history))
        self._persist = bool(persist) if persist is not None else (db_path is not None)
        self._db_path: Path | str = db_path if db_path is not None else DEFAULT_DB_PATH
        self._history_db_path: Path | str = (
            history_db_path if history_db_path is not None else DEFAULT_HISTORY_DB_PATH
        )
        self._log_dir = log_dir
        self._active_job: SyncJobSnapshot | None = None
        self._active_start_ts: float = 0.0
        # Bound only by a trusted local launcher. Never accept callbacks from a job request.
        self.on_success: Callable[[], None] | None = None
        self._history: list[SyncJobSnapshot] = []
        # Only a live completion can publish a notification. Restored logs are audit history.
        self._pending_notification: SyncJobSnapshot | None = None
        self._notification_announced = False

        if self._persist and restore_history and Path(self._db_path).exists():
            try:
                # History hydration can run SQLite initialization. Skip it during another job.
                with _lock_stores(self._db_path):
                    persisted = load_persisted_job_logs(limit=self._max_history, db_path=self._db_path)
                self._history = [_snapshot_from_log_record(r) for r in persisted]
            except Exception:
                self._history = []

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
            job_type=snap.job_type,
            trigger_source=snap.trigger_source,
            params=dict(snap.params),
            updates_summary=snap.updates_summary,
            db_delta=dict(snap.db_delta),
            extra=dict(snap.extra),
        )

    def get_latest_snapshot(self) -> SyncJobSnapshot | None:
        with self._lock:
            if self._active_job is not None:
                return self._clone(self._active_job)
            if self._history:
                return self._clone(self._history[0])
            return None

    def poll_notification(self) -> tuple[SyncJobSnapshot | None, bool]:
        """Return progress or the latest pending result, claiming its first alert atomically."""
        with self._lock:
            if self._active_job is not None:
                return self._clone(self._active_job), False
            if self._pending_notification is None:
                return None, False
            first_alert = not self._notification_announced
            self._notification_announced = True
            return self._clone(self._pending_notification), first_alert

    def acknowledge_notification(self, job_id: str) -> None:
        """Dismiss only the result displayed to the caller, even if a newer job has finished."""
        with self._lock:
            if self._pending_notification is not None and self._pending_notification.job_id == job_id:
                self._pending_notification = None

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
                if len(self._active_job.logs) > 80:
                    self._active_job.logs = self._active_job.logs[-80:]

    def _finalize(
        self,
        job_id: str,
        *,
        locks: ExitStack,
        status: str,
        report: PipelineReport | None = None,
        error: str | None = None,
        before_snap: dict[str, Any] | None = None,
        after_snap: dict[str, Any] | None = None,
    ) -> None:
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        step_metrics = _aggregate_step_metrics(report)
        db_delta, updates_summary = (
            compute_db_delta(before_snap, after_snap, step_metrics=step_metrics)
            if (before_snap is not None and after_snap is not None)
            else ({"changes": {}, "updated_entities": {}, "step_metrics": step_metrics}, "")
        )

        if report is not None and db_delta.get("unavailable"):
            report.warnings.append("部分库状态采集失败或尚未建库，缺证项未计算增减。")
        record_to_persist: JobLogRecord | None = None
        with self._lock:
            if self._active_job is None or self._active_job.job_id != job_id:
                return
            snap = self._active_job
            snap.progress = 1.0 if status == "completed" else snap.progress
            snap.finished_at = now_str
            snap.elapsed_sec = round(max(0.0, time.perf_counter() - self._active_start_ts), 1)
            snap.report = report
            snap.error = error
            snap.updates_summary = updates_summary
            snap.db_delta = db_delta
            if status == "completed":
                snap.stage = "已完成"
                snap.detail = updates_summary or f"全部执行完毕（耗时 {snap.elapsed_sec:.1f}s）"
            elif error:
                snap.stage = "执行异常"
                snap.detail = error
            snap.logs.append(
                f"[{now_str[11:]}] 结束({status}) · 耗时 {snap.elapsed_sec:.1f}s"
                + (f" · {updates_summary}" if updates_summary else "")
            )
            if self._persist:
                steps_serialized = [
                    {
                        "stage": s.stage,
                        "ok": bool(s.ok),
                        "summary": s.summary,
                        "warnings": list(s.warnings),
                        "metrics": dict(s.metrics),
                        "elapsed_sec": float(s.elapsed_sec),
                    }
                    for s in (report.steps if report else [])
                ]
                record_to_persist = JobLogRecord(
                    job_id=snap.job_id,
                    title=snap.title,
                    status=status,
                    started_at=snap.started_at,
                    job_type=snap.job_type,
                    trigger_source=snap.trigger_source,
                    finished_at=snap.finished_at,
                    elapsed_sec=snap.elapsed_sec,
                    params=dict(snap.params),
                    steps=steps_serialized,
                    updates_summary=snap.updates_summary,
                    db_delta=dict(snap.db_delta),
                    logs=list(snap.logs),
                    warnings=list(report.warnings) if report else [],
                    errors=list(report.errors) if report else ([error] if error else []),
                    extra=dict(snap.extra),
                )

        # Persist audit record BEFORE flipping in-memory status to completed/failed so UI/restart hydration never races
        audit_failed = False
        if record_to_persist is not None:
            try:
                persist_job_log(
                    record_to_persist,
                    db_path=self._db_path,
                    log_dir=self._log_dir,
                )
            except BaseException:
                # Audit interruption cannot undo the runner's already verified result.
                audit_failed = True

        # Release only after audit persistence, before advertising a terminal snapshot.
        locks.close()
        observer_failed = False
        if status == "completed" and self.on_success is not None:
            try:
                self.on_success()
            except BaseException:
                # Even a launcher calling sys.exit() in this worker must not strand a running job.
                observer_failed = True
        with self._lock:
            if self._active_job is None or self._active_job.job_id != job_id:
                return
            if audit_failed:
                self._active_job.extra["audit_failed"] = True
            if observer_failed:
                self._active_job.extra["observer_failed"] = True
            self._publish_terminal(status)

    def _publish_terminal(self, status: str) -> None:
        """Called under self._lock after the worker releases its reservations."""
        self._active_job.status = status
        cloned = self._clone(self._active_job)
        self._history.insert(0, cloned)
        self._history = self._history[: self._max_history]
        self._pending_notification = cloned
        self._notification_announced = False
        self._active_job = None
        self._active_start_ts = 0.0

    def _interrupted(self, job_id: str, report: PipelineReport | None) -> None:
        """Last resort when even result aggregation or finalization could not finish."""
        with self._lock:
            snap = self._active_job
            if snap is None or snap.job_id != job_id:
                return
            message = "任务收尾中断，执行结果和写入范围待核。"
            snap.extra["audit_failed"] = True
            snap.finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            snap.elapsed_sec = round(max(0.0, time.perf_counter() - self._active_start_ts), 1)
            snap.stage, snap.error, snap.detail = "执行异常", message, message
            snap.report = PipelineReport(errors=[message])
            # The result object itself may be what failed. Copy only usable
            # evidence and never let a bad field strand the assignment.
            try:
                if isinstance(report, PipelineReport):
                    for step in report.steps:
                        if (isinstance(step, PipelineStepResult) and isinstance(step.metrics, dict)
                                and isinstance(step.warnings, list) and isinstance(step.elapsed_sec, (float, int))):
                            snap.report.steps.append(PipelineStepResult(**asdict(step)))
                    snap.report.warnings.extend(w for w in report.warnings if isinstance(w, str))
                    snap.report.errors.extend(e for e in report.errors if isinstance(e, str))
            except BaseException:
                pass
            snap.logs.append(message)
            self._publish_terminal("failed")

    def submit_task(
        self,
        title: str,
        runner: Callable[[Callable[[str, float, str], None]], PipelineReport],
        *,
        job_type: str = "maintenance",
        trigger_source: str = "ui",
        params: dict[str, Any] | None = None,
        extra: dict[str, Any] | None = None,
        db_path: Path | str | None = None,
        history_db_path: Path | str | None = None,
    ) -> tuple[bool, SyncJobSnapshot | str]:
        """Submit a background sync callable if no job is currently running."""
        snap_db = db_path if db_path is not None else self._db_path
        snap_hist = history_db_path if history_db_path is not None else self._history_db_path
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
                job_type=job_type,
                trigger_source=trigger_source,
                params=dict(params or {}),
                extra=dict(extra or {}),
            )
            # A path override can still leave the manager's SQLite audit store in use.
            try:
                stores = [snap_db, snap_hist]
                if self._persist:
                    stores.append(self._db_path)
                locks = _lock_stores(*stores)
            except (OSError, RuntimeError):
                return False, "同步库正被其他任务使用或无法加锁，本次未启动。请核对运行状态和目录权限。"
            self._active_job = snap
            self._active_start_ts = time.perf_counter()
            initial_copy = self._clone(snap)

        def _worker() -> None:
            rep = None
            try:
                with locks:
                    before_snap = after_snap = None
                    try:
                        if self._persist:
                            before_snap = capture_db_state_snapshot(snap_db, snap_hist)
                            persist_job_start(JobLogRecord(
                                job_id, title, "running", snap.started_at,
                                job_type=job_type, trigger_source=trigger_source,
                            ), db_path=self._db_path)
                        cb = lambda stage, pct, msg: self._update_progress(job_id, stage, pct, msg)
                        rep = runner(cb)
                        if not isinstance(rep, PipelineReport):
                            raise ValueError("任务未返回有效结果，写入范围待核。")
                    except BaseException as exc:
                        message = str(exc) if isinstance(exc, Exception) else "后台执行中断，写入范围待核。"
                        rep = PipelineReport(steps=[PipelineStepResult(title, False, message)], errors=[message])
                    if self._persist:
                        if not before_snap:
                            before_snap = dict.fromkeys(_METRIC_LABELS)
                            rep.warnings.append("未能采集任务开始时的库状态。")
                        try:
                            after_snap = capture_db_state_snapshot(snap_db, snap_hist)
                        except BaseException:
                            after_snap = dict.fromkeys(_METRIC_LABELS)
                            rep.warnings.append("未能采集任务结束时的库状态。")
                    self._finalize(
                        job_id,
                        locks=locks,
                        status="completed" if rep.all_ok else "failed",
                        report=rep,
                        error="; ".join(rep.errors) if rep.errors else None,
                        before_snap=before_snap,
                        after_snap=after_snap,
                    )
            except BaseException:
                # The thread boundary must also handle SystemExit from a runner or a hook.
                self._interrupted(job_id, rep)

        try:
            threading.Thread(target=_worker, name=f"sync-job-{job_id}", daemon=True).start()
        except Exception:
            locks.close()
            with self._lock:
                self._active_job = None
                self._active_start_ts = 0.0
            return False, "后台线程启动失败，本次未执行。"
        return True, initial_copy

    def submit_pipeline(
        self,
        title: str,
        options: PipelineOptions,
        *,
        bypass_proxy: bool = True,
        db_path: Path | str | None = None,
        history_db_path: Path | str | None = None,
        job_type: str = "pipeline",
        trigger_source: str = "ui",
        target_date: str | None = None,
    ) -> tuple[bool, SyncJobSnapshot | str]:
        """Submit a PipelineOptions execution asynchronously on the background thread."""
        eff_db = db_path if db_path is not None else self._db_path
        eff_hist = history_db_path if history_db_path is not None else self._history_db_path
        # The audit record and deferred runner must describe the same submission.
        options = deepcopy(options)
        params_dict = {**asdict(options), "bypass_proxy": bool(bypass_proxy)}
        date_args = {"target_date": target_date} if target_date is not None else {}
        params_dict.update(date_args)
        return self.submit_task(
            title,
            lambda cb: run_unified_sync_pipeline(
                options,
                bypass_proxy=bypass_proxy,
                db_path=eff_db,
                history_db_path=eff_hist,
                status_cb=cb,
                **date_args,
            ),
            job_type=job_type,
            trigger_source=trigger_source,
            params=params_dict,
            db_path=eff_db,
            history_db_path=eff_hist,
        )
