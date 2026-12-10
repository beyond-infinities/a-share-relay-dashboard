"""Shared non-disruptive feedback helper for background SyncJobManager submissions."""

from __future__ import annotations

from typing import Any

import streamlit as st

from ui.common import track_action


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
