"""A-Share Short-Term Consecutive Board Relay (连板接力) Post-Close Dashboard.

v1.6.0: Lazy-rendered modular UI navigation, asynchronous background sync with non-disruptive
completion toast/refresh banner, multi-theme dragon selection, and local usage telemetry.
"""

from __future__ import annotations

import streamlit as st

from src.config import get_default_bypass_proxy
from src.db import DEFAULT_DB_PATH, list_synced_dates, load_daily_summaries, load_day_data, record_usage_event
from src.history_store import get_history_stats, load_f10_stats
from src.pipeline import PipelineOptions
from ui.common import (
    fmt_date,
    get_sync_job_manager,
    render_async_sync_banner,
    render_section_anchor,
    render_sidebar_toc,
    track_action,
)
from ui.tab_dragon import render_dragon_radar_tab
from ui.tab_market import (
    render_emotion_tab,
    render_journal_tab,
    render_kpi_header,
    render_relay_tab,
    render_theme_tab,
)
from ui.tab_strategy import render_strategy_tab
from ui.tab_sync import render_sync_center_tab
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
    div[role="radiogroup"] {
        display: flex !important;
        flex-wrap: wrap !important;
        gap: 0.3rem 0.28rem !important;
    }
    div[role="radiogroup"] > label {
        padding: 0.24rem 0.62rem;
        border-radius: 8px;
        border: 1px solid rgba(148, 163, 184, 0.22);
        margin-right: 0 !important;
        margin-bottom: 0 !important;
        white-space: nowrap;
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

ALL_PAGES = [
    "🔥 连板梯队与接力台",
    "🌡️ 情绪周期与冰点监控",
    "🧭 题材梯队与轮动",
    "📝 每日复盘笔记",
    "💼 交割单与交易归因",
    "🧪 策略回测与信号探测",
    "🐉 主线题材与龙头雷达",
    "⚙️ 数据同步中心",
]

EMPTY_DB_PAGES = [
    "⚙️ 数据同步中心",
    "💼 交割单与交易归因",
    "🧪 策略回测与信号探测",
    "🐉 主线题材与龙头雷达",
]


def render_sidebar(synced_dates: list[str]) -> tuple[str | None, bool]:
    """Render streamlined sidebar date selector and async 1-click daily fast sync."""
    mgr = get_sync_job_manager()
    is_busy = mgr.is_running()

    with st.sidebar:
        st.title("📊 盘后复盘控制台")
        st.caption("个人本地A股短线情绪与连板接力分析")

        bypass_proxy = st.checkbox(
            "直连模式 (绕过系统代理)",
            value=get_default_bypass_proxy(),
            help="默认绕过本地代理直连东财/新浪国内接口；如你的网络必须走代理请取消勾选（可在 config.local.toml 修改默认值）。",
        )

        st.subheader("每日快同步 (15:35后 · 异步)")
        if st.button(
            "🚀 一键盘后快同步 (后台异步)" if not is_busy else "⏳ 后台同步运行中...",
            use_container_width=True,
            type="primary",
            disabled=is_busy,
            help="异步执行今日盘后池+指数、近15天增量F10多标签、交割单归因（已拆出耗时第四步，秒级完成，不阻塞浏览）",
        ):
            opts = PipelineOptions(
                sync_eod=True,
                eod_days=1,
                eod_force=True,
                history_mode="none",
                sync_concepts=True,
                concept_lookback_days=15,
                rebuild_waves=False,
                sync_5m=False,
                refresh_trades=True,
            )
            ok, info = mgr.submit_pipeline("⚡ 每日盘后快同步", opts, bypass_proxy=bypass_proxy)
            if ok:
                track_action("侧边栏", "quick_sync_async", "1d_eod+15d_f10")
                st.toast("🚀 已提交后台快同步，可继续浏览；完成后右上角将提示刷新！", icon="🚀")
                st.rerun()
            else:
                st.warning(str(info))

        st.caption("💡 波段增量重算、剪枝 5m、3年全市场回溯请前往 **「⚙️ 数据同步中心」**。")

        st.divider()
        selected_date: str | None = None
        if synced_dates:
            selected_date = st.selectbox(
                "选择复盘日期",
                options=synced_dates,
                format_func=fmt_date,
                index=0,
            )
            st.caption(f"盘后复盘库：**{len(synced_dates)}** 天（最新 {fmt_date(synced_dates[0])}）")
        else:
            st.info("本地盘后库暂无数据，请点击上方快同步或在「⚙️ 数据同步中心」初始化。")

        hist_stats = get_history_stats()
        f10_stats = load_f10_stats()
        if hist_stats["bar_count"] > 0:
            st.caption(
                f"历史日线底座：**{hist_stats['rebuilt_days']}** 天（至 {fmt_date(hist_stats['max_date'])}）"
            )
        st.caption(
            f"多标签概念库：**{f10_stats['f10_stocks']}** 股 / **{f10_stats['custom_themes']}** 个精选题材"
        )
        st.caption(f"SQLite: `{DEFAULT_DB_PATH.name}`")
    return selected_date, bypass_proxy


def _record_page_switch(active_page: str) -> None:
    """Record a single page_view event only when the user genuinely switches pages."""
    if st.session_state.get("_last_tracked_page") != active_page:
        record_usage_event(active_page, "page_view")
        st.session_state["_last_tracked_page"] = active_page


def main() -> None:
    synced_dates = list_synced_dates()
    selected_date, bypass_proxy = render_sidebar(synced_dates)

    # Top page anchor for sidebar "回到顶部" quick jump
    render_section_anchor("page-top")

    # Non-blocking background sync progress & completion notification banner (polls every 3s via fragment)
    render_async_sync_banner()

    if not selected_date:
        st.title("📈 A股短线连板接力复盘台")
        st.info(
            "👋 欢迎使用！你可以点击左侧边栏 **「🚀 一键盘后快同步」**，或在下方 **「⚙️ 数据同步中心」** 一站式异步初始化数据。"
        )
        active_page = st.radio(
            "导航",
            options=EMPTY_DB_PAGES,
            horizontal=True,
            label_visibility="collapsed",
            key="nav_page_empty",
        )
        _record_page_switch(active_page)
        with st.sidebar:
            st.divider()
            render_sidebar_toc(active_page)
        if active_page == "⚙️ 数据同步中心":
            render_sync_center_tab(None, bypass_proxy)
        elif active_page == "💼 交割单与交易归因":
            render_trades_tab()
        elif active_page == "🧪 策略回测与信号探测":
            render_strategy_tab()
        elif active_page == "🐉 主线题材与龙头雷达":
            render_dragon_radar_tab()
        return

    day_data = load_day_data(selected_date)
    summary = day_data["summary"]
    if not summary:
        st.warning("未找到该日期的汇总记录。")
        return

    history_df = load_daily_summaries(limit=60)
    prev_summary = None
    if not history_df.empty:
        earlier = history_df[history_df["trade_date"] < selected_date]
        if not earlier.empty:
            prev_summary = earlier.iloc[-1].to_dict()

    render_kpi_header(selected_date, summary, prev_summary, day_data["zt_pool"])

    # Lazy-rendered top navigation: ONLY the active page runs its DB queries and Plotly charts
    active_page = st.radio(
        "页面导航",
        options=ALL_PAGES,
        horizontal=True,
        label_visibility="collapsed",
        key="nav_page_main",
    )
    _record_page_switch(active_page)
    with st.sidebar:
        st.divider()
        render_sidebar_toc(active_page)
    st.divider()

    if active_page == "🔥 连板梯队与接力台":
        render_relay_tab(day_data, trade_date=selected_date, bypass_proxy=bypass_proxy)
    elif active_page == "🌡️ 情绪周期与冰点监控":
        render_emotion_tab(history_df)
    elif active_page == "🧭 题材梯队与轮动":
        render_theme_tab(selected_date, day_data)
    elif active_page == "📝 每日复盘笔记":
        render_journal_tab(selected_date, day_data)
    elif active_page == "💼 交割单与交易归因":
        render_trades_tab()
    elif active_page == "🧪 策略回测与信号探测":
        render_strategy_tab()
    elif active_page == "🐉 主线题材与龙头雷达":
        render_dragon_radar_tab()
    elif active_page == "⚙️ 数据同步中心":
        render_sync_center_tab(selected_date, bypass_proxy)


if __name__ == "__main__":
    main()
