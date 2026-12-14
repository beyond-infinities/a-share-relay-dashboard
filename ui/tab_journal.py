"""Daily Review sub-view: Automated Markdown Brief (Feishu-ready copy) & Persistent SQLite Notes."""

from __future__ import annotations

import streamlit as st

from src.analytics import build_broken_high_boards, generate_daily_brief
from src.db import update_daily_note
from ui.common import fmt_date, render_section_anchor, track_action


def render_journal_tab(trade_date: str, day_data: dict) -> None:
    """Render Daily Brief (1-click Feishu copy) + editable persistent local SQLite notes."""
    summary = day_data.get("summary")
    if not trade_date or not summary or summary.get("trade_date") != trade_date:
        render_section_anchor("journal-brief")
        render_section_anchor("journal-note")
        st.warning("缺少与复盘日期匹配的盘后汇总，暂无法生成简报或编辑笔记。")
        return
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
            "记录今日市场核心主线、龙头强弱、明日接力备选与仓位计划（点击下方按钮保存）",
            value=current_note,
            height=300,
            key=f"note_editor_{trade_date}",
        )
        if st.button("💾 保存复盘笔记", type="primary"):
            update_daily_note(trade_date, note_text)
            track_action("📋 简报与笔记", "save_daily_note", trade_date)
            st.success(f"已保存 {fmt_date(trade_date)} 复盘笔记！")
