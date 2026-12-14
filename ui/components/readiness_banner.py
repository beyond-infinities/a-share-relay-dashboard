"""Shared per-view data readiness guidance banner and 1-click async remediation trigger.

Consumes Phase 4A `DataReadinessReport` / `ReadinessHint` via WAL-fingerprinted read-only cache
(`ui.common.cached_data_readiness`), renders nothing when a view is `ready` (zero noise for
initialized workspaces), displays optional multi-step dependency progress (e.g. Dragon Radar's
3-step checklist with active bottleneck marker), and submits `ReadinessAction` pipelines through
`SyncJobManager` with busy-state button locking.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace

import streamlit as st

from src.config import get_default_bypass_proxy
from src.data_readiness import (
    DataReadinessReport,
    ReadinessAction,
    ReadinessStepStatus,
)
from src.pipeline import PipelineOptions
from ui.common import (
    VIEW_LABELS,
    cached_data_readiness,
    get_db_cache_fingerprint,
    get_sync_job_manager,
)
from ui.components.sync_actions import BACKFILL_LOOKBACK_OPTIONS, submit_async_feedback


_ACTIVE_RENDER_READINESS_REPORT: ContextVar[DataReadinessReport | None] = ContextVar(
    "_ACTIVE_RENDER_READINESS_REPORT",
    default=None,
)


@contextmanager
def bind_render_readiness_report(report: DataReadinessReport):
    """Bind a pre-fetched DataReadinessReport so top dedup and in-page banner share one snapshot."""
    token = _ACTIVE_RENDER_READINESS_REPORT.set(report)
    try:
        yield report
    finally:
        _ACTIVE_RENDER_READINESS_REPORT.reset(token)


def resolve_view_readiness_report(
    report: DataReadinessReport | None = None,
) -> DataReadinessReport:
    """Resolve explicit report, render-bound report, or WAL-cached readiness probe."""
    if report is not None:
        return report
    bound = _ACTIVE_RENDER_READINESS_REPORT.get()
    if bound is not None:
        return bound
    return cached_data_readiness(get_db_cache_fingerprint())


def _resolve_bypass_proxy(bypass_proxy: bool | None) -> bool:
    if bypass_proxy is not None:
        return bool(bypass_proxy)
    if "cfg_bypass_proxy" in st.session_state:
        return bool(st.session_state["cfg_bypass_proxy"])
    return bool(get_default_bypass_proxy())


def _resolve_lookback_choices(action: ReadinessAction) -> tuple[list[int], int]:
    default_days = max(5, int(action.adjustable_days_default or 30))
    min_days = 30 if action.action_id == "dragon_bootstrap_60d" else 5
    choices = sorted({int(d) for d in BACKFILL_LOOKBACK_OPTIONS if int(d) >= min_days} | {default_days})
    return choices, choices.index(default_days)


def _apply_selected_days(
    action: ReadinessAction,
    selected_days: int,
) -> tuple[str, str, PipelineOptions]:
    """Build immutable options/labels for user-adjusted lookback days without mutating cached hints."""
    default_days = int(action.adjustable_days_default or selected_days)
    n_days = int(selected_days)
    if n_days == default_days:
        return action.button_label, action.job_title, action.options

    btn_label = (
        action.button_label.replace(f"{default_days} 天", f"{n_days} 天")
        .replace(f"{default_days}天", f"{n_days}天")
    )
    if btn_label == action.button_label:
        btn_label = f"{action.button_label}（近 {n_days} 天）"

    job_title = (
        action.job_title.replace(f"{default_days} 天", f"{n_days} 天")
        .replace(f"{default_days}天", f"{n_days}天")
    )
    if job_title == action.job_title:
        job_title = f"{action.job_title}（近{n_days}天）"

    updated_opts = replace(
        action.options,
        history_lookback_days=n_days,
    )
    return btn_label, job_title, updated_opts


def _render_dependency_steps(steps: list[ReadinessStepStatus]) -> None:
    """Render multi-step readiness checklist highlighting the first incomplete bottleneck."""
    first_pending_idx: int | None = next(
        (idx for idx, step in enumerate(steps) if not step.done),
        None,
    )
    cols = st.columns(len(steps))
    for idx, step in enumerate(steps):
        if step.done:
            badge = "✅ 已就绪"
        elif idx == first_pending_idx:
            badge = "⏳ 当前卡点"
        else:
            badge = "⬜ 待前置完成"
        detail = f" · {step.current_text}" if step.current_text else ""
        cols[idx].markdown(f"**{step.label}**  \n`{badge}`{detail}")


def render_readiness_banner(
    view_id: str,
    *,
    report: DataReadinessReport | None = None,
    bypass_proxy: bool | None = None,
    key_prefix: str | None = None,
) -> bool:
    """Render an in-place data readiness guidance card when `view_id` is `missing` or `partial`.

    Returns `True` when a guidance banner was rendered, or `False` when `status == "ready"`
    (rendering zero elements so fully initialized workspaces experience zero visual clutter).
    """
    active_report = resolve_view_readiness_report(report)
    hint = active_report.get_hint(view_id)
    if hint is None or hint.status == "ready":
        return False

    resolved_bp = _resolve_bypass_proxy(bypass_proxy)
    prefix = key_prefix or f"readiness_{view_id}"
    action = hint.action

    missing_tag = f"（缺项：{hint.missing_summary}）" if hint.missing_summary else ""

    def _emit_alert(target: object, *, show_eta: bool = True) -> None:
        msg_body = f"**{hint.title}**{missing_tag}  \n{hint.reason}"
        if show_eta and action and action.eta_label:
            msg_body += f" · 预计耗时 {action.eta_label}"
        if hint.severity == "error":
            target.error(msg_body)
        elif hint.severity == "warning":
            target.warning(msg_body)
        else:
            target.info(msg_body)

    with st.container(border=True):
        if action is None:
            _emit_alert(st)
            if hint.steps:
                _render_dependency_steps(hint.steps)
            return True

        mgr = get_sync_job_manager()
        is_busy = bool(mgr.is_running())
        has_adjustable_days = action.adjustable_days_default is not None

        if has_adjustable_days:
            c_msg, c_days, c_btn = st.columns([3.1, 0.95, 1.55])
            last_act_key = f"{prefix}_last_action_id"
            prev_act_id = st.session_state.get(last_act_key)
            if prev_act_id is not None and prev_act_id != action.action_id:
                st.session_state.pop(f"{prefix}_days", None)
            st.session_state[last_act_key] = action.action_id
            choices, default_idx = _resolve_lookback_choices(action)
            selected_days = int(
                c_days.selectbox(
                    "回溯天数",
                    options=choices,
                    index=default_idx,
                    format_func=lambda d: f"近 {d} 天",
                    label_visibility="collapsed",
                    disabled=is_busy,
                    key=f"{prefix}_days",
                )
            )
            # The strategy report estimates only the default lookback.
            _emit_alert(c_msg, show_eta=view_id != "strategy" or selected_days == action.adjustable_days_default)
            raw_btn_label, job_title, effective_opts = _apply_selected_days(action, selected_days)
            detail_tag = f"{action.action_id}:{selected_days}d"
        else:
            c_msg, c_btn = st.columns([3.8, 1.8])
            _emit_alert(c_msg)
            raw_btn_label = action.button_label
            job_title = action.job_title
            effective_opts = action.options
            detail_tag = action.action_id

        btn_label = "⏳ 后台同步运行中..." if is_busy else raw_btn_label
        clicked = c_btn.button(
            btn_label,
            type="primary",
            use_container_width=True,
            disabled=is_busy,
            key=f"{prefix}_submit",
        )

        if hint.steps:
            _render_dependency_steps(hint.steps)

        if clicked and not is_busy:
            ok, info = mgr.submit_pipeline(
                job_title,
                effective_opts,
                bypass_proxy=resolved_bp,
                job_type="pipeline",
                trigger_source=action.trigger_source,
            )
            submit_async_feedback(
                ok,
                info,
                page_name=VIEW_LABELS.get(view_id, view_id),
                action_tag="readiness_fix_async",
                detail=detail_tag,
            )

    return True
