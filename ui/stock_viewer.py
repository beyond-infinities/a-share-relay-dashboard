"""Universal Forward-Adjusted (前复权) Daily K-Line Viewer — Plotly chart, wide modal & embedded panel.

Provides:
- `build_qfq_kline_figure`: Dual-panel Plotly K-line + MA3/5/7/20/30/250 + volume/turnover +
  severe-anomaly T+1 line + theme-wave highlight bands + QFQ-aligned B/S markers.
- `render_stock_kline_panel`: Reusable header + controls + chart + details panel (used both inside
  the 1280px wide modal and embedded directly inside `ui/tab_trades.py`).
- `handle_dataframe_stock_select`: Debounced single-row click handler for `st.dataframe(on_select="rerun")`
  so dismissing the modal never causes spurious re-opens on subsequent filter interactions.
- `request_stock_kline_dialog` & `render_active_kline_dialog`: Single global `@st.dialog` mount.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
import time
from typing import Any, Sequence

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st
from streamlit.errors import StreamlitAPIException

from src.history_store import load_sync_checkpoints
from src.history_sync import DailyBarsGapStatus
from src.job_logger import capture_db_state_snapshot, record_standalone_job_log
from src.kline_engine import (
    MA_WINDOWS,
    StockKlineBundle,
    clear_live_bar_cache,
    load_stock_kline_bundle,
    sync_single_stock_recent_bars,
)
import ui.common as _ui_common
from ui.common import (
    CYAN,
    GREEN,
    ORANGE,
    RED,
    SLATE,
    apply_chart_layout,
    bump_data_cache_version,
    cached_daily_bars_gap,
    cached_stock_kline_bundle,
    fmt_date,
    get_db_cache_fingerprint,
    track_action,
)
from ui.components.sync_actions import BACKFILL_LOOKBACK_OPTIONS, render_daily_bars_gap_banner

# Dark-theme A-share moving average visual palette
MA_STYLE_MAP: dict[int, tuple[str, str, float]] = {
    3: ("MA3", "#f8fafc", 1.2),
    5: ("MA5", "#facc15", 1.5),
    7: ("MA7", "#fb923c", 1.4),
    20: ("MA20", "#e879f9", 1.6),
    30: ("MA30", "#38bdf8", 1.6),
    250: ("MA250", "#a3e635", 2.0),
}

WINDOW_PRESETS: dict[str, int | None] = {
    "近 60 日": 60,
    "近 120 日": 120,
    "近 250 日": 250,
    "全 3 年": None,
}


def resolve_dataframe_row_selection_trigger(
    selected_rows: Sequence[int] | None,
    codes_in_order: Sequence[str],
    prev_selection: tuple[int, str] | None,
) -> tuple[str | None, tuple[int, str] | None]:
    """Pure state-transition guard preventing stale dataframe row selections from re-opening the modal.

    Returns `(trigger_code, next_stored_selection)`:
    - When selection is cleared (`[]`), resets stored selection to `None` without opening.
    - When selection matches `prev_selection` (unchanged across an unrelated rerun), returns `(None, prev_selection)`.
    - When selection changes to a new valid row, returns `(code, (row_idx, code))`.
    """
    if not selected_rows:
        return None, None
    try:
        row_idx = int(selected_rows[0])
    except (TypeError, ValueError):
        return None, prev_selection
    if row_idx < 0 or row_idx >= len(codes_in_order):
        return None, prev_selection

    raw_code = str(codes_in_order[row_idx] or "").strip()
    if not raw_code:
        return None, prev_selection
    code = raw_code.zfill(6)
    curr_sel = (row_idx, code)
    if curr_sel == prev_selection:
        return None, prev_selection
    return code, curr_sel


def request_stock_kline_dialog(code: str, *, source: str = "") -> None:
    """Queue a 1280px wide K-line dialog to open on the current script run."""
    c = str(code or "").strip()
    if not c:
        return
    c = c.zfill(6)
    st.session_state["_kline_dialog_code"] = c
    st.session_state["_kline_dialog_open"] = True
    track_action(source or "全局K线", "open_kline_viewer", c)


def handle_dataframe_stock_select(
    event: Any,
    df: pd.DataFrame,
    *,
    table_key: str,
    source: str,
    code_col: str = "code",
) -> None:
    """Process a single-row selection event from `st.dataframe(..., on_select='rerun')` safely."""
    if event is None or df.empty or code_col not in df.columns:
        return
    sel_obj = getattr(event, "selection", None)
    if sel_obj is None:
        return
    rows = getattr(sel_obj, "rows", None)
    if rows is None and isinstance(sel_obj, dict):
        rows = sel_obj.get("rows", [])

    codes = df[code_col].astype(str).tolist()
    last_map: dict[str, tuple[int, str] | None] = st.session_state.setdefault("_kline_tbl_last_sel", {})
    prev_sel = last_map.get(table_key)
    trigger_code, next_sel = resolve_dataframe_row_selection_trigger(rows, codes, prev_sel)
    last_map[table_key] = next_sel
    if trigger_code:
        request_stock_kline_dialog(trigger_code, source=source)


def _slice_bars_for_display(
    bars: pd.DataFrame,
    *,
    window_bars: int | None = 120,
    focus_start: str | None = None,
    focus_end: str | None = None,
) -> pd.DataFrame:
    """Slice pre-computed full QFQ bars to the requested display window without recomputing MAs."""
    if bars.empty:
        return bars.copy()

    if focus_start:
        f_start = str(focus_start).replace("-", "")
        f_end = str(focus_end or focus_start).replace("-", "")
        dates = bars["trade_date"].astype(str).tolist()
        # Expand at least 25 trading days before focus_start and 25 trading days after focus_end
        start_idx = 0
        for i, d in enumerate(dates):
            if d >= f_start:
                start_idx = max(0, i - 25)
                break
        end_idx = len(dates) - 1
        for i in range(len(dates) - 1, -1, -1):
            if dates[i] <= f_end:
                end_idx = min(len(dates) - 1, i + 25)
                break
        if end_idx < start_idx:
            start_idx = max(0, len(dates) - 120)
            end_idx = len(dates) - 1
        return bars.iloc[start_idx : end_idx + 1].copy().reset_index(drop=True)

    if window_bars is None or len(bars) <= int(window_bars):
        return bars.copy().reset_index(drop=True)
    return bars.tail(int(window_bars)).copy().reset_index(drop=True)


def build_qfq_kline_figure(
    bundle: StockKlineBundle,
    *,
    window_bars: int | None = 120,
    selected_mas: Sequence[int] = MA_WINDOWS,
    show_anomaly_line: bool = True,
    show_waves: bool = True,
    show_bs: bool = True,
    show_zt_markers: bool = True,
    show_turnover_line: bool = True,
    focus_start: str | None = None,
    focus_end: str | None = None,
    height: int = 520,
    title_override: str | None = None,
) -> go.Figure:
    """Build dual-panel forward-adjusted daily K-line figure with MAs, anomaly line, waves & B/S."""
    view = _slice_bars_for_display(
        bundle.bars,
        window_bars=window_bars,
        focus_start=focus_start,
        focus_end=focus_end,
    )
    fig = make_subplots(
        rows=2,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.04,
        row_heights=[0.74, 0.26],
        specs=[[{"secondary_y": False}], [{"secondary_y": True}]],
    )
    if view.empty:
        return apply_chart_layout(
            fig,
            title=title_override or f"{bundle.code} {bundle.name} 暂无本地日线",
            height=height,
            has_legend=False,
            xaxis=dict(type="category"),
        )

    # Always use YY-MM-DD so 250d / 3-year category labels never collide across calendar years
    view["date_lbl"] = view["trade_date"].apply(lambda d: fmt_date(str(d))[2:])
    date_to_lbl = dict(zip(view["trade_date"].astype(str), view["date_lbl"]))
    date_to_idx = {str(td): idx for idx, td in enumerate(view["trade_date"].astype(str))}
    view_min_td = str(view["trade_date"].iloc[0])
    view_max_td = str(view["trade_date"].iloc[-1])

    hover_texts = []
    for _, r in view.iterrows():
        pct_v = float(r["pct_chg"]) if pd.notna(r["pct_chg"]) else 0.0
        turn_v = float(r["turnover"]) if pd.notna(r["turnover"]) else 0.0
        amt_yi = float(r["amount"]) / 1e8 if pd.notna(r["amount"]) else 0.0
        extra = []
        if int(r["is_zt"]) == 1:
            lb = int(r["lianban_count"])
            extra.append(f"涨停({lb}板)" if lb >= 2 else "涨停")
        elif int(r["touched_zt"]) == 1:
            extra.append("炸板")
        elif int(r["is_dt"]) == 1:
            extra.append("跌停")
        if bool(r.get("is_live", False)):
            extra.append("实时快照")
        tag_str = f" | {' · '.join(extra)}" if extra else ""
        hover_texts.append(
            f"涨幅 {pct_v:+.2f}% | 换手 {turn_v:.2f}% | 成交 {amt_yi:.2f}亿{tag_str}"
        )

    # 1. Theme wave background bands (draw first so they sit behind candles)
    if show_waves and not bundle.waves.empty:
        visible_waves = bundle.waves[
            (bundle.waves["end_date"].astype(str) >= view_min_td)
            & (bundle.waves["launch_date"].astype(str) <= view_max_td)
        ].head(3)
        band_fills = [
            "rgba(245, 158, 11, 0.10)",
            "rgba(56, 189, 248, 0.08)",
            "rgba(168, 85, 247, 0.08)",
        ]
        view_dates = view["trade_date"].astype(str).tolist()
        for w_idx, (_, wr) in enumerate(visible_waves.iterrows()):
            l_dt = str(wr["launch_date"])
            e_dt = str(wr["end_date"])
            start_i = next((i for i, d in enumerate(view_dates) if d >= l_dt), 0)
            end_i = next((i for i in range(len(view_dates) - 1, -1, -1) if view_dates[i] <= e_dt), len(view_dates) - 1)
            if end_i < start_i:
                continue
            w_name = str(wr["concept_name"])
            if len(w_name) > 10:
                w_name = w_name[:10] + "…"
            fig.add_vrect(
                x0=start_i - 0.45,
                x1=end_i + 0.45,
                fillcolor=band_fills[w_idx % len(band_fills)],
                line_width=1,
                line_dash="dot",
                line_color="rgba(245, 158, 11, 0.35)" if w_idx == 0 else "rgba(56, 189, 248, 0.30)",
                annotation_text=f"🐉 {w_name}",
                annotation_position="top left",
                annotation_font=dict(size=11, color="#e2e8f0"),
                row=1,
                col=1,
            )

    # 2. Forward-adjusted Candlesticks
    fig.add_trace(
        go.Candlestick(
            x=view["date_lbl"],
            open=view["qfq_open"].round(2),
            high=view["qfq_high"].round(2),
            low=view["qfq_low"].round(2),
            close=view["qfq_close"].round(2),
            name="前复权日K",
            increasing_line_color=RED,
            increasing_fillcolor=RED,
            decreasing_line_color=GREEN,
            decreasing_fillcolor=GREEN,
            text=hover_texts,
        ),
        row=1,
        col=1,
    )

    # 3. Moving Averages (pre-computed on full 3-year QFQ series)
    for w in MA_WINDOWS:
        if w not in selected_mas:
            continue
        col_name = f"MA{w}"
        if col_name not in view.columns or view[col_name].isna().all():
            continue
        label, color, width = MA_STYLE_MAP[w]
        fig.add_trace(
            go.Scatter(
                x=view["date_lbl"],
                y=view[col_name],
                mode="lines",
                name=label,
                line=dict(color=color, width=width),
                hovertemplate=f"{label}: ¥%{{y:.2f}}<extra></extra>",
            ),
            row=1,
            col=1,
        )

    # 4. ZT & Broken-board subtle markers
    if show_zt_markers:
        zt_rows = view[view["is_zt"] == 1]
        if not zt_rows.empty:
            compact_mode = len(view) > 135
            zt_labels = [
                f"{int(lb)}板" if int(lb) >= 2 else "涨"
                for lb in zt_rows["lianban_count"].tolist()
            ]
            fig.add_trace(
                go.Scatter(
                    x=zt_rows["date_lbl"],
                    y=(zt_rows["qfq_high"] * 1.018).round(2),
                    mode="markers" if compact_mode else "markers+text",
                    name="涨停日",
                    text=zt_labels,
                    textposition="top center",
                    textfont=dict(size=10, color="#fca5a5"),
                    marker=dict(symbol="diamond", size=6, color=RED, line=dict(color="#111827", width=0.5)),
                    hovertemplate="涨停日: %{text}<extra></extra>",
                ),
                row=1,
                col=1,
            )
        zb_rows = view[view["touched_zt"] == 1]
        if not zb_rows.empty:
            fig.add_trace(
                go.Scatter(
                    x=zb_rows["date_lbl"],
                    y=(zb_rows["qfq_high"] * 1.015).round(2),
                    mode="markers",
                    name="炸板日",
                    marker=dict(symbol="circle-open", size=6, color=ORANGE, line=dict(width=1.5, color=ORANGE)),
                    hovertemplate="曾触及涨停(炸板)<extra></extra>",
                ),
                row=1,
                col=1,
            )

    # 5. Severe-anomaly T+1 trigger horizontal line
    anom = bundle.anomaly_info
    if show_anomaly_line and anom and anom.get("should_draw_line"):
        t1_px = float(anom["t1_price"])
        t1_pct = float(anom["t1_pct"])
        t1_ratio = float(anom["t1_ratio"])
        t1_rule = str(anom["t1_rule"])
        fig.add_hline(
            y=t1_px,
            line_dash="dash",
            line_color="#f43f5e",
            line_width=1.6,
            annotation_text=f"🚨 T+1异动压线 ¥{t1_px:.2f} ({t1_pct:+.2f}% / {t1_ratio:.3f}倍 [{t1_rule}])",
            annotation_position="top right",
            annotation_font=dict(size=11, color="#fda4af"),
            row=1,
            col=1,
        )

    # 6. Personal trade B/S markers (QFQ-aligned y-coordinate + raw execution price in hover)
    if show_bs and not bundle.executions.empty:
        sub_exec = bundle.executions[
            (bundle.executions["trade_date"].astype(str) >= view_min_td)
            & (bundle.executions["trade_date"].astype(str) <= view_max_td)
        ].copy()
        sub_exec["x_lbl"] = sub_exec["trade_date"].astype(str).map(date_to_lbl)
        sub_exec = sub_exec[sub_exec["x_lbl"].notna()]

        buys = sub_exec[sub_exec["side"] == "BUY"]
        if not buys.empty:
            buy_custom = [
                f"买入 | 真实价 ¥{float(r['raw_price']):.2f} | 前复权位 ¥{float(r['plot_price']):.2f} | "
                f"{int(r['quantity'])}股 | {r.get('trade_time') or '-'}"
                for _, r in buys.iterrows()
            ]
            fig.add_trace(
                go.Scatter(
                    x=buys["x_lbl"],
                    y=buys["plot_price"],
                    mode="markers+text",
                    name="买入 (B)",
                    text=["B"] * len(buys),
                    textposition="bottom center",
                    textfont=dict(size=11, color="#fde047"),
                    customdata=buy_custom,
                    hovertemplate="%{customdata}<extra></extra>",
                    marker=dict(symbol="triangle-up", size=12, color="#facc15", line=dict(color="#111827", width=1)),
                ),
                row=1,
                col=1,
            )

        sells = sub_exec[sub_exec["side"] == "SELL"]
        if not sells.empty:
            sell_custom = [
                f"卖出 | 真实价 ¥{float(r['raw_price']):.2f} | 前复权位 ¥{float(r['plot_price']):.2f} | "
                f"{int(r['quantity'])}股 | {r.get('trade_time') or '-'}"
                for _, r in sells.iterrows()
            ]
            fig.add_trace(
                go.Scatter(
                    x=sells["x_lbl"],
                    y=sells["plot_price"],
                    mode="markers+text",
                    name="卖出 (S)",
                    text=["S"] * len(sells),
                    textposition="top center",
                    textfont=dict(size=11, color="#7dd3fc"),
                    customdata=sell_custom,
                    hovertemplate="%{customdata}<extra></extra>",
                    marker=dict(symbol="triangle-down", size=12, color=CYAN, line=dict(color="#111827", width=1)),
                ),
                row=1,
                col=1,
            )

    # 7. Sub-panel: Turnover Amount (亿元) + optional Turnover Rate (%)
    vol_colors = [
        RED if float(c) >= float(o) else GREEN
        for c, o in zip(view["qfq_close"], view["qfq_open"])
    ]
    amt_yi_series = (view["amount"].fillna(0.0) / 1e8).round(2)
    fig.add_trace(
        go.Bar(
            x=view["date_lbl"],
            y=amt_yi_series,
            name="成交额(亿)",
            marker_color=vol_colors,
            opacity=0.72,
            hovertemplate="成交额: %{y:.2f} 亿<extra></extra>",
        ),
        row=2,
        col=1,
        secondary_y=False,
    )

    if show_turnover_line and view["turnover"].notna().any():
        fig.add_trace(
            go.Scatter(
                x=view["date_lbl"],
                y=view["turnover"].round(2),
                mode="lines",
                name="换手率(%)",
                line=dict(color=SLATE, width=1.3, dash="dot"),
                hovertemplate="换手率: %{y:.2f}%<extra></extra>",
            ),
            row=2,
            col=1,
            secondary_y=True,
        )

    title_text = title_override or (
        f"{bundle.code} {bundle.name} 前复权日 K 线 · 数据日 {fmt_date(bundle.data_max_date)}"
        f"{' (含腾讯实时)' if bundle.live_bar_used else ''}"
    )
    apply_chart_layout(
        fig,
        title=title_text,
        height=height,
        xaxis_rangeslider_visible=False,
        hovermode="x unified",
    )
    fig.update_xaxes(type="category", nticks=10)
    fig.update_yaxes(title_text="前复权价 (¥)", row=1, col=1)
    fig.update_yaxes(title_text="成交(亿)", row=2, col=1, secondary_y=False)
    fig.update_yaxes(title_text="换手%", showgrid=False, row=2, col=1, secondary_y=True)
    return fig


def render_stock_kline_panel(
    code: str,
    *,
    as_of_date: str | None = None,
    bypass_proxy: bool = True,
    key_prefix: str = "kv",
    focus_start: str | None = None,
    focus_end: str | None = None,
    height: int = 510,
    title_override: str | None = None,
) -> None:
    """Render full reusable forward-adjusted K-line panel (both inside modal and embedded views)."""
    c = str(code or "").strip().zfill(6)
    bundle = cached_stock_kline_bundle(
        c,
        as_of_date,
        bypass_proxy,
        get_db_cache_fingerprint(),
    )

    # 1. Top Identity Strip + 1-Click Gap Fill Action
    board_zh = {"MAIN": "主板", "CHINEXT": "创业板", "STAR": "科创板", "BSE": "北交所"}.get(bundle.board, bundle.board)
    hdr_l, hdr_r = st.columns([2.8, 1.2])
    with hdr_l:
        st.markdown(
            f"### {bundle.code} {bundle.name or '未知标的'} "
            f"`{bundle.industry or '未分类'}` · `{board_zh} {bundle.limit_pct:.0f}%`"
        )
        fresh_icon = "🟢" if (not bundle.missing_trade_days and not bundle.bars.empty) else "🟠"
        if bundle.live_bar_used:
            fresh_icon = "🔴"
        st.caption(f"{fresh_icon} **K线数据日**：`{fmt_date(bundle.data_max_date) if bundle.data_max_date else '-'}` · {bundle.freshness_note}")

    with hdr_r:
        need_gap_fill = bundle.bars.empty or len(bundle.missing_trade_days) > 0
        btn_label = "⚡ 一键补齐该股近 20 日线" if not bundle.bars.empty else "⚡ 立即拉取该股历史日线"
        if st.button(
            btn_label if need_gap_fill else "🔄 刷新该股最新日线",
            type="primary" if need_gap_fill else "secondary",
            use_container_width=True,
            key=f"{key_prefix}_sync_btn_{c}",
            help="单股极速走 Baostock 增量补齐至最新结算日并写回 DuckDB（约 0.5 秒）",
        ):
            with st.spinner(f"正在补齐 {c} {bundle.name} 最新日线..."):
                t_start = time.perf_counter()
                started_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                before_snap = capture_db_state_snapshot()
                try:
                    written, max_td = sync_single_stock_recent_bars(c)
                    clear_live_bar_cache(c)
                    bump_data_cache_version()
                    after_snap = capture_db_state_snapshot()
                    elapsed_s = time.perf_counter() - t_start
                    try:
                        record_standalone_job_log(
                            title=f"⚡ 单股日线补齐 ({c} {bundle.name})",
                            job_type="single_stock_kline",
                            trigger_source="kline_viewer",
                            status="completed",
                            started_at=started_str,
                            elapsed_sec=elapsed_s,
                            params={"code": c, "name": bundle.name},
                            steps=[
                                {
                                    "stage": "Baostock 单股日线补齐",
                                    "ok": True,
                                    "summary": f"写入 {written} 条日线（最新至 {fmt_date(max_td) if max_td else '-'}）",
                                    "elapsed_sec": round(elapsed_s, 2),
                                    "metrics": {"bars_written": int(written), "updated_codes": [c], "updated_tables": ["daily_bars", "sync_checkpoint"]},
                                }
                            ],
                            before_snap=before_snap,
                            after_snap=after_snap,
                            step_metrics={"bars_written": int(written), "updated_codes": [c], "updated_tables": ["daily_bars", "sync_checkpoint"]},
                            logs=[f"[{started_str[11:]}] 单股补齐 {c} {bundle.name} -> 写入 {written} 条（至 {max_td or '-'}）"],
                        )
                    except Exception:
                        pass
                    track_action("前复权K线查看器", "sync_single_stock_bars", f"{c}:{written}")
                    st.success(f"已写入 {written} 条日线（最新至 {fmt_date(max_td) if max_td else '-'}）")
                    st.rerun()
                except Exception as exc:
                    st.error(f"单股补齐失败: {exc}")

    if bundle.bars.empty:
        st.info(
            f"本地 `history.duckdb` 暂无 `{c}` 的历史日线（若为场内 ETF 可跳过；若为 A 股可点击右上方按钮一键拉取）。"
        )
        return

    # 2. Compact 4-KPI Summary Row
    latest = bundle.bars.iloc[-1]
    latest_close = float(latest["qfq_close"])
    latest_pct = float(latest["pct_chg"]) if pd.notna(latest["pct_chg"]) else 0.0
    latest_amt_yi = float(latest["amount"]) / 1e8 if pd.notna(latest["amount"]) else 0.0
    latest_turn = float(latest["turnover"]) if pd.notna(latest["turnover"]) else 0.0
    lb_cnt = int(latest["lianban_count"])

    k1, k2, k3, k4 = st.columns(4)
    k1.metric(
        "最新收盘 (前复权)",
        f"¥{latest_close:.2f}",
        delta=f"{latest_pct:+.2f}%" + (f" · {lb_cnt}连板" if lb_cnt >= 2 else (" · 涨停" if int(latest["is_zt"]) == 1 else "")),
    )
    k2.metric(
        "成交额 / 换手率",
        f"{latest_amt_yi:.2f} 亿",
        delta=f"换手 {latest_turn:.2f}%",
        delta_color="off",
    )

    anom = bundle.anomaly_info
    if anom:
        k3.metric(
            "严重异动 10日 / 30日偏离",
            f"{anom['dev_10d']:+.2f}% / {anom['dev_30d']:+.2f}%",
            delta=f"T+1空间 {anom['t1_pct']:+.2f}% ({anom['t1_ratio']:.3f}倍 · ¥{anom['t1_price']:.2f})",
            delta_color="inverse" if anom["zt_tomorrow_triggers"] or anom["triggered_10d"] or anom["triggered_30d"] else "off",
        )
    else:
        k3.metric("严重异动监管", "未触发 / 不适用", delta="ST、北交所或无基准指数", delta_color="off")

    wave_cnt = len(bundle.waves)
    trip_cnt = len(bundle.round_trips)
    if trip_cnt > 0:
        tot_pnl = float(bundle.round_trips["net_pnl"].fillna(0.0).sum())
        k4.metric(
            "主线波段 / 实盘回合",
            f"{wave_cnt} 波段 / {trip_cnt} 回合",
            delta=f"累计净盈亏 {tot_pnl:+,.0f} 元",
            delta_color="normal" if tot_pnl >= 0 else "inverse",
        )
    else:
        top_w = str(bundle.waves.iloc[0]["concept_name"]) if wave_cnt > 0 else "暂无入榜记录"
        k4.metric("主线波段入榜", f"{wave_cnt} 次", delta=top_w, delta_color="off")

    # 3. Full Overlapping Concept Tags Strip
    if bundle.concept_tags:
        st.caption(f"🏷️ **全部概念标签（可重叠，CUSTOM置顶）**：{'、'.join(bundle.concept_tags)}")

    # 4. Controls Row (Window + 6 MAs + Overlays) — all inside dialog fragment, zero main-page rerun
    win_options = (["回合区间"] if focus_start else []) + list(WINDOW_PRESETS.keys())
    default_win_idx = 0 if focus_start else win_options.index("近 120 日")

    c_win, c_ma = st.columns([1.25, 2.35])
    sel_win = c_win.radio(
        "K线周期窗口",
        options=win_options,
        index=default_win_idx,
        horizontal=True,
        key=f"{key_prefix}_win_{c}",
    )
    sel_mas = c_ma.multiselect(
        "前复权均线组（始终基于完整3年序列预计算）",
        options=list(MA_WINDOWS),
        default=list(MA_WINDOWS),
        format_func=lambda w: f"MA{w}" + ("(年线)" if w == 250 else ""),
        key=f"{key_prefix}_mas_{c}",
    )

    ov1, ov2, ov3, ov4, ov5 = st.columns(5)
    show_anom = ov1.checkbox("🚨 异动T+1压线", value=True, key=f"{key_prefix}_ov_anom_{c}")
    show_waves = ov2.checkbox("🐉 主线波段高亮", value=True, key=f"{key_prefix}_ov_wave_{c}")
    show_bs = ov3.checkbox("🎯 交割单 B/S 点", value=True, key=f"{key_prefix}_ov_bs_{c}")
    show_zt = ov4.checkbox("🔥 涨停/炸板标注", value=True, key=f"{key_prefix}_ov_zt_{c}")
    show_turn = ov5.checkbox("📈 换手率叠加", value=True, key=f"{key_prefix}_ov_turn_{c}")

    use_focus_start = focus_start if sel_win == "回合区间" else None
    use_focus_end = focus_end if sel_win == "回合区间" else None
    win_bars = WINDOW_PRESETS.get(sel_win, 120)

    fig = build_qfq_kline_figure(
        bundle,
        window_bars=win_bars,
        selected_mas=sel_mas,
        show_anomaly_line=show_anom,
        show_waves=show_waves,
        show_bs=show_bs,
        show_zt_markers=show_zt,
        show_turnover_line=show_turn,
        focus_start=use_focus_start,
        focus_end=use_focus_end,
        height=height,
        title_override=title_override,
    )
    st.plotly_chart(fig, use_container_width=True)

    # 5. Optional Compact Detail Expanders (T+1..T+5 Anomaly Strip + Wave History)
    if anom or not bundle.waves.empty:
        with st.expander("📋 查看该股 5 日压异动空间 & 主线龙头入榜明细", expanded=False):
            if anom:
                st.markdown(
                    f"**🚨 严重异动对标**：{anom['benchmark_name']} (`{anom['benchmark_code']}`) · "
                    f"状态：{anom['status_label']} · 数据日 `{fmt_date(anom['data_date'])}`"
                )
                a_cols = st.columns(5)
                for idx, d in enumerate(range(1, 6)):
                    a_cols[idx].metric(
                        f"T+{d} 触发位 [{anom[f't{d}_rule']}]",
                        f"¥{anom[f't{d}_price']:.2f}",
                        delta=f"{anom[f't{d}_pct']:+.2f}% ({anom[f't{d}_ratio']:.3f}x)",
                        delta_color="off",
                    )
            if not bundle.waves.empty:
                st.markdown("**🐉 近期入榜主线题材波段**")
                w_disp = bundle.waves.copy()
                w_disp["启动日"] = w_disp["launch_date"].apply(fmt_date)
                w_disp["最新/结束日"] = w_disp["end_date"].apply(fmt_date)
                st.dataframe(
                    w_disp[
                        ["concept_name", "status", "启动日", "最新/结束日", "peak_max_height", "max_dragon_score", "best_gain_rank", "appearance_days"]
                    ].rename(
                        columns={
                            "concept_name": "主线题材",
                            "status": "状态",
                            "peak_max_height": "波段最高板",
                            "max_dragon_score": "最高龙头分",
                            "best_gain_rank": "最佳涨幅排名",
                            "appearance_days": "上榜天数",
                        }
                    ),
                    use_container_width=True,
                    hide_index=True,
                )


def _current_pipeline_end_dt() -> datetime:
    """Match `sync_baostock_history(end_date=None)` effective anchor date (`now - 1d` before 15:00)."""
    now_dt = datetime.now()
    return (now_dt - timedelta(days=1)) if now_dt.hour < 15 else now_dt


def _pipeline_lookback_covers_date(
    lookback_days: int,
    earliest_ymd: str,
    *,
    latest_target_ymd: str = "",
    min_trading_days: int = 0,
    pipe_end_dt: datetime | None = None,
) -> bool:
    """Return True iff `sync_baostock_history(lookback_days=...)` from today genuinely reaches `earliest_ymd`."""
    lb = max(1, int(lookback_days))
    if lb < int(min_trading_days):
        return False
    clean_earliest = str(earliest_ymd or "").replace("-", "").strip()
    if not (len(clean_earliest) == 8 and clean_earliest.isdigit()):
        return True

    end_dt = pipe_end_dt or _current_pipeline_end_dt()
    anchor_dt = end_dt
    clean_latest = str(latest_target_ymd or "").replace("-", "").strip()
    if len(clean_latest) == 8 and clean_latest.isdigit():
        latest_dt = datetime.strptime(clean_latest, "%Y%m%d")
        if latest_dt > anchor_dt:
            anchor_dt = latest_dt

    anchor_ymd = anchor_dt.strftime("%Y%m%d")
    if clean_earliest <= anchor_ymd:
        bday_span = len(pd.bdate_range(clean_earliest, anchor_ymd))
        if lb < bday_span:
            return False

    cal_span = max(lb, int(round(lb * 1.55)) + 5)
    for ref_dt in (end_dt, anchor_dt):
        win_start_ymd = (ref_dt - timedelta(days=cal_span)).strftime("%Y%m%d")
        if win_start_ymd > clean_earliest:
            return False
    return True


def _scope_gap_status_to_as_of(
    gap_status: DailyBarsGapStatus,
    as_of_date: str | None,
    *,
    max_auto_gap_days: int = 7,
) -> DailyBarsGapStatus:
    """Clip a market-wide DailyBarsGapStatus to `as_of_date` and unify sparse vs cold-start thresholds."""
    cutoff = str(as_of_date or "").replace("-", "").strip()
    has_valid_cutoff = len(cutoff) == 8 and cutoff.isdigit()
    is_current_target = (
        not has_valid_cutoff
        or not gap_status.target_date
        or cutoff >= gap_status.target_date
    )
    eff_target = gap_status.target_date if is_current_target else cutoff

    if not gap_status.bulk_max_date:
        is_sparse = int(gap_status.daily_bar_stock_count or 0) > 0
        if not is_sparse and is_current_target:
            return gap_status

        if gap_status.missing_dates:
            scoped_missing = (
                list(gap_status.missing_dates)
                if is_current_target
                else [d for d in gap_status.missing_dates if str(d) <= eff_target]
            )
            gap_n = len(scoped_missing)
        else:
            scoped_missing = []
            gap_n = int(gap_status.gap_trading_days or 0) if is_current_target else 0

        needs_manual = gap_n > int(max_auto_gap_days)
        if gap_n == 0:
            tier = "coverage_unknown"
        elif is_sparse:
            tier = "sparse_backfill" if needs_manual else "sparse_short_gap"
        else:
            tier = "empty_init" if needs_manual else "cold_start_short_gap"

        suggested_days = 30 if gap_n <= 30 else (60 if gap_n <= 60 else 90)
        if is_current_target:
            suggested_days = max(int(gap_status.suggested_backfill_days or 30), suggested_days)

        return replace(
            gap_status,
            target_date=eff_target,
            bulk_max_date="",
            gap_trading_days=gap_n,
            missing_dates=scoped_missing,
            today_covered=False,
            needs_manual_backfill=needs_manual,
            suggested_backfill_days=suggested_days,
            strategy_tier=tier,
        )

    if is_current_target or not gap_status.needs_manual_backfill:
        return gap_status

    if gap_status.missing_dates:
        scoped_missing = [d for d in gap_status.missing_dates if str(d) <= cutoff]
        gap_n = len(scoped_missing)
        needs_manual = gap_n > int(max_auto_gap_days)
        scoped_bulk_max = gap_status.bulk_max_date if gap_status.bulk_max_date <= cutoff else ""
        covered_at_cutoff = bool(scoped_bulk_max == cutoff and cutoff not in scoped_missing)
        return replace(
            gap_status,
            target_date=cutoff,
            bulk_max_date=scoped_bulk_max,
            gap_trading_days=gap_n,
            missing_dates=scoped_missing,
            today_covered=covered_at_cutoff,
            needs_manual_backfill=needs_manual,
            strategy_tier="tx_only_warn_backfill" if needs_manual else "historical_scoped_ok",
        )

    if cutoff <= gap_status.bulk_max_date:
        return replace(
            gap_status,
            target_date=cutoff,
            gap_trading_days=0,
            missing_dates=[],
            today_covered=bool(cutoff == gap_status.bulk_max_date),
            needs_manual_backfill=False,
            strategy_tier="historical_scoped_ok",
        )

    return replace(gap_status, target_date=cutoff)


def _evaluate_dialog_backfill_capability(
    raw_gap: DailyBarsGapStatus,
    scoped_gap: DailyBarsGapStatus,
) -> tuple[bool, list[int], str]:
    """Check if `recent_n_days` (`history_repair_gaps=False`) can genuinely repair `scoped_gap`."""
    if scoped_gap.missing_dates:
        earliest_missing_ymd = str(min(scoped_gap.missing_dates))
    elif scoped_gap.bulk_max_date:
        earliest_missing_ymd = str(scoped_gap.bulk_max_date)
    else:
        earliest_missing_ymd = str(scoped_gap.target_date)

    total_missing_from_earliest = (
        len([d for d in raw_gap.missing_dates if str(d) >= earliest_missing_ymd])
        if raw_gap.missing_dates
        else int(raw_gap.gap_trading_days or 0)
    )
    required_min_days = max(int(scoped_gap.gap_trading_days or 0), total_missing_from_earliest)
    pipe_end_dt = _current_pipeline_end_dt()
    covering_options = [
        int(opt)
        for opt in BACKFILL_LOOKBACK_OPTIONS
        if _pipeline_lookback_covers_date(
            int(opt),
            earliest_missing_ymd,
            latest_target_ymd=raw_gap.target_date,
            min_trading_days=required_min_days,
            pipe_end_dt=pipe_end_dt,
        )
    ]

    has_subsequent_bulk = bool(
        raw_gap.bulk_max_date
        and (
            (scoped_gap.missing_dates and any(str(d) <= raw_gap.bulk_max_date for d in scoped_gap.missing_dates))
            or raw_gap.bulk_max_date >= scoped_gap.target_date
        )
    )
    if has_subsequent_bulk:
        return False, covering_options, "interior_gap"

    if not covering_options:
        return False, [], "out_of_window"

    try:
        cps = load_sync_checkpoints()
    except Exception:
        return False, covering_options, "checkpoint_unknown"
    if cps:
        pipe_end_ymd = pipe_end_dt.strftime("%Y%m%d")
        universe = max(1, int(raw_gap.stock_meta_count or 0), int(raw_gap.daily_bar_stock_count or 0))
        bulk_threshold = max(1, int(universe * 0.5))
        blocked_cnt = 0
        for last_done_raw in cps.values():
            last_done = str(last_done_raw or "").strip()
            if not (len(last_done) == 8 and last_done.isdigit()):
                continue
            if last_done >= pipe_end_ymd:
                blocked_cnt += 1
                continue
            if len(earliest_missing_ymd) == 8 and earliest_missing_ymd.isdigit():
                cp_start_ymd = (datetime.strptime(last_done, "%Y%m%d") - timedelta(days=20)).strftime("%Y%m%d")
                if cp_start_ymd > earliest_missing_ymd:
                    blocked_cnt += 1
        if blocked_cnt >= bulk_threshold:
            return False, covering_options, "checkpoint_blocked"

    return True, covering_options, "ok"


def _render_dialog_market_gap_banner(
    *,
    as_of_date: str | None,
    bypass_proxy: bool,
    key_prefix: str = "dlg_gap",
) -> bool:
    """Render lightweight market-wide >7d gap banner inside the K-line modal (zero full-report reads)."""
    raw_gap = cached_daily_bars_gap(get_db_cache_fingerprint())
    scoped_gap = _scope_gap_status_to_as_of(raw_gap, as_of_date)

    if not scoped_gap.needs_manual_backfill:
        if scoped_gap.strategy_tier == "coverage_unknown":
            st.caption(
                f"ℹ️ 所选历史截至日（`{fmt_date(scoped_gap.target_date)}`）早于本地已知日历窗口，且本地尚无达标的全市场日线覆盖基线，"
                "全市场历史覆盖状态未知（未确认完整覆盖）。"
            )
        elif scoped_gap.strategy_tier == "sparse_short_gap":
            universe_cnt = max(int(scoped_gap.stock_meta_count or 0), int(scoped_gap.daily_bar_stock_count or 0))
            st.caption(
                f"ℹ️ 截至 `{fmt_date(scoped_gap.target_date)}` 本地全市场日线覆盖稀疏"
                f"（仅缓存 {scoped_gap.daily_bar_stock_count}/{universe_cnt} 股，已知未达覆盖阈值 {scoped_gap.gap_trading_days} 个交易日，低于手动回补阈值）。"
            )
        elif scoped_gap.strategy_tier == "cold_start_short_gap":
            st.caption(
                f"ℹ️ 截至 `{fmt_date(scoped_gap.target_date)}` 本地历史日线底座（DuckDB `daily_bars`）尚未初始化"
                f"（当前缓存 0 股，已知缺失 {scoped_gap.gap_trading_days} 个交易日）。"
            )
        return False

    can_direct, covering_options, reason_code = _evaluate_dialog_backfill_capability(raw_gap, scoped_gap)
    if not can_direct:
        span_txt = (
            f"缺失区间 `{fmt_date(scoped_gap.missing_dates[0])}` ~ `{fmt_date(scoped_gap.missing_dates[-1])}`"
            if scoped_gap.missing_dates
            else f"截至 `{fmt_date(scoped_gap.target_date)}`"
        )
        with st.container(border=True):
            if reason_code == "checkpoint_unknown":
                is_busy = _ui_common.get_sync_job_manager().is_running()
                c_warn, c_retry = st.columns([4.3, 1.4])
                c_warn.warning(
                    f"⚠️ **检测到日线断档 {scoped_gap.gap_trading_days} 个交易日，但无法读取本地同步断点状态**"
                    f"（{span_txt}）。为避免快捷增量回补因未知断点静默跳过缺失日期，暂不直接提交后台快捷任务；"
                    "可点击右侧重新检查状态，或前往 **「⚙️ 数据与系统 → 🔄 数据同步与任务」** 的 **「② 历史日线底座 (DuckDB)」** "
                    "勾选 **「强力修补窗口内缺口 (忽略断点)」** 执行修复。"
                )
                if c_retry.button(
                    "🔄 重新检查状态",
                    use_container_width=True,
                    disabled=is_busy,
                    key=f"{key_prefix}_retry_check",
                ) and not is_busy:
                    bump_data_cache_version()
                    try:
                        st.rerun(scope="fragment")
                    except StreamlitAPIException:
                        st.session_state["_kline_dialog_open"] = True
                        st.rerun()
            elif covering_options and reason_code in ("interior_gap", "checkpoint_blocked"):
                min_win = covering_options[0]
                st.warning(
                    f"⚠️ **检测到历史内部日线断档 {scoped_gap.gap_trading_days} 个交易日**"
                    f"（{span_txt}，截至 `{fmt_date(scoped_gap.target_date)}`）。"
                    "因后续日期已存在更新行情快照或同步断点，快捷增量回补会自动跳过已最新股票，无法直接修复该历史区间；"
                    "请前往 **「⚙️ 数据与系统 → 🔄 数据同步与任务」** 的 **「② 历史日线底座 (DuckDB)」**，"
                    f"选择至少 **「近 {min_win} 个交易日」** 回溯窗口并勾选 **「强力修补窗口内缺口 (忽略断点)」** 执行修复。"
                )
            else:
                st.warning(
                    f"⚠️ **检测到历史日线断档 {scoped_gap.gap_trading_days} 个交易日且超出近期快捷回溯范围**"
                    f"（{span_txt}，距当前日期已超出 90 个交易日增量窗口）。"
                    "快捷近 N 天回补基于当前日期计算窗口，无法覆盖该历史区间；"
                    "请前往 **「⚙️ 数据与系统 → 🔄 数据同步与任务」** 的 **「② 历史日线底座 (DuckDB)」**，"
                    "选择覆盖该区间的 **「1–3 年完整回测底座」**（或对应回溯窗口）并勾选 **「强力修补窗口内缺口 (忽略断点)」** / **「强力修补全窗口缺口 (忽略断点)」** 执行修复。"
                )
        return True

    min_cover_days = covering_options[0]
    effective_gap = replace(
        scoped_gap,
        suggested_backfill_days=max(int(scoped_gap.suggested_backfill_days or 30), min_cover_days),
    )
    return render_daily_bars_gap_banner(
        effective_gap,
        bypass_proxy=bypass_proxy,
        has_market_data=True,
        key_prefix=key_prefix,
        dismissible=False,
        min_lookback_days=min_cover_days,
    )


@st.dialog("📈 个股前复权日 K 线查看器", width="large", position="center")
def _show_stock_kline_dialog(
    code: str,
    as_of_date: str | None,
    bypass_proxy: bool,
) -> None:
    _render_dialog_market_gap_banner(
        as_of_date=as_of_date,
        bypass_proxy=bypass_proxy,
        key_prefix="dlg_gap",
    )
    render_stock_kline_panel(
        code,
        as_of_date=as_of_date,
        bypass_proxy=bypass_proxy,
        key_prefix="dlg",
        height=520,
    )


def render_active_kline_dialog(
    *,
    as_of_date: str | None,
    bypass_proxy: bool,
) -> None:
    """Mount the single global 1280px K-line modal if requested during the current script run."""
    if st.session_state.pop("_kline_dialog_open", False):
        code = str(st.session_state.get("_kline_dialog_code", "")).strip()
        if code:
            _show_stock_kline_dialog(code, as_of_date, bypass_proxy)
