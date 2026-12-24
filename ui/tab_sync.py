"""Tab 8: Asynchronous Unified Data Sync Center, Split Stage 4 Jobs & Local Usage Telemetry."""

from __future__ import annotations

import json

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from src.config import load_local_config
from src.data_readiness import DataReadinessReport, get_starter_packs
from src.db import clear_usage_events, load_usage_summary
from src.experience_sync import project_job
from src.history_sync import rebuild_historical_emotion
from src.job_logger import JOB_TYPE_LABELS, load_persisted_job_logs, unavailable_label
from src.pipeline import PipelineOptions, PipelineReport, PipelineStepResult, run_single_day_refresh
from src.sync_meter import history_estimate, transfer_label
from src.trade_analytics import refresh_trade_round_trips
from ui.common import (
    CYAN,
    ORANGE,
    VIEW_LABELS,
    apply_chart_layout,
    cached_data_readiness,
    fmt_date,
    get_db_cache_fingerprint,
    get_sync_job_manager,
    render_section_anchor,
)
from ui.components.sync_actions import BACKFILL_LOOKBACK_OPTIONS, submit_async_feedback

_HISTORY_MODE_LABELS: dict[str, str] = {
    "smart_gap": "⚡ 智能增量日K（当日全市场 + ≤7天自动快补 · 推荐）",
    "today_tx": "📡 仅当日全市场日K（腾讯批量 · ~10秒）",
    "recent_n_days": "📅 近 N 天全市场断档回溯（Baostock · 断点续传）",
    "active_core": "🎯 核心活跃股近 N 天快补（~200-500股 · 秒级）",
    "trades_only": "💼 仅补齐交割单个股 K 线（快 · 几秒）",
    "full_market": "🏛️ 1–3 年全市场完整回测底座 + 全量情绪（17:30后）",
    "none": "跳过（不拉取日线）",
}

_SYNC_PRESETS: dict[str, dict] = {
    "daily_eod": {
        "label": "⚡ 每日盘后快同步 (15:35后 · 含当日日K)",
        "desc": "15:35后首选：今日涨跌停池+指数、当日全市场增量日K（断档≤7天自动分层快补，>7天仅补当日并顶部黄条提醒）、近15天增量F10多标签、交割单归因（耗时第四步已拆出）。",
        "sync_eod": True,
        "eod_days": 1,
        "eod_force": True,
        "history_mode": "smart_gap",
        "history_years": 3,
        "history_lookback_days": 30,
        "history_repair_gaps": False,
        "sync_concepts": True,
        "concept_lookback_days": 15,
        "concept_force": False,
        "rebuild_waves": False,
        "wave_mode": "incremental",
        "wave_incremental_days": 30,
        "sync_5m": False,
        "days_5m": 30,
        "refresh_trades": True,
    },
    "evening_full": {
        "label": "🌙 晚间近N天回溯同步 (17:30后 · 断点续传)",
        "desc": "近 3 天盘后池、全市场近 30 天日线断点回溯、增量情绪、F10、波段与归因。5 分钟线仅使用缓存。",
        "sync_eod": True,
        "eod_days": 3,
        "eod_force": False,
        "history_mode": "recent_n_days",
        "history_years": 3,
        "history_lookback_days": 30,
        "history_repair_gaps": False,
        "sync_concepts": True,
        "concept_lookback_days": 30,
        "concept_force": False,
        "rebuild_waves": True,
        "wave_mode": "incremental",
        "wave_incremental_days": 30,
        "sync_5m": False,
        "days_5m": 30,
        "refresh_trades": True,
    },
    "backfill_deep": {
        "label": "📥 深度回溯 / 全市场 1–3 年",
        "desc": "近 10 天盘后池、全市场 1–3 年日线与全量情绪重建、近 90 天活跃股 F10、近 30 天波段。5 分钟线仅使用缓存。",
        "sync_eod": True,
        "eod_days": 10,
        "eod_force": False,
        "history_mode": "full_market",
        "history_years": 3,
        "history_lookback_days": 30,
        "history_repair_gaps": False,
        "sync_concepts": True,
        "concept_lookback_days": 90,
        "concept_force": False,
        "rebuild_waves": True,
        "wave_mode": "incremental",
        "wave_incremental_days": 30,
        "sync_5m": False,
        "days_5m": 90,
        "refresh_trades": True,
    },
    "custom": {
        "label": "🛠️ 自定义勾选步骤",
        "desc": "自由组合下方 5 个同步阶段与参数，后台异步顺序执行。",
    },
}


def _apply_sync_preset() -> None:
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
        "history_lookback_days",
        "history_repair_gaps",
        "sync_concepts",
        "concept_lookback_days",
        "concept_force",
        "rebuild_waves",
        "wave_mode",
        "wave_incremental_days",
        "sync_5m",
        "days_5m",
        "refresh_trades",
    ):
        st.session_state[f"sc_{field}"] = cfg[field]


def _export_markdown(job: dict) -> str:
    """Use only the same controlled fields as the JSON download."""
    lines = [
        f"# {job['title']}",
        f"{job['id']} · {job['started']} · {job['status']} · {job['seconds']} 秒",
        f"{job['warnings']} 条告警 · {job['errors']} 项错误",
    ]
    if job["partial"]:
        lines.append("日志不完整，缺失信息待核。")
    if job["audit_failed"]:
        lines.append("任务日志未完整确认，请核对本地记录。")
    if job["partial_write"]:
        lines.append("部分数据已写入。")
    if job["unavailable"]:
        lines.append("未计算增减，库状态待核 · " + "、".join(job["unavailable"]))
    if job["download"]:
        lines.append(job["download"])
    for step in job["steps"]:
        state = "跳过" if step["skipped"] else "完成" if step["ok"] else "失败"
        notes = [step["stage"], state, f"{step['seconds']} 秒", step["transfer"], step["issue"]]
        if step["index_incomplete"]:
            notes.append("基准指数待核")
        if step["qfq_incomplete"]:
            notes.append("前复权待核")
        for key, label in (("dates", "已更新"), ("missing", "待核"), ("mismatched_dates", "来源错日")):
            if step[key]:
                notes.append(label + " " + "、".join(step[key]))
        lines.append(" · ".join(filter(None, notes)))
    lines.extend(f"{key} · {before} → {after}" for key, before, after in job["delta"])
    return "\n\n".join(lines)


@st.fragment(run_every=3)
def _render_live_job_history() -> None:
    """Live-updating background task card + persisted SQLite/JSONL job history & DB delta viewer."""
    mgr = get_sync_job_manager()
    history = mgr.get_history()

    if history:
        latest = history[0]
        with st.container(border=True):
            badge = {"running": "⏳ 运行中", "completed": "✅ 已完成", "failed": "⚠️ 有异常"}.get(latest.status, latest.status)
            type_lbl = JOB_TYPE_LABELS.get(latest.job_type, latest.job_type)
            st.markdown(
                f"**最新任务：{latest.title}** · `{type_lbl}` · `{badge}` · 启动 `{latest.started_at}` · 耗时 **{latest.elapsed_sec:.1f}s**"
            )
            if latest.updates_summary:
                st.caption(f"📌 **本次更新摘要**：{latest.updates_summary}")
            if label := unavailable_label(latest.db_delta):
                st.caption(label)
            if latest.status == "running":
                st.progress(latest.progress, text=f"{latest.stage} — {latest.detail}")
            if latest.report and latest.report.steps:
                for step in latest.report.steps:
                    icon = "⏸️" if step.metrics.get("blocked_by") else ("✅" if step.ok else "❌")
                    t_tag = f" ({step.elapsed_sec:.1f}s)" if step.elapsed_sec > 0 else ""
                    st.markdown(f"- {icon} **{step.stage}**{t_tag}：{step.summary}")
                    if transfer := transfer_label(step.metrics):
                        st.caption(transfer)
                if latest.report.warnings:
                    with st.expander(f"⚠️ 警告明细 ({len(latest.report.warnings)} 条)", expanded=False):
                        for w in latest.report.warnings[:15]:
                            st.write(f"- {w}")
            if latest.logs:
                with st.expander(f"📜 实时执行日志 ({len(latest.logs)} 行)", expanded=(latest.status == "running")):
                    st.code("\n".join(latest.logs[-30:]), language="text")
    else:
        st.caption("暂无后台异步任务执行记录。提交任意同步任务或单股补齐后，这里会实时展示进度并持久化落盘。")

    # Persisted job log history (survives app restarts; backed by SQLite sync_job_logs + monthly JSONL)
    cfg = load_local_config()
    st.markdown("**🗂️ 持久化任务历史与数据变更审计（重启不丢）**")
    st.caption(f"📁 双落盘位置：SQLite `sync_job_logs` + 结构化 JSONL 目录 `{cfg.log_dir}`")

    f1, f2, f3 = st.columns([1.2, 1.0, 1.0])
    sel_type = f1.selectbox(
        "按任务类型筛选",
        options=["all", *list(JOB_TYPE_LABELS.keys())],
        format_func=lambda k: "全部类型" if k == "all" else JOB_TYPE_LABELS.get(k, k),
        key="log_filter_type",
    )
    sel_status = f2.selectbox(
        "按状态筛选",
        options=["all", "completed", "failed"],
        format_func=lambda k: {"all": "全部状态", "completed": "✅ 已完成", "failed": "⚠️ 有异常"}[k],
        key="log_filter_status",
    )
    log_limit = f3.selectbox("显示条数", options=[20, 50, 100], index=0, key="log_filter_limit")

    persisted = load_persisted_job_logs(
        limit=int(log_limit),
        job_type=None if sel_type == "all" else sel_type,
        status=None if sel_status == "all" else sel_status,
    )
    if not persisted:
        st.info("当前筛选条件下暂无已落盘的历史任务日志。")
        return

    hist_rows = [
        {
            "任务ID": r.job_id,
            "启动时间": r.started_at,
            "类型": JOB_TYPE_LABELS.get(r.job_type, r.job_type),
            "来源": r.trigger_source,
            "任务名称": r.title,
            "状态": ("尚无结束回执" if r.status == "running" else
                   ("✅ 完成" if r.status == "completed" else "⚠️ 异常")
                   + (" · 日志待核" if r.extra.get("audit_failed") is True else "")),
            "耗时(s)": round(r.elapsed_sec, 1),
            "本次数据更新摘要": r.updates_summary or "-",
        }
        for r in persisted
    ]
    st.dataframe(pd.DataFrame(hist_rows), use_container_width=True, hide_index=True)

    rec_map = {r.job_id: r for r in persisted}
    sel_jid = st.selectbox(
        "选择一条历史记录查看数据变更 Diff、分步指标与导出报告",
        options=[r.job_id for r in persisted],
        format_func=lambda jid: f"[{rec_map[jid].started_at}] {rec_map[jid].title} ({rec_map[jid].status} · {rec_map[jid].elapsed_sec:.1f}s)",
        key="log_inspect_jid",
    )
    sel_rec = rec_map[sel_jid]
    with st.expander(f"🔎 任务详情与变更明细：{sel_rec.title} (`{sel_rec.job_id}`)", expanded=False):
        if sel_rec.status == "running":
            st.info("仅有启动记录，执行结果和写入范围待核。")
            return
        if sel_rec.extra.get("audit_failed") is True:
            st.warning("任务日志未完整确认，请核对本地记录。")
        changes = sel_rec.db_delta.get("changes") if isinstance(sel_rec.db_delta, dict) else {}
        if label := unavailable_label(sel_rec.db_delta):
            st.caption(label)
        if changes:
            st.markdown("**📊 本次数据更新变更明细 (Before → After)**")
            diff_rows = [
                {
                    "库指标": item.get("label", k),
                    "执行前": str(item.get("before", "-")),
                    "执行后": str(item.get("after", "-")),
                    "变化": f"{item['delta']:+,}" if isinstance(item.get("delta"), int) else "已更新",
                }
                for k, item in changes.items()
            ]
            st.dataframe(pd.DataFrame(diff_rows), use_container_width=True, hide_index=True)
        else:
            st.caption(f"本次变更摘要：{sel_rec.updates_summary or '无库体量变化'}")

        if sel_rec.steps:
            st.markdown("**🧩 分步执行结果**")
            for s in sel_rec.steps:
                ico = "⏸️" if (s.get("metrics") or {}).get("blocked_by") else ("✅" if s.get("ok", True) else "❌")
                t_s = f" ({float(s.get('elapsed_sec', 0)):.1f}s)" if s.get("elapsed_sec") else ""
                st.markdown(f"- {ico} **{s.get('stage', '')}**{t_s}：{s.get('summary', '')}")
                if transfer := transfer_label(s.get("metrics") or {}):
                    st.caption(transfer)

        if sel_rec.logs:
            st.markdown("**📜 原始执行日志**")
            st.code("\n".join(sel_rec.logs), language="text")

        safe_job = project_job(vars(sel_rec))
        ex1, ex2 = st.columns(2)
        ex1.download_button(
            "📥 导出结构化 JSON",
            data=json.dumps(safe_job, ensure_ascii=False, indent=2),
            file_name=f"sync_job_{safe_job['id']}.json",
            mime="application/json",
            use_container_width=True,
            key=f"dl_json_{sel_rec.job_id}",
        )
        ex2.download_button(
            "📝 导出 Markdown 报告",
            data=_export_markdown(safe_job),
            file_name=f"sync_job_{safe_job['id']}.md",
            mime="text/markdown",
            use_container_width=True,
            key=f"dl_md_{sel_rec.job_id}",
        )


def _submit_async_feedback(ok: bool, info, action_tag: str, detail: str | None = None) -> None:
    submit_async_feedback(ok, info, page_name="🔄 数据同步与任务", action_tag=action_tag, detail=detail)


def _render_cold_start_wizard(
    readiness: DataReadinessReport,
    *,
    mgr,
    is_busy: bool,
    bypass_proxy: bool,
) -> None:
    """Render the 3-tier cold-start onboarding wizard (auto-expanded on cold start, collapsed when ready)."""
    render_section_anchor("sync-wizard")
    m = readiness.metrics
    stage_notes = {
        "empty": "检测到本地数据库尚未初始化 · 推荐先跑档位 1（1–2 分钟立即可用）",
        "bootstrap": "基础底座尚未补齐 · 推荐按下方档位一键初始化",
        "starter_ready": "已完成极速上手 · 展开可一键升级标准实战包 / 3 年量化包",
        "short_term_ready": "短线实战已就绪 · 展开可一键升级 3 年完整量化回测包",
        "quant_ready": "3 年完整量化底座已就绪 · 已自动折叠，展开可随时按档补齐",
    }
    stage_note = stage_notes.get(readiness.overall_stage, "按需选择初始化档位")
    exp_title = (
        f"🧭 新手 3 档冷启动向导（{stage_note} · "
        f"{readiness.ready_view_count}/{readiness.total_view_count} 个视图就绪）"
    )

    with st.expander(exp_title, expanded=bool(readiness.is_cold_start)):
        st.caption(
            f"📌 3 个档位均采用**后台异步 + 断点续传**执行，永不覆盖你的复盘笔记、交割单与 `CUSTOM_*` 精选题材。"
            f" | 当前监管基准指数：**{m.index_codes_count}/4 条**（{m.index_days} 天）"
            f" | 全市场日线深度：**{m.daily_bars_bulk_days} 天**"
        )
        packs = get_starter_packs()
        cols = st.columns(len(packs))
        for col, pack in zip(cols, packs):
            is_rec = pack.pack_id == readiness.recommended_pack_id
            with col:
                with st.container(border=True):
                    st.markdown(f"#### {pack.title}")
                    if is_rec:
                        st.caption(f"⭐ **当前推荐** · {pack.badge} · 预计耗时：`{pack.eta_label}`")
                    else:
                        st.caption(f"{pack.badge} · 预计耗时：`{pack.eta_label}`")
                    st.markdown(pack.summary)
                    if estimate := history_estimate(m.stock_meta_count, pack.options.history_mode,
                                                    pack.options.history_lookback_days, pack.options.history_years):
                        st.caption(estimate)
                    st.markdown("\n".join(f"- {item}" for item in pack.includes))

                    if len(pack.unlocks_views) >= readiness.total_view_count:
                        unlock_txt = "全部 11 个子视图（5 分钟数据取决于已有缓存）"
                    else:
                        unlock_txt = "、".join(VIEW_LABELS.get(v, v) for v in pack.unlocks_views)
                    st.caption(f"🔓 解锁视图：{unlock_txt}")

                    btn_label = (
                        "⏳ 后台同步中..."
                        if is_busy
                        else f"🚀 一键启动档位 {pack.tier_num}（{pack.eta_label.split(' · ')[0]}）"
                    )
                    if st.button(
                        btn_label,
                        type="primary" if is_rec else "secondary",
                        use_container_width=True,
                        disabled=is_busy,
                        key=f"sc_wizard_run_{pack.pack_id}",
                    ):
                        ok, info = mgr.submit_pipeline(
                            pack.job_title,
                            pack.options,
                            bypass_proxy=bypass_proxy,
                            job_type="pipeline",
                            trigger_source=f"sync_center_wizard_{pack.pack_id}",
                        )
                        _submit_async_feedback(
                            ok,
                            info,
                            action_tag=f"wizard_{pack.pack_id}",
                            detail=(
                                f"tier={pack.tier_num},eod={pack.options.eod_days},"
                                f"hist={pack.options.history_mode}"
                            ),
                        )


def render_sync_center_tab(selected_date: str | None, bypass_proxy: bool) -> None:
    """Render Sync Center sub-view: Asynchronous Unified Pipeline, Split Stage 4 & Live Task Logs."""
    st.subheader("🔄 异步数据同步与任务管理")
    st.caption(
        "所有同步与重算均在**后台线程异步执行**，不阻塞你切页复盘；完成后页面右上角自动弹出 Toast 通知并在顶部提供一键刷新按钮。"
    )

    mgr = get_sync_job_manager()
    is_busy = mgr.is_running()

    # 1. Local database health dashboard (single WAL-cached read-only dual-DB probe)
    render_section_anchor("sync-health")
    readiness = cached_data_readiness(get_db_cache_fingerprint())
    m = readiness.metrics
    gap_status = readiness.gap_status

    m1, m2, m3, m4, m5, m6 = st.columns(6)
    m1.metric(
        "盘后复盘库",
        f"{m.eod_days} 天",
        delta=f"最新 {fmt_date(m.eod_max_date)}" if m.eod_max_date else "待初始化",
        delta_color="off",
    )
    m2_delta = (
        f"全市场至 {fmt_date(gap_status.bulk_max_date)} · {m.daily_bars_count:,}条"
        if gap_status.bulk_max_date
        else (f"{m.daily_bars_count:,} 条日线" if m.daily_bars_count else "待拉取")
    )
    m2.metric(
        "历史日线底座",
        f"{m.daily_bar_stock_count} 股",
        delta=m2_delta,
        delta_color="off",
    )
    m3.metric(
        "大盘情绪历史",
        f"{m.rebuilt_emotion_days} 天",
        delta=f"至 {fmt_date(m.rebuilt_emotion_max_date)}" if m.rebuilt_emotion_max_date else "-",
        delta_color="off",
    )
    m4.metric(
        "F10 多标签覆盖",
        f"{m.f10_stocks} 股",
        delta=f"有效概念 {m.active_concepts} 个",
        delta_color="off",
    )
    m5.metric(
        "自定义精选题材",
        f"{m.custom_themes} 个",
        delta=f"3日确认波段 {m.sustained_waves_count} 个",
        delta_color="off",
    )
    m6.metric(
        "剪枝5m分歧日",
        f"{m.bars_5m_pairs} 组",
        delta=f"龙头记录 {m.dragon_candidates_count:,} 条",
        delta_color="off",
    )

    if gap_status.daily_bar_stock_count > 0:
        if gap_status.gap_trading_days == 0:
            st.caption(
                f"日线达到批量覆盖门槛，至 `{fmt_date(gap_status.bulk_max_date)}`"
                f"（最新日覆盖 **{gap_status.latest_day_coverage:,}** / {gap_status.stock_meta_count or gap_status.daily_bar_stock_count:,} 股）。"
                "全市场回溯时再逐日逐股核实。"
            )
        elif m.daily_bars_bulk_days < 30 and gap_status.today_covered:
            st.caption(
                f"ℹ️ 当前已有 **{m.daily_bars_bulk_days}** 天全市场日线（已含最新日 `{fmt_date(gap_status.bulk_max_date)}`）；"
                "可在下方冷启动向导一键升级「档位 2 · 短线实战标准包」或在②卡片回溯近 30~60 天解锁 30 日异动与主线波段。"
            )
        elif not gap_status.needs_manual_backfill:
            st.caption(
                f"ℹ️ 日线全市场覆盖滞后 **{gap_status.gap_trading_days}** 个交易日"
                f"（全市场至 `{fmt_date(gap_status.bulk_max_date)}`，目标 `{fmt_date(gap_status.target_date)}`）；"
                "执行「⚡ 每日盘后快同步」将自动分层快补（1天仅腾讯批量，2–7天核心活跃股+全市场快照）。"
            )
        else:
            st.caption(
                f"⚠️ 日线全市场覆盖存在 **{gap_status.gap_trading_days}** 个交易日断档"
                f"（全市场至 `{fmt_date(gap_status.bulk_max_date)}`，目标 `{fmt_date(gap_status.target_date)}`）；"
                f"可在顶部黄条或下方②卡片选择「近 {gap_status.suggested_backfill_days} 天全市场断档回溯」一键后台补齐。"
            )

    cfg = load_local_config()
    cfg_badge = (
        f"已加载 `{cfg.config_file.name}`"
        if cfg.config_loaded and cfg.config_file is not None
        else "默认相对路径模式（未创建 `config.local.toml`）"
    )
    st.caption(
        f"⚙️ 当前本机配置：{cfg_badge} | "
        f"SQLite: `{cfg.market_db_path}` | DuckDB: `{cfg.history_db_path}` | "
        f"默认代理：**{'直连' if cfg.bypass_proxy else '系统代理'}**"
    )

    st.divider()

    # 1.5 Cold-start 3-tier onboarding wizard (auto-collapsed once data is ready)
    _render_cold_start_wizard(readiness, mgr=mgr, is_busy=is_busy, bypass_proxy=bypass_proxy)

    st.divider()

    # Initialize preset state once (and safely backfill new Phase 3B keys on existing sessions)
    if "sc_initialized" not in st.session_state:
        st.session_state["sc_preset"] = "daily_eod"
        _apply_sync_preset()
        st.session_state["sc_initialized"] = True
    st.session_state.setdefault("sc_history_lookback_days", 30)
    st.session_state.setdefault("sc_history_repair_gaps", False)
    st.session_state.setdefault("sc_history_years", 3)
    if st.session_state.get("sc_history_mode") not in _HISTORY_MODE_LABELS:
        st.session_state["sc_history_mode"] = "smart_gap"

    render_section_anchor("sync-pipeline")
    st.markdown("### 1️⃣ 统一异步流水线编排")
    preset_key = st.radio(
        "快捷场景预设（日常盘后快同步已将耗时的第四步解耦出去，秒级完成）",
        options=list(_SYNC_PRESETS.keys()),
        format_func=lambda k: _SYNC_PRESETS[k]["label"],
        horizontal=True,
        key="sc_preset",
        on_change=_apply_sync_preset,
    )
    st.caption(
        f"📋 {_SYNC_PRESETS[preset_key]['desc']} | 当前网络：**{'直连 (绕过代理)' if bypass_proxy else '跟随系统代理'}**"
    )

    r1_c1, r1_c2, r1_c3 = st.columns(3)
    with r1_c1:
        with st.container(border=True):
            sync_eod = st.checkbox("① 盘后涨跌停池与指数 (market.db)", key="sc_sync_eod")
            eod_days = st.slider("回溯交易日数", min_value=1, max_value=20, step=1, key="sc_eod_days", disabled=not sync_eod)
            eod_force = st.checkbox("强制覆盖重抓已有交易日", key="sc_eod_force", disabled=not sync_eod)

    with r1_c2:
        with st.container(border=True):
            history_mode = st.selectbox(
                "② 历史日线底座 (DuckDB)",
                options=list(_HISTORY_MODE_LABELS.keys()),
                format_func=lambda m: _HISTORY_MODE_LABELS[m],
                key="sc_history_mode",
            )
            if history_mode in ("recent_n_days", "active_core"):
                history_lookback_days = st.selectbox(
                    "回溯交易日窗口",
                    options=list(BACKFILL_LOOKBACK_OPTIONS),
                    format_func=lambda d: f"近 {d} 个交易日" + (" (默认)" if d == 30 else ""),
                    key="sc_history_lookback_days",
                )
                history_repair_gaps = st.checkbox(
                    "强制重拉整个窗口（增加流量）",
                    key="sc_history_repair_gaps",
                    help="全市场回溯默认按交易日补缺，勾选会重新下载已有记录。",
                )
                history_years = int(st.session_state.get("sc_history_years", 3))
            elif history_mode in ("trades_only", "full_market"):
                history_years = st.number_input(
                    "历史回溯年数",
                    min_value=1,
                    max_value=5,
                    step=1,
                    key="sc_history_years",
                )
                if history_mode == "full_market":
                    history_repair_gaps = st.checkbox(
                        "强制重拉整个窗口（增加流量）",
                        key="sc_history_repair_gaps",
                        help="默认断点续传跳过已最新股票；勾选后将强制重拉窗口内全部股票。",
                    )
                else:
                    history_repair_gaps = bool(st.session_state.get("sc_history_repair_gaps", False))
                history_lookback_days = int(st.session_state.get("sc_history_lookback_days", 30))
            else:
                history_years = int(st.session_state.get("sc_history_years", 3))
                history_lookback_days = int(st.session_state.get("sc_history_lookback_days", 30))
                history_repair_gaps = bool(st.session_state.get("sc_history_repair_gaps", False))
                if history_mode == "smart_gap":
                    st.caption("根据覆盖缺口补当日或核心股。历史缺口请使用全市场回溯核对。")
                elif history_mode == "today_tx":
                    st.caption("仅走 qt.gtimg.cn 批量拉取当日收盘日K（15:00前自动拒写，停牌股自动防零价，增量重算情绪 <1s）。")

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
            )

    r2_c1, r2_c2 = st.columns([1.45, 1.0])
    with r2_c1:
        with st.container(border=True):
            w_l, w_r = st.columns(2)
            rebuild_waves = w_l.checkbox("④-A 重算概念波段与 Top-3 龙头评分", key="sc_rebuild_waves")
            w_r.caption("5 分钟线已暂停随批次下载，仅使用已有缓存。")
            wm_l, wm_r = st.columns(2)
            wave_mode = wm_l.selectbox(
                "波段重算模式",
                options=["incremental", "full"],
                format_func=lambda m: "近 N 天活跃窗口增量 (快)" if m == "incremental" else "全量 3 年完整重建 (慢)",
                key="sc_wave_mode",
                disabled=not rebuild_waves,
            )
            wave_inc_days = wm_r.number_input(
                "增量窗口天数",
                min_value=10,
                max_value=120,
                step=10,
                key="sc_wave_incremental_days",
                disabled=not rebuild_waves or (wave_mode != "incremental"),
            )

    with r2_c2:
        with st.container(border=True):
            refresh_trades = st.checkbox("⑤ 刷新交割单大盘情绪/板块/K线归因", key="sc_refresh_trades")
            st.caption("结合最新盘后池与 DuckDB 历史日线，自动更新交割单买入日情绪分、板块排名、B/S 诊断与卖后 3 日走势。")

    if estimate := history_estimate(m.stock_meta_count, history_mode, history_lookback_days, history_years):
        st.caption(estimate)
    any_selected = bool(
        sync_eod or (history_mode != "none") or sync_concepts or rebuild_waves or refresh_trades
    )
    if st.button(
        "🚀 后台异步执行勾选的同步流程" if not is_busy else "⏳ 后台已有同步任务运行中...",
        type="primary",
        use_container_width=True,
        disabled=(not any_selected) or is_busy,
        key="btn_run_unified_pipeline",
    ):
        opts = PipelineOptions(
            sync_eod=bool(sync_eod),
            eod_days=int(eod_days),
            eod_force=bool(eod_force),
            history_mode=str(history_mode),
            history_years=int(history_years),
            history_lookback_days=int(history_lookback_days),
            history_repair_gaps=bool(history_repair_gaps),
            sync_concepts=bool(sync_concepts),
            concept_lookback_days=int(concept_lookback_days),
            concept_force=bool(concept_force),
            rebuild_waves=bool(rebuild_waves),
            wave_mode=str(wave_mode),
            wave_incremental_days=int(wave_inc_days),
            sync_5m=False,
            refresh_trades=bool(refresh_trades),
        )
        title = _SYNC_PRESETS[preset_key]["label"].split(" (")[0]
        ok, info = mgr.submit_pipeline(
            title,
            opts,
            bypass_proxy=bypass_proxy,
            job_type="pipeline",
            trigger_source=f"sync_center_{preset_key}",
        )
        _submit_async_feedback(ok, info, f"pipeline_{preset_key}")

    st.divider()
    render_section_anchor("sync-stage4")
    st.markdown("### 2️⃣ 第四步独立异步专区 & 单步精准维护")
    st.caption("将耗时的「概念波段重算」与「剪枝 5 分钟 VWAP」彻底拆出，需要看龙头雷达或补分歧日 5m 时单独点跑，全程后台运行不阻塞。")

    d1, d2, d3 = st.columns([1.1, 1.3, 1.0])
    with d1:
        if st.button(
            "⚡ 独立异步：近30天波段增量重算",
            use_container_width=True,
            disabled=is_busy or (m.active_concepts == 0),
            help="仅重算最近30天活跃主线波段与龙头评分，历史波段完整保留，不跑全量3年",
        ):
            ok, info = mgr.submit_pipeline(
                "⚡ 近30天波段增量重算",
                PipelineOptions(
                    sync_eod=False,
                    history_mode="none",
                    sync_concepts=False,
                    rebuild_waves=True,
                    wave_mode="incremental",
                    wave_incremental_days=30,
                    sync_5m=False,
                    refresh_trades=False,
                ),
                job_type="stage4",
                trigger_source="sync_center_stage4",
            )
            _submit_async_feedback(ok, info, "stage4_wave_inc30")

    with d2:
        p5_a, p5_b = st.columns([1.4, 0.8])
        standalone_5m_days = p5_b.number_input("天数", min_value=10, max_value=180, value=30, step=10, key="sa_5m_days", label_visibility="collapsed")
        if p5_a.button(
            f"⏱️ 独立异步：剪枝5m同步(近{int(standalone_5m_days)}天)",
            use_container_width=True,
            disabled=is_busy or (m.active_concepts == 0),
            help="仅拉取近 N 天主线分歧日缺失的 5 分钟 K 线并增量重算龙头分",
        ):
            ok, info = mgr.submit_pipeline(
                f"⏱️ 剪枝5m同步(近{int(standalone_5m_days)}天)",
                PipelineOptions(
                    sync_eod=False,
                    history_mode="none",
                    sync_concepts=False,
                    rebuild_waves=True,
                    wave_mode="incremental",
                    wave_incremental_days=max(30, int(standalone_5m_days)),
                    sync_5m=True,
                    days_5m=int(standalone_5m_days),
                    refresh_trades=False,
                ),
                job_type="stage4",
                trigger_source="sync_center_stage4",
            )
            _submit_async_feedback(ok, info, "stage4_sync_5m")

    with d3:
        if st.button(
            "🧱 独立异步：全量3年波段重建",
            use_container_width=True,
            disabled=is_busy or (m.active_concepts == 0),
            help="完整重算 3 年全历史概念波段（仅大批量新增概念或首次初始化时需要）",
        ):
            ok, info = mgr.submit_pipeline(
                "🧱 全量3年波段重建",
                PipelineOptions(
                    sync_eod=False,
                    history_mode="none",
                    sync_concepts=False,
                    rebuild_waves=True,
                    wave_mode="full",
                    sync_5m=False,
                    refresh_trades=False,
                ),
                job_type="stage4",
                trigger_source="sync_center_stage4",
            )
            _submit_async_feedback(ok, info, "stage4_wave_full")

    b1, b2, b3 = st.columns(3)
    with b1:
        if st.button(
            f"♻️ 异步刷新当前日 ({fmt_date(selected_date) if selected_date else '无'})",
            use_container_width=True,
            disabled=is_busy or (not selected_date),
        ):
            td_target = str(selected_date)

            def _run_refresh_day(cb):
                cb("刷新单日收盘", 0.3, f"重新拉取 {fmt_date(td_target)} ...")
                return run_single_day_refresh(td_target, bypass_proxy=bypass_proxy)

            ok, info = mgr.submit_task(
                f"♻️ 刷新 {fmt_date(td_target)}",
                _run_refresh_day,
                job_type="maintenance",
                trigger_source="sync_center_maint",
                params={"trade_date": td_target},
            )
            _submit_async_feedback(ok, info, "maint_refresh_day")

    with b2:
        if st.button(
            "📐 异步重算全量3年情绪",
            use_container_width=True,
            disabled=is_busy or (m.daily_bars_count == 0),
            help="显式全量重算 3 年历史大盘情绪与行业热度（日常近 N 天回溯已自动走 <1s 增量重算）",
        ):
            def _run_emo(cb):
                cb("重算3年情绪", 0.3, "正在基于 DuckDB 日线重建全市场情绪与行业热度...")
                days_cnt = rebuild_historical_emotion()
                return PipelineReport(
                    steps=[PipelineStepResult("重算3年大盘情绪", True, f"已重算 {days_cnt} 个交易日")]
                )

            ok, info = mgr.submit_task(
                "📐 重算3年大盘情绪",
                _run_emo,
                job_type="maintenance",
                trigger_source="sync_center_maint",
            )
            _submit_async_feedback(ok, info, "maint_rebuild_emotion")

    with b3:
        if st.button(
            "💼 异步刷新交割单归因",
            use_container_width=True,
            disabled=is_busy,
        ):
            def _run_tr(cb):
                cb("刷新交割单归因", 0.3, "重新撮合 FIFO 回合并关联情绪/板块/K线诊断...")
                cnt = refresh_trade_round_trips()
                return PipelineReport(
                    steps=[PipelineStepResult("刷新交割单归因", True, f"已刷新 {cnt} 笔交易回合")]
                )

            ok, info = mgr.submit_task(
                "💼 刷新交割单归因",
                _run_tr,
                job_type="maintenance",
                trigger_source="sync_center_maint",
            )
            _submit_async_feedback(ok, info, "maint_refresh_trades")

    st.divider()
    render_section_anchor("sync-logs")
    st.markdown("### 3️⃣ 后台任务实时日志与历史")
    _render_live_job_history()

    with st.expander("🤖 自动化脚本说明（可选：配合 Windows 任务计划程序定时运行）", expanded=False):
        st.markdown(
            """
            日常交互复盘已全部整合到本页面的 **异步数据同步与任务管理**。
            如需每天收盘后无人值守静默运行，项目 `scripts/` 目录保留以下 CLI 入口：
            - `scripts/sync_history.bat`（`python -m src.history_sync`）：断点续传全市场日线并重建 3 年情绪
            - `scripts/sync_concepts.bat`（`python -m src.concept_sync`）：F10 现代概念多标签增量打标
            - `scripts/sync_5m_pruned.bat`（`python -m src.theme_engine`）：核心主线分歧日剪枝 5 分钟线同步
            """
        )


def render_usage_and_settings_tab(bypass_proxy: bool) -> None:
    """Render Usage Telemetry & Machine-Local Config Status sub-view."""
    render_section_anchor("sys-usage")
    st.subheader("📊 本地使用频次统计（数据驱动功能裁剪与演进）")
    st.caption(
        "纯本地记录在 `data/market.db`（`ui_usage_events` 表），零联网上传；跑 2–4 周后可依据真实高频页面决定下一阶段功能与架构演进。"
    )

    u_col1, _ = st.columns([1.2, 2.5])
    usage_days = u_col1.selectbox(
        "统计窗口",
        options=[7, 14, 30, 90],
        index=2,
        format_func=lambda d: f"最近 {d} 天",
        key="usage_days_sel",
    )
    u_sum = load_usage_summary(days=int(usage_days))

    uk1, uk2, uk3 = st.columns(3)
    uk1.metric("累计记录交互", f"{u_sum['total_events']} 次")
    uk2.metric("实际复盘活跃天数", f"{u_sum['active_days']} 天")
    top_page_name = str(u_sum["by_page"]["页面"].iloc[0]) if not u_sum["by_page"].empty else "暂无数据"
    uk3.metric("最高频页面", top_page_name)

    if not u_sum["by_page"].empty:
        uc_l, uc_r = st.columns([1.15, 1.0])
        with uc_l:
            bp = u_sum["by_page"].iloc[::-1]
            fig_u = go.Figure()
            fig_u.add_trace(go.Bar(y=bp["页面"], x=bp["切页次数"], name="切页浏览", orientation="h", marker_color=CYAN))
            fig_u.add_trace(go.Bar(y=bp["页面"], x=bp["功能操作次数"], name="功能操作", orientation="h", marker_color=ORANGE))
            apply_chart_layout(fig_u, title=f"近 {usage_days} 天各页面真实使用频次", height=320, barmode="stack")
            st.plotly_chart(fig_u, use_container_width=True)
        with uc_r:
            st.markdown("**各页面访问与操作明细**")
            st.dataframe(u_sum["by_page"], use_container_width=True, hide_index=True)

        if not u_sum["by_action"].empty:
            with st.expander(f"🔎 高频功能动作明细 (Top {len(u_sum['by_action'])})", expanded=False):
                st.dataframe(u_sum["by_action"], use_container_width=True, hide_index=True)

        if st.button("🗑️ 清空本地使用频次统计", key="btn_clear_usage"):
            clear_usage_events()
            st.info("已清空本地使用频次统计记录。")
            st.rerun()
    else:
        st.info("刚刚开启统计，随着你日常切页与操作，这里会自动沉淀真实频次分布。")

    st.divider()
    render_section_anchor("sys-config")
    st.subheader("🔧 本机配置与网络环境（脱敏只读概览）")
    cfg = load_local_config()

    sc1, sc2, sc3, sc4 = st.columns(4)
    sc1.metric(
        "配置覆盖层",
        cfg.config_file.name if (cfg.config_loaded and cfg.config_file is not None) else "默认模式",
        delta="已加载本地覆盖" if cfg.config_loaded else "未创建 config.local.toml",
        delta_color="off",
    )
    sc2.metric(
        "当前会话网络模式",
        "直连 (绕过代理)" if bypass_proxy else "跟随系统代理",
        delta=f"配置默认：{'直连' if cfg.bypass_proxy else '系统代理'}",
        delta_color="off",
    )
    sc3.metric(
        "策略推送 Webhook",
        "已配置 (脱敏)" if cfg.webhook_url else "未配置",
        delta="在策略实验室生效",
        delta_color="off",
    )
    sc4.metric(
        "Git 推送目标",
        f"{cfg.git_remote_name}/{cfg.git_default_branch}",
        delta="终端可用 python -m src.config 核查",
        delta_color="off",
    )

    with st.container(border=True):
        st.markdown(
            f"- **SQLite 路径**：`{cfg.market_db_path}`（存在：`{cfg.market_db_path.exists()}`）\n"
            f"- **DuckDB 路径**：`{cfg.history_db_path}`（存在：`{cfg.history_db_path.exists()}`）\n"
            f"- **结构化任务日志目录**：`{cfg.log_dir}`（按月写入 `sync_jobs_YYYYMM.jsonl`）\n"
            "- **切换代理模式**：可随时展开左侧边栏 **「🔧 网络与本地库状态」** 勾选/取消 `直连模式 (绕过系统代理)`；如需修改永久默认值，请编辑根目录被 `.gitignore` 忽略的 `config.local.toml`（模板见 `config.local.example.toml`）。"
        )
