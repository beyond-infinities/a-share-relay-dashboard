import { useEffect, useLayoutEffect, useState } from "react";
import { failure, workspace } from "../api/workspace";
import type { OpenStock, Stock } from "../types";
import type { HomeRelayPayload, MarketContext } from "../types";

const iso = (date: string) => date.replace(/^(\d{4})(\d{2})(\d{2})$/, "$1-$2-$3");

export function useUnsavedWarning(dirty: boolean) {
  useEffect(() => {
    if (!dirty) return;
    function warn(event: BeforeUnloadEvent) {
      event.preventDefault();
      event.returnValue = true;
    }
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);
}

export function usePageLeaveGuard(dirty: boolean, pending: boolean, message: string) {
  useUnsavedWarning(dirty || pending);
  useLayoutEffect(() => {
    if (!dirty && !pending) return;
    function guard(event: Event) {
      if (pending || !window.confirm(message)) event.preventDefault();
    }
    window.addEventListener("relay-before-navigate", guard);
    return () => window.removeEventListener("relay-before-navigate", guard);
  }, [dirty, pending, message]);
}

type Matches = { rows: Pick<Stock, "code" | "name">[]; more: boolean; available: boolean };

function StockLookup({ open }: { open: OpenStock }) {
  const [input, setInput] = useState("");
  const [result, setResult] = useState<Matches>();
  const [error, setError] = useState("");
  const query = input.trim();
  useEffect(() => {
    if (!query) return;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      workspace<Matches>("stock-search", { query }, controller.signal)
        .then(data => { if (!controller.signal.aborted) setResult(data); })
        .catch(e => { if (!controller.signal.aborted) setError(failure(e)); });
    }, 180);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [query]);
  return <section className="stock-lookup panel" aria-label="个股快查">
    <label>个股快查 <input autoFocus type="search" maxLength={32} value={input}
      placeholder="输入代码或简称" onChange={e => {
        if (query !== e.target.value.trim()) { setResult(undefined); setError(""); }
        setInput(e.target.value);
      }} /></label>
    <small className="muted">按本机当前股票目录查找，日 K 截至所选日。</small>
    <div role="status">{error || (query && (!result ? "查询中…" : !result.available
      ? "本地股票目录为空，请先在同步页核对。" : !result.rows.length ? "当前目录中未找到匹配项。"
      : result.more ? "仅列出前 20 项，可继续输入。" : ""))}</div>
    {result?.rows.map(stock => <button key={stock.code} onClick={() => open(stock)}>
      {stock.code} {stock.name}
    </button>)}
  </section>;
}

type MarketProps = {
  date: string; snapshot?: HomeRelayPayload | MarketContext;
  select: (date: string) => boolean; lookup: boolean;
};

export function MarketToolbar({ date, snapshot, select, lookup, showLookup }: MarketProps & {
  showLookup: (visible: boolean) => void;
}) {
  const { previous, next } = snapshot?.navigation ?? { previous: "", next: "" };
  const synced = snapshot?.home?.synced_at;
  return <div className="controls market-actions">
    {snapshot?.status === "ready" && <span className="muted">{synced ? "同步于 " + synced : "同步时间待核"}</span>}
    <button aria-expanded={lookup} disabled={!date} onClick={() => showLookup(!lookup)}>个股快查</button>
    <div className="date-step">
      <button aria-label="上一入库日" disabled={!previous} title={iso(previous)} onClick={() => select(previous)}>‹</button>
      <input type="date" aria-label="交易日期" value={iso(date)}
        onChange={e => select(e.target.value.replace(/-/g, ""))} />
      <button aria-label="下一入库日" disabled={!next} title={iso(next)} onClick={() => select(next)}>›</button>
    </div>
    <button onClick={() => select("")}>最新交易日</button>
    <button className="primary" onClick={() => select(date)}>刷新</button>
  </div>;
}

export function MarketNotices({ date, snapshot, select, lookup, pending, open }: MarketProps & {
  pending: string[]; open: OpenStock;
}) {
  return <>
    {date && lookup && <StockLookup key={date} open={open} />}
    {snapshot && snapshot.pool_issues.length > 0 && <div className="notice" role="status">
      样本待核 · {snapshot.pool_issues.join("，")}。 <a className="accent" href="#sync">核对数据覆盖</a>
    </div>}
    {pending.length > 0 && <div className="notice">尚未保存的笔记
      {pending.map(day => <a key={day} className="accent" href="#journal"
        onClick={event => { if (day !== date && !select(day)) event.preventDefault(); }}>　{iso(day)}</a>)}
    </div>}
  </>;
}
