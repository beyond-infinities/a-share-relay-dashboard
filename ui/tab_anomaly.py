"""Daily Review sub-view: Severe Abnormal Fluctuation (严重异动监管) & 5-day trigger forecast."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from src.analytics import enrich_zt_pool
from src.anomaly_monitor import BENCHMARK_INDICES, sync_anomaly_candidates_qfq, sync_benchmark_indices
import src.history_store as _history_store
from src.history_store import get_history_connection
import src.storage.duckdb_core as _duckdb_core
import ui.common as _ui_common

_ORIG_HISTORY_DB_PATH = Path(_ui_common.DEFAULT_HISTORY_DB_PATH)


def _resolve_active_history_db_path(explicit_path: Path | str | None = None) -> Path:
    if explicit_path is not None:
        return Path(explicit_path)
    for cand in (
        _ui_common.DEFAULT_HISTORY_DB_PATH,
        _history_store.DEFAULT_HISTORY_DB_PATH,
        _duckdb_core.DEFAULT_HISTORY_DB_PATH,
    ):
        cand_p = Path(cand)
        if cand_p != _ORIG_HISTORY_DB_PATH:
            return cand_p
    return Path(_ui_common.DEFAULT_HISTORY_DB_PATH)
from ui.common import (
    CYAN,
    GREEN,
    ORANGE,
    RED,
    apply_chart_layout,
    attach_concept_tags,
    bump_data_cache_version,
    cached_scan_severe_anomalies,
    fmt_date,
    get_db_cache_fingerprint,
    render_section_anchor,
    track_action,
)
from ui.components.readiness_banner import render_readiness_banner, resolve_view_readiness_report
from ui.components.tables import render_selectable_stock_table
from ui.stock_viewer import request_stock_kline_dialog


def _probe_target_date_anomaly_coverage(
    target_date: str | None,
    *,
    history_db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Single-connection read-only check of target-date benchmark indices and 31-day bar window."""
    requested_td = str(target_date or "").replace("-", "").strip()
    fallback: dict[str, Any] = {
        "probed": False,
        "target_date": requested_td,
        "duckdb_max_date": "",
        "latest_bar_date": "",
        "window_bar_days": 0,
        "bars_cover_target": False,
        "missing_target_indices": [f"{nm}({ic})" for ic, nm in BENCHMARK_INDICES.items()],
        "incomplete_window_indices": [],
    }
    db_p = _resolve_active_history_db_path(history_db_path)
    if not db_p.exists():
        return fallback

    try:
        with get_history_connection(db_p, read_only=True) as conn:
            max_row = conn.execute("SELECT MAX(trade_date) FROM daily_bars").fetchone()
            max_bar_td = str(max_row[0] or "") if max_row and max_row[0] else ""
            if not max_bar_td:
                return fallback

            eff_td = requested_td or max_bar_td
            bar_rows = conn.execute(
                """
                SELECT DISTINCT trade_date
                FROM daily_bars
                WHERE trade_date <= ? AND tradestatus = 1 AND close > 0
                ORDER BY trade_date DESC
                LIMIT 31
                """,
                [eff_td],
            ).fetchall()
            bar_dates_desc = [str(r[0]) for r in bar_rows if r and r[0]]
            window_bar_days = len(bar_dates_desc)
            latest_bar_date = bar_dates_desc[0] if bar_dates_desc else ""
            bars_cover_target = bool(latest_bar_date == eff_td)
            min_check_td = bar_dates_desc[-1] if bar_dates_desc else eff_td

            idx_rows = conn.execute(
                """
                SELECT index_code, trade_date
                FROM index_daily_bars
                WHERE trade_date >= ? AND trade_date <= ? AND close > 0
                """,
                [min_check_td, eff_td],
            ).fetchall()
    except Exception:
        return fallback

    idx_dates_by_code: dict[str, set[str]] = {ic: set() for ic in BENCHMARK_INDICES}
    for ic_raw, td_raw in idx_rows:
        ic_s = str(ic_raw or "")
        td_s = str(td_raw or "")
        if ic_s in idx_dates_by_code and td_s:
            idx_dates_by_code[ic_s].add(td_s)

    required_window_set = set(bar_dates_desc)
    missing_target_indices: list[str] = []
    incomplete_window_indices: list[str] = []
    for ic, idx_name in BENCHMARK_INDICES.items():
        covered_dates = idx_dates_by_code.get(ic, set())
        label = f"{idx_name}({ic})"
        if eff_td not in covered_dates:
            missing_target_indices.append(label)
        elif required_window_set and not required_window_set.issubset(covered_dates):
            incomplete_window_indices.append(label)

    return {
        "probed": True,
        "target_date": eff_td,
        "duckdb_max_date": max_bar_td,
        "latest_bar_date": latest_bar_date,
        "window_bar_days": window_bar_days,
        "bars_cover_target": bars_cover_target,
        "missing_target_indices": missing_target_indices,
        "incomplete_window_indices": incomplete_window_indices,
    }


@st.cache_data(ttl=180, show_spinner=False)
def _cached_target_anomaly_coverage(
    as_of_date: str | None,
    db_fp: tuple[tuple[int, int], ...],
) -> dict[str, Any]:
    _ = db_fp
    return _probe_target_date_anomaly_coverage(as_of_date)


def _format_target_coverage_reasons(coverage: dict[str, Any]) -> list[str]:
    eff_td = str(coverage.get("target_date") or "")
    td_lbl = fmt_date(eff_td) if eff_td else "当前目标日"
    reasons: list[str] = []
    miss_idx = coverage.get("missing_target_indices") or []
    inc_idx = coverage.get("incomplete_window_indices") or []
    if miss_idx:
        reasons.append(f"目标日（`{td_lbl}`）缺少监管基准指数：{', '.join(miss_idx)}")
    if inc_idx:
        reasons.append(f"30 日滚动窗口内基准指数存在缺日：{', '.join(inc_idx)}")
    if not coverage.get("bars_cover_target", False):
        latest_bar = str(coverage.get("latest_bar_date") or "")
        if latest_bar:
            reasons.append(f"本地日线最新至 `{fmt_date(latest_bar)}`（尚未覆盖目标日 `{td_lbl}`）")
        else:
            reasons.append(f"截至 `{td_lbl}` 本地暂无有效历史日线")
    win_days = int(coverage.get("window_bar_days") or 0)
    if win_days < 31:
        reasons.append(f"截至 `{td_lbl}` 本地历史日线仅 {win_days}/31 个交易日")
    return reasons


def render_anomaly_tab(
    day_data: dict,
    trade_date: str = "",
    bypass_proxy: bool = True,
) -> None:
    """Render Severe Abnormal Fluctuation (严重异动监管) dedicated sub-view & T+1..T+5 headroom chart."""
    raw_zt = day_data.get("zt_pool") if isinstance(day_data, dict) else None
    zt_raw = raw_zt if isinstance(raw_zt, pd.DataFrame) else pd.DataFrame()
    zt_df = enrich_zt_pool(zt_raw) if not zt_raw.empty else pd.DataFrame()

    min_10d_thresh = float(st.session_state.get("anom_min_10d", 65.0))
    min_30d_thresh = float(st.session_state.get("anom_min_30d", 150.0))
    scan_db_fp = get_db_cache_fingerprint()
    anomaly_res = cached_scan_severe_anomalies(
        trade_date or None,
        min_10d_thresh,
        min_30d_thresh,
        scan_db_fp,
    )

    render_section_anchor("anom-kpi")
    st.subheader("🚨 严重异动监管预警与未来 5 日压异动空间")
    st.caption(
        "按交易所正式口径（沪主板→上证A指 `000002`、深主板→深证A指 `399107`、创业板→创业板综 `399102`、科创板→科创50 `000688`，剔除 ST）"
        "计算 10 日内累计偏离 100% / 30 日内累计偏离 200%，并测算未来 T+1~T+5 触发异动预估价与现价的比值。"
    )

    report = resolve_view_readiness_report()
    hint = report.get_hint("anomaly")
    banner_shown = render_readiness_banner("anomaly", report=report, bypass_proxy=bypass_proxy)
    hint_act_id = hint.action.action_id if (hint is not None and hint.action is not None) else ""
    hint_covers_missing_indices = bool(banner_shown and hint_act_id == "sync_anomaly_indices")
    hint_covers_uncalculable_bars = bool(
        banner_shown
        and hint_act_id.startswith("backfill_daily_")
        and (not anomaly_res.duckdb_max_date or report.metrics.daily_bars_bulk_days < 2)
    )
    if not anomaly_res.has_index_data and (hint_covers_missing_indices or hint_covers_uncalculable_bars):
        return

    # Threshold & filter controls (retaining existing manual benchmark/QFQ refresh entry)
    ac1, ac2, ac3, ac4 = st.columns([1.0, 1.0, 1.0, 1.0])
    ac1.number_input("10日偏离入池阈值(%)", min_value=40.0, max_value=100.0, value=65.0, step=5.0, key="anom_min_10d")
    ac2.number_input("30日偏离入池阈值(%)", min_value=80.0, max_value=200.0, value=150.0, step=10.0, key="anom_min_30d")
    only_today_zt = ac3.checkbox("仅看今日涨停/连板股", value=False, key="anom_only_zt")
    if ac4.button(
        "🔄 刷新异动前复权数据",
        use_container_width=True,
        key="btn_refresh_bench_idx",
        help="约3秒：更新4条基准指数 + 近45天高涨幅/活跃股的前复权最新收盘价",
    ):
        with st.spinner("刷新 4 条基准指数与异动候选股前复权收盘价..."):
            written, warns = sync_benchmark_indices(days=120, bypass_proxy=bypass_proxy)
            q_cnt, _ = sync_anomaly_candidates_qfq(as_of_date=trade_date or None, bypass_proxy=bypass_proxy)
            track_action("🚨 严重异动", "sync_benchmark_indices", f"idx={written},qfq={q_cnt}")
            bump_data_cache_version()
            if warns:
                st.warning("；".join(warns))
        st.rerun()

    if not anomaly_res.has_index_data:
        target_lbl = fmt_date(trade_date or anomaly_res.as_of_date) if (trade_date or anomaly_res.as_of_date) else "当前目标日"
        if (
            trade_date
            and anomaly_res.duckdb_max_date
            and anomaly_res.scanned_stocks == 0
            and report.metrics.daily_bars_bulk_days >= 2
        ):
            st.info(
                f"当前所选复盘日（`{target_lbl}`）早于本地日线与基准指数覆盖范围"
                f"（本地日线最新至 `{fmt_date(anomaly_res.duckdb_max_date)}`），暂无法计算该日严重异动偏离。"
            )
        else:
            st.info(
                f"目标复盘日（`{target_lbl}`）缺少 4 条监管对标基准指数（上证A指 / 深证A指 / 创业板综 / 科创50）数据，"
                "暂无法计算该日相对偏离值；可点击右上方「🔄 刷新异动前复权数据」更新近期基准指数，或切换至已覆盖的交易日。"
            )
        return

    pre_cov_fp = get_db_cache_fingerprint()
    coverage = (
        _cached_target_anomaly_coverage(trade_date or None, scan_db_fp)
        if pre_cov_fp == scan_db_fp
        else {}
    )
    post_cov_fp = get_db_cache_fingerprint()
    fp_unchanged = pre_cov_fp == scan_db_fp == post_cov_fp
    probe_ok = bool(coverage.get("probed", False))
    snapshot_drifted = (not fp_unchanged) or (
        probe_ok and str(coverage.get("duckdb_max_date") or "") != str(anomaly_res.duckdb_max_date or "")
    )
    probe_failed = fp_unchanged and not probe_ok
    coverage_reasons = _format_target_coverage_reasons(coverage) if (not snapshot_drifted and not probe_failed) else []
    if not banner_shown:
        if snapshot_drifted:
            st.caption(
                "ℹ️ 检测到本地行情快照在本次扫描期间发生更新，当前页面展示更新前快照结果；"
                "可点击右上方「🔄 刷新异动前复权数据」重新核算。"
            )
        elif probe_failed:
            st.caption(
                "ℹ️ 本次未能核实目标日数据覆盖情况，其余可正常计算的标的照常展示；"
                "可点击右上方「🔄 刷新异动前复权数据」或刷新页面重试。"
            )
        elif coverage_reasons:
            st.warning(
                f"⚠️ **目标复盘日核算覆盖不完整**：{'；'.join(coverage_reasons)}。"
                "缺失部分暂无法按目标日完整判定，其余可正常计算的标的照常展示；可点击右上方「🔄 刷新异动前复权数据」或前往同步中心补齐。"
            )

    # Summary KPI cards
    ak1, ak2, ak3, ak4 = st.columns(4)
    ak1.metric(
        f"接近/触发 10日100% (≥{min_10d_thresh:.0f}%)",
        f"{anomaly_res.near_10d_count} 家",
        delta=f"已触发 {anomaly_res.triggered_10d_count} 家",
        delta_color="inverse" if anomaly_res.triggered_10d_count > 0 else "off",
    )
    ak2.metric(
        f"接近/触发 30日200% (≥{min_30d_thresh:.0f}%)",
        f"{anomaly_res.near_30d_count} 家",
        delta=f"已触发 {anomaly_res.triggered_30d_count} 家",
        delta_color="inverse" if anomaly_res.triggered_30d_count > 0 else "off",
    )
    ak3.metric(
        "T+1 再涨停即撞监管线",
        f"{anomaly_res.zt_tomorrow_trigger_count} 家",
        delta="高标接力重点防雷",
        delta_color="off",
    )
    latest_data_lbl = (
        fmt_date(anomaly_res.qfq_max_date or anomaly_res.duckdb_max_date)
        if (anomaly_res.qfq_max_date or anomaly_res.duckdb_max_date)
        else "-"
    )
    blend_hint = (
        f"前复权候选至 {fmt_date(anomaly_res.qfq_max_date)[5:]} · 非ST {anomaly_res.scanned_stocks}股"
        if anomaly_res.qfq_max_date
        else (f"DuckDB至 {fmt_date(anomaly_res.duckdb_max_date)[5:]}" if anomaly_res.duckdb_max_date else "暂无日线基准")
    )
    ak4.metric(
        "前复权计算基准日",
        latest_data_lbl,
        delta=blend_hint,
        delta_color="off",
    )

    st.divider()
    render_section_anchor("anom-table")
    st.markdown("**🚨 全市场临近 / 触发严重异动明细（T+1 ~ T+5 触发比值与空间）**")

    adf = anomaly_res.alerts_df
    if only_today_zt:
        zt_code_set = (
            set(zt_df["code"].astype(str).str.zfill(6).tolist())
            if not zt_df.empty and "code" in zt_df.columns
            else set()
        )
        if not adf.empty:
            adf = adf[adf["code"].astype(str).str.zfill(6).isin(zt_code_set)].copy()

    if adf.empty:
        known_incomplete = (
            (hint is not None and hint.status != "ready")
            or bool(coverage_reasons)
            or snapshot_drifted
            or probe_failed
            or anomaly_res.scanned_stocks == 0
        )
        if snapshot_drifted:
            incomplete_note = "本地行情快照在扫描期间发生更新"
        elif probe_failed:
            incomplete_note = "本次未能核实目标日数据覆盖"
        else:
            incomplete_note = "目标日部分监管基准指数或 30 日历史日线窗口尚未完整覆盖"
        if only_today_zt:
            if zt_df.empty:
                st.info(
                    "当前复盘日暂无已同步的涨停/连板股数据，「仅看今日涨停/连板股」筛选范围内无匹配标的"
                    "（取消勾选可查看当前可计算样本）。"
                )
            elif not anomaly_res.alerts_df.empty:
                st.info(
                    f"当前筛选范围「仅看今日涨停/连板股」下暂无匹配标的"
                    f"（当前可计算样本中共有 {len(anomaly_res.alerts_df)} 只异动候选，取消勾选可查看全部）。"
                )
            elif known_incomplete:
                st.caption(
                    f"⏳ 当前筛选范围「仅看今日涨停/连板股」的可计算样本中暂未发现达到阈值的非 ST 个股；"
                    f"因{incomplete_note}，暂不做完整性判定。"
                )
            else:
                st.info("当前阈值条件下，「仅看今日涨停/连板股」筛选范围的可计算样本中暂未发现达到阈值的非 ST 个股。")
        elif known_incomplete:
            st.caption(
                f"⏳ 当前可计算样本中暂未发现达到阈值的非 ST 个股；"
                f"因{incomplete_note}（详见上方提示），暂不做完整性判定。"
            )
        else:
            st.info(
                f"当前阈值条件下，当前可计算样本中暂未发现达到阈值的非 ST 个股"
                f"（本次已扫描 {anomaly_res.scanned_stocks} 股）。"
            )
        return

    st.caption(
        "💡 **T+1 ~ T+5 读法（前复权口径）**：`比值 (+剩余空间%) / ¥触发价 [瓶颈规则]`（假设未来基准指数走平）。"
        "例如 `1.137 (+13.74%)` 表示相对现价再涨 +13.74% 即触发严重异动；若后续某天比值突增，说明此前低点移出窗口，压异动空间释放。"
    )
    adf_view = attach_concept_tags(adf, max_tags=4)
    adf_view["数据日"] = adf_view["data_date"].apply(lambda d: fmt_date(str(d))[5:])
    adf_view["10日偏离"] = adf_view.apply(lambda r: f"{r['dev_10d']:+.2f}% ({int(r['dev_10d_days'])}日)", axis=1)
    adf_view["30日偏离"] = adf_view.apply(lambda r: f"{r['dev_30d']:+.2f}% ({int(r['dev_30d_days'])}日)", axis=1)
    render_selectable_stock_table(
        adf_view,
        [
            "code",
            "name",
            "数据日",
            "status_label",
            "industry",
            "concept_tags",
            "benchmark",
            "close",
            "10日偏离",
            "30日偏离",
            "t1_label",
            "t2_label",
            "t3_label",
            "t4_label",
            "t5_label",
        ],
        {
            "code": "代码",
            "name": "名称",
            "status_label": "监管状态",
            "industry": "行业",
            "concept_tags": "概念标签",
            "benchmark": "对标指数",
            "close": "现价(前复权)",
            "t1_label": "T+1 触发比值/空间",
            "t2_label": "T+2 触发比值/空间",
            "t3_label": "T+3 触发比值/空间",
            "t4_label": "T+4 触发比值/空间",
            "t5_label": "T+5 触发比值/空间",
        },
        table_key="tbl_anom_main",
        source="🚨 严重异动",
    )

    st.divider()
    render_section_anchor("anom-chart")
    st.markdown("**📉 单股未来 5 个交易日「压异动安全空间」释放曲线**")
    a_opts = adf["code"].tolist()
    a_lbl = {
        str(r["code"]): f"{r['code']} {r['name']} ({r['status_label']} | 现价 ¥{r['close']:.2f})"
        for _, r in adf.iterrows()
    }
    as1, as2 = st.columns([3.0, 1.0])
    sel_ac = as1.selectbox("选择监控标的", options=a_opts, format_func=lambda c: a_lbl[str(c)], key="anom_sel_stock")
    as2.markdown("<div style='height:1.72rem;'></div>", unsafe_allow_html=True)
    if as2.button("📈 查看前复权 K 线", use_container_width=True, key="btn_anom_open_kline"):
        request_stock_kline_dialog(sel_ac, source="🚨 严重异动")
    s_row = adf[adf["code"] == sel_ac].iloc[0]
    days_x = ["T+1", "T+2", "T+3", "T+4", "T+5"]
    pcts_y = [float(s_row[f"t{d}_pct"]) for d in range(1, 6)]
    ratios_y = [float(s_row[f"t{d}_ratio"]) for d in range(1, 6)]
    prices_y = [float(s_row[f"t{d}_price"]) for d in range(1, 6)]
    rules_y = [str(s_row[f"t{d}_rule"]) for d in range(1, 6)]
    lim_v = float(s_row["limit_pct"])

    fig_an = go.Figure()
    bar_cols = [RED if v <= 0 else (ORANGE if v < lim_v else GREEN) for v in pcts_y]
    fig_an.add_trace(
        go.Bar(
            x=days_x,
            y=pcts_y,
            name="距触发异动剩余涨幅(%)",
            marker_color=bar_cols,
            text=[f"{r:.3f} ({p:+.2f}%)<br>¥{px:.2f} [{rl}]" for r, p, px, rl in zip(ratios_y, pcts_y, prices_y, rules_y)],
            textposition="outside",
        )
    )
    fig_an.add_hline(
        y=lim_v,
        line_dash="dash",
        line_color=CYAN,
        annotation_text=f"单日涨停线 (+{lim_v:.0f}%)",
        annotation_position="top right",
    )
    fig_an.add_hline(y=0, line_color="#64748b", line_width=1)
    apply_chart_layout(
        fig_an,
        title=f"{s_row['code']} {s_row['name']} 未来 5 个交易日触发异动空间（比值 / 剩余涨幅%）",
        height=320,
        has_legend=False,
        xaxis=dict(type="category"),
    )
    fig_an.update_yaxes(title_text="剩余安全空间涨幅 %")
    st.plotly_chart(fig_an, use_container_width=True)
