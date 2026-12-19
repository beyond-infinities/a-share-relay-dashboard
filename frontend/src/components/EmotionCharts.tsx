import { useEffect } from "react";
import * as echarts from "echarts/core";
import { MarkAreaComponent } from "echarts/components";
import type { EmotionDay, MarketBreadth } from "../types";
import Chart from "./Chart";

echarts.use([MarkAreaComponent]);

const red = "#d64246", green = "#008368", grey = "#74859d", amber = "#cf750e", blue = "#2568dc";
const splitLine = { lineStyle: { color: "#edf1f7" } };
const axisLine = { lineStyle: { color: "#d7e1ed" }, onZero: false };
const group = "emotion-history";

export function DistributionChart({ day }: { day: MarketBreadth }) {
  const groups = [
    { name: "下跌", color: green, start: 0, size: day.declines },
    { name: "记录为零", color: grey, start: day.declines, size: day.zeros },
    { name: "上涨", color: red, start: day.declines + day.zeros, size: day.advances },
  ];
  const option = {
    grid: { left: 9, right: 19, top: 14, bottom: 8, containLabel: true },
    xAxis: { type: "category", data: day.samples.map((_, i) => String(i + 1)), boundaryGap: false,
      axisLine, axisTick: { show: false }, axisLabel: { hideOverlap: true } },
    yAxis: { type: "value", splitNumber: 4, splitLine, axisLabel: { formatter: "{value}%" } },
    tooltip: { trigger: "axis", renderMode: "richText", confine: true,
      formatter: (items: { axisValue: string }[]) => {
        const sample = day.samples[Number(items[0]?.axisValue) - 1];
        return sample ? sample[0] + "   " + sample[1] + "%" : "";
      } },
    series: groups.filter(g => g.size).map(({ name, color, start, size }) => ({
      type: "line", name, showSymbol: size === 1, symbol: "circle", symbolSize: 7,
      clip: false, itemStyle: { color }, areaStyle: { opacity: 0.13 },
      data: day.samples.slice(start, start + size).map(([, value], i) => [start + i, value]),
    })),
  };
  return <Chart label="各股原始涨跌幅从低到高排列，悬停查看代码和涨跌幅" option={option} />;
}

type Metric = { [K in keyof EmotionDay]: EmotionDay[K] extends number | null ? K : never }[keyof EmotionDay];

export function TrendCharts({ rows }: { rows: EmotionDay[] }) {
  useEffect(() => {
    echarts.connect(group);
    return () => { echarts.disconnect(group); };
  }, []);
  const sessions = rows.map(row => row.trade_date.replace(/^(....)(..)(..)$/, "$1-$2-$3"));
  const base = {
    grid: { left: 12, right: 15, top: 17, bottom: 9, containLabel: true },
    xAxis: { type: "category", data: sessions, axisLine, axisTick: { show: false },
      axisLabel: { formatter: (date: string) => date.slice(5), hideOverlap: true } },
  };
  function series(key: Metric, name: string, color: string, axis = 0, type = "line") {
    return { name, type, yAxisIndex: axis, itemStyle: { color }, barMaxWidth: 22,
      data: rows.map(row => row[key]), symbol: "circle", symbolSize: rows.length > 25 ? 4 : 7,
      connectNulls: false, showAllSymbol: true, lineStyle: { width: 2 } };
  }
  const axis = { type: "value", splitNumber: 4, splitLine };
  const secondary = { ...axis, splitLine: { show: false } };
  const percent = { axisLabel: { formatter: "{value}%" } };
  const index = rows.some(row => row.sh_index_close != null);
  const score = {
    ...series("emotion_score", "接力情绪分", blue),
    markArea: { silent: true, data: [
      [{ yAxis: 0, itemStyle: { color: "#ecf7ff" } }, { yAxis: 22 }],
      [{ yAxis: 78, itemStyle: { color: "#fff1ef" } }, { yAxis: 100 }],
    ] },
  };
  const reference = { ...series("sh_index_close", "上证指数", grey, 1),
    lineStyle: { type: "dashed", width: 1.6 },
    showSymbol: rows.some((row, i) => row.sh_index_close != null &&
      rows[i - 1]?.sh_index_close == null && rows[i + 1]?.sh_index_close == null) };
  const panels = [
    { title: "接力情绪评分", yAxis: [{ ...axis, min: 0, max: 100, interval: 20 }, { ...secondary, show: index, scale: true }],
      series: index ? [score, reference] : [score] },
    { title: "涨跌停与连板高度", yAxis: [{ ...axis, minInterval: 1 }, { ...secondary, minInterval: 1 }],
      series: [series("zt_count", "涨停", red, 0, "bar"), series("dt_count", "跌停", green, 0, "bar"),
        series("max_height", "最高板", amber, 1)] },
    { title: "接力表现", yAxis: [{ ...axis, ...percent }, { ...secondary, ...percent, min: 0, max: 100, interval: 25 }],
      series: [series("prev_lb_avg_pct", "昨连板均幅", red), series("promo_1_to_2_rate", "1 进 2", amber, 1),
        series("promo_2_to_3_rate", "2 进 3", blue, 1)] },
  ];
  return <div className="trend-grid">
    {panels.map(({ title, series, yAxis }, i) => <section className="panel" key={title}>
      <div className="panel-head"><h2>{title}</h2>
        <div className="legend">{series.map(item => <span key={item.name} style={{ color: item.itemStyle.color }}>
          {item.name}{item.yAxisIndex === 1 && " (右)"}
        </span>)}</div>
      </div>
      {series.some(s => s.data.some(v => v != null)) ?
        <Chart group={group} label={title} option={{ ...base, yAxis, series }} /> :
        <div className="empty">暂无可核数据</div>}
      {i === 0 && <div className="score-key hint">
        <span>冰点区 &lt; 22</span><span>高潮区 ≥ 78</span>{!index && "上证指数待核"}
      </div>}
      {i === 2 && <p className="hint">昨日连板样本缺失或待核时，均幅和晋级率留空。</p>}
    </section>)}
  </div>;
}
