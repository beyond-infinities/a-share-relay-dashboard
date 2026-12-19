import { useEffect, useRef } from "react";
import * as echarts from "echarts";
import type { AnomalySpaceRow } from "../types";

export function DeviationSpaceChart({ rows }: { rows: AnomalySpaceRow[] }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!ref.current) return;
    const chart = echarts.init(ref.current);
    chart.setOption({
      animationDuration: 350,
      grid: { left: 42, right: 18, top: 24, bottom: 45 },
      tooltip: { trigger: "axis", valueFormatter: (value: unknown) => `${value ?? "待核"}%` },
      legend: { textStyle: { color: "#9fb0c7" } },
      xAxis: { type: "category", data: rows.map((row) => row.code), axisLabel: { color: "#9fb0c7" } },
      yAxis: { type: "value", name: "原始距离 %", nameTextStyle: { color: "#9fb0c7" }, axisLabel: { color: "#9fb0c7" } },
      series: [
        { name: "T+1测算线距收盘", type: "bar", data: rows.map((row) => row.distance.close_pct) },
        { name: "测算线距日线最高", type: "bar", data: rows.map((row) => row.distance.intraday_pct) },
      ],
    });
    const resize = () => chart.resize();
    window.addEventListener("resize", resize);
    return () => { window.removeEventListener("resize", resize); chart.dispose(); };
  }, [rows]);
  return <div ref={ref} className="chart" aria-label="异动空间原始距离图表" />;
}
