"""Extensible dual-persistence job logger (SQLite `sync_job_logs` + monthly JSONL files).

Records structured execution history, step-level metrics, and exact before/after database
change deltas (`db_delta`) for every pipeline run, Stage 4 rebuild, maintenance task, and
single-stock K-line gap fill. Designed with `schema_version` + `extra` payload for smooth
forward extensibility.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import datetime
import json
import sqlite3
from pathlib import Path
import threading
from typing import Any
import uuid

from src.config import get_default_log_dir
from src.db import DEFAULT_DB_PATH, get_connection, init_db
from src.history_store import DEFAULT_HISTORY_DB_PATH, get_history_connection
from src.sync_meter import transfer_label

LOG_SCHEMA_VERSION = 1

JOB_TYPE_LABELS: dict[str, str] = {
    "pipeline": "统一流水线",
    "stage4": "第四步波段/5m",
    "single_stock_kline": "单股K线补齐",
    "custom_theme": "精选题材重算",
    "maintenance": "单步维护",
}

_METRIC_LABELS: dict[str, str] = {
    "market_days": "盘后库交易日数",
    "market_max_date": "盘后库最新日",
    "trade_executions_count": "交割单流水数",
    "round_trips_count": "交割单回合数",
    "daily_bars_count": "历史日线条数",
    "daily_bars_max_date": "历史日线最新日",
    "f10_stocks": "F10打标股数",
    "custom_themes": "自定义精选题材数",
    "theme_waves_count": "主线波段数",
    "dragon_candidates_count": "剪枝龙头记录数",
    "bars_5m_pairs": "5m分歧日缓存组数",
    "index_bars_count": "监管基准指数条数",
    "index_max_date": "监管基准最新日",
    "qfq_candidates_count": "异动前复权条数",
    "qfq_max_date": "异动前复权最新日",
}

_SENSITIVE_KEY_TOKENS = ("webhook", "token", "secret", "password", "passwd", "apikey", "api_key", "proxy")
_JSONL_WRITE_LOCK = threading.Lock()


def checked_delta(delta: dict) -> dict:
    """Project old, ambiguous zero counters as unknown without modifying the saved log."""
    if not isinstance(delta, dict):
        return {}
    changes = delta.get("changes") or {}
    if not isinstance(changes, dict):
        return {"changes": {}, "unavailable": list(_METRIC_LABELS)}
    unknown = {k for k in _METRIC_LABELS if k in (delta.get("unavailable") or [])}
    unknown.update(k for k, item in changes.items() if not isinstance(item, dict))
    if delta.get("verified_changes") is not True:
        unknown.update(k for k, item in changes.items() if isinstance(item, dict)
                       and any(item.get(side) in (0, "", None) for side in ("before", "after")))
    return dict(delta, changes={k: item for k, item in changes.items() if k not in unknown},
                unavailable=[k for k in _METRIC_LABELS if k in unknown])


def unavailable_label(delta: dict) -> str:
    labels = [label for k, label in _METRIC_LABELS.items() if k in delta.get("unavailable", [])]
    return "未计算增减，库状态待核 · " + "、".join(labels) if labels else ""


def sanitize_log_payload(obj: Any) -> Any:
    """Recursively mask sensitive fields (webhooks, tokens, proxy URLs) before persisting logs."""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            key_s = str(k)
            if any(tok in key_s.lower() for tok in _SENSITIVE_KEY_TOKENS) and v:
                cleaned[key_s] = "<masked>"
            else:
                cleaned[key_s] = sanitize_log_payload(v)
        return cleaned
    if isinstance(obj, (list, tuple)):
        return [sanitize_log_payload(item) for item in obj]
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return str(obj)


@dataclass
class JobLogRecord:
    """Canonical versioned structured log record persisted to both SQLite and JSONL."""

    job_id: str
    title: str
    status: str  # "running" | "completed" | "failed"
    started_at: str
    schema_version: int = LOG_SCHEMA_VERSION
    job_type: str = "pipeline"
    trigger_source: str = "ui"
    finished_at: str | None = None
    elapsed_sec: float = 0.0
    params: dict[str, Any] = field(default_factory=dict)
    steps: list[dict[str, Any]] = field(default_factory=list)
    updates_summary: str = ""
    db_delta: dict[str, Any] = field(default_factory=dict)
    logs: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        raw = asdict(self)
        raw["params"] = sanitize_log_payload(raw["params"])
        raw["extra"] = sanitize_log_payload(raw["extra"])
        return raw

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "JobLogRecord":
        return cls(
            job_id=str(data.get("job_id") or ""),
            title=str(data.get("title") or ""),
            status=str(data.get("status") or "completed"),
            started_at=str(data.get("started_at") or ""),
            schema_version=int(data.get("schema_version") or LOG_SCHEMA_VERSION),
            job_type=str(data.get("job_type") or "pipeline"),
            trigger_source=str(data.get("trigger_source") or "ui"),
            finished_at=data.get("finished_at"),
            elapsed_sec=float(data.get("elapsed_sec") or 0.0),
            params=dict(data.get("params") or {}),
            steps=list(data.get("steps") or []),
            updates_summary=str(data.get("updates_summary") or ""),
            db_delta=dict(data.get("db_delta") or {}),
            logs=list(data.get("logs") or []),
            warnings=list(data.get("warnings") or []),
            errors=list(data.get("errors") or []),
            extra=dict(data.get("extra") or {}),
        )

    def to_markdown(self) -> str:
        """Render a clean, shareable Markdown summary report of the job run and its DB updates."""
        lines = [
            f"# 任务执行报告：{self.title}",
            "",
            f"- **Job ID**: `{self.job_id}` (Schema v{self.schema_version})",
            f"- **类型 / 来源**: `{JOB_TYPE_LABELS.get(self.job_type, self.job_type)}` / `{self.trigger_source}`",
            f"- **状态**: `{self.status}` · 耗时 **{self.elapsed_sec:.1f}s**",
            f"- **时间**: `{self.started_at}` → `{self.finished_at or '-'}`",
            f"- **本次数据更新摘要**: {self.updates_summary or '无显式变更'}",
        ]
        if self.extra.get("audit_failed") is True:
            lines.append("任务日志未完整确认，请核对月度日志。")
        if self.extra.get("awaiting_terminal") is True:
            lines.append("未收到结束回执，执行结果待核。")
        delta = checked_delta(self.db_delta)
        if label := unavailable_label(delta):
            lines.append(label)
        changes = delta.get("changes")
        if changes:
            lines.extend(["", "## 数据变更明细 (Before → After)", "", "| 指标 | 执行前 | 执行后 | 变化 |", "| :--- | :---: | :---: | :---: |"])
            for k, item in changes.items():
                lbl = item.get("label", k)
                b_v = item.get("before", "-")
                a_v = item.get("after", "-")
                d_v = item.get("delta")
                d_str = f"{d_v:+}" if isinstance(d_v, int) else ("更新" if b_v != a_v else "-")
                lines.append(f"| {lbl} | {b_v} | {a_v} | {d_str} |")
        if self.steps:
            lines.extend(["", "## 分步执行结果", ""])
            for st_item in self.steps:
                icon = "✅" if st_item.get("ok", True) else "❌"
                t_sec = st_item.get("elapsed_sec")
                t_tag = f" ({float(t_sec):.1f}s)" if t_sec is not None else ""
                lines.append(f"- {icon} **{st_item.get('stage', '')}**{t_tag}：{st_item.get('summary', '')}")
                if transfer := transfer_label(st_item.get("metrics") or {}):
                    lines.append(transfer)
        if self.warnings:
            lines.extend(["", f"## 警告 ({len(self.warnings)} 条)", ""])
            for w in self.warnings[:20]:
                lines.append(f"- ⚠️ {w}")
        if self.errors:
            lines.extend(["", f"## 错误 ({len(self.errors)} 条)", ""])
            for e in self.errors[:20]:
                lines.append(f"- ❌ {e}")
        return "\n".join(lines)


def capture_db_state_snapshot(
    db_path: Path | str = DEFAULT_DB_PATH,
    history_db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> dict[str, Any]:
    """Capture lightweight (~40ms) pre/post counters and latest dates across SQLite + DuckDB."""
    snap: dict[str, Any] = dict.fromkeys(_METRIC_LABELS)

    def probe(conn, queries):
        for keys, sql in queries:
            try:
                snap.update(zip(keys, conn.execute(sql).fetchone(), strict=True))
            except Exception:
                # One missing table must not hide other independently verified counts.
                continue

    counts = "SELECT COUNT(*), COALESCE(MAX(trade_date), '') FROM "
    try:
        uri = Path(db_path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1)) as conn:
            probe(conn, [
                (("market_days", "market_max_date"), counts + "daily_summary"),
                (("trade_executions_count",), "SELECT COUNT(*) FROM trade_executions"),
                (("round_trips_count",), "SELECT COUNT(*) FROM trade_round_trips"),
            ])
    except (OSError, sqlite3.Error):
        pass

    try:
        if Path(history_db_path).is_file():
            with get_history_connection(history_db_path, read_only=True) as conn:
                probe(conn, [
                    (("daily_bars_count", "daily_bars_max_date"), counts + "daily_bars"),
                    (("f10_stocks",), "SELECT COUNT(*) FROM stock_f10_checkpoint"),
                    (("custom_themes",), "SELECT COUNT(*) FROM concept_meta WHERE starts_with(concept_code, 'CUSTOM_')"),
                    (("theme_waves_count",), "SELECT COUNT(*) FROM theme_waves"),
                    (("dragon_candidates_count",), "SELECT COUNT(*) FROM dragon_candidates"),
                    (("bars_5m_pairs",), "SELECT COUNT(*) FROM (SELECT DISTINCT trade_date, code FROM bars_5m)"),
                    (("index_bars_count", "index_max_date"), counts + "index_daily_bars"),
                    (("qfq_candidates_count", "qfq_max_date"), counts + "recent_qfq_bars"),
                ])
    except Exception:
        # An unavailable store is not an empty store.
        pass
    return snap


def compute_db_delta(
    before: dict[str, Any],
    after: dict[str, Any],
    step_metrics: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str]:
    """Compute structured before->after diff dict and a concise human-readable update summary."""
    changes: dict[str, dict[str, Any]] = {}
    summary_parts: list[str] = []
    unavailable = []

    for key, label in _METRIC_LABELS.items():
        b_val = before.get(key)
        a_val = after.get(key)
        if b_val is None or a_val is None:
            if key in before or key in after:
                unavailable.append(key)
            continue
        if b_val == a_val:
            continue
        entry: dict[str, Any] = {"label": label, "before": b_val, "after": a_val}
        if isinstance(b_val, int) and isinstance(a_val, int):
            delta = a_val - b_val
            entry["delta"] = delta
            summary_parts.append(f"{label} {delta:+,}")
        else:
            summary_parts.append(f"{label} {b_val or '-'}→{a_val or '-'}")
        changes[key] = entry

    metrics_clean = sanitize_log_payload(step_metrics or {})
    updated_entities: dict[str, Any] = {}
    for ent_key in ("synced_dates", "updated_codes", "updated_tables"):
        if ent_key in metrics_clean and metrics_clean[ent_key]:
            updated_entities[ent_key] = metrics_clean[ent_key]

    if not summary_parts and updated_entities:
        if "synced_dates" in updated_entities:
            summary_parts.append(f"同步日期 {', '.join(str(x) for x in updated_entities['synced_dates'][:5])}")
        if "updated_codes" in updated_entities:
            summary_parts.append(f"更新标的 {', '.join(str(x) for x in updated_entities['updated_codes'][:5])}")

    if unavailable:
        summary_parts.insert(0, f"{len(unavailable)} 项库状态待核")
    summary_text = " | ".join(summary_parts[:6]) if summary_parts else "可核计数无变化"
    delta_payload = {
        "changes": changes,
        "verified_changes": True,
        "unavailable": unavailable,
        "updated_entities": updated_entities,
        "step_metrics": metrics_clean,
    }
    return delta_payload, summary_text


def _jsonl_path_for_timestamp(started_at: str, log_dir: Path) -> Path:
    ym = started_at[:7].replace("-", "") if len(started_at) >= 7 else datetime.now().strftime("%Y%m")
    if len(ym) != 6 or not ym.isdigit():
        ym = datetime.now().strftime("%Y%m")
    return log_dir / f"sync_jobs_{ym}.jsonl"


def _write_index(payload: dict, db_path: Path | str) -> int:
    # 1. SQLite indexed storage (for instant UI history/filtering across restarts)
    init_db(db_path)
    with get_connection(db_path) as conn:
        row = conn.execute(
            """
            INSERT OR REPLACE INTO sync_job_logs (
                job_id, schema_version, job_type, trigger_source, title, status,
                started_at, finished_at, elapsed_sec,
                params_json, steps_json, updates_summary, db_delta_json,
                logs_json, warnings_json, errors_json, extra_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload["job_id"],
                int(payload["schema_version"]),
                payload["job_type"],
                payload["trigger_source"],
                payload["title"],
                payload["status"],
                payload["started_at"],
                payload["finished_at"],
                float(payload["elapsed_sec"]),
                json.dumps(payload["params"], ensure_ascii=False),
                json.dumps(payload["steps"], ensure_ascii=False),
                payload["updates_summary"],
                json.dumps(payload["db_delta"], ensure_ascii=False),
                json.dumps(payload["logs"], ensure_ascii=False),
                json.dumps(payload["warnings"], ensure_ascii=False),
                json.dumps(payload["errors"], ensure_ascii=False),
                json.dumps(payload["extra"], ensure_ascii=False),
            ),
        )
        return row.lastrowid


def persist_job_start(record: JobLogRecord, *, db_path: Path | str) -> None:
    """Record just the start in SQLite. JSONL only receives the terminal report."""
    if record.status != "running":
        raise ValueError("仅允许记录启动状态")
    payload = record.to_dict()
    payload["extra"] = {"awaiting_terminal": True}
    _write_index(payload, db_path)


def persist_job_log(
    record: JobLogRecord,
    *,
    db_path: Path | str = DEFAULT_DB_PATH,
    log_dir: Path | str | None = None,
) -> Path | None:
    """Leave an explicit pending marker until the independent JSONL append returns."""
    payload = record.to_dict()
    pending = {**payload["extra"], "audit_failed": True}
    row_id = _write_index({**payload, "extra": pending}, db_path)

    # 2. Append-only monthly JSONL flat file (human-inspectable & externally parseable)
    resolved_log_dir = Path(log_dir) if log_dir is not None else get_default_log_dir()
    resolved_log_dir.mkdir(parents=True, exist_ok=True)
    jsonl_file = _jsonl_path_for_timestamp(payload["started_at"], resolved_log_dir)
    line = json.dumps(payload, ensure_ascii=False)
    with _JSONL_WRITE_LOCK:
        with jsonl_file.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    # Only acknowledge our row. Never retry an append of uncertain outcome.
    with get_connection(db_path) as conn:
        result = conn.execute(
            "UPDATE sync_job_logs SET extra_json=? WHERE rowid=? AND job_id=? AND extra_json=?",
            (json.dumps(payload["extra"], ensure_ascii=False), row_id, payload["job_id"],
             json.dumps(pending, ensure_ascii=False)),
        )
        if result.rowcount != 1:
            raise RuntimeError("任务审计记录已变化，请核对月度日志")
    return jsonl_file


def _safe_json_load(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        value = json.loads(raw)
        return value if isinstance(value, type(default)) else default
    except Exception:
        return default


def load_persisted_job_logs(
    *,
    limit: int = 50,
    job_type: str | None = None,
    status: str | None = None,
    db_path: Path | str = DEFAULT_DB_PATH,
) -> list[JobLogRecord]:
    """Query persisted sync/maintenance job history from SQLite ordered newest first."""
    if not Path(db_path).exists():
        return []
    init_db(db_path)
    clauses: list[str] = []
    params: list[Any] = []
    if job_type and job_type != "all":
        clauses.append("job_type = ?")
        params.append(str(job_type))
    if status and status != "all":
        clauses.append("status = ?")
        params.append(str(status))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, int(limit)))

    with get_connection(db_path) as conn:
        rows = conn.execute(
            f"""
            SELECT job_id, schema_version, job_type, trigger_source, title, status,
                   started_at, finished_at, elapsed_sec,
                   params_json, steps_json, updates_summary, db_delta_json,
                   logs_json, warnings_json, errors_json, extra_json
            FROM sync_job_logs
            {where}
            ORDER BY started_at DESC, rowid DESC
            LIMIT ?
            """,
            params,
        ).fetchall()

    records: list[JobLogRecord] = []
    for r in rows:
        delta = checked_delta(_safe_json_load(r["db_delta_json"], {}))
        summary = str(r["updates_summary"] or "")
        if delta.get("unavailable") and not delta.get("verified_changes"):
            summary = "旧日志的部分库状态待核"
        records.append(
            JobLogRecord(
                job_id=str(r["job_id"]),
                schema_version=int(r["schema_version"] or LOG_SCHEMA_VERSION),
                job_type=str(r["job_type"] or "pipeline"),
                trigger_source=str(r["trigger_source"] or "ui"),
                title=str(r["title"] or ""),
                status=str(r["status"] or "completed"),
                started_at=str(r["started_at"] or ""),
                finished_at=r["finished_at"],
                elapsed_sec=float(r["elapsed_sec"] or 0.0),
                params=_safe_json_load(r["params_json"], {}),
                steps=_safe_json_load(r["steps_json"], []),
                updates_summary=summary,
                db_delta=delta,
                logs=_safe_json_load(r["logs_json"], []),
                warnings=_safe_json_load(r["warnings_json"], []),
                errors=_safe_json_load(r["errors_json"], []),
                extra=_safe_json_load(r["extra_json"], {}),
            )
        )
    return records


def record_standalone_job_log(
    *,
    title: str,
    job_type: str,
    trigger_source: str,
    status: str,
    started_at: str,
    elapsed_sec: float,
    params: dict[str, Any] | None = None,
    steps: list[dict[str, Any]] | None = None,
    before_snap: dict[str, Any] | None = None,
    after_snap: dict[str, Any] | None = None,
    step_metrics: dict[str, Any] | None = None,
    logs: list[str] | None = None,
    warnings: list[str] | None = None,
    errors: list[str] | None = None,
    extra: dict[str, Any] | None = None,
    db_path: Path | str = DEFAULT_DB_PATH,
    log_dir: Path | str | None = None,
) -> JobLogRecord:
    """Create and persist a structured job log for synchronous or standalone DB write operations."""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    db_delta, updates_summary = compute_db_delta(
        before_snap or {},
        after_snap or {},
        step_metrics=step_metrics,
    )
    rec = JobLogRecord(
        job_id=uuid.uuid4().hex[:10],
        title=title,
        status=status,
        started_at=started_at,
        job_type=job_type,
        trigger_source=trigger_source,
        finished_at=now_str,
        elapsed_sec=round(max(0.0, float(elapsed_sec)), 2),
        params=dict(params or {}),
        steps=list(steps or []),
        updates_summary=updates_summary,
        db_delta=db_delta,
        logs=list(logs or []),
        warnings=list(warnings or []),
        errors=list(errors or []),
        extra=dict(extra or {}),
    )
    persist_job_log(rec, db_path=db_path, log_dir=log_dir)
    return rec
