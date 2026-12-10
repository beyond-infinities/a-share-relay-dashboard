"""Backward-compatible facade re-exporting market review sub-views from `ui.tab_*` modules."""

from __future__ import annotations

from ui.tab_anomaly import render_anomaly_tab
from ui.tab_emotion import render_emotion_tab
from ui.tab_journal import render_journal_tab
from ui.tab_relay import render_kpi_header, render_relay_tab
from ui.tab_theme import render_theme_tab

__all__ = [
    "render_kpi_header",
    "render_relay_tab",
    "render_anomaly_tab",
    "render_emotion_tab",
    "render_theme_tab",
    "render_journal_tab",
]
