import { ChartTitle } from "./ChartTitle";
import { PositionEvidence } from "./PositionEvidence";
import { useEffect, useRef, useState } from "react";
import { workspace } from "../api/workspace";
import "./positionReview.css";

type Execution = {
  code: string; side: "BUY" | "SELL"; time: string | null; same_stamp: boolean;
  price: number; quantity: number; topics: string[];
};
type Report = {
  read_only: true; date: string; summary: boolean; status: "unavailable" | "no_records" | "partial" | "ready";
  count: number | null; skipped: number | null; sequence: string; events: Execution[];
};

function Timeline({ data }: { data: Report }) {
  return <>
    <p>流水缺少账户标识。账户归属、委托与决策时点待核。</p>
    {data.events.length > 0 && <ol>{data.events.map((e, i) =>
      <li key={i}>
        <time>{e.time ?? "时间待核"}{e.same_stamp && " · 同刻记录"}</time>
        <span><b className={e.side === "BUY" ? "up" : "down"}>{e.side === "BUY" ? "买入" : "卖出"}</b> {e.code}</span>
        <span>{e.quantity} 股 × {e.price} 元</span>
        <small>当日涨停归因 · {e.topics.join("、") || "待核"}</small>
      </li>)}</ol>}
    <div className="position-grid">
      <article><strong>原仓处理</strong><p>是否已决定退出、当时能否卖出，需核对原计划。卖出成交仅证明对应数量已卖。</p></article>
      <article><strong>新交易依据</strong><p>新开、补仓和换股需分别核对。盘后归因不代表买入前已知，交易理由待核。</p></article>
      <article><strong>共同风险</strong><p>哪些持仓依赖同一个判断，是否有意集中，需有当时的理由。F10 概念不作为分组依据。</p></article>
    </div>
    <small>成交、仓位执行和回合结果分开核对。盈利不会抵消执行偏差。</small>
  </>;
}

function DayReview({ date, summary }: { date: string; summary: boolean }) {
  const [data, show] = useState<Report>();
  const [error, fail] = useState(false);
  const [busy, pending] = useState(false);
  const current = useRef<AbortController>();
  useEffect(() => () => current.current?.abort(), []);
  async function load() {
    current.current?.abort();
    const control = new AbortController();
    current.current = control;
    show(undefined);
    fail(false);
    pending(true);
    const timer = window.setTimeout(() => control.abort(), 15000);
    try {
      const result = await workspace<Report>("trade-position", { date, summary }, control.signal);
      if (result.read_only !== true || result.date !== date || result.summary !== summary ||
          !["unavailable", "no_records", "partial", "ready"].includes(result.status) ||
          !Array.isArray(result.events) || (summary && result.events.length) ||
          !result.events.every(e => /^\d{6}$/.test(e.code) && ["BUY", "SELL"].includes(e.side)
            && Number.isFinite(e.price) && Number.isInteger(e.quantity) && Array.isArray(e.topics))) throw Error();
      if (control.signal.aborted) throw Error();
      show(result);
    } catch {
      if (current.current === control) fail(true);
    } finally {
      window.clearTimeout(timer);
      if (current.current === control) pending(false);
    }
  }
  return <>
    <div className="position-actions"><small>{date} · 本机私有 · 只读</small>
      <button disabled={busy} onClick={load}>{busy ? "核对中…" : data ? "重新核对" : summary ? "查看当日摘要" : "查看当日成交"}</button>
      {data && <button onClick={() => show(undefined)}>清除成交</button>}</div>
    {!summary && <PositionEvidence date={date} />}
    {error && <p role="alert">无法核对这一天的流水，请重试。</p>}
    {data && <>
      <p>{data.status === "unavailable" ? "当日账本不可读" : data.status === "no_records" ?
        "未见当日记录，不能确认无成交" : <>已核 {data.count} 笔 · {data.sequence}{!!data.skipped && " · 另有 " + data.skipped + " 笔待核"}</>}</p>
      <p>仅按流水记录时间排序，可能是委托时间或补零的分钟记录，实际成交先后待核。</p>
      <p>账户与持仓待核。仅凭交割单无法还原同一账户的净资产和完整持仓。</p>
      {!summary && <Timeline data={data} />}
    </>}
  </>;
}

export function PositionReview({ date, exit, summary = false }: { date: string; exit?: string; summary?: boolean }) {
  const [end, selectEnd] = useState(false);
  const chosen = end && exit ? exit : date;
  return <section className="panel position-review" aria-label="仓位与风险复盘">
    <div className="panel-head"><ChartTitle chart="position" />
      {exit && exit !== date && <select aria-label="复盘时点" value={end ? "exit" : "entry"} onChange={e => selectEnd(e.target.value === "exit")}>
        <option value="entry">入场日</option><option value="exit">退出日</option>
      </select>}
    </div>
    <DayReview key={chosen} date={chosen} summary={summary} />
  </section>;
}
