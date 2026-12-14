"""Shared non-disruptive feedback helper and top daily-bars gap warning banner."""

from __future__ import annotations

from typing import Any

import streamlit as st

from src.history_sync import DailyBarsGapStatus
from src.pipeline import PipelineOptions
from ui.common import fmt_date, get_sync_job_manager, track_action

BACKFILL_LOOKBACK_OPTIONS: tuple[int, ...] = (5, 7, 15, 30, 60, 90)


def _resolve_default_backfill_days(suggested_days: int) -> int:
    """Snap a suggested trading-day lookback to the nearest preset option >= suggestion."""
    try:
        target = max(1, int(suggested_days))
    except (TypeError, ValueError):
        return 30
    for opt in BACKFILL_LOOKBACK_OPTIONS:
        if opt >= target:
            return opt
    return BACKFILL_LOOKBACK_OPTIONS[-1]


def submit_async_feedback(
    ok: bool,
    info: Any,
    *,
    page_name: str,
    action_tag: str,
    detail: str | None = None,
    toast_message: str | None = None,
    rerun_on_ok: bool = True,
) -> None:
    """Record local telemetry, display a non-blocking Toast, and rerun on accepted async job."""
    if ok:
        title = getattr(info, "title", str(info))
        track_action(page_name, action_tag, title if detail is None else detail)
        msg = toast_message or f"🚀 已提交后台异步任务「{title}」，可自由切换其他页面！"
        st.toast(msg, icon="🚀")
        if rerun_on_ok:
            st.rerun()
    else:
        st.warning(str(info))


def render_daily_bars_gap_banner(
    gap_status: DailyBarsGapStatus,
    *,
    bypass_proxy: bool,
    has_market_data: bool = True,
    key_prefix: str = "top_gap",
    dismissible: bool = True,
    min_lookback_days: int | None = None,
) -> bool:
    """Render a top yellow warning banner when DuckDB daily_bars has a >7d gap needing backfill.

    Returns True when rendered and False when suppressed (up-to-date, short <=7d gap handled
    automatically by daily fast sync, completely empty brand-new workspace, or dismissed).
    """
    if not gap_status.needs_manual_backfill:
        return False
    # Brand-new completely empty workspace already shows the onboarding notice in app.py
    if gap_status.daily_bar_stock_count == 0 and not has_market_data:
        return False

    gap_sig = (gap_status.target_date, gap_status.bulk_max_date, int(gap_status.gap_trading_days))
    dismiss_key = f"_dismiss_{key_prefix}_sig"
    if dismissible and st.session_state.get(dismiss_key) == gap_sig:
        return False

    mgr = get_sync_job_manager()
    is_busy = mgr.is_running()
    if min_lookback_days is not None:
        min_lb = max(1, int(min_lookback_days))
        options = [opt for opt in BACKFILL_LOOKBACK_OPTIONS if opt >= min_lb]
        if not options:
            return False
    else:
        options = list(BACKFILL_LOOKBACK_OPTIONS)
    default_days = _resolve_default_backfill_days(gap_status.suggested_backfill_days)
    if default_days < options[0]:
        default_days = options[0]
    elif default_days not in options:
        default_days = options[-1]
    default_idx = options.index(default_days)

    with st.container(border=True):
        cols = st.columns([3.15, 0.9, 1.45, 0.42]) if dismissible else st.columns([3.3, 0.95, 1.45])
        c_msg, c_days, c_btn = cols[0], cols[1], cols[2]

        if gap_status.bulk_max_date:
            c_msg.warning(
                f"⚠️ **历史日线底座断档 {gap_status.gap_trading_days} 个交易日**"
                f"（全市场覆盖至 `{fmt_date(gap_status.bulk_max_date)}`，目标 `{fmt_date(gap_status.target_date)}`）。"
                "为保持每日盘后快同步秒级体验，超 7 天缺口建议一键后台补齐（断点自动跳过已最新股票）。"
            )
        elif gap_status.strategy_tier == "sparse_backfill":
            universe_cnt = max(int(gap_status.stock_meta_count or 0), int(gap_status.daily_bar_stock_count or 0))
            span_note = (
                f"，未达标区间 `{fmt_date(gap_status.missing_dates[0])}` ~ `{fmt_date(gap_status.missing_dates[-1])}`"
                if gap_status.missing_dates
                else ""
            )
            c_msg.warning(
                f"⚠️ **历史日线底座覆盖稀疏，截至 `{fmt_date(gap_status.target_date)}` 共有 {gap_status.gap_trading_days} 个交易日未达全市场覆盖阈值**"
                f"（当前仅缓存 {gap_status.daily_bar_stock_count}/{universe_cnt} 股{span_note}）。"
                "建议一键后台补齐近期全市场日线（断点自动跳过已最新股票）。"
            )
        else:
            c_msg.warning(
                "⚠️ **历史日线底座（DuckDB `daily_bars`）尚未初始化**"
                "（盘后池已有数据）。建议一键后台回溯近 N 天全市场日线，解锁前复权 K 线、异动监控与主线波段。"
            )

        n_days = c_days.selectbox(
            "回溯天数",
            options=options,
            index=default_idx,
            format_func=lambda d: f"近 {d} 天",
            label_visibility="collapsed",
            disabled=is_busy,
            key=f"{key_prefix}_days",
        )
        btn_label = f"⚡ 一键补充近 {int(n_days)} 天缺口" if not is_busy else "⏳ 后台同步中..."
        if c_btn.button(
            btn_label,
            type="primary",
            use_container_width=True,
            disabled=is_busy,
            key=f"{key_prefix}_submit",
        ) and not is_busy:
            opts = PipelineOptions(
                sync_eod=False,
                history_mode="recent_n_days",
                history_lookback_days=int(n_days),
                history_repair_gaps=False,
                sync_concepts=False,
                rebuild_waves=False,
                sync_5m=False,
                refresh_trades=False,
            )
            ok, info = mgr.submit_pipeline(
                f"⚡ 补充近{int(n_days)}天日线缺口",
                opts,
                bypass_proxy=bypass_proxy,
                job_type="pipeline",
                trigger_source=f"{key_prefix}_backfill",
            )
            telemetry_page = "前复权K线查看器" if str(key_prefix).startswith("dlg") else "顶部断档提示"
            submit_async_feedback(
                ok,
                info,
                page_name=telemetry_page,
                action_tag="gap_backfill_async",
                detail=f"recent_{int(n_days)}d",
                toast_message=f"🚀 已提交近 {int(n_days)} 天日线缺口后台补齐任务，断点自动跳过已最新股票！",
            )

        if dismissible and cols[3].button(
            "✖️",
            help="本次会话暂不提示",
            use_container_width=True,
            key=f"{key_prefix}_dismiss",
        ):
            st.session_state[dismiss_key] = gap_sig
            st.rerun()

    return True
