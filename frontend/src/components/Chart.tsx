import { useEffect, useRef } from "react";
import * as echarts from "echarts/core";
import { BarChart, LineChart } from "echarts/charts";
import { GridComponent, TooltipComponent } from "echarts/components";
import { CanvasRenderer } from "echarts/renderers";

echarts.use([BarChart, LineChart, GridComponent, TooltipComponent, CanvasRenderer]);

export default function Chart({ option, label }: { option: echarts.EChartsCoreOption; label: string }) {
  const container = useRef<HTMLDivElement>(null);
  const instance = useRef<echarts.ECharts>();
  useEffect(() => {
    const element = container.current!;
    const chart = echarts.init(element);
    instance.current = chart;
    const resize = new ResizeObserver(() => chart.resize());
    resize.observe(element);
    return () => {
      resize.disconnect();
      chart.dispose();
      instance.current = undefined;
    };
  }, []);
  useEffect(() => {
    instance.current?.setOption({
      animation: false, textStyle: { fontFamily: '"Microsoft YaHei", "PingFang SC", sans-serif', color: "#56667d" },
      tooltip: { trigger: "axis", renderMode: "richText", confine: true, backgroundColor: "#fff" },
      ...option,
    }, true);
  }, [option]);
  return <div ref={container} className="chart" role="img" aria-label={label} />;
}
