"""Daily Review sub-view: Severe Abnormal Fluctuation (严重异动监管) & 5-day trigger forecast."""

from __future__ import annotations

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from src.analytics import enrich_zt_pool
from src.anomaly_monitor import sync_anomaly_candidates_qfq, sync_benchmark_indices
from ui.common import (
    CYAN,
    GREEN,
    ORANGE,
    RED,
    apply_chart_layout,
    attach_concept_tags,
    bump_data_cache_version,
    cached_scan_severe_anomalies,
    fmt_date,
    get_db_cache_fingerprint,
    render_section_anchor,
    track_action,
)
from ui.components.tables import render_selectable_stock_table
from ui.stock_viewer import request_stock_kline_dialog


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
    if ac4.button(
        "🔄 刷新异动前复权数据",
        use_container_width=True,
        key="btn_refresh_bench_idx",
        help="约3秒：更新4条基准指数 + 近45天高涨幅/活跃股的前复权最新收盘价",
    ):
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
    latest_data_lbl = (
        fmt_date(anomaly_res.qfq_max_date or anomaly_res.duckdb_max_date)
        if (anomaly_res.qfq_max_date or anomaly_res.duckdb_max_date)
        else "-"
    )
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
    adf_view = attach_concept_tags(adf, max_tags=4)
    adf_view["数据日"] = adf_view["data_date"].apply(lambda d: fmt_date(str(d))[5:])
    adf_view["10日偏离"] = adf_view.apply(lambda r: f"{r['dev_10d']:+.2f}% ({int(r['dev_10d_days'])}日)", axis=1)
    adf_view["30日偏离"] = adf_view.apply(lambda r: f"{r['dev_30d']:+.2f}% ({int(r['dev_30d_days'])}日)", axis=1)
    render_selectable_stock_table(
        adf_view,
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
        ],
        {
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
        },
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
