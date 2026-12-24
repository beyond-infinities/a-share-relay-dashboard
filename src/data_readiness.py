"""Offline-first, strictly read-only data readiness diagnostics and 3-tier cold-start presets.

Probes SQLite (`market.db`) and DuckDB (`history.duckdb`) in at most ONE read-only connection per
database (zero network calls, zero file creation, zero WAL mutation), computes the 5 core storage
health dimensions plus daily-bar gap status, and emits actionable `ReadinessHint` objects for all
11 UI sub-views alongside the 3 cold-start onboarding starter packs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import sqlite3
from typing import Any

import duckdb

from src.db import DEFAULT_DB_PATH
from src.history_store import DEFAULT_HISTORY_DB_PATH, get_history_connection
from src.history_sync import DailyBarsGapStatus, compute_daily_bars_gap_from_coverage
from src.pipeline import PipelineOptions

ALL_VIEW_IDS: tuple[str, ...] = (
    "relay",
    "anomaly",
    "emotion",
    "journal",
    "dragon_radar",
    "theme_rotation",
    "custom_themes",
    "trades",
    "strategy",
    "sync_center",
    "usage_settings",
)

STARTER_PACK_IDS: tuple[str, ...] = (
    "quick_start",
    "short_term_standard",
    "full_quant_3y",
)


@dataclass
class DataHealthMetrics:
    """Five-dimension local database health summary collected via single read-only probes."""

    # 1. EOD post-close pools (SQLite market.db)
    market_db_exists: bool = False
    eod_days: int = 0
    eod_min_date: str = ""
    eod_max_date: str = ""
    trade_executions_count: int = 0
    round_trips_count: int = 0

    # 2. Historical daily OHLCV & reconstructed market emotion (DuckDB)
    history_db_exists: bool = False
    stock_meta_count: int = 0
    daily_bar_stock_count: int = 0
    daily_bars_count: int = 0
    daily_bars_bulk_days: int = 0
    daily_bars_any_days: int = 0
    daily_bars_min_date: str = ""
    daily_bars_max_date: str = ""
    rebuilt_emotion_days: int = 0
    rebuilt_emotion_max_date: str = ""

    # 3. F10 modern multi-label concepts & user CUSTOM_* themes (DuckDB)
    f10_stocks: int = 0
    active_concepts: int = 0
    custom_themes: int = 0
    concept_daily_days: int = 0
    concept_daily_max_date: str = ""

    # 4. Theme waves, dragon candidates & pruned 5-minute VWAP cache (DuckDB)
    theme_waves_count: int = 0
    sustained_waves_count: int = 0
    dragon_candidates_count: int = 0
    bars_5m_pairs: int = 0

    # 5. Severe-anomaly exchange benchmark indices & recent QFQ cache (DuckDB)
    index_days: int = 0
    index_codes_count: int = 0
    index_max_date: str = ""
    qfq_stocks_count: int = 0


@dataclass
class ReadinessStepStatus:
    """Single dependency step shown in multi-stage readiness checklists (e.g. Dragon Radar)."""

    key: str
    label: str
    done: bool = False
    current_text: str = ""


@dataclass
class ReadinessAction:
    """Concrete one-click background pipeline action attached to a view readiness hint."""

    action_id: str
    button_label: str
    job_title: str
    trigger_source: str
    options: PipelineOptions
    eta_label: str = ""
    adjustable_days_default: int | None = None


@dataclass
class ReadinessHint:
    """Structured per-view readiness diagnosis and remediation recommendation."""

    view_id: str
    status: str = "ready"  # "ready" | "partial" | "missing"
    severity: str = "ok"  # "ok" | "info" | "warning" | "error"
    title: str = ""
    reason: str = ""
    missing_summary: str = ""
    recommended_pack_id: str = ""
    steps: list[ReadinessStepStatus] = field(default_factory=list)
    action: ReadinessAction | None = None


@dataclass
class StarterPackSpec:
    """Definition of one Sync Center cold-start onboarding tier."""

    pack_id: str
    tier_num: int
    badge: str
    title: str
    eta_label: str
    summary: str
    includes: list[str]
    unlocks_views: list[str]
    job_title: str
    options: PipelineOptions


@dataclass
class DataReadinessReport:
    """Unified dual-database readiness report consumed by Sync Center and all 11 sub-views."""

    overall_stage: str = "empty"  # "empty" | "bootstrap" | "starter_ready" | "short_term_ready" | "quant_ready"
    is_cold_start: bool = True
    recommended_pack_id: str = "quick_start"
    ready_view_count: int = 0
    total_view_count: int = len(ALL_VIEW_IDS)
    metrics: DataHealthMetrics = field(default_factory=DataHealthMetrics)
    gap_status: DailyBarsGapStatus = field(default_factory=DailyBarsGapStatus)
    view_hints: dict[str, ReadinessHint] = field(default_factory=dict)

    def get_hint(self, view_id: str) -> ReadinessHint | None:
        return self.view_hints.get(view_id)


def _fmt_ymd(td: str) -> str:
    clean = str(td or "").strip()
    if len(clean) == 8 and clean.isdigit():
        return f"{clean[:4]}-{clean[4:6]}-{clean[6:]}"
    return clean or "-"


def get_starter_packs() -> tuple[StarterPackSpec, ...]:
    """Return fresh definitions of the 3 Sync Center cold-start onboarding packages."""
    return (
        StarterPackSpec(
            pack_id="quick_start",
            tier_num=1,
            badge="新手推荐",
            title="🚀 档位 1 · 极速上手包",
            eta_label="1–2 分钟",
            summary="最快体验每日复盘：拉齐近 15 天盘后涨跌停池、4 条监管基准指数、当日全市场日K与近 15 天 F10 现代概念。",
            includes=[
                "近 15 个交易日盘后涨跌停/炸板/跌停池（解锁情绪周期曲线）",
                "4 条交易所严重异动基准指数（90 天）+ 候选股前复权缓存",
                "当日全市场增量日K快照（~10 秒，自动初始化全 A 股代码表）",
                "近 15 天活跃涨停股 F10 现代概念多标签",
            ],
            unlocks_views=["relay", "emotion", "journal"],
            job_title="🚀 新手极速上手包（15日盘后+当日日K+F10）",
            options=PipelineOptions(
                sync_eod=True,
                eod_days=15,
                eod_force=False,
                history_mode="smart_gap",
                history_years=3,
                history_lookback_days=30,
                history_repair_gaps=False,
                sync_concepts=True,
                concept_lookback_days=15,
                concept_force=False,
                rebuild_waves=False,
                wave_mode="incremental",
                wave_incremental_days=30,
                sync_5m=False,
                days_5m=30,
                refresh_trades=True,
            ),
        ),
        StarterPackSpec(
            pack_id="short_term_standard",
            tier_num=2,
            badge="短线主力",
            title="⚖️ 档位 2 · 短线实战标准包",
            eta_label="5–10 分钟",
            summary="解锁全套短线复盘与龙头挖掘：近 20 天盘后池 + 全市场近 60 天日线（含近 30 天快速覆盖）+ F10 多标签 + 主线波段龙头。",
            includes=[
                "近 20 个交易日盘后池 + 4 条监管基准指数",
                "全市场近 60 天日线底座（覆盖 30 日严重异动窗口 & 60 日均线）",
                "近 30 天活跃涨停股 F10 现代概念多标签与概念热度",
                "近 30 天主线概念波段状态机与 Top-3 龙头评分卡",
            ],
            unlocks_views=[
                "relay",
                "anomaly",
                "emotion",
                "journal",
                "dragon_radar",
                "theme_rotation",
                "custom_themes",
                "trades",
            ],
            job_title="⚖️ 短线实战标准包（20日盘后+60日全市场日线+波段龙头）",
            options=PipelineOptions(
                sync_eod=True,
                eod_days=20,
                eod_force=False,
                history_mode="recent_n_days",
                history_years=3,
                history_lookback_days=60,
                history_repair_gaps=True,
                sync_concepts=True,
                concept_lookback_days=30,
                concept_force=False,
                rebuild_waves=True,
                wave_mode="incremental",
                wave_incremental_days=30,
                sync_5m=False,
                days_5m=30,
                refresh_trades=True,
            ),
        ),
        StarterPackSpec(
            pack_id="full_quant_3y",
            tier_num=3,
            badge="量化完整",
            title="🏛️ 档位 3 · 3 年完整量化回测包",
            eta_label="15–25 分钟 · 后台挂机",
            summary="同步 3 年全市场历史日线、大盘情绪和全历史概念波段。5 分钟线只用已有缓存。",
            includes=[
                "近 20 个交易日盘后池 + 4 条监管基准指数",
                "全市场 3 年完整历史日线 + 3 年全量情绪与行业热度重建",
                "近 90 天活跃股 F10 多标签 + 全量 3 年主线概念波段与龙头评分",
                "5 分钟线仅使用已有缓存，本次不下载",
            ],
            unlocks_views=list(ALL_VIEW_IDS),
            job_title="🏛️ 3 年量化回测包（日线、情绪、全量波段）",
            options=PipelineOptions(
                sync_eod=True,
                eod_days=20,
                eod_force=False,
                history_mode="full_market",
                history_years=3,
                history_lookback_days=30,
                history_repair_gaps=True,
                sync_concepts=True,
                concept_lookback_days=90,
                concept_force=False,
                rebuild_waves=True,
                wave_mode="full",
                wave_incremental_days=30,
                sync_5m=False,
                days_5m=90,
                refresh_trades=True,
            ),
        ),
    )


def get_starter_pack(pack_id: str) -> StarterPackSpec:
    """Look up a cold-start package by `pack_id`, raising `ValueError` for unknown IDs."""
    for pack in get_starter_packs():
        if pack.pack_id == pack_id:
            return pack
    raise ValueError(f"Unknown starter pack_id={pack_id!r}; expected one of {STARTER_PACK_IDS}")


def _probe_sqlite_metrics(
    db_path: Path,
    metrics: DataHealthMetrics,
    *,
    recent_limit: int,
    as_of: str = "99999999",
) -> list[str]:
    """Probe SQLite market.db in strict read-only URI mode (never creates files or mutates WAL)."""
    if not db_path.exists():
        return []
    try:
        if db_path.stat().st_size == 0:
            return []
    except OSError:
        return []

    recent_dates: list[str] = []
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=10.0)
        tables = {
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        metrics.market_db_exists = True

        if "daily_summary" in tables:
            agg = conn.execute(
                "SELECT COUNT(*), MIN(trade_date), MAX(trade_date) FROM daily_summary"
            ).fetchone()
            if agg:
                metrics.eod_days = int(agg[0] or 0)
                metrics.eod_min_date = str(agg[1] or "")
                metrics.eod_max_date = str(agg[2] or "")
            rows = conn.execute(
                "SELECT trade_date FROM daily_summary WHERE trade_date <= ? ORDER BY trade_date DESC LIMIT ?",
                (as_of, max(10, int(recent_limit))),
            ).fetchall()
            recent_dates = sorted(str(r[0]) for r in rows if r[0] and len(str(r[0])) == 8 and str(r[0]).isdigit())

        if "trade_executions" in tables:
            row = conn.execute("SELECT COUNT(*) FROM trade_executions").fetchone()
            metrics.trade_executions_count = int(row[0] or 0) if row else 0

        if "trade_round_trips" in tables:
            row = conn.execute("SELECT COUNT(*) FROM trade_round_trips").fetchone()
            metrics.round_trips_count = int(row[0] or 0) if row else 0
    except sqlite3.Error:
        return recent_dates
    finally:
        if conn is not None:
            conn.close()
    return recent_dates


def _probe_duckdb_metrics(
    db_path: Path,
    metrics: DataHealthMetrics,
    *,
    recent_limit: int,
    as_of: str = "99999999",
) -> dict[str, Any]:
    """Probe DuckDB history.duckdb in ONE strict read-only connection (never creates files)."""
    empty_cov: dict[str, Any] = {
        "exists": False,
        "stock_meta_count": 0,
        "daily_bar_stock_count": 0,
        "bulk_threshold": 1,
        "duckdb_min_date": "",
        "duckdb_max_date": "",
        "bulk_min_date": "",
        "bulk_max_date": "",
        "day_counts": {},
        "recent_index_dates": [],
    }
    if not db_path.exists():
        return empty_cov
    try:
        if db_path.stat().st_size == 0:
            return empty_cov
    except OSError:
        return empty_cov

    lim = max(10, int(recent_limit))
    cov = dict(empty_cov)
    try:
        with get_history_connection(db_path, read_only=True) as conn:
            tables = {
                str(r[0])
                for r in conn.execute(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
                ).fetchall()
            }
            metrics.history_db_exists = True
            cov["exists"] = True

            if "stock_meta" in tables:
                try:
                    row = conn.execute("SELECT COUNT(*) FROM stock_meta").fetchone()
                    metrics.stock_meta_count = int(row[0] or 0) if row else 0
                except duckdb.Error:
                    pass

            if "daily_bars" in tables:
                try:
                    bar_stock_row = conn.execute("SELECT COUNT(DISTINCT code) FROM daily_bars").fetchone()
                    metrics.daily_bar_stock_count = int(bar_stock_row[0] or 0) if bar_stock_row else 0
                    all_day_rows = conn.execute(
                        """
                        SELECT trade_date, COUNT(*) AS cnt
                        FROM daily_bars
                        GROUP BY trade_date
                        ORDER BY trade_date DESC
                        """
                    ).fetchall()
                    clean_days = [(str(r[0]), int(r[1] or 0)) for r in all_day_rows if r[0]]
                    metrics.daily_bars_count = sum(cnt for _, cnt in clean_days)
                    metrics.daily_bars_any_days = len(clean_days)
                    metrics.daily_bars_max_date = clean_days[0][0] if clean_days else ""
                    metrics.daily_bars_min_date = clean_days[-1][0] if clean_days else ""

                    universe = max(metrics.daily_bar_stock_count, metrics.stock_meta_count)
                    threshold = max(1, int(universe * 0.5))
                    bulk_dates = [td for td, cnt in clean_days if cnt >= threshold]
                    metrics.daily_bars_bulk_days = len(bulk_dates)

                    as_of_stocks = metrics.daily_bar_stock_count
                    if as_of < metrics.daily_bars_max_date:
                        clean_days = [(td, n) for td, n in clean_days if td <= as_of]
                        as_of_stocks = conn.execute(
                            "SELECT COUNT(DISTINCT code) FROM daily_bars WHERE trade_date <= ?", [as_of]
                        ).fetchone()[0]
                        universe = max(as_of_stocks, metrics.stock_meta_count)
                        threshold = max(1, int(universe * 0.5))
                        bulk_dates = [td for td, cnt in clean_days if cnt >= threshold]
                    cov["stock_meta_count"] = metrics.stock_meta_count
                    cov["daily_bar_stock_count"] = as_of_stocks
                    cov["bulk_threshold"] = threshold
                    cov["duckdb_min_date"] = clean_days[-1][0] if clean_days else ""
                    cov["duckdb_max_date"] = clean_days[0][0] if clean_days else ""
                    cov["bulk_min_date"] = bulk_dates[-1] if bulk_dates else ""
                    cov["bulk_max_date"] = bulk_dates[0] if bulk_dates else ""
                    cov["day_counts"] = {td: cnt for td, cnt in clean_days[:lim]}
                except duckdb.Error:
                    pass
            else:
                cov["stock_meta_count"] = metrics.stock_meta_count

            if "hist_market_daily" in tables:
                try:
                    row = conn.execute("SELECT COUNT(*), MAX(trade_date) FROM hist_market_daily").fetchone()
                    metrics.rebuilt_emotion_days = int(row[0] or 0) if row else 0
                    metrics.rebuilt_emotion_max_date = str(row[1] or "") if row else ""
                except duckdb.Error:
                    pass

            if "stock_f10_checkpoint" in tables:
                try:
                    row = conn.execute("SELECT COUNT(*) FROM stock_f10_checkpoint").fetchone()
                    metrics.f10_stocks = int(row[0] or 0) if row else 0
                except duckdb.Error:
                    pass

            if "concept_meta" in tables:
                try:
                    cm_cols = {
                        str(r[0])
                        for r in conn.execute(
                            """
                            SELECT column_name
                            FROM information_schema.columns
                            WHERE table_schema = 'main' AND table_name = 'concept_meta'
                            """
                        ).fetchall()
                    }
                    if "is_noise" in cm_cols:
                        row = conn.execute(
                            """
                            SELECT
                                COALESCE(SUM(CASE WHEN is_noise = 0 AND member_count > 0 THEN 1 ELSE 0 END), 0),
                                COALESCE(SUM(CASE WHEN concept_code LIKE 'CUSTOM_%' THEN 1 ELSE 0 END), 0)
                            FROM concept_meta
                            """
                        ).fetchone()
                    elif "member_count" in cm_cols:
                        row = conn.execute(
                            """
                            SELECT
                                COALESCE(SUM(CASE WHEN member_count > 0 THEN 1 ELSE 0 END), 0),
                                COALESCE(SUM(CASE WHEN concept_code LIKE 'CUSTOM_%' THEN 1 ELSE 0 END), 0)
                            FROM concept_meta
                            """
                        ).fetchone()
                    else:
                        row = conn.execute(
                            """
                            SELECT
                                COUNT(*),
                                COALESCE(SUM(CASE WHEN concept_code LIKE 'CUSTOM_%' THEN 1 ELSE 0 END), 0)
                            FROM concept_meta
                            """
                        ).fetchone()
                    if row:
                        metrics.active_concepts = int(row[0] or 0)
                        metrics.custom_themes = int(row[1] or 0)
                except duckdb.Error:
                    pass

            if "concept_daily" in tables:
                try:
                    row = conn.execute(
                        "SELECT COUNT(DISTINCT trade_date), MAX(trade_date) FROM concept_daily"
                    ).fetchone()
                    if row:
                        metrics.concept_daily_days = int(row[0] or 0)
                        metrics.concept_daily_max_date = str(row[1] or "")
                except duckdb.Error:
                    pass

            if "theme_waves" in tables:
                try:
                    tw_cols = {
                        str(r[0])
                        for r in conn.execute(
                            """
                            SELECT column_name
                            FROM information_schema.columns
                            WHERE table_schema = 'main' AND table_name = 'theme_waves'
                            """
                        ).fetchall()
                    }
                    if "sustained_3d" in tw_cols:
                        row = conn.execute(
                            """
                            SELECT
                                COUNT(*),
                                COALESCE(SUM(CASE WHEN sustained_3d = 1 THEN 1 ELSE 0 END), 0)
                            FROM theme_waves
                            """
                        ).fetchone()
                    else:
                        row = conn.execute("SELECT COUNT(*), 0 FROM theme_waves").fetchone()
                    if row:
                        metrics.theme_waves_count = int(row[0] or 0)
                        metrics.sustained_waves_count = int(row[1] or 0)
                except duckdb.Error:
                    pass

            if "dragon_candidates" in tables:
                try:
                    row = conn.execute("SELECT COUNT(*) FROM dragon_candidates").fetchone()
                    metrics.dragon_candidates_count = int(row[0] or 0) if row else 0
                except duckdb.Error:
                    pass

            if "bars_5m" in tables:
                try:
                    row = conn.execute(
                        "SELECT COUNT(DISTINCT trade_date || '|' || code) FROM bars_5m"
                    ).fetchone()
                    metrics.bars_5m_pairs = int(row[0] or 0) if row else 0
                except duckdb.Error:
                    pass

            if "index_daily_bars" in tables:
                try:
                    idx_agg = conn.execute(
                        "SELECT COUNT(DISTINCT trade_date), COUNT(DISTINCT index_code), MAX(trade_date) FROM index_daily_bars"
                    ).fetchone()
                    if idx_agg:
                        metrics.index_days = int(idx_agg[0] or 0)
                        metrics.index_codes_count = int(idx_agg[1] or 0)
                        metrics.index_max_date = str(idx_agg[2] or "")
                    idx_rows = conn.execute(
                        """
                        SELECT DISTINCT trade_date
                        FROM index_daily_bars
                        WHERE trade_date <= ?
                        ORDER BY trade_date DESC
                        LIMIT ?
                        """,
                        [as_of, lim],
                    ).fetchall()
                    cov["recent_index_dates"] = sorted(str(r[0]) for r in idx_rows if r[0])
                except duckdb.Error:
                    pass

            if "recent_qfq_bars" in tables:
                try:
                    row = conn.execute("SELECT COUNT(DISTINCT code) FROM recent_qfq_bars").fetchone()
                    metrics.qfq_stocks_count = int(row[0] or 0) if row else 0
                except duckdb.Error:
                    pass
    except (duckdb.Error, OSError):
        return empty_cov

    return cov


def _build_pack_action(pack: StarterPackSpec, *, trigger_source: str) -> ReadinessAction:
    return ReadinessAction(
        action_id=f"starter_{pack.pack_id}",
        button_label=f"⚡ 一键运行「{pack.title.split(' · ')[-1]}」",
        job_title=pack.job_title,
        trigger_source=trigger_source,
        options=pack.options,
        eta_label=pack.eta_label,
    )


def _build_daily_gap_action(
    *,
    view_id: str,
    days: int,
    button_label: str | None = None,
    rebuild_waves: bool = False,
    repair_gaps: bool = False,
) -> ReadinessAction:
    n_days = max(5, int(days))
    lbl = button_label or f"⚡ 一键补充近 {n_days} 天全市场日线"
    title = (
        f"⚡ 补齐近{n_days}天日线并重算波段"
        if rebuild_waves
        else f"⚡ 补充近{n_days}天全市场日线缺口"
    )
    return ReadinessAction(
        action_id=f"backfill_daily_{n_days}d" + ("_waves" if rebuild_waves else ""),
        button_label=lbl,
        job_title=title,
        trigger_source=f"readiness_{view_id}",
        options=PipelineOptions(
            sync_eod=False,
            history_mode="recent_n_days",
            history_lookback_days=n_days,
            history_repair_gaps=bool(repair_gaps),
            sync_concepts=False,
            rebuild_waves=bool(rebuild_waves),
            wave_mode="incremental",
            wave_incremental_days=max(30, n_days),
            sync_5m=False,
            refresh_trades=False,
        ),
        eta_label="2–5 分钟" if n_days <= 60 else "5–10 分钟",
        adjustable_days_default=n_days,
    )


def _build_view_hints(
    m: DataHealthMetrics,
    gap: DailyBarsGapStatus,
    *,
    overall_stage: str,
    is_cold_start: bool,
    recommended_pack_id: str,
) -> dict[str, ReadinessHint]:
    packs = {p.pack_id: p for p in get_starter_packs()}
    has_active_concepts = m.active_concepts > 0
    hints: dict[str, ReadinessHint] = {}

    # 1. relay (连板梯队)
    if m.eod_days == 0:
        hints["relay"] = ReadinessHint(
            view_id="relay",
            status="missing",
            severity="warning",
            title="盘后涨跌停池尚未初始化",
            reason="连板梯队墙与 4 级晋级漏斗依赖每日盘后涨跌停池；当前盘后库为空，建议一键运行「档位 1 · 极速上手包」（1–2 分钟）补齐近 15 天盘后池与概念标签。",
            missing_summary="缺盘后涨跌停池",
            recommended_pack_id="quick_start",
            action=_build_pack_action(packs["quick_start"], trigger_source="readiness_relay"),
        )
    elif not has_active_concepts:
        hints["relay"] = ReadinessHint(
            view_id="relay",
            status="partial",
            severity="info",
            title="连板梯队已可用，现代概念多标签尚未打标",
            reason="当前可正常查看连板墙与晋级漏斗，但尚未抓取有效 F10 现代概念；补齐近 15 天 F10 标签后可按多标签主线过滤连板股。",
            missing_summary="缺 F10 现代概念",
            recommended_pack_id="quick_start",
            action=ReadinessAction(
                action_id="sync_f10_15d",
                button_label="🏷️ 一键补齐近 15 天 F10 概念标签",
                job_title="🏷️ 补齐近15天 F10 现代概念标签",
                trigger_source="readiness_relay",
                options=PipelineOptions(
                    sync_eod=False,
                    history_mode="none",
                    sync_concepts=True,
                    concept_lookback_days=15,
                    rebuild_waves=False,
                    sync_5m=False,
                    refresh_trades=False,
                ),
                eta_label="~20–40 秒",
            ),
        )
    else:
        hints["relay"] = ReadinessHint(view_id="relay", status="ready", severity="ok")

    # 2. anomaly (严重异动 — 30日200%滚动偏离需至少31个交易日，见 src/anomaly_monitor.py)
    if m.index_codes_count < 4 or m.index_days < 31:
        hints["anomaly"] = ReadinessHint(
            view_id="anomaly",
            status="missing",
            severity="warning",
            title="缺少 4 条交易所严重异动监管基准指数",
            reason=(
                f"严重异动 10 日 100% / 30 日 200% 偏离值必须对标沪主板/深主板/创业板/科创板 4 条基准指数且至少 31 个交易日"
                f"（当前 {m.index_codes_count}/4 条，{m.index_days} 天）；一键同步盘后指数与当日日K即可补齐。"
            ),
            missing_summary=f"基准指数 {m.index_codes_count}/4 条",
            recommended_pack_id="quick_start",
            action=ReadinessAction(
                action_id="sync_anomaly_indices",
                button_label="📡 一键补齐 4 条监管基准指数与当日日K",
                job_title="📡 补齐4条监管基准指数与当日日K",
                trigger_source="readiness_anomaly",
                options=PipelineOptions(
                    sync_eod=True,
                    eod_days=1,
                    history_mode="smart_gap",
                    sync_concepts=False,
                    rebuild_waves=False,
                    sync_5m=False,
                    refresh_trades=False,
                ),
                eta_label="~15–30 秒",
            ),
        )
    elif m.daily_bars_bulk_days == 0:
        hints["anomaly"] = ReadinessHint(
            view_id="anomaly",
            status="missing",
            severity="warning",
            title="历史日线底座为空，无法扫描全市场 10 日 / 30 日严重异动",
            reason="全市场严重异动扫描需要至少 31 个交易日的日线底座来筛选连续异动候选；一键回溯近 60 天全市场日线即可解锁监控与 T+1~T+5 空间测算。",
            missing_summary="缺全市场日线",
            recommended_pack_id="short_term_standard",
            action=_build_daily_gap_action(
                view_id="anomaly",
                days=60,
                repair_gaps=m.daily_bar_stock_count > 0,
            ),
        )
    elif m.daily_bars_bulk_days < 31 and gap.today_covered:
        hints["anomaly"] = ReadinessHint(
            view_id="anomaly",
            status="partial",
            severity="warning",
            title=f"全市场日线仅有 {m.daily_bars_bulk_days} 天（不足 30 日异动窗口所需 31 天）",
            reason="当前已覆盖最新日快照，但 10 日 100% 偏离需至少 11 个交易日、30 日 200% 偏离需至少 31 个交易日；建议回溯近 60 天全市场日线完整解锁异动扫描。",
            missing_summary=f"日线仅 {m.daily_bars_bulk_days}/31 天",
            recommended_pack_id="short_term_standard",
            action=_build_daily_gap_action(view_id="anomaly", days=60, repair_gaps=True),
        )
    elif gap.needs_manual_backfill:
        hints["anomaly"] = ReadinessHint(
            view_id="anomaly",
            status="partial",
            severity="warning",
            title=f"日线底座断档 {gap.gap_trading_days} 个交易日，严重异动扫描可能滞后",
            reason=(
                f"全市场日线覆盖至 {_fmt_ymd(gap.bulk_max_date)}（目标 {_fmt_ymd(gap.target_date)}），"
                f"超出 7 天自动快补阈值；建议一键补充近 {gap.suggested_backfill_days} 天缺口以确保偏离值与压异动空间精准。"
            ),
            missing_summary=f"日线断档 {gap.gap_trading_days} 天",
            action=_build_daily_gap_action(
                view_id="anomaly",
                days=gap.suggested_backfill_days,
                button_label=f"⚡ 一键补充近 {gap.suggested_backfill_days} 天缺口",
                repair_gaps=m.daily_bars_bulk_days < 31,
            ),
        )
    elif m.daily_bars_bulk_days < 31:
        hints["anomaly"] = ReadinessHint(
            view_id="anomaly",
            status="partial",
            severity="warning",
            title=f"全市场日线仅有 {m.daily_bars_bulk_days} 天（不足 30 日异动窗口所需 31 天）",
            reason="10 日 100% 偏离需至少 11 个交易日，30 日 200% 偏离需至少 31 个交易日；建议回溯近 60 天全市场日线完整覆盖 30 日监管窗口。",
            missing_summary=f"日线仅 {m.daily_bars_bulk_days}/31 天",
            recommended_pack_id="short_term_standard",
            action=_build_daily_gap_action(view_id="anomaly", days=60, repair_gaps=True),
        )
    else:
        hints["anomaly"] = ReadinessHint(view_id="anomaly", status="ready", severity="ok")

    # 3. emotion (情绪周期)
    if m.eod_days == 0:
        hints["emotion"] = ReadinessHint(
            view_id="emotion",
            status="missing",
            severity="warning",
            title="当前仅有 0 天盘后数据，暂无情绪周期曲线",
            reason="情绪评分曲线、冰点/高潮区间与昨日连板晋级率趋势依赖连续盘后池序列；建议一键回溯近 15~20 天盘后池（~30 秒）。",
            missing_summary="盘后库 0 天",
            recommended_pack_id="quick_start",
            action=ReadinessAction(
                action_id="backfill_eod_15d",
                button_label="⚡ 一键回溯近 15 天盘后池",
                job_title="⚡ 回溯近15天盘后池（补齐情绪周期）",
                trigger_source="readiness_emotion",
                options=PipelineOptions(
                    sync_eod=True,
                    eod_days=15,
                    eod_force=False,
                    history_mode="none",
                    sync_concepts=False,
                    rebuild_waves=False,
                    sync_5m=False,
                    refresh_trades=False,
                ),
                eta_label="~30 秒",
            ),
        )
    elif m.eod_days < 5:
        hints["emotion"] = ReadinessHint(
            view_id="emotion",
            status="partial",
            severity="warning",
            title=f"当前仅有 {m.eod_days} 天盘后数据，情绪周期仅显示单点/短线段",
            reason=(
                f"当前盘后复盘库仅有 {m.eod_days} 个交易日（不足 5 天），因此情绪曲线只显示单点或极短折线，"
                "无法识别冰点拐点与高潮退潮节奏；建议回溯近 15~20 天盘后池（已同步日期自动跳过）。"
            ),
            missing_summary=f"盘后库仅 {m.eod_days}/5 天",
            recommended_pack_id="quick_start",
            action=ReadinessAction(
                action_id="backfill_eod_15d",
                button_label="⚡ 一键回溯近 15 天盘后池",
                job_title="⚡ 回溯近15天盘后池（补齐情绪周期）",
                trigger_source="readiness_emotion",
                options=PipelineOptions(
                    sync_eod=True,
                    eod_days=15,
                    eod_force=False,
                    history_mode="none",
                    sync_concepts=False,
                    rebuild_waves=False,
                    sync_5m=False,
                    refresh_trades=False,
                ),
                eta_label="~30 秒",
            ),
        )
    else:
        hints["emotion"] = ReadinessHint(view_id="emotion", status="ready", severity="ok")

    # 4. journal (简报与笔记)
    if m.eod_days == 0:
        hints["journal"] = ReadinessHint(
            view_id="journal",
            status="missing",
            severity="warning",
            title="暂无盘后复盘日数据，暂无法生成系统盘后简报",
            reason="同步至少 1 个交易日盘后池后即可自动生成飞书复盘 Markdown 简报并绑定本地持久化笔记（后续重抓行情永不覆盖笔记）。",
            missing_summary="缺盘后快照",
            recommended_pack_id="quick_start",
            action=ReadinessAction(
                action_id="sync_eod_today",
                button_label="⚡ 一键同步最新盘后数据",
                job_title="⚡ 同步最新盘后数据（解锁简报）",
                trigger_source="readiness_journal",
                options=PipelineOptions(
                    sync_eod=True,
                    eod_days=1,
                    history_mode="smart_gap",
                    sync_concepts=True,
                    concept_lookback_days=15,
                    rebuild_waves=False,
                    sync_5m=False,
                    refresh_trades=True,
                ),
                eta_label="~20 秒",
            ),
        )
    else:
        hints["journal"] = ReadinessHint(view_id="journal", status="ready", severity="ok")

    # 5. dragon_radar (主线龙头雷达 — 3-step dependency checklist)
    step_bars = ReadinessStepStatus(
        key="daily_bars_30d",
        label="① 全市场日线底座 ≥ 30 天",
        done=m.daily_bars_bulk_days >= 30,
        current_text=f"当前 {m.daily_bars_bulk_days} 天 / 目标 ≥ 30 天",
    )
    step_f10 = ReadinessStepStatus(
        key="f10_concepts",
        label="② 有效 F10 现代概念 / 自定义精选题材",
        done=has_active_concepts,
        current_text=f"有效概念 {m.active_concepts} 个（F10 {m.f10_stocks} 股 · 自定义 {m.custom_themes} 个）",
    )
    step_waves = ReadinessStepStatus(
        key="theme_waves",
        label="③ 主线概念波段与龙头评分重算",
        done=m.theme_waves_count > 0,
        current_text=f"波段 {m.theme_waves_count} 个（3日确认 {m.sustained_waves_count} 个）",
    )
    dragon_steps = [step_bars, step_f10, step_waves]

    if not (step_bars.done and step_f10.done and step_waves.done):
        if not step_bars.done:
            dragon_action = ReadinessAction(
                action_id="dragon_bootstrap_60d",
                button_label="⚡ 一键补齐近 60 天日线 + F10 + 波段龙头",
                job_title="🐉 补齐近60天日线与主线龙头波段",
                trigger_source="readiness_dragon_radar",
                options=PipelineOptions(
                    sync_eod=False,
                    history_mode="recent_n_days",
                    history_lookback_days=60,
                    history_repair_gaps=True,
                    sync_concepts=not step_f10.done,
                    concept_lookback_days=30,
                    rebuild_waves=True,
                    wave_mode="incremental",
                    wave_incremental_days=30,
                    sync_5m=False,
                    refresh_trades=False,
                ),
                eta_label="5–8 分钟",
                adjustable_days_default=60,
            )
            bottleneck = f"当前卡在第 1 步：全市场日线仅 {m.daily_bars_bulk_days} 天（需 ≥ 30 天以识别 20+10 主线波段与 3 日持续性）"
            missing_lbl = f"日线 {m.daily_bars_bulk_days}/30 天"
        elif not step_f10.done:
            dragon_action = ReadinessAction(
                action_id="dragon_f10_and_waves",
                button_label="🏷️ 一键补齐近 30 天 F10 打标 + 波段重算",
                job_title="🐉 补齐F10概念并重算近30天主线波段",
                trigger_source="readiness_dragon_radar",
                options=PipelineOptions(
                    sync_eod=False,
                    history_mode="none",
                    sync_concepts=True,
                    concept_lookback_days=30,
                    rebuild_waves=True,
                    wave_mode="incremental",
                    wave_incremental_days=30,
                    sync_5m=False,
                    refresh_trades=False,
                ),
                eta_label="1–2 分钟",
            )
            bottleneck = "当前卡在第 2 步：日线底座已满足，但缺少有效（非噪声）F10 多标签概念或自定义精选题材映射"
            missing_lbl = "缺有效概念打标"
        else:
            dragon_action = ReadinessAction(
                action_id="dragon_rebuild_waves_30d",
                button_label="🌊 一键重算近 30 天主线波段与龙头评分",
                job_title="🌊 近30天主线波段与龙头评分重算",
                trigger_source="readiness_dragon_radar",
                options=PipelineOptions(
                    sync_eod=False,
                    history_mode="none",
                    sync_concepts=False,
                    rebuild_waves=True,
                    wave_mode="incremental",
                    wave_incremental_days=30,
                    sync_5m=False,
                    refresh_trades=False,
                ),
                eta_label="~10–30 秒",
            )
            bottleneck = "当前卡在第 3 步：日线与 F10 概念均已就绪，仅需执行一次近 30 天波段与龙头评分重算"
            missing_lbl = "待重算波段"

        hints["dragon_radar"] = ReadinessHint(
            view_id="dragon_radar",
            status="missing" if m.theme_waves_count == 0 else "partial",
            severity="warning",
            title="主线龙头雷达前置依赖未全部就绪（3 步进度如下）",
            reason=f"{bottleneck}；点击下方按钮即可后台自动完成剩余步骤。",
            missing_summary=missing_lbl,
            recommended_pack_id="short_term_standard",
            steps=dragon_steps,
            action=dragon_action,
        )
    elif gap.needs_manual_backfill:
        hints["dragon_radar"] = ReadinessHint(
            view_id="dragon_radar",
            status="partial",
            severity="warning",
            title=f"日线底座断档 {gap.gap_trading_days} 天，主线波段尚未同步至最新交易日",
            reason=(
                f"当前全市场日线覆盖至 {_fmt_ymd(gap.bulk_max_date)}（目标 {_fmt_ymd(gap.target_date)}）；"
                f"建议一键补充近 {gap.suggested_backfill_days} 天日线并顺带增量重算主线波段。"
            ),
            missing_summary=f"日线断档 {gap.gap_trading_days} 天",
            steps=dragon_steps,
            action=_build_daily_gap_action(
                view_id="dragon_radar",
                days=gap.suggested_backfill_days,
                button_label=f"⚡ 补近 {gap.suggested_backfill_days} 天日线 + 重算波段",
                rebuild_waves=True,
            ),
        )
    else:
        hints["dragon_radar"] = ReadinessHint(
            view_id="dragon_radar",
            status="ready",
            severity="ok",
            steps=dragon_steps,
        )

    # 6. theme_rotation (今日题材轮动 — 默认 concept_multi 10 日热力图依赖 DuckDB concept_daily)
    if m.eod_days == 0:
        hints["theme_rotation"] = ReadinessHint(
            view_id="theme_rotation",
            status="missing",
            severity="warning",
            title="盘后涨停池为空，暂无今日题材轮动与近 10 日热力图",
            reason="题材轮动 Top 15 与近 10 日现代概念持续性热力图依赖盘后涨停池、近 15 天全市场日线及 F10 多标签；一键补齐后即可完整查看。",
            missing_summary="缺盘后池与概念热度",
            recommended_pack_id="short_term_standard",
            action=ReadinessAction(
                action_id="backfill_theme_10d",
                button_label="🧭 一键补齐近 10 天盘后池 + 15 日日线与 F10 热度",
                job_title="🧭 补齐近10天盘后池、15日日线与 F10 概念热度",
                trigger_source="readiness_theme_rotation",
                options=PipelineOptions(
                    sync_eod=True,
                    eod_days=10,
                    eod_force=False,
                    history_mode="recent_n_days",
                    history_lookback_days=15,
                    history_repair_gaps=m.daily_bar_stock_count > 0,
                    sync_concepts=True,
                    concept_lookback_days=15,
                    rebuild_waves=False,
                    sync_5m=False,
                    refresh_trades=False,
                ),
                eta_label="2–3 分钟",
            ),
        )
    elif not has_active_concepts:
        need_bars = m.daily_bars_bulk_days < 10
        hints["theme_rotation"] = ReadinessHint(
            view_id="theme_rotation",
            status="partial",
            severity="warning",
            title="现代概念多标签尚未打标（当前仅能查看东财传统行业）",
            reason=(
                "今日题材轮动默认按现代多标签概念统计主线持续性（依赖 F10 标签与 DuckDB `concept_daily` 热度）；"
                "一键补齐活跃股 F10 标签并重建近 10 日概念热度即可完整呈现轮动热力图。"
            ),
            missing_summary="缺 F10 概念热度",
            recommended_pack_id="short_term_standard" if need_bars else "quick_start",
            action=ReadinessAction(
                action_id="backfill_theme_10d",
                button_label=(
                    "🧭 一键补齐 15 日日线 + F10 概念热度"
                    if need_bars
                    else "🧭 一键打标 F10 并重建概念热度"
                ),
                job_title=(
                    "🧭 补齐15日日线与 F10 概念热度"
                    if need_bars
                    else "🧭 打标 F10 并重建近10日概念热度"
                ),
                trigger_source="readiness_theme_rotation",
                options=PipelineOptions(
                    sync_eod=m.eod_days < 10,
                    eod_days=10,
                    eod_force=False,
                    history_mode="recent_n_days" if need_bars else "none",
                    history_lookback_days=15,
                    history_repair_gaps=need_bars and (m.daily_bar_stock_count > 0),
                    sync_concepts=True,
                    concept_lookback_days=15,
                    rebuild_waves=False,
                    sync_5m=False,
                    refresh_trades=False,
                ),
                eta_label="2–3 分钟" if need_bars else "~30–60 秒",
            ),
        )
    elif m.concept_daily_days < 10:
        need_bars = m.daily_bars_bulk_days < 10
        hints["theme_rotation"] = ReadinessHint(
            view_id="theme_rotation",
            status="partial",
            severity="warning",
            title=f"缺少近 10 日现代概念热度序列（当前概念热度 {m.concept_daily_days}/10 天）",
            reason=(
                "今日涨停现代概念 Top 15 与行业视图已可查看，但默认「现代概念多标签」近 10 日持续性热力图依赖 DuckDB `concept_daily`（由全市场日线 × F10 概念聚合生成）；"
                + (
                    f"当前全市场日线仅 {m.daily_bars_bulk_days} 天，一键回溯近 15 天日线并重建 F10 概念热度即可完整呈现 10 日热力图。"
                    if need_bars
                    else "日线底座已就绪，一键触发 F10 概念热度重建即可立刻解锁近 10 日热力图。"
                )
            ),
            missing_summary=f"概念热度 {m.concept_daily_days}/10 天",
            recommended_pack_id="short_term_standard" if need_bars else "",
            action=ReadinessAction(
                action_id="backfill_theme_10d",
                button_label=(
                    "🧭 一键补齐近 15 天日线 + 重建概念热度"
                    if need_bars
                    else "🧭 一键重建近 10 日概念热度"
                ),
                job_title=(
                    "🧭 补齐近15天日线并重建 F10 概念热度"
                    if need_bars
                    else "🧭 重建 F10 概念热度"
                ),
                trigger_source="readiness_theme_rotation",
                options=PipelineOptions(
                    sync_eod=m.eod_days < 10,
                    eod_days=10,
                    eod_force=False,
                    history_mode="recent_n_days" if need_bars else "none",
                    history_lookback_days=15,
                    history_repair_gaps=need_bars,
                    sync_concepts=True,
                    concept_lookback_days=15,
                    rebuild_waves=False,
                    sync_5m=False,
                    refresh_trades=False,
                ),
                eta_label="2–3 分钟" if need_bars else "~20–40 秒",
            ),
        )
    else:
        hints["theme_rotation"] = ReadinessHint(view_id="theme_rotation", status="ready", severity="ok")

    # 7. custom_themes (精选题材库 — save_custom_theme/resolve_stock_tokens 强依赖 stock_meta)
    if m.stock_meta_count == 0:
        hints["custom_themes"] = ReadinessHint(
            view_id="custom_themes",
            status="missing",
            severity="warning",
            title="全 A 股代码元数据表为空，暂无法解析导入精选题材",
            reason="粘贴导入开盘啦等自定义精选题材时，系统需通过 DuckDB `stock_meta` 校验股票名称与 6 位代码；请先一键运行「档位 1 · 极速上手包」自动初始化全 A 股代码表。",
            missing_summary="缺 stock_meta 代码表",
            recommended_pack_id="quick_start",
            action=_build_pack_action(packs["quick_start"], trigger_source="readiness_custom_themes"),
        )
    elif m.daily_bars_bulk_days == 0:
        hints["custom_themes"] = ReadinessHint(
            view_id="custom_themes",
            status="partial",
            severity="info",
            title="已可随时导入精选题材（补齐日线后自动联动波段龙头）",
            reason="全 A 股代码表已就绪，你可以立即粘贴导入自定义精选题材（永久保留不被覆盖）；补齐至少近 30 天全市场日线后，保存精选题材将自动计算对应主线波段与龙头评分。",
            missing_summary="待补日线以算波段",
            recommended_pack_id="short_term_standard",
            action=_build_daily_gap_action(
                view_id="custom_themes",
                days=30,
                repair_gaps=m.daily_bar_stock_count > 0,
            ),
        )
    else:
        hints["custom_themes"] = ReadinessHint(view_id="custom_themes", status="ready", severity="ok")

    # 8. trades (交割单归因)
    if m.trade_executions_count > 0 and m.daily_bar_stock_count == 0:
        hints["trades"] = ReadinessHint(
            view_id="trades",
            status="partial",
            severity="warning",
            title="交割单已导入，缺少个股历史日线用于 K 线复盘与卖后 3 日归因",
            reason=f"已检测到 {m.trade_executions_count} 笔成交流水；一键仅补齐交割单个股日线（几秒钟）即可解锁 B/S 复盘 K 线与卖后 3 日最高涨幅统计。",
            missing_summary="缺交割单个股日线",
            action=ReadinessAction(
                action_id="sync_trades_only_bars",
                button_label="💼 一键补齐交割单个股日线与归因",
                job_title="💼 补齐交割单个股日线并刷新归因",
                trigger_source="readiness_trades",
                options=PipelineOptions(
                    sync_eod=False,
                    history_mode="trades_only",
                    history_years=3,
                    sync_concepts=False,
                    rebuild_waves=False,
                    sync_5m=False,
                    refresh_trades=True,
                ),
                eta_label="~10–20 秒",
            ),
        )
    elif m.trade_executions_count > 0 and gap.needs_manual_backfill:
        hints["trades"] = ReadinessHint(
            view_id="trades",
            status="partial",
            severity="info",
            title=f"日线底座断档 {gap.gap_trading_days} 天，近期交割单 K 线与卖后归因可能未更新",
            reason="点击一键补齐交割单个股日线并刷新回合归因（几秒钟），即可快速更新最新成交的 B/S 诊断与卖后走势。",
            missing_summary=f"日线断档 {gap.gap_trading_days} 天",
            action=ReadinessAction(
                action_id="sync_trades_only_bars",
                button_label="💼 一键刷新交割单个股日线与归因",
                job_title="💼 刷新交割单个股日线与回合归因",
                trigger_source="readiness_trades",
                options=PipelineOptions(
                    sync_eod=False,
                    history_mode="trades_only",
                    history_years=3,
                    sync_concepts=False,
                    rebuild_waves=False,
                    sync_5m=False,
                    refresh_trades=True,
                ),
                eta_label="~10–20 秒",
            ),
        )
    else:
        hints["trades"] = ReadinessHint(view_id="trades", status="ready", severity="ok")

    # 9. strategy (策略实验室 — ui/tab_strategy.py 硬性要求 rebuilt_emotion_days >= 5)
    if m.daily_bars_bulk_days == 0:
        hints["strategy"] = ReadinessHint(
            view_id="strategy",
            status="missing",
            severity="warning",
            title="历史日线底座为空，策略回测与盘后信号探测暂不可用",
            reason="策略实验室基于 DuckDB 全市场日线与大盘情绪底座执行 T+1 严格回测；可先一键拉取近 60 天体验回测，或后台挂机运行「档位 3 · 3 年完整量化回测包」。",
            missing_summary="缺历史日线底座",
            recommended_pack_id="full_quant_3y",
            action=_build_daily_gap_action(
                view_id="strategy",
                days=60,
                button_label="⚡ 先补近 60 天日线体验回测",
                repair_gaps=m.daily_bar_stock_count > 0,
            ),
        )
    elif m.rebuilt_emotion_days < 5:
        if m.daily_bars_bulk_days < 60:
            hints["strategy"] = ReadinessHint(
                view_id="strategy",
                status="missing",
                severity="warning",
                title=f"历史情绪底座不足 5 天（当前日线 {m.daily_bars_bulk_days} 天 / 情绪 {m.rebuilt_emotion_days} 天），策略实验室暂无法启动",
                reason="策略实验室要求 DuckDB 大盘历史情绪底座至少 5 个交易日；可一键补齐近 60 天全市场日线并自动重建情绪，或直接运行「档位 3 · 3 年完整量化回测包」。",
                missing_summary=f"历史情绪 {m.rebuilt_emotion_days}/5 天",
                recommended_pack_id="full_quant_3y",
                action=_build_daily_gap_action(
                    view_id="strategy",
                    days=60,
                    button_label="⚡ 补齐近 60 天日线并重建情绪",
                    repair_gaps=True,
                ),
            )
        else:
            hints["strategy"] = ReadinessHint(
                view_id="strategy",
                status="missing",
                severity="warning",
                title=f"历史情绪底座尚未重建（当前仅 {m.rebuilt_emotion_days} 天），策略实验室暂无法启动",
                reason="历史日线已有充足深度，但缺少大盘历史情绪重建数据（要求 ≥ 5 天）；可前往同步中心点击「📐 异步重算全量3年情绪」（秒级完成），或一键运行完整量化包。",
                missing_summary=f"待重建历史情绪（{m.rebuilt_emotion_days}/5 天）",
                recommended_pack_id="full_quant_3y",
                action=_build_pack_action(packs["full_quant_3y"], trigger_source="readiness_strategy"),
            )
    elif m.daily_bars_bulk_days < 30 and gap.today_covered:
        hints["strategy"] = ReadinessHint(
            view_id="strategy",
            status="partial",
            severity="info",
            title=f"历史日线深度较浅（当前 {m.daily_bars_bulk_days} 天），回测样本期偏短",
            reason="当前仅有近期日线快照；可先一键拉取近 60 天全市场日线体验回测，或后台挂机运行「档位 3 · 3 年完整量化回测包」获取完整 3 年跨周期样本。",
            missing_summary=f"样本期仅 {m.daily_bars_bulk_days} 天",
            recommended_pack_id="full_quant_3y",
            action=_build_daily_gap_action(
                view_id="strategy",
                days=60,
                button_label="⚡ 先补近 60 天日线体验回测",
                repair_gaps=True,
            ),
        )
    elif gap.needs_manual_backfill:
        hints["strategy"] = ReadinessHint(
            view_id="strategy",
            status="partial",
            severity="warning",
            title=f"日线底座断档 {gap.gap_trading_days} 个交易日，盘后信号探测可能滞后",
            reason=(
                f"当前全市场日线覆盖至 {_fmt_ymd(gap.bulk_max_date)}（目标 {_fmt_ymd(gap.target_date)}）；"
                f"建议一键补充近 {gap.suggested_backfill_days} 天缺口后再执行盘后 EOD 策略探测与推送。"
            ),
            missing_summary=f"日线断档 {gap.gap_trading_days} 天",
            action=_build_daily_gap_action(
                view_id="strategy",
                days=gap.suggested_backfill_days,
                button_label=f"⚡ 一键补充近 {gap.suggested_backfill_days} 天缺口",
            ),
        )
    elif m.daily_bars_bulk_days < 60 or m.rebuilt_emotion_days < 60:
        hints["strategy"] = ReadinessHint(
            view_id="strategy",
            status="partial",
            severity="info",
            title=f"历史日线深度较浅（当前 {m.daily_bars_bulk_days} 天 / 情绪 {m.rebuilt_emotion_days} 天），回测样本期偏短",
            reason="策略参数验证通常需要 1–3 年跨周期样本；可一键后台挂机拉取 3 年完整全市场日线与情绪底座（支持断点续传，不阻塞复盘）。",
            missing_summary=f"样本期 {m.daily_bars_bulk_days} 天",
            recommended_pack_id="full_quant_3y",
            action=_build_pack_action(packs["full_quant_3y"], trigger_source="readiness_strategy"),
        )
    else:
        hints["strategy"] = ReadinessHint(view_id="strategy", status="ready", severity="ok")

    # 10. sync_center (数据同步与任务)
    if is_cold_start:
        rec_pack = packs.get(recommended_pack_id, packs["quick_start"])
        hints["sync_center"] = ReadinessHint(
            view_id="sync_center",
            status="missing" if overall_stage == "empty" else "partial",
            severity="info",
            title="本地数据底座待初始化，请从新手 3 档冷启动向导起步",
            reason=f"推荐优先执行「{rec_pack.title}」（预计 {rec_pack.eta_label}），后台异步执行且断点安全，完成后即可流畅使用核心复盘视图。",
            missing_summary="待冷启动初始化",
            recommended_pack_id=rec_pack.pack_id,
            action=_build_pack_action(rec_pack, trigger_source="readiness_sync_center"),
        )
    elif overall_stage == "starter_ready" and gap.today_covered and m.daily_bars_bulk_days < 30:
        hints["sync_center"] = ReadinessHint(
            view_id="sync_center",
            status="partial",
            severity="info",
            title="已完成极速上手包，可按需一键升级「短线实战标准包」",
            reason=f"盘后池与当日日K已就绪（当前全市场日线 {m.daily_bars_bulk_days} 天）；升级至标准包（近 60 天日线 + 波段龙头）即可解锁全部短线主力视图。",
            missing_summary=f"可升级标准包（日线 {m.daily_bars_bulk_days} 天）",
            recommended_pack_id="short_term_standard",
            action=_build_pack_action(packs["short_term_standard"], trigger_source="readiness_sync_center"),
        )
    elif gap.needs_manual_backfill:
        hints["sync_center"] = ReadinessHint(
            view_id="sync_center",
            status="partial",
            severity="warning",
            title=f"全市场日线底座断档 {gap.gap_trading_days} 个交易日",
            reason=f"建议一键补充近 {gap.suggested_backfill_days} 天缺口（断点自动跳过已最新股票）。",
            missing_summary=f"日线断档 {gap.gap_trading_days} 天",
            action=_build_daily_gap_action(
                view_id="sync_center",
                days=gap.suggested_backfill_days,
                button_label=f"⚡ 一键补充近 {gap.suggested_backfill_days} 天缺口",
            ),
        )
    else:
        hints["sync_center"] = ReadinessHint(view_id="sync_center", status="ready", severity="ok")

    # 11. usage_settings (使用频次与设置 — pure local, always ready)
    hints["usage_settings"] = ReadinessHint(view_id="usage_settings", status="ready", severity="ok")

    return hints


def evaluate_data_readiness(
    *,
    db_path: Path | str = DEFAULT_DB_PATH,
    history_db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
    target_date: str | None = None,
    lookback_window: int = 35,
    max_auto_gap_days: int = 7,
    default_backfill_days: int = 30,
) -> DataReadinessReport:
    """Evaluate dual-database readiness in a single read-only pass per DB (zero writes, zero network).

    Computes the 5 core storage health dimensions, exact `DailyBarsGapStatus` parity with
    `detect_daily_bars_gap()`, overall cold-start stage, and per-view `ReadinessHint` objects for
    all 11 UI sub-views.
    """
    win = max(10, int(lookback_window))
    sql_path = Path(db_path)
    duck_path = Path(history_db_path)

    metrics = DataHealthMetrics()
    cutoff = (target_date or "99999999").replace("-", "")
    recent_market_dates = _probe_sqlite_metrics(sql_path, metrics, recent_limit=win, as_of=cutoff)
    cov = _probe_duckdb_metrics(duck_path, metrics, recent_limit=max(60, win + 15), as_of=cutoff)

    cal_union: set[str] = set()
    cal_union.update(str(d) for d in cov.get("recent_index_dates", []) if d)
    cal_union.update(str(d) for d in (cov.get("day_counts") or {}).keys() if d)
    cal_union.update(recent_market_dates)
    cal_dates = sorted(d for d in cal_union if len(d) == 8 and d.isdigit())

    gap_status = compute_daily_bars_gap_from_coverage(
        cov,
        cal_dates=cal_dates,
        target_date=target_date,
        lookback_window=win,
        max_auto_gap_days=max_auto_gap_days,
        default_backfill_days=default_backfill_days,
    )

    has_active_concepts = metrics.active_concepts > 0
    has_core_starter = (
        metrics.eod_days >= 5
        and metrics.daily_bars_bulk_days > 0
        and metrics.index_codes_count >= 4
        and metrics.index_days >= 30
        and has_active_concepts
    )
    has_short_term_base = (
        metrics.daily_bars_bulk_days >= 31
        and has_active_concepts
        and metrics.theme_waves_count > 0
        and metrics.index_codes_count >= 4
        and metrics.index_days >= 31
    )
    has_quant_base = (
        has_short_term_base
        and metrics.daily_bars_bulk_days >= 240
        and metrics.rebuilt_emotion_days >= 200
    )

    if metrics.eod_days == 0 and metrics.daily_bar_stock_count == 0:
        overall_stage = "empty"
        is_cold_start = True
        recommended_pack_id = "quick_start"
    elif has_quant_base and metrics.eod_days >= 5:
        overall_stage = "quant_ready"
        is_cold_start = False
        recommended_pack_id = ""
    elif has_short_term_base:
        overall_stage = "short_term_ready"
        is_cold_start = False
        recommended_pack_id = "full_quant_3y" if metrics.eod_days >= 5 else "quick_start"
    elif has_core_starter:
        overall_stage = "starter_ready"
        is_cold_start = False
        recommended_pack_id = "short_term_standard"
    else:
        overall_stage = "bootstrap"
        is_cold_start = True
        recommended_pack_id = (
            "quick_start"
            if (
                metrics.eod_days < 5
                or not has_active_concepts
                or metrics.index_codes_count < 4
                or metrics.index_days < 30
            )
            else "short_term_standard"
        )

    view_hints = _build_view_hints(
        metrics,
        gap_status,
        overall_stage=overall_stage,
        is_cold_start=is_cold_start,
        recommended_pack_id=recommended_pack_id,
    )
    ready_count = sum(1 for vid in ALL_VIEW_IDS if view_hints[vid].status == "ready")

    return DataReadinessReport(
        overall_stage=overall_stage,
        is_cold_start=is_cold_start,
        recommended_pack_id=recommended_pack_id,
        ready_view_count=ready_count,
        total_view_count=len(ALL_VIEW_IDS),
        metrics=metrics,
        gap_status=gap_status,
        view_hints=view_hints,
    )
