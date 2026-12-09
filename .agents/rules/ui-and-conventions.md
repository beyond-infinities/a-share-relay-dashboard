---
trigger: always_on
description: A-share UI visual conventions, Streamlit 1.68 layout safeguards, config-driven UI defaults, Plotly rules, and modular UI architecture.
---

# UI & Code Conventions

## 1. A-Share Visual Language

- **Colors**: Red (`#ef4444`) = Up / Profit / Hot / Danger; Green (`#22c55e`) = Down / Loss / Safe headroom; Orange (`#f59e0b`) = Divergence / Warning; Cyan (`#38bdf8`) = Freeze zone / Sell marker (`S`) / Limit-up line.
- **Percentages & Prices**:
  - Severe-anomaly deviations, T+1..T+5 headroom percentages, and related badges MUST display **2 decimal places** (`.2f%`); trigger ratios display **3 decimal places** (`.3f`); prices display **2 decimal places** (`¥xx.xx`).
  - Always display `数据日` when anomaly metrics can come from cached/blended daily bars so stale closes are never hidden.

## 2. Streamlit 1.68 & Modular Layout Rules

- **Keep `app.py` thin**: page UI logic MUST live in `ui/tab_*.py`, shared helpers/constants in `ui/common.py`.
- **Keep top-level navigation lazy**: NEVER revert top-level pages to `st.tabs()` (Streamlit runs every tab's queries on every click). Keep the top horizontal `st.radio` with `flex-wrap: wrap !important;` so narrow screens wrap cleanly without clipping.
- **Prevent header clipping**: keep `.block-container` `padding-top >= 3.0rem !important` and `h1/h2/h3` `line-height >= 1.35`.
- **Maintain the Left Sidebar Page TOC**: whenever adding or renaming a major section inside any `ui/tab_*.py`, add a matching `render_section_anchor("<id>")` and update `PAGE_TOC_MAP` in `ui/common.py` (links MUST use `target="_self"` + `.toc-anchor` `scroll-margin-top: 4.5rem`).
- **Freeze key table columns**: every wide stock table MUST pass `column_config=PINNED_STOCK_COLS` (`代码`, `名称` pinned).
- **Non-disruptive async feedback**: background sync progress and completion notifications MUST stay inside `@st.fragment(run_every=3)` (`render_async_sync_banner`) using `st.toast` + manual refresh button—never force an unexpected full-page `st.rerun()` while the user may be editing notes or inspecting charts.
- **Plotly charts**: always pass figures through `apply_chart_layout()` (`t=72` when title + legend both exist), and explicitly set `xaxis=dict(type="category")` on heatmaps, K-lines, and `MM-DD` date bars so Plotly never misparses strings into year-2000 dates.
- **Usage telemetry**: only record `page_view` on genuine page switches (`_last_tracked_page != active_page`) and explicit key user actions via `track_action()`. Keep telemetry 100% local in SQLite and fail-safe (`try/except`).
- **Config-driven UI defaults**: sidebar proxy default (`get_default_bypass_proxy()`), Tab 6 Webhook URL default (`get_default_webhook_url()`), and Tab 8 active storage path indicators MUST read from `src/config.py` (`load_local_config()`) rather than hardcoding personal machine preferences.
