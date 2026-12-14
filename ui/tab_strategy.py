"""Tab 6: Python cross-sectional Strategy Lab (Make / Test / EOD Probe + Webhook)."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

from src.config import get_default_webhook_url
from src.data_readiness import DataHealthMetrics, DataReadinessReport, ReadinessHint, get_starter_pack
from src.db import load_strategy_runs, save_strategy_run, save_strategy_signals
from src.notifier import format_probe_markdown, send_webhook_notification
from src.strategies import STRATEGY_REGISTRY
from src.strategy_engine import BacktestConfig, run_backtest, run_eod_probe
from ui.common import (
    GREEN,
    RED,
    apply_chart_layout,
    attach_concept_tags,
    fmt_date,
    render_section_anchor,
    track_action,
)
from ui.components.readiness_banner import render_readiness_banner, resolve_view_readiness_report
from ui.components.tables import render_selectable_stock_table


def _render_strategy_readiness(report: DataReadinessReport, hint: ReadinessHint) -> None:
    """Adapt the guidance for this page without changing the shared report or its actions."""
    m = report.metrics
    action = hint.action
    if action and action.options.refresh_trades:
        # The complete pack also refreshes personal trade attribution. Keep it in the wizard.
        hint = replace(
            hint,
            action=None,
            title=(
                "历史情绪不足 5 个交易日，暂不能运行回测和信号探测"
                if hint.status == "missing" else "当前样本期偏短，仍可运行回测和信号探测"
            ),
            missing_summary="",
            reason=(
                f"全市场日线 {m.daily_bars_bulk_days} 天，历史情绪 {m.rebuilt_emotion_days} 天。"
                "如需用已有日线重建情绪，前往 **数据与系统 → 数据同步与任务 → 单步精准维护**，"
                "点击「📐 异步重算全量3年情绪」。"
            ),
        )
    elif hint.status == "missing":
        missing = []
        if not m.daily_bars_bulk_days:
            missing.append(
                f"仅有 {m.daily_bar_stock_count} 只股票的日线，未达全市场覆盖要求"
                if m.daily_bar_stock_count else "缺少全市场日线"
            )
        if m.rebuilt_emotion_days < 5:
            missing.append(f"历史情绪 {m.rebuilt_emotion_days}/5 个交易日")
        hint = replace(
            hint,
            title="暂不能运行回测和信号探测",
            missing_summary="，".join(missing),
            reason="先回补全市场日线，写入日线后会重算情绪。任务完成后请刷新查看。",
        )
    elif hint.recommended_pack_id == "full_quant_3y":
        hint = replace(hint, reason="可用现有样本运行回测和信号探测，也可回补日线延长样本期。")
    elif report.gap_status.today_covered and report.gap_status.needs_manual_backfill:
        hint = replace(
            hint,
            title="目标日日线已达覆盖要求，历史窗口仍有缺口",
            reason=(
                "普通回补会跳过已同步到最新的股票。修补历史缺口请在「数据同步与任务」②"
                "选择「近 N 天全市场断档回溯」，勾选「强力修补窗口内缺口」。"
            ),
        )

    banner_report = replace(report, view_hints={**report.view_hints, "strategy": hint})
    render_readiness_banner("strategy", report=banner_report)
    if hint.recommended_pack_id == "full_quant_3y":
        pack = get_starter_pack(hint.recommended_pack_id)
        with st.expander(f"可选 · {pack.title}（预计 {pack.eta_label}，会刷新个人交割单归因）"):
            st.markdown("前往 **数据与系统 → 数据同步与任务 → 新手 3 档冷启动向导**，选择档位 3。")
            st.markdown("\n".join(f"- {item}" for item in pack.includes))


def render_strategy_tab() -> None:
    """Render Tab 6: Python cross-sectional Strategy Lab (Make / Test / EOD Probe + Webhook)."""
    render_section_anchor("st-config")
    st.subheader("🧪 策略回测实验室与盘后信号探测 (Make → Test → Probe)")
    report = resolve_view_readiness_report()
    hint = report.get_hint("strategy")
    if hint and hint.status != "ready":
        _render_strategy_readiness(report, hint)

    # Both rebuilt_emotion_days and the original rebuilt_days count hist_market_daily rows.
    m = report.metrics
    if hint and hint.status in ("partial", "ready") and m.history_db_exists and m.rebuilt_emotion_days >= 5:
        _render_strategy_controls(m)
    _render_strategy_results()


def _render_strategy_controls(m: DataHealthMetrics) -> None:
    st.caption(
        f"🗄️ 本地样本：**{m.daily_bar_stock_count}** 只股票 / **{m.daily_bars_count:,}** 条日线 / "
        f"日线日期 **{fmt_date(m.daily_bars_min_date)} ~ {fmt_date(m.daily_bars_max_date)}** / "
        f"历史情绪 **{m.rebuilt_emotion_days}** 个交易日"
    )

    strat_keys = list(STRATEGY_REGISTRY.keys())
    sel_key = st.selectbox(
        "选择策略模型（可在 `src/strategies.py` 扩展自定义 Python 策略）",
        options=strat_keys,
        format_func=lambda k: STRATEGY_REGISTRY[k].title,
        key="strat_select",
    )
    strategy = STRATEGY_REGISTRY[sel_key]
    st.info(strategy.description)

    st.markdown("**1️⃣ 策略选股与情绪过滤参数**")
    params: dict = {}
    p_cols = st.columns(3)
    for idx, spec in enumerate(strategy.param_specs):
        col = p_cols[idx % 3]
        widget_key = f"sp_{strategy.name}_{spec.name}"
        if spec.kind == "bool":
            params[spec.name] = col.checkbox(spec.label, value=bool(spec.default), help=spec.help_text, key=widget_key)
        elif spec.kind == "int":
            params[spec.name] = col.number_input(
                spec.label,
                min_value=int(spec.min_val) if spec.min_val is not None else 0,
                max_value=int(spec.max_val) if spec.max_val is not None else 999,
                value=int(spec.default),
                step=int(spec.step or 1),
                help=spec.help_text,
                key=widget_key,
            )
        else:
            params[spec.name] = col.number_input(
                spec.label,
                min_value=float(spec.min_val) if spec.min_val is not None else 0.0,
                max_value=float(spec.max_val) if spec.max_val is not None else 999.0,
                value=float(spec.default),
                step=float(spec.step or 0.5),
                help=spec.help_text,
                key=widget_key,
            )

    st.markdown("**2️⃣ A股交易约束与回测区间**")
    min_d_dt = pd.to_datetime(m.daily_bars_min_date).date()
    max_d_dt = pd.to_datetime(m.daily_bars_max_date).date()
    default_start_dt = max(min_d_dt, max_d_dt - timedelta(days=365))

    e1, e2, e3, e4 = st.columns(4)
    bt_start = e1.date_input("回测开始日期", value=default_start_dt, min_value=min_d_dt, max_value=max_d_dt, key="bt_start")
    bt_end = e2.date_input("回测结束日期", value=max_d_dt, min_value=min_d_dt, max_value=max_d_dt, key="bt_end")
    entry_mode = e3.selectbox(
        "买入时机",
        options=["next_open", "signal_close"],
        format_func=lambda m: "次日开盘买入 (零未来函数)" if m == "next_open" else "信号日收盘/打板买入",
        key="bt_entry_mode",
    )
    exit_mode = e4.selectbox(
        "卖出时机",
        options=["close", "open"],
        format_func=lambda m: "持有到期收盘卖出" if m == "close" else "持有到期开盘卖出",
        key="bt_exit_mode",
    )

    e5, e6, e7, e8 = st.columns(4)
    hold_days = e5.number_input("基础持有交易日 (T+N)", min_value=1, max_value=10, value=1, step=1, key="bt_hold_days")
    max_positions = e6.number_input("最大同时持仓只数", min_value=1, max_value=10, value=3, step=1, key="bt_max_pos")
    max_open_gap = e7.number_input("次日最大高开过滤(%)", min_value=-5.0, max_value=20.0, value=7.5, step=0.5, help="次日开盘模式跳过高开超过此幅度的标的（默认过滤一字板与极端高开）", key="bt_max_gap")
    keep_zt = e8.checkbox("涨停续持 / 断板卖出", value=True, help="收盘卖出模式下，若到期日涨停则继续持有直到断板", key="bt_keep_zt")

    act1, act2, act3 = st.columns([1.2, 1.2, 1.0])
    run_bt_clicked = act1.button("🚀 运行历史回测 (Test)", type="primary", use_container_width=True)
    run_probe_clicked = act2.button("📡 探测最新收盘信号 (EOD Probe)", use_container_width=True)
    probe_date_input = act3.text_input("探测日期(留空=最新情绪日)", value="", placeholder="YYYYMMDD", key="probe_date_in")

    if run_bt_clicked:
        cfg = BacktestConfig(
            start_date=bt_start.strftime("%Y%m%d"),
            end_date=bt_end.strftime("%Y%m%d"),
            max_positions=int(max_positions),
            entry_mode=entry_mode,
            exit_mode=exit_mode,
            hold_days=int(hold_days),
            keep_holding_if_zt=bool(keep_zt),
            max_open_gap_pct=float(max_open_gap),
        )
        with st.spinner(f"正在使用本地样本回测 {strategy.title}..."):
            res = run_backtest(strategy, params, cfg)
            st.session_state["last_bt_result"] = res
            track_action("🧪 策略实验室", "run_backtest", strategy.name)

    if run_probe_clicked:
        target_pd = probe_date_input.strip().replace("-", "") or None
        with st.spinner("正在执行盘后截面信号探测..."):
            p_td, p_mkt, p_df = run_eod_probe(strategy, params, trade_date=target_pd, top_n=15)
            if p_td:
                save_strategy_signals(p_td, strategy.name, p_df)
            st.session_state["last_probe_result"] = {
                "trade_date": p_td,
                "strategy_name": strategy.name,
                "strategy_title": strategy.title,
                "market_row": p_mkt,
                "signals": p_df,
            }
            track_action("🧪 策略实验室", "run_eod_probe", strategy.name)


def _render_strategy_results() -> None:
    bt_res = st.session_state.get("last_bt_result")
    render_section_anchor("st-bt-report")
    if bt_res is not None:
        st.divider()
        m = bt_res.metrics
        hdr_l, hdr_r = st.columns([3.0, 1.0])
        hdr_l.subheader(f"📊 回测报告：{bt_res.strategy_title} ({fmt_date(bt_res.config.start_date)} ~ {fmt_date(bt_res.config.end_date)})")
        if hdr_r.button("💾 保存本次回测记录", use_container_width=True):
            run_id = f"{bt_res.strategy_name}_{pd.Timestamp.now().strftime('%Y%m%d_%H%M%S')}"
            save_strategy_run(
                run_id=run_id,
                strategy_name=bt_res.strategy_name,
                params={**bt_res.params, "entry_mode": bt_res.config.entry_mode, "hold_days": bt_res.config.hold_days, "keep_zt": bt_res.config.keep_holding_if_zt},
                start_date=bt_res.config.start_date,
                end_date=bt_res.config.end_date,
                metrics=m,
                equity_curve=bt_res.equity_curve,
            )
            track_action("🧪 策略实验室", "save_backtest_run", run_id)
            st.success(f"已保存回测记录 `{run_id}`")

        k1, k2, k3, k4, k5, k6 = st.columns(6)
        k1.metric("累计收益率", f"{m['total_return_pct']:+.2f}%", delta=f"期末 {m['final_equity']:,.0f}", delta_color="off")
        k2.metric("年化收益率", f"{m['annualized_return_pct']:+.2f}%", delta=f"夏普 {m['sharpe_ratio']:.2f}", delta_color="off")
        k3.metric("最大回撤", f"{m['max_drawdown_pct']:.2f}%")
        k4.metric("胜率", f"{m['win_rate']:.1f}%", delta=f"均幅 {m['avg_return_pct']:+.2f}%", delta_color="off")
        k5.metric("盈亏比 (PF)", f"{m['profit_factor']:.2f}")
        k6.metric("成交笔数", f"{m['trade_count']} 笔", delta=f"跳过不可买信号 {bt_res.skipped_signals}", delta_color="off")

        eq_df = bt_res.equity_curve
        if not eq_df.empty:
            eq_plot = eq_df.copy()
            eq_plot["date_lbl"] = eq_plot["trade_date"].apply(fmt_date)
            fig_eq = make_subplots(specs=[[{"secondary_y": True}]])
            fig_eq.add_trace(
                go.Scatter(x=eq_plot["date_lbl"], y=eq_plot["cum_return_pct"], name="累计收益率(%)", mode="lines", line=dict(color=RED, width=2.5)),
                secondary_y=False,
            )
            fig_eq.add_trace(
                go.Scatter(x=eq_plot["date_lbl"], y=eq_plot["drawdown_pct"], name="动态回撤(%)", mode="lines", fill="tozeroy", line=dict(color=GREEN, width=1.2), fillcolor="rgba(34,197,94,0.15)"),
                secondary_y=True,
            )
            apply_chart_layout(fig_eq, title="策略累计收益率与动态回撤曲线", height=320)
            fig_eq.update_yaxes(title_text="累计收益 %", secondary_y=False, zeroline=True, zerolinecolor="#475569")
            fig_eq.update_yaxes(title_text="回撤 %", secondary_y=True)
            st.plotly_chart(fig_eq, use_container_width=True)

        trades_df = bt_res.trades
        if not trades_df.empty:
            with st.expander(f"📋 回测逐笔成交明细 ({len(trades_df)} 笔) — 点击任意行看前复权 K 线", expanded=False):
                t_show = attach_concept_tags(trades_df, max_tags=4)
                t_show["信号日"] = t_show["signal_date"].apply(fmt_date)
                t_show["买入日"] = t_show["entry_date"].apply(fmt_date)
                t_show["卖出日"] = t_show["exit_date"].apply(fmt_date)
                render_selectable_stock_table(
                    t_show,
                    ["code", "name", "concept_tags", "信号日", "买入日", "卖出日", "entry_price", "exit_price", "holding_days", "net_pnl", "return_pct", "entry_emotion_phase", "entry_sector_rank", "reason"],
                    {
                        "code": "代码",
                        "name": "名称",
                        "concept_tags": "概念标签",
                        "entry_price": "买价",
                        "exit_price": "卖价",
                        "holding_days": "持有天",
                        "net_pnl": "净盈亏(元)",
                        "return_pct": "收益率(%)",
                        "entry_emotion_phase": "信号日情绪",
                        "entry_sector_rank": "板块排名",
                        "reason": "触发理由",
                    },
                    table_key="tbl_strat_bt_trades",
                    source="🧪 策略实验室",
                )

    probe_res = st.session_state.get("last_probe_result")
    render_section_anchor("st-probe")
    if probe_res is not None:
        st.divider()
        p_td = probe_res["trade_date"]
        p_mkt = probe_res["market_row"]
        p_df = probe_res["signals"]
        st.subheader(f"📡 盘后信号探测结果：{fmt_date(p_td)} · {probe_res['strategy_title']}")
        if p_mkt:
            st.caption(
                f"当日大盘情绪：{p_mkt.get('emotion_phase', '')}（评分 {float(p_mkt.get('emotion_score') or 0):.1f}） | "
                f"涨停 {int(p_mkt.get('zt_count') or 0)} 家 | 跌停 {int(p_mkt.get('dt_count') or 0)} 家 | 炸板率 {float(p_mkt.get('zb_rate') or 0):.1f}%"
            )
        if p_df.empty:
            st.info("该交易日未触发符合策略参数的候选标的。")
        else:
            st.caption("💡 点击任意候选股行即可弹出 1280px 前复权日 K 线查看器（含 MA3/5/7/20/30/250 与压线位）。")
            p_view = attach_concept_tags(p_df, max_tags=5)
            p_view["成交(亿)"] = (pd.to_numeric(p_view["amount"], errors="coerce") / 1e8).round(2)
            render_selectable_stock_table(
                p_view,
                ["code", "name", "industry", "concept_tags", "rank_by_zt", "lianban_count", "close", "pct_chg", "turnover", "成交(亿)", "score", "reason"],
                {
                    "code": "代码",
                    "name": "名称",
                    "industry": "行业",
                    "concept_tags": "概念标签",
                    "rank_by_zt": "板块排名",
                    "lianban_count": "连板",
                    "close": "收盘价",
                    "pct_chg": "涨幅(%)",
                    "turnover": "换手(%)",
                    "score": "综合分",
                    "reason": "命中理由",
                },
                table_key="tbl_strat_probe",
                source="🧪 策略实验室",
            )

        md_msg = format_probe_markdown(p_td, probe_res["strategy_title"], p_mkt, p_df)
        with st.expander("📤 可选：Webhook 机器人推送（飞书 / 企业微信 / 钉钉）", expanded=False):
            st.code(md_msg, language="markdown")
            w1, w2 = st.columns([2.5, 1.0])
            webhook_url = w1.text_input(
                "机器人 Webhook URL",
                value=get_default_webhook_url(),
                placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/...",
                key="probe_webhook_url",
            )
            if w2.button("📨 发送测试推送", use_container_width=True):
                ok, info = send_webhook_notification(
                    webhook_url,
                    title=f"{fmt_date(p_td)} {probe_res['strategy_title']}",
                    markdown_body=md_msg,
                )
                if ok:
                    save_strategy_signals(p_td, probe_res["strategy_name"], p_df, notified=1)
                    track_action("🧪 策略实验室", "webhook_push", probe_res["strategy_name"])
                    st.success(info)
                else:
                    st.error(info)

    saved_runs = load_strategy_runs(limit=20)
    if not saved_runs.empty:
        st.divider()
        with st.expander(f"🗂️ 已保存回测记录对比 ({len(saved_runs)} 条)", expanded=False):
            st.dataframe(
                saved_runs.rename(
                    columns={
                        "run_id": "记录ID",
                        "strategy_name": "策略名",
                        "start_date": "开始日",
                        "end_date": "结束日",
                        "total_return_pct": "总收益%",
                        "win_rate": "胜率%",
                        "profit_factor": "盈亏比",
                        "max_drawdown_pct": "最大回撤%",
                        "trade_count": "笔数",
                        "created_at": "保存时间",
                    }
                ),
                use_container_width=True,
                hide_index=True,
            )
