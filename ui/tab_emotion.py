"""Daily Review sub-view: Multi-day Emotion Cycle, Freeze/Hot Zones, and Relay Breadth Trends."""

from __future__ import annotations

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

from ui.common import (
    CYAN,
    GREEN,
    ORANGE,
    RED,
    SLATE,
    apply_chart_layout,
    fmt_date,
    render_section_anchor,
)
from ui.components.readiness_banner import render_readiness_banner


def render_emotion_tab(history_df: pd.DataFrame) -> None:
    """Render Tab 2: Multi-day emotion cycle, freeze zones, and relay indicator curves."""
    render_section_anchor("emo-score")
    st.subheader("🌡️ 情绪周期与冰点监控趋势")
    banner_shown = render_readiness_banner("emotion")
    if history_df.empty:
        if not banner_shown:
            st.info("当前暂无可展示的情绪历史汇总记录。")
        return

    df = history_df.sort_values("trade_date", ascending=True).copy()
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
                mode="lines+markers" if len(df) == 1 else "lines",
                line=dict(color=SLATE, width=1.8, dash="dot"),
            ),
            secondary_y=True,
        )
    apply_chart_layout(
        fig1,
        title="接力情绪评分 vs 上证指数（含冰点/高潮参考带）",
        height=340,
        xaxis=dict(type="category"),
    )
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
        apply_chart_layout(
            fig2,
            title="涨跌停广度 & 空间连板高度",
            height=300,
            barmode="group",
            xaxis=dict(type="category"),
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
            xaxis=dict(type="category"),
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
