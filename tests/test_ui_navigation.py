"""Offline guardrail tests for the v1.8.0 four-workspace navigation registry and sidebar TOC anchors."""

from __future__ import annotations

from pathlib import Path
import inspect
import re

from src.config import REPO_ROOT
from ui.common import PAGE_TOC_MAP, VIEW_LABELS, WORKSPACE_NAV
from ui.tab_dragon import render_custom_themes_tab, render_dragon_radar_tab
from ui.tab_market import (
    render_anomaly_tab,
    render_emotion_tab,
    render_journal_tab,
    render_kpi_header,
    render_relay_tab,
    render_theme_tab,
)
from ui.tab_strategy import render_strategy_tab
from ui.tab_sync import render_sync_center_tab, render_usage_and_settings_tab
from ui.tab_trades import render_trades_tab


def test_workspace_nav_structure_and_uniqueness():
    assert len(WORKSPACE_NAV) == 4
    expected_workspaces = [
        "📊 每日盘后复盘",
        "🐉 题材与龙头",
        "💼 实盘与策略",
        "⚙️ 数据与系统",
    ]
    assert list(WORKSPACE_NAV.keys()) == expected_workspaces

    seen_ids: set[str] = set()
    seen_labels: set[str] = set()
    for ws_name, sub_views in WORKSPACE_NAV.items():
        assert len(sub_views) >= 2, f"Workspace {ws_name} should expose at least 2 sub-views"
        for view_id, view_label in sub_views:
            assert view_id and view_id not in seen_ids, f"Duplicate or empty view_id: {view_id}"
            assert view_label and view_label not in seen_labels, f"Duplicate or empty view_label: {view_label}"
            seen_ids.add(view_id)
            seen_labels.add(view_label)

    assert set(VIEW_LABELS.keys()) == seen_ids
    assert set(VIEW_LABELS.values()) == seen_labels


def test_every_view_has_toc_and_matching_ui_anchors():
    all_view_ids = set(VIEW_LABELS.keys())
    assert set(PAGE_TOC_MAP.keys()) == all_view_ids

    ui_dir = REPO_ROOT / "ui"
    ui_source = "\n".join(p.read_text(encoding="utf-8") for p in sorted(ui_dir.glob("tab_*.py")))
    rendered_anchors = set(re.findall(r'render_section_anchor\(["\']([^"\']+)["\']\)', ui_source))

    for view_id, items in PAGE_TOC_MAP.items():
        assert items, f"Sub-view {view_id} has empty PAGE_TOC_MAP entry"
        for anchor_id, label in items:
            assert anchor_id and label
            assert anchor_id in rendered_anchors, (
                f"Anchor '{anchor_id}' declared in PAGE_TOC_MAP['{view_id}'] "
                "is missing render_section_anchor(...) in ui/tab_*.py"
            )


def test_app_dispatches_all_registered_views():
    app_source = (REPO_ROOT / "app.py").read_text(encoding="utf-8")
    for view_id in VIEW_LABELS:
        assert f'active_view_id == "{view_id}"' in app_source, (
            f"app.py does not dispatch registered sub-view '{view_id}'"
        )
    assert 'render_section_anchor("page-top")' in app_source
    assert "render_kpi_header(" in app_source
    assert "render_active_kline_dialog(" in app_source


def test_ui_render_entrypoints_import_and_signatures():
    expected_params = {
        render_kpi_header: ["trade_date", "summary", "prev_summary", "zt_df"],
        render_relay_tab: ["day_data", "trade_date"],
        render_anomaly_tab: ["day_data", "trade_date", "bypass_proxy"],
        render_emotion_tab: ["history_df", "trade_date"],
        render_journal_tab: ["trade_date", "day_data"],
        render_dragon_radar_tab: [],
        render_theme_tab: ["trade_date", "day_data"],
        render_custom_themes_tab: [],
        render_trades_tab: [],
        render_strategy_tab: [],
        render_sync_center_tab: ["selected_date", "bypass_proxy"],
        render_usage_and_settings_tab: ["bypass_proxy"],
    }
    for fn, params in expected_params.items():
        actual = list(inspect.signature(fn).parameters.keys())
        assert actual == params, f"{fn.__name__} signature mismatch: {actual} != {params}"

