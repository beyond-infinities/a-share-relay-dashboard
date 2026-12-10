"""Tab 5: Broker trade record import, FIFO round-trip matching, concept filtering, and B/S K-line replay."""

from __future__ import annotations

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

from src.db import (
    clear_all_trades,
    delete_trade_execution,
    insert_trade_executions,
    load_round_trips,
    load_trade_executions,
    update_round_trip_tags,
)
from src.history_store import get_history_stats, load_stock_kline
from src.trade_analytics import (
    compute_attribution_breakdown,
    refresh_trade_round_trips,
    summarize_round_trips,
)
from src.trade_importer import (
    CSVExcelTradeAdapter,
    build_execution_record,
    generate_sample_csv_bytes,
)
from ui.common import (
    CYAN,
    GREEN,
    ORANGE,
    PINNED_STOCK_COLS,
    RED,
    apply_chart_layout,
    attach_concept_tags,
    collect_tag_counts,
    fmt_date,
    render_section_anchor,
    track_action,
)


def _render_trade_kline_bs(sel_row: pd.Series, exec_df: pd.DataFrame) -> None:
    """Render Candlestick + Volume + B/S markers for the selected trade round trip."""
    code = str(sel_row["code"])
    entry_date = str(sel_row["entry_date"])
    exit_date = str(sel_row["exit_date"] or "")
    start_dt = (pd.to_datetime(entry_date) - pd.Timedelta(days=35)).strftime("%Y%m%d")
    end_ref = pd.to_datetime(exit_date) if exit_date else pd.Timestamp.now()
    end_dt = (end_ref + pd.Timedelta(days=25)).strftime("%Y%m%d")

    kline = load_stock_kline(code, start_date=start_dt, end_date=end_dt)
    if kline.empty:
        st.caption("📉 尚未拉取该股历史日线。请前往 **「⚙️ 数据与系统 → 🔄 数据同步与任务」** 勾选「交割单个股日线」或「全市场历史日线」同步后即可查看 B/S 买卖点 K 线图。")
        return

    kline = kline.copy()
    kline["date_lbl"] = kline["trade_date"].apply(lambda d: fmt_date(str(d))[5:])
    date_to_lbl = dict(zip(kline["trade_date"].astype(str), kline["date_lbl"]))

    fig_k = make_subplots(
        rows=2,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.06,
        row_heights=[0.72, 0.28],
    )
    fig_k.add_trace(
        go.Candlestick(
            x=kline["date_lbl"],
            open=kline["open"],
            high=kline["high"],
            low=kline["low"],
            close=kline["close"],
            name="日K",
            increasing_line_color=RED,
            decreasing_line_color=GREEN,
        ),
        row=1,
        col=1,
    )

    vol_colors = [RED if c >= o else GREEN for c, o in zip(kline["close"], kline["open"])]
    fig_k.add_trace(
        go.Bar(x=kline["date_lbl"], y=kline["amount"] / 1e8, name="成交额(亿)", marker_color=vol_colors, opacity=0.65),
        row=2,
        col=1,
    )

    sub_exec = exec_df[
        (exec_df["code"].astype(str) == code)
        & (exec_df["trade_date"].astype(str) >= str(kline["trade_date"].min()))
        & (exec_df["trade_date"].astype(str) <= str(kline["trade_date"].max()))
    ]
    buys = sub_exec[sub_exec["side"] == "BUY"]
    sells = sub_exec[sub_exec["side"] == "SELL"]
    if not buys.empty:
        fig_k.add_trace(
            go.Scatter(
                x=[date_to_lbl.get(str(d), "") for d in buys["trade_date"]],
                y=buys["price"],
                mode="markers+text",
                name="买入 (B)",
                text=["B"] * len(buys),
                textposition="bottom center",
                marker=dict(symbol="triangle-up", size=12, color="#facc15", line=dict(color="#111827", width=1)),
            ),
            row=1,
            col=1,
        )
    if not sells.empty:
        fig_k.add_trace(
            go.Scatter(
                x=[date_to_lbl.get(str(d), "") for d in sells["trade_date"]],
                y=sells["price"],
                mode="markers+text",
                name="卖出 (S)",
                text=["S"] * len(sells),
                textposition="top center",
                marker=dict(symbol="triangle-down", size=12, color=CYAN, line=dict(color="#111827", width=1)),
            ),
            row=1,
            col=1,
        )

    apply_chart_layout(
        fig_k,
        title=f"{code} {sel_row['name']} 买卖点复盘 K 线 ({sel_row.get('entry_bs_diagnosis', '')} → {sel_row.get('exit_bs_diagnosis', '')})",
        height=390,
        xaxis_rangeslider_visible=False,
    )
    fig_k.update_xaxes(type="category")
    fig_k.update_yaxes(title_text="价格", row=1, col=1)
    fig_k.update_yaxes(title_text="成交(亿)", row=2, col=1)
    st.plotly_chart(fig_k, use_container_width=True)


def render_trades_tab() -> None:
    """Render Tab 5: Broker trade record import, FIFO round-trip matching, and emotion attribution."""
    st.subheader("💼 交割单与交易情绪归因分析")
    trips_df = load_round_trips()
    exec_df = load_trade_executions()

    hist_stats = get_history_stats()
    if hist_stats["bar_count"] > 0:
        st.caption(
            f"🗄️ **DuckDB 历史底座**：已收录 **{hist_stats['stock_count']}** 只股票 / **{hist_stats['bar_count']:,}** 条日线 "
            f"（{fmt_date(hist_stats['min_date'])} ~ {fmt_date(hist_stats['max_date'])}） | "
            f"已重建全市场历史情绪 **{hist_stats['rebuilt_days']}** 天 · 如需补齐 K 线或刷新归因请前往 **「⚙️ 数据与系统 → 🔄 数据同步与任务」**"
        )
    else:
        st.info(
            "🗄️ **历史行情底座 (`data/history.duckdb`) 尚未初始化**：请前往 **「⚙️ 数据与系统 → 🔄 数据同步与任务」** 一键补齐交割单个股 K 线或全市场近 3 年日线与历史大盘情绪。"
        )

    render_section_anchor("tr-import")
    with st.expander("📥 导入券商交割单 (CSV / Excel) 或手工录入成交", expanded=trips_df.empty):
        col_imp, col_man = st.columns([1.15, 1.0])
        with col_imp:
            st.markdown("**1) 批量导入同花顺 / 东方财富 / 券商导出文件**")
            st.download_button(
                "📄 下载标准导入示例 CSV 模板",
                data=generate_sample_csv_bytes(),
                file_name="sample_trades_template.csv",
                mime="text/csv",
            )
            uploaded = st.file_uploader(
                "上传交割单 / 历史成交导出文件（支持 .csv / .xlsx / .xls，自动识别 GBK/UTF-8 及哈希去重）",
                type=["csv", "xlsx", "xls"],
                key="trade_file_uploader",
            )
            with st.popover("⚙️ 可选：手动指定列名映射（如自动识别失败）"):
                ov_date = st.text_input("日期列名", value="", placeholder="如: 成交日期")
                ov_code = st.text_input("代码列名", value="", placeholder="如: 证券代码")
                ov_side = st.text_input("买卖列名", value="", placeholder="如: 买卖标志")
                ov_price = st.text_input("价格列名", value="", placeholder="如: 成交均价")
                ov_qty = st.text_input("数量列名", value="", placeholder="如: 成交数量")

            if uploaded is not None and st.button("🚀 导入并自动关联大盘情绪", type="primary", key="btn_import_trades"):
                overrides = {
                    k: v.strip()
                    for k, v in {
                        "trade_date": ov_date,
                        "code": ov_code,
                        "side": ov_side,
                        "price": ov_price,
                        "quantity": ov_qty,
                    }.items()
                    if v.strip()
                }
                try:
                    parsed = CSVExcelTradeAdapter().load_executions(
                        file_bytes=uploaded.getvalue(),
                        filename=uploaded.name,
                        column_overrides=overrides or None,
                    )
                    inserted, dupes = insert_trade_executions(parsed.records)
                    trip_cnt = refresh_trade_round_trips()
                    track_action("💼 交割单归因", "import_trades", f"+{inserted}")
                    st.success(
                        f"导入完成：新增 {inserted} 笔成交，跳过重复 {dupes} 笔，忽略非交易流水 {parsed.skipped_rows} 行，当前共生成 {trip_cnt} 笔交易回合。"
                    )
                    st.rerun()
                except Exception as exc:
                    st.error(f"导入失败: {exc}")

        with col_man:
            st.markdown("**2) 手工单笔补录（适合每日复盘随手记）**")
            with st.form("manual_trade_form", clear_on_submit=True):
                m1, m2, m3 = st.columns(3)
                m_date = m1.text_input("成交日期", value=pd.Timestamp.now().strftime("%Y-%m-%d"))
                m_time = m2.text_input("成交时间", value="09:35:00")
                m_side = m3.selectbox("买卖方向", options=["BUY", "SELL"], format_func=lambda s: "买入" if s == "BUY" else "卖出")

                m4, m5, m6 = st.columns(3)
                m_code = m4.text_input("股票代码", placeholder="如 000158")
                m_name = m5.text_input("股票名称", placeholder="如 常山北明")
                m_price = m6.number_input("成交均价", min_value=0.0, value=10.0, step=0.01, format="%.2f")

                m7, m8, m9 = st.columns(3)
                m_qty = m7.number_input("成交股数", min_value=100, value=1000, step=100)
                m_fees = m8.number_input("总费用(佣金+税)", min_value=0.0, value=5.0, step=1.0, format="%.2f")
                m_note = m9.text_input("单笔备注", placeholder="可选")

                if st.form_submit_button("➕ 添加成交记录"):
                    if not m_code.strip() or m_price <= 0:
                        st.warning("请填写有效的股票代码和成交价格。")
                    else:
                        rec = build_execution_record(
                            trade_date=m_date,
                            trade_time=m_time,
                            code=m_code,
                            name=m_name,
                            side=m_side,
                            price=float(m_price),
                            quantity=int(m_qty),
                            commission=float(m_fees),
                            source="manual",
                            notes=m_note,
                        )
                        inserted, dupes = insert_trade_executions([rec])
                        refresh_trade_round_trips()
                        if inserted:
                            track_action("💼 交割单归因", "manual_add_trade", m_code)
                            st.success("已录入成交记录并刷新回合归因。")
                            st.rerun()
                        else:
                            st.info("该笔完全相同的成交记录已存在（已自动去重）。")

    if trips_df.empty:
        st.info("暂无成交记录。请在上方上传券商导出的 CSV/Excel 交割单，或下载示例模板试跑效果。")
        return

    trips_df = attach_concept_tags(trips_df, max_tags=5)
    t_tag_counts = collect_tag_counts(trips_df)
    t_tag_map = dict(t_tag_counts)
    t_tag_opts = ["全部概念标签"] + [t for t, _ in t_tag_counts]
    sel_trade_tag = st.selectbox(
        "🏷️ 按概念标签筛选交割单（多标签可重叠；一笔交易仅存一份，按所选标签展示归因）",
        options=t_tag_opts,
        format_func=lambda t: t if t == "全部概念标签" else f"{t} ({t_tag_map[t]}笔回合)",
        key="trade_concept_filter",
    )
    if sel_trade_tag != "全部概念标签":
        trips_df = trips_df[trips_df["_concept_list"].apply(lambda lst: sel_trade_tag in lst)].copy()
        if trips_df.empty:
            st.info("当前概念标签下无匹配交易回合。")
            return

    render_section_anchor("tr-kpi")
    kpi = summarize_round_trips(trips_df)
    k1, k2, k3, k4, k5, k6 = st.columns(6)
    k1.metric("已平仓 / 持仓中", f"{kpi['closed_count']} / {kpi['open_count']}")
    k2.metric("累计净盈亏", f"{kpi['total_pnl']:+,.2f} 元")
    k3.metric("回合胜率", f"{kpi['win_rate']:.1f}%", delta=f"均幅 {kpi['avg_return_pct']:+.2f}%", delta_color="off")
    k4.metric("盈亏比 (PF)", f"{kpi['profit_factor']:.2f}", delta=f"赢{kpi['avg_win_pct']:+.1f}% / 亏{kpi['avg_loss_pct']:+.1f}%", delta_color="off")
    k5.metric("平均持仓天数", f"{kpi['avg_holding_days']:.1f} 天")
    k6.metric("累计交易费用", f"{kpi['total_fees']:,.2f} 元")

    closed_df = trips_df[trips_df["status"] == "CLOSED"].sort_values(["exit_date", "id"], ascending=True)
    if not closed_df.empty:
        c_left, c_right = st.columns(2)
        with c_left:
            cum_df = closed_df.copy()
            cum_df["cum_pnl"] = cum_df["net_pnl"].cumsum()
            cum_df["trade_lbl"] = cum_df.apply(lambda r: f"{fmt_date(str(r['exit_date']))[5:]} {r['name'] or r['code']}", axis=1)
            bar_colors = [RED if v >= 0 else GREEN for v in cum_df["net_pnl"]]

            fig_pnl = make_subplots(specs=[[{"secondary_y": True}]])
            fig_pnl.add_trace(
                go.Bar(x=cum_df["trade_lbl"], y=cum_df["net_pnl"], name="单笔净盈亏", marker_color=bar_colors, opacity=0.65),
                secondary_y=False,
            )
            fig_pnl.add_trace(
                go.Scatter(x=cum_df["trade_lbl"], y=cum_df["cum_pnl"], name="累计净盈亏", mode="lines+markers", line=dict(color=ORANGE, width=2.5)),
                secondary_y=True,
            )
            apply_chart_layout(
                fig_pnl,
                title="已平仓单笔盈亏 & 累计收益曲线",
                height=320,
                xaxis=dict(type="category"),
            )
            fig_pnl.update_yaxes(title_text="单笔(元)", secondary_y=False, zeroline=True, zerolinecolor="#475569")
            fig_pnl.update_yaxes(title_text="累计(元)", secondary_y=True)
            st.plotly_chart(fig_pnl, use_container_width=True)

        with c_right:
            attr_dim = st.radio(
                "归因维度",
                options=["entry_emotion_phase", "entry_tier_label", "entry_bs_diagnosis", "exit_bs_diagnosis", "strategy_tag"],
                format_func=lambda x: {
                    "entry_emotion_phase": "买入情绪阶段",
                    "entry_tier_label": "买入连板层级",
                    "entry_bs_diagnosis": "自动买点画像",
                    "exit_bs_diagnosis": "自动卖点画像",
                    "strategy_tag": "主观策略标签",
                }[x],
                horizontal=True,
                key="trade_attr_dim",
            )
            attr_df = compute_attribution_breakdown(trips_df, attr_dim)
            if not attr_df.empty:
                fig_attr = make_subplots(specs=[[{"secondary_y": True}]])
                attr_colors = [RED if v >= 0 else GREEN for v in attr_df["总盈亏"]]
                fig_attr.add_trace(
                    go.Bar(x=attr_df[attr_dim], y=attr_df["总盈亏"], name="总盈亏(元)", marker_color=attr_colors),
                    secondary_y=False,
                )
                fig_attr.add_trace(
                    go.Scatter(x=attr_df[attr_dim], y=attr_df["胜率"], name="胜率(%)", mode="lines+markers+text", text=attr_df["胜率"].apply(lambda v: f"{v:.0f}%"), textposition="top center", line=dict(color=CYAN, width=2.5)),
                    secondary_y=True,
                )
                apply_chart_layout(
                    fig_attr,
                    title="不同市场环境/模式下的盈亏与胜率归因",
                    height=280,
                    xaxis=dict(type="category"),
                )
                fig_attr.update_yaxes(title_text="总盈亏(元)", secondary_y=False, zeroline=True, zerolinecolor="#475569")
                fig_attr.update_yaxes(title_text="胜率 %", secondary_y=True, range=[0, 110])
                st.plotly_chart(fig_attr, use_container_width=True)

        t_col1, t_col2 = st.columns(2)
        with t_col1:
            st.markdown("**按「买入日情绪周期」归因统计**")
            st.dataframe(compute_attribution_breakdown(trips_df, "entry_emotion_phase"), use_container_width=True, hide_index=True)
        with t_col2:
            st.markdown("**按「买入连板层级」归因统计**")
            st.dataframe(compute_attribution_breakdown(trips_df, "entry_tier_label"), use_container_width=True, hide_index=True)

    st.divider()
    render_section_anchor("tr-review")
    st.subheader("🎯 逐笔交易回合复盘与打标")
    display_trips = trips_df.copy()
    display_trips["买入日"] = display_trips["entry_date"].apply(fmt_date)
    display_trips["卖出日"] = display_trips["exit_date"].apply(lambda d: fmt_date(d) if d else "持仓中")
    st.dataframe(
        display_trips[
            [
                "code",
                "name",
                "concept_tags",
                "status",
                "买入日",
                "卖出日",
                "buy_qty",
                "avg_buy_price",
                "avg_sell_price",
                "net_pnl",
                "return_pct",
                "holding_days",
                "entry_emotion_phase",
                "entry_emotion_score",
                "entry_amount_ratio",
                "entry_sector_rank",
                "entry_tier_label",
                "entry_bs_diagnosis",
                "exit_bs_diagnosis",
                "post_exit_3d_max_pct",
                "strategy_tag",
                "mistake_tag",
            ]
        ].rename(
            columns={
                "code": "代码",
                "name": "名称",
                "concept_tags": "概念标签",
                "status": "状态",
                "buy_qty": "买入股数",
                "avg_buy_price": "买均价",
                "avg_sell_price": "卖均价",
                "net_pnl": "净盈亏(元)",
                "return_pct": "收益率(%)",
                "holding_days": "持有天",
                "entry_emotion_phase": "买入日情绪",
                "entry_emotion_score": "情绪分",
                "entry_amount_ratio": "大盘量能比",
                "entry_sector_rank": "板块热度排名",
                "entry_tier_label": "买入板型",
                "entry_bs_diagnosis": "自动买点画像",
                "exit_bs_diagnosis": "自动卖点画像",
                "post_exit_3d_max_pct": "卖后3日最高%",
                "strategy_tag": "策略标签",
                "mistake_tag": "失误标签",
            }
        ),
        use_container_width=True,
        hide_index=True,
        column_config=PINNED_STOCK_COLS,
    )

    trip_options = trips_df["id"].tolist()
    trip_label_map = {
        int(r["id"]): f"#{int(r['id'])} | {fmt_date(str(r['entry_date']))} {r['code']} {r['name']} ({r['net_pnl']:+.0f}元 / {r['entry_emotion_phase']})"
        for _, r in trips_df.iterrows()
    }
    sel_trip_id = st.selectbox("选择一笔回合查看 B/S K线并进行主观打标", options=trip_options, format_func=lambda i: trip_label_map[int(i)])
    sel_row = trips_df[trips_df["id"] == sel_trip_id].iloc[0]
    if sel_row.get("_concept_list"):
        st.caption(f"🏷️ **该股全部概念标签（可重叠）**：{'、'.join(sel_row['_concept_list'])}")
    _render_trade_kline_bs(sel_row, exec_df)

    strategy_presets = ["", "1进2接力", "2进3接力", "高标龙头", "冰点低吸", "首阴反包", "主线首板", "分歧转一致", "其他"]
    mistake_presets = ["", "无明显失误", "高潮追高", "逆情绪硬顶", "退潮未止损", "卖飞", "打板炸板", "仓位过重"]

    e1, e2, e3 = st.columns([1.0, 1.0, 1.5])
    cur_s = str(sel_row["strategy_tag"] or "")
    cur_m = str(sel_row["mistake_tag"] or "")
    if cur_s not in strategy_presets:
        strategy_presets.append(cur_s)
    if cur_m not in mistake_presets:
        mistake_presets.append(cur_m)

    new_strategy = e1.selectbox("策略模式标签", options=strategy_presets, index=strategy_presets.index(cur_s), key=f"stag_{sel_trip_id}")
    new_mistake = e2.selectbox("失误/教训标签", options=mistake_presets, index=mistake_presets.index(cur_m), key=f"mtag_{sel_trip_id}")
    new_note = e3.text_input("交易心得备注", value=str(sel_row["review_note"] or ""), key=f"rnote_{sel_trip_id}")
    if st.button("💾 保存交易标签", key=f"save_trip_{sel_trip_id}"):
        update_round_trip_tags(int(sel_trip_id), new_strategy, new_mistake, new_note)
        track_action("💼 交割单归因", "save_trade_tags", f"#{sel_trip_id}")
        st.success("已保存该笔交易标签与复盘备注！")
        st.rerun()

    with st.expander(f"🧾 原始成交流水 ({len(exec_df)} 笔) 与流水清理"):
        st.caption("提示：如需重新匹配大盘情绪与板块热度归因，请前往 **「⚙️ 数据与系统 → 🔄 数据同步与任务」→ 单步异步维护**。")
        if st.button("🗑️ 清空全部交割单记录", help="仅清空交易流水与回合，不会影响行情复盘数据和复盘笔记"):
            clear_all_trades()
            st.warning("已清空全部交割单记录。")
            st.rerun()

        if not exec_df.empty:
            st.dataframe(
                exec_df[["id", "trade_date", "trade_time", "code", "name", "side", "price", "quantity", "amount", "commission", "stamp_duty", "source"]],
                use_container_width=True,
                hide_index=True,
            )
            del_id = st.number_input("输入要删除的原始流水 id", min_value=1, step=1, value=int(exec_df["id"].iloc[0]))
            if st.button("删除指定流水行"):
                delete_trade_execution(int(del_id))
                refresh_trade_round_trips()
                st.success(f"已删除流水 #{int(del_id)} 并重新撮合。")
                st.rerun()
