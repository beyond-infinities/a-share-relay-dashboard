"""Tabs 1-4: KPI Header, Relay Ladder, Emotion Cycle, Multi-Label Theme Rotation, and Daily Journal."""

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
from src.anomaly_monitor import (
    sync_anomaly_candidates_qfq,
    sync_benchmark_indices,
)
from src.db import load_recent_zt_industries, update_daily_note
from src.history_store import load_recent_concept_heat
from ui.common import (
    CYAN,
    GREEN,
    ORANGE,
    PINNED_STOCK_COLS,
    RED,
    SLATE,
    apply_chart_layout,
    attach_concept_tags,
    bump_data_cache_version,
    cached_scan_severe_anomalies,
    collect_tag_counts,
    fmt_date,
    get_db_cache_fingerprint,
    phase_color,
    render_section_anchor,
    track_action,
)
from ui.stock_viewer import handle_dataframe_stock_select, request_stock_kline_dialog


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


def render_relay_tab(
    day_data: dict,
    trade_date: str = "",
) -> None:
    """Render Relay sub-view: tier promotion funnel, consecutive board ladder (with anomaly badges), and risk pools."""
    zt_raw = day_data["zt_pool"]
    prev_zt = day_data["prev_zt_pool"]
    zb_df = day_data["zb_pool"]
    dt_df = day_data["dt_pool"]
    promo_df = day_data["tier_promotions"]

    # Scan severe anomaly monitor using current UI thresholds (DB-fingerprint cached: <1ms on reruns)
    min_10d_thresh = float(st.session_state.get("anom_min_10d", 65.0))
    min_30d_thresh = float(st.session_state.get("anom_min_30d", 150.0))
    anomaly_res = cached_scan_severe_anomalies(
        trade_date or None,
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
                ).reset_index(drop=True)
                icon = "👑" if tier == tiers[0] and tier >= 3 else "🔥"
                st.markdown(
                    f"<div class='tier-header'>{icon} {tier} 连板 ({len(tier_df)} 家)</div>",
                    unsafe_allow_html=True,
                )
                ev_tier = st.dataframe(
                    tier_df[cols_to_show].rename(columns=col_rename),
                    use_container_width=True,
                    hide_index=True,
                    column_config=PINNED_STOCK_COLS,
                    key=f"tbl_relay_tier_{tier}",
                    on_select="rerun",
                    selection_mode="single-row",
                )
                handle_dataframe_stock_select(
                    ev_tier,
                    tier_df,
                    table_key=f"tbl_relay_tier_{tier}",
                    source="🔥 连板梯队",
                )

        first_boards = filtered[filtered["lianban_count"] == 1].sort_values(
            ["first_seal_time", "seal_yi"], ascending=[True, False]
        ).reset_index(drop=True)
        with st.expander(f"📌 首板股池明细 ({len(first_boards)} 家) — 筛选明日 1进2 候选", expanded=show_first_board):
            if first_boards.empty:
                st.caption("无符合筛选条件的首板标的。")
            else:
                ev_first = st.dataframe(
                    first_boards[cols_to_show].rename(columns=col_rename),
                    use_container_width=True,
                    hide_index=True,
                    column_config=PINNED_STOCK_COLS,
                    key="tbl_relay_first",
                    on_select="rerun",
                    selection_mode="single-row",
                )
                handle_dataframe_stock_select(
                    ev_first,
                    first_boards,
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
        if broken_high.empty:
            st.success("昨日2板以上今日全部晋级（或昨日无2板+标的）。")
        else:
            nuclear_cnt = int((broken_high["pct_chg"] <= -8.0).sum())
            red_cnt = int((broken_high["pct_chg"] > 0).sum())
            st.caption(
                f"共 {len(broken_high)} 家断板 | 红盘温和断板 {red_cnt} 家 | 重挫(≤-8%) {nuclear_cnt} 家"
            )
            broken_high = attach_concept_tags(broken_high, max_tags=3).reset_index(drop=True)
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
            ev_bh = st.dataframe(
                bh_show,
                use_container_width=True,
                hide_index=True,
                column_config=PINNED_STOCK_COLS,
                key="tbl_relay_broken",
                on_select="rerun",
                selection_mode="single-row",
            )
            handle_dataframe_stock_select(
                ev_bh,
                broken_high,
                table_key="tbl_relay_broken",
                source="🔥 连板梯队",
            )

    with right_col:
        risk_tab1, risk_tab2 = st.tabs([f"💥 今日炸板池 ({len(zb_df)})", f"🧊 今日跌停池 ({len(dt_df)})"])
        with risk_tab1:
            if zb_df.empty:
                st.info("今日无炸板数据（或该历史日期超出东财30天接口窗口）。")
            else:
                zb_view = zb_df.copy().reset_index(drop=True)
                zb_view["amount_yi"] = (pd.to_numeric(zb_view["amount"], errors="coerce") / 1e8).round(2)
                ev_zb = st.dataframe(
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
                    column_config=PINNED_STOCK_COLS,
                    key="tbl_relay_zb",
                    on_select="rerun",
                    selection_mode="single-row",
                )
                handle_dataframe_stock_select(
                    ev_zb,
                    zb_view,
                    table_key="tbl_relay_zb",
                    source="🔥 连板梯队",
                )
        with risk_tab2:
            if dt_df.empty:
                st.info("今日无跌停股（或该历史日期超出东财30天接口窗口）。")
            else:
                dt_view = dt_df.copy().reset_index(drop=True)
                dt_view["seal_yi"] = (pd.to_numeric(dt_view["seal_amount"], errors="coerce") / 1e8).round(2)
                ev_dt = st.dataframe(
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
                    column_config=PINNED_STOCK_COLS,
                    key="tbl_relay_dt",
                    on_select="rerun",
                    selection_mode="single-row",
                )
                handle_dataframe_stock_select(
                    ev_dt,
                    dt_view,
                    table_key="tbl_relay_dt",
                    source="🔥 连板梯队",
                )

def render_anomaly_tab(
    day_data: dict,
    trade_date: str = "",
    bypass_proxy: bool = True,
) -> None:
    """Render Severe Abnormal Fluctuation (严重异动监管) dedicated sub-view & T+1..T+5 headroom chart."""
    zt_raw = day_data["zt_pool"]
    zt_df = enrich_zt_pool(zt_raw) if not zt_raw.empty else pd.DataFrame()

    min_10d_thresh = float(st.session_state.get("anom_min_10d", 65.0))
    min_30d_thresh = float(st.session_state.get("anom_min_30d", 150.0))
    anomaly_res = cached_scan_severe_anomalies(
        trade_date or None,
        min_10d_thresh,
        min_30d_thresh,
        get_db_cache_fingerprint(),
    )

    render_section_anchor("anom-kpi")
    st.subheader("🚨 严重异动监管预警与未来 5 日压异动空间")
    st.caption(
        "按交易所正式口径（沪主板→上证A指 `000002`、深主板→深证A指 `399107`、创业板→创业板综 `399102`、科创板→科创50 `000688`，剔除 ST）"
        "计算 10 日内累计偏离 100% / 30 日内累计偏离 200%，并测算未来 T+1~T+5 触发异动预估价与现价的比值。"
    )

    if not anomaly_res.has_index_data:
        st.info(
            "尚未缓存 4 条监管对标基准指数（上证A指 / 深证A指 / 创业板综 / 科创50）。点击下方按钮约 2 秒即可拉取完成（后续每次盘后快同步自动更新）。"
        )
        if st.button("⚡ 立即同步异动基准指数与候选前复权 (~3秒)", type="primary", key="btn_sync_bench_idx_init"):
            with st.spinner("正在拉取 4 条监管基准指数与异动候选股前复权收盘价..."):
                written, warns = sync_benchmark_indices(days=120, bypass_proxy=bypass_proxy)
                q_cnt, _ = sync_anomaly_candidates_qfq(as_of_date=trade_date or None, bypass_proxy=bypass_proxy)
                track_action("🚨 严重异动", "sync_benchmark_indices", f"idx={written},qfq={q_cnt}")
                bump_data_cache_version()
                if written > 0:
                    st.success(f"成功写入 {written} 条基准指数日线、刷新 {q_cnt} 只候选股前复权数据！")
                    st.rerun()
                else:
                    st.error("拉取失败：" + "；".join(warns))
        return

    # Threshold & filter controls
    ac1, ac2, ac3, ac4 = st.columns([1.0, 1.0, 1.0, 1.0])
    ac1.number_input("10日偏离入池阈值(%)", min_value=40.0, max_value=100.0, value=65.0, step=5.0, key="anom_min_10d")
    ac2.number_input("30日偏离入池阈值(%)", min_value=80.0, max_value=200.0, value=150.0, step=10.0, key="anom_min_30d")
    only_today_zt = ac3.checkbox("仅看今日涨停/连板股", value=False, key="anom_only_zt")
    if ac4.button("🔄 刷新异动前复权数据", use_container_width=True, key="btn_refresh_bench_idx", help="约3秒：更新4条基准指数 + 近45天高涨幅/活跃股的前复权最新收盘价"):
        with st.spinner("刷新 4 条基准指数与异动候选股前复权收盘价..."):
            written, warns = sync_benchmark_indices(days=120, bypass_proxy=bypass_proxy)
            q_cnt, _ = sync_anomaly_candidates_qfq(as_of_date=trade_date or None, bypass_proxy=bypass_proxy)
            track_action("🚨 严重异动", "sync_benchmark_indices", f"idx={written},qfq={q_cnt}")
            bump_data_cache_version()
            if warns:
                st.warning("；".join(warns))
        st.rerun()

    # Summary KPI cards
    ak1, ak2, ak3, ak4 = st.columns(4)
    ak1.metric(
        f"接近/触发 10日100% (≥{min_10d_thresh:.0f}%)",
        f"{anomaly_res.near_10d_count} 家",
        delta=f"已触发 {anomaly_res.triggered_10d_count} 家",
        delta_color="inverse" if anomaly_res.triggered_10d_count > 0 else "off",
    )
    ak2.metric(
        f"接近/触发 30日200% (≥{min_30d_thresh:.0f}%)",
        f"{anomaly_res.near_30d_count} 家",
        delta=f"已触发 {anomaly_res.triggered_30d_count} 家",
        delta_color="inverse" if anomaly_res.triggered_30d_count > 0 else "off",
    )
    ak3.metric(
        "T+1 再涨停即撞监管线",
        f"{anomaly_res.zt_tomorrow_trigger_count} 家",
        delta="高标接力重点防雷",
        delta_color="off",
    )
    latest_data_lbl = fmt_date(anomaly_res.qfq_max_date or anomaly_res.duckdb_max_date) if (anomaly_res.qfq_max_date or anomaly_res.duckdb_max_date) else "-"
    blend_hint = (
        f"前复权候选至 {fmt_date(anomaly_res.qfq_max_date)[5:]} · 非ST {anomaly_res.scanned_stocks}股"
        if anomaly_res.qfq_max_date
        else f"DuckDB至 {fmt_date(anomaly_res.duckdb_max_date)[5:]}"
    )
    ak4.metric(
        "前复权计算基准日",
        latest_data_lbl,
        delta=blend_hint,
        delta_color="off",
    )

    st.divider()
    render_section_anchor("anom-table")
    st.markdown("**🚨 全市场临近 / 触发严重异动明细（T+1 ~ T+5 触发比值与空间）**")

    adf = anomaly_res.alerts_df
    if only_today_zt and not adf.empty and not zt_df.empty:
        zt_code_set = set(zt_df["code"].astype(str).str.zfill(6).tolist())
        adf = adf[adf["code"].astype(str).isin(zt_code_set)].copy()

    if adf.empty:
        st.success("当前阈值条件下，全市场暂无临近或触发严重异动的非 ST 个股。")
        return

    st.caption(
        "💡 **T+1 ~ T+5 读法（前复权口径）**：`比值 (+剩余空间%) / ¥触发价 [瓶颈规则]`（假设未来基准指数走平）。"
        "例如 `1.137 (+13.74%)` 表示相对现价再涨 +13.74% 即触发严重异动；若后续某天比值突增，说明此前低点移出窗口，压异动空间释放。"
    )
    adf_view = attach_concept_tags(adf, max_tags=4).reset_index(drop=True)
    adf_view["数据日"] = adf_view["data_date"].apply(lambda d: fmt_date(str(d))[5:])
    adf_view["10日偏离"] = adf_view.apply(lambda r: f"{r['dev_10d']:+.2f}% ({int(r['dev_10d_days'])}日)", axis=1)
    adf_view["30日偏离"] = adf_view.apply(lambda r: f"{r['dev_30d']:+.2f}% ({int(r['dev_30d_days'])}日)", axis=1)
    ev_anom = st.dataframe(
        adf_view[
            [
                "code",
                "name",
                "数据日",
                "status_label",
                "industry",
                "concept_tags",
                "benchmark",
                "close",
                "10日偏离",
                "30日偏离",
                "t1_label",
                "t2_label",
                "t3_label",
                "t4_label",
                "t5_label",
            ]
        ].rename(
            columns={
                "code": "代码",
                "name": "名称",
                "status_label": "监管状态",
                "industry": "行业",
                "concept_tags": "概念标签",
                "benchmark": "对标指数",
                "close": "现价(前复权)",
                "t1_label": "T+1 触发比值/空间",
                "t2_label": "T+2 触发比值/空间",
                "t3_label": "T+3 触发比值/空间",
                "t4_label": "T+4 触发比值/空间",
                "t5_label": "T+5 触发比值/空间",
            }
        ),
        use_container_width=True,
        hide_index=True,
        column_config=PINNED_STOCK_COLS,
        key="tbl_anom_main",
        on_select="rerun",
        selection_mode="single-row",
    )
    handle_dataframe_stock_select(
        ev_anom,
        adf_view,
        table_key="tbl_anom_main",
        source="🚨 严重异动",
    )

    st.divider()
    render_section_anchor("anom-chart")
    st.markdown("**📉 单股未来 5 个交易日「压异动安全空间」释放曲线**")
    a_opts = adf["code"].tolist()
    a_lbl = {
        str(r["code"]): f"{r['code']} {r['name']} ({r['status_label']} | 现价 ¥{r['close']:.2f})"
        for _, r in adf.iterrows()
    }
    as1, as2 = st.columns([3.0, 1.0])
    sel_ac = as1.selectbox("选择监控标的", options=a_opts, format_func=lambda c: a_lbl[str(c)], key="anom_sel_stock")
    as2.markdown("<div style='height:1.72rem;'></div>", unsafe_allow_html=True)
    if as2.button("📈 查看前复权 K 线", use_container_width=True, key="btn_anom_open_kline"):
        request_stock_kline_dialog(sel_ac, source="🚨 严重异动")
    s_row = adf[adf["code"] == sel_ac].iloc[0]
    days_x = ["T+1", "T+2", "T+3", "T+4", "T+5"]
    pcts_y = [float(s_row[f"t{d}_pct"]) for d in range(1, 6)]
    ratios_y = [float(s_row[f"t{d}_ratio"]) for d in range(1, 6)]
    prices_y = [float(s_row[f"t{d}_price"]) for d in range(1, 6)]
    rules_y = [str(s_row[f"t{d}_rule"]) for d in range(1, 6)]
    lim_v = float(s_row["limit_pct"])

    fig_an = go.Figure()
    bar_cols = [RED if v <= 0 else (ORANGE if v < lim_v else GREEN) for v in pcts_y]
    fig_an.add_trace(
        go.Bar(
            x=days_x,
            y=pcts_y,
            name="距触发异动剩余涨幅(%)",
            marker_color=bar_cols,
            text=[f"{r:.3f} ({p:+.2f}%)<br>¥{px:.2f} [{rl}]" for r, p, px, rl in zip(ratios_y, pcts_y, prices_y, rules_y)],
            textposition="outside",
        )
    )
    fig_an.add_hline(
        y=lim_v,
        line_dash="dash",
        line_color=CYAN,
        annotation_text=f"单日涨停线 (+{lim_v:.0f}%)",
        annotation_position="top right",
    )
    fig_an.add_hline(y=0, line_color="#64748b", line_width=1)
    apply_chart_layout(
        fig_an,
        title=f"{s_row['code']} {s_row['name']} 未来 5 个交易日触发异动空间（比值 / 剩余涨幅%）",
        height=320,
        has_legend=False,
        xaxis=dict(type="category"),
    )
    fig_an.update_yaxes(title_text="剩余安全空间涨幅 %")
    st.plotly_chart(fig_an, use_container_width=True)


def render_emotion_tab(history_df: pd.DataFrame) -> None:
    """Render Tab 2: Multi-day emotion cycle, freeze zones, and relay indicator curves."""
    render_section_anchor("emo-score")
    st.subheader("🌡️ 情绪周期与冰点监控趋势")
    if history_df.empty or len(history_df) < 2:
        st.info("目前入库交易日少于2天，请前往 **「⚙️ 数据与系统 → 🔄 数据同步与任务」** 回溯同步更多交易日，即可生成情绪趋势曲线。")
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
    apply_chart_layout(fig1, title="接力情绪评分 vs 上证指数（含冰点/高潮参考带）", height=340)
    fig1.update_yaxes(title_text="情绪分 (0-100)", range=[0, 100], secondary_y=False)
    fig1.update_yaxes(title_text="上证指数", secondary_y=True)
    st.plotly_chart(fig1, use_container_width=True)

    render_section_anchor("emo-breadth")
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
        apply_chart_layout(fig2, title="涨跌停广度 & 空间连板高度", height=300, barmode="group")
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
        apply_chart_layout(fig3, title="接力赚钱效应：昨日连板溢价 & 晋级率", height=300)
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

    render_section_anchor("emo-table")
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
    render_section_anchor("theme-charts")
    st.subheader("🧭 题材主线与行业轮动")
    zt_df = attach_concept_tags(enrich_zt_pool(day_data["zt_pool"]), max_tags=6)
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
                "当前涨停股尚未挂载现代概念多标签。请前往 **「⚙️ 数据与系统 → 🔄 数据同步与任务」** 勾选「F10 现代概念多标签增量打标」后一键同步，或切换到「东财所属行业」视图。"
            )
            return

        st.caption(
            f"📌 今日 **{len(zt_df)}** 只涨停股中，**{tagged_stock_cnt}** 只已挂载现代概念多标签"
            "（同一只股票可同时属于多个题材如芯片+华为鸿蒙+华为昇腾，展示时按标签筛选，底层行情数据仅存一份）。"
        )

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

        render_section_anchor("theme-drill")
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
        ).reset_index(drop=True)
        ev_tc = st.dataframe(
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
            key="tbl_theme_concept",
            on_select="rerun",
            selection_mode="single-row",
        )
        handle_dataframe_stock_select(
            ev_tc,
            sub,
            table_key="tbl_theme_concept",
            source="🧭 今日题材轮动",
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
        apply_chart_layout(fig_bar, title=f"{fmt_date(trade_date)} 涨停行业 Top 15", height=420, barmode="stack")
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

    render_section_anchor("theme-drill")
    st.markdown("**点击查看单个行业涨停个股明细**")
    chosen_ind = st.selectbox("选择行业", options=ind_today["industry"].tolist())
    sub = zt_df[zt_df["industry"].replace("", "未分类") == chosen_ind].sort_values(
        ["lianban_count", "first_seal_time"], ascending=[False, True]
    ).reset_index(drop=True)
    ev_ti = st.dataframe(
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
        key="tbl_theme_ind",
        on_select="rerun",
        selection_mode="single-row",
    )
    handle_dataframe_stock_select(
        ev_ti,
        sub,
        table_key="tbl_theme_ind",
        source="🧭 今日题材轮动",
    )


def render_journal_tab(trade_date: str, day_data: dict) -> None:
    """Render Daily Brief (1-click Feishu copy) + editable persistent local SQLite notes."""
    summary = day_data["summary"]
    zt_df = day_data["zt_pool"]
    promo_df = day_data["tier_promotions"]
    broken_high = build_broken_high_boards(day_data["prev_zt_pool"], min_yesterday_lb=2)

    col_brief, col_note = st.columns([1.05, 1.15])
    with col_brief:
        render_section_anchor("journal-brief")
        st.subheader("📋 系统盘后简报（适配飞书复制）")
        brief = generate_daily_brief(fmt_date(trade_date), summary, zt_df, promo_df, broken_high)
        st.markdown(brief)
        st.caption("👇 点击下方代码块右上角复制按钮，可直接粘贴进飞书语音复盘文档：")
        st.code(brief, language="markdown")

    with col_note:
        render_section_anchor("journal-note")
        st.subheader("📝 本地复盘笔记与明日预案")
        st.caption("本地 SQLite 持久保存，重抓行情不覆盖；后续路线图规划支持直接加载/同步飞书复盘文档。")
        current_note = summary.get("notes", "")
        note_text = st.text_area(
            "记录今日市场核心主线、龙头强弱、明日接力备选与仓位计划（自动保存到本地 SQLite）",
            value=current_note,
            height=300,
            key=f"note_editor_{trade_date}",
        )
        if st.button("💾 保存复盘笔记", type="primary"):
            update_daily_note(trade_date, note_text)
            track_action("📋 简报与笔记", "save_daily_note", trade_date)
            st.success(f"已保存 {fmt_date(trade_date)} 复盘笔记！")
