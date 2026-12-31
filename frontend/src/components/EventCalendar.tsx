import { ChartTitle } from "./ChartTitle";
import { useEffect, useRef, useState } from "react";
import { workspace, failure } from "../api/workspace";
import "./EventCalendar.css";

type Watch={term:string;focus:string};
type Entry={key:string; day:string; title:string; note:string};
type Book={revision:string;today:string;days:number;events:Entry[];watches:Watch[]};
type Feed<T>={state:"ready"|"pending";items:T[]};
type Official={checked:string; easternDay:string;
  meetings:Feed<{title:string;start:string;end:string;link:string}>;
  news:Feed<{title:string;at:string;link:string}>};

function localTime(time:string){
  return new Date(time).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",hour12:false});
}
function distance(start:string,end:string){
  return Math.round((Date.parse(end)-Date.parse(start))/86400000);
}
function Matches({text,book}:{text:string;book?:Book}){
  const hits=book?.watches.filter(w=>text.toLowerCase().includes(w.term.toLowerCase()));
  return <>{hits?.map(w=><span className="cal-hit" key={w.term}>{w.term} → {w.focus}</span>)}</>;
}

function OfficialEvents({book}:{book?:Book}){
  const [feed,set]=useState<Official>(),[busy,work]=useState(false),[error,fail]=useState(false);
  const request=useRef<AbortController|null>(null);
  useEffect(()=>()=>request.current?.abort(),[]);
  async function refresh(){
    if(request.current)return;
    const ctrl=new AbortController();
    request.current=ctrl;
    set(undefined);work(true);fail(false);
    try {
      const data=await workspace<Official>("calendar-fed",{fetch:true},ctrl.signal);
      if(!data.checked || !data.news || !data.meetings || !data.easternDay)throw new TypeError();
      if(!ctrl.signal.aborted)set(data);
    }catch{if(!ctrl.signal.aborted)fail(true);}
    finally{request.current=null;if(!ctrl.signal.aborted)work(false);}
  }
  return <section className="panel cal-pane">
    <div className="panel-head"><ChartTitle chart="fed" />
      <button type="button" className="primary" disabled={busy} onClick={refresh}>{busy?"读取中…":"读取官方日程与公告"}</button></div>
    <p>只在点击时联网。读取 FOMC 会议日历及货币政策新闻稿，关注词和持仓留在本机。离开本页后需重新读取。</p>
    {error && <p role="alert">官方信息待核，请稍后手动读取。</p>}
    {feed && <>
      <small>本次查询 · {localTime(feed.checked)} 北京时间</small>
      <h3>议息日程 · 美国东部日期</h3>
      <small>只列会议日期，不能据此推断公告发布时间。远期日程可能调整。</small>
      {feed.meetings.state!=="ready" ? <p role="alert">会议日程待核</p>:feed.meetings.items.map(m=>{
        const remaining=distance(feed.easternDay,m.start);
        return <article key={m.start}>
          <b>{m.start}{m.end!==m.start && " — "+m.end}</b>
          {book && remaining<=book.days && <span className="cal-due">{remaining<=0?"会议期内":"临近 · "+remaining+" 天"}</span>}
          <a href={m.link} target="_blank" rel="noreferrer">{m.title} ↗</a><Matches text={m.title} book={book}/>
        </article>;
      })}
      <h3>货币政策公告 · 北京时间</h3>
      {feed.news.state!=="ready"? <p role="alert">官方公告待核</p>:feed.news.items.map(n=>
        <article key={n.link}><small>{localTime(n.at)}</small>
          <a href={n.link} target="_blank" rel="noreferrer">{n.title} ↗</a>
          <Matches text={"美联储 "+n.title} book={book}/>
        </article>)}
    </>}
  </section>;
}

function Preferences({book,save,busy}:{book:Book;save:(payload:object)=>Promise<boolean>;busy:boolean}){
  const [text,edit]=useState(book.watches.map(w=>w.term+"="+w.focus).join("\n"));
  const [days,choose]=useState(String(book.days));
  const [invalid,mark]=useState(false);
  return <details open className="cal-prefs">
    <summary>关键词与提醒范围</summary>
    <form onSubmit={e=>{
      e.preventDefault();
      const watches=text.split("\n").filter(line=>line.trim()).map(line=>{
        const [term,...rest]=line.split("=");
        return {term:term.trim(),focus:rest.join("=").trim()};
      });
      if(watches.some(w=>!w.term||!w.focus)){mark(true);return;}
      mark(false);
      void save({op:"watch",watches,days:Number(days)});
    }}>
      <label>提前天数（0–60）<input type="number" required min={0} max={60} value={days} disabled={busy} onChange={e=>choose(e.target.value)}/></label>
      <label>每行一个关键词和方向，最多 60 行
        <textarea aria-label="关键词与方向" rows={3} value={text} disabled={busy} onChange={e=>edit(e.target.value)}
          placeholder={"FOMC=利率敏感方向\n议息=重点观察名单"}/></label>
      {invalid && <span role="alert">请按 关键词=关联方向 填写。</span>}
      <button disabled={busy}>保存关注设置</button>
    </form>
  </details>;
}

export default function EventCalendar(){
  const [book,set]=useState<Book>(),[busy,work]=useState(false),[message,notice]=useState("");
  const [error,fail]=useState(""),[retry,read]=useState(0);
  const writing=useRef(false);
  useEffect(()=>{
    const c=new AbortController();
    workspace<Book>("calendar",undefined,c.signal).then(b=>{if(!c.signal.aborted){set(b);fail("");}})
      .catch(e=>{if(!c.signal.aborted)fail(failure(e));});
    return ()=>c.abort();
  },[retry]);
  async function save(payload:object){
    if(!book||writing.current)return false;
    writing.current=true;work(true);fail("");notice("");
    try{
      const updated=await workspace<Book>("calendar-save",{...payload,revision:book.revision});
      if(!updated.revision || !Array.isArray(updated.events) || !Array.isArray(updated.watches))throw new TypeError();
      set(updated);notice("已核对本机保存结果");return true;
    } catch(e){fail(failure(e));return false;}
    finally{writing.current=false;work(false);}
  }
  const due=book?.events.filter(v=>v.day>=book.today && distance(book.today,v.day)<=book.days) || [];
  return <div className="calendar-grid">
    <section className="panel cal-pane">
      <div className="panel-head"><ChartTitle chart="calendar" /><small>{book?.today} · 北京日期</small></div>
      {error && <p role="alert">{error} <button disabled={busy} onClick={()=>{set(undefined);read(n=>n+1);}}>重读本机记录</button></p>}
      {message && <p role="status">{message}</p>}
      {!book && !error && <p>读取本机日历中…</p>}
      {book && <>
        <div className="cal-summary">今天起 {book.days} 天内 · {due.length} 项本机事件</div>
        <small>仅在本页提示，刷新页面可更新日期。按已保存的关键词匹配标题及备注，不推断涨跌或自动调整仓位。</small>
        <form className="cal-add" onSubmit={async e=>{
          e.preventDefault();
          const f=e.currentTarget, data=new FormData(f);
          if(await save({op:"add",day:data.get("day"),title:String(data.get("title")).trim(),note:String(data.get("note")).trim()}))f.reset();
        }}>
          <label>事件日期<input required name="day" type="date" defaultValue={book.today} disabled={busy}/></label>
          <label>事件名称<input required name="title" placeholder="添加本地提醒" maxLength={120} disabled={busy}/></label>
          <label>来源与备注<input name="note" placeholder="选填，记录核对依据" maxLength={300} disabled={busy}/></label>
          <button className="primary" disabled={busy}>添加事件</button>
        </form>
        <Preferences book={book} save={save} busy={busy}/>
        {["近期与后续","已过日期"].map((label,i)=>{
          const rows=book.events.filter(v=>i?v.day<book.today:v.day>=book.today);
          return rows.length>0 && <div key={label}><h3>{label}</h3>{rows.map(v=>
            <article key={v.key}><b>{v.day}</b>{due.includes(v) && <span className="cal-due">{v.day===book.today?"今天":"临近"}</span>}
              <strong>{v.title}</strong><span>{v.note}</span>
              <Matches text={v.title+" "+v.note} book={book}/>
              <button disabled={busy} onClick={()=>{if(window.confirm("移除本地事件「"+v.title+"」？"))void save({op:"remove",key:v.key});}}>移除</button>
            </article>)}</div>;
        })}
      </>}
    </section>
    <OfficialEvents book={book}/>
  </div>;
}
