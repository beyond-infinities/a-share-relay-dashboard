"""Build and persist a local, repeatable post-close review draft.

The draft is deliberately separate from the user-authored report and discussion
sidecar. It is safe to rerun for an explicitly selected trading day and never
replaces a confirmed report or personal note.
"""

from __future__ import annotations

from collections import Counter
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
from typing import Any

import pandas as pd

from src.analytics import prepare_prev_lianban_display
from src.config import LocalConfig, load_local_config
from src.experience_readonly import _attribution_details_map, _attribution_map, merge_topics
from src.review_intraday import DAILY_LIMIT, cached_evidence
from src.review_report import SECTION_TITLES, _unique_fields, _valid_date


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


def _draft_path(data_dir: Path, trade_date: str, cfg: LocalConfig) -> Path:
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
    try:
        info = target.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise OSError("unsafe_path")
    except FileNotFoundError:
        pass
    for blocked in cfg.forbidden_legacy_paths:
        forbidden = (cfg.repo_root / blocked).resolve()
        if target.is_relative_to(forbidden):
            raise OSError("forbidden_path")
    return target


def _read(path: Path, trade_date: str) -> ReviewDraft:
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return ReviewDraft("invalid", trade_date)
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_fields)
        if not isinstance(data, dict) or set(data) != {
            "schema_version", "trade_date", "source_revision", "generated_at",
            "sections", "warnings", "intraday",
        }:
            return ReviewDraft("invalid", trade_date)
        if (type(data["schema_version"]) is not int or data["schema_version"] != SCHEMA_VERSION
                or data["trade_date"] != trade_date):
            return ReviewDraft("invalid", trade_date)
        if not isinstance(data["source_revision"], str) or not re.fullmatch("[a-f0-9]{64}", data["source_revision"]):
            return ReviewDraft("invalid", trade_date)
        if not isinstance(data["generated_at"], str) or not data["generated_at"].strip():
            return ReviewDraft("invalid", trade_date)
        if datetime.fromisoformat(data["generated_at"]).tzinfo is None:
            return ReviewDraft("invalid", trade_date)
        sections = data["sections"]
        if not isinstance(sections, dict) or set(sections) != set(_SECTION_KEYS):
            return ReviewDraft("invalid", trade_date)
        if any(not isinstance(value, str) or not value.strip() or "\x00" in value for value in sections.values()):
            return ReviewDraft("invalid", trade_date)
        warnings = data["warnings"]
        if not isinstance(warnings, list) or any(not isinstance(item, str) for item in warnings):
            return ReviewDraft("invalid", trade_date)
        try:
            # Escaped lone surrogates can survive JSON decoding but are not text.
            json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except ValueError:
            return ReviewDraft("invalid", trade_date)
        intraday = data["intraday"]
        if not isinstance(intraday, dict) or intraday.get("limit") != DAILY_LIMIT:
            return ReviewDraft("invalid", trade_date)
        for field in ("requested_codes", "cached_codes", "missing_codes", "overflow_codes"):
            codes = intraday.get(field)
            if not isinstance(codes, list) or not all(
                isinstance(code, str) and re.fullmatch(r"[0-9]{6}", code) for code in codes
            ):
                return ReviewDraft("invalid", trade_date)
        return ReviewDraft(
            "ready", trade_date, data["source_revision"], data["generated_at"],
            tuple((key, sections[key]) for key in _SECTION_KEYS), tuple(warnings), data["intraday"],
        )
    except FileNotFoundError:
        return ReviewDraft("missing", trade_date)
    except (OSError, UnicodeError, ValueError, TypeError, RecursionError):
        return ReviewDraft("unreadable", trade_date)


def load_review_draft(trade_date: str, *, data_dir: Path | None = None,
                      config: LocalConfig | None = None) -> ReviewDraft:
    """Read only the selected day's draft without creating directories or files."""
    if not _valid_date(trade_date):
        return ReviewDraft("invalid", str(trade_date or ""))
    try:
        cfg = config or load_local_config()
        path = _draft_path(data_dir or cfg.data_dir, trade_date, cfg)
        return _read(path, trade_date)
    except (OSError, ValueError):
        return ReviewDraft("unreadable", trade_date)


def _value(summary: dict[str, Any], key: str, fallback: str = "待核") -> str:
    value = summary.get(key)
    if value is None or value is pd.NA or (isinstance(value, float) and pd.isna(value)) or value == "":
        return fallback
    return str(value)


def _records(df: Any, columns: tuple[str, ...]) -> list[list[Any]]:
    if not isinstance(df, pd.DataFrame) or df.empty:
        return []
    rows: list[list[Any]] = []
    for _, row in df.iterrows():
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
    codes = list(dict.fromkeys(frame.loc[frame["code"].notna() & frame["code"].astype(str).str.fullmatch(r"[0-9]{1,6}"), "_code"]))
    return codes[:DAILY_LIMIT], codes[DAILY_LIMIT:]


def _intraday_snapshot(cfg: LocalConfig, trade_date: str, zt_df: Any) -> tuple[dict[str, Any], list[str]]:
    requested, overflow = _top_codes(zt_df)
    evidence = cached_evidence(cfg, trade_date, requested + overflow)
    missing = [code for code in requested if code not in evidence]
    extra = [code for code in overflow if code not in evidence]
    warnings = []
    if missing:
        warnings.append(f"前 10 只候选中 {len(missing)} 只分时未核实，可按需补取。")
    if extra:
        warnings.append(f"其余 {len(extra)} 只尚缺分时，单日累计补取超过 10 只需逐只报备。")
    return {
        "limit": DAILY_LIMIT, "requested_codes": requested, "cached_codes": list(evidence),
        "missing_codes": missing, "overflow_codes": extra, "evidence": evidence,
    }, warnings


def _day_attributions(path: Path, day: str, warnings: list[str]) -> pd.DataFrame:
    """The Streamlit snapshot may contain only the original pool, without subsequent corrections."""
    if path.is_file():
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='zt_daily_attributions'").fetchone():
                    columns = {r[1] for r in conn.execute("PRAGMA table_info(zt_daily_attributions)")}
                    times = "".join(f",{key}" for key in ("source_time", "limit_up_time") if key in columns)
                    return pd.read_sql_query(
                        f"SELECT trade_date,code,topic,user_correction,source_status{times} FROM zt_daily_attributions "
                        "WHERE trade_date=? ORDER BY code,rowid", conn, params=(day,),
                    )
        except (OSError, sqlite3.Error, pd.errors.DatabaseError):
            warnings.append("按日归因纠正记录暂不可读，以下仅供核对涨停池原始原因。")
    return pd.DataFrame()


def _trade_evidence(path: Path, day: str, warnings: list[str]) -> tuple[str, list]:
    rows = []
    if path.is_file():
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                rows = conn.execute(
                    "SELECT trade_time,code,side,price,quantity,amount FROM trade_executions "
                    "WHERE trade_date = ? ORDER BY trade_time,code,side,price,quantity,amount", (day,),
                ).fetchall()
        except (OSError, sqlite3.Error):
            warnings.append("成交库读取失败，个人交易段待核。")
    if not rows:
        return "成交资料未核对，不能据此认定无交易。", []
    totals = Counter()
    for _, _, side, _, qty, _ in rows:
        if side in ("BUY", "SELL") and type(qty) is int and qty > 0:
            totals[side] += qty
        else:
            warnings.append("存在方向或数量待核的记录，未计入分方向合计。")
    amounts = "、".join(f"{label} {totals[side]} 股" for side, label in (("BUY", "买入"), ("SELL", "卖出"))
                       if side in totals)
    return f"本地可见 {len(rows)} 笔成交，{amounts or '数量待核'}。账户覆盖、费用和决策时间仍待核对。", rows


def _build_payload(trade_date: str, day_data: dict[str, Any], cfg: LocalConfig) -> tuple[dict[str, Any], tuple[str, ...]]:
    summary = day_data.get("summary") or {}
    if summary and summary.get("trade_date") != trade_date:
        raise ValueError("date_mismatch")
    zt_df = day_data.get("zt_pool")
    prev_df = day_data.get("prev_zt_pool")
    promo_df = day_data.get("tier_promotions")
    attribution = day_data.get("daily_attributions")
    for frame in (zt_df, prev_df, promo_df, attribution):
        if isinstance(frame, pd.DataFrame) and "trade_date" in frame.columns:
            if not frame["trade_date"].astype(str).eq(trade_date).all():
                raise ValueError("date_mismatch")
    intraday, warnings = _intraday_snapshot(cfg, trade_date, zt_df)
    if not summary:
        warnings.append("缺少当日盘后汇总，相关指标待核。")
    if not isinstance(zt_df, pd.DataFrame) or zt_df.empty:
        warnings.append("涨停池缺失，接力与题材结论待核。")
        zt_df = pd.DataFrame()
    display = prepare_prev_lianban_display(summary, prev_df)
    trades, trade_rows = _trade_evidence(cfg.market_db_path, trade_date, warnings)
    pool = {str(row.get("code", "")).zfill(6): row for row in zt_df.to_dict("records")}
    leaders = intraday["requested_codes"][:3]
    ladder = "、".join(f"{code} {_value(pool[code], 'name', '')} {_value(pool[code], 'lianban_count')} 板"
                      for code in leaders)
    evidence = intraday["evidence"]
    minutes = "、".join(f"{code} 首次最高价所在分钟 {item['high_time']}，收盘 {item['close']:g}，"
                       f"全天均价 {item['vwap']:g}" for code, item in list(evidence.items())[:10])
    if attribution is None:
        attribution = _day_attributions(cfg.market_db_path, trade_date, warnings)
    labels = _attribution_map(zt_df)
    for code, details in _attribution_details_map(attribution).items():
        labels[code] = merge_topics(labels.get(code, []), details)
    themes = Counter(label for code in pool for label in set(labels.get(code, [])))
    counts = "、".join(f"{label} {n} 家" for label, n in sorted(themes.items(), key=lambda x: (-x[1], x[0]))[:5])
    covered = sum(bool(labels.get(code)) for code in pool)
    industries = Counter(_value(item, "industry", "") for item in pool.values())
    industries.pop("", None)
    industry = "、".join(f"{label} {n} 家" for label, n in industries.most_common(3))
    sample = {"ready": "可核", "pending": "待核", "missing": "为空"}.get(display["prev_lb_sample_status"], "待核")

    def metric(key: str, unit: str = "") -> str:
        value = _value(display, key)
        return value if value == "待核" else value + unit

    sections = {
        "market": (
            f"{trade_date} 上证涨跌 {metric('sh_index_pct', '%')}，涨停 {metric('zt_count', ' 家')}，"
            f"跌停 {metric('dt_count', ' 家')}，炸板率 {metric('zb_rate', '%')}。"
            f"情绪分 {metric('emotion_score')}，记录阶段 {metric('emotion_phase')}。"
        ),
        "relay": (
            f"连板 {metric('lianban_count', ' 家')}，最高 {metric('max_height', ' 板')}。"
            f"按高度与封单排序，前列为 {ladder or '待核'}。昨日连板样本{sample}，"
            f"均涨幅 {metric('prev_lb_avg_pct', '%')}，晋级率 {metric('promo_lb_rate', '%')}。"
            f"分时核对 {minutes or '待核'}。"
        ),
        "themes": (
            f"当日归因覆盖 {covered}/{len(pool)} 家，{counts or '待核'}。同一股票可有多个归因。"
            f"行业分布 {industry or '待核'}。缺证不以行业或概念代填。"
        ),
        "trades": trades,
        "outlook": (
            f"次日待确认。跟踪 {'、'.join(leaders) or '当日高标（名单待核）'} 是否晋级，"
            f"对照今日最高 {metric('max_height', ' 板')} 与连板晋级率 {metric('promo_lb_rate', '%')}。"
            "若前列全部断板，撤回这组高标延续的假设。停牌或次日样本缺失时暂不判断。"
        ),
    }
    fingerprint_input = dict(
        trade_date=trade_date, trades=trade_rows,
        pools={
            "zt": _records(zt_df, ("code", "name", "industry", "lianban_count", "seal_amount")),
            "labels": labels,
            "prev": _records(prev_df, ("code", "yesterday_lianban", "today_promoted", "pct_chg")),
            "promotions": _records(promo_df, ("from_tier", "promotion_rate")),
        },
        sections=sections, intraday=intraday, warnings=warnings,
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


def generate_review_draft(trade_date: str, day_data: dict[str, Any], *, data_dir: Path | None = None,
                          config: LocalConfig | None = None) -> DraftWriteResult:
    """Generate or idempotently refresh one selected day's separate draft file."""
    if not _valid_date(trade_date):
        return DraftWriteResult("invalid", trade_date)
    try:
        now = datetime.now(timezone(timedelta(hours=8)))
        if trade_date > now.strftime("%Y%m%d") or (trade_date == now.strftime("%Y%m%d") and now.hour < 15):
            return DraftWriteResult("not_closed", trade_date)
        cfg = config or load_local_config()
        if data_dir is not None:
            cfg = replace(cfg, data_dir=data_dir, market_db_path=data_dir / "market.db",
                          history_db_path=data_dir / "history.duckdb")
        path = _draft_path(cfg.data_dir, trade_date, cfg)
        existing = _read(path, trade_date)
        if existing.status not in ("missing", "ready"):
            return DraftWriteResult("invalid_existing", trade_date)
        payload, warnings = _build_payload(trade_date, day_data, cfg)
        if (existing.status == "ready" and existing.source_revision == payload["source_revision"]
                and dict(existing.sections) == payload["sections"] and existing.intraday == payload["intraday"]
                and existing.warnings == warnings):
            return DraftWriteResult("deduped", trade_date, path, existing.source_revision, existing.warnings)
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        if len(raw) > MAX_BYTES:
            return DraftWriteResult("too_large", trade_date, path, payload["source_revision"], warnings)
        stream = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
        temp = Path(stream.name)
        try:
            with stream:
                stream.write(raw)
            if _read(temp, trade_date).status != "ready" or _read(path, trade_date) != existing:
                return DraftWriteResult("conflict", trade_date)
            temp.replace(path)
            saved = _read(path, trade_date)
            if saved.status != "ready" or saved.source_revision != payload["source_revision"]:
                return DraftWriteResult("failed", trade_date)
        finally:
            temp.unlink(missing_ok=True)
        return DraftWriteResult("created" if existing.status == "missing" else "updated", trade_date, path, payload["source_revision"], warnings)
    except ValueError as exc:
        return DraftWriteResult("date_mismatch" if str(exc) == "date_mismatch" else "failed", trade_date)
    except (OSError, TypeError, UnicodeError, RecursionError, sqlite3.Error):
        return DraftWriteResult("failed", trade_date)
