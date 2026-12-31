import { ChartTitle } from "./ChartTitle";
import {useLayoutEffect, useRef, useState} from "react";
import {failure, workspace} from "../api/workspace";
import {network} from "./Connection";

export type SyncClock = {today:string; earliest:string; upper:string; daily_ready:boolean; refresh_in:number};
type Range = {start:string; end:string; direct:boolean; revision:string};
type Plan = Range & {
  dates:string[]; snapshots:string[]; protected:string[]; rollups:string[]; daily:Record<string,number>;
};

const dateText = (d:string) => d.replace(/^(\d{4})(\d{2})(\d{2})$/, "$1-$2-$3");

export default function HistoryBackfill({clock, through, direct, locked, submit, invalidate}:{
  clock:SyncClock; through:string[]; direct:boolean; locked:boolean; submit:(range:Range)=>void; invalidate:string;
}){
  const [start, setStart] = useState(() => {
    const first = through.filter(d => /^\d{8}$/.test(d) && d <= clock.upper).sort()[0];
    return dateText(first && first > clock.earliest ? first : clock.earliest);
  });
  const [end, setEnd] = useState(dateText(clock.upper));
  const [plan, setPlan] = useState<Plan>();
  const [error, setError] = useState("");
  const [waiting, wait] = useState(false);
  const request = useRef<AbortController>();
  useLayoutEffect(() => {
    clear();
    return () => request.current?.abort();
  }, [invalidate]);
  function clear() {
    request.current?.abort();
    setPlan(undefined); setError(""); wait(false);
  }
  async function preview() {
    if(locked || waiting) return;
    clear();
    const c = new AbortController();
    request.current = c;
    wait(true);
    try {
      const result = await workspace<Plan>("sync-backfill-plan", {
        start:start.replace(/-/g,""), end:end.replace(/-/g,""), direct:network(direct)
      }, c.signal);
      if(!c.signal.aborted) setPlan(result);
    } catch(e) {
      if(!c.signal.aborted) setError(failure(e));
    } finally {
      if(!c.signal.aborted) wait(false);
    }
  }
  function confirm(p:Plan) {
    if(locked || waiting || p !== plan) return;
    clear();
    if(p.direct !== network(direct)) {
      setError("网络选项已变更，请重新预览。");
      return;
    }
    submit({start:p.start, end:p.end, direct:p.direct, revision:p.revision});
  }
  const daily = plan?.dates.filter(d => plan.daily[d] > 0) ?? [];
  const later = plan?.rollups.filter(d => d > plan.end) ?? [];
  const actionable = plan && !!(daily.length || plan.snapshots.length || plan.rollups.length);
  return <section className="panel backfill" aria-labelledby="backfill-title">
    <div className="panel-head"><ChartTitle chart="backfill" id="backfill-title" /><span>只补缺口 · 先日线后盘后行情</span></div>
    <div className="tool-body">
      <form className="tool-fields" onSubmit={e=>{e.preventDefault();void preview()}}>
        <label>开始日期<input type="date" required id="backfill-start" min={dateText(clock.earliest)}
          max={dateText(clock.upper)} value={start} onChange={e=>{clear();setStart(e.target.value)}}/></label>
        <label>结束日期<input type="date" required min={start || dateText(clock.earliest)}
          max={dateText(clock.upper)} value={end} onChange={e=>{clear();setEnd(e.target.value)}}/></label>
        <button disabled={locked || waiting}>{waiting ? "正在核对日历和股票名单…" : "预览缺口"}</button>
      </form>
      <p className="muted">可回看最近 30 天，含首尾。预览会联网核对交易日和期末股票名单，不写库。跳过休市日和已有快照。</p>
      {error && <div role="alert" className="amber">{error}</div>}
      {plan && <div className="backfill-result">
        <strong role="status">{plan.dates.length} 个交易日 · 日线缺 {daily.length} 天 · 盘后缺 {plan.snapshots.length} 天 · 区间内情绪待重建 {plan.rollups.length - later.length} 天</strong>
        <div className="backfill-days">{plan.dates.map(d => <div key={d}>
          <b>{dateText(d)}</b>
          <span>{plan.daily[d] ? "日线缺 "+plan.daily[d].toLocaleString()+" 只" : "日线已覆盖"}</span>
          <span>{plan.protected.includes(d) ? "盘后待核，保留原记录" : plan.snapshots.includes(d) ? "缺盘后快照" : "已有盘后快照"}</span>
          <span>{plan.rollups.includes(d) ? "情绪待重建" : "已有情绪汇总"}</span>
        </div>)}</div>
        {plan.protected.length>0 && <p className="amber">部分日期的盘后明细、汇总或上证收盘价待核，无法自动覆盖。</p>}
        {actionable ? <>
          {!!later.length && <p className="amber">后续 {later.length} 个交易日（{dateText(later[0])} 至 {dateText(later[later.length-1])}）的连板标签和情绪汇总会一同校正，区间外原始行情保持不变。</p>}
          <p>日线按缺失或无效记录补取。保留已有盘后快照，不更新波段、五分钟线、F10、交割单或异动缓存。</p>
          <button type="button" className="primary" disabled={locked} onClick={()=>confirm(plan)}>确认回补缺失数据</button>
        </> : <p>所选区间没有可自动回补的缺口。</p>}
      </div>}
    </div>
  </section>;
}
