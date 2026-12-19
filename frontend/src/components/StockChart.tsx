import { useMemo, useState } from "react";
import * as echarts from "echarts/core";
import { CandlestickChart } from "echarts/charts";
import { DataZoomComponent, LegendComponent, MarkLineComponent, MarkPointComponent } from "echarts/components";
import { averages } from "../types";
import type { StockHistory } from "../types";
import Chart from "./Chart";

echarts.use([CandlestickChart, DataZoomComponent, LegendComponent, MarkLineComponent, MarkPointComponent]);

const periods = [60, 120, 250, 0];
const colors = ["#306bd9", "#ce7009", "#774cc9", "#028993", "#b74289", "#6a778e"];
const rise = "#d63b40", fall = "#00846a";
const format = (day: string) => day.slice(0, 4) + "-" + day.slice(4, 6) + "-" + day.slice(6);

export type TradePoint = { trade_date: string; side: "BUY" | "SELL"; plot_price: number; quantity: number };
function makeOption(bars: StockHistory["bars"], limit: number, line: number | null, points?: TradePoint[]) {
  const dates = bars.map(b => format(b.trade_date));
  const zoom = { xAxisIndex: [0, 1], startValue: limit ? Math.max(0, bars.length - limit) : 0,
    endValue: bars.length - 1, filterMode: "filter" };
  return {
    legend: { data: [...averages], top: 0, left: "center", type: "plain", itemWidth: 12,
      itemGap: 9, textStyle: { color: "#495b72" } },
    grid: [
      { left: 58, right: 18, top: 54, bottom: "33%" },
      { left: 58, right: 18, top: "74%", bottom: 56 },
    ],
    axisPointer: { link: [{ xAxisIndex: "all" }] },
    tooltip: { trigger: "axis", axisPointer: { type: "cross" }, renderMode: "richText", confine: true,
      backgroundColor: "#fff", textStyle: { fontSize: 12 } },
    xAxis: [0, 1].map(gridIndex => ({
      gridIndex, type: "category", data: dates, boundaryGap: true,
      axisLine: { lineStyle: { color: "#ccd7e5" } }, axisTick: { show: false },
      axisLabel: { color: "#607188", show: gridIndex === 1, showMaxLabel: false, hideOverlap: true },
    })),
    yAxis: [0, 1].map(gridIndex => ({
      gridIndex, type: "value", scale: gridIndex === 0, splitNumber: gridIndex ? 2 : 5,
      ...(gridIndex || line == null ? {} : {
        max: ({ max }: { max: number }) => Math.max(max, line) * 1.03,
        min: ({ min }: { min: number }) => Math.min(min, line) * 0.97,
        axisLabel: { showMinLabel: false, showMaxLabel: false },
      }),
      name: gridIndex ? "成交额 (亿)" : "价格 (元)", nameGap: 9,
      splitLine: { lineStyle: { color: "#edf1f7" } },
    })),
    dataZoom: [{ ...zoom, type: "inside" }, { ...zoom, type: "slider", height: 20, bottom: 3,
      showDetail: false, brushSelect: false }],
    series: [
      { name: "日 K", type: "candlestick", barMaxWidth: 16,
        itemStyle: { color: rise, color0: fall, borderColor: rise, borderColor0: fall },
        dimensions: ["开盘", "收盘", "最低", "最高"],
        data: bars.map(b => [b.qfq_open, b.qfq_close, b.qfq_low, b.qfq_high]),
        markPoint: points && { symbol: "pin", symbolSize: 34, data: points.map(p => ({
          coord: [format(p.trade_date), p.plot_price], value: p.side === "BUY" ? "B" : "S",
          name: p.quantity + " 股 · " + p.plot_price.toFixed(2),
          itemStyle: { color: p.side === "BUY" ? rise : "#087da1" },
        })) },
        markLine: line == null ? undefined : {
          silent: true, symbol: "none", lineStyle: { type: "dashed", color: "#bb6521" },
          label: { position: "insideEndTop", formatter: "T+1 " + line.toFixed(2) }, data: [{ yAxis: line }],
        },
      },
      ...averages.map((name, i) => ({
        name, type: "line", data: bars.map(b => b[name]), showSymbol: false, connectNulls: false,
        lineStyle: { width: 1.35 }, itemStyle: { color: colors[i] },
      })),
      { name: "成交额 (亿)", type: "bar", xAxisIndex: 1, yAxisIndex: 1, barMaxWidth: 16,
        data: bars.map(b => ({ value: b.amount_yi,
          itemStyle: { color: b.qfq_close >= b.qfq_open ? rise : fall, opacity: 0.72 } })) },
    ],
  };
}

export default function StockChart({ history, line, points }: {
  history: Pick<StockHistory, "bars">; line: number | null; points?: TradePoint[];
}) {
  const [limit, setLimit] = useState(points ? 0 : 120);
  const [showLine, setShowLine] = useState(true);
  const bars = history.bars;
  const last = bars[bars.length - 1];
  const option = useMemo(() => makeOption(bars, limit, showLine ? line : null, points), [bars, limit, line, showLine, points]);
  return <>
    <div className="stock-summary">
      <div className="stock-prices">
        <strong className={last.pct_chg == null || !last.pct_chg ? "" : last.pct_chg > 0 ? "up" : "down"}>
          {last.qfq_close.toFixed(2)} <span>{last.pct_chg == null ? "涨幅待核" : (last.pct_chg > 0 ? "+" : "") + last.pct_chg.toFixed(2) + "%"}</span>
        </strong>
        <span>开 {last.qfq_open.toFixed(2)}</span><span>高 {last.qfq_high.toFixed(2)}</span>
        <span>低 {last.qfq_low.toFixed(2)}</span>
        <span>换手 {last.turnover == null ? "待核" : last.turnover.toFixed(2) + "%"}</span>
        <span>成交 {last.amount_yi == null ? "待核" : last.amount_yi.toFixed(2) + " 亿"}</span>
      </div>
      {line != null && <label><input type="checkbox" checked={showLine}
        onChange={event => setShowLine(event.target.checked)} />T+1 测算线</label>}
      <div role="group" className="switches" aria-label="日线区间">
        {periods.map(n => <button key={n} aria-pressed={limit === n} onClick={() => setLimit(n)}>
          {n ? n + " 日" : "全部"}
        </button>)}
      </div>
    </div>
    <Chart label="前复权日 K、移动均线和成交额" option={option} />
    <p className="hint">共 {bars.length} 根本地日线 · 点击均线图例切换显示，拖动下方滑块缩放区间。</p>
    {!points && <p className="hint" title={line?.toString()}>{line == null ? "T+1 测算线待核" : `T+1 测算线约 ${line.toFixed(2)} 元 · 仅为基准收平情景下的测算`}</p>}
  </>;
}
