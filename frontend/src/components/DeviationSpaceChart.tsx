import { lazy, Suspense } from "react";
import type { AnomalySpaceRow } from "../types";

const Chart = lazy(() => import("./Chart"));

export function DeviationSpaceChart({ row }: { row: AnomalySpaceRow }) {
  const series = [
    { name: "10 日线", field: "line_10", color: "#2369de" },
    { name: "30 日线", field: "line_30", color: "#11998c" },
    { name: "首板涨停价", field: "limit_price", color: "#df574c" },
  ] as const;
  return <div>
    <div className="legend">{series.map(s => <span key={s.name} style={{color: s.color}}>{s.name}</span>)}</div>
    <Suspense fallback={<div className="chart">载入图表…</div>}>
      <Chart label={row.name + " 等待期收平时首板测算价，单位元"} option={{
        grid: { left: 53, right: 22, top: 20, bottom: 27 },
        xAxis: { type: "category", boundaryGap: false, data: row.paths.map(p => "T+" + p.start),
          axisTick: { show: false }, axisLine: { show: false } },
        yAxis: { type: "value", scale: true, splitNumber: 4, splitLine: { lineStyle: { color: "#e7edf4" } } },
        series: series.map(s => ({ name: s.name, type: "line", symbolSize: 7,
          itemStyle: {color: s.color}, data: row.paths.map(p => p.first[s.field]) })),
      }} />
    </Suspense>
  </div>;
}
