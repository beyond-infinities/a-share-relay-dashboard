import { lazy, Suspense, useEffect, useLayoutEffect, useRef, useState } from "react";
import { fetchStockHistory } from "../api/client";
import type { AnomalySpaceRow, Stock, StockHistory } from "../types";

const StockChart = lazy(() => import("./StockChart"));

type Props = {
  stock: Stock; date: string; anomaly?: AnomalySpaceRow; onClose: () => void;
};

function unit(value: number | null | undefined, suffix: string) {
  return value == null ? "待核" : value + suffix;
}

export function StockChartDialog({ stock, date, anomaly, onClose }: Props) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [history, setHistory] = useState<StockHistory>();
  const [error, setError] = useState("");
  const [attempt, retry] = useState(0);

  useLayoutEffect(() => {
    const modal = dialog.current!;
    modal.showModal();
    return () => modal.close();
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    let current = true;
    const timer = window.setTimeout(() => controller.abort(), 15000);
    setHistory(undefined);
    setError("");
    fetchStockHistory(stock.code, date, controller.signal).then(next => {
      if (current) setHistory(next);
    }).catch(() => {
      if (current) setError(controller.signal.aborted ? "日线读取超时" : "无法核对所选股票的日线");
    }).finally(() => window.clearTimeout(timer));
    return () => { current = false; window.clearTimeout(timer); controller.abort(); };
  }, [date, stock.code, attempt]);

  const selected = history?.code === stock.code && history.trade_date === date ? history : undefined;
  const step = selected?.status === "ready" && anomaly?.status === "ready"
    ? anomaly.paths.find(path => path.start === 1)?.first : undefined;
  const line = step ? Math.min(step.line_10, step.line_30) : null;
  const unavailable = selected?.reason === "history_unavailable";
  return <dialog className="stock-modal" ref={dialog} aria-labelledby="stock-title"
    onCancel={event => { event.preventDefault(); onClose(); }}
    onClick={event => { if (event.target === event.currentTarget) onClose(); }}>
    <div className="stock-inner">
      <div className="panel-head">
        <h2 id="stock-title">{stock.name || stock.code} <small>{stock.code}</small><span className="tag">前复权日 K</span></h2>
        <button aria-label="关闭日K线" onClick={onClose}>关闭 ×</button>
      </div>
      <div className="stock-body">
        <div className="muted">复盘日 {date}　{selected?.data_date && `末根日线 ${selected.data_date}`}</div>
        {stock.board_shape && <div className="stock-context">
          <span>{stock.industry} · {stock.board_shape} {stock.limit_stat}</span>
          <span>首封 {stock.first_seal_time || "待核"}　末封 {stock.last_seal_time || "待核"}</span>
          <span>炸板 {unit(stock.bomb_count, " 次")}</span>
          <span>封单 {unit(stock.seal_yi, " 亿")}</span>
          <span>封单占流值 {unit(stock.float_mv_yi && stock.seal_yi != null ? stock.seal_ratio_pct : null, "%")}</span>
          <span>流值 {unit(stock.float_mv_yi, " 亿")}</span>
        </div>}
        {error || unavailable ? <div className="empty" role="alert">
          {error || "历史库暂不可读"}　<button onClick={() => retry(n => n + 1)}>重试</button>
        </div> : !selected ? <div className="empty" role="status">正在读取本地日线…</div> :
          selected.status === "missing" ? <div className="empty">截至所选日无可核日线，未联网补取。</div> : <>
            {selected.status === "partial" && <p className="chart-warning">所选日缺少有效行情，仅展示截至 {selected.data_date} 的历史。</p>}
            {selected.truncated && <p className="chart-warning">存在缺日或无效价格，仅显示可连续复权的区间。</p>}
            <Suspense fallback={<div className="empty">载入日 K 图…</div>}>
              <StockChart history={selected} line={line} />
            </Suspense>
          </>}
      </div>
    </div>
  </dialog>;
}
