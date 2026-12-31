import { ChartTitle } from "./ChartTitle";
import {useEffect, useState} from "react";
import {failure, workspace} from "../api/workspace";
import Chart from "./Chart";
import { Connection } from "./Connection";

type Page = {page:string; views:number; actions:number; days:number; recent:string};
type Usage = {pages:Page[]; actions:{page:string; action:string; n:number; recent:string}[];
  active:number; total:number; configured:boolean; target:string; webhook:boolean; direct:boolean};

export default function SettingsPage(){
  const [data,set]=useState<Usage>(), [days,setDays]=useState(30), [reload,refresh]=useState(0);
  const [error,fail]=useState(""),[pending,busy]=useState(false),[message,say]=useState("");
  useEffect(()=>{
    const c=new AbortController();
    fail(""); set(undefined);
    workspace<Usage>("usage",{days},c.signal).then(v=>{if(!c.signal.aborted)set(v)})
      .catch(e=>{if(!c.signal.aborted)fail(failure(e))});
    return ()=>c.abort();
  },[days,reload]);
  async function clear(){
    if(!confirm("清空所有日期的使用频次？行情、交易和笔记将保留。"))return;
    busy(true); fail(""); say("");
    try {
      const {count}=await workspace<{count:number}>("usage-clear",{confirm:true});
      say("已清空 "+count+" 条本地使用记录。");refresh(n=>n+1);
    }catch(e){fail(failure(e))}finally{busy(false)}
  }
  const pages=(data?.pages??[]).slice().reverse();
  return <div className="tools">
    <section className="panel">
      <div className="panel-head"><ChartTitle chart="usage" /><div className="tool-row">
        <select aria-label="统计窗口" value={days} disabled={pending} onChange={e=>setDays(+e.target.value)}>
          {[7,14,30,90].map(n=><option key={n} value={n}>最近 {n} 天</option>)}</select>
        <button onClick={()=>refresh(n=>n+1)} disabled={pending}>刷新</button></div></div>
      {message&&<div className="notice" role="status">{message}</div>}
      {error&&<div className="notice" role="alert">{error}</div>}
      {!data&&!error&&<div className="tool-body">正在统计…</div>}
      {data&&<div className="tool-body">
        <div className="tool-chips"><span>交互 {data.total} 次</span><span>活跃 {data.active} 天</span>
          <span>最高频 · {data.pages[0]?.page||"暂无记录"}</span></div>
        {pages.length>0&&<div className="tool-pair">
          <div style={{height:Math.max(310, pages.length*26+45)}} className="usage-bars">
            <Chart label="各页浏览与功能操作次数" option={{
              grid:{top:15,left:105,bottom:32,right:20},xAxis:{type:"value",minInterval:1},
              yAxis:{type:"category",data:pages.map(p=>p.page)},
              series:[{type:"bar",stack:"count",name:"切页",color:"#287ad9",data:pages.map(p=>p.views)},
                {type:"bar",stack:"count",name:"操作",color:"#f59942",data:pages.map(p=>p.actions)}]
            }}/></div>
          <div className="table-wrap"><table className="tool-table">
            <thead><tr>{["页面","切页","操作","天数","最近使用"].map(h=><th key={h}>{h}</th>)}</tr></thead>
            <tbody>{data.pages.map(p=><tr key={p.page}><td>{p.page}</td><td>{p.views}</td><td>{p.actions}</td>
              <td>{p.days}</td><td>{p.recent}</td></tr>)}</tbody>
          </table></div></div>}
        {data.actions.length>0&&<details><summary>高频操作 · 前 {data.actions.length} 项</summary>
          <div className="table-wrap"><table><thead><tr><th>页面</th><th>操作</th><th>次数</th><th>最近触发</th></tr></thead>
          <tbody>{data.actions.map((a,i)=><tr key={i}><td>{a.page}</td><td>{a.action}</td>
            <td>{a.n}</td><td>{a.recent}</td></tr>)}</tbody></table></div></details>}
        <div className="tool-row"><strong className="muted">仅在本机记录切页和关键操作，自动轮询不计入。</strong>
          <button disabled={pending} onClick={clear}>清空全部使用频次</button></div>
      </div>}
    </section>
    {data&&<section className="panel"><div className="panel-head"><ChartTitle chart="configs" /></div>
      <div className="tool-body tool-fields">
        <Connection initial={data.direct}/>
        <div>默认网络 · {data.direct?"直连":"系统代理"}</div>
        <div>{data.configured?"已加载本机配置":"默认配置"}</div>
        <div>策略推送 · {data.webhook?"已配置":"未配置"}</div>
        <div>Git · {data.target}</div>
      </div></section>}
  </div>;
}
