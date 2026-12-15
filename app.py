"""A-Share Short-Term Consecutive Board Relay (连板接力) Post-Close Dashboard.

v1.8.0: Two-level lazy-rendered workspace architecture (4 left-sidebar workspaces +
clean single-row sub-views), persistent daily market KPI header, asynchronous background
sync with non-disruptive toast/refresh banner, and local usage telemetry.
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace

import pandas as pd
import streamlit as st

from src.config import get_default_bypass_proxy
from src.data_readiness import ReadinessHint, get_starter_pack
from src.db import DEFAULT_DB_PATH, list_synced_dates, load_daily_summaries, load_day_data, record_usage_event
from src.history_store import load_stock_search_catalog
from src.history_sync import DailyBarsGapStatus
from src.pipeline import PipelineOptions
from ui.common import (
    PAGE_TOC_MAP,
    VIEW_LABELS,
    WORKSPACE_NAV,
    cached_daily_bars_gap,
    cached_data_readiness,
    cached_f10_stats,
    cached_history_stats,
    fmt_date,
    get_db_cache_fingerprint,
    get_sync_job_manager,
    render_async_sync_banner,
    render_section_anchor,
    render_sidebar_toc,
)
from ui.components.readiness_banner import (
    bind_render_readiness_report,
    render_readiness_banner,
    resolve_view_readiness_report,
)
from ui.components.sync_actions import render_daily_bars_gap_banner, submit_async_feedback
from ui.stock_viewer import render_active_kline_dialog, request_stock_kline_dialog
from ui.tab_dragon import render_custom_themes_tab, render_dragon_radar_tab
from ui.tab_market import (
    render_anomaly_tab,
    render_emotion_tab,
    render_journal_tab,
    render_kpi_header,
    render_relay_tab,
    render_theme_tab,
)
from ui.tab_strategy import render_strategy_tab
from ui.tab_sync import render_sync_center_tab, render_usage_and_settings_tab
from ui.tab_trades import render_trades_tab

st.set_page_config(
    page_title="A股短线连板接力复盘台",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown(
    """
    <style>
    html, section.stMain, [data-testid="stAppViewContainer"] {
        scroll-behavior: smooth;
    }
    .block-container {
        padding-top: 3.1rem !important;
        padding-bottom: 2.5rem !important;
    }
    h1, h2, h3 {
        line-height: 1.38 !important;
        padding-top: 0.12rem;
    }
    .phase-badge {
        display: inline-block; padding: 0.2rem 0.65rem; border-radius: 999px;
        font-weight: 700; font-size: 0.85rem; margin-left: 0.5rem;
    }
    .tier-header {
        background: linear-gradient(90deg, rgba(239,68,68,0.16) 0%, rgba(19,25,38,0.2) 100%);
        border-left: 4px solid #ef4444;
        padding: 0.45rem 0.85rem;
        border-radius: 4px;
        margin: 0.9rem 0 0.4rem 0;
        font-weight: 600;
    }
    /* Sidebar vertical workspace selector */
    [data-testid="stSidebar"] div[role="radiogroup"] {
        display: flex !important;
        flex-direction: column !important;
        gap: 0.28rem !important;
    }
    [data-testid="stSidebar"] div[role="radiogroup"] > label {
        width: 100% !important;
        padding: 0.42rem 0.68rem !important;
        border-radius: 8px !important;
        border: 1px solid rgba(148, 163, 184, 0.18) !important;
        margin: 0 !important;
        transition: background 0.15s ease, border-color 0.15s ease;
    }
    [data-testid="stSidebar"] div[role="radiogroup"] > label:hover {
        background: rgba(56, 189, 248, 0.10) !important;
        border-color: rgba(56, 189, 248, 0.45) !important;
    }
    /* Main-canvas compact single-row sub-view pills */
    section.stMain div[role="radiogroup"] {
        display: flex !important;
        flex-wrap: wrap !important;
        gap: 0.35rem 0.4rem !important;
    }
    section.stMain div[role="radiogroup"] > label {
        padding: 0.28rem 0.78rem;
        border-radius: 8px;
        border: 1px solid rgba(148, 163, 184, 0.24);
        margin-right: 0 !important;
        margin-bottom: 0 !important;
        white-space: nowrap;
        transition: background 0.15s ease, border-color 0.15s ease;
    }
    section.stMain div[role="radiogroup"] > label:hover {
        border-color: rgba(239, 68, 68, 0.55);
    }
    .toc-anchor {
        display: block;
        height: 1px;
        margin-top: -1px;
        scroll-margin-top: 4.5rem;
    }
    .toc-link {
        display: block;
        padding: 0.26rem 0.55rem;
        margin: 0.14rem 0;
        border-radius: 6px;
        text-decoration: none !important;
        color: #cbd5e1 !important;
        font-size: 0.86rem;
        border-left: 2px solid transparent;
        transition: background 0.15s ease, border-color 0.15s ease, color 0.15s ease;
    }
    .toc-link:hover {
        background: rgba(56, 189, 248, 0.14);
        border-left-color: #38bdf8;
        color: #f8fafc !important;
    }
    </style>
    """,
    unsafe_allow_html=True,
)


@st.cache_data(ttl=300)
def _get_cached_stock_catalog() -> tuple[list[str], dict[str, str]]:
    """Cache全市场 stock search catalog for responsive sidebar fuzzy code/name lookup."""
    cat = load_stock_search_catalog()
    if cat.empty:
        return [], {}
    codes = cat["code"].astype(str).str.zfill(6).tolist()
    labels = {
        str(r["code"]).zfill(6): (
            f"{str(r['code']).zfill(6)} {r['name']}"
            + (f" · {r['industry']}" if str(r.get("industry") or "").strip() else "")
        )
        for _, r in cat.iterrows()
    }
    return codes, labels


def render_sidebar(synced_dates: list[str]) -> tuple[str | None, bool, str]:
    """Render streamlined sidebar workspace nav, date picker, 1-click async sync, and compact status."""
    mgr = get_sync_job_manager()
    is_busy = mgr.is_running()

    if "cfg_bypass_proxy" not in st.session_state:
        st.session_state["cfg_bypass_proxy"] = get_default_bypass_proxy()
    bypass_proxy = bool(st.session_state["cfg_bypass_proxy"])

    workspaces = list(WORKSPACE_NAV.keys())
    if "nav_workspace" not in st.session_state:
        st.session_state["nav_workspace"] = workspaces[0] if synced_dates else "⚙️ 数据与系统"

    with st.sidebar:
        st.title("📈 A股短线复盘台")
        st.caption("个人本地连板接力 · 题材龙头 · 交割单与回测")

        st.markdown("**📂 功能工作区**")
        active_workspace = st.radio(
            "功能工作区",
            options=workspaces,
            key="nav_workspace",
            label_visibility="collapsed",
        )

        st.divider()

        selected_date: str | None = None
        if synced_dates:
            selected_date = st.selectbox(
                "📅 选择复盘日期",
                options=synced_dates,
                format_func=fmt_date,
                index=0,
            )

        if st.button(
            "🚀 一键盘后快同步 (后台异步)" if not is_busy else "⏳ 后台同步运行中...",
            use_container_width=True,
            type="primary",
            disabled=is_busy,
            help=(
                "15:35后异步执行：今日涨跌停池+指数、当日全市场增量日K（断档≤7天自动分层快补，>7天仅补当日并黄条提醒）、"
                "近15天增量F10多标签、交割单归因（耗时第四步已拆出，不阻塞浏览）"
            ),
        ):
            opts = PipelineOptions(
                sync_eod=True,
                eod_days=1,
                eod_force=True,
                history_mode="smart_gap",
                history_lookback_days=30,
                history_max_auto_gap_days=7,
                sync_concepts=True,
                concept_lookback_days=15,
                rebuild_waves=False,
                sync_5m=False,
                refresh_trades=True,
            )
            ok, info = mgr.submit_pipeline(
                "⚡ 每日盘后快同步",
                opts,
                bypass_proxy=bypass_proxy,
                job_type="pipeline",
                trigger_source="sidebar_quick_sync",
            )
            submit_async_feedback(
                ok,
                info,
                page_name="侧边栏",
                action_tag="quick_sync_async",
                detail="1d_eod+smart_gap+15d_f10",
                toast_message="🚀 已提交后台快同步（含当日全市场增量日K），可继续浏览；完成后右上角将提示刷新！",
            )

        cat_codes, cat_labels = _get_cached_stock_catalog()
        if cat_codes:
            st.markdown("**🔍 全局个股 K 线快查**")
            sel_search_code = st.selectbox(
                "全局个股 K 线快查",
                options=cat_codes,
                index=None,
                format_func=lambda c: cat_labels.get(c, c),
                placeholder="输入代码/简称看前复权K线...",
                label_visibility="collapsed",
                key="sidebar_kline_search",
            )
            prev_search_code = st.session_state.get("_sidebar_kline_last_code")
            if sel_search_code and sel_search_code != prev_search_code:
                st.session_state["_sidebar_kline_last_code"] = sel_search_code
                request_stock_kline_dialog(sel_search_code, source="侧边栏快查")
            elif sel_search_code is None:
                st.session_state["_sidebar_kline_last_code"] = None
            if sel_search_code and st.button(
                f"📈 打开 {sel_search_code} 前复权 K 线",
                use_container_width=True,
                key="btn_sidebar_reopen_kline",
            ):
                request_stock_kline_dialog(sel_search_code, source="侧边栏快查")

        with st.expander("🔧 网络与本地库状态", expanded=False):
            st.checkbox(
                "直连模式 (绕过系统代理)",
                key="cfg_bypass_proxy",
                help="默认绕过本地代理直连东财/新浪国内接口；如你的网络必须走代理请取消勾选（可在 config.local.toml 修改默认值）。",
            )
            bypass_proxy = bool(st.session_state["cfg_bypass_proxy"])
            if synced_dates:
                st.caption(f"盘后复盘库：**{len(synced_dates)}** 天（最新 {fmt_date(synced_dates[0])}）")
            db_fp = get_db_cache_fingerprint()
            hist_stats = cached_history_stats(db_fp)
            f10_stats = cached_f10_stats(db_fp)
            gap_status = cached_daily_bars_gap(db_fp)
            if hist_stats["bar_count"] > 0:
                cov_date = gap_status.bulk_max_date or hist_stats["max_date"]
                gap_txt = (
                    f"（全市场至 {fmt_date(cov_date)} · 缺 {gap_status.gap_trading_days} 天）"
                    if gap_status.gap_trading_days > 0
                    else f"（全市场已最新至 {fmt_date(cov_date)}）"
                )
                st.caption(f"历史日线底座：**{hist_stats['rebuilt_days']}** 天{gap_txt}")
            st.caption(
                f"多标签概念库：**{f10_stats['f10_stocks']}** 股 / **{f10_stats['custom_themes']}** 个精选题材"
            )
            st.caption(f"SQLite: `{DEFAULT_DB_PATH.name}`")

    return selected_date, bypass_proxy, active_workspace


def _record_page_switch(active_view_label: str) -> None:
    """Record a single page_view event only when the user genuinely switches sub-views."""
    if st.session_state.get("_last_tracked_page") != active_view_label:
        record_usage_event(active_view_label, "page_view")
        st.session_state["_last_tracked_page"] = active_view_label


_EOD_VIEWS = frozenset({"relay", "journal"})
_READINESS_WIRED_VIEWS: frozenset[str] = _EOD_VIEWS | frozenset(
    {"anomaly", "emotion", "theme_rotation", "dragon_radar", "strategy"}
)


def _empty_day_data() -> dict:
    return {
        "summary": None,
        "zt_pool": pd.DataFrame(),
        "prev_zt_pool": pd.DataFrame(),
        "zb_pool": pd.DataFrame(),
        "dt_pool": pd.DataFrame(),
        "tier_promotions": pd.DataFrame(),
    }


def _hint_covers_top_daily_gap(
    hint: ReadinessHint | None,
    gap_status: DailyBarsGapStatus,
) -> bool:
    """Return True only when the in-page hint explicitly addresses the same daily-bars gap
    with an equivalent adjustable full-market backfill range."""
    if not gap_status.needs_manual_backfill:
        return False
    if hint is None or hint.status == "ready" or hint.action is None:
        return False

    act = hint.action
    opts = act.options
    if opts.history_mode != "recent_n_days":
        return False
    if act.adjustable_days_default is None:
        return False

    required_days = max(
        int(gap_status.gap_trading_days),
        int(gap_status.suggested_backfill_days),
    )
    if (
        int(opts.history_lookback_days) < required_days
        or int(act.adjustable_days_default) < required_days
    ):
        return False

    if hint.view_id == "strategy":
        # Extending a short sample ignores checkpoints, unlike the top gap repair.
        return (
            act.action_id.startswith("backfill_daily_")
            and opts.history_lookback_days == act.adjustable_days_default == gap_status.suggested_backfill_days
            and not opts.history_repair_gaps
            and not (opts.sync_eod or opts.sync_concepts or opts.rebuild_waves or opts.sync_5m or opts.refresh_trades)
        )

    if bool(gap_status.bulk_max_date):
        return act.action_id.startswith("backfill_daily_")
    return act.action_id.startswith("backfill_daily_") or act.action_id == "dragon_bootstrap_60d"


def _render_need_eod_notice(view_id: str, selected_date: str | None) -> None:
    """Keep the TOC usable without running a date-bound view on an absent snapshot."""
    for anchor_id, _ in PAGE_TOC_MAP[view_id]:
        render_section_anchor(anchor_id)
    report = resolve_view_readiness_report()
    hint = report.get_hint(view_id)
    if not hint or hint.status != "missing" or not hint.action:
        issue = f"{fmt_date(selected_date)} 缺少对应的盘后汇总" if selected_date else "当前没有可用的复盘日期"
        st.warning(f"{issue}，暂无法使用{VIEW_LABELS[view_id]}。请切换复盘日期，或在数据同步与任务中补齐该日数据。")
        return

    if view_id == "relay":
        days = 15
        title = "盘后涨跌停池尚未初始化"
        reason = "晋级漏斗、连板梯队墙和断板反馈需要盘后涨跌停池及晋级统计。"
    else:
        days = 1
        title = "暂无盘后交易日快照"
        reason = "缺少快照，无法生成盘后简报，也无法按日期编辑和保存笔记。"
    period = f"近 {days} 个交易日"
    action = replace(
        hint.action,
        action_id=f"{view_id}_eod_{days}d",
        button_label=f"补齐{period}盘后数据",
        job_title=f"{VIEW_LABELS[view_id]} · 补齐{period}盘后数据",
        options=replace(
            hint.action.options,
            sync_eod=True, eod_days=days, eod_force=False, history_mode="none",
            sync_concepts=False, rebuild_waves=False, sync_5m=False, refresh_trades=False,
        ),
        eta_label="",
        adjustable_days_default=None,
    )
    hint = replace(
        hint, title=title, missing_summary="", action=action,
        reason=reason + "本页补齐盘后池和大盘指数，并尝试更新 4 条监管基准指数和异动候选股前复权缓存。"
        "不会刷新交割单归因。完成后请刷新页面。",
    )
    render_readiness_banner(view_id, report=replace(report, view_hints={**report.view_hints, view_id: hint}))
    pack = get_starter_pack("quick_start")
    st.caption(
        f"完整极速上手包（预计 {pack.eta_label}）请前往「数据与系统 → 数据同步与任务 → 新手 3 档冷启动向导 → 档位 1」。"
        "包含近 15 个交易日盘后数据，还会执行全市场日线智能快补、近 15 天 F10 概念同步，并刷新个人交割单归因。"
    )


def main() -> None:
    synced_dates = list_synced_dates()
    selected_date, bypass_proxy, active_workspace = render_sidebar(synced_dates)

    # Top page anchor for sidebar "回到页面顶部" quick jump
    render_section_anchor("page-top")

    # Non-blocking background sync progress & completion notification banner (polls every 3s via fragment)
    render_async_sync_banner()

    # Reserve top visual slots above KPI header / sub-view radio, filled once active_view_id is resolved
    top_gap_slot = st.container()

    day_data: dict | None = None
    summary: dict | None = None
    history_df = None
    welcome_slot = None
    if selected_date:
        day_data = load_day_data(selected_date)
        summary = day_data.get("summary") if day_data else None
        if summary and summary.get("trade_date") != selected_date:
            summary = None
        if summary:
            history_df = load_daily_summaries(limit=60)
            prev_summary = None
            if not history_df.empty:
                earlier = history_df[history_df["trade_date"] < selected_date]
                if not earlier.empty:
                    prev_summary = earlier.iloc[-1].to_dict()
            # Persistent daily market KPI anchor across all views
            render_kpi_header(selected_date, summary, prev_summary, day_data["zt_pool"])
    else:
        st.title("📈 A股短线连板接力复盘台")
        welcome_slot = st.container()

    # Level-2 single-row sub-view switcher (remembers last active sub-view per workspace)
    workspaces = list(WORKSPACE_NAV.keys())
    ws_idx = workspaces.index(active_workspace)
    sub_views = WORKSPACE_NAV[active_workspace]
    view_ids = [vid for vid, _ in sub_views]

    active_view_id = st.radio(
        f"{active_workspace} 视图切换",
        options=view_ids,
        format_func=lambda vid: VIEW_LABELS[vid],
        horizontal=True,
        label_visibility="collapsed",
        key=f"nav_subview_{ws_idx}",
    )

    active_view_label = VIEW_LABELS[active_view_id]
    _record_page_switch(active_view_label)
    if selected_date and not summary and active_view_id not in _EOD_VIEWS:
        st.warning("未找到该日期的汇总记录。")

    # Read full readiness report ONLY for wired views (once, after page-switch telemetry settles),
    # while unwired views keep the lightweight daily-bars gap probe.
    if active_view_id in _READINESS_WIRED_VIEWS:
        readiness_report = cached_data_readiness(get_db_cache_fingerprint())
        active_hint = readiness_report.get_hint(active_view_id)
        top_gap_status = readiness_report.gap_status
        if not _hint_covers_top_daily_gap(active_hint, top_gap_status):
            if (
                (active_view_id == "strategy" or active_view_id in _EOD_VIEWS)
                and not top_gap_status.bulk_max_date
                and top_gap_status.daily_bar_stock_count
            ):
                # The report groups sparse bars and empty stores under empty_init.
                top_gap_status = replace(top_gap_status, strategy_tier="sparse_backfill")
            with top_gap_slot:
                render_daily_bars_gap_banner(
                    top_gap_status,
                    bypass_proxy=bypass_proxy,
                    has_market_data=bool(synced_dates),
                    key_prefix="top_gap",
                )
    else:
        readiness_report = None
        top_gap_status = cached_daily_bars_gap(get_db_cache_fingerprint())
        with top_gap_slot:
            render_daily_bars_gap_banner(
                top_gap_status,
                bypass_proxy=bypass_proxy,
                has_market_data=bool(synced_dates),
                key_prefix="top_gap",
            )
        if welcome_slot is not None:
            with welcome_slot:
                st.info(
                    "👋 欢迎使用！你可以点击左侧边栏 **「🚀 一键盘后快同步」**，或在 **「⚙️ 数据与系统 → 🔄 数据同步与任务」** 一站式异步初始化数据。"
                )

    with st.sidebar:
        if not synced_dates and active_view_id not in _EOD_VIEWS:
            st.info("本地盘后库待初始化，可点击上方快同步或在「⚙️ 数据与系统」初始化。")
        st.divider()
        render_sidebar_toc(active_view_id)

    st.divider()

    # Lazy-rendered dispatch: ONLY the active sub-view runs its DB queries and Plotly charts;
    # wired views reuse the single render-bound readiness snapshot without re-querying.
    report_ctx = (
        bind_render_readiness_report(readiness_report)
        if readiness_report is not None
        else nullcontext()
    )
    with report_ctx:
        if active_view_id in _EOD_VIEWS and not (selected_date and day_data and summary):
            _render_need_eod_notice(active_view_id, selected_date)
        elif active_view_id == "relay":
            render_relay_tab(day_data, trade_date=selected_date)
        elif active_view_id == "anomaly":
            render_anomaly_tab(
                day_data if (selected_date and day_data and summary) else _empty_day_data(),
                trade_date=selected_date or "",
                bypass_proxy=bypass_proxy,
            )
        elif active_view_id == "emotion":
            if history_df is None and synced_dates:
                history_df = load_daily_summaries(limit=60)
            render_emotion_tab(
                history_df if history_df is not None else pd.DataFrame(),
                trade_date=selected_date,
            )
        elif active_view_id == "journal":
            render_journal_tab(selected_date, day_data)
        elif active_view_id == "dragon_radar":
            render_dragon_radar_tab()
        elif active_view_id == "theme_rotation":
            render_theme_tab(
                selected_date or "",
                day_data if (selected_date and day_data and summary) else _empty_day_data(),
            )
        elif active_view_id == "custom_themes":
            render_custom_themes_tab()
        elif active_view_id == "trades":
            render_trades_tab()
        elif active_view_id == "strategy":
            render_strategy_tab()
        elif active_view_id == "sync_center":
            render_sync_center_tab(selected_date, bypass_proxy)
        elif active_view_id == "usage_settings":
            render_usage_and_settings_tab(bypass_proxy)

    # Single global 1280px wide K-line modal mount (triggered by sidebar search or any stock table click)
    render_active_kline_dialog(as_of_date=selected_date, bypass_proxy=bypass_proxy)


if __name__ == "__main__":
    main()
