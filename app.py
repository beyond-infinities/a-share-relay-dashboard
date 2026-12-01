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
    list_synced_dates,
    load_daily_summaries,
    load_day_data,
    load_recent_zt_industries,
    update_daily_note,
)
from src.sync import sync_latest_n_days, sync_trade_dates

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


def render_sidebar(synced_dates: list[str]) -> tuple[str | None, bool]:
    """Render sidebar sync controls and date selector."""
    with st.sidebar:
        st.title("📊 盘后复盘控制台")
        st.caption("个人本地A股短线情绪与连板接力分析")

        bypass_proxy = st.checkbox(
            "直连模式 (绕过系统代理)",
            value=True,
            help="默认绕过本地代理直连东财/新浪国内接口；如你的网络必须走代理请取消勾选。",
        )

        st.subheader("数据同步 (15:30后)")
        col_a, col_b = st.columns(2)
        with col_a:
            if st.button("🔄 同步最新", use_container_width=True, type="primary"):
                with st.spinner("正在拉取最新收盘数据..."):
                    try:
                        res = sync_latest_n_days(days=1, force=True, bypass_proxy=bypass_proxy)
                        if res.synced_dates:
                            st.success(f"已更新: {', '.join(fmt_date(d) for d in res.synced_dates)}")
                        else:
                            st.info("暂无新数据可更新")
                        for w in res.warnings:
                            st.warning(w)
                        st.rerun()
                    except Exception as exc:
                        st.error(f"同步失败: {exc}")
        with col_b:
            force_refresh = st.checkbox("覆盖重抓", value=False, help="强制重新抓取已存在的交易日")

        backfill_days = st.slider("回溯同步交易日数", min_value=3, max_value=20, value=10, step=1)
        if st.button(f"📥 回溯同步近 {backfill_days} 个交易日", use_container_width=True):
            progress_bar = st.progress(0.0, text="准备获取交易日历...")
            try:
                def _on_progress(idx: int, total: int, td: str) -> None:
                    progress_bar.progress(idx / max(total, 1), text=f"同步 {fmt_date(td)} ({idx}/{total})...")

                res = sync_latest_n_days(
                    days=backfill_days,
                    force=force_refresh,
                    bypass_proxy=bypass_proxy,
                    progress_cb=_on_progress,
                )
                progress_bar.empty()
                if res.synced_dates:
                    st.success(f"成功同步 {len(res.synced_dates)} 天，跳过 {len(res.skipped_dates)} 天")
                else:
                    st.info(f"所选 {len(res.skipped_dates)} 个交易日均已在库中")
                for w in res.warnings[:5]:
                    st.warning(w)
                st.rerun()
            except Exception as exc:
                progress_bar.empty()
                st.error(f"批量同步失败: {exc}")

        st.divider()
        selected_date: str | None = None
        if synced_dates:
            selected_date = st.selectbox(
                "选择复盘日期",
                options=synced_dates,
                format_func=fmt_date,
                index=0,
            )
            if st.button("♻️ 刷新当前日数据", use_container_width=True):
                with st.spinner(f"重新抓取 {fmt_date(selected_date)} ..."):
                    res = sync_trade_dates([selected_date], force=True, bypass_proxy=bypass_proxy)
                    for w in res.warnings:
                        st.warning(w)
                st.rerun()
            st.caption(f"本地已入库：**{len(synced_dates)}** 个交易日")
        else:
            st.info("本地数据库暂无数据，请先点击上方同步按钮。")

        st.caption(f"数据库: `{DEFAULT_DB_PATH.name}`")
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

    zt_df = enrich_zt_pool(zt_raw)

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
        f1, f2, f3, f4 = st.columns([1.2, 1.2, 1.0, 1.0])
        industries = ["全部行业"] + sorted(x for x in zt_df["industry"].unique() if x)
        shapes = ["全部板型"] + sorted(zt_df["board_shape"].unique())
        sel_ind = f1.selectbox("行业过滤", industries)
        sel_shape = f2.selectbox("板型过滤", shapes)
        min_lb = f3.number_input("最低连板数", min_value=1, max_value=20, value=2, step=1)
        show_first_board = f4.checkbox("同时展开首板池", value=False)

        filtered = zt_df.copy()
        if sel_ind != "全部行业":
            filtered = filtered[filtered["industry"] == sel_ind]
        if sel_shape != "全部板型":
            filtered = filtered[filtered["board_shape"] == sel_shape]

        relay_stocks = filtered[filtered["lianban_count"] >= min_lb]
        cols_to_show = [
            "code",
            "name",
            "industry",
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
            bh_show = broken_high[
                ["code", "name", "yesterday_lianban", "pct_chg", "turnover_rate", "amount_yi", "industry"]
            ].rename(
                columns={
                    "code": "代码",
                    "name": "名称",
                    "yesterday_lianban": "昨日连板",
                    "pct_chg": "今日涨幅(%)",
                    "turnover_rate": "换手(%)",
                    "amount_yi": "成交(亿)",
                    "industry": "行业",
                }
            )
            st.dataframe(bh_show, use_container_width=True, hide_index=True)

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
        st.info("目前入库交易日少于2天，请在左侧边栏使用「回溯同步近 N 个交易日」即可生成情绪趋势曲线。")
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
    """Render Tab 3: Industry/theme strength today and rolling N-day rotation heatmap."""
    st.subheader("🧭 题材主线与行业轮动")
    zt_df = enrich_zt_pool(day_data["zt_pool"])
    if zt_df.empty:
        st.info("今日无涨停数据。")
        return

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
            ["code", "name", "lianban_count", "board_shape", "limit_stat", "first_seal_time", "bomb_count", "seal_yi", "turnover_rate", "amount_yi"]
        ].rename(
            columns={
                "code": "代码",
                "name": "名称",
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


def main() -> None:
    synced_dates = list_synced_dates()
    selected_date, _ = render_sidebar(synced_dates)

    if not selected_date:
        st.title("📈 A股短线连板接力复盘台")
        st.info(
            "👋 欢迎使用！请在左侧边栏点击 **「🔄 同步最新」** 或 **「📥 回溯同步近 10 个交易日」** 拉取盘后数据。"
        )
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

    tab1, tab2, tab3, tab4 = st.tabs(
        [
            "🔥 连板梯队与接力台",
            "🌡️ 情绪周期与冰点监控",
            "🧭 题材梯队与轮动",
            "📝 每日复盘笔记",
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


if __name__ == "__main__":
    main()
