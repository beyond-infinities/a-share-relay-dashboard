"""Build and persist a local, repeatable post-close review draft.

The draft is deliberately separate from the user-authored report and discussion
sidecar. It is safe to rerun for an explicitly selected trading day and never
replaces a confirmed report or personal note.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sqlite3
import stat
from typing import Any

import pandas as pd

from src.config import load_local_config
from src.review_report import SECTION_TITLES, _unique_fields, _valid_date
from src.storage.sqlite_trades import load_trade_executions


SCHEMA_VERSION = 1
MAX_BYTES = 64 * 1024
_SECTION_KEYS = tuple(SECTION_TITLES)


@dataclass(frozen=True)
class ReviewDraft:
    status: str
    trade_date: str = ""
    source_revision: str = ""
    generated_at: str = ""
    sections: tuple[tuple[str, str], ...] = ()
    warnings: tuple[str, ...] = ()
    intraday: dict[str, Any] | None = None


@dataclass(frozen=True)
class DraftWriteResult:
    status: str
    trade_date: str
    path: Path | None = None
    source_revision: str = ""
    warnings: tuple[str, ...] = ()


def _draft_path(data_dir: Path, trade_date: str) -> Path:
    if not _valid_date(trade_date):
        raise ValueError("invalid_date")
    root = data_dir.resolve()
    if root.as_posix().startswith("//"):
        raise OSError("network_path")
    folder = root / "review_reports"
    target = folder / f"{trade_date}.draft.json"
    for entry in (root, folder):
        if entry.exists():
            info = entry.lstat()
            if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise OSError("unsafe_path")
    return target


def _configured_draft_path(trade_date: str) -> Path:
    cfg = load_local_config()
    target = _draft_path(cfg.data_dir, trade_date)
    for blocked in cfg.forbidden_legacy_paths:
        forbidden = (cfg.repo_root / blocked).resolve()
        if target.is_relative_to(forbidden):
            raise OSError("forbidden_path")
    return target


def _read(path: Path, trade_date: str) -> ReviewDraft:
    try:
        raw = path.read_bytes()
        if len(raw) > MAX_BYTES:
            return ReviewDraft("invalid", trade_date)
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_fields)
        if not isinstance(data, dict) or set(data) != {
            "schema_version", "trade_date", "source_revision", "generated_at",
            "sections", "warnings", "intraday",
        }:
            return ReviewDraft("invalid", trade_date)
        if data["schema_version"] != SCHEMA_VERSION or data["trade_date"] != trade_date:
            return ReviewDraft("invalid", trade_date)
        if not isinstance(data["source_revision"], str) or len(data["source_revision"]) != 64:
            return ReviewDraft("invalid", trade_date)
        if not isinstance(data["generated_at"], str) or not data["generated_at"].strip():
            return ReviewDraft("invalid", trade_date)
        sections = data["sections"]
        if not isinstance(sections, dict) or set(sections) != set(_SECTION_KEYS):
            return ReviewDraft("invalid", trade_date)
        if any(not isinstance(value, str) or not value.strip() or "\x00" in value for value in sections.values()):
            return ReviewDraft("invalid", trade_date)
        warnings = data["warnings"]
        if not isinstance(warnings, list) or any(not isinstance(item, str) for item in warnings):
            return ReviewDraft("invalid", trade_date)
        if not isinstance(data["intraday"], dict):
            return ReviewDraft("invalid", trade_date)
        return ReviewDraft(
            "ready", trade_date, data["source_revision"], data["generated_at"],
            tuple((key, sections[key]) for key in _SECTION_KEYS), tuple(warnings), data["intraday"],
        )
    except FileNotFoundError:
        return ReviewDraft("missing", trade_date)
    except (OSError, UnicodeError, ValueError, TypeError, RecursionError):
        return ReviewDraft("unreadable", trade_date)


def load_review_draft(trade_date: str, *, data_dir: Path | None = None) -> ReviewDraft:
    """Read only the selected day's draft without creating directories or files."""
    if not _valid_date(trade_date):
        return ReviewDraft("invalid", str(trade_date or ""))
    try:
        path = _draft_path(data_dir, trade_date) if data_dir is not None else _configured_draft_path(trade_date)
        return _read(path, trade_date)
    except (OSError, ValueError):
        return ReviewDraft("unreadable", trade_date)


def _value(summary: dict[str, Any], key: str, fallback: str = "待核") -> str:
    value = summary.get(key)
    if value is None or (isinstance(value, float) and pd.isna(value)) or value == "":
        return fallback
    return str(value)


def _records(df: Any, columns: tuple[str, ...], limit: int = 100) -> list[list[Any]]:
    if not isinstance(df, pd.DataFrame) or df.empty:
        return []
    rows: list[list[Any]] = []
    for _, row in df.head(limit).iterrows():
        values = []
        for column in columns:
            value = row.get(column)
            if pd.isna(value) if not isinstance(value, (list, dict, tuple)) else False:
                value = None
            if hasattr(value, "item"):
                value = value.item()
            values.append(value)
        rows.append(values)
    return rows


def _top_codes(zt_df: Any) -> tuple[list[str], list[str]]:
    if not isinstance(zt_df, pd.DataFrame) or zt_df.empty or "code" not in zt_df.columns:
        return [], []
    frame = zt_df.copy()
    height = frame["lianban_count"] if "lianban_count" in frame.columns else pd.Series(0, index=frame.index)
    seal = frame["seal_amount"] if "seal_amount" in frame.columns else pd.Series(0, index=frame.index)
    frame["_height"] = pd.to_numeric(height, errors="coerce").fillna(0)
    frame["_seal"] = pd.to_numeric(seal, errors="coerce").fillna(0)
    frame["_code"] = frame["code"].astype(str).str.zfill(6)
    frame = frame.sort_values(["_height", "_seal", "_code"], ascending=[False, False, True])
    codes = list(dict.fromkeys(frame["_code"].tolist()))
    return codes[:10], codes[10:]


def _intraday_snapshot(data_dir: Path, trade_date: str, zt_df: Any) -> tuple[dict[str, Any], list[str]]:
    requested, overflow = _top_codes(zt_df)
    cached, missing = [], []
    for code in requested:
        path = data_dir / "review_intraday" / trade_date / f"{code}.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            valid = (
                isinstance(payload, dict) and payload.get("schema_version") == 1
                and payload.get("trade_date") == trade_date and payload.get("code") == code
                and isinstance(payload.get("bars"), list) and bool(payload["bars"])
            )
        except (FileNotFoundError, OSError, ValueError, UnicodeError, TypeError):
            valid = False
        (cached if valid else missing).append(code)
    warnings = []
    if missing:
        warnings.append("前10只分时尚未齐备，需按需补取后再核对分时证据。")
    if overflow:
        warnings.append(f"候选股超过前10只，暂未请求其余 {len(overflow)} 只分时数据。")
    return {
        "limit": 10,
        "requested_codes": requested,
        "cached_codes": cached,
        "missing_codes": missing,
        "overflow_codes": overflow,
    }, warnings


def _build_payload(trade_date: str, day_data: dict[str, Any], data_dir: Path) -> tuple[dict[str, Any], tuple[str, ...]]:
    summary = day_data.get("summary") if isinstance(day_data, dict) else None
    summary = summary if isinstance(summary, dict) else {}
    if summary.get("trade_date") not in (None, "", trade_date):
        raise ValueError("date_mismatch")
    zt_df = day_data.get("zt_pool") if isinstance(day_data, dict) else None
    prev_df = day_data.get("prev_zt_pool") if isinstance(day_data, dict) else None
    promo_df = day_data.get("tier_promotions") if isinstance(day_data, dict) else None
    for frame in (zt_df, prev_df, promo_df):
        if isinstance(frame, pd.DataFrame) and "trade_date" in frame.columns and not frame.empty:
            dates = frame["trade_date"].dropna().astype(str).unique().tolist()
            if any(value != trade_date for value in dates):
                raise ValueError("date_mismatch")
    intraday, intraday_warnings = _intraday_snapshot(data_dir, trade_date, zt_df)
    warnings = list(intraday_warnings)
    if not summary:
        warnings.append("缺少当日盘后汇总，五段草稿仅保留缺项说明。")
    if not isinstance(zt_df, pd.DataFrame) or zt_df.empty:
        warnings.append("涨停池缺失，接力与题材结论待核。")

    trade_rows = pd.DataFrame()
    market_db = data_dir / "market.db"
    if market_db.is_file():
        try:
            all_trades = load_trade_executions(market_db)
            if not all_trades.empty and "trade_date" in all_trades.columns:
                trade_rows = all_trades[all_trades["trade_date"].astype(str) == trade_date]
        except (OSError, ValueError, TypeError, sqlite3.Error):
            warnings.append("成交库读取失败，个人交易段待核。")
    trade_status = "已找到当日成交记录，仍需结合交割单和决策时间逐项核对。" if not trade_rows.empty else (
        "成交资料未核对，不能据此认定无交易。"
    )
    sections = {
        "market": (
            f"数据日 {trade_date}。涨停 {_value(summary, 'zt_count')} 家，跌停 {_value(summary, 'dt_count')} 家，"
            f"最高连板 {_value(summary, 'max_height')} 板。以上为已入库盘后汇总，缺失字段保留为待核。"
        ),
        "relay": (
            f"连板家数 {_value(summary, 'lianban_count')}，最高板 {_value(summary, 'max_height')}。"
            f"昨日连板样本状态 {_value(summary, 'prev_lb_sample_status', '待核')}，"
            "本段只描述可核样本，不把首板或其他涨停群体替代为连板反馈。"
        ),
        "themes": (
            "涨停池中的行业、当日归因和概念证据需要逐股核对。"
            f"当前可见涨停样本 {_value(summary, 'zt_count')} 家，题材强弱暂不据缺证推断。"
        ),
        "trades": f"{trade_status} 不补造决策动机。如有交割单或截图，后续按既有授权流程逐项核对。",
        "outlook": (
            "次日预案为待确认草稿。仅保留可观察的条件和失效条件，"
            "不构成交易授权，不替代用户确认。"
        ),
    }
    if isinstance(prev_df, pd.DataFrame) and not prev_df.empty:
        sections["relay"] += f"当前昨日涨停池记录 {len(prev_df)} 行，实际可比性仍以样本状态为准。"
    if isinstance(promo_df, pd.DataFrame) and not promo_df.empty:
        sections["relay"] += f"晋级统计记录 {len(promo_df)} 行。"

    fingerprint_input = dict(
        trade_date=trade_date,
        summary={key: summary.get(key) for key in sorted(summary) if key in {
            "zt_count", "dt_count", "lianban_count", "max_height", "prev_lb_sample_status",
        }},
        pools={
            "zt": _records(zt_df, ("code", "lianban_count", "seal_amount"), 50),
            "prev": _records(prev_df, ("code", "yesterday_lianban", "today_promoted", "pct_chg"), 50),
            "promotions": _records(promo_df, ("from_tier", "promotion_rate"), 20),
        },
        sections=sections,
        intraday=intraday,
        warnings=warnings,
    )
    source_revision = hashlib.sha256(
        json.dumps(fingerprint_input, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    payload = {
        "schema_version": SCHEMA_VERSION,
        "trade_date": trade_date,
        "source_revision": source_revision,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "sections": sections,
        "warnings": warnings,
        "intraday": intraday,
    }
    return payload, tuple(warnings)


def generate_review_draft(trade_date: str, day_data: dict[str, Any], *, data_dir: Path | None = None) -> DraftWriteResult:
    """Generate or idempotently refresh one selected day's separate draft file."""
    if not _valid_date(trade_date):
        return DraftWriteResult("invalid", trade_date)
    try:
        root = data_dir if data_dir is not None else load_local_config().data_dir
        path = _draft_path(root, trade_date) if data_dir is not None else _configured_draft_path(trade_date)
        payload, warnings = _build_payload(trade_date, day_data, root)
        existing = _read(path, trade_date) if path.exists() else ReviewDraft("missing", trade_date)
        if existing.status == "ready" and existing.source_revision == payload["source_revision"]:
            return DraftWriteResult("deduped", trade_date, path, existing.source_revision, existing.warnings)
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        if len(raw) > MAX_BYTES:
            return DraftWriteResult("too_large", trade_date, path, payload["source_revision"], warnings)
        temp = path.with_name(path.name + ".tmp")
        temp.write_bytes(raw)
        temp.replace(path)
        return DraftWriteResult("created" if existing.status == "missing" else "updated", trade_date, path, payload["source_revision"], warnings)
    except ValueError as exc:
        return DraftWriteResult("date_mismatch" if str(exc) == "date_mismatch" else "failed", trade_date)
    except (OSError, TypeError, UnicodeError, RecursionError, sqlite3.Error):
        return DraftWriteResult("failed", trade_date)
