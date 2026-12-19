import { useEffect, useRef } from "react";
import * as echarts from "echarts";
import type { ThemeObservation } from "../types";

export function ActivityStageChart({ rows }: { rows: ThemeObservation[] }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!ref.current) return;
    const chart = echarts.init(ref.current);
    chart.setOption({
      animationDuration: 350,
      grid: { left: 38, right: 18, top: 20, bottom: 42 },
      tooltip: { trigger: "axis" },
      xAxis: { type: "category", data: rows.map((row) => row.concept_name), axisLabel: { color: "#9fb0c7", rotate: 28 } },
      yAxis: { type: "value", name: "涨停家数", nameTextStyle: { color: "#9fb0c7" }, axisLabel: { color: "#9fb0c7" } },
      series: [{ type: "bar", barMaxWidth: 28, data: rows.map((row) => ({ value: row.activity.zt_count, itemStyle: { color: row.divergence ? "#f59e0b" : "#3b82f6" } })) }],
    });
    const resize = () => chart.resize();
    window.addEventListener("resize", resize);
    return () => { window.removeEventListener("resize", resize); chart.dispose(); };
  }, [rows]);
  return <div ref={ref} className="chart" aria-label="题材活跃度图表" />;
}
