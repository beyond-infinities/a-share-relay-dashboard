"""Tab 7: Concept Theme Wave State Machine, Multi-Theme Dragon Selection & Pruned 5m VWAP Comparison."""

from __future__ import annotations

import json
import re as _re

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from src.history_store import (
    delete_custom_theme,
    load_bars_5m,
    load_custom_themes,
    load_dragon_candidates_for_waves,
    load_stocks_preclose_on_date,
    load_theme_waves,
    save_custom_theme,
)
from src.pipeline import PipelineOptions
from ui.common import (
    CYAN,
    GREEN,
    ORANGE,
    PINNED_STOCK_COLS,
    RED,
    apply_chart_layout,
    attach_concept_tags,
    cached_dragon_stats,
    fmt_date,
    get_db_cache_fingerprint,
    get_sync_job_manager,
    render_section_anchor,
    track_action,
)
from ui.stock_viewer import handle_dataframe_stock_select, request_stock_kline_dialog


def render_custom_themes_tab() -> None:
    """Render dedicated Custom Curated Themes (CUSTOM_*) manager sub-view."""
    st.subheader("📌 自定义 / 导入开盘啦精选题材库")
    st.caption(
        "粘贴股票中文简称或 6 位代码即可永久写入本地 `CUSTOM_*` 精选题材，全站置顶排序且**永远不会被 F10 自动同步覆盖**；"
        "底层日线与交易数据依然单副本存储。"
    )

    ct_l, ct_r = st.columns([1.1, 1.05])
    with ct_l:
        render_section_anchor("ct-editor")
        st.markdown("### 📥 导入 / 更新精选题材")
        custom_name = st.text_input("题材名称", placeholder="如：开盘啦·华为昇腾", key="ct_name_in")
        custom_raw = st.text_area(
            "成分股列表（支持中文简称或 6 位代码，用空格/逗号/顿号/换行分隔）",
            placeholder="华胜天成 常山北明 拓维信息 神州信息 润和软件 软通动力 烽火通信...",
            height=180,
            key="ct_raw_in",
        )
        if st.button("💾 保存自定义题材并后台重算波段", type="primary", key="ct_save_btn"):
            tokens = [t for t in _re.split(r"[\s,，、;；|]+", custom_raw.strip()) if t]
            try:
                c_code, matched, unmatched = save_custom_theme(custom_name, tokens)
                track_action("📌 精选题材库", "save_custom_theme", custom_name)
                mgr = get_sync_job_manager()
                ok, info = mgr.submit_pipeline(
                    f"🐉 重算精选题材波段 ({custom_name})",
                    PipelineOptions(
                        sync_eod=False,
                        history_mode="none",
                        sync_concepts=False,
                        rebuild_waves=True,
                        wave_mode="incremental",
                        wave_incremental_days=60,
                        sync_5m=False,
                        refresh_trades=False,
                    ),
                    job_type="custom_theme",
                    trigger_source="custom_themes",
                )
                msg = f"已保存 **{custom_name}**（`{c_code}`，成功匹配 {len(matched)} 只股票）。"
                if unmatched:
                    msg += f" 未识别 {len(unmatched)} 项：{', '.join(unmatched[:8])}。"
                msg += " 已提交后台异步波段重算，完成后右上角会提示刷新。" if ok else f" ({info})"
                st.success(msg)
            except Exception as exc:
                st.error(f"保存失败: {exc}")

    with ct_r:
        render_section_anchor("ct-list")
        st.markdown("### 📚 已入库精选题材清单")
        ct_df = load_custom_themes()
        if ct_df.empty:
            st.info(
                "暂无自定义精选题材。你可以随时把开盘啦 / 同花顺里的主线核心股粘贴到左侧入库，永远不会被自动同步覆盖。"
            )
        else:
            st.dataframe(
                ct_df.rename(
                    columns={
                        "concept_code": "编号",
                        "concept_name": "自定义题材",
                        "member_count": "成分数",
                        "sample_members": "成分股",
                        "updated_at": "更新时间",
                    }
                ),
                use_container_width=True,
                hide_index=True,
            )
            del_cc = st.selectbox(
                "选择要删除的自定义题材",
                options=ct_df["concept_code"].tolist(),
                format_func=lambda x: ct_df[ct_df["concept_code"] == x]["concept_name"].iloc[0],
                key="ct_del_sel",
            )
            if st.button("🗑️ 删除所选自定义题材", key="ct_del_btn"):
                delete_custom_theme(del_cc)
                track_action("📌 精选题材库", "delete_custom_theme", del_cc)
                mgr = get_sync_job_manager()
                mgr.submit_pipeline(
                    "🐉 删除题材后重算波段",
                    PipelineOptions(
                        sync_eod=False,
                        history_mode="none",
                        sync_concepts=False,
                        rebuild_waves=True,
                        wave_mode="incremental",
                        wave_incremental_days=60,
                        sync_5m=False,
                        refresh_trades=False,
                    ),
                    job_type="custom_theme",
                    trigger_source="custom_themes",
                )
                st.warning("已删除并在后台异步重算波段。")
                st.rerun()


def render_dragon_radar_tab() -> None:
    """Render Dragon Radar sub-view: Theme Wave State Machine, Multi-Select / All-Themes Dragon Table & 5m VWAP."""
    st.subheader("🐉 主线概念波段与龙头辨识度雷达（支持多题材叠加 / 全选全部龙头）")
    d_stats = cached_dragon_stats(get_db_cache_fingerprint())
    if d_stats["active_concepts"] > 0:
        st.caption(
            f"🧩 有效概念板块 **{d_stats['active_concepts']}** 个（共扫描 {d_stats['concepts']} 个） | "
            f"主线波段 **{d_stats['waves']}** 个（3日确认 **{d_stats['sustained_waves']}** 个） | "
            f"剪枝核心候选 **{d_stats['candidates']:,}** 条 | "
            f"已缓存剪枝 5m 分歧日 **{d_stats['bars_5m_pairs']}** 组 · "
            "导入精选题材见上方 **「📌 精选题材库」**，异步重算/5m 位于 **「⚙️ 数据与系统 → 🔄 数据同步与任务」**"
        )
    else:
        st.info(
            "尚未同步概念板块映射。请前往 **「⚙️ 数据与系统 → 🔄 数据同步与任务」** 启动 F10 现代概念多标签同步与概念波段异步重算。"
        )

    if d_stats["waves"] == 0:
        return

    f1, f2, f3 = st.columns([1.0, 1.0, 1.2])
    only_sustained = f1.checkbox("仅看 3 日持续性确认波段", value=True, key="dr_only_sus")
    only_resonance = f2.checkbox("仅看 20cm+10cm 共振启动", value=False, key="dr_only_res")
    wave_limit = f3.slider("展示最近波段数", min_value=10, max_value=120, value=40, step=10, key="dr_w_lim")

    waves_df = load_theme_waves(sustained_only=only_sustained, limit=int(wave_limit))
    if only_resonance and not waves_df.empty:
        waves_df = waves_df[waves_df["has_launch_resonance"] == 1]

    if waves_df.empty:
        st.info("当前筛选条件下暂无匹配波段，请放宽筛选条件。")
        return

    w_show = waves_df.copy()
    w_show["启动日"] = w_show["launch_date"].apply(fmt_date)
    w_show["最新/结束日"] = w_show["end_date"].apply(fmt_date)
    w_show["20+10共振"] = w_show["has_launch_resonance"].apply(lambda v: "✅ 是" if int(v) == 1 else "-")
    w_show["3日确认"] = w_show["sustained_3d"].apply(lambda v: "✅ 持续" if int(v) == 1 else "观察")
    w_show["分歧日数"] = w_show["divergence_dates_json"].apply(
        lambda x: len(json.loads(x)) if isinstance(x, str) and x else 0
    )

    render_section_anchor("dr-waves")
    st.markdown("**1️⃣ 活跃与历史主线概念波段榜**")
    st.dataframe(
        w_show[
            [
                "concept_name",
                "status",
                "启动日",
                "最新/结束日",
                "duration_days",
                "3日确认",
                "20+10共振",
                "launch_score",
                "peak_zt_count",
                "peak_max_height",
                "分歧日数",
            ]
        ].rename(
            columns={
                "concept_name": "概念题材",
                "status": "状态",
                "duration_days": "持续天",
                "launch_score": "启动分",
                "peak_zt_count": "峰值涨停",
                "peak_max_height": "最高连板",
            }
        ),
        use_container_width=True,
        hide_index=True,
    )

    st.divider()
    render_section_anchor("dr-scorecard")
    st.markdown("**2️⃣ 波段核心龙头证据评分卡（支持多选叠加 / 一键全选全部题材）**")
    wave_ids = waves_df["wave_id"].tolist()
    wave_lbls = {
        str(r["wave_id"]): (
            f"{r['concept_name']} | {fmt_date(str(r['launch_date']))[5:]}→{fmt_date(str(r['end_date']))[5:]} "
            f"({r['status']}/最高{int(r['peak_max_height'])}板{'/共振' if int(r['has_launch_resonance'])==1 else ''})"
        )
        for _, r in waves_df.iterrows()
    }

    sel_c1, sel_c2 = st.columns([1.0, 2.6])
    select_all_waves = sel_c1.checkbox(
        f"🌟 全部题材龙头 (全选全部 {len(wave_ids)} 个波段)",
        value=False,
        key="dr_sel_all_waves",
        help="勾选后直接拉出上方全部主线波段的龙头股（按「题材 × 龙头」平铺展示，不强制去重）",
    )
    if select_all_waves:
        selected_wave_ids = wave_ids
        sel_c2.info(f"已全选当前筛选出的 **{len(wave_ids)}** 个主线波段，下方将按「所属主线 × 龙头」平铺展示全部龙头。")
    else:
        # Preserve valid previous selections when filter changes
        prev_sel = [w for w in st.session_state.get("dr_sel_waves", []) if w in wave_ids]
        default_sel = prev_sel if prev_sel else wave_ids[:1]
        selected_wave_ids = sel_c2.multiselect(
            "多选要叠加查看的主线题材波段（可只选 A，也可叠加多选 A + B + C）",
            options=wave_ids,
            default=default_sel,
            format_func=lambda x: wave_lbls[str(x)],
            key="dr_sel_waves",
        )

    if not selected_wave_ids:
        st.info("请至少选择一个主线波段，或勾选左侧 **「🌟 全部题材龙头」**。")
        return

    cand_all = load_dragon_candidates_for_waves(selected_wave_ids)
    if cand_all.empty:
        st.info("所选波段暂无剪枝候选记录（需运行到波段第 2 天及以上）。")
        return

    avail_dates = sorted(cand_all["trade_date"].astype(str).unique().tolist(), reverse=True)
    div_date_set = set(cand_all[cand_all["is_divergence_day"] == 1]["trade_date"].astype(str).tolist())

    d_col1, d_col2 = st.columns([2.2, 1.0])
    sel_day = d_col1.selectbox(
        "选择波段内交易日（优先选带 ⚡ 分歧日 标记的日期检验谁更有主动性）",
        options=avail_dates,
        format_func=lambda d: f"{fmt_date(d)} {'⚡ 分歧日' if d in div_date_set else '· 发酵/延续日'}",
        key="dr_sel_day",
    )
    show_full_tags = d_col2.checkbox(
        "展开个股完整概念标签（不折叠）",
        value=False,
        key="dr_show_full_tags",
    )

    day_cands = cand_all[cand_all["trade_date"].astype(str) == sel_day].sort_values(
        ["total_dragon_score", "concept_name", "gain_rank_in_theme"], ascending=[False, True, True]
    )
    unique_stock_cnt = int(day_cands["code"].nunique())
    unique_theme_cnt = int(day_cands["concept_name"].nunique())
    st.caption(
        f"📋 {fmt_date(sel_day)} 共命中 **{len(day_cands)}** 条「主线 × 龙头」记录"
        f"（覆盖 **{unique_theme_cnt}** 个主线题材、**{unique_stock_cnt}** 只不重复个股；同一股入选多主线时按主线各自平铺展示，"
        "**点击任意行即可弹出 1280px 前复权日 K 线查看器**）。"
    )

    c_view = attach_concept_tags(day_cands, max_tags=None if show_full_tags else 5).reset_index(drop=True)
    c_view["站稳均价线"] = c_view["close_above_vwap"].apply(
        lambda v: "✅ 是" if pd.notna(v) and int(v) == 1 else ("❌ 否" if pd.notna(v) else "-")
    )
    c_view["均价线占比%"] = c_view["above_vwap_ratio"].apply(
        lambda v: round(float(v) * 100.0, 1) if pd.notna(v) else None
    )
    ev_dr = st.dataframe(
        c_view[
            [
                "code",
                "name",
                "concept_name",
                "gain_rank_in_theme",
                "cum_ret_since_launch",
                "lianban_count",
                "daily_initiative_score",
                "intraday_5m_score",
                "total_dragon_score",
                "站稳均价线",
                "均价线占比%",
                "first_mover_rank",
                "evidence_tags",
                "concept_tags",
            ]
        ].rename(
            columns={
                "code": "代码",
                "name": "名称",
                "concept_name": "所属主线",
                "gain_rank_in_theme": "波段涨幅排名",
                "cum_ret_since_launch": "启动后累计涨幅%",
                "lianban_count": "连板",
                "daily_initiative_score": "日线分(60)",
                "intraday_5m_score": "5m主动分(40)",
                "total_dragon_score": "龙头总分",
                "first_mover_rank": "率先拉起排名",
                "evidence_tags": "龙头辨识度证据",
                "concept_tags": "全部概念标签",
            }
        ),
        use_container_width=True,
        hide_index=True,
        column_config=PINNED_STOCK_COLS,
        key="tbl_dragon_cands",
        on_select="rerun",
        selection_mode="single-row",
    )
    handle_dataframe_stock_select(
        ev_dr,
        c_view,
        table_key="tbl_dragon_cands",
        source="🐉 主线龙头雷达",
    )

    # 3. 5-Minute Intraday Normalized Comparison + Single-Stock VWAP Chart
    render_section_anchor("dr-5m")
    # Deduplicate stock codes ONLY for the chart query/legend so overlapping themes don't plot duplicate curves
    unique_peers = list(dict.fromkeys(day_cands["code"].astype(str).tolist()))
    code_to_name = dict(zip(day_cands["code"].astype(str), day_cands["name"].astype(str)))
    bars_5m = load_bars_5m(unique_peers, sel_day)
    if bars_5m.empty:
        st.caption(
            "💡 该日期尚未缓存 5 分钟 K 线。请前往 **「⚙️ 数据与系统 → 🔄 数据同步与任务」→ 第四步独立异步专区** 触发剪枝 5 分钟 VWAP 同步。"
        )
        return

    peers_with_5m = [c for c in unique_peers if c in set(bars_5m["code"].astype(str).tolist())]
    if len(peers_with_5m) > 6:
        plot_peers = st.multiselect(
            f"选择参与 5 分钟日内涨幅对比的龙头标的（当前有 {len(peers_with_5m)} 只缓存了 5m 数据，默认展示总分前 6 只）",
            options=peers_with_5m,
            default=peers_with_5m[:6],
            format_func=lambda c: f"{c} {code_to_name.get(c, '')}",
            key="dr_5m_cmp_peers",
        )
    else:
        plot_peers = peers_with_5m

    if not plot_peers:
        return

    pre_map = load_stocks_preclose_on_date(plot_peers, sel_day)

    c_left, c_right = st.columns([1.2, 1.0])
    with c_left:
        fig_cmp = go.Figure()
        palette = [RED, ORANGE, CYAN, "#a855f7", GREEN, "#f472b6", "#eab308", "#14b8a6"]
        for idx, c in enumerate(plot_peers):
            sub_5m = bars_5m[bars_5m["code"].astype(str) == c].sort_values("bar_time")
            if sub_5m.empty:
                continue
            pre = pre_map.get(c) or float(sub_5m["open"].iloc[0] or 1.0)
            pct_series = ((sub_5m["close"].astype(float) - pre) / pre * 100.0).round(2)
            fig_cmp.add_trace(
                go.Scatter(
                    x=sub_5m["bar_time"],
                    y=pct_series,
                    mode="lines",
                    name=f"{code_to_name.get(c, c)} ({c})",
                    line=dict(color=palette[idx % len(palette)], width=2.2),
                )
            )
        apply_chart_layout(
            fig_cmp,
            title=f"{fmt_date(sel_day)} 核心候选 5 分钟分时涨幅横向对比（看谁最先拉起带动）",
            height=340,
            xaxis=dict(type="category"),
        )
        fig_cmp.update_yaxes(title_text="日内涨幅 %", zeroline=True, zerolinecolor="#475569")
        st.plotly_chart(fig_cmp, use_container_width=True)

    with c_right:
        pr1, pr2 = st.columns([2.2, 1.0])
        sel_peer = pr1.selectbox(
            "选择单只核心股查看「5分钟价格 vs 分时均价线 (VWAP)」",
            options=plot_peers,
            format_func=lambda c: f"{c} {code_to_name.get(c, '')}",
            key="dr_sel_peer_5m",
        )
        pr2.markdown("<div style='height:1.72rem;'></div>", unsafe_allow_html=True)
        if pr2.button("📈 前复权日K", use_container_width=True, key="btn_dr_open_kline"):
            request_stock_kline_dialog(sel_peer, source="🐉 主线龙头雷达")
        g5 = bars_5m[bars_5m["code"].astype(str) == sel_peer].sort_values("bar_time").copy()
        if not g5.empty:
            cum_a = pd.to_numeric(g5["amount"], errors="coerce").fillna(0.0).cumsum()
            cum_v = pd.to_numeric(g5["volume"], errors="coerce").fillna(0.0).cumsum()
            g5["vwap"] = np.where(cum_v > 0, cum_a / cum_v, g5["close"])
            fig_v = go.Figure()
            fig_v.add_trace(go.Scatter(x=g5["bar_time"], y=g5["close"], name="5m收盘价", mode="lines", line=dict(color=RED, width=2.2)))
            fig_v.add_trace(go.Scatter(x=g5["bar_time"], y=g5["vwap"], name="分时均价线 (VWAP)", mode="lines", line=dict(color="#facc15", width=2.0, dash="dash")))
            apply_chart_layout(
                fig_v,
                title=f"{sel_peer} {code_to_name.get(sel_peer, '')} 分时均价线承接检验",
                height=300,
                xaxis=dict(type="category"),
            )
            fig_v.update_yaxes(title_text="价格")
            st.plotly_chart(fig_v, use_container_width=True)
