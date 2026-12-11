"""Theme & Dragon sub-view: Multi-Label Concept Strength (Overlapping Tags) & Industry Rotation Heatmap."""

from __future__ import annotations

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from src.analytics import enrich_zt_pool
from src.db import load_recent_zt_industries
from src.history_store import load_recent_concept_heat
from ui.common import (
    ORANGE,
    RED,
    apply_chart_layout,
    attach_concept_tags,
    fmt_date,
    render_section_anchor,
)
from ui.components.readiness_banner import render_readiness_banner, resolve_view_readiness_report
from ui.components.tables import render_selectable_stock_table


def render_theme_tab(trade_date: str, day_data: dict) -> None:
    """Render Tab 3: Multi-label concept strength (overlapping tags) & industry rotation heatmap."""
    render_section_anchor("theme-charts")
    st.subheader("🧭 题材主线与行业轮动")
    report = resolve_view_readiness_report()
    hint = report.get_hint("theme_rotation")
    banner_shown = render_readiness_banner("theme_rotation", report=report)

    raw_zt = day_data.get("zt_pool") if isinstance(day_data, dict) else None
    zt_pool_df = raw_zt if isinstance(raw_zt, pd.DataFrame) else pd.DataFrame()
    zt_df = attach_concept_tags(enrich_zt_pool(zt_pool_df), max_tags=6)
    if zt_df.empty:
        if not (banner_shown and hint is not None and hint.status == "missing"):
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
            hint_covers_untagged = bool(
                banner_shown
                and report.metrics.active_concepts == 0
                and hint is not None
                and hint.action is not None
                and hint.action.options.sync_concepts
            )
            if not hint_covers_untagged:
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

        has_concept_heatmap = not recent_c.empty and recent_c["trade_date"].nunique() >= 2
        hint_covers_concept_hm = bool(
            banner_shown
            and report.metrics.active_concepts > 0
            and report.metrics.concept_daily_days < 2
            and hint is not None
            and hint.action is not None
            and hint.action.options.sync_concepts
        )
        if has_concept_heatmap:
            col_left, col_right = st.columns([1.0, 1.3])
            with col_left:
                st.plotly_chart(fig_bar, use_container_width=True)
            with col_right:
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
        elif hint_covers_concept_hm:
            st.plotly_chart(fig_bar, use_container_width=True)
        else:
            col_left, col_right = st.columns([1.0, 1.3])
            with col_left:
                st.plotly_chart(fig_bar, use_container_width=True)
            with col_right:
                st.info("同步更多历史交易日并重建概念热度后，此处将显示近 10 日现代概念持续性热力图。")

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
        )
        render_selectable_stock_table(
            sub,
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
            ],
            {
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
            },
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
    )
    render_selectable_stock_table(
        sub,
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
        ],
        {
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
        },
        table_key="tbl_theme_ind",
        source="🧭 今日题材轮动",
    )
