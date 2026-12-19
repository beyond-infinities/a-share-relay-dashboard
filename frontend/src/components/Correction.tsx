import { useEffect, useRef, useState } from "react";
import { failure, workspace } from "../api/workspace";

type Match = { name:string; revision:string; topics:{topic:string; current:string}[] };
type Result = { date:string; code:string; topic:string; correction:string };

export default function Correction({date, saved}:{date:string; saved:(message:string)=>void}) {
  const [code,identify]=useState(""), [topic,select]=useState(""), [value,edit]=useState("");
  const [match,set]=useState<Match>(), [error,fail]=useState(""), [pending,busy]=useState(false);
  const active=useRef(true);
  useEffect(()=>{active.current=true;return ()=>{active.current=false}},[]);
  const current=match?.topics.find(t=>t.topic===topic.trim())?.current||"";
  async function run(write:boolean){
    busy(true);fail("");
    try {
      if(!write||!match){
        const m=await workspace<Match>("correction-read",{date,code});
        set(m);select(m.topics[0]?.topic||"");edit(m.topics[0]?.current||"");
        return;
      }
      const request={date,code,topic:topic.trim(),correction:value.trim()};
      const r=await workspace<Result>("correction-save",{...request,revision:match.revision});
      if(r.date!==date||r.code!==code||r.topic!==request.topic||r.correction!==request.correction)
        throw new Error("回执待核，请刷新后重新核对。");
      if(active.current)saved(date+" · "+code+" · "+r.topic+(r.correction?" 已纠正为 "+r.correction:" 已清除人工纠正"));
    }catch(e){fail(failure(e))}finally{busy(false)}
  }
  return <details className="correction">
    <summary>纠正当日归因</summary>
    <div className="tool-body">
      <small>仅修改 {date} 的指定股票与原题材。保留历史、原始行情和 F10 概念。</small>
      <form className="tool-row" onSubmit={e=>{e.preventDefault();void run(false)}}>
        <input aria-label="纠正股票代码" value={code} disabled={pending} pattern="[0-9]{6}" inputMode="numeric"
          placeholder="六位股票代码" required maxLength={6} onChange={e=>{identify(e.target.value);set(undefined);fail("")}}/>
        <button disabled={pending}>核对原题材</button>
      </form>
      {match&&<form className="tool-body" onSubmit={e=>{e.preventDefault();void run(true)}}>
        <strong>{match.name} · {code}</strong>
        <div className="tool-row">
          {match.topics.map(t=><button key={t.topic} type="button" aria-pressed={t.topic===topic} disabled={pending}
            onClick={()=>{select(t.topic);edit(t.current)}}>{t.topic}</button>)}
        </div>
        <div className="tool-fields">
          <label>原题材<input maxLength={200} required disabled={pending} value={topic} onChange={e=>{
            select(e.target.value);edit(match.topics.find(t=>t.topic===e.target.value)?.current||"");
          }} /></label>
          <label>纠正为<input maxLength={500} disabled={pending} value={value} onChange={e=>edit(e.target.value)}
            placeholder={current?"留空清除本条纠正":"填写纠正内容"}/></label>
          <button className="primary" disabled={pending||!topic.trim()||value.trim()===current}>
            {value.trim()?"保存纠正":"清除本条纠正"}</button>
        </div>
        {current&&<small>当前人工纠正 · {current}</small>}
      </form>}
      {error&&<div className="notice" role="alert">{error}</div>}
    </div>
  </details>;
}
