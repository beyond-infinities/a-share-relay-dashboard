import { useEffect, useState, type ReactNode } from "react";
import { boards, titles, type BoardId, type ChartId } from "./catalog";

// Only standalone views can go fullscreen. Never hide a form's result or its error.
const standalone = new Set<ChartId>([
  "summary", "promotion", "themes", "ladder", "comparison", "risk", "space", "cycle",
  "trend", "breadth", "profit", "history", "closed", "attribution", "usage", "configs",
]);
export function ChartTitle({ chart, children, id, htmlFor, zoom = standalone.has(chart) }: {
  chart: ChartId; children?: ReactNode; id?: string; htmlFor?: string; zoom?: boolean;
}) {
  const [full, setFull] = useState(false);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!full || !document.fullscreenElement) return;
    const reset = () => { if (!document.fullscreenElement) setFull(false); };
    document.addEventListener("fullscreenchange", reset);
    reset();
    return () => document.removeEventListener("fullscreenchange", reset);
  }, [full]);
  return <>
    <h2 className="chart-title" data-chart={chart} id={id} tabIndex={-1}>
      {htmlFor ? <label htmlFor={htmlFor}>{titles[chart]}</label> : titles[chart]}{children}
    </h2>
    {zoom && ("showPopover" in HTMLElement.prototype || document.fullscreenEnabled) &&
      <button type="button" className="chart-zoom" aria-expanded={full}
      title={(full ? "退出放大" : "放大") + titles[chart]} onClick={async e => {
        const panel = e.currentTarget.closest<HTMLElement>(".panel, [data-zoom-panel]");
        if (!panel) return;
        setFailed(false);
        try {
          // Keep the mounted chart and its selection. A browser may deny fullscreen
          // even when fullscreenEnabled is true (for example in embedded views).
          if (typeof panel.showPopover === "function") {
            if (panel.matches(":popover-open")) { panel.hidePopover(); return; }
            panel.popover = "auto";
            panel.showPopover();
            setFull(true);
            const restore = () => {
              if (panel.matches(":popover-open")) return;
              panel.removeEventListener("toggle", restore);
              panel.popover = null;
              setFull(false);
            };
            panel.addEventListener("toggle", restore);
          } else if (document.fullscreenElement) await document.exitFullscreen();
          else { await panel.requestFullscreen(); setFull(true); }
        } catch { panel.popover = null; setFull(false); setFailed(true); }
      }}>
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true">
        <path d={full ? "M9 4v5H4m16 0h-5V4m0 16v-5h5M4 15h5v5" : "M4 9V4h5m6 0h5v5m0 6v5h-5M9 20H4v-5"} />
      </svg>
    </button>}
    {failed && <small role="status">浏览器暂时无法放大图表</small>}
  </>;
}

// An explicit slot (including an empty state) is required for each registered chart.
export function BoardCharts<B extends BoardId>({ board, slots }: {
  board: B;
  slots: Record<(typeof boards)[B]["charts"][number], ReactNode>;
}) {
  const order: readonly (keyof typeof slots)[] = boards[board].charts;
  return <div className="board-grid">
    {order.map(key => slots[key] && <div key={key} data-slot={key}>{slots[key]}</div>)}
  </div>;
}
