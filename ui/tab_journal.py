"""Local read-only review, copyable system brief and editable personal notes."""

from __future__ import annotations

import streamlit as st

from src.analytics import build_broken_high_boards, generate_daily_brief
from src.db import update_daily_note
from src.review_discussion import (DECISIONS, DISPOSITIONS, TRADE_SOURCES, ReviewDiscussion,
                                   load_review_discussion)
from src.review_draft import generate_review_draft, load_review_draft
from src.review_intraday import sync_review_code
from src.review_report import SECTION_TITLES, load_review_report
from ui.common import fmt_date, render_section_anchor, track_action


def _progress(item: dict) -> str:
    if item["disposition"]:
        return DISPOSITIONS[item["disposition"]]
    if not item["minutes"]:
        return "待讨论"
    return "已讨论 · 证据待核" if item["pending"] else "已讨论"


def _render_minutes(item: dict) -> None:
    st.text(f"{item['id']} · {_progress(item)}　{item['title']}")
    for number, minute in enumerate(item["minutes"], 1):
        pending = " · 待核" if minute["pending"] else ""
        st.text(f"纪要 {number}{pending}　{minute['summary']}")
        if minute["disagreement"]:
            st.text("分歧　" + minute["disagreement"])
    if item["disposition_reason"]:
        st.text("去处　" + item["disposition_reason"])


def _render_discussion(day: str, state: ReviewDiscussion, *, home: bool) -> None:
    if state.status == "missing":
        if home:
            st.caption("💬 当日暂无复盘讨论。可在 Codex 复盘会话中整理问题。")
        return
    if state.status != "ready":
        st.warning("讨论与当前原稿不匹配或无法读取，已隐藏纪要。请在复盘会话中核对版本。")
        return
    questions = state.questions
    done = sum(bool(q["minutes"]) or bool(q["disposition"]) for q in questions)
    st.caption(f"{fmt_date(day)} · 已讨论 {done}/{len(questions)} 题　{TRADE_SOURCES[state.source]}")
    if state.source != "checked":
        st.caption("缺少成交记录不代表没有交易。成交时间不能确定决策时点，行情仍可独立复盘。")
    if state.current and state.current in {q["id"] for q in questions}:
        current = next(q for q in questions if q["id"] == state.current)
        st.caption(f"当前题　{state.current} · {current['title']}")
    if state.next_question:
        st.caption(f"下一步　继续处理题号 {state.next_question}")
    if state.stage_end:
        if state.stage_end["can_switch"]:
            st.success("阶段收尾检查完成，本轮无遗漏，可以考虑换会话。")
        else:
            ids = "、".join(state.stage_end["omissions"])
            st.warning(f"阶段收尾检查发现未归位题目：{ids}。暂不建议换会话。")
    else:
        st.caption("阶段尚未收尾。完成当前题后请检查遗漏，再决定是否换会话。")
    if questions:
        index = {q["id"]: q for q in questions}

        def label(key: str) -> str:
            q = index[key]
            return f"{SECTION_TITLES[q['section']]} · {key} · {_progress(q)}　{q['title']}"

        key = f"review_question_{day}_{state.draft}"
        keys = list(index)
        selected_id = state.current or state.next_question
        selected_index = keys.index(selected_id) if selected_id in index else 0
        selected = st.selectbox("按重要程度选择讨论题", keys, index=selected_index,
                                format_func=label, key=key)
        item = index[selected]
        if home:
            _render_minutes(item)
        thread = item["thread"]
        prompt = (f"请用 $relay-discussion 接续 {day} 的{SECTION_TITLES[item['section']]}，"
                  f"题号 {selected}。先核对原稿版本和最新纪要。\n原稿 {state.draft}")
    else:
        st.caption("今天暂没有待讨论的问题。随时可以在复盘会话里追加临时问题。")
        thread = state.thread
        prompt = f"请用 $relay-discussion 接续 {day}，读取当日清单，我想追加一个问题。\n原稿 {state.draft}"
    if thread:
        st.link_button("在 Codex 打开复盘会话", f"codex://threads/{thread}")
    st.caption("复制接续语到 Codex。原会话不可用时，可在本项目新开复盘会话，授权保存当日讨论后继续。")
    st.code(prompt, language="text")
    if not home:
        confirmed = {decision["target"] for decision in state.decisions}
        st.caption("　".join(f"{label} · {'已确认' if target in confirmed else '未确认'}"
                             for target, label in DECISIONS.items()))
        for decision in state.decisions:
            st.text(f"{DECISIONS[decision['target']]}　{decision['decision']}")


@st.fragment(run_every=3)
def render_review_home(trade_date: str) -> None:
    """Only the on-screen discussion refreshes. No full-page rerun or background job."""
    render_section_anchor("relay-discussion")
    state = load_review_discussion(trade_date)
    if state.status == "ready":
        with st.expander(f"💬 当日复盘讨论 · {fmt_date(trade_date)}", expanded=True):
            _render_discussion(trade_date, state, home=True)
    else:
        _render_discussion(trade_date, state, home=True)


@st.fragment(run_every=3)
def _render_review_report(trade_date: str) -> None:
    render_section_anchor("journal-report")
    report = load_review_report(trade_date)
    content, refresh = st.columns([5, 1])
    with refresh:
        st.button("重新读取报告", key="reload_review_report")
    with content:
        title = f"📄 本地 AI 复盘报告 · {fmt_date(trade_date)}"
        if report.status == "ready":
            with st.expander(f"{title} · 只读", expanded=True):
                state = load_review_discussion(trade_date, report)
                _render_discussion(trade_date, state, home=False)
                for section, (heading, body) in zip(SECTION_TITLES, report.sections):
                    st.markdown(f"**{heading}**")
                    # Even Markdown without unsafe HTML can load remote images.
                    st.text(body)
                    for item in state.questions:
                        if item["section"] == section:
                            _render_minutes(item)
        elif report.status == "missing":
            st.caption(f"{title}　暂无报告。会话生成 `review_reports/{trade_date}.json` 后将自动显示。")
        elif report.status == "date_mismatch":
            st.warning(f"{title}　报告日期与复盘日不符，已隐藏内容。请核对文件名和 trade_date。")
        elif report.status == "invalid":
            st.warning(f"{title}　报告格式无效。请核对 UTF-8 编码、JSON 模板和 64 KiB 大小限制。")
        else:
            st.warning(f"{title}　无法读取报告。请检查本地目录、文件类型和读取权限。")


def _remember_draft(editor_key: str, draft_key: str) -> None:
    """Keep edits outside the widget state that Streamlit drops on navigation."""
    st.session_state[draft_key] = st.session_state[editor_key]


def _request_intraday(trade_date: str, intraday: dict, revision: str) -> bool:
    codes = [code for key in ("missing_codes", "overflow_codes") for code in intraday.get(key, [])
             if isinstance(code, str) and code.isascii() and code.isdigit() and len(code) == 6]
    if not codes:
        return False
    code = st.selectbox("按需核对分时（单次一只）", codes, key=f"minute_code_{trade_date}")
    key = f"minute_extra_{trade_date}_{code}_{revision}"
    extra = st.session_state.get(key, False)
    if extra:
        st.warning(f"{trade_date} 已累计请求 10 只。再补 {code} 将超出范围，仅本次单独批准后联网。")
    label = f"批准本次超额补取 {code}" if extra else f"联网补取 {code} 分时"
    if not st.button(label, key=f"minute_sync_{trade_date}_{code}_{int(extra)}"):
        return False
    st.session_state.pop(key, None)
    status = sync_review_code(trade_date, code, approved=extra)
    if status == "approval_required":
        st.session_state[key] = True
        st.rerun()
    if status in ("cached", "synced"):
        return True
    st.warning(f"分时未能完成核对（{status}），请检查同日日线、缓存与任务日志。")
    return False


def _render_review_draft(trade_date: str, day_data: dict) -> None:
    """Show a separate local draft and expose only an explicit manual generator."""
    render_section_anchor("journal-auto-draft")
    st.subheader("🧾 本地盘后复盘草稿（独立于已确认报告）")
    st.caption("按当前选定交易日手动生成。重复运行去重，缺少成交资料只标待核，不覆盖报告或笔记。")
    draft = load_review_draft(trade_date)
    receipt = f"review_draft_saved_{trade_date}"
    saved_revision = st.session_state.pop(receipt, None)
    if draft.status == "ready" and saved_revision == draft.source_revision:
        st.success("本地草稿已生成或保持不变。")
    generate = st.button("生成 / 刷新本地五段草稿", key=f"generate_review_draft_{trade_date}")
    if generate or (draft.status == "ready" and _request_intraday(trade_date, draft.intraday or {}, draft.source_revision)):
        result = generate_review_draft(trade_date, day_data)
        if result.status in {"created", "updated", "deduped"}:
            # Rebuild the selector from the saved revision, including on the very first click.
            st.session_state[receipt] = result.source_revision
            st.rerun()
        else:
            st.warning("本地草稿生成失败，请核对选定日期和本机数据目录。")
    if draft.status == "ready":
        st.text(f"本地草稿生成时间 {draft.generated_at} · 补取只在点击联网按钮后执行")
        if draft.warnings:
            st.text("；".join(draft.warnings))
        for section, body in draft.sections:
            st.markdown(f"**{SECTION_TITLES[section]} · 草稿**")
            st.text(body)
    elif draft.status == "invalid":
        st.warning("已有草稿格式无效，已保留原文件，请先检查或备份后移出。")
    elif draft.status == "unreadable":
        st.warning("已有草稿无法读取，请检查本机目录和权限。")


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
    _render_review_draft(trade_date, day_data)
    zt_df = day_data["zt_pool"]
    promo_df = day_data["tier_promotions"]
    broken_high = build_broken_high_boards(day_data["prev_zt_pool"], min_yesterday_lb=2)

    col_brief, col_note = st.columns([1.05, 1.15])
    with col_brief:
        render_section_anchor("journal-brief")
        st.subheader("📋 系统盘后简报（适配飞书复制）")
        brief = generate_daily_brief(fmt_date(trade_date), summary, zt_df, promo_df, broken_high, day_data.get("prev_zt_pool"))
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
