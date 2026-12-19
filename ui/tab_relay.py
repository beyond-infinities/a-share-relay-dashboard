"""Daily Review sub-view: Persistent 6-card KPI header & Consecutive Board Relay Ladder."""

from __future__ import annotations

from dataclasses import replace

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

from src.analytics import build_broken_high_boards, enrich_zt_pool, prepare_prev_lianban_display
from ui.common import (
    ORANGE,
    RED,
    apply_chart_layout,
    attach_concept_tags,
    cached_scan_severe_anomalies,
    collect_tag_counts,
    fmt_date,
    get_db_cache_fingerprint,
    phase_color,
    render_section_anchor,
)
from ui.components.readiness_banner import render_readiness_banner, resolve_view_readiness_report
from ui.components.tables import render_selectable_stock_table


def render_kpi_header(
    trade_date: str,
    summary: dict,
    prev_summary: dict | None,
    zt_df: pd.DataFrame,
) -> None:
    """Render top header and 6 relay-focused KPI cards."""
    summary = prepare_prev_lianban_display(summary)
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
    # 无连板样本时汇总会回填全部昨日涨停股的表现，不能用回填值判断有无样本。
    lb_count = summary.get("prev_lb_count")
    sample_status = summary.get("prev_lb_sample_status")
    lb_delta = None
    if sample_status == "pending":
        lb_value = "样本数待核"
    elif sample_status == "missing":
        lb_value = "无可用样本"
    elif not pd.api.types.is_integer(lb_count) or lb_count < 0:
        lb_value = "样本数待核"
    elif lb_count == 0:
        lb_value = "无可用样本"
    else:
        lb_value = f"{summary.get('prev_lb_avg_pct', 0):+.2f}%"
        lb_delta = f"红盘率 {summary.get('prev_lb_win_rate', 0):.0f}%"
    c4.metric("昨日连板均幅", lb_value, delta=lb_delta, delta_color="off")
    p12 = summary.get("promo_1_to_2_rate")
    p23 = summary.get("promo_2_to_3_rate")
    promo_status = summary.get("prev_lb_sample_status", "pending")
    promo_value = (
        f"{p12:.0f}% / {p23:.0f}%" if (p12 is not None and p23 is not None)
        else (f"{p12:.0f}% / -" if p12 is not None else ("待核" if promo_status != "ready" else "--"))
    )
    promo_delta = (
        f"总连板晋级 {float(summary.get('promo_lb_rate')):.1f}%"
        if promo_status == "ready" and summary.get("promo_lb_rate") is not None
        else ("总连板晋级 待核" if promo_status != "ready" else "")
    )
    c5.metric(
        "1进2 / 2进3 晋级",
        promo_value,
        delta=promo_delta,
        delta_color="off",
    )
    c6.metric(
        "跌停家数",
        f"{int(summary.get('dt_count', 0))} 家",
        delta=_delta("dt_count", " 家"),
        delta_color="inverse",
    )


def render_relay_tab(
    day_data: dict,
    trade_date: str = "",
) -> None:
    """Render Relay sub-view: tier promotion funnel, consecutive board ladder (with anomaly badges), and risk pools."""
    snapshot_date = (day_data.get("summary") or {}).get("trade_date")
    if not snapshot_date or (trade_date and trade_date != snapshot_date):
        render_section_anchor("relay-funnel")
        render_section_anchor("relay-ladder")
        render_section_anchor("relay-risk")
        st.warning("缺少与复盘日期匹配的盘后汇总，暂无法展示连板梯队。")
        return

    report = resolve_view_readiness_report()
    hint = report.get_hint("relay")
    if hint and hint.status == "partial":
        hint = replace(
            hint,
            title="连板梯队已可用，暂缺有效概念标签",
            missing_summary="",
            reason="仍可查看晋级漏斗、梯队墙、首板和风险池，按行业、板型及最低连板数筛选。"
            "可添加精选题材或补齐 F10 标签。F10 查询范围包括近期涨停股、精选题材和交割单中的股票代码，不刷新归因。",
        )
        # A late click on the empty-state EOD button must never submit a different job.
        render_readiness_banner(
            "relay",
            report=replace(report, view_hints={**report.view_hints, "relay": hint}),
            key_prefix="readiness_relay_f10",
        )

    zt_raw = day_data["zt_pool"]
    prev_zt = day_data["prev_zt_pool"]
    zb_df = day_data["zb_pool"]
    dt_df = day_data["dt_pool"]
    promo_df = day_data["tier_promotions"]

    # Scan severe anomaly monitor using current UI thresholds (DB-fingerprint cached: <1ms on reruns)
    min_10d_thresh = float(st.session_state.get("anom_min_10d", 65.0))
    min_30d_thresh = float(st.session_state.get("anom_min_30d", 150.0))
    anomaly_res = cached_scan_severe_anomalies(
        snapshot_date,
        min_10d_thresh,
        min_30d_thresh,
        get_db_cache_fingerprint(),
    )

    zt_df = attach_concept_tags(enrich_zt_pool(zt_raw), max_tags=5)
    if not zt_df.empty:
        zt_df["anomaly_badge"] = zt_df["code"].astype(str).str.zfill(6).map(
            lambda c: anomaly_res.badge_map.get(c, "")
        )
    else:
        zt_df["anomaly_badge"] = ""

    # 1. Tier promotion funnel
    render_section_anchor("relay-funnel")
    st.subheader("1️⃣ 梯队晋级漏斗与接力溢价")
    display_summary = prepare_prev_lianban_display(day_data.get("summary"), day_data.get("prev_zt_pool"))
    if display_summary.get("prev_lb_sample_status") != "ready":
        status_text = "昨日连板样本待核" if display_summary.get("prev_lb_sample_status") == "pending" else "昨日连板样本缺失"
        st.info(f"{status_text}，不展示其他涨停群体的晋级率或均幅替代值。")
    elif promo_df.empty:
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
    render_section_anchor("relay-ladder")
    st.subheader("2️⃣ 今日连板梯队墙 (2板及以上重点跟踪)")
    st.caption(
        "💡 梯队表已联动注入严重异动「监管预警」徽章，**点击任意股票行即可弹出 1280px 前复权日 K 线查看器（含 MA3/5/7/20/30/250 与压线位）**；"
        "完整全市场 T+1~T+5 空间请点击上方 **「🚨 严重异动」**。"
    )
    if zt_df.empty:
        st.info("今日无涨停数据。")
    else:
        f0, f1, f2, f3, f4 = st.columns([1.4, 1.1, 1.0, 0.85, 0.9])
        tag_counts = collect_tag_counts(zt_df)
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
        ]
        col_rename = {
            "code": "代码",
            "name": "名称",
            "industry": "所属行业",
            "concept_tags": "概念标签",
            "lianban_count": "连板",
            "anomaly_badge": "监管预警",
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
                render_selectable_stock_table(
                    tier_df,
                    cols_to_show,
                    col_rename,
                    table_key=f"tbl_relay_tier_{tier}",
                    source="🔥 连板梯队",
                )

        first_boards = filtered[filtered["lianban_count"] == 1].sort_values(
            ["first_seal_time", "seal_yi"], ascending=[True, False]
        )
        with st.expander(f"📌 首板股池明细 ({len(first_boards)} 家) — 筛选明日 1进2 候选", expanded=show_first_board):
            if first_boards.empty:
                st.caption("无符合筛选条件的首板标的。")
            else:
                render_selectable_stock_table(
                    first_boards,
                    cols_to_show,
                    col_rename,
                    table_key="tbl_relay_first",
                    source="🔥 连板梯队",
                )

    st.divider()

    # 3. High-board failure feedback & risk pools
    render_section_anchor("relay-risk")
    st.subheader("3️⃣ 高标断板反馈与炸板/跌停风险监控")
    left_col, right_col = st.columns(2)
    with left_col:
        st.markdown("**⚠️ 昨日连板今日断板反馈 (2板及以上)**")
        broken_high = build_broken_high_boards(prev_zt, min_yesterday_lb=2)
        if display_summary.get("prev_lb_sample_status") != "ready":
            status_text = "待核" if display_summary.get("prev_lb_sample_status") == "pending" else "缺失"
            st.info(f"昨日连板样本{status_text}，无法核对断板反馈。")
        elif prev_zt.empty:
            st.info("该日暂无昨日涨停池数据，无法核对断板反馈。")
        elif broken_high.empty:
            st.success("昨日2板以上今日全部晋级（或昨日无2板+标的）。")
        else:
            nuclear_cnt = int((broken_high["pct_chg"] <= -8.0).sum())
            red_cnt = int((broken_high["pct_chg"] > 0).sum())
            st.caption(
                f"共 {len(broken_high)} 家断板 | 红盘温和断板 {red_cnt} 家 | 重挫(≤-8%) {nuclear_cnt} 家"
            )
            broken_high = attach_concept_tags(broken_high, max_tags=3)
            render_selectable_stock_table(
                broken_high,
                ["code", "name", "yesterday_lianban", "pct_chg", "turnover_rate", "amount_yi", "industry", "concept_tags"],
                {
                    "code": "代码",
                    "name": "名称",
                    "yesterday_lianban": "昨日连板",
                    "pct_chg": "今日涨幅(%)",
                    "turnover_rate": "换手(%)",
                    "amount_yi": "成交(亿)",
                    "industry": "行业",
                    "concept_tags": "概念标签",
                },
                table_key="tbl_relay_broken",
                source="🔥 连板梯队",
            )

    with right_col:
        risk_tab1, risk_tab2 = st.tabs([f"💥 今日炸板池 ({len(zb_df)})", f"🧊 今日跌停池 ({len(dt_df)})"])
        with risk_tab1:
            if zb_df.empty:
                st.info("今日无炸板数据（或该历史日期超出东财30天接口窗口）。")
            else:
                zb_view = zb_df.copy()
                zb_view["amount_yi"] = (pd.to_numeric(zb_view["amount"], errors="coerce") / 1e8).round(2)
                render_selectable_stock_table(
                    zb_view,
                    ["code", "name", "pct_chg", "first_seal_time", "bomb_count", "limit_stat", "amount_yi", "industry"],
                    {
                        "code": "代码",
                        "name": "名称",
                        "pct_chg": "收盘涨幅(%)",
                        "first_seal_time": "首封时间",
                        "bomb_count": "炸板次数",
                        "limit_stat": "涨停统计",
                        "amount_yi": "成交(亿)",
                        "industry": "行业",
                    },
                    table_key="tbl_relay_zb",
                    source="🔥 连板梯队",
                )
        with risk_tab2:
            if dt_df.empty:
                st.info("今日无跌停股（或该历史日期超出东财30天接口窗口）。")
            else:
                dt_view = dt_df.copy()
                dt_view["seal_yi"] = (pd.to_numeric(dt_view["seal_amount"], errors="coerce") / 1e8).round(2)
                render_selectable_stock_table(
                    dt_view,
                    ["code", "name", "pct_chg", "continuous_dt", "open_count", "seal_yi", "last_seal_time", "industry"],
                    {
                        "code": "代码",
                        "name": "名称",
                        "pct_chg": "跌幅(%)",
                        "continuous_dt": "连续跌停",
                        "open_count": "开板次数",
                        "seal_yi": "封单(亿)",
                        "last_seal_time": "末封时间",
                        "industry": "行业",
                    },
                    table_key="tbl_relay_dt",
                    source="🔥 连板梯队",
                )
