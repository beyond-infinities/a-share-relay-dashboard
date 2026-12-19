import { lazy, Suspense } from "react";
import type { ThemeObservation } from "../types";

const Chart = lazy(() => import("./Chart"));

export function ActivityStageChart({ rows }: { rows: ThemeObservation[] }) {
  const top = rows.slice(0, 6);
  const option = {
    grid: { left: 90, top: 7, right: 26, bottom: 4 },
    xAxis: { type: "value", show: false, minInterval: 1 },
    yAxis: {
      type: "category", inverse: true, data: top.map(r => r.concept_name),
      axisLine: { show: false }, axisTick: { show: false },
      axisLabel: { width: 82, overflow: "truncate", interval: 0, color: "#27364c" },
    },
    series: [
      { name: "涨停家数", type: "bar", barWidth: 12, data: top.map(r => r.activity.zt_count),
        itemStyle: { color: "#b7d4ff", borderRadius: 3 },
        label: { show: true, position: "right", color: "#25354a", fontWeight: 600 } },
      { name: "连板家数", type: "bar", barWidth: 12, barGap: "-100%",
        data: top.map(r => r.activity.lianban_count), itemStyle: { color: "#2865d5", borderRadius: 3 } },
    ],
  };
  return <Suspense fallback={<div className="chart">载入图表…</div>}>
    <Chart label="题材涨停与连板家数，详细数值见下表" option={option} />
  </Suspense>;
}
