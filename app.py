"""A-Share Short-Term Consecutive Board Relay (连板接力) Post-Close Dashboard."""

from __future__ import annotations

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

from src.analytics import (
    build_broken_high_boards,
    enrich_zt_pool,
    generate_daily_brief,
)
from src.db import (
    DEFAULT_DB_PATH,
    clear_all_trades,
    delete_trade_execution,
    list_synced_dates,
    load_daily_summaries,
    load_day_data,
    load_recent_zt_industries,
    load_round_trips,
    load_strategy_runs,
    load_strategy_signals,
    load_trade_executions,
    insert_trade_executions,
    save_strategy_run,
    save_strategy_signals,
    update_daily_note,
    update_round_trip_tags,
)
from src.concept_sync import rebuild_concept_daily
from src.history_store import (
    delete_custom_theme,
    get_dragon_stats,
    get_history_stats,
    load_bars_5m,
    load_custom_themes,
    load_dragon_candidates_for_wave,
    load_f10_stats,
    load_recent_concept_heat,
    load_stock_concept_tags_map,
    load_stock_kline,
    load_theme_waves,
    save_custom_theme,
)
from src.history_sync import rebuild_historical_emotion
from src.notifier import format_probe_markdown, send_webhook_notification
from src.pipeline import PipelineOptions, PipelineReport, run_unified_sync_pipeline
from src.strategies import STRATEGY_REGISTRY
from src.strategy_engine import BacktestConfig, run_backtest, run_eod_probe
from src.sync import sync_trade_dates
from src.theme_engine import build_theme_waves_and_dragons
from src.trade_analytics import (
    compute_attribution_breakdown,
    refresh_trade_round_trips,
    summarize_round_trips,
)
from src.trade_importer import (
    CSVExcelTradeAdapter,
    build_execution_record,
    generate_sample_csv_bytes,
)

st.set_page_config(
    page_title="A股短线连板接力复盘台",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="expanded",
)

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

st.markdown(
    """
    <style>
    .block-container { padding-top: 1.4rem; padding-bottom: 2rem; }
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
    </style>
    """,
    unsafe_allow_html=True,
)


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


def _attach_concept_tags(
    df: pd.DataFrame,
    code_col: str = "code",
    max_tags: int = 5,
) -> pd.DataFrame:
    """Attach overlapping multi-label concept tags (_concept_list & concept_tags) without duplicating rows."""
    out = df.copy()
    if out.empty or code_col not in out.columns:
        out["_concept_list"] = [[] for _ in range(len(out))]
        out["concept_tags"] = ""
        return out

    codes = sorted({str(c).zfill(6) for c in out[code_col].dropna().tolist() if str(c).strip()})
    tag_map = load_stock_concept_tags_map(codes)

    def _lookup(c: object) -> list[str]:
        s = str(c or "").strip()
        if not s:
            return []
        return tag_map.get(s.zfill(6), [])

    def _fmt(tags: list[str]) -> str:
        if not tags:
            return ""
        if len(tags) <= max_tags:
            return "、".join(tags)
        return "、".join(tags[:max_tags]) + f" (+{len(tags) - max_tags})"

    out["_concept_list"] = out[code_col].apply(_lookup)
    out["concept_tags"] = out["_concept_list"].apply(_fmt)
    return out


def _collect_tag_counts(df: pd.DataFrame) -> list[tuple[str, int]]:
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


def render_sidebar(synced_dates: list[str]) -> tuple[str | None, bool]:
    """Render streamlined sidebar date selector and 1-click daily quick sync."""
    with st.sidebar:
        st.title("📊 盘后复盘控制台")
        st.caption("个人本地A股短线情绪与连板接力分析")

        bypass_proxy = st.checkbox(
            "直连模式 (绕过系统代理)",
            value=True,
            help="默认绕过本地代理直连东财/新浪国内接口；如你的网络必须走代理请取消勾选。",
        )

        st.subheader("每日快捷同步 (15:35后)")
        if st.button(
            "🚀 一键盘后快捷同步",
            use_container_width=True,
            type="primary",
            help="一键更新今日涨跌停池+指数、增量F10多标签概念、重算主线波段并刷新交割单归因",
        ):
            opts = PipelineOptions(
                sync_eod=True,
                eod_days=1,
                eod_force=True,
                history_mode="none",
                sync_concepts=True,
                concept_lookback_days=15,
                rebuild_waves=True,
                sync_5m=False,
                refresh_trades=True,
            )
            prog = st.progress(0.0, text="准备启动盘后同步...")
            try:
                def _sb_cb(stage: str, pct: float, msg: str) -> None:
                    prog.progress(pct, text=f"{stage}: {msg}")

                rep = run_unified_sync_pipeline(opts, bypass_proxy=bypass_proxy, status_cb=_sb_cb)
                prog.empty()
                st.session_state["last_sync_report"] = rep
                if rep.all_ok:
                    st.success("盘后快捷同步完成！")
                else:
                    for err in rep.errors:
                        st.error(err)
                for w in rep.warnings[:3]:
                    st.warning(w)
                st.rerun()
            except Exception as exc:
                prog.empty()
                st.error(f"快捷同步失败: {exc}")

        st.caption("💡 批量回溯、3年历史日线或剪枝 5 分钟同步请前往右侧 **「⚙️ 数据同步中心」** 标签页。")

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
            st.info("本地盘后库暂无数据，请点击上方「🚀 一键盘后快捷同步」或在「⚙️ 数据同步中心」初始化。")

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


def render_kpi_header(
    trade_date: str,
    summary: dict,
    prev_summary: dict | None,
    zt_df: pd.DataFrame,
) -> None:
    """Render top header and 6 relay-focused KPI cards."""
    phase = summary.get("emotion_phase", "")
    score = summary.get("emotion_score", 0.0)
    color = phase_color(phase)
    sh_close = summary.get("sh_index_close")
    sh_pct = summary.get("sh_index_pct")
    total_amt = summary.get("total_amount")

    idx_str = f"上证 {sh_close:.2f} ({sh_pct:+.2f}%)" if sh_close and sh_pct is not None else "上证 --"
    amt_str = f"两市成交 {total_amt / 1e12:.2f} 万亿" if total_amt else "成交额 --"

    st.markdown(
        f"## 📈 {fmt_date(trade_date)} 短线连板接力复盘 "
        f"<span class='phase-badge' style='background:{color}22;color:{color};border:1px solid {color}66;'>"
        f"{phase} · 情绪分 {score:.1f}</span>",
        unsafe_allow_html=True,
    )
    st.caption(f"{idx_str}  |  {amt_str}  |  同步时间: {summary.get('synced_at', '-')}")

    height = int(summary.get("max_height", 0))
    top_names = zt_df[zt_df["lianban_count"] == height]["name"].tolist() if (not zt_df.empty and height > 0) else []
    top_label = "、".join(top_names[:2]) + (" 等" if len(top_names) > 2 else "") if top_names else "无"

    def _delta(key: str, suffix: str = "") -> str | None:
        if not prev_summary or prev_summary.get(key) is None or summary.get(key) is None:
            return None
        diff = float(summary[key]) - float(prev_summary[key])
        return f"{diff:+.1f}{suffix}"

    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("空间高度 (最高板)", f"{height} 板", delta=top_label, delta_color="off")
    c2.metric(
        "涨停 / 连板家数",
        f"{int(summary.get('zt_count', 0))} / {int(summary.get('lianban_count', 0))}",
        delta=_delta("zt_count", " 家"),
    )
    c3.metric(
        "炸板率 (炸板数)",
        f"{summary.get('zb_rate', 0):.1f}% ({int(summary.get('zb_count', 0))})",
        delta=_delta("zb_rate", "%"),
        delta_color="inverse",
    )
    c4.metric(
        "昨日连板均幅",
        f"{summary.get('prev_lb_avg_pct', 0):+.2f}%",
        delta=f"红盘率 {summary.get('prev_lb_win_rate', 0):.0f}%",
        delta_color="off",
    )
    p12 = summary.get("promo_1_to_2_rate")
    p23 = summary.get("promo_2_to_3_rate")
    c5.metric(
        "1进2 / 2进3 晋级",
        f"{p12:.0f}% / {p23:.0f}%" if (p12 is not None and p23 is not None) else (f"{p12:.0f}% / -" if p12 is not None else "--"),
        delta=f"总连板晋级 {summary.get('promo_lb_rate') or 0:.1f}%",
        delta_color="off",
    )
    c6.metric(
        "跌停家数",
        f"{int(summary.get('dt_count', 0))} 家",
        delta=_delta("dt_count", " 家"),
        delta_color="inverse",
    )


def render_relay_tab(day_data: dict) -> None:
    """Render Tab 1: Consecutive board ladder, tier promotions, and high-board failure feedback."""
    zt_raw = day_data["zt_pool"]
    prev_zt = day_data["prev_zt_pool"]
    zb_df = day_data["zb_pool"]
    dt_df = day_data["dt_pool"]
    promo_df = day_data["tier_promotions"]

    zt_df = _attach_concept_tags(enrich_zt_pool(zt_raw), max_tags=5)

    # 1. Tier promotion funnel
    st.subheader("1️⃣ 梯队晋级漏斗与接力溢价")
    if promo_df.empty:
        st.info("暂无晋级统计数据。")
    else:
        col_tbl, col_chart = st.columns([1.35, 1.0])
        with col_tbl:
            display_promo = promo_df.copy()
            display_promo["晋级标的"] = display_promo["promoted_stocks"].apply(
                lambda items: "、".join(f"{x['name']}({x['today_lianban']}板)" for x in items[:6])
                + (f" 等{len(items)}只" if len(items) > 6 else "")
                if items
                else "无"
            )
            tbl = display_promo[
                ["tier_label", "from_count", "promoted_count", "promotion_rate", "avg_pct", "win_rate", "晋级标的"]
            ].rename(
                columns={
                    "tier_label": "梯队层级",
                    "from_count": "昨日家数",
                    "promoted_count": "今日晋级",
                    "promotion_rate": "晋级率(%)",
                    "avg_pct": "昨日该层今日均幅(%)",
                    "win_rate": "红盘率(%)",
                }
            )
            st.dataframe(tbl, use_container_width=True, hide_index=True)

        with col_chart:
            fig = make_subplots(specs=[[{"secondary_y": True}]])
            fig.add_trace(
                go.Bar(
                    x=promo_df["tier_label"],
                    y=promo_df["promotion_rate"],
                    name="晋级率(%)",
                    marker_color=RED,
                    text=promo_df["promotion_rate"].apply(lambda v: f"{v:.1f}%"),
                    textposition="outside",
                ),
                secondary_y=False,
            )
            fig.add_trace(
                go.Scatter(
                    x=promo_df["tier_label"],
                    y=promo_df["avg_pct"],
                    name="昨日梯队今日均幅(%)",
                    mode="lines+markers+text",
                    line=dict(color=ORANGE, width=2.5),
                    text=promo_df["avg_pct"].apply(lambda v: f"{v:+.2f}%"),
                    textposition="top center",
                ),
                secondary_y=True,
            )
            apply_chart_layout(fig, height=260)
            fig.update_yaxes(title_text="晋级率 %", secondary_y=False, range=[0, max(100, float(promo_df["promotion_rate"].max()) + 15)])
            fig.update_yaxes(title_text="溢价均幅 %", secondary_y=True, zeroline=True, zerolinecolor="#475569")
            st.plotly_chart(fig, use_container_width=True)

    st.divider()

    # 2. Consecutive board ladder
    st.subheader("2️⃣ 今日连板梯队墙 (2板及以上重点跟踪)")
    if zt_df.empty:
        st.info("今日无涨停数据。")
    else:
        f0, f1, f2, f3, f4 = st.columns([1.4, 1.1, 1.0, 0.85, 0.9])
        tag_counts = _collect_tag_counts(zt_df)
        tag_count_map = dict(tag_counts)
        concept_opts = ["全部概念"] + [t for t, _ in tag_counts]
        industries = ["全部行业"] + sorted(x for x in zt_df["industry"].unique() if x)
        shapes = ["全部板型"] + sorted(zt_df["board_shape"].unique())
        sel_concept = f0.selectbox(
            "概念标签过滤 (可重叠)",
            options=concept_opts,
            format_func=lambda t: t if t == "全部概念" else f"{t} ({tag_count_map[t]}家)",
            help="同一股票可同时属于多个概念，按任意标签筛选均可命中，底层数据不重复存储。",
        )
        sel_ind = f1.selectbox("行业过滤", industries)
        sel_shape = f2.selectbox("板型过滤", shapes)
        min_lb = f3.number_input("最低连板数", min_value=1, max_value=20, value=2, step=1)
        show_first_board = f4.checkbox("同时展开首板池", value=False)

        filtered = zt_df.copy()
        if sel_concept != "全部概念":
            filtered = filtered[filtered["_concept_list"].apply(lambda lst: sel_concept in lst)]
        if sel_ind != "全部行业":
            filtered = filtered[filtered["industry"] == sel_ind]
        if sel_shape != "全部板型":
            filtered = filtered[filtered["board_shape"] == sel_shape]

        relay_stocks = filtered[filtered["lianban_count"] >= min_lb]
        cols_to_show = [
            "code",
            "name",
            "industry",
            "concept_tags",
            "lianban_count",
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
        ]
        col_rename = {
            "code": "代码",
            "name": "名称",
            "industry": "所属行业",
            "concept_tags": "概念标签",
            "lianban_count": "连板",
            "board_shape": "板型",
            "limit_stat": "涨停统计",
            "first_seal_time": "首封时间",
            "last_seal_time": "末封时间",
            "bomb_count": "炸板",
            "seal_yi": "封单(亿)",
            "seal_ratio_pct": "封单比(%)",
            "turnover_rate": "换手(%)",
            "amount_yi": "成交(亿)",
            "float_mv_yi": "流值(亿)",
        }

        if relay_stocks.empty:
            st.warning("当前筛选条件下无符合连板标准的个股。")
        else:
            tiers = sorted(relay_stocks["lianban_count"].unique(), reverse=True)
            for tier in tiers:
                tier_df = relay_stocks[relay_stocks["lianban_count"] == tier].sort_values(
                    ["first_seal_time", "seal_yi"], ascending=[True, False]
                )
                icon = "👑" if tier == tiers[0] and tier >= 3 else "🔥"
                st.markdown(
                    f"<div class='tier-header'>{icon} {tier} 连板 ({len(tier_df)} 家)</div>",
                    unsafe_allow_html=True,
                )
                st.dataframe(
                    tier_df[cols_to_show].rename(columns=col_rename),
                    use_container_width=True,
                    hide_index=True,
                    column_config=PINNED_STOCK_COLS,
                )

        first_boards = filtered[filtered["lianban_count"] == 1]
        with st.expander(f"📌 首板股池明细 ({len(first_boards)} 家) — 筛选明日 1进2 候选", expanded=show_first_board):
            if first_boards.empty:
                st.caption("无符合筛选条件的首板标的。")
            else:
                st.dataframe(
                    first_boards.sort_values(["first_seal_time", "seal_yi"], ascending=[True, False])[cols_to_show].rename(
                        columns=col_rename
                    ),
                    use_container_width=True,
                    hide_index=True,
                    column_config=PINNED_STOCK_COLS,
                )

    st.divider()

    # 3. High-board failure feedback & risk pools
    st.subheader("3️⃣ 高标断板反馈与炸板/跌停风险监控")
    left_col, right_col = st.columns(2)
    with left_col:
        st.markdown("**⚠️ 昨日连板今日断板反馈 (2板及以上)**")
        broken_high = build_broken_high_boards(prev_zt, min_yesterday_lb=2)
        if broken_high.empty:
            st.success("昨日2板以上今日全部晋级（或昨日无2板+标的）。")
        else:
            nuclear_cnt = int((broken_high["pct_chg"] <= -8.0).sum())
            red_cnt = int((broken_high["pct_chg"] > 0).sum())
            st.caption(
                f"共 {len(broken_high)} 家断板 | 红盘温和断板 {red_cnt} 家 | 重挫(≤-8%) {nuclear_cnt} 家"
            )
            broken_high = _attach_concept_tags(broken_high, max_tags=3)
            bh_show = broken_high[
                ["code", "name", "yesterday_lianban", "pct_chg", "turnover_rate", "amount_yi", "industry", "concept_tags"]
            ].rename(
                columns={
                    "code": "代码",
                    "name": "名称",
                    "yesterday_lianban": "昨日连板",
                    "pct_chg": "今日涨幅(%)",
                    "turnover_rate": "换手(%)",
                    "amount_yi": "成交(亿)",
                    "industry": "行业",
                    "concept_tags": "概念标签",
                }
            )
            st.dataframe(bh_show, use_container_width=True, hide_index=True, column_config=PINNED_STOCK_COLS)

    with right_col:
        risk_tab1, risk_tab2 = st.tabs([f"💥 今日炸板池 ({len(zb_df)})", f"🧊 今日跌停池 ({len(dt_df)})"])
        with risk_tab1:
            if zb_df.empty:
                st.info("今日无炸板数据（或该历史日期超出东财30天接口窗口）。")
            else:
                zb_view = zb_df.copy()
                zb_view["amount_yi"] = (pd.to_numeric(zb_view["amount"], errors="coerce") / 1e8).round(2)
                st.dataframe(
                    zb_view[
                        ["code", "name", "pct_chg", "first_seal_time", "bomb_count", "limit_stat", "amount_yi", "industry"]
                    ].rename(
                        columns={
                            "code": "代码",
                            "name": "名称",
                            "pct_chg": "收盘涨幅(%)",
                            "first_seal_time": "首封时间",
                            "bomb_count": "炸板次数",
                            "limit_stat": "涨停统计",
                            "amount_yi": "成交(亿)",
                            "industry": "行业",
                        }
                    ),
                    use_container_width=True,
                    hide_index=True,
                )
        with risk_tab2:
            if dt_df.empty:
                st.info("今日无跌停股（或该历史日期超出东财30天接口窗口）。")
            else:
                dt_view = dt_df.copy()
                dt_view["seal_yi"] = (pd.to_numeric(dt_view["seal_amount"], errors="coerce") / 1e8).round(2)
                st.dataframe(
                    dt_view[
                        ["code", "name", "pct_chg", "continuous_dt", "open_count", "seal_yi", "last_seal_time", "industry"]
                    ].rename(
                        columns={
                            "code": "代码",
                            "name": "名称",
                            "pct_chg": "跌幅(%)",
                            "continuous_dt": "连续跌停",
                            "open_count": "开板次数",
                            "seal_yi": "封单(亿)",
                            "last_seal_time": "末封时间",
                            "industry": "行业",
                        }
                    ),
                    use_container_width=True,
                    hide_index=True,
                )


def render_emotion_tab(history_df: pd.DataFrame) -> None:
    """Render Tab 2: Multi-day emotion cycle, freeze zones, and relay indicator curves."""
    st.subheader("🌡️ 情绪周期与冰点监控趋势")
    if history_df.empty or len(history_df) < 2:
        st.info("目前入库交易日少于2天，请前往 **「⚙️ 数据同步中心」** 回溯同步更多交易日，即可生成情绪趋势曲线。")
        return

    df = history_df.copy()
    df["date_lbl"] = df["trade_date"].apply(fmt_date)

    # Chart 1: Emotion Score vs SH Index + Freeze/Hot zones
    fig1 = make_subplots(specs=[[{"secondary_y": True}]])
    fig1.add_hrect(y0=0, y1=22, fillcolor="rgba(56, 189, 248, 0.12)", line_width=0, annotation_text="情绪冰点区 (<22)", annotation_position="top left")
    fig1.add_hrect(y0=78, y1=100, fillcolor="rgba(239, 68, 68, 0.10)", line_width=0, annotation_text="情绪高潮区 (>78)", annotation_position="top left")
    fig1.add_trace(
        go.Scatter(
            x=df["date_lbl"],
            y=df["emotion_score"],
            name="接力情绪分",
            mode="lines+markers",
            line=dict(color=RED, width=3),
            marker=dict(size=7),
        ),
        secondary_y=False,
    )
    if df["sh_index_close"].notna().any():
        fig1.add_trace(
            go.Scatter(
                x=df["date_lbl"],
                y=df["sh_index_close"],
                name="上证指数",
                mode="lines",
                line=dict(color=SLATE, width=1.8, dash="dot"),
            ),
            secondary_y=True,
        )
    apply_chart_layout(
        fig1,
        title="接力情绪评分 vs 上证指数（含冰点/高潮参考带）",
        height=340,
    )
    fig1.update_yaxes(title_text="情绪分 (0-100)", range=[0, 100], secondary_y=False)
    fig1.update_yaxes(title_text="上证指数", secondary_y=True)
    st.plotly_chart(fig1, use_container_width=True)

    # Chart 2 & 3 side by side
    c1, c2 = st.columns(2)
    with c1:
        fig2 = make_subplots(specs=[[{"secondary_y": True}]])
        fig2.add_trace(go.Bar(x=df["date_lbl"], y=df["zt_count"], name="涨停数", marker_color=RED), secondary_y=False)
        fig2.add_trace(go.Bar(x=df["date_lbl"], y=df["dt_count"], name="跌停数", marker_color=GREEN), secondary_y=False)
        fig2.add_trace(
            go.Scatter(
                x=df["date_lbl"],
                y=df["max_height"],
                name="最高连板",
                mode="lines+markers",
                line=dict(color=ORANGE, width=2.5),
            ),
            secondary_y=True,
        )
        apply_chart_layout(
            fig2,
            title="涨跌停广度 & 空间连板高度",
            height=300,
            barmode="group",
        )
        fig2.update_yaxes(title_text="家数", secondary_y=False)
        fig2.update_yaxes(title_text="最高连板数", secondary_y=True)
        st.plotly_chart(fig2, use_container_width=True)

    with c2:
        fig3 = make_subplots(specs=[[{"secondary_y": True}]])
        fig3.add_trace(
            go.Scatter(
                x=df["date_lbl"],
                y=df["prev_lb_avg_pct"],
                name="昨日连板今日均幅(%)",
                mode="lines+markers",
                line=dict(color=RED, width=2.5),
            ),
            secondary_y=False,
        )
        fig3.add_trace(
            go.Scatter(
                x=df["date_lbl"],
                y=df["promo_1_to_2_rate"],
                name="1进2晋级率(%)",
                mode="lines+markers",
                line=dict(color=ORANGE, width=2),
            ),
            secondary_y=True,
        )
        fig3.add_trace(
            go.Scatter(
                x=df["date_lbl"],
                y=df["promo_2_to_3_rate"],
                name="2进3晋级率(%)",
                mode="lines+markers",
                line=dict(color=CYAN, width=2),
            ),
            secondary_y=True,
        )
        apply_chart_layout(
            fig3,
            title="接力赚钱效应：昨日连板溢价 & 晋级率",
            height=300,
        )
        fig3.update_yaxes(title_text="均幅 %", zeroline=True, zerolinecolor="#475569", secondary_y=False)
        fig3.update_yaxes(title_text="晋级率 %", secondary_y=True)
        st.plotly_chart(fig3, use_container_width=True)

    with st.expander("📐 情绪评分公式说明（可据此微调个人交易节奏）"):
        st.markdown(
            """
            综合情绪分（0–100）由 5 个短线接力核心因子加权计算：
            1. **空间高度分 (25%)**：最高连板数（8板及以上满分）。
            2. **昨日连板溢价分 (25%)**：昨日2板以上标的今日平均涨跌幅（`-4%` 对应 0 分，`+6%` 对应 100 分）。
            3. **涨跌停净广度分 (20%)**：`涨停家数 - 1.5 × 跌停家数`。
            4. **接力晋级率分 (15%)**：昨日2板以上整体晋级率（60% 对应满分）。
            5. **封板稳定性分 (15%)**：由今日 `炸板率` 反向映射，炸板率越高扣分越多。

            - **`< 22` 冰点期**：高标断板普遍亏钱或跌停增多，关注先于大盘止跌的抗跌首板/次高标试错机会。
            - **`22 ~ 40` 弱修复/试错期**：亏钱效应收敛，适合轻仓试错新题材前排。
            - **`40 ~ 60` 震荡分歧期**：去弱留强，接力聚焦核心主线前排换手板。
            - **`60 ~ 78` 主升发酵期**：连板高度打开、溢价率走高，接力容错率高。
            - **`≥ 78` 高潮过热期**：谨防次日一致转分歧，避免后排盲目追高。
            """
        )

    st.markdown("**历史日度数据对比表**")
    hist_view = df.sort_values("trade_date", ascending=False)[
        [
            "date_lbl",
            "emotion_score",
            "emotion_phase",
            "max_height",
            "zt_count",
            "lianban_count",
            "dt_count",
            "zb_rate",
            "prev_lb_avg_pct",
            "promo_1_to_2_rate",
            "promo_2_to_3_rate",
            "sh_index_pct",
        ]
    ].rename(
        columns={
            "date_lbl": "日期",
            "emotion_score": "情绪分",
            "emotion_phase": "周期阶段",
            "max_height": "最高板",
            "zt_count": "涨停",
            "lianban_count": "连板",
            "dt_count": "跌停",
            "zb_rate": "炸板率%",
            "prev_lb_avg_pct": "昨连板均幅%",
            "promo_1_to_2_rate": "1进2%",
            "promo_2_to_3_rate": "2进3%",
            "sh_index_pct": "上证%",
        }
    )
    st.dataframe(hist_view, use_container_width=True, hide_index=True)


def render_theme_tab(trade_date: str, day_data: dict) -> None:
    """Render Tab 3: Multi-label concept strength (overlapping tags) & industry rotation heatmap."""
    st.subheader("🧭 题材主线与行业轮动")
    zt_df = _attach_concept_tags(enrich_zt_pool(day_data["zt_pool"]), max_tags=6)
    if zt_df.empty:
        st.info("今日无涨停数据。")
        return

    tagged_stock_cnt = int(zt_df["_concept_list"].apply(len).gt(0).sum())
    stat_mode = st.radio(
        "统计口径",
        options=["concept_multi", "industry_single"],
        index=0 if tagged_stock_cnt > 0 else 1,
        format_func=lambda m: (
            "🏷️ 现代概念题材 (多标签可重叠 · 底层数据不重复)"
            if m == "concept_multi"
            else "🏭 东财所属行业 (单标签)"
        ),
        horizontal=True,
        key="theme_stat_mode",
    )

    if stat_mode == "concept_multi":
        if tagged_stock_cnt == 0:
            st.info(
                "当前涨停股尚未挂载现代概念多标签。请前往 **「⚙️ 数据同步中心」** 勾选「F10 现代概念多标签增量打标」后一键同步，或切换到「东财所属行业」视图。"
            )
            return

        st.caption(
            f"📌 今日 **{len(zt_df)}** 只涨停股中，**{tagged_stock_cnt}** 只已挂载现代概念多标签"
            "（同一只股票可同时属于多个题材如芯片+华为鸿蒙+华为昇腾，展示时按标签筛选，底层行情数据仅存一份）。"
        )

        # Transiently expand (stock, tag) pairs ONLY for display ranking (underlying DB stays 1 row per stock)
        tag_records: list[dict] = []
        for _, r in zt_df.iterrows():
            for tag in r["_concept_list"]:
                tag_records.append(
                    {
                        "concept_name": tag,
                        "code": r["code"],
                        "lianban_count": int(r["lianban_count"]),
                        "seal_yi": float(r["seal_yi"] or 0.0),
                    }
                )
        tag_exp = pd.DataFrame(tag_records)
        concept_today = (
            tag_exp.groupby("concept_name", as_index=False)
            .agg(
                涨停数=("code", "nunique"),
                连板数=("lianban_count", lambda s: int((s >= 2).sum())),
                最高连板=("lianban_count", "max"),
                封单亿=("seal_yi", "sum"),
            )
            .sort_values(["涨停数", "连板数", "最高连板", "封单亿"], ascending=False)
        )
        concept_today["首板数"] = concept_today["涨停数"] - concept_today["连板数"]
        concept_today["封单亿"] = concept_today["封单亿"].round(2)

        col_left, col_right = st.columns([1.0, 1.3])
        with col_left:
            top15 = concept_today.head(15).iloc[::-1]
            fig_bar = go.Figure()
            fig_bar.add_trace(
                go.Bar(y=top15["concept_name"], x=top15["连板数"], name="连板数", orientation="h", marker_color=RED)
            )
            fig_bar.add_trace(
                go.Bar(y=top15["concept_name"], x=top15["首板数"], name="首板数", orientation="h", marker_color=ORANGE)
            )
            apply_chart_layout(
                fig_bar,
                title=f"{fmt_date(trade_date)} 涨停现代概念 Top 15 (多标签可重叠)",
                height=440,
                barmode="stack",
            )
            st.plotly_chart(fig_bar, use_container_width=True)

        with col_right:
            recent_c = load_recent_concept_heat(end_date=trade_date, days=10)
            # If today's EOD is newer than DuckDB concept_daily (e.g., 15:35 before Baostock closes), blend today in memory
            if recent_c.empty or trade_date not in set(recent_c["trade_date"].astype(str).tolist()):
                today_add = concept_today[["concept_name", "涨停数"]].rename(columns={"涨停数": "zt_count"}).copy()
                today_add["trade_date"] = str(trade_date)
                base_c = (
                    recent_c[["trade_date", "concept_name", "zt_count"]].copy()
                    if not recent_c.empty
                    else pd.DataFrame(columns=["trade_date", "concept_name", "zt_count"])
                )
                recent_c = pd.concat([base_c, today_add], ignore_index=True)
                keep_dates = sorted(recent_c["trade_date"].astype(str).unique())[-10:]
                recent_c = recent_c[recent_c["trade_date"].astype(str).isin(keep_dates)]

            if recent_c.empty or recent_c["trade_date"].nunique() < 2:
                st.info("同步更多历史交易日并重建概念热度后，此处将显示近 10 日现代概念持续性热力图。")
            else:
                top_names = (
                    recent_c.groupby("concept_name")["zt_count"]
                    .sum()
                    .sort_values(ascending=False)
                    .head(15)
                    .index.tolist()
                )
                piv = (
                    recent_c[recent_c["concept_name"].isin(top_names)]
                    .pivot_table(index="concept_name", columns="trade_date", values="zt_count", aggfunc="max")
                    .fillna(0)
                )
                piv = piv.loc[piv.sum(axis=1).sort_values(ascending=True).index]
                piv.columns = [fmt_date(str(c))[5:] for c in piv.columns]
                fig_hm = go.Figure(
                    data=go.Heatmap(
                        z=piv.values,
                        x=piv.columns.tolist(),
                        y=piv.index.tolist(),
                        colorscale="Reds",
                        text=piv.values.astype(int),
                        texttemplate="%{text}",
                        xgap=2,
                        ygap=2,
                        hovertemplate="概念: %{y}<br>日期: %{x}<br>涨停数: %{z}<extra></extra>",
                    )
                )
                apply_chart_layout(
                    fig_hm,
                    title="近10日活跃概念涨停持续性热力图 (多标签可重叠)",
                    height=440,
                    has_legend=False,
                    margin=dict(l=10, r=10, t=72, b=10),
                    xaxis=dict(type="category"),
                    yaxis=dict(type="category"),
                )
                st.plotly_chart(fig_hm, use_container_width=True)

        st.markdown("**按概念标签查看今日涨停个股（一只股票可同时出现在多个关联概念下）**")
        concept_stats_map = {
            r["concept_name"]: f"{r['concept_name']}（{int(r['涨停数'])}家涨停 / 最高{int(r['最高连板'])}板）"
            for _, r in concept_today.iterrows()
        }
        chosen_concept = st.selectbox(
            "选择现代概念标签",
            options=concept_today["concept_name"].tolist(),
            format_func=lambda c: concept_stats_map.get(c, c),
            key="theme_sel_concept",
        )
        sub = zt_df[zt_df["_concept_list"].apply(lambda lst: chosen_concept in lst)].sort_values(
            ["lianban_count", "first_seal_time"], ascending=[False, True]
        )
        st.dataframe(
            sub[
                [
                    "code",
                    "name",
                    "industry",
                    "concept_tags",
                    "lianban_count",
                    "board_shape",
                    "limit_stat",
                    "first_seal_time",
                    "bomb_count",
                    "seal_yi",
                    "turnover_rate",
                    "amount_yi",
                ]
            ].rename(
                columns={
                    "code": "代码",
                    "name": "名称",
                    "industry": "行业",
                    "concept_tags": "全部概念标签",
                    "lianban_count": "连板",
                    "board_shape": "板型",
                    "limit_stat": "涨停统计",
                    "first_seal_time": "首封时间",
                    "bomb_count": "炸板",
                    "seal_yi": "封单(亿)",
                    "turnover_rate": "换手(%)",
                    "amount_yi": "成交(亿)",
                }
            ),
            use_container_width=True,
            hide_index=True,
            column_config=PINNED_STOCK_COLS,
        )
        return

    # --- Single-label Eastmoney Industry mode ---
    ind_today = (
        zt_df.assign(industry=zt_df["industry"].replace("", "未分类"))
        .groupby("industry", as_index=False)
        .agg(
            涨停数=("code", "count"),
            连板数=("lianban_count", lambda s: int((s >= 2).sum())),
            最高连板=("lianban_count", "max"),
            封单亿=("seal_yi", "sum"),
        )
        .sort_values(["涨停数", "连板数", "最高连板"], ascending=False)
    )
    ind_today["首板数"] = ind_today["涨停数"] - ind_today["连板数"]
    ind_today["封单亿"] = ind_today["封单亿"].round(2)

    col_left, col_right = st.columns([1.0, 1.3])
    with col_left:
        top15 = ind_today.head(15).iloc[::-1]
        fig_bar = go.Figure()
        fig_bar.add_trace(go.Bar(y=top15["industry"], x=top15["连板数"], name="连板数", orientation="h", marker_color=RED))
        fig_bar.add_trace(go.Bar(y=top15["industry"], x=top15["首板数"], name="首板数", orientation="h", marker_color=ORANGE))
        apply_chart_layout(
            fig_bar,
            title=f"{fmt_date(trade_date)} 涨停行业 Top 15",
            height=420,
            barmode="stack",
        )
        st.plotly_chart(fig_bar, use_container_width=True)

    with col_right:
        recent_ind = load_recent_zt_industries(end_date=trade_date, days=10)
        if recent_ind.empty or recent_ind["trade_date"].nunique() < 2:
            st.info("同步更多历史交易日后，此处将显示近 10 日题材轮动热力图。")
        else:
            top_names = (
                recent_ind.groupby("industry")["zt_count"].sum().sort_values(ascending=False).head(15).index.tolist()
            )
            piv = (
                recent_ind[recent_ind["industry"].isin(top_names)]
                .pivot(index="industry", columns="trade_date", values="zt_count")
                .fillna(0)
            )
            piv = piv.loc[piv.sum(axis=1).sort_values(ascending=True).index]
            piv.columns = [fmt_date(c)[5:] for c in piv.columns]
            fig_hm = go.Figure(
                data=go.Heatmap(
                    z=piv.values,
                    x=piv.columns.tolist(),
                    y=piv.index.tolist(),
                    colorscale="Reds",
                    text=piv.values.astype(int),
                    texttemplate="%{text}",
                    xgap=2,
                    ygap=2,
                    hovertemplate="行业: %{y}<br>日期: %{x}<br>涨停数: %{z}<extra></extra>",
                )
            )
            apply_chart_layout(
                fig_hm,
                title="近10日活跃行业涨停持续性热力图",
                height=420,
                has_legend=False,
                margin=dict(l=10, r=10, t=72, b=10),
                xaxis=dict(type="category"),
                yaxis=dict(type="category"),
            )
            st.plotly_chart(fig_hm, use_container_width=True)

    st.markdown("**点击查看单个行业涨停个股明细**")
    chosen_ind = st.selectbox("选择行业", options=ind_today["industry"].tolist())
    sub = zt_df[zt_df["industry"].replace("", "未分类") == chosen_ind].sort_values(
        ["lianban_count", "first_seal_time"], ascending=[False, True]
    )
    st.dataframe(
        sub[
            [
                "code",
                "name",
                "concept_tags",
                "lianban_count",
                "board_shape",
                "limit_stat",
                "first_seal_time",
                "bomb_count",
                "seal_yi",
                "turnover_rate",
                "amount_yi",
            ]
        ].rename(
            columns={
                "code": "代码",
                "name": "名称",
                "concept_tags": "全部概念标签",
                "lianban_count": "连板",
                "board_shape": "板型",
                "limit_stat": "涨停统计",
                "first_seal_time": "首封时间",
                "bomb_count": "炸板",
                "seal_yi": "封单(亿)",
                "turnover_rate": "换手(%)",
                "amount_yi": "成交(亿)",
            }
        ),
        use_container_width=True,
        hide_index=True,
        column_config=PINNED_STOCK_COLS,
    )


def render_journal_tab(trade_date: str, day_data: dict) -> None:
    """Render Tab 4: Auto-generated daily brief + editable persistent Markdown notes."""
    summary = day_data["summary"]
    zt_df = day_data["zt_pool"]
    promo_df = day_data["tier_promotions"]
    broken_high = build_broken_high_boards(day_data["prev_zt_pool"], min_yesterday_lb=2)

    col_brief, col_note = st.columns([1.0, 1.2])
    with col_brief:
        st.subheader("📋 系统自动盘后简报")
        brief = generate_daily_brief(fmt_date(trade_date), summary, zt_df, promo_df, broken_high)
        st.markdown(brief)
        with st.expander("复制 Markdown 文本"):
            st.code(brief, language="markdown")

    with col_note:
        st.subheader("📝 个人复盘笔记与明日预案")
        current_note = summary.get("notes", "")
        note_text = st.text_area(
            "记录今日市场核心主线、龙头强弱、明日接力备选与仓位计划（自动保存到本地 SQLite）",
            value=current_note,
            height=280,
            key=f"note_editor_{trade_date}",
        )
        if st.button("💾 保存复盘笔记", type="primary"):
            update_daily_note(trade_date, note_text)
            st.success(f"已保存 {fmt_date(trade_date)} 复盘笔记！")


def _render_trade_kline_bs(sel_row: pd.Series, exec_df: pd.DataFrame) -> None:
    """Render Candlestick + Volume + B/S markers for the selected trade round trip."""
    code = str(sel_row["code"])
    entry_date = str(sel_row["entry_date"])
    exit_date = str(sel_row["exit_date"] or "")
    start_dt = (pd.to_datetime(entry_date) - pd.Timedelta(days=35)).strftime("%Y%m%d")
    end_ref = pd.to_datetime(exit_date) if exit_date else pd.Timestamp.now()
    end_dt = (end_ref + pd.Timedelta(days=25)).strftime("%Y%m%d")

    kline = load_stock_kline(code, start_date=start_dt, end_date=end_dt)
    if kline.empty:
        st.caption("📉 尚未拉取该股历史日线。请前往 **「⚙️ 数据同步中心」** 勾选「交割单个股日线」或「全市场历史日线」同步后即可查看 B/S 买卖点 K 线图。")
        return

    kline = kline.copy()
    kline["date_lbl"] = kline["trade_date"].apply(lambda d: fmt_date(str(d))[5:])
    date_to_lbl = dict(zip(kline["trade_date"].astype(str), kline["date_lbl"]))

    fig_k = make_subplots(
        rows=2,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.06,
        row_heights=[0.72, 0.28],
    )
    fig_k.add_trace(
        go.Candlestick(
            x=kline["date_lbl"],
            open=kline["open"],
            high=kline["high"],
            low=kline["low"],
            close=kline["close"],
            name="日K",
            increasing_line_color=RED,
            decreasing_line_color=GREEN,
        ),
        row=1,
        col=1,
    )

    vol_colors = [RED if c >= o else GREEN for c, o in zip(kline["close"], kline["open"])]
    fig_k.add_trace(
        go.Bar(x=kline["date_lbl"], y=kline["amount"] / 1e8, name="成交额(亿)", marker_color=vol_colors, opacity=0.65),
        row=2,
        col=1,
    )

    # Plot B/S executions belonging to this stock inside the visible window
    sub_exec = exec_df[
        (exec_df["code"].astype(str) == code)
        & (exec_df["trade_date"].astype(str) >= str(kline["trade_date"].min()))
        & (exec_df["trade_date"].astype(str) <= str(kline["trade_date"].max()))
    ]
    buys = sub_exec[sub_exec["side"] == "BUY"]
    sells = sub_exec[sub_exec["side"] == "SELL"]
    if not buys.empty:
        fig_k.add_trace(
            go.Scatter(
                x=[date_to_lbl.get(str(d), "") for d in buys["trade_date"]],
                y=buys["price"],
                mode="markers+text",
                name="买入 (B)",
                text=["B"] * len(buys),
                textposition="bottom center",
                marker=dict(symbol="triangle-up", size=12, color="#facc15", line=dict(color="#111827", width=1)),
            ),
            row=1,
            col=1,
        )
    if not sells.empty:
        fig_k.add_trace(
            go.Scatter(
                x=[date_to_lbl.get(str(d), "") for d in sells["trade_date"]],
                y=sells["price"],
                mode="markers+text",
                name="卖出 (S)",
                text=["S"] * len(sells),
                textposition="top center",
                marker=dict(symbol="triangle-down", size=12, color=CYAN, line=dict(color="#111827", width=1)),
            ),
            row=1,
            col=1,
        )

    apply_chart_layout(
        fig_k,
        title=f"{code} {sel_row['name']} 买卖点复盘 K 线 ({sel_row.get('entry_bs_diagnosis', '')} → {sel_row.get('exit_bs_diagnosis', '')})",
        height=390,
        xaxis_rangeslider_visible=False,
    )
    fig_k.update_xaxes(type="category")
    fig_k.update_yaxes(title_text="价格", row=1, col=1)
    fig_k.update_yaxes(title_text="成交(亿)", row=2, col=1)
    st.plotly_chart(fig_k, use_container_width=True)


def render_trades_tab() -> None:
    """Render Tab 5: Broker trade record import, FIFO round-trip matching, and emotion attribution."""
    st.subheader("💼 交割单与交易情绪归因分析")
    trips_df = load_round_trips()
    exec_df = load_trade_executions()

    hist_stats = get_history_stats()
    if hist_stats["bar_count"] > 0:
        st.caption(
            f"🗄️ **DuckDB 历史底座**：已收录 **{hist_stats['stock_count']}** 只股票 / **{hist_stats['bar_count']:,}** 条日线 "
            f"（{fmt_date(hist_stats['min_date'])} ~ {fmt_date(hist_stats['max_date'])}） | "
            f"已重建全市场历史情绪 **{hist_stats['rebuilt_days']}** 天 · 如需补齐 K 线或刷新归因请前往 **「⚙️ 数据同步中心」**"
        )
    else:
        st.info(
            "🗄️ **历史行情底座 (`data/history.duckdb`) 尚未初始化**：请前往 **「⚙️ 数据同步中心」** 一键补齐交割单个股 K 线或全市场近 3 年日线与历史大盘情绪。"
        )

    with st.expander("📥 导入券商交割单 (CSV / Excel) 或手工录入成交", expanded=trips_df.empty):
        col_imp, col_man = st.columns([1.15, 1.0])
        with col_imp:
            st.markdown("**1) 批量导入同花顺 / 东方财富 / 券商导出文件**")
            st.download_button(
                "📄 下载标准导入示例 CSV 模板",
                data=generate_sample_csv_bytes(),
                file_name="sample_trades_template.csv",
                mime="text/csv",
            )
            uploaded = st.file_uploader(
                "上传交割单 / 历史成交导出文件（支持 .csv / .xlsx / .xls，自动识别 GBK/UTF-8 及哈希去重）",
                type=["csv", "xlsx", "xls"],
                key="trade_file_uploader",
            )
            with st.popover("⚙️ 可选：手动指定列名映射（如自动识别失败）"):
                ov_date = st.text_input("日期列名", value="", placeholder="如: 成交日期")
                ov_code = st.text_input("代码列名", value="", placeholder="如: 证券代码")
                ov_side = st.text_input("买卖列名", value="", placeholder="如: 买卖标志")
                ov_price = st.text_input("价格列名", value="", placeholder="如: 成交均价")
                ov_qty = st.text_input("数量列名", value="", placeholder="如: 成交数量")

            if uploaded is not None and st.button("🚀 导入并自动关联大盘情绪", type="primary", key="btn_import_trades"):
                overrides = {
                    k: v.strip()
                    for k, v in {
                        "trade_date": ov_date,
                        "code": ov_code,
                        "side": ov_side,
                        "price": ov_price,
                        "quantity": ov_qty,
                    }.items()
                    if v.strip()
                }
                try:
                    parsed = CSVExcelTradeAdapter().load_executions(
                        file_bytes=uploaded.getvalue(),
                        filename=uploaded.name,
                        column_overrides=overrides or None,
                    )
                    inserted, dupes = insert_trade_executions(parsed.records)
                    trip_cnt = refresh_trade_round_trips()
                    st.success(
                        f"导入完成：新增 {inserted} 笔成交，跳过重复 {dupes} 笔，忽略非交易流水 {parsed.skipped_rows} 行，当前共生成 {trip_cnt} 笔交易回合。"
                    )
                    st.rerun()
                except Exception as exc:
                    st.error(f"导入失败: {exc}")

        with col_man:
            st.markdown("**2) 手工单笔补录（适合每日复盘随手记）**")
            with st.form("manual_trade_form", clear_on_submit=True):
                m1, m2, m3 = st.columns(3)
                m_date = m1.text_input("成交日期", value=pd.Timestamp.now().strftime("%Y-%m-%d"))
                m_time = m2.text_input("成交时间", value="09:35:00")
                m_side = m3.selectbox("买卖方向", options=["BUY", "SELL"], format_func=lambda s: "买入" if s == "BUY" else "卖出")

                m4, m5, m6 = st.columns(3)
                m_code = m4.text_input("股票代码", placeholder="如 000158")
                m_name = m5.text_input("股票名称", placeholder="如 常山北明")
                m_price = m6.number_input("成交均价", min_value=0.0, value=10.0, step=0.01, format="%.2f")

                m7, m8, m9 = st.columns(3)
                m_qty = m7.number_input("成交股数", min_value=100, value=1000, step=100)
                m_fees = m8.number_input("总费用(佣金+税)", min_value=0.0, value=5.0, step=1.0, format="%.2f")
                m_note = m9.text_input("单笔备注", placeholder="可选")

                if st.form_submit_button("➕ 添加成交记录"):
                    if not m_code.strip() or m_price <= 0:
                        st.warning("请填写有效的股票代码和成交价格。")
                    else:
                        rec = build_execution_record(
                            trade_date=m_date,
                            trade_time=m_time,
                            code=m_code,
                            name=m_name,
                            side=m_side,
                            price=float(m_price),
                            quantity=int(m_qty),
                            commission=float(m_fees),
                            source="manual",
                            notes=m_note,
                        )
                        inserted, dupes = insert_trade_executions([rec])
                        refresh_trade_round_trips()
                        if inserted:
                            st.success("已录入成交记录并刷新回合归因。")
                            st.rerun()
                        else:
                            st.info("该笔完全相同的成交记录已存在（已自动去重）。")

    if trips_df.empty:
        st.info("暂无成交记录。请在上方上传券商导出的 CSV/Excel 交割单，或下载示例模板试跑效果。")
        return

    trips_df = _attach_concept_tags(trips_df, max_tags=5)
    t_tag_counts = _collect_tag_counts(trips_df)
    t_tag_map = dict(t_tag_counts)
    t_tag_opts = ["全部概念标签"] + [t for t, _ in t_tag_counts]
    sel_trade_tag = st.selectbox(
        "🏷️ 按概念标签筛选交割单（多标签可重叠；一笔交易仅存一份，按所选标签展示归因）",
        options=t_tag_opts,
        format_func=lambda t: t if t == "全部概念标签" else f"{t} ({t_tag_map[t]}笔回合)",
        key="trade_concept_filter",
    )
    if sel_trade_tag != "全部概念标签":
        trips_df = trips_df[trips_df["_concept_list"].apply(lambda lst: sel_trade_tag in lst)].copy()
        if trips_df.empty:
            st.info("当前概念标签下无匹配交易回合。")
            return

    kpi = summarize_round_trips(trips_df)
    k1, k2, k3, k4, k5, k6 = st.columns(6)
    k1.metric("已平仓 / 持仓中", f"{kpi['closed_count']} / {kpi['open_count']}")
    k2.metric("累计净盈亏", f"{kpi['total_pnl']:+,.2f} 元")
    k3.metric("回合胜率", f"{kpi['win_rate']:.1f}%", delta=f"均幅 {kpi['avg_return_pct']:+.2f}%", delta_color="off")
    k4.metric("盈亏比 (PF)", f"{kpi['profit_factor']:.2f}", delta=f"赢{kpi['avg_win_pct']:+.1f}% / 亏{kpi['avg_loss_pct']:+.1f}%", delta_color="off")
    k5.metric("平均持仓天数", f"{kpi['avg_holding_days']:.1f} 天")
    k6.metric("累计交易费用", f"{kpi['total_fees']:,.2f} 元")

    closed_df = trips_df[trips_df["status"] == "CLOSED"].sort_values(["exit_date", "id"], ascending=True)
    if not closed_df.empty:
        c_left, c_right = st.columns(2)
        with c_left:
            cum_df = closed_df.copy()
            cum_df["cum_pnl"] = cum_df["net_pnl"].cumsum()
            cum_df["trade_lbl"] = cum_df.apply(lambda r: f"{fmt_date(str(r['exit_date']))[5:]} {r['name'] or r['code']}", axis=1)
            bar_colors = [RED if v >= 0 else GREEN for v in cum_df["net_pnl"]]

            fig_pnl = make_subplots(specs=[[{"secondary_y": True}]])
            fig_pnl.add_trace(
                go.Bar(x=cum_df["trade_lbl"], y=cum_df["net_pnl"], name="单笔净盈亏", marker_color=bar_colors, opacity=0.65),
                secondary_y=False,
            )
            fig_pnl.add_trace(
                go.Scatter(x=cum_df["trade_lbl"], y=cum_df["cum_pnl"], name="累计净盈亏", mode="lines+markers", line=dict(color=ORANGE, width=2.5)),
                secondary_y=True,
            )
            apply_chart_layout(
                fig_pnl,
                title="已平仓单笔盈亏 & 累计收益曲线",
                height=320,
                xaxis=dict(type="category"),
            )
            fig_pnl.update_yaxes(title_text="单笔(元)", secondary_y=False, zeroline=True, zerolinecolor="#475569")
            fig_pnl.update_yaxes(title_text="累计(元)", secondary_y=True)
            st.plotly_chart(fig_pnl, use_container_width=True)

        with c_right:
            attr_dim = st.radio(
                "归因维度",
                options=["entry_emotion_phase", "entry_tier_label", "entry_bs_diagnosis", "exit_bs_diagnosis", "strategy_tag"],
                format_func=lambda x: {
                    "entry_emotion_phase": "买入情绪阶段",
                    "entry_tier_label": "买入连板层级",
                    "entry_bs_diagnosis": "自动买点画像",
                    "exit_bs_diagnosis": "自动卖点画像",
                    "strategy_tag": "主观策略标签",
                }[x],
                horizontal=True,
                key="trade_attr_dim",
            )
            attr_df = compute_attribution_breakdown(trips_df, attr_dim)
            if not attr_df.empty:
                fig_attr = make_subplots(specs=[[{"secondary_y": True}]])
                attr_colors = [RED if v >= 0 else GREEN for v in attr_df["总盈亏"]]
                fig_attr.add_trace(
                    go.Bar(x=attr_df[attr_dim], y=attr_df["总盈亏"], name="总盈亏(元)", marker_color=attr_colors),
                    secondary_y=False,
                )
                fig_attr.add_trace(
                    go.Scatter(x=attr_df[attr_dim], y=attr_df["胜率"], name="胜率(%)", mode="lines+markers+text", text=attr_df["胜率"].apply(lambda v: f"{v:.0f}%"), textposition="top center", line=dict(color=CYAN, width=2.5)),
                    secondary_y=True,
                )
                apply_chart_layout(
                    fig_attr,
                    title="不同市场环境/模式下的盈亏与胜率归因",
                    height=280,
                    xaxis=dict(type="category"),
                )
                fig_attr.update_yaxes(title_text="总盈亏(元)", secondary_y=False, zeroline=True, zerolinecolor="#475569")
                fig_attr.update_yaxes(title_text="胜率 %", secondary_y=True, range=[0, 110])
                st.plotly_chart(fig_attr, use_container_width=True)

        t_col1, t_col2 = st.columns(2)
        with t_col1:
            st.markdown("**按「买入日情绪周期」归因统计**")
            st.dataframe(compute_attribution_breakdown(trips_df, "entry_emotion_phase"), use_container_width=True, hide_index=True)
        with t_col2:
            st.markdown("**按「买入连板层级」归因统计**")
            st.dataframe(compute_attribution_breakdown(trips_df, "entry_tier_label"), use_container_width=True, hide_index=True)

    st.divider()
    st.subheader("🎯 逐笔交易回合复盘与打标")
    display_trips = trips_df.copy()
    display_trips["买入日"] = display_trips["entry_date"].apply(fmt_date)
    display_trips["卖出日"] = display_trips["exit_date"].apply(lambda d: fmt_date(d) if d else "持仓中")
    st.dataframe(
        display_trips[
            [
                "code",
                "name",
                "concept_tags",
                "status",
                "买入日",
                "卖出日",
                "buy_qty",
                "avg_buy_price",
                "avg_sell_price",
                "net_pnl",
                "return_pct",
                "holding_days",
                "entry_emotion_phase",
                "entry_emotion_score",
                "entry_amount_ratio",
                "entry_sector_rank",
                "entry_tier_label",
                "entry_bs_diagnosis",
                "exit_bs_diagnosis",
                "post_exit_3d_max_pct",
                "strategy_tag",
                "mistake_tag",
            ]
        ].rename(
            columns={
                "code": "代码",
                "name": "名称",
                "concept_tags": "概念标签",
                "status": "状态",
                "buy_qty": "买入股数",
                "avg_buy_price": "买均价",
                "avg_sell_price": "卖均价",
                "net_pnl": "净盈亏(元)",
                "return_pct": "收益率(%)",
                "holding_days": "持有天",
                "entry_emotion_phase": "买入日情绪",
                "entry_emotion_score": "情绪分",
                "entry_amount_ratio": "大盘量能比",
                "entry_sector_rank": "板块热度排名",
                "entry_tier_label": "买入板型",
                "entry_bs_diagnosis": "自动买点画像",
                "exit_bs_diagnosis": "自动卖点画像",
                "post_exit_3d_max_pct": "卖后3日最高%",
                "strategy_tag": "策略标签",
                "mistake_tag": "失误标签",
            }
        ),
        use_container_width=True,
        hide_index=True,
        column_config=PINNED_STOCK_COLS,
    )

    trip_options = trips_df["id"].tolist()
    trip_label_map = {
        int(r["id"]): f"#{int(r['id'])} | {fmt_date(str(r['entry_date']))} {r['code']} {r['name']} ({r['net_pnl']:+.0f}元 / {r['entry_emotion_phase']})"
        for _, r in trips_df.iterrows()
    }
    sel_trip_id = st.selectbox("选择一笔回合查看 B/S K线并进行主观打标", options=trip_options, format_func=lambda i: trip_label_map[int(i)])
    sel_row = trips_df[trips_df["id"] == sel_trip_id].iloc[0]
    if sel_row.get("_concept_list"):
        st.caption(f"🏷️ **该股全部概念标签（可重叠）**：{'、'.join(sel_row['_concept_list'])}")
    _render_trade_kline_bs(sel_row, exec_df)

    strategy_presets = ["", "1进2接力", "2进3接力", "高标龙头", "冰点低吸", "首阴反包", "主线首板", "分歧转一致", "其他"]
    mistake_presets = ["", "无明显失误", "高潮追高", "逆情绪硬顶", "退潮未止损", "卖飞", "打板炸板", "仓位过重"]

    e1, e2, e3 = st.columns([1.0, 1.0, 1.5])
    cur_s = str(sel_row["strategy_tag"] or "")
    cur_m = str(sel_row["mistake_tag"] or "")
    if cur_s not in strategy_presets:
        strategy_presets.append(cur_s)
    if cur_m not in mistake_presets:
        mistake_presets.append(cur_m)

    new_strategy = e1.selectbox("策略模式标签", options=strategy_presets, index=strategy_presets.index(cur_s), key=f"stag_{sel_trip_id}")
    new_mistake = e2.selectbox("失误/教训标签", options=mistake_presets, index=mistake_presets.index(cur_m), key=f"mtag_{sel_trip_id}")
    new_note = e3.text_input("交易心得备注", value=str(sel_row["review_note"] or ""), key=f"rnote_{sel_trip_id}")
    if st.button("💾 保存交易标签", key=f"save_trip_{sel_trip_id}"):
        update_round_trip_tags(int(sel_trip_id), new_strategy, new_mistake, new_note)
        st.success("已保存该笔交易标签与复盘备注！")
        st.rerun()

    with st.expander(f"🧾 原始成交流水 ({len(exec_df)} 笔) 与流水清理"):
        st.caption("提示：如需重新匹配大盘情绪与板块热度归因，请前往 **「⚙️ 数据同步中心」→ 单步快捷维护**。")
        if st.button("🗑️ 清空全部交割单记录", help="仅清空交易流水与回合，不会影响行情复盘数据和复盘笔记"):
            clear_all_trades()
            st.warning("已清空全部交割单记录。")
            st.rerun()

        if not exec_df.empty:
            st.dataframe(
                exec_df[["id", "trade_date", "trade_time", "code", "name", "side", "price", "quantity", "amount", "commission", "stamp_duty", "source"]],
                use_container_width=True,
                hide_index=True,
            )
            del_id = st.number_input("输入要删除的原始流水 id", min_value=1, step=1, value=int(exec_df["id"].iloc[0]))
            if st.button("删除指定流水行"):
                delete_trade_execution(int(del_id))
                refresh_trade_round_trips()
                st.success(f"已删除流水 #{int(del_id)} 并重新撮合。")
                st.rerun()


def render_strategy_tab() -> None:
    """Render Tab 6: Python cross-sectional Strategy Lab (Make / Test / EOD Probe + Webhook)."""
    st.subheader("🧪 策略回测实验室与盘后信号探测 (Make → Test → Probe)")
    hist_stats = get_history_stats()
    if not hist_stats["exists"] or hist_stats["rebuilt_days"] < 5:
        st.warning(
            "策略回测需要全市场历史底座 (`data/history.duckdb`)。请前往 **「⚙️ 数据同步中心」** 勾选「全市场历史日线底座」完成拉取与情绪重建。"
        )
        return

    st.caption(
        f"🗄️ 回测底座就绪：**{hist_stats['stock_count']}** 只股票 / **{hist_stats['bar_count']:,}** 条日线 / "
        f"覆盖 **{fmt_date(hist_stats['min_date'])} ~ {fmt_date(hist_stats['max_date'])}**（{hist_stats['rebuilt_days']} 个交易日）"
    )

    strat_keys = list(STRATEGY_REGISTRY.keys())
    sel_key = st.selectbox(
        "选择策略模型（可在 `src/strategies.py` 扩展自定义 Python 策略）",
        options=strat_keys,
        format_func=lambda k: STRATEGY_REGISTRY[k].title,
        key="strat_select",
    )
    strategy = STRATEGY_REGISTRY[sel_key]
    st.info(strategy.description)

    # 1. Dynamic strategy parameters
    st.markdown("**1️⃣ 策略选股与情绪过滤参数**")
    params: dict = {}
    p_cols = st.columns(3)
    for idx, spec in enumerate(strategy.param_specs):
        col = p_cols[idx % 3]
        widget_key = f"sp_{strategy.name}_{spec.name}"
        if spec.kind == "bool":
            params[spec.name] = col.checkbox(spec.label, value=bool(spec.default), help=spec.help_text, key=widget_key)
        elif spec.kind == "int":
            params[spec.name] = col.number_input(
                spec.label,
                min_value=int(spec.min_val) if spec.min_val is not None else 0,
                max_value=int(spec.max_val) if spec.max_val is not None else 999,
                value=int(spec.default),
                step=int(spec.step or 1),
                help=spec.help_text,
                key=widget_key,
            )
        else:
            params[spec.name] = col.number_input(
                spec.label,
                min_value=float(spec.min_val) if spec.min_val is not None else 0.0,
                max_value=float(spec.max_val) if spec.max_val is not None else 999.0,
                value=float(spec.default),
                step=float(spec.step or 0.5),
                help=spec.help_text,
                key=widget_key,
            )

    # 2. Execution & A-share realism controls
    st.markdown("**2️⃣ A股交易约束与回测区间**")
    min_d_dt = pd.to_datetime(hist_stats["min_date"]).date()
    max_d_dt = pd.to_datetime(hist_stats["max_date"]).date()
    default_start_dt = max(min_d_dt, (pd.Timestamp(max_d_dt) - pd.Timedelta(days=365)).date())

    e1, e2, e3, e4 = st.columns(4)
    bt_start = e1.date_input("回测开始日期", value=default_start_dt, min_value=min_d_dt, max_value=max_d_dt, key="bt_start")
    bt_end = e2.date_input("回测结束日期", value=max_d_dt, min_value=min_d_dt, max_value=max_d_dt, key="bt_end")
    entry_mode = e3.selectbox(
        "买入时机",
        options=["next_open", "signal_close"],
        format_func=lambda m: "次日开盘买入 (零未来函数)" if m == "next_open" else "信号日收盘/打板买入",
        key="bt_entry_mode",
    )
    exit_mode = e4.selectbox(
        "卖出时机",
        options=["close", "open"],
        format_func=lambda m: "持有到期收盘卖出" if m == "close" else "持有到期开盘卖出",
        key="bt_exit_mode",
    )

    e5, e6, e7, e8 = st.columns(4)
    hold_days = e5.number_input("基础持有交易日 (T+N)", min_value=1, max_value=10, value=1, step=1, key="bt_hold_days")
    max_positions = e6.number_input("最大同时持仓只数", min_value=1, max_value=10, value=3, step=1, key="bt_max_pos")
    max_open_gap = e7.number_input("次日最大高开过滤(%)", min_value=-5.0, max_value=20.0, value=7.5, step=0.5, help="次日开盘模式跳过高开超过此幅度的标的（默认过滤一字板与极端高开）", key="bt_max_gap")
    keep_zt = e8.checkbox("涨停续持 / 断板卖出", value=True, help="收盘卖出模式下，若到期日涨停则继续持有直到断板", key="bt_keep_zt")

    act1, act2, act3 = st.columns([1.2, 1.2, 1.0])
    run_bt_clicked = act1.button("🚀 运行历史回测 (Test)", type="primary", use_container_width=True)
    run_probe_clicked = act2.button("📡 探测最新收盘信号 (EOD Probe)", use_container_width=True)
    probe_date_input = act3.text_input("探测日期(留空=最新)", value="", placeholder=hist_stats["max_date"], key="probe_date_in")

    if run_bt_clicked:
        cfg = BacktestConfig(
            start_date=bt_start.strftime("%Y%m%d"),
            end_date=bt_end.strftime("%Y%m%d"),
            max_positions=int(max_positions),
            entry_mode=entry_mode,
            exit_mode=exit_mode,
            hold_days=int(hold_days),
            keep_holding_if_zt=bool(keep_zt),
            max_open_gap_pct=float(max_open_gap),
        )
        with st.spinner(f"正在 DuckDB 3年全市场底座上回测 {strategy.title}..."):
            res = run_backtest(strategy, params, cfg)
            st.session_state["last_bt_result"] = res

    if run_probe_clicked:
        target_pd = probe_date_input.strip().replace("-", "") or None
        with st.spinner("正在执行盘后截面信号探测..."):
            p_td, p_mkt, p_df = run_eod_probe(strategy, params, trade_date=target_pd, top_n=15)
            if p_td:
                save_strategy_signals(p_td, strategy.name, p_df)
            st.session_state["last_probe_result"] = {
                "trade_date": p_td,
                "strategy_name": strategy.name,
                "strategy_title": strategy.title,
                "market_row": p_mkt,
                "signals": p_df,
            }

    # --- Display Backtest Results ---
    bt_res = st.session_state.get("last_bt_result")
    if bt_res is not None:
        st.divider()
        m = bt_res.metrics
        hdr_l, hdr_r = st.columns([3.0, 1.0])
        hdr_l.subheader(f"📊 回测报告：{bt_res.strategy_title} ({fmt_date(bt_res.config.start_date)} ~ {fmt_date(bt_res.config.end_date)})")
        if hdr_r.button("💾 保存本次回测记录", use_container_width=True):
            run_id = f"{bt_res.strategy_name}_{pd.Timestamp.now().strftime('%Y%m%d_%H%M%S')}"
            save_strategy_run(
                run_id=run_id,
                strategy_name=bt_res.strategy_name,
                params={**bt_res.params, "entry_mode": bt_res.config.entry_mode, "hold_days": bt_res.config.hold_days, "keep_zt": bt_res.config.keep_holding_if_zt},
                start_date=bt_res.config.start_date,
                end_date=bt_res.config.end_date,
                metrics=m,
                equity_curve=bt_res.equity_curve,
            )
            st.success(f"已保存回测记录 `{run_id}`")

        k1, k2, k3, k4, k5, k6 = st.columns(6)
        k1.metric("累计收益率", f"{m['total_return_pct']:+.2f}%", delta=f"期末 {m['final_equity']:,.0f}", delta_color="off")
        k2.metric("年化收益率", f"{m['annualized_return_pct']:+.2f}%", delta=f"夏普 {m['sharpe_ratio']:.2f}", delta_color="off")
        k3.metric("最大回撤", f"{m['max_drawdown_pct']:.2f}%")
        k4.metric("胜率", f"{m['win_rate']:.1f}%", delta=f"均幅 {m['avg_return_pct']:+.2f}%", delta_color="off")
        k5.metric("盈亏比 (PF)", f"{m['profit_factor']:.2f}")
        k6.metric("成交笔数", f"{m['trade_count']} 笔", delta=f"跳过不可买信号 {bt_res.skipped_signals}", delta_color="off")

        eq_df = bt_res.equity_curve
        if not eq_df.empty:
            eq_plot = eq_df.copy()
            eq_plot["date_lbl"] = eq_plot["trade_date"].apply(fmt_date)
            fig_eq = make_subplots(specs=[[{"secondary_y": True}]])
            fig_eq.add_trace(
                go.Scatter(x=eq_plot["date_lbl"], y=eq_plot["cum_return_pct"], name="累计收益率(%)", mode="lines", line=dict(color=RED, width=2.5)),
                secondary_y=False,
            )
            fig_eq.add_trace(
                go.Scatter(x=eq_plot["date_lbl"], y=eq_plot["drawdown_pct"], name="动态回撤(%)", mode="lines", fill="tozeroy", line=dict(color=GREEN, width=1.2), fillcolor="rgba(34,197,94,0.15)"),
                secondary_y=True,
            )
            apply_chart_layout(fig_eq, title="策略累计收益率与动态回撤曲线", height=320)
            fig_eq.update_yaxes(title_text="累计收益 %", secondary_y=False, zeroline=True, zerolinecolor="#475569")
            fig_eq.update_yaxes(title_text="回撤 %", secondary_y=True)
            st.plotly_chart(fig_eq, use_container_width=True)

        trades_df = bt_res.trades
        if not trades_df.empty:
            with st.expander(f"📋 回测逐笔成交明细 ({len(trades_df)} 笔)", expanded=False):
                t_show = _attach_concept_tags(trades_df, max_tags=4)
                t_show["信号日"] = t_show["signal_date"].apply(fmt_date)
                t_show["买入日"] = t_show["entry_date"].apply(fmt_date)
                t_show["卖出日"] = t_show["exit_date"].apply(fmt_date)
                st.dataframe(
                    t_show[
                        ["code", "name", "concept_tags", "信号日", "买入日", "卖出日", "entry_price", "exit_price", "holding_days", "net_pnl", "return_pct", "entry_emotion_phase", "entry_sector_rank", "reason"]
                    ].rename(
                        columns={
                            "code": "代码",
                            "name": "名称",
                            "concept_tags": "概念标签",
                            "entry_price": "买价",
                            "exit_price": "卖价",
                            "holding_days": "持有天",
                            "net_pnl": "净盈亏(元)",
                            "return_pct": "收益率(%)",
                            "entry_emotion_phase": "信号日情绪",
                            "entry_sector_rank": "板块排名",
                            "reason": "触发理由",
                        }
                    ),
                    use_container_width=True,
                    hide_index=True,
                    column_config=PINNED_STOCK_COLS,
                )

    # --- Display EOD Probe & Optional Webhook ---
    probe_res = st.session_state.get("last_probe_result")
    if probe_res is not None:
        st.divider()
        p_td = probe_res["trade_date"]
        p_mkt = probe_res["market_row"]
        p_df = probe_res["signals"]
        st.subheader(f"📡 盘后信号探测结果：{fmt_date(p_td)} · {probe_res['strategy_title']}")
        if p_mkt:
            st.caption(
                f"当日大盘情绪：{p_mkt.get('emotion_phase', '')}（评分 {float(p_mkt.get('emotion_score') or 0):.1f}） | "
                f"涨停 {int(p_mkt.get('zt_count') or 0)} 家 | 跌停 {int(p_mkt.get('dt_count') or 0)} 家 | 炸板率 {float(p_mkt.get('zb_rate') or 0):.1f}%"
            )
        if p_df.empty:
            st.info("该交易日未触发符合策略参数的候选标的。")
        else:
            p_view = _attach_concept_tags(p_df, max_tags=5)
            p_view["成交(亿)"] = (pd.to_numeric(p_view["amount"], errors="coerce") / 1e8).round(2)
            st.dataframe(
                p_view[
                    ["code", "name", "industry", "concept_tags", "rank_by_zt", "lianban_count", "close", "pct_chg", "turnover", "成交(亿)", "score", "reason"]
                ].rename(
                    columns={
                        "code": "代码",
                        "name": "名称",
                        "industry": "行业",
                        "concept_tags": "概念标签",
                        "rank_by_zt": "板块排名",
                        "lianban_count": "连板",
                        "close": "收盘价",
                        "pct_chg": "涨幅(%)",
                        "turnover": "换手(%)",
                        "score": "综合分",
                        "reason": "命中理由",
                    }
                ),
                use_container_width=True,
                hide_index=True,
                column_config=PINNED_STOCK_COLS,
            )

        md_msg = format_probe_markdown(p_td, probe_res["strategy_title"], p_mkt, p_df)
        with st.expander("📤 可选：Webhook 机器人推送（飞书 / 企业微信 / 钉钉）", expanded=False):
            st.code(md_msg, language="markdown")
            w1, w2 = st.columns([2.5, 1.0])
            webhook_url = w1.text_input("机器人 Webhook URL", value="", placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/...", key="probe_webhook_url")
            if w2.button("📨 发送测试推送", use_container_width=True):
                ok, info = send_webhook_notification(
                    webhook_url,
                    title=f"{fmt_date(p_td)} {probe_res['strategy_title']}",
                    markdown_body=md_msg,
                )
                if ok:
                    save_strategy_signals(p_td, probe_res["strategy_name"], p_df, notified=1)
                    st.success(info)
                else:
                    st.error(info)

    # --- Saved Runs History ---
    saved_runs = load_strategy_runs(limit=20)
    if not saved_runs.empty:
        st.divider()
        with st.expander(f"🗂️ 已保存回测记录对比 ({len(saved_runs)} 条)", expanded=False):
            st.dataframe(
                saved_runs.rename(
                    columns={
                        "run_id": "记录ID",
                        "strategy_name": "策略名",
                        "start_date": "开始日",
                        "end_date": "结束日",
                        "total_return_pct": "总收益%",
                        "win_rate": "胜率%",
                        "profit_factor": "盈亏比",
                        "max_drawdown_pct": "最大回撤%",
                        "trade_count": "笔数",
                        "created_at": "保存时间",
                    }
                ),
                use_container_width=True,
                hide_index=True,
            )


def main() -> None:
    synced_dates = list_synced_dates()
    selected_date, bypass_proxy = render_sidebar(synced_dates)

    if not selected_date:
        st.title("📈 A股短线连板接力复盘台")
        st.info(
            "👋 欢迎使用！你可以点击左侧边栏 **「🚀 一键盘后快捷同步」**，或在下方 **「⚙️ 数据同步中心」** 一站式初始化盘后数据、历史日线与现代概念多标签。"
        )
        t_sync, t_a, t_b, t_c = st.tabs(
            ["⚙️ 数据同步中心", "💼 交割单与交易归因", "🧪 策略回测与信号探测", "🐉 主线题材与龙头雷达"]
        )
        with t_sync:
            render_sync_center_tab(None, bypass_proxy)
        with t_a:
            render_trades_tab()
        with t_b:
            render_strategy_tab()
        with t_c:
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

    tab1, tab2, tab3, tab4, tab5, tab6, tab7, tab8 = st.tabs(
        [
            "🔥 连板梯队与接力台",
            "🌡️ 情绪周期与冰点监控",
            "🧭 题材梯队与轮动",
            "📝 每日复盘笔记",
            "💼 交割单与交易归因",
            "🧪 策略回测与信号探测",
            "🐉 主线题材与龙头雷达",
            "⚙️ 数据同步中心",
        ]
    )
    with tab1:
        render_relay_tab(day_data)
    with tab2:
        render_emotion_tab(history_df)
    with tab3:
        render_theme_tab(selected_date, day_data)
    with tab4:
        render_journal_tab(selected_date, day_data)
    with tab5:
        render_trades_tab()
    with tab6:
        render_strategy_tab()
    with tab7:
        render_dragon_radar_tab()
    with tab8:
        render_sync_center_tab(selected_date, bypass_proxy)


def render_dragon_radar_tab() -> None:
    """Render Tab 7: Concept Theme Wave State Machine, Top-3 Dragon Evidence & Pruned 5m VWAP Comparison."""
    import json
    import numpy as np

    st.subheader("🐉 主线概念波段与龙头辨识度雷达（含剪枝 5 分钟 VWAP 对比）")
    d_stats = get_dragon_stats()
    if d_stats["active_concepts"] > 0:
        st.caption(
            f"🧩 有效概念板块 **{d_stats['active_concepts']}** 个（共扫描 {d_stats['concepts']} 个） | "
            f"主线波段 **{d_stats['waves']}** 个（3日确认 **{d_stats['sustained_waves']}** 个） | "
            f"剪枝核心候选 **{d_stats['candidates']:,}** 条 | "
            f"已缓存剪枝 5m 分歧日 **{d_stats['bars_5m_pairs']}** 组 · "
            "增量打标/剪枝5m同步/波段重算已统一整合至 **「⚙️ 数据同步中心」**"
        )
    else:
        st.info(
            "尚未同步概念板块映射。请前往 **「⚙️ 数据同步中心」** 勾选「F10 现代概念多标签增量打标」与「剪枝 5 分钟 VWAP」一键完成同步。"
        )

    with st.expander("📌 自定义 / 导入开盘啦精选题材库（粘贴股票名或代码即可永久入库）", expanded=False):
        import re as _re

        ct_l, ct_r = st.columns([1.15, 1.0])
        with ct_l:
            custom_name = st.text_input("题材名称", placeholder="如：开盘啦·华为昇腾", key="ct_name_in")
            custom_raw = st.text_area(
                "成分股列表（支持中文简称或 6 位代码，用空格/逗号/顿号/换行分隔）",
                placeholder="华胜天成 常山北明 拓维信息 神州信息 润和软件 软通动力 烽火通信...",
                height=110,
                key="ct_raw_in",
            )
            if st.button("💾 保存自定义题材并重算波段", type="primary", key="ct_save_btn"):
                tokens = [t for t in _re.split(r"[\s,，、;；|]+", custom_raw.strip()) if t]
                try:
                    c_code, matched, unmatched = save_custom_theme(custom_name, tokens)
                    rebuild_concept_daily()
                    build_theme_waves_and_dragons()
                    msg = f"已保存 **{custom_name}**（`{c_code}`，成功匹配 {len(matched)} 只股票）并重算波段。"
                    if unmatched:
                        msg += f" 未识别 {len(unmatched)} 项：{', '.join(unmatched[:8])}"
                    st.success(msg)
                    st.rerun()
                except Exception as exc:
                    st.error(f"保存失败: {exc}")
        with ct_r:
            ct_df = load_custom_themes()
            if ct_df.empty:
                st.caption("暂无自定义精选题材。你可以随时把开盘啦/同花顺里的主线核心股粘贴到左侧入库，永远不会被自动同步覆盖。")
            else:
                st.dataframe(
                    ct_df.rename(
                        columns={
                            "concept_code": "编号",
                            "concept_name": "自定义题材",
                            "member_count": "成分数",
                            "sample_members": "成分股",
                            "updated_at": "更新时间",
                        }
                    ),
                    use_container_width=True,
                    hide_index=True,
                )
                del_cc = st.selectbox(
                    "选择要删除的自定义题材",
                    options=ct_df["concept_code"].tolist(),
                    format_func=lambda x: ct_df[ct_df["concept_code"] == x]["concept_name"].iloc[0],
                    key="ct_del_sel",
                )
                if st.button("🗑️ 删除所选自定义题材", key="ct_del_btn"):
                    delete_custom_theme(del_cc)
                    rebuild_concept_daily()
                    build_theme_waves_and_dragons()
                    st.warning("已删除并重算波段。")
                    st.rerun()

    if d_stats["waves"] == 0:
        return

    f1, f2, f3 = st.columns([1.0, 1.0, 1.2])
    only_sustained = f1.checkbox("仅看 3 日持续性确认波段", value=True, key="dr_only_sus")
    only_resonance = f2.checkbox("仅看 20cm+10cm 共振启动", value=False, key="dr_only_res")
    wave_limit = f3.slider("展示最近波段数", min_value=10, max_value=120, value=40, step=10, key="dr_w_lim")

    waves_df = load_theme_waves(sustained_only=only_sustained, limit=int(wave_limit))
    if only_resonance and not waves_df.empty:
        waves_df = waves_df[waves_df["has_launch_resonance"] == 1]

    if waves_df.empty:
        st.info("当前筛选条件下暂无匹配波段，请放宽筛选条件。")
        return

    w_show = waves_df.copy()
    w_show["启动日"] = w_show["launch_date"].apply(fmt_date)
    w_show["最新/结束日"] = w_show["end_date"].apply(fmt_date)
    w_show["20+10共振"] = w_show["has_launch_resonance"].apply(lambda v: "✅ 是" if int(v) == 1 else "-")
    w_show["3日确认"] = w_show["sustained_3d"].apply(lambda v: "✅ 持续" if int(v) == 1 else "观察")
    w_show["分歧日数"] = w_show["divergence_dates_json"].apply(
        lambda x: len(json.loads(x)) if isinstance(x, str) and x else 0
    )

    st.markdown("**1️⃣ 活跃与历史主线概念波段榜**")
    st.dataframe(
        w_show[
            [
                "concept_name",
                "status",
                "启动日",
                "最新/结束日",
                "duration_days",
                "3日确认",
                "20+10共振",
                "launch_score",
                "peak_zt_count",
                "peak_max_height",
                "分歧日数",
            ]
        ].rename(
            columns={
                "concept_name": "概念题材",
                "status": "状态",
                "duration_days": "持续天",
                "launch_score": "启动分",
                "peak_zt_count": "峰值涨停",
                "peak_max_height": "最高连板",
            }
        ),
        use_container_width=True,
        hide_index=True,
    )

    st.divider()
    st.markdown("**2️⃣ 波段核心龙头证据评分卡 & 分歧日 5 分钟分时对比**")
    wave_ids = waves_df["wave_id"].tolist()
    wave_lbls = {
        str(r["wave_id"]): (
            f"{r['concept_name']} | 启动 {fmt_date(str(r['launch_date']))} → {fmt_date(str(r['end_date']))} "
            f"({r['status']} / 最高{int(r['peak_max_height'])}板{' / 20+10共振' if int(r['has_launch_resonance'])==1 else ''})"
        )
        for _, r in waves_df.iterrows()
    }
    sel_wave_id = st.selectbox("选择要解剖的主线题材波段", options=wave_ids, format_func=lambda x: wave_lbls[str(x)], key="dr_sel_wave")
    cand_all = load_dragon_candidates_for_wave(sel_wave_id)
    if cand_all.empty:
        st.info("该波段暂无剪枝候选记录（需运行到波段第 2 天及以上）。")
        return

    avail_dates = sorted(cand_all["trade_date"].astype(str).unique().tolist(), reverse=True)
    div_date_set = set(cand_all[cand_all["is_divergence_day"] == 1]["trade_date"].astype(str).tolist())
    sel_day = st.selectbox(
        "选择波段内交易日（优先选带 ⚡ 分歧日 标记的日期检验谁更有主动性）",
        options=avail_dates,
        format_func=lambda d: f"{fmt_date(d)} {'⚡ 分歧日' if d in div_date_set else '· 发酵/延续日'}",
        key="dr_sel_day",
    )

    day_cands = cand_all[cand_all["trade_date"].astype(str) == sel_day].sort_values(
        ["total_dragon_score", "gain_rank_in_theme"], ascending=[False, True]
    )
    c_view = _attach_concept_tags(day_cands, max_tags=5)
    c_view["站稳均价线"] = c_view["close_above_vwap"].apply(lambda v: "✅ 是" if pd.notna(v) and int(v) == 1 else ("❌ 否" if pd.notna(v) else "-"))
    c_view["均价线占比%"] = c_view["above_vwap_ratio"].apply(lambda v: round(float(v) * 100.0, 1) if pd.notna(v) else None)
    st.dataframe(
        c_view[
            [
                "code",
                "name",
                "concept_tags",
                "gain_rank_in_theme",
                "cum_ret_since_launch",
                "lianban_count",
                "daily_initiative_score",
                "intraday_5m_score",
                "total_dragon_score",
                "站稳均价线",
                "均价线占比%",
                "first_mover_rank",
                "evidence_tags",
            ]
        ].rename(
            columns={
                "code": "代码",
                "name": "名称",
                "concept_tags": "全部概念标签",
                "gain_rank_in_theme": "波段涨幅排名",
                "cum_ret_since_launch": "启动后累计涨幅%",
                "lianban_count": "连板",
                "daily_initiative_score": "日线分(60)",
                "intraday_5m_score": "5m主动分(40)",
                "total_dragon_score": "龙头总分",
                "first_mover_rank": "率先拉起排名",
                "evidence_tags": "龙头辨识度证据",
            }
        ),
        use_container_width=True,
        hide_index=True,
        column_config=PINNED_STOCK_COLS,
    )

    # 3. 5-Minute Intraday Normalized Comparison + Single-Stock VWAP Chart
    peer_codes = day_cands["code"].astype(str).tolist()
    code_to_name = dict(zip(day_cands["code"].astype(str), day_cands["name"].astype(str)))
    bars_5m = load_bars_5m(peer_codes, sel_day)
    if bars_5m.empty:
        st.caption("💡 该日期尚未缓存 5 分钟 K 线。请前往 **「⚙️ 数据同步中心」** 勾选「剪枝 5 分钟 VWAP」同步，即可解锁分时均价线与率先拉起对比图。")
        return

    # Load preclose from daily_bars to normalize intraday % cleanly
    pre_map: dict[str, float] = {}
    for c in peer_codes:
        kl = load_stock_kline(c, start_date=sel_day, end_date=sel_day)
        if not kl.empty and pd.notna(kl["preclose"].iloc[0]):
            pre_map[c] = float(kl["preclose"].iloc[0])

    c_left, c_right = st.columns([1.2, 1.0])
    with c_left:
        fig_cmp = go.Figure()
        palette = [RED, ORANGE, CYAN, "#a855f7", GREEN]
        for idx, c in enumerate(peer_codes):
            sub_5m = bars_5m[bars_5m["code"].astype(str) == c].sort_values("bar_time")
            if sub_5m.empty:
                continue
            pre = pre_map.get(c) or float(sub_5m["open"].iloc[0] or 1.0)
            pct_series = ((sub_5m["close"].astype(float) - pre) / pre * 100.0).round(2)
            fig_cmp.add_trace(
                go.Scatter(
                    x=sub_5m["bar_time"],
                    y=pct_series,
                    mode="lines",
                    name=f"{code_to_name.get(c, c)} ({c})",
                    line=dict(color=palette[idx % len(palette)], width=2.2),
                )
            )
        apply_chart_layout(
            fig_cmp,
            title=f"{fmt_date(sel_day)} 核心候选 5 分钟分时涨幅横向对比（看谁最先拉起带动）",
            height=340,
            xaxis=dict(type="category"),
        )
        fig_cmp.update_yaxes(title_text="日内涨幅 %", zeroline=True, zerolinecolor="#475569")
        st.plotly_chart(fig_cmp, use_container_width=True)

    with c_right:
        sel_peer = st.selectbox(
            "选择单只核心股查看「5分钟价格 vs 分时均价线 (VWAP)」",
            options=peer_codes,
            format_func=lambda c: f"{c} {code_to_name.get(c, '')}",
            key="dr_sel_peer_5m",
        )
        g5 = bars_5m[bars_5m["code"].astype(str) == sel_peer].sort_values("bar_time").copy()
        if not g5.empty:
            cum_a = pd.to_numeric(g5["amount"], errors="coerce").fillna(0.0).cumsum()
            cum_v = pd.to_numeric(g5["volume"], errors="coerce").fillna(0.0).cumsum()
            g5["vwap"] = np.where(cum_v > 0, cum_a / cum_v, g5["close"])
            fig_v = go.Figure()
            fig_v.add_trace(go.Scatter(x=g5["bar_time"], y=g5["close"], name="5m收盘价", mode="lines", line=dict(color=RED, width=2.2)))
            fig_v.add_trace(go.Scatter(x=g5["bar_time"], y=g5["vwap"], name="分时均价线 (VWAP)", mode="lines", line=dict(color="#facc15", width=2.0, dash="dash")))
            apply_chart_layout(
                fig_v,
                title=f"{sel_peer} {code_to_name.get(sel_peer, '')} 分时均价线承接检验",
                height=300,
                xaxis=dict(type="category"),
            )
            fig_v.update_yaxes(title_text="价格")
            st.plotly_chart(fig_v, use_container_width=True)


_SYNC_PRESETS: dict[str, dict] = {
    "daily_eod": {
        "label": "⚡ 每日盘后标准同步 (15:35后 · ~10秒)",
        "desc": "拉取今日涨跌停池+指数，给近15天新涨停股/交割单股增量打 F10 现代多标签，重算波段并刷新交割单归因。",
        "sync_eod": True,
        "eod_days": 1,
        "eod_force": True,
        "history_mode": "none",
        "history_years": 3,
        "sync_concepts": True,
        "concept_lookback_days": 15,
        "concept_force": False,
        "rebuild_waves": True,
        "sync_5m": False,
        "days_5m": 30,
        "refresh_trades": True,
    },
    "evening_full": {
        "label": "🌙 晚间全量增量同步 (17:30后 · 断点续传)",
        "desc": "Baostock 收盘日线就绪后，补齐近3天盘后池、全市场日线断点增量+3年大盘情绪重建、近30天 F10 多标签、近30天剪枝5分钟VWAP 与交割单归因。",
        "sync_eod": True,
        "eod_days": 3,
        "eod_force": False,
        "history_mode": "full_market",
        "history_years": 3,
        "sync_concepts": True,
        "concept_lookback_days": 30,
        "concept_force": False,
        "rebuild_waves": True,
        "sync_5m": True,
        "days_5m": 30,
        "refresh_trades": True,
    },
    "backfill_deep": {
        "label": "📥 深度回溯 / 补全历史 (含交割单K线与90天剪枝5m)",
        "desc": "回溯近10天盘后池、补齐交割单个股3年K线、近90天活跃涨停股 F10 多标签与近90天分歧日剪枝5分钟VWAP。",
        "sync_eod": True,
        "eod_days": 10,
        "eod_force": False,
        "history_mode": "trades_only",
        "history_years": 3,
        "sync_concepts": True,
        "concept_lookback_days": 90,
        "concept_force": False,
        "rebuild_waves": True,
        "sync_5m": True,
        "days_5m": 90,
        "refresh_trades": True,
    },
    "custom": {
        "label": "🛠️ 自定义勾选步骤",
        "desc": "自由组合下方 5 个同步阶段与参数，按需执行。",
    },
}


def _apply_sync_preset() -> None:
    """Sync widget session_state values whenever user selects a new preset in Tab 8."""
    preset_key = st.session_state.get("sc_preset", "daily_eod")
    cfg = _SYNC_PRESETS.get(preset_key)
    if not cfg or preset_key == "custom":
        return
    for field in (
        "sync_eod",
        "eod_days",
        "eod_force",
        "history_mode",
        "history_years",
        "sync_concepts",
        "concept_lookback_days",
        "concept_force",
        "rebuild_waves",
        "sync_5m",
        "days_5m",
        "refresh_trades",
    ):
        st.session_state[f"sc_{field}"] = cfg[field]


def render_sync_center_tab(selected_date: str | None, bypass_proxy: bool) -> None:
    """Render Tab 8: Unified Frontend Data Sync Center replacing scattered buttons & manual .bat launches."""
    st.subheader("⚙️ 统一数据同步中心")
    st.caption(
        "将「盘后涨跌停池、Baostock 历史日线、F10 多标签概念、主线波段与剪枝 5 分钟 VWAP、交割单归因」整合为一个前端入口；所有阶段均支持断点续传，底层行情数据只存一份、多概念标签自由重叠。"
    )

    # 1. Local database health dashboard
    synced_dates = list_synced_dates()
    hist_stats = get_history_stats()
    d_stats = get_dragon_stats()
    f10_stats = load_f10_stats()

    m1, m2, m3, m4, m5, m6 = st.columns(6)
    m1.metric(
        "盘后复盘库",
        f"{len(synced_dates)} 天",
        delta=f"最新 {fmt_date(synced_dates[0])}" if synced_dates else "待初始化",
        delta_color="off",
    )
    m2.metric(
        "历史日线底座",
        f"{hist_stats['stock_count']} 股",
        delta=f"{hist_stats['bar_count']:,} 条日线" if hist_stats["bar_count"] else "待拉取",
        delta_color="off",
    )
    m3.metric(
        "3年大盘情绪",
        f"{hist_stats['rebuilt_days']} 天",
        delta=f"至 {fmt_date(hist_stats['max_date'])}" if hist_stats["max_date"] else "-",
        delta_color="off",
    )
    m4.metric(
        "F10 多标签覆盖",
        f"{f10_stats['f10_stocks']} 股",
        delta=f"有效概念 {d_stats['active_concepts']} 个",
        delta_color="off",
    )
    m5.metric(
        "自定义精选题材",
        f"{f10_stats['custom_themes']} 个",
        delta=f"3日确认波段 {d_stats['sustained_waves']} 个",
        delta_color="off",
    )
    m6.metric(
        "剪枝5m分歧日",
        f"{d_stats['bars_5m_pairs']} 组",
        delta=f"龙头记录 {d_stats['candidates']:,} 条",
        delta_color="off",
    )

    st.divider()

    # Initialize preset state once
    if "sc_initialized" not in st.session_state:
        st.session_state["sc_preset"] = "daily_eod"
        _apply_sync_preset()
        st.session_state["sc_initialized"] = True

    st.markdown("### 1️⃣ 统一同步流水线编排")
    preset_key = st.radio(
        "快捷场景预设（选择后会自动勾选下方对应步骤，仍可随时微调参数）",
        options=list(_SYNC_PRESETS.keys()),
        format_func=lambda k: _SYNC_PRESETS[k]["label"],
        horizontal=True,
        key="sc_preset",
        on_change=_apply_sync_preset,
    )
    st.caption(f"📋 {_SYNC_PRESETS[preset_key]['desc']} | 当前网络模式：**{'直连 (绕过代理)' if bypass_proxy else '跟随系统代理'}**（可在左侧边栏切换）")

    # 5 modular stage cards arranged in 2 neat rows
    r1_c1, r1_c2, r1_c3 = st.columns(3)
    with r1_c1:
        with st.container(border=True):
            sync_eod = st.checkbox("① 盘后涨跌停池与指数 (market.db)", key="sc_sync_eod")
            eod_days = st.slider(
                "回溯交易日数",
                min_value=1,
                max_value=20,
                step=1,
                key="sc_eod_days",
                disabled=not sync_eod,
            )
            eod_force = st.checkbox(
                "强制覆盖重抓已有交易日",
                key="sc_eod_force",
                disabled=not sync_eod,
            )

    with r1_c2:
        with st.container(border=True):
            history_mode = st.selectbox(
                "② Baostock 历史日线底座 (DuckDB)",
                options=["none", "trades_only", "full_market"],
                format_func=lambda m: {
                    "none": "跳过（不拉取日线）",
                    "trades_only": "仅补齐交割单个股K线 (快·几秒)",
                    "full_market": "全市场断点增量 + 3年情绪重建 (17:30后)",
                }[m],
                key="sc_history_mode",
            )
            history_years = st.number_input(
                "历史回溯年数",
                min_value=1,
                max_value=5,
                step=1,
                key="sc_history_years",
                disabled=(history_mode == "none"),
            )
            if history_mode == "full_market":
                st.caption("⏱️ 已有底座时自动按断点增量更新；首次全量约需 15–25 分钟。")

    with r1_c3:
        with st.container(border=True):
            sync_concepts = st.checkbox("③ F10 现代概念多标签增量 (零限流)", key="sc_sync_concepts")
            concept_lookback_days = st.slider(
                "扫描活跃涨停股窗口 (天)",
                min_value=5,
                max_value=180,
                step=5,
                key="sc_concept_lookback_days",
                disabled=not sync_concepts,
            )
            concept_force = st.checkbox(
                "忽略缓存强制重打标签",
                key="sc_concept_force",
                disabled=not sync_concepts,
                help="正常增量自动跳过已打标股票（秒级完成）；仅需更新老股票新增概念时勾选。",
            )

    r2_c1, r2_c2 = st.columns([1.4, 1.0])
    with r2_c1:
        with st.container(border=True):
            w_l, w_r = st.columns(2)
            rebuild_waves = w_l.checkbox("④-A 重算概念波段与 Top-3 龙头评分", key="sc_rebuild_waves")
            sync_5m = w_r.checkbox("④-B 剪枝拉取分歧日 5 分钟 VWAP", key="sc_sync_5m")
            days_5m = st.slider(
                "剪枝 5 分钟分歧日回溯窗口 (交易日)",
                min_value=10,
                max_value=180,
                step=10,
                key="sc_days_5m",
                disabled=not sync_5m,
            )

    with r2_c2:
        with st.container(border=True):
            refresh_trades = st.checkbox("⑤ 刷新交割单大盘情绪/板块/K线归因", key="sc_refresh_trades")
            st.caption("结合最新盘后池与 DuckDB 历史日线，自动更新交割单买入日情绪分、板块排名、B/S 诊断与卖后 3 日走势。")

    any_selected = bool(
        sync_eod or (history_mode != "none") or sync_concepts or rebuild_waves or sync_5m or refresh_trades
    )
    if st.button(
        "🚀 执行勾选的同步流程",
        type="primary",
        use_container_width=True,
        disabled=not any_selected,
        key="btn_run_unified_pipeline",
    ):
        opts = PipelineOptions(
            sync_eod=bool(sync_eod),
            eod_days=int(eod_days),
            eod_force=bool(eod_force),
            history_mode=str(history_mode),
            history_years=int(history_years),
            sync_concepts=bool(sync_concepts),
            concept_lookback_days=int(concept_lookback_days),
            concept_force=bool(concept_force),
            rebuild_waves=bool(rebuild_waves),
            sync_5m=bool(sync_5m),
            days_5m=int(days_5m),
            refresh_trades=bool(refresh_trades),
        )
        prog = st.progress(0.0, text="正在准备执行同步流水线...")
        with st.status("🚀 正在顺序执行勾选的同步阶段...", expanded=True) as status_box:
            last_stage_logged = [""]

            def _ui_cb(stage: str, pct: float, msg: str) -> None:
                prog.progress(pct, text=f"{stage} — {msg}")
                if stage != last_stage_logged[0]:
                    status_box.write(f"**{stage}**：{msg}")
                    last_stage_logged[0] = stage

            rep = run_unified_sync_pipeline(opts, bypass_proxy=bypass_proxy, status_cb=_ui_cb)
            prog.progress(1.0, text="流水线执行完毕")
            status_box.update(
                label="✅ 统一同步流水线执行完毕" if rep.all_ok else "⚠️ 同步完成（部分阶段出现异常）",
                state="complete" if rep.all_ok else "error",
            )
        st.session_state["last_sync_report"] = rep
        st.rerun()

    # Show persistent last run report after st.rerun()
    last_rep: PipelineReport | None = st.session_state.get("last_sync_report")
    if last_rep is not None and last_rep.steps:
        with st.container(border=True):
            st.markdown("**📋 最近一次同步执行结果**")
            for step in last_rep.steps:
                icon = "✅" if step.ok else "❌"
                st.markdown(f"- {icon} **{step.stage}**：{step.summary}")
            if last_rep.warnings:
                with st.expander(f"⚠️ 详细提示/警告 ({len(last_rep.warnings)} 条)", expanded=False):
                    for w in last_rep.warnings[:15]:
                        st.write(f"- {w}")

    st.divider()
    st.markdown("### 2️⃣ 单步精准维护（本地重算 / 刷新单日）")
    b1, b2, b3, b4 = st.columns(4)
    with b1:
        if st.button(
            f"♻️ 强制刷新当前日 ({fmt_date(selected_date) if selected_date else '无'})",
            use_container_width=True,
            disabled=not selected_date,
        ):
            with st.spinner(f"重新抓取 {fmt_date(str(selected_date))} 收盘数据..."):
                res = sync_trade_dates([str(selected_date)], force=True, bypass_proxy=bypass_proxy)
                for w in res.warnings:
                    st.warning(w)
            st.success(f"已刷新 {fmt_date(str(selected_date))}。")
            st.rerun()
    with b2:
        if st.button(
            "📐 仅重算3年大盘情绪",
            use_container_width=True,
            disabled=hist_stats["bar_count"] == 0,
            help="纯本地 DuckDB 计算，无需联网",
        ):
            with st.spinner("正在重建全市场历史情绪与行业热度..."):
                days_cnt = rebuild_historical_emotion()
            st.success(f"已重算 {days_cnt} 个交易日的大盘情绪。")
            st.rerun()
    with b3:
        if st.button(
            "🐉 仅重算波段与龙头评分",
            use_container_width=True,
            disabled=d_stats["active_concepts"] == 0,
            help="纯本地 DuckDB 计算，无需联网",
        ):
            with st.spinner("正在重建概念日度热度、主线波段与龙头辨识度..."):
                rebuild_concept_daily()
                w_cnt, c_cnt = build_theme_waves_and_dragons()
            st.success(f"重建完成：{w_cnt} 个波段 / {c_cnt:,} 条剪枝龙头记录。")
            st.rerun()
    with b4:
        if st.button(
            "💼 仅刷新交割单归因",
            use_container_width=True,
            help="结合当前已同步行情重新撮合交割单并回填情绪、板块排名与K线诊断",
        ):
            with st.spinner("正在刷新交割单归因..."):
                cnt = refresh_trade_round_trips()
            st.success(f"已刷新 {cnt} 笔交易回合归因。")
            st.rerun()

    with st.expander("🤖 自动化脚本说明（可选：配合 Windows 任务计划程序定时运行）", expanded=False):
        st.markdown(
            """
            日常交互复盘已全部整合到本页面的 **统一数据同步中心**，无需再手动切换多个窗口运行脚本。
            如果你希望每天收盘后自动无人值守静默同步，项目根目录仍保留以下 CLI 入口供 Windows 任务计划程序调用：
            - `sync_history.bat`（`python -m src.history_sync`）：断点续传全市场日线并重建 3 年情绪
            - `sync_concepts.bat`（`python -m src.concept_sync`）：F10 现代概念多标签增量打标
            - `sync_5m_pruned.bat`（`python -m src.theme_engine`）：核心主线分歧日剪枝 5 分钟线同步
            """
        )


if __name__ == "__main__":
    main()
