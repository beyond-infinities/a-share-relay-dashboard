"""Read-only payloads for the first independent frontend experience pilot.

The adapter deliberately accepts the existing ``load_day_data`` result instead of
opening a database or importing Streamlit. It gives a future frontend a narrow,
JSON-safe contract for the home summary and the relay ladder while leaving all
existing write paths in the Streamlit application.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from math import isfinite
from pathlib import Path
import json
import re
import sqlite3
from typing import Any

import pandas as pd

from src.analytics import build_broken_high_boards, enrich_zt_pool
from src.config import get_default_history_db_path, get_default_market_db_path


SCHEMA_VERSION = 1
PAYLOAD_KIND = "home_relay_readonly"
DEFAULT_MIN_LIANBAN = 2

_SUMMARY_FIELDS = (
    "zt_count",
    "lianban_count",
    "dt_count",
    "zb_count",
    "zb_rate",
    "max_height",
    "prev_zt_count",
    "prev_zt_avg_pct",
    "prev_zt_win_rate",
    "prev_lb_count",
    "prev_lb_avg_pct",
    "prev_lb_win_rate",
    "promo_1_to_2_rate",
    "promo_2_to_3_rate",
    "promo_lb_rate",
    "sh_index_close",
    "sh_index_pct",
    "total_amount",
    "emotion_score",
    "emotion_phase",
    "synced_at",
)
_LADDER_FIELDS = (
    "code",
    "name",
    "industry",
    "concept_tags",
    "daily_attribution",
    "daily_attribution_evidence",
    "lianban_count",
    "anomaly_badge",
    "board_shape",
    "limit_stat",
    "first_seal_time",
    "last_seal_time",
    "bomb_count",
    "seal_yi",
    "seal_ratio_pct",
    "turnover_rate",
    "amount_yi",
    "float_mv_yi",
)
_FIRST_BOARD_FIELDS = ("code", "name", "industry", "concept_tags", "daily_attribution", "daily_attribution_evidence", "first_seal_time", "board_shape")
_BROKEN_FIELDS = ("code", "name", "industry", "concept_tags", "daily_attribution", "daily_attribution_evidence", "yesterday_lianban", "today_lianban", "pct_chg", "amount_yi")
_RISK_FIELDS = ("code", "name", "industry", "pct_chg", "bomb_count", "first_seal_time", "limit_stat")


def _json_value(value: Any) -> Any:
    """Convert pandas and datetime scalars without exposing non-JSON values."""
    if value is None or value is pd.NA:
        return None
    if isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, (float,)):
        return value if isfinite(value) else None
    if isinstance(value, (datetime, date, pd.Timestamp)):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): _json_value(v) for k, v in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [_json_value(v) for v in value]
    if hasattr(value, "item"):
        try:
            return _json_value(value.item())
        except (TypeError, ValueError):
            pass
    return str(value)


def _frame(value: Any) -> pd.DataFrame:
    return value.copy() if isinstance(value, pd.DataFrame) else pd.DataFrame()


def _tags(value: Any) -> list[str]:
    if value is None or value is pd.NA:
        return []
    try:
        if bool(pd.isna(value)):
            return []
    except (TypeError, ValueError):
        pass
    if isinstance(value, str):
        return [item for item in (part.strip() for part in re.split(r"[、,，;；]", value)) if item]
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return [str(item) for item in value if item not in (None, "")]
    return [str(value)]


def _row_values(row: Mapping[str, Any], fields: Sequence[str]) -> dict[str, Any]:
    return {field: _json_value(row.get(field)) for field in fields}


def _records(frame: pd.DataFrame, fields: Sequence[str]) -> list[dict[str, Any]]:
    if frame.empty:
        return []
    return [_row_values(row, fields) for row in frame.to_dict(orient="records")]


def _summary(summary: Mapping[str, Any]) -> dict[str, Any]:
    return {field: _json_value(summary.get(field)) for field in _SUMMARY_FIELDS}


def _concept_match(row: Mapping[str, Any], concept: str) -> bool:
    if not concept:
        return True
    values = row.get("_concept_list", row.get("concept_tags", []))
    return concept in _tags(values)


def _attribution_map(value: Any) -> dict[str, list[str]]:
    """Normalize optional per-day attribution evidence without inventing labels."""
    if isinstance(value, Mapping):
        return {str(code).zfill(6): _tags(labels) for code, labels in value.items()}
    if not isinstance(value, pd.DataFrame) or "code" not in value.columns:
        return {}
    field = next((name for name in ("daily_attribution", "attribution", "reason") if name in value.columns), None)
    if field is None:
        return {}
    return {
        str(row["code"]).zfill(6): _tags(row[field])
        for row in value.to_dict(orient="records")
    }


def _attribution_details_map(value: Any) -> dict[str, list[dict[str, Any]]]:
    """Normalize evidence rows while keeping empty pending rows traceable."""
    if not isinstance(value, pd.DataFrame) or "code" not in value.columns:
        return {}
    details: dict[str, list[dict[str, Any]]] = {}
    for row in value.to_dict(orient="records"):
        code = str(row.get("code", "")).zfill(6)
        topic = str(row.get("topic", "") or "").strip()
        correction = str(row.get("user_correction", "") or "").strip()
        label = correction or topic
        source_status = str(row.get("source_status", "pending") or "pending")
        if source_status == "late":
            label = ""
        details.setdefault(code, []).append(
            {
                "topic": topic,
                "label": label,
                "raw_reason": str(row.get("raw_reason", "") or ""),
                "source_name": str(row.get("source_name", "") or ""),
                "source_ref": str(row.get("source_ref", "") or ""),
                "source_time": str(row.get("source_time", "") or ""),
                "evidence_time": str(row.get("evidence_time", "") or ""),
                "source_status": source_status,
                "ai_judgment": str(row.get("ai_judgment", "") or ""),
                "user_correction": correction,
                "limit_up_time": str(row.get("limit_up_time", "") or ""),
                "correction_history": _json_value(_parse_history(row.get("correction_history_json", "[]"))),
                "corrected_at": str(row.get("corrected_at", "") or ""),
            }
        )
    return details


def _parse_history(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return value
    try:
        parsed = json.loads(str(value or "[]"))
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _apply_filters(
    frame: pd.DataFrame,
    *,
    concept: str,
    industry: str,
    board_shape: str,
) -> pd.DataFrame:
    filtered = frame.copy()
    if concept:
        filtered = filtered[filtered.apply(lambda row: _concept_match(row, concept), axis=1)]
    if industry:
        filtered = filtered[filtered["industry"].fillna("") == industry] if "industry" in filtered else filtered.iloc[0:0]
    if board_shape:
        filtered = filtered[filtered["board_shape"].fillna("") == board_shape] if "board_shape" in filtered else filtered.iloc[0:0]
    return filtered


def _add_display_fields(
    frame: pd.DataFrame,
    anomaly_badges: Mapping[str, str] | None,
    daily_attribution: Mapping[str, list[str]] | None = None,
    attribution_details: Mapping[str, list[dict[str, Any]]] | None = None,
) -> pd.DataFrame:
    enriched = enrich_zt_pool(frame)
    if "concept_tags" not in enriched:
        enriched["concept_tags"] = enriched.get("_concept_list", pd.Series([[] for _ in range(len(enriched))]))
    enriched["concept_tags"] = enriched["concept_tags"].apply(_tags)
    if "daily_attribution" in enriched:
        enriched["daily_attribution"] = enriched["daily_attribution"].apply(_tags)
    else:
        enriched["daily_attribution"] = [[] for _ in range(len(enriched))]
    if daily_attribution:
        enriched["daily_attribution"] = enriched["code"].astype(str).str.zfill(6).map(
            lambda code: list(daily_attribution.get(code, []))
        )
    enriched["daily_attribution_evidence"] = enriched["code"].astype(str).str.zfill(6).map(
        lambda code: list((attribution_details or {}).get(code, []))
    )
    if attribution_details:
        enriched["daily_attribution"] = enriched["code"].astype(str).str.zfill(6).map(
            lambda code: [
                str(item.get("label", ""))
                for item in attribution_details.get(code, [])
                if str(item.get("label", ""))
            ]
        )
    enriched["anomaly_badge"] = ""
    if anomaly_badges:
        enriched["anomaly_badge"] = enriched["code"].astype(str).str.zfill(6).map(
            lambda code: str(anomaly_badges.get(code, ""))
        )
    return enriched


def _promotion_rows(frame: pd.DataFrame) -> list[dict[str, Any]]:
    fields = ("tier_label", "from_count", "promoted_count", "promotion_rate", "avg_pct", "win_rate")
    rows: list[dict[str, Any]] = []
    for raw in _records(frame, fields):
        item = dict(raw)
        item["promoted_stocks"] = []
        if not frame.empty and len(rows) < len(frame):
            source = frame.iloc[len(rows)].get("promoted_stocks", [])
            item["promoted_stocks"] = _json_value(source if isinstance(source, list) else [])
        rows.append(item)
    return rows


def build_home_relay_payload(
    day_data: Mapping[str, Any] | None,
    trade_date: str,
    *,
    min_lianban: int = DEFAULT_MIN_LIANBAN,
    concept: str = "",
    industry: str = "",
    board_shape: str = "",
    show_first_board: bool = False,
    anomaly_badges: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build a stable, read-only home plus relay payload from existing day data.

    The function never writes, opens a database, or mutates input frames. A missing
    or mismatched snapshot returns a usable empty payload so a frontend can preserve
    its shell and explain why data is unavailable.
    """
    filters = {
        "min_lianban": max(1, int(min_lianban)),
        "concept": str(concept or ""),
        "industry": str(industry or ""),
        "board_shape": str(board_shape or ""),
        "show_first_board": bool(show_first_board),
    }
    base = {
        "schema_version": SCHEMA_VERSION,
        "kind": PAYLOAD_KIND,
        "trade_date": trade_date,
        "filters": filters,
        "read_only": True,
        "source_tables": [
            "daily_summary",
            "zt_pool",
            "zt_daily_attributions",
            "prev_zt_pool",
            "tier_promotions",
            "zb_pool",
            "dt_pool",
        ],
        "write_capabilities": {"attribution_correction": True},
    }
    data = day_data if isinstance(day_data, Mapping) else {}
    attribution_source = data.get("daily_attributions", data.get("daily_attribution"))
    daily_attribution = _attribution_map(attribution_source)
    attribution_details = _attribution_details_map(attribution_source)
    if not daily_attribution:
        daily_attribution = _attribution_map(data.get("daily_attribution"))
    summary = data.get("summary")
    if not isinstance(summary, Mapping) or summary.get("trade_date") != trade_date:
        return base | {
            "status": "missing",
            "reason": "snapshot_missing_or_date_mismatch",
            "home": {},
            "relay": {"funnel": [], "ladder": [], "first_board": [], "risk": {"broken_high": [], "limit_up_failed": [], "limit_down": []}},
        }

    zt_frame = _add_display_fields(
        _frame(data.get("zt_pool")), anomaly_badges, daily_attribution, attribution_details
    )
    filtered = _apply_filters(
        zt_frame,
        concept=filters["concept"],
        industry=filters["industry"],
        board_shape=filters["board_shape"],
    )
    if "lianban_count" in filtered:
        filtered["lianban_count"] = pd.to_numeric(filtered["lianban_count"], errors="coerce").fillna(0).astype(int)
        ladder = filtered[filtered["lianban_count"] >= filters["min_lianban"]]
        first_board = filtered[filtered["lianban_count"] == 1] if filters["show_first_board"] else filtered.iloc[0:0]
    else:
        ladder = filtered.iloc[0:0]
        first_board = filtered.iloc[0:0]
    broken = build_broken_high_boards(_frame(data.get("prev_zt_pool")), min_yesterday_lb=2)
    if not broken.empty:
        broken["concept_tags"] = [[] for _ in range(len(broken))]
        broken["daily_attribution"] = broken["code"].astype(str).str.zfill(6).map(
            lambda code: list(daily_attribution.get(code, []))
        )
        broken["daily_attribution_evidence"] = broken["code"].astype(str).str.zfill(6).map(
            lambda code: list(attribution_details.get(code, []))
        )

    zb = _frame(data.get("zb_pool"))
    dt = _frame(data.get("dt_pool"))
    return base | {
        "status": "ready",
        "reason": "",
        "home": _summary(summary),
        "relay": {
            "funnel": _promotion_rows(_frame(data.get("tier_promotions"))),
            "ladder": _records(ladder, _LADDER_FIELDS),
            "first_board": _records(first_board, _FIRST_BOARD_FIELDS),
            "risk": {
                "broken_high": _records(broken, _BROKEN_FIELDS),
                "limit_up_failed": _records(zb, _RISK_FIELDS),
                "limit_down": _records(dt, _RISK_FIELDS),
            },
        },
    }


def payload_json(payload: Mapping[str, Any]) -> str:
    """Return canonical JSON for a local frontend transport or fixture comparison."""
    import json

    return json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _read_only_frame(
    conn: sqlite3.Connection,
    query: str,
    trade_date: str,
) -> pd.DataFrame:
    """Read one date-bound table without creating or migrating the local database."""
    try:
        return pd.read_sql_query(query, conn, params=(trade_date,))
    except (pd.errors.DatabaseError, sqlite3.Error):
        return pd.DataFrame()


def load_day_data_readonly(
    trade_date: str,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Load the pilot's source snapshot with SQLite query-only protection.

    This loader intentionally does not call ``init_db`` or enable WAL. A missing
    database returns ``None`` so the frontend can keep its shell and show a
    missing-snapshot state without creating a new local file.
    """
    path = Path(db_path) if db_path is not None else get_default_market_db_path()
    if not path.is_file():
        return None

    conn = sqlite3.connect(str(path), timeout=5.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
        try:
            row = conn.execute(
                "SELECT * FROM daily_summary WHERE trade_date = ?", (trade_date,)
            ).fetchone()
        except sqlite3.Error:
            return None
        summary = dict(row) if row else {}
        data: dict[str, Any] = {
            "summary": summary,
            "zt_pool": _read_only_frame(
                conn,
                "SELECT * FROM zt_pool WHERE trade_date = ? ORDER BY lianban_count DESC, first_seal_time ASC",
                trade_date,
            ),
            "prev_zt_pool": _read_only_frame(
                conn,
                "SELECT * FROM prev_zt_pool WHERE trade_date = ? ORDER BY yesterday_lianban DESC, pct_chg DESC",
                trade_date,
            ),
            "zb_pool": _read_only_frame(
                conn,
                "SELECT * FROM zb_pool WHERE trade_date = ? ORDER BY pct_chg DESC",
                trade_date,
            ),
            "dt_pool": _read_only_frame(
                conn,
                "SELECT * FROM dt_pool WHERE trade_date = ? ORDER BY continuous_dt DESC, seal_amount DESC",
                trade_date,
            ),
            "tier_promotions": _read_only_frame(
                conn,
                "SELECT * FROM tier_promotions WHERE trade_date = ? ORDER BY from_tier ASC",
                trade_date,
            ),
            "daily_attributions": _read_only_frame(
                conn,
                "SELECT * FROM zt_daily_attributions WHERE trade_date = ? ORDER BY code, rowid",
                trade_date,
            ),
        }
    finally:
        conn.close()

    promotions = data["tier_promotions"]
    if not promotions.empty and "promoted_stocks_json" in promotions.columns:
        promotions["promoted_stocks"] = promotions["promoted_stocks_json"].apply(
            lambda value: json.loads(value) if isinstance(value, str) and value else []
        )
    return data


def load_concept_tags_readonly(
    codes: Sequence[str],
    history_db_path: Path | str | None = None,
) -> dict[str, list[str]]:
    """Read overlapping concept labels from DuckDB without initializing or writing it."""
    path = Path(history_db_path) if history_db_path is not None else get_default_history_db_path()
    clean = sorted({str(code).zfill(6) for code in codes if str(code).strip()})
    if not clean or not path.is_file():
        return {}
    try:
        import duckdb

        conn = duckdb.connect(str(path), read_only=True)
    except Exception:
        return {}
    try:
        placeholders = ", ".join(["?"] * len(clean))
        try:
            rows = conn.execute(
                f"""
                SELECT sc.code, cm.concept_name,
                       CASE WHEN cm.concept_code LIKE 'CUSTOM_%' THEN 0 ELSE 1 END AS priority,
                       cm.member_count
                FROM stock_concepts sc
                INNER JOIN concept_meta cm
                    ON sc.concept_code = cm.concept_code AND cm.is_noise = 0
                WHERE sc.code IN ({placeholders})
                ORDER BY sc.code ASC, priority ASC, cm.member_count ASC, cm.concept_name ASC
                """,
                clean,
            ).fetchall()
        except Exception:
            return {}
    finally:
        conn.close()

    result: dict[str, list[str]] = {}
    for code, concept_name, _, _ in rows:
        key = str(code).zfill(6)
        name = str(concept_name)
        labels = result.setdefault(key, [])
        if name not in labels:
            labels.append(name)
    return result
