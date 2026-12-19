import { useEffect } from "react";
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

export function MarketToolbar({ title, date, snapshot, select, pending }: {
  title: string; date: string; snapshot?: HomeRelayPayload | MarketContext;
  select: (date: string) => void; pending: string[];
}) {
  const { previous, next } = snapshot?.navigation ?? { previous: "", next: "" };
  const synced = snapshot?.home?.synced_at;
  return <>
    <section className="toolbar market-toolbar">
      <div><h1>{title}</h1>
        {snapshot?.status === "ready" && <div className="snapshot muted">
          <span>交易日 {iso(date)}</span>
          <span>{synced ? "同步于 " + synced : "同步时间待核"}</span>
        </div>}
      </div>
      <div className="controls">
        <button disabled={!previous} title={iso(previous)} onClick={() => select(previous)}>上一入库日</button>
        <input type="date" aria-label="交易日期" value={iso(date)}
          onChange={e => select(e.target.value.replace(/-/g, ""))} />
        <button disabled={!next} title={iso(next)} onClick={() => select(next)}>下一入库日</button>
        <button onClick={() => select("")}>最新交易日</button>
        <button className="primary" onClick={() => select(date)}>刷新</button>
      </div>
    </section>
    {snapshot && snapshot.pool_issues.length > 0 && <div className="notice" role="status">
      样本待核 · {snapshot.pool_issues.join("，")}。 <a className="accent" href="#sync">核对数据覆盖</a>
    </div>}
    {pending.length > 0 && <div className="notice">尚未保存的笔记
      {pending.map(day => <a key={day} className="accent" href="#journal"
        onClick={() => { if (day !== date) select(day); }}>　{iso(day)}</a>)}
    </div>}
  </>;
}
