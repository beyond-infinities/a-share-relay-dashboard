"""Shared UI styling, formatting, concept-tag enrichment, usage tracking, and async sync banner."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from src.anomaly_monitor import AnomalyScanResult, scan_market_severe_anomalies
from src.data_readiness import DataReadinessReport, evaluate_data_readiness
from src.db import DEFAULT_DB_PATH, record_usage_event
from src.history_store import (
    DEFAULT_HISTORY_DB_PATH,
    get_dragon_stats,
    get_history_stats,
    load_f10_stats,
    load_stock_concept_tags_map,
)
from src.history_sync import DailyBarsGapStatus, detect_daily_bars_gap
from src.kline_engine import StockKlineBundle, load_stock_kline_bundle
from src.market_breadth import MarketBreadth, load_market_breadth
from src.sync_jobs import SyncJobManager

# A-share color convention: Red = Up/Strong, Green = Down/Weak
RED = "#ef4444"
ORANGE = "#f59e0b"
GREEN = "#22c55e"
CYAN = "#38bdf8"
SLATE = "#94a3b8"

PINNED_STOCK_COLS = {
    "代码": st.column_config.TextColumn("代码", pinned=True),
    "名称": st.column_config.TextColumn("名称", pinned=True),
}

WORKSPACE_NAV: dict[str, list[tuple[str, str]]] = {
    "📊 每日盘后复盘": [
        ("relay", "🔥 连板梯队"),
        ("anomaly", "🚨 严重异动"),
        ("emotion", "🌡️ 情绪周期"),
        ("journal", "📋 简报与笔记"),
    ],
    "🐉 题材与龙头": [
        ("dragon_radar", "🐉 主线龙头雷达"),
        ("theme_rotation", "🧭 今日题材轮动"),
        ("custom_themes", "📌 精选题材库"),
    ],
    "💼 实盘与策略": [
        ("trades", "💼 交割单归因"),
        ("strategy", "🧪 策略实验室"),
    ],
    "⚙️ 数据与系统": [
        ("sync_center", "🔄 数据同步与任务"),
        ("usage_settings", "📊 使用频次与设置"),
    ],
}

VIEW_LABELS: dict[str, str] = {
    view_id: view_label
    for views in WORKSPACE_NAV.values()
    for view_id, view_label in views
}

PAGE_TOC_MAP: dict[str, list[tuple[str, str]]] = {
    "relay": [
        ("relay-discussion", "💬 当日复盘讨论"),
        ("relay-funnel", "1️⃣ 梯队晋级漏斗"),
        ("relay-ladder", "2️⃣ 今日连板梯队墙"),
        ("relay-risk", "3️⃣ 高标断板与炸板跌停"),
    ],
    "anomaly": [
        ("anom-kpi", "📊 异动监控指标与筛选"),
        ("anom-table", "🚨 严重异动与 T+1~T+5 表"),
        ("anom-chart", "📉 单股 5 日压异动释放曲线"),
    ],
    "emotion": [
        ("emo-market", "📊 市场广度与涨幅分布"),
        ("emo-score", "📈 情绪评分 vs 上证指数"),
        ("emo-breadth", "📊 涨跌停广度与溢价"),
        ("emo-table", "📋 历史日度对比表"),
    ],
    "journal": [
        ("journal-report", "📄 本地 AI 复盘报告"),
        ("journal-brief", "📋 系统盘后简报（飞书复制）"),
        ("journal-note", "📝 本地复盘笔记与预案"),
    ],
    "dragon_radar": [
        ("dr-waves", "1️⃣ 主线概念波段榜"),
        ("dr-scorecard", "2️⃣ 多题材龙头评分卡"),
        ("dr-5m", "⏱️ 5 分钟分时与 VWAP"),
    ],
    "theme_rotation": [
        ("theme-charts", "📊 今日 Top15 与 10 日热力图"),
        ("theme-drill", "🔎 按标签查看涨停明细"),
    ],
    "custom_themes": [
        ("ct-editor", "📥 导入/编辑精选题材"),
        ("ct-list", "📚 已入库精选题材清单"),
    ],
    "trades": [
        ("tr-import", "📥 导入交割单与录入"),
        ("tr-kpi", "📊 核心绩效与盈亏归因"),
        ("tr-review", "🎯 逐笔回合与 B/S K 线"),
    ],
    "strategy": [
        ("st-config", "⚙️ 策略选型与回测参数"),
        ("st-bt-report", "📊 历史回测报告"),
        ("st-probe", "📡 盘后信号探测与推送"),
    ],
    "sync_center": [
        ("sync-health", "🩺 本地数据健康总览"),
        ("sync-wizard", "🧭 新手 3 档冷启动向导"),
        ("sync-pipeline", "1️⃣ 统一异步流水线"),
        ("sync-stage4", "2️⃣ 第四步独立异步专区"),
        ("sync-logs", "3️⃣ 后台任务实时日志"),
    ],
    "usage_settings": [
        ("sys-usage", "📊 本地使用频次统计"),
        ("sys-config", "🔧 本机配置与网络环境"),
    ],
}


def render_section_anchor(anchor_id: str) -> None:
    """Place a top-offset HTML anchor so sidebar TOC links scroll smoothly below Streamlit header."""
    st.markdown(f"<div id='{anchor_id}' class='toc-anchor'></div>", unsafe_allow_html=True)


def render_sidebar_toc(active_view_id: str) -> None:
    """Render clickable same-page section index links inside the left sidebar."""
    sections = PAGE_TOC_MAP.get(active_view_id, [])
    st.markdown("**📌 当前页目录索引**")
    links_html = ["<a class='toc-link' href='#page-top' target='_self'>⬆️ 回到页面顶部</a>"]
    for anchor_id, label in sections:
        links_html.append(f"<a class='toc-link' href='#{anchor_id}' target='_self'>{label}</a>")
    st.markdown("".join(links_html), unsafe_allow_html=True)


def fmt_date(td: str) -> str:
    if len(td) == 8:
        return f"{td[:4]}-{td[4:6]}-{td[6:]}"
    return td


def phase_color(phase: str) -> str:
    if "冰点" in phase:
        return CYAN
    if "弱修复" in phase:
        return SLATE
    if "分歧" in phase:
        return ORANGE
    if "主升" in phase or "高潮" in phase:
        return RED
    return SLATE


def apply_chart_layout(
    fig: go.Figure,
    *,
    title: str | None = None,
    height: int = 300,
    has_legend: bool = True,
    **extra_kwargs,
) -> go.Figure:
    """Apply consistent dark-theme Plotly layout with non-overlapping title and horizontal legend."""
    top_margin = 72 if (title and has_legend) else (52 if title else 42)
    layout_kwargs = dict(
        height=height,
        margin=dict(l=10, r=10, t=top_margin, b=10),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
    )
    if title:
        layout_kwargs["title"] = dict(text=title, x=0, y=0.97, yanchor="top")
    if has_legend:
        layout_kwargs["legend"] = dict(
            orientation="h",
            yanchor="bottom",
            y=1.02,
            xanchor="left",
            x=0,
        )
    layout_kwargs.update(extra_kwargs)
    fig.update_layout(**layout_kwargs)
    return fig


def _file_sig(path: Path) -> tuple[int, int]:
    try:
        st_res = path.stat()
        return int(st_res.st_mtime_ns), int(st_res.st_size)
    except OSError:
        return (0, 0)


def _wal_sig(path: Path) -> tuple[int, int]:
    """Ignore empty 0-byte WAL placeholders created by SQLite `?mode=ro` readers."""
    try:
        st_res = path.stat()
        if st_res.st_size == 0:
            return (0, 0)
        return int(st_res.st_mtime_ns), int(st_res.st_size)
    except OSError:
        return (0, 0)


def get_db_cache_fingerprint() -> tuple[tuple[int, int], ...]:
    """Return lightweight (<0.05ms) SQLite/DuckDB + WAL fingerprint for automatic cache invalidation."""
    m_path = Path(DEFAULT_DB_PATH)
    h_path = Path(DEFAULT_HISTORY_DB_PATH)
    ver = int(st.session_state.get("_data_cache_ver", 0))
    return (
        _file_sig(m_path),
        _wal_sig(Path(f"{m_path}-wal")),
        _file_sig(h_path),
        _wal_sig(Path(f"{h_path}.wal")),
        (ver, 0),
    )


def bump_data_cache_version() -> None:
    """Explicitly invalidate UI data caches after manual writes or sync refresh."""
    st.session_state["_data_cache_ver"] = int(st.session_state.get("_data_cache_ver", 0)) + 1


@st.cache_data(ttl=180, show_spinner=False)
def cached_history_stats(db_fp: tuple[tuple[int, int], ...]) -> dict[str, Any]:
    _ = db_fp
    return get_history_stats()


@st.cache_data(ttl=180, show_spinner=False)
def cached_f10_stats(db_fp: tuple[tuple[int, int], ...]) -> dict[str, int]:
    _ = db_fp
    return load_f10_stats()


@st.cache_data(ttl=180, show_spinner=False)
def cached_dragon_stats(db_fp: tuple[tuple[int, int], ...]) -> dict[str, int]:
    _ = db_fp
    return get_dragon_stats()


@st.cache_data(ttl=180, show_spinner=False)
def cached_daily_bars_gap(
    db_fp: tuple[tuple[int, int], ...],
    max_auto_gap_days: int = 7,
    default_backfill_days: int = 30,
) -> DailyBarsGapStatus:
    """Offline-first WAL-cached daily K-line gap status (zero network calls, zero DB writes)."""
    _ = db_fp
    return detect_daily_bars_gap(
        max_auto_gap_days=max_auto_gap_days,
        default_backfill_days=default_backfill_days,
        db_path=DEFAULT_HISTORY_DB_PATH,
        market_db_path=DEFAULT_DB_PATH,
        allow_network_calendar=False,
    )


@st.cache_data(ttl=180, max_entries=32, show_spinner=False)
def cached_market_breadth(trade_date: str, db_fp: tuple[tuple[int, int], ...]) -> MarketBreadth:
    """Cache the selected day's detail and comparison together until the DB changes."""
    return load_market_breadth(trade_date, db_path=DEFAULT_HISTORY_DB_PATH)


@st.cache_data(ttl=180, show_spinner=False)
def cached_data_readiness(
    db_fp: tuple[tuple[int, int], ...],
    max_auto_gap_days: int = 7,
    default_backfill_days: int = 30,
) -> DataReadinessReport:
    """Offline-first WAL-cached dual-DB readiness report (zero network calls, zero DB writes)."""
    _ = db_fp
    return evaluate_data_readiness(
        db_path=DEFAULT_DB_PATH,
        history_db_path=DEFAULT_HISTORY_DB_PATH,
        max_auto_gap_days=max_auto_gap_days,
        default_backfill_days=default_backfill_days,
    )


@st.cache_data(ttl=180, show_spinner=False)
def cached_stock_concept_tags_map(
    codes_key: tuple[str, ...],
    db_fp: tuple[tuple[int, int], ...],
) -> dict[str, list[str]]:
    _ = db_fp
    return load_stock_concept_tags_map(list(codes_key))


@st.cache_data(ttl=180, show_spinner=False)
def cached_scan_severe_anomalies(
    as_of_date: str | None,
    min_10d_dev: float,
    min_30d_dev: float,
    db_fp: tuple[tuple[int, int], ...],
) -> AnomalyScanResult:
    _ = db_fp
    return scan_market_severe_anomalies(
        as_of_date=as_of_date,
        min_10d_dev=min_10d_dev,
        min_30d_dev=min_30d_dev,
    )


@st.cache_data(ttl=120, show_spinner=False)
def cached_stock_kline_bundle(
    code: str,
    as_of_date: str | None,
    bypass_proxy: bool,
    db_fp: tuple[tuple[int, int], ...],
) -> StockKlineBundle:
    _ = db_fp
    return load_stock_kline_bundle(
        code,
        as_of_date=as_of_date,
        auto_fetch_live=True,
        bypass_proxy=bypass_proxy,
    )


def attach_concept_tags(
    df: pd.DataFrame,
    code_col: str = "code",
    max_tags: int | None = 5,
) -> pd.DataFrame:
    """Attach overlapping multi-label concept tags (_concept_list & concept_tags) without duplicating rows.

    Set `max_tags=None` to render every overlapping concept tag without truncation.
    """
    out = df.copy()
    if out.empty or code_col not in out.columns:
        out["_concept_list"] = [[] for _ in range(len(out))]
        out["concept_tags"] = ""
        return out

    codes = tuple(sorted({str(c).zfill(6) for c in out[code_col].dropna().tolist() if str(c).strip()}))
    tag_map = cached_stock_concept_tags_map(codes, get_db_cache_fingerprint())

    def _lookup(c: object) -> list[str]:
        s = str(c or "").strip()
        if not s:
            return []
        return tag_map.get(s.zfill(6), [])

    def _fmt(tags: list[str]) -> str:
        if not tags:
            return ""
        if max_tags is None or len(tags) <= max_tags:
            return "、".join(tags)
        return "、".join(tags[:max_tags]) + f" (+{len(tags) - max_tags})"

    out["_concept_list"] = out[code_col].apply(_lookup)
    out["concept_tags"] = out["_concept_list"].apply(_fmt)
    return out


def collect_tag_counts(df: pd.DataFrame) -> list[tuple[str, int]]:
    """Count unique rows per overlapping concept tag, sorted by frequency descending."""
    if df.empty or "_concept_list" not in df.columns:
        return []
    counts: dict[str, int] = {}
    for tags in df["_concept_list"]:
        if not isinstance(tags, list):
            continue
        for t in set(tags):
            counts[t] = counts.get(t, 0) + 1
    return sorted(counts.items(), key=lambda x: (-x[1], x[0]))


def track_action(page_name: str, action_name: str, detail: str = "") -> None:
    """Record a local UI action into SQLite without impacting responsiveness."""
    record_usage_event(page_name=page_name, action_name=action_name, detail=detail)


@st.cache_resource
def get_sync_job_manager() -> SyncJobManager:
    """Return process-wide singleton background SyncJobManager with SQLite + JSONL persistence."""
    return SyncJobManager(
        max_history=20,
        db_path=DEFAULT_DB_PATH,
        history_db_path=DEFAULT_HISTORY_DB_PATH,
        persist=True,
    )


def _request_sync_refresh(job_id: str) -> None:
    """Preserve this page's click even if another tab has already dismissed its banner."""
    st.session_state["_sync_refresh_job_id"] = job_id


@st.fragment(run_every=3)
def render_async_sync_banner() -> None:
    """Poll background sync job status every 3s without rerunning the main page; fire Toast on completion."""
    mgr = get_sync_job_manager()
    # Handle the clicked job before polling, so a newer job keeps its first alert.
    refresh_id = st.session_state.pop("_sync_refresh_job_id", None)
    if refresh_id is not None:
        mgr.acknowledge_notification(refresh_id)
        bump_data_cache_version()
        st.rerun(scope="app")
        return

    snap, first_alert = mgr.poll_notification()
    if snap is None:
        return

    if snap.status == "running":
        with st.container(border=True):
            st.progress(
                snap.progress,
                text=(
                    f"⏳ 后台异步同步中【{snap.title}】· {snap.stage} — {snap.detail} "
                    f"（已耗时 {snap.elapsed_sec:.0f}s，当前可自由浏览其他页面）"
                ),
            )
        return

    if first_alert:
        if snap.status == "completed":
            st.toast(f"✅ 后台同步「{snap.title}」已完成（耗时 {snap.elapsed_sec:.1f}s）！", icon="✅")
        else:
            st.toast(f"⚠️ 后台任务「{snap.title}」结束（存在异常，请到同步中心查看详情）", icon="⚠️")

    with st.container(border=True):
        c_msg, c_ref, c_cls = st.columns([3.2, 1.0, 0.7])
        if snap.status == "completed":
            c_msg.success(
                f"✅ 后台任务 **「{snap.title}」** 已于 `{snap.finished_at}` 完成（耗时 {snap.elapsed_sec:.1f}s），"
                "点击右侧按钮刷新加载最新数据。"
            )
        else:
            c_msg.warning(
                f"⚠️ 后台任务 **「{snap.title}」** 结束但存在异常（{snap.error or '详见同步中心日志'}）。"
            )
        c_ref.button(
            "🔄 刷新最新数据", type="primary", use_container_width=True, key=f"banner_ref_{snap.job_id}",
            on_click=_request_sync_refresh, args=(snap.job_id,),
        )
        c_cls.button(
            "✖️ 稍后", use_container_width=True, key=f"banner_cls_{snap.job_id}",
            on_click=mgr.acknowledge_notification, args=(snap.job_id,),
        )
