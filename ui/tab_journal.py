"""Local read-only review, copyable system brief and editable personal notes."""

from __future__ import annotations

import streamlit as st

from src.analytics import build_broken_high_boards, generate_daily_brief
from src.db import update_daily_note
from src.review_report import load_review_report
from ui.common import fmt_date, render_section_anchor, track_action


def _render_review_report(trade_date: str) -> None:
    render_section_anchor("journal-report")
    report = load_review_report(trade_date)
    content, refresh = st.columns([5, 1])
    with refresh:
        # The button's normal rerun picks up external edits without a browser reload.
        st.button("重新读取报告", key="reload_review_report")
    with content:
        title = f"📄 本地 AI 复盘报告 · {fmt_date(trade_date)}"
        if report.status == "ready":
            with st.expander(f"{title} · 只读", expanded=True):
                for heading, body in report.sections:
                    st.markdown(f"**{heading}**")
                    # Even Markdown without unsafe HTML can load remote images.
                    st.text(body)
        elif report.status == "missing":
            st.caption(f"{title}　暂无报告。可在会话中生成 `review_reports/{trade_date}.json` 后重新读取。")
        elif report.status == "date_mismatch":
            st.warning(f"{title}　报告日期与复盘日不符，已隐藏内容。请核对文件名和 trade_date。")
        elif report.status == "invalid":
            st.warning(f"{title}　报告格式无效。请核对 UTF-8 编码、JSON 模板和 64 KiB 大小限制。")
        else:
            st.warning(f"{title}　无法读取报告。请检查本地目录、文件类型和读取权限。")


def _remember_draft(editor_key: str, draft_key: str) -> None:
    """Keep edits outside the widget state that Streamlit drops on navigation."""
    st.session_state[draft_key] = st.session_state[editor_key]


def render_journal_tab(trade_date: str, day_data: dict) -> None:
    """Keep all three journal sections bound to the same selected snapshot."""
    summary = day_data.get("summary")
    if not trade_date or not summary or summary.get("trade_date") != trade_date:
        render_section_anchor("journal-report")
        render_section_anchor("journal-brief")
        render_section_anchor("journal-note")
        st.warning("缺少与复盘日期匹配的盘后汇总，暂无法生成简报或编辑笔记。")
        return
    _render_review_report(trade_date)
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
        st.caption("草稿仅在当前会话按日期保留。点击保存后写入本地 SQLite，重抓行情不覆盖。")
        current_note = summary.get("notes") or ""
        editor_key = f"note_editor_{trade_date}"
        draft_key = f"note_draft_{trade_date}"
        note_text = st.text_area(
            "记录今日市场核心主线、龙头强弱、明日接力备选与仓位计划（点击下方按钮保存）",
            value=st.session_state.get(draft_key, current_note),
            height=300,
            key=editor_key,
            on_change=_remember_draft,
            args=(editor_key, draft_key),
        )
        if st.button("💾 保存复盘笔记", key=f"save_note_{trade_date}", type="primary"):
            update_daily_note(trade_date, note_text)
            st.session_state.pop(draft_key, None)
            track_action("📋 简报与笔记", "save_daily_note", trade_date)
            st.success(f"已保存 {fmt_date(trade_date)} 复盘笔记！")
        elif note_text != current_note:
            st.caption(f"{fmt_date(trade_date)} 的笔记有未保存的修改。")
        else:
            st.session_state.pop(draft_key, None)
