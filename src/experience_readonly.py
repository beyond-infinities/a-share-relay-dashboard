"""Read-only, JSON-safe home and relay payloads for the local HTTP service."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import ExitStack, closing, contextmanager
from datetime import date, datetime
from math import isfinite
from pathlib import Path
import json
import re
import sqlite3
from typing import Any

import pandas as pd

from src.analytics import build_broken_high_boards, enrich_zt_pool, prepare_prev_lianban_display
from src.config import get_default_history_db_path, get_default_market_db_path
from src.common.stock_codes import get_benchmark_for_code
from src.cycle_evidence import cycle_axes
from src.cycle_comparison import compare_sources, SUMMARY_FIELDS, POOLS
from src.relay_market_sample import _previous_candidate
from src.storage.sqlite_market import _split_attribution_topics, effective_source_status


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
    "prev_lb_sample_status",
    "prev_lb_sample_count",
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
    "post_close_topics",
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
_BROKEN_FIELDS = ("code", "name", "industry", "concept_tags", "daily_attribution", "daily_attribution_evidence", "yesterday_lianban", "today_lianban", "pct_chg", "amount_yi", "turnover_rate")
_RISK_FIELDS = ("code", "name", "industry", "pct_chg", "bomb_count", "first_seal_time", "limit_stat")
THEME_OBSERVATION_SCHEMA = 1
ANOMALY_SPACE_SCHEMA = 2
CYCLE_OBSERVATION_SCHEMA = 1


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


def _number(value: Any, default: Any = 0.0) -> Any:
    if value is None or value is pd.NA or value == "":
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not isfinite(number):
        return default
    if isinstance(default, int) and number.is_integer():
        return int(number)
    return number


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
    for row in _json_value(value.to_dict(orient="records")):
        code = str(row.get("code", "")).zfill(6)
        topic = str(row.get("topic", "") or "").strip()
        correction = str(row.get("user_correction", "") or "").strip()
        label = correction or topic
        source_status = effective_source_status(row)
        if source_status in {"late", "post_close"} or (source_status == "missing" and not correction):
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


def merge_topics(original: Sequence[str], entries: list[dict[str, Any]]) -> list[str]:
    """Replace just the topic covered by an evidence row, never the whole stock."""
    covered = {item["topic"] for item in entries}
    direct = [item["label"] for item in entries if item["label"]]
    direct.extend(topic for raw in original for topic in _split_attribution_topics(raw) if topic not in covered)
    return list(dict.fromkeys(direct))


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
    if enriched.empty:
        return enriched
    if "concept_tags" not in enriched:
        enriched["concept_tags"] = enriched.get("_concept_list", pd.Series([[] for _ in range(len(enriched))]))
    enriched["concept_tags"] = enriched["concept_tags"].apply(_tags)
    if "daily_attribution" in enriched:
        enriched["daily_attribution"] = enriched["daily_attribution"].apply(_tags)
    else:
        enriched["daily_attribution"] = [[] for _ in range(len(enriched))]
    labels, evidence, reviews = [], [], []
    for code, raw in zip(enriched["code"].astype(str).str.zfill(6), enriched["daily_attribution"]):
        entries = (attribution_details or {}).get(code, [])
        evidence.append(entries)
        direct = merge_topics((daily_attribution or {}).get(code, raw), entries)
        labels.append(direct)
        reviews.append(list(dict.fromkeys(
            item["user_correction"] or item["topic"] for item in entries
            if item["source_status"] == "post_close" and item["topic"] and not direct
        )))
    enriched["daily_attribution"] = labels
    enriched["daily_attribution_evidence"] = evidence
    enriched["post_close_topics"] = reviews
    enriched["anomaly_badge"] = ""
    if anomaly_badges:
        enriched["anomaly_badge"] = enriched["code"].astype(str).str.zfill(6).map(
            lambda code: str(anomaly_badges.get(code, ""))
        )
    return enriched


def _promotion_rows(frame: pd.DataFrame) -> list[dict[str, Any]]:
    fields = ("tier_label", "from_count", "promoted_count", "promotion_rate", "avg_pct", "win_rate")
    rows: list[dict[str, Any]] = []
    for raw in frame.to_dict(orient="records"):
        item = _row_values(raw, fields)
        source = raw.get("promoted_stocks")
        if _number(item["from_count"], 0) <= 0:
            item.update(promotion_rate=None, avg_pct=None, win_rate=None)
            source = []
        item["promoted_stocks"] = [
            _row_values(stock, ("code", "name", "industry", "today_lianban"))
            for stock in (source if isinstance(source, list) else [])
            if isinstance(stock, Mapping) and re.fullmatch(r"[0-9]{6}", str(stock.get("code", "")))
        ]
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
    theme_observation: Mapping[str, Any] | None = None,
    anomaly_space: Mapping[str, Any] | None = None,
    cycle_observation: Mapping[str, Any] | None = None,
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
            "concept_daily",
            "theme_waves",
            "daily_bars",
            "index_daily_bars",
            "hist_market_daily",
        ],
        "write_capabilities": {"attribution_correction": True},
    }
    data = day_data if isinstance(day_data, Mapping) else {}
    attribution_source = data.get("daily_attributions", data.get("daily_attribution"))
    if isinstance(attribution_source, pd.DataFrame) and "trade_date" in attribution_source:
        attribution_source = attribution_source[attribution_source["trade_date"].astype(str).eq(trade_date)]
    daily_attribution = _attribution_map(attribution_source)
    attribution_details = _attribution_details_map(attribution_source)
    if not daily_attribution and isinstance(data.get("daily_attribution"), Mapping):
        daily_attribution = _attribution_map(data.get("daily_attribution"))
    summary = data.get("summary")
    if not isinstance(summary, Mapping) or summary.get("trade_date") != trade_date:
        return base | {
            "status": "missing",
            "reason": "snapshot_missing_or_date_mismatch",
            "home": {},
            "relay": {
                "funnel": [], "ladder": [], "first_board": [], "broken_summary": None,
                "risk": {"broken_high": [], "limit_up_failed": [], "limit_down": []},
            },
            "theme_observation": dict(theme_observation or {"status": "pending", "reason": "not_loaded", "rows": []}),
            "anomaly_space": dict(anomaly_space or {"status": "pending", "reason": "not_loaded", "rows": [], "groups": {}}),
            "cycle_observation": dict(cycle_observation or {"status": "pending", "reason": "not_loaded", "rows": [], "cycles": {}}),
        }

    previous = _frame(data.get("prev_zt_pool"))
    display_summary = _snapshot_display(data, summary, previous)
    sample_ready = display_summary["prev_lb_sample_status"] == "ready"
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
    broken = pd.DataFrame()
    broken_summary = None
    if sample_ready:
        broken = build_broken_high_boards(previous, min_yesterday_lb=2)
        change = pd.to_numeric(broken["pct_chg"], errors="coerce")
        broken_summary = {"count": len(broken), "positive": int(change.gt(0).sum()),
                          "down_8_or_more": int(change.le(-8).sum())}
    if not broken.empty:
        tags = broken.get("_concept_list", broken.get("concept_tags", pd.Series(index=broken.index, dtype=object)))
        broken["concept_tags"] = tags.apply(_tags)
        broken["daily_attribution"] = broken["code"].astype(str).str.zfill(6).map(
            lambda code: list(daily_attribution.get(code, []))
        )
        broken["daily_attribution_evidence"] = broken["code"].astype(str).str.zfill(6).map(
            lambda code: list(attribution_details.get(code, []))
        )

    zb = _frame(data.get("zb_pool"))
    dt = _frame(data.get("dt_pool"))
    if "amount" in zb:
        zb["amount_yi"] = (pd.to_numeric(zb["amount"], errors="coerce") / 1e8).round(2)
    if "seal_amount" in dt:
        dt["seal_yi"] = (pd.to_numeric(dt["seal_amount"], errors="coerce") / 1e8).round(2)
    return base | {
        "status": "ready",
        "reason": "",
        "home": _summary(display_summary),
        "relay": {
            "funnel": _promotion_rows(_frame(data.get("tier_promotions"))) if sample_ready else [],
            "ladder": _records(ladder, _LADDER_FIELDS),
            "first_board": _records(first_board, _LADDER_FIELDS),
            "broken_summary": broken_summary,
            "risk": {
                "broken_high": _records(broken, _BROKEN_FIELDS),
                "limit_up_failed": _records(zb, _RISK_FIELDS + ("amount_yi",)),
                "limit_down": _records(dt, _RISK_FIELDS + ("continuous_dt", "open_count", "seal_yi", "last_seal_time")),
            },
        },
        "theme_observation": dict(theme_observation or {"status": "pending", "reason": "not_loaded", "rows": []}),
        "anomaly_space": dict(anomaly_space or {"status": "pending", "reason": "not_loaded", "rows": [], "groups": {}}),
        "cycle_observation": dict(cycle_observation or {"status": "pending", "reason": "not_loaded", "rows": [], "cycles": {}}),
    }


def payload_json(payload: Mapping[str, Any]) -> str:
    """Return canonical JSON for a local frontend transport or fixture comparison."""
    import json

    return json.dumps(payload, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def selected_display(summary, previous):
    """Only an identifiable, successfully read pool can prove an empty sample."""
    # A summary-only cycle caller deliberately supplies None. A database query
    # always supplies a DataFrame, including a columnless one on missing schema.
    if previous is None:
        return prepare_prev_lianban_display(summary, None)
    if not {"code", "yesterday_lianban", "pct_chg", "today_promoted"} <= set(previous.columns):
        pending = dict(summary, prev_lb_sample_status="pending", prev_lb_sample_count=None)
        return prepare_prev_lianban_display(pending, None)
    return prepare_prev_lianban_display(summary, previous)


def _snapshot_display(data, summary, previous):
    prepared = data.get("_selected_display")
    if prepared is not None and prepared.get("trade_date") == summary.get("trade_date"):
        return prepared
    return selected_display(summary, previous)


def _raise_unless_missing(exc):
    # Missing optional legacy schema is supported. Never hide lock or I/O errors.
    if not str(exc).lower().startswith(("no such table:", "no such column:")):
        raise exc


@contextmanager
def market_reader(path: Path):
    """One short read transaction per request, never initialize a missing store."""
    if not path.is_file():
        yield None
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")
        yield conn


def _read_only_frame(
    conn: sqlite3.Connection,
    query: str,
    trade_date: str,
) -> pd.DataFrame:
    """Read one date-bound table without creating or migrating the local database."""
    # pandas.read_sql_query rolls back the caller's entire SQLite transaction
    # when an optional table is absent. Keep the original snapshot until close.
    try:
        cursor = conn.execute(query, (trade_date,))
        return pd.DataFrame.from_records(cursor.fetchall(), columns=[c[0] for c in cursor.description])
    except sqlite3.Error as exc:
        _raise_unless_missing(exc)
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
    with market_reader(path) as conn:
        return day_from_reader(conn, trade_date) if conn is not None else None


def day_from_reader(conn: sqlite3.Connection, trade_date: str, *, context_only: bool = False) -> dict[str, Any] | None:
    """Use the caller's snapshot, including for prior-day comparisons."""
    try:
        row = conn.execute(
            "SELECT * FROM daily_summary WHERE trade_date = ?", (trade_date,)
        ).fetchone()
    except sqlite3.Error as exc:
        _raise_unless_missing(exc)
        return None
    summary = dict(row) if row else {}
    columns = "code" if context_only else "*"
    data: dict[str, Any] = {
        "summary": summary,
        "zt_pool": _read_only_frame(
            conn,
            f"SELECT {columns} FROM zt_pool WHERE trade_date = ? ORDER BY lianban_count DESC, first_seal_time ASC",
            trade_date,
        ),
        "prev_zt_pool": _read_only_frame(
            conn,
            "SELECT * FROM prev_zt_pool WHERE trade_date = ? ORDER BY yesterday_lianban DESC, pct_chg DESC",
            trade_date,
        ),
        "zb_pool": _read_only_frame(
            conn,
            f"SELECT {columns} FROM zb_pool WHERE trade_date = ? ORDER BY pct_chg DESC",
            trade_date,
        ),
        "dt_pool": _read_only_frame(
            conn,
            f"SELECT {columns} FROM dt_pool WHERE trade_date = ? ORDER BY continuous_dt DESC, seal_amount DESC",
            trade_date,
        ),
    }
    for key in ("zt_pool", "prev_zt_pool", "zb_pool", "dt_pool"):
        if "code" not in data[key]:
            data[key] = pd.DataFrame()
    if context_only:
        return data

    data.update({
        "cycle_history": _read_only_frame(
            conn,
            "SELECT trade_date, emotion_score, emotion_phase, "
            + ("total_amount" if "total_amount" in summary else "NULL AS total_amount")
            + " FROM daily_summary "
            "WHERE trade_date < ? AND trade_date GLOB '[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]' "
            "AND strftime('%Y%m%d',substr(trade_date,1,4)||'-'||substr(trade_date,5,2)||'-'||"
            "substr(trade_date,7,2),'+0 days')=trade_date ORDER BY trade_date DESC LIMIT 29",
            trade_date,
        ),
        "tier_promotions": _read_only_frame(
            conn,
            "SELECT * FROM tier_promotions WHERE trade_date = ? ORDER BY from_tier ASC",
            trade_date,
        ),
        "prior_topics": _read_only_frame(
            conn,
            "SELECT * FROM zt_daily_attributions WHERE trade_date = ?",
            _previous_candidate(trade_date) or "",
        ),
        "daily_attributions": _read_only_frame(
            conn,
            "SELECT * FROM zt_daily_attributions WHERE trade_date = ? ORDER BY code, rowid",
            trade_date,
        ),
    })
    # Keep both days in this snapshot. Only request public metrics and member codes.
    previous = _previous_candidate(trade_date)
    if previous and summary:
        fields = ", ".join(k for k in SUMMARY_FIELDS if k in summary)
        prior = conn.execute(f"SELECT {fields} FROM daily_summary WHERE trade_date = ?",
                             (previous,)).fetchone()
        if prior:
            data["comparison_prior"] = dict(summary=dict(prior), **{
                key + "_pool": _read_only_frame(
                    conn, f"SELECT code FROM {key}_pool WHERE trade_date = ?", previous
                ) for key in POOLS
            })

    promotions = data["tier_promotions"]
    if not promotions.empty and "promoted_stocks_json" in promotions.columns:
        promotions["promoted_stocks"] = promotions["promoted_stocks_json"].apply(_parse_history)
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

        from src.history_store import get_history_connection
        with get_history_connection(path, read_only=True) as conn:
            return concept_tags_for_codes(conn, clean)
    except (duckdb.Error, OSError):
        return {}


def concept_tags_for_codes(conn: Any, codes: Sequence[str]) -> dict[str, list[str]]:
    """Use the same active overlapping tags for the ladder and the rotation drill-down."""
    rows = conn.execute(
        """
        SELECT sc.code, cm.concept_name,
               CASE WHEN cm.concept_code LIKE 'CUSTOM_%' THEN 0 ELSE 1 END AS priority,
               cm.member_count
        FROM stock_concepts sc
        INNER JOIN concept_meta cm ON sc.concept_code = cm.concept_code AND cm.is_noise = 0
        WHERE sc.code IN (SELECT unnest(?)) AND cm.concept_name IS NOT NULL
        ORDER BY sc.code ASC, priority ASC, cm.member_count ASC, cm.concept_name ASC
        """, [list(codes)],
    ).fetchall()

    result: dict[str, list[str]] = {}
    for code, concept_name, _, _ in rows:
        key = str(code).zfill(6)
        name = str(concept_name)
        labels = result.setdefault(key, [])
        if name not in labels:
            labels.append(name)
    return result


def build_theme_observation_rows(
    concept_rows: Sequence[Mapping[str, Any]],
    wave_rows: Sequence[Mapping[str, Any]],
    trade_date: str,
) -> list[dict[str, Any]]:
    """Combine daily concept evidence and wave state without inventing fund data.

    The helper accepts plain rows so the observation contract can be replayed with
    synthetic samples. A net outflow supplied by a future source stays visible as
    a divergence hint and never removes an active theme. Missing fund evidence is
    represented as pending instead of zero.
    """
    waves_by_code: dict[str, list[Mapping[str, Any]]] = {}
    for wave in wave_rows:
        code = str(wave.get("concept_code", ""))
        if code:
            waves_by_code.setdefault(code, []).append(wave)

    rows: list[dict[str, Any]] = []
    for raw in concept_rows:
        if raw.get("trade_date", trade_date) != trade_date:
            continue
        code = str(raw.get("concept_code", ""))
        if not code:
            continue
        zt_count = _number(raw.get("zt_count"), 0)
        lianban_count = _number(raw.get("lianban_count"), 0)
        max_height = _number(raw.get("max_height"), 0)
        active = bool(zt_count or lianban_count or max_height)
        matching = [wave for wave in waves_by_code.get(code, [])
                    if wave.get("launch_date") and str(wave["launch_date"]) <= trade_date
                    and wave.get("end_date") == trade_date]
        wave = sorted(matching, key=lambda item: str(item.get("launch_date", "")), reverse=True)[0] if matching else None
        wave_status = str((wave or {}).get("status", ""))
        stage_map = {"LAUNCH": "启动", "SUSTAINED": "持续", "DIVERGENCE": "分歧", "ENDED": "结束"}
        stage = stage_map.get(wave_status, "观察" if active else "待核")
        evidence = []
        if active:
            evidence.append(f"当日涨停{int(zt_count)}家，连板{int(lianban_count)}家")
        if max_height:
            evidence.append(f"最高连板{int(max_height)}板")
        if wave_status:
            evidence.append(f"波段状态{stage_map.get(wave_status, wave_status)}")
        funds_value = raw.get("funds_net")
        parsed_funds = _number(funds_value, None)
        if funds_value is None or funds_value == "" or parsed_funds is None:
            funds = {"direction": "待核", "status": "pending", "net": None, "source": "缺少净流向字段"}
            missing = ["funds_net"]
        else:
            funds_number = parsed_funds
            direction = "inflow" if funds_number > 0 else "outflow" if funds_number < 0 else "flat"
            funds = {"direction": direction, "status": "ready", "net": funds_number, "source": str(raw.get("funds_source", "provided"))}
            missing = []
        divergence = funds["direction"] == "outflow" and active
        rows.append({
            "concept_code": code,
            "concept_name": str(raw.get("concept_name", "")),
            "trade_date": trade_date,
            "active": active,
            "activity": {
                "zt_count": int(zt_count),
                "lianban_count": int(lianban_count),
                "max_height": int(max_height),
                "member_count": int(_number(raw.get("member_count"), 0)),
                "avg_pct": _number(raw.get("avg_pct"), None),
                "up_ratio": _number(raw.get("up_ratio"), None),
                "total_amount": _number(raw.get("total_amount"), None),
                "rank_by_zt": int(_number(raw.get("rank_by_zt"), 999)),
            },
            "funds": funds,
            "stage": stage,
            "wave": {
                "wave_id": str((wave or {}).get("wave_id", "")),
                "status": wave_status or "MISSING",
                "launch_date": str((wave or {}).get("launch_date", "")),
                "end_date": str((wave or {}).get("end_date", "")),
            },
            "divergence": divergence,
            "alerts": ["活跃与净流出并存，保留观察并提示分歧"] if divergence else [],
            "evidence": evidence,
            "missing": missing,
        })
    return rows


def load_theme_observations_readonly(
    trade_date: str,
    history_db_path: Path | str | None = None,
    *,
    limit: int = 30,
) -> dict[str, Any]:
    """Load concept-day and wave evidence from DuckDB in read-only mode."""
    path = Path(history_db_path) if history_db_path is not None else get_default_history_db_path()
    base = {"schema_version": THEME_OBSERVATION_SCHEMA, "trade_date": trade_date, "rows": []}
    if not trade_date or not path.is_file():
        return base | {"status": "missing", "reason": "history_snapshot_missing"}
    try:
        from src.history_store import get_history_connection
        resources = ExitStack()
        conn = resources.enter_context(get_history_connection(path, read_only=True))
    except Exception:
        return base | {"status": "missing", "reason": "history_snapshot_unavailable"}
    try:
        tables = {str(row[0]) for row in conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
        ).fetchall()}
        if "concept_daily" not in tables:
            return base | {"status": "missing", "reason": "concept_daily_missing"}
        concept_rows = conn.execute(
            """
            SELECT * FROM concept_daily
            WHERE trade_date = ?
            ORDER BY rank_by_zt ASC, zt_count DESC, concept_name ASC
            LIMIT ?
            """,
            [trade_date, max(1, min(100, int(limit)))],
        ).fetchall()
        columns = [str(row[0]) for row in conn.execute("DESCRIBE concept_daily").fetchall()]
        concept = [dict(zip(columns, row)) for row in concept_rows]
        waves: list[dict[str, Any]] = []
        if "theme_waves" in tables:
            wave_rows = conn.execute(
                "SELECT * FROM theme_waves WHERE launch_date <= ? AND end_date = ?",
                [trade_date, trade_date],
            ).fetchall()
            wave_columns = [str(row[0]) for row in conn.execute("DESCRIBE theme_waves").fetchall()]
            waves = [dict(zip(wave_columns, row)) for row in wave_rows]
    except Exception:
        return base | {"status": "missing", "reason": "history_snapshot_unavailable"}
    finally:
        resources.close()
    rows = build_theme_observation_rows(concept, waves, trade_date)
    return base | {"status": "ready" if rows else "missing", "reason": "" if rows else "concept_sample_missing", "rows": rows}


_CYCLE_PHASE_MAP = {
    "冰点期": "冰点",
    "弱修复 / 试错期": "修复",
    "震荡分歧期": "分歧",
    "主升发酵期": "高潮",
    "高潮过热期": "高潮",
}


def _cycle_scope_rows(theme_rows: Sequence[Mapping[str, Any]] | None) -> dict[str, list[dict[str, Any]]]:
    old: list[dict[str, Any]] = []
    new_candidates: list[dict[str, Any]] = []
    unknown: list[dict[str, Any]] = []
    for raw in theme_rows or []:
        row = dict(raw)
        stage = str(row.get("stage", ""))
        if stage in {"启动", "观察"}:
            row["cycle_scope"] = "new_candidate"
            new_candidates.append(row)
        elif stage in {"持续", "分歧", "结束"}:
            row["cycle_scope"] = "old_cycle"
            old.append(row)
        else:
            row["cycle_scope"] = "unknown"
            unknown.append(row)
    return {"old": old, "new_candidates": new_candidates, "unknown": unknown}


def build_cycle_observation(
    market_rows: Sequence[Mapping[str, Any]],
    trade_date: str,
    *,
    theme_rows: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build an evidence-first two-layer cycle view without changing historical scores."""
    base = {
        "schema_version": CYCLE_OBSERVATION_SCHEMA,
        "trade_date": trade_date,
        "rows": [],
        "cycles": {"market": {}, "old_cycle": [], "new_cycle_candidates": [], "unknown": []},
    }
    normalized: list[dict[str, Any]] = []
    for raw in sorted(market_rows, key=lambda item: str(item.get("trade_date", ""))):
        row = dict(raw)
        row["trade_date"] = str(row.get("trade_date", ""))
        row["emotion_score"] = _number(row.get("emotion_score"), None)
        phase = row.get("emotion_phase")
        row["emotion_phase"] = phase.strip() if isinstance(phase, str) else ""
        missing = [
            field for field, value in (
                ("emotion_score", row["emotion_score"]),
                ("emotion_phase", row["emotion_phase"]),
            ) if value in (None, "")
        ]
        row["missing"] = missing
        normalized.append(row)
    target = next((row for row in reversed(normalized) if row["trade_date"] == str(trade_date)), None)
    scope = _cycle_scope_rows(theme_rows)
    if target is None:
        return base | {
            "status": "missing",
            "reason": "cycle_target_missing",
            "cycles": base["cycles"] | {
                "old_cycle": scope["old"],
                "new_cycle_candidates": scope["new_candidates"],
                "unknown": scope["unknown"],
            },
        }

    target_index = normalized.index(target)
    prior = normalized[max(0, target_index - 4):target_index]
    current_score = target["emotion_score"]
    previous_score = next((row["emotion_score"] for row in reversed(prior) if row["emotion_score"] is not None), None)
    score_delta = round(current_score - previous_score, 1) if current_score is not None and previous_score is not None else None
    continuity_days = 0
    for row in reversed(normalized[:target_index + 1]):
        phase = row["emotion_phase"]
        if phase == "主升发酵期":
            continuity_days += 1
        else:
            break
    current_phase = target["emotion_phase"]
    if not current_phase:
        big_phase = "待核"
    elif current_phase == "主升发酵期":
        big_phase = "主升"
    elif current_phase == "高潮过热期":
        big_phase = "高位震荡" if score_delta is not None and score_delta < 0 else "主升"
    elif current_phase == "冰点期":
        big_phase = "主跌" if score_delta is not None and score_delta <= 0 else "低位震荡"
    elif current_phase == "弱修复 / 试错期":
        big_phase = "低位震荡"
    else:
        big_phase = "高位震荡" if current_score is not None and current_score >= 60 else "低位震荡"

    support: list[str] = []
    counter: list[str] = []
    unmet: list[str] = []
    if current_score is not None:
        support.append(f"当日情绪分 {current_score:.1f}")
    if score_delta is not None:
        (support if score_delta >= 0 else counter).append(f"相对前一有效日 {score_delta:+.1f}")
    for field, label in (("max_height", "最高板"), ("lianban_count", "连板家数"), ("prev_lb_avg_pct", "昨日连板溢价"), ("prev_lb_win_rate", "昨日连板红盘率")):
        value = target.get(field)
        if value not in (None, ""):
            parsed = _number(value, None)
            if parsed is not None:
                support.append(f"{label} {parsed:g}")
            else:
                target["missing"].append(field)
        else:
            target["missing"].append(field)
    if _number(target.get("dt_count"), None) is not None and _number(target.get("dt_count"), 0) > 0:
        counter.append(f"跌停家数 {_number(target.get('dt_count'), 0):g}")
    if _number(target.get("zb_rate"), None) is not None and _number(target.get("zb_rate"), 0) > 0:
        counter.append(f"炸板率 {_number(target.get('zb_rate'), 0):g}%")
    if big_phase == "主升" and continuity_days < 2:
        unmet.append("主升需要至少连续两日同向证据")
    if not current_phase:
        unmet.append("情绪阶段标签缺失")
    status = "ready" if not target["missing"] else "pending"
    confirmed = status == "ready" and not unmet
    small_phase = _CYCLE_PHASE_MAP.get(current_phase, "待核")
    row = {
        "trade_date": str(trade_date),
        "big_phase": big_phase,
        "big_phase_confirmed": confirmed,
        "small_phase": small_phase,
        "small_phase_source": current_phase or "待核",
        "continuity_days": continuity_days,
        "score_delta": score_delta,
        "support": list(dict.fromkeys(support)),
        "counter_evidence": list(dict.fromkeys(counter)),
        "unmet": list(dict.fromkeys(unmet)),
        "missing": sorted(set(target["missing"])),
        "status": status,
        "evidence_as_of": str(trade_date),
    }
    normalized[target_index] = normalized[target_index] | row
    market_cycle = {
        "phase": big_phase,
        "confirmed": confirmed,
        "candidate": "主升" if big_phase == "主升" and not confirmed else "",
        "small_phase": small_phase,
        "support": row["support"],
        "counter_evidence": row["counter_evidence"],
        "unmet": row["unmet"],
        "missing": row["missing"],
        "status": status,
        "evidence_as_of": str(trade_date),
    }
    return base | {
        "status": status,
        "reason": "" if status == "ready" else "cycle_evidence_incomplete",
        "rows": normalized,
        "cycles": {
            "market": market_cycle,
            "old_cycle": scope["old"],
            "new_cycle_candidates": scope["new_candidates"],
            "unknown": scope["unknown"],
        },
    }


def _observed(rows, trade_date, themes, path, source, evidence=(), outcomes=()):
    current = build_cycle_observation(rows, trade_date, theme_rows=themes)
    previous = _previous_candidate(trade_date)
    prior = [row for row in rows if previous and row["trade_date"] <= previous]
    baseline = build_cycle_observation(prior, previous or "")["cycles"]["market"]
    return current | {"source": source, "axes": cycle_axes(current, baseline, path, evidence, outcomes)}


def snapshot_cycle(data: Mapping[str, Any] | None, trade_date: str, themes: list,
                   history_db_path: Path | str | None = None) -> dict[str, Any]:
    """Use one SQLite snapshot for both the selected session and its comparison series."""
    summary = (data or {}).get("summary") or {}
    rows = []
    if trade_date and summary.get("trade_date") == trade_date:
        rows = _json_value(_frame(data.get("cycle_history")).to_dict(orient="records"))
        display = _snapshot_display(data, summary, data.get("prev_zt_pool"))
        rows.append({"trade_date": trade_date, **_summary(display)})
    def records(key):
        return _json_value(_frame((data or {}).get(key)).to_dict(orient="records"))

    result = _observed(rows, trade_date, themes, history_db_path, "daily_summary",
                       records("prior_topics"), records("prev_zt_pool"))
    if rows:
        result["comparison"] = compare_sources(trade_date, display, data, history_db_path)
    return result


def load_cycle_observation_readonly(
    trade_date: str,
    history_db_path: Path | str | None = None,
    *,
    theme_rows: Sequence[Mapping[str, Any]] | None = None,
    feedback: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Load historical market evidence without rewriting or backfilling it."""
    path = Path(history_db_path) if history_db_path is not None else get_default_history_db_path()
    if not trade_date or not path.is_file():
        result = build_cycle_observation([], trade_date, theme_rows=theme_rows)
        return result | {"status": "missing", "reason": "history_snapshot_missing"}
    try:
        from src.history_store import get_history_connection
        resources = ExitStack()
        conn = resources.enter_context(get_history_connection(path, read_only=True))
    except Exception:
        result = build_cycle_observation([], trade_date, theme_rows=theme_rows)
        return result | {"status": "missing", "reason": "history_snapshot_unavailable"}
    try:
        tables = {str(row[0]) for row in conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
        ).fetchall()}
        if "hist_market_daily" not in tables:
            result = build_cycle_observation([], trade_date, theme_rows=theme_rows)
            return result | {"status": "missing", "reason": "cycle_source_missing"}
        fields = {row[0] for row in conn.execute("DESCRIBE hist_market_daily").fetchall()}
        win_rate = "prev_lb_win_rate" if "prev_lb_win_rate" in fields else "NULL"
        rows = conn.execute(
            "SELECT trade_date, emotion_score, emotion_phase, max_height, zt_count, "
            f"lianban_count, dt_count, zb_rate, prev_lb_avg_pct, {win_rate}, promo_lb_rate, "
            + ("total_amount " if "total_amount" in fields else "NULL ")
            + "FROM hist_market_daily WHERE trade_date <= ? ORDER BY trade_date DESC LIMIT 30",
            [trade_date],
        ).fetchall()
        columns = ["trade_date", "emotion_score", "emotion_phase", "max_height", "zt_count", "lianban_count", "dt_count", "zb_rate", "prev_lb_avg_pct", "prev_lb_win_rate", "promo_lb_rate"]
        columns.append("total_amount")
        market_rows = [dict(zip(columns, row)) for row in reversed(rows)]
        if feedback is not None and market_rows and market_rows[-1]["trade_date"] == trade_date:
            for key in ("prev_lb_avg_pct", "prev_lb_win_rate", "promo_lb_rate"):
                market_rows[-1][key] = feedback.get(key)
    except Exception:
        result = build_cycle_observation([], trade_date, theme_rows=theme_rows)
        return result | {"status": "missing", "reason": "cycle_snapshot_unavailable"}
    finally:
        resources.close()
    return _observed(market_rows, trade_date, theme_rows, path, "hist_market_daily")


def build_anomaly_space_rows(candidate_rows: Sequence[Mapping[str, Any]], trade_date: str) -> dict[str, Any]:
    """Shape raw 10/30-day anomaly evidence without assigning a rating.

    The caller may provide intraday and close measurements from a read-only source.
    Missing intraday evidence stays pending. First-board and two-board groups are
    views over the same rows, so an untriggered stock is never removed from the
    ladder or treated as a regulatory conclusion.
    """
    rows: list[dict[str, Any]] = []
    for raw in candidate_rows:
        code = str(raw.get("code") or "").strip()
        if not code:
            continue
        code = code.zfill(6)
        lianban = int(_number(raw.get("lianban_count"), 0))
        close_distance = _number(raw.get("close_distance_pct"), None)
        intraday_distance = _number(raw.get("intraday_distance_pct"), None)
        close_pullback = _number(raw.get("close_pullback_pct"), None)
        intraday_pullback = _number(raw.get("intraday_pullback_pct"), None)
        paths = raw.get("paths") if raw.get("data_status") == "ready" else None
        first = next((p["start"] for p in paths or [] if p["first"]["below"]), None)
        pair = next((p["start"] for p in paths or [] if p["both_below"]), None)
        missing: list[str] = []
        if not paths:
            missing.append("paths")
        if close_pullback is None:
            missing.append("close_pullback_pct")
        if intraday_distance is None:
            missing.append("intraday_distance_pct")
        if intraday_pullback is None:
            missing.append("intraday_pullback_pct")
        if close_distance is None:
            missing.append("close_distance_pct")
        status = "ready" if paths else "pending"
        rows.append({
            "trade_date": trade_date,
            "code": code,
            "name": str(raw.get("name", "")),
            "lianban_count": lianban,
            "raw_deviation_10d_pct": _number(raw.get("dev_10d"), None),
            "raw_deviation_30d_pct": _number(raw.get("dev_30d"), None),
            "trigger_line_headroom_pct": _number(raw.get("t1_trigger_headroom_pct", raw.get("t1_pct")), None),
            "triggered_10d": raw.get("triggered_10d"),
            "triggered_30d": raw.get("triggered_30d"),
            "paths": paths or [],
            "limit_pct": raw.get("limit_pct") if paths else None,
            "first_start": first, "pair_start": pair,
            "distance": {"intraday_pct": intraday_distance, "close_pct": close_distance},
            "pullback": {"intraday_pct": intraday_pullback, "close_pct": close_pullback},
            "status": status,
            "missing": sorted(set(missing)),
            "first_board_untriggered": first is not None,
            "two_board_untriggered": pair is not None,
            "evidence": [item for item in (str(raw.get("evidence", "")),) if item],
        })
    return {
        "schema_version": ANOMALY_SPACE_SCHEMA,
        "trade_date": trade_date,
        "status": "ready" if rows else "missing",
        "reason": "" if rows else "anomaly_sample_missing",
        "rows": rows,
        "groups": {
            "space_release": [{"code": row["code"]} for row in rows if row["paths"]],
            "first_board_untriggered": [{"code": row["code"]} for row in rows if row["first_board_untriggered"]],
            "two_board_untriggered": [{"code": row["code"]} for row in rows if row["two_board_untriggered"]],
        },
    }


def _benchmark_index_for_code(code: str) -> str:
    rule = get_benchmark_for_code(str(code).zfill(6))
    return rule[0] if rule else ""


def _pending_anomaly_candidates(
    candidate_rows: Sequence[Mapping[str, Any]], reason: str,
) -> list[dict[str, Any]]:
    return [
        {**dict(candidate), "data_status": "pending", "evidence": reason}
        for candidate in candidate_rows
    ]


def load_anomaly_space_readonly(
    trade_date: str,
    candidate_rows: Sequence[Mapping[str, Any]],
    history_db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Read daily bars and benchmark closes without initializing DuckDB."""
    path = Path(history_db_path) if history_db_path is not None else get_default_history_db_path()
    if not candidate_rows:
        return build_anomaly_space_rows([], trade_date)
    if not trade_date or not path.is_file():
        rows = _pending_anomaly_candidates(candidate_rows, "history_snapshot_missing")
        return build_anomaly_space_rows(rows, trade_date) | {"reason": "history_snapshot_missing"}
    try:
        import duckdb
        from src.anomaly_projection import project_space
        from src.history_store import get_history_connection
    except ImportError:
        return build_anomaly_space_rows(_pending_anomaly_candidates(candidate_rows, "依赖缺失"), trade_date)
    try:
        resources = ExitStack()
        conn = resources.enter_context(get_history_connection(path, read_only=True))
    except (duckdb.Error, OSError):
        rows = _pending_anomaly_candidates(candidate_rows, "history_snapshot_unavailable")
        return build_anomaly_space_rows(rows, trade_date) | {"reason": "history_snapshot_unavailable"}
    measured: list[dict[str, Any]] = []
    try:
        columns = {row[0] for row in conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'main' AND table_name = 'daily_bars'"
        ).fetchall()}
        optional = ", ".join(col if col in columns else "NULL" for col in ("high", "tradestatus", "is_st"))
        codes = [str(row.get("code") or "").zfill(6) for row in candidate_rows]
        benchmarks = sorted({_benchmark_index_for_code(code) for code in codes} - {""})
        by_code: dict[str, list] = {}
        by_index: dict[str, list] = {}
        for code, day, close, ref, pct, high, traded, st in conn.execute(
            f"SELECT code, trade_date, close, preclose, pct_chg, {optional} FROM daily_bars "
            "WHERE code IN (SELECT unnest(?)) AND trade_date IN ("
            "SELECT DISTINCT trade_date FROM daily_bars WHERE trade_date <= ? ORDER BY trade_date DESC LIMIT 45) "
            "ORDER BY trade_date", [codes, trade_date],
        ).fetchall():
            by_code.setdefault(code, []).append((day, close, high, ref, pct, traded, st))
        tables = {row[0] for row in conn.execute("SHOW TABLES").fetchall()}
        # Compare independent calendars so a shared omission cannot compress the window.
        dates_sql = "SELECT trade_date FROM daily_bars"
        if "index_daily_bars" in tables:
            dates_sql += " UNION ALL SELECT trade_date FROM index_daily_bars"
            for benchmark, day, close in conn.execute(
                "SELECT index_code, trade_date, close FROM index_daily_bars "
                "WHERE index_code IN (SELECT unnest(?)) AND trade_date <= ? "
                "QUALIFY row_number() OVER (PARTITION BY index_code ORDER BY trade_date DESC) <= 31 "
                "ORDER BY trade_date", [benchmarks, trade_date],
            ).fetchall():
                by_index.setdefault(benchmark, []).append((day, close))
        if "hist_market_daily" in tables:
            dates_sql += " UNION ALL SELECT trade_date FROM hist_market_daily"
        calendar = [r[0] for r in conn.execute(
            f"SELECT DISTINCT trade_date FROM ({dates_sql}) WHERE trade_date <= ? "
            "ORDER BY trade_date DESC LIMIT 31", [trade_date],
        ).fetchall()][::-1]
        for benchmark in benchmarks:
            levels = dict(by_index.get(benchmark, []))
            by_index[benchmark] = [(day, levels.get(day)) for day in calendar]
        minutes: dict[str, list] = {}
        if "bars_5m" in tables:
            try:
                for code, end, high, close in conn.execute(
                    "SELECT code, bar_time, high, close FROM bars_5m WHERE trade_date = ? "
                    "AND code IN (SELECT unnest(?)) ORDER BY bar_time", [trade_date, codes + benchmarks],
                ).fetchall():
                    minutes.setdefault(code, []).append((end, high, close))
            except duckdb.Error:
                # Optional intraday evidence cannot invalidate otherwise usable daily bars.
                minutes.clear()
    except duckdb.Error:
        rows = _pending_anomaly_candidates(candidate_rows, "anomaly_snapshot_unavailable")
        return build_anomaly_space_rows(rows, trade_date) | {"reason": "anomaly_snapshot_unavailable"}
    finally:
        resources.close()
    for candidate, code in zip(candidate_rows, codes):
        rule = get_benchmark_for_code(code) or ("", "缺适用基准", None)
        bars = by_code.get(code, [])
        limit = None
        if (bars and all(b[-1] == 0 for b in bars if b[-2] == 1) and "ST" not in str(candidate.get("name", "")).upper()
                and candidate.get("is_st", 0) == 0
                and (candidate.get("limit_pct") is None or _number(candidate["limit_pct"], None) == rule[2])):
            limit = rule[2]
        projection = project_space(
            [row[:-1] for row in bars[-31:]], by_index.get(rule[0], []), trade_date, limit,
            minutes=minutes.get(code), index_minutes=minutes.get(rule[0]),
        )
        notes = [rule[1], projection["evidence"]]
        if rule[0] and not dict(by_index.get(rule[0], [])).get(trade_date):
            notes.append(f"{rule[0]} 缺 {trade_date} 基准收盘")
        if not minutes.get(code):
            notes.append("缺个股 5 分钟线")
        if rule[0] and not minutes.get(rule[0]):
            notes.append("缺基准 5 分钟线")
        measured.append({**candidate, **projection, "evidence": " · ".join(notes)})
    return build_anomaly_space_rows(measured, trade_date)
