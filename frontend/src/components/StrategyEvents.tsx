import { useEffect, useState } from "react";
import { failure, workspace } from "../api/workspace";

type Event = { date:string; phase:string; code:string; signal_date:string; action:string; detail:string };
type Page = {recorded:false} | {recorded:true; rows:Event[]; size:number; offset:number; total:number};
type Props = {count?:number|null; token?:string; runId?:string};
const dateText = (day:string) => day.replace(/^(\d{4})(\d{2})(\d{2})$/, "$1-$2-$3");

function EventList({token, runId}:Props) {
  const [query,setQuery]=useState({code:"",day:"",offset:0});
  const [result,setResult]=useState<Page>();
  const [error,setError]=useState("");
  useEffect(()=>{
    const controller=new AbortController();
    const source=token ? {token} : {run_id:runId};
    workspace<Page>("strategy-events",{...source,...query},controller.signal)
      .then(data=>{if(!controller.signal.aborted)setResult(data);})
      .catch(e=>{if(!controller.signal.aborted)setError(failure(e));});
    return ()=>controller.abort();
  },[token,runId,query]);

  function show(next:typeof query) {
    setResult(undefined);
    setError("");
    setQuery(next);
  }
  return <>
    <p>按模拟顺序列出进入执行范围的候选和持仓。只有「计入跳过」增加跳过总数。信号日收盘价仅供事后对照。</p>
    <form className="tool-row" onSubmit={e=>{
      e.preventDefault();
      const values=new FormData(e.currentTarget);
      show({code:String(values.get("code")),day:String(values.get("day")).replace(/-/g,""),offset:0});
    }} onReset={()=>show({code:"",day:"",offset:0})}>
      <label>股票代码<input name="code" inputMode="numeric" maxLength={6} pattern="[0-9]{6}" placeholder="全部股票"/></label>
      <label>事件日期<input name="day" type="date"/></label>
      <button>筛选过程</button><button type="reset">清空筛选</button>
    </form>
    {error ? <div role="alert">{error}</div> : !result ? <p role="status">读取过程记录…</p>
      : !result.recorded ? <p>这份回测未留存过程。</p> : !result.rows.length ? <p>当前筛选没有匹配的事件。</p> : <>
        <div className="tool-row">
          <span role="status">{result.offset+1}–{result.offset+result.rows.length} / {result.total} 条</span>
          {result.total>result.size && <>
            <button disabled={!result.offset} onClick={()=>show({...query,offset:result.offset-result.size})}>上一页</button>
            <button disabled={result.offset+result.size>=result.total} onClick={()=>show({...query,offset:result.offset+result.size})}>下一页</button>
          </>}
        </div>
        <ol start={result.offset+1}>
          {result.rows.map((r,i)=><li key={i}>
            <span>{dateText(r.date)}<small>{r.phase}</small></span>
            <span>{r.code}<small>信号日 {dateText(r.signal_date)}</small></span>
            <strong>{r.action}</strong><span>{r.detail}</span>
          </li>)}
        </ol>
      </>}
  </>;
}

export default function StrategyEvents(props:Props) {
  const [open,setOpen]=useState(false);
  if(props.count==null)return <small>这份回测未留存过程，无法还原历史判断。</small>;
  if(!props.count)return <small>本次已记录过程，执行范围内没有候选或持仓事件。</small>;
  return <details className="tool-body strategy-events" onToggle={e=>setOpen(e.currentTarget.open)}>
    <summary>{props.token?"本次模拟过程":"已保存的模拟过程"} · {props.count} 条</summary>
    {open && <EventList {...props}/>}
  </details>;
}
