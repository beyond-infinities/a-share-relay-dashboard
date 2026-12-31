import { ChartTitle } from "./ChartTitle";
import {useEffect, useState} from "react";
import {backfillMessages,failure,workspace} from "../api/workspace";
import HistoryBackfill, {type SyncClock} from "./HistoryBackfill";
import {Connection, network} from "./Connection";

type Options = {
  sync_eod:boolean; eod_days:number; eod_force:boolean; history_mode:string; history_years:number;
  history_lookback_days:number; history_repair_gaps:boolean; sync_concepts:boolean; concept_lookback_days:number;
  concept_force:boolean; rebuild_waves:boolean; wave_mode:string; wave_incremental_days:number; sync_5m:boolean;
  days_5m:number; refresh_trades:boolean;
};
type Info = {
  clock:SyncClock;
  direct:boolean; metrics:Record<string,number|string>; labels:Record<string,string>; kinds:Record<string,string>;
  cold:boolean; recommended:string; presets:Record<string,Options>;
  gap:{missing_dates:string[];needs_manual_backfill:boolean;suggested_backfill_days:number};
  estimates?:Record<string,string>;
  packs:{key:string;title:string;eta:string;includes:string[];estimate?:string}[];
};
type Job = {
  id:string; title:string; started:string; status:"running"|"failed"|"completed"; seconds:number;
  warnings:number; errors:number; partial?:boolean; partial_write?:boolean; delta:[string,string|number,string|number][];
  steps:{stage:string; ok:boolean; skipped:boolean; dates:string[]; warnings:number; seconds:number;
    daily_write?:{rows:number;through:string};
    issue?:string; missing?:string[];transfer?:string;qfq_incomplete?:boolean;index_incomplete?:boolean;mismatched_dates?:string[]}[];
  unavailable?:string[]; download?:string; audit_failed?:boolean; awaiting_terminal?:boolean;
};
type Snapshot = Job & {progress:number;stage:string};
const statusText={running:"执行中",failed:"失败",completed:"已完成"};
const issues:Record<string,string>={
  ...backfillMessages,
  history_busy:"历史库被其他进程占用，待占用结束后再续跑。",
  preflight_failed:"无法核对本地行情日期，回溯未启动。",
  later_data:"本地行情晚于已核实的收盘日，回溯已暂停。",
  index_incomplete:"基准指数覆盖待核，请检查指数日期和行情。",
  history_blocked:"日线未完成，本步骤未执行。",
  f10_incomplete:"F10 同步未完成，请核对概念数据并重试失败项。",
  concepts_blocked:"概念数据未就绪，本次未执行波段评分。",
  history_gap:"日线覆盖不足，请核对缺口后续跑。",
  history_incomplete:"部分日线未取得，请核对数据源后续跑。",
  source_unavailable:"行情连接持续中断，已停抓，恢复后可续跑。",
  eod_incomplete:"部分盘后日期未保存。",
  qfq_incomplete:"候选前复权行情有缺项，请核对历史和截止日收盘价。",
  date_mismatch:"盘后来源返回了其他日期，已跳过对应日期。"
};
const resultText=(j:Job)=>j.awaiting_terminal?"尚无结束回执，结果待核":j.partial_write?"未完成，部分数据已写入":
  j.status==="completed"&&j.steps.some(s=>s.issue)?"已完成 · 有待核项":statusText[j.status];
const modes:Record<string,string>={smart_gap:"智能增量",today_tx:"仅当日全市场",recent_n_days:"近 N 天全市场",
  active_core:"核心活跃股",trades_only:"仅交割单个股",full_market:"全市场完整回溯",none:"跳过日线"};
const fmt=(v:string|number)=>typeof v==="number"?v.toLocaleString():v||"—";
const iso=(v:string)=>v.replace(/^(\d{4})(\d{2})(\d{2})$/, "$1-$2-$3");

function Details({job:j}:{job:Job}) {
  const steps=j.steps.map(s=>[
    s.stage, !s.ok&&!s.skipped?"失败":s.issue==="date_mismatch"?"有跳过":
      s.index_incomplete||s.qfq_incomplete?"待核":s.skipped?"跳过":"完成",
    s.seconds+" 秒", s.warnings+" 条告警", s.dates.length?"已更新 "+s.dates.map(iso).join("、"):"",
    s.daily_write && (s.daily_write.rows ? `写入 ${s.daily_write.rows} 行（含覆盖与标签更正），返回末日 ${iso(s.daily_write.through)}` : "未返回日线，原行情保留"),
    s.transfer, issues[s.issue||""], s.qfq_incomplete&&s.issue!=="qfq_incomplete"&&issues.qfq_incomplete,
    s.index_incomplete&&s.issue!=="index_incomplete"&&issues.index_incomplete,
    s.mismatched_dates?.length?"来源错日 "+s.mismatched_dates.map(iso).join("、"):"",
    s.missing?.length?"待核 "+s.missing.map(iso).join("、"):""
  ].filter(Boolean).join(" · "));
  if(j.unavailable?.length)steps.push("未计算增减，库状态待核 · "+j.unavailable.join("、"));
  if(j.download)steps.unshift(j.download);
  if(j.partial)steps.unshift("日志不完整，缺失信息待核。");
  if(j.awaiting_terminal)steps.unshift("仅有启动记录，请结合任务状态和库内数据核实进度。");
  if(j.audit_failed)steps.unshift("任务日志未完整确认，请核对本地记录。");
  const changes=j.delta.map(([label,before,after])=>label+" · "+fmt(before)+" → "+fmt(after));
  function download(md:boolean){
    const content=md?["# "+j.title,j.id+" · "+j.started+" · "+resultText(j)+" · "+j.seconds+" 秒",
      j.warnings+" 条告警 · "+j.errors+" 项错误",...steps,...changes].join("\n\n"):JSON.stringify(j,null,2);
    const a=document.createElement("a");
    a.href=URL.createObjectURL(new Blob([content],{type:"text/plain;charset=utf-8"}));
    a.download="sync-"+j.id+(md?".md":".json"); a.click(); setTimeout(()=>URL.revokeObjectURL(a.href),2000);
  }
  return <div className="tool-body">
    <div className="tool-row"><strong>{j.id} · {j.seconds} 秒 · {j.warnings} 条告警 · {j.errors} 项错误</strong>
      {j.status!=="running"&&<><button onClick={()=>download(true)}>导出 Markdown</button>
        <button onClick={()=>download(false)}>导出 JSON</button></>}</div>
    {steps.map((v,i)=><div key={i}>{v}</div>)}
    <div className="tool-chips">{changes.map(v=><span key={v}>{v}</span>)}</div>
    {(j.errors>0||j.warnings>0)&&<div className="muted">原始消息仅保留在本地任务日志中，可按任务号核对。</div>}
  </div>;
}

function History({info,revision}:{info?:Info;revision:number}){
  const [filters,set]=useState({kind:"",status:"",limit:20});
  const [items,show]=useState<Job[]>(),[error,fail]=useState("");
  useEffect(()=>{
    const c=new AbortController();fail("");show(undefined);
    workspace<Job[]>("sync-history", filters,c.signal).then(v=>{if(!c.signal.aborted)show(v)})
      .catch(e=>{if(!c.signal.aborted)fail(failure(e))});
    return ()=>c.abort();
  },[revision,filters]);
  return <section className="panel"><div className="panel-head"><ChartTitle chart="tasks" /><div className="tool-row">
    <select aria-label="任务类型" value={filters.kind} onChange={e=>set({...filters,kind:e.target.value})}>
      <option value="">全部类型</option>{Object.entries(info?.kinds||{}).map(([k,v])=><option key={k} value={k}>{v}</option>)}</select>
    <select aria-label="执行状态" value={filters.status} onChange={e=>set({...filters,status:e.target.value})}>
      <option value="">全部状态</option><option value="completed">已完成</option><option value="failed">失败</option></select>
    <select aria-label="记录条数" value={filters.limit} onChange={e=>set({...filters,limit:+e.target.value})}>
      {[20,50,100].map(n=><option key={n} value={n}>{n} 条</option>)}</select>
  </div></div>
    {items?.length?items.map((j,i)=><details key={j.id||i}><summary>{j.started}　{j.title} · {resultText(j)}{j.audit_failed&&" · 日志待核"} · {j.partial?"日志不完整":j.warnings+" 条告警"}</summary>
      <Details job={j}/></details>):<div className="tool-body muted">{error||(items?"暂无匹配记录。":"正在读取…")}</div>}
  </section>;
}

function Custom({o,set}:{o:Options; set:(v:Options)=>void}){
  function toggle(k:keyof Options,title:string){
    return <label><span><input type="checkbox" checked={!!o[k]} onChange={e=>{
      set({...o,[k]:e.target.checked});
    }}/> {title}</span></label>;
  }
  function number(k:keyof Options,title:string,min:number,max:number,step=1){
    return <label>{title}<input type="number" required value={String(o[k]||"")} min={min} max={max} step={step}
      onChange={e=>set({...o,[k]:+e.target.value})}/></label>;
  }
  return <>
    <div className="tool-fields">{toggle("sync_eod","盘后行情")}
      {o.sync_eod&&<>{number("eod_days","交易日数",1,20)}{toggle("eod_force","强制刷新")}</>}
    </div>
    <div className="tool-fields">
      <label>日线模式<select value={o.history_mode} onChange={e=>set({...o,history_mode:e.target.value})}>
        {Object.entries(modes).map(([id,name])=><option key={id} value={id}>{name}</option>)}</select></label>
      {["recent_n_days","active_core"].includes(o.history_mode)&&<label>回溯天数<select value={o.history_lookback_days}
        onChange={e=>set({...o,history_lookback_days:+e.target.value})}>{[5,7,15,30,60,90].map(n=><option key={n}>{n}</option>)}</select></label>}
      {["full_market","trades_only"].includes(o.history_mode)&&number("history_years","回溯年数",1,5)}
      {["recent_n_days","full_market","trades_only","active_core"].includes(o.history_mode)&&toggle("history_repair_gaps","强制重拉整个窗口（增加流量）")}
    </div>
    <div className="tool-fields">{toggle("sync_concepts","F10 概念")}
      {o.sync_concepts&&<>{number("concept_lookback_days","活跃回溯天数",5,180,5)}{toggle("concept_force","强制打标")}</>}</div>
    <div className="tool-fields">{toggle("rebuild_waves","重算波段")}
      {o.rebuild_waves&&<>
        <label>方式<select value={o.wave_mode} onChange={e=>set({...o,wave_mode:e.target.value})}>
          <option value="incremental">增量</option><option value="full">全量</option></select></label>
        {o.wave_mode==="incremental"&&number("wave_incremental_days","波段天数",10,120,10)}
      </>}</div>
    {toggle("refresh_trades","刷新交割单归因")}
  </>;
}

export default function SyncPage({selected=""}:{selected?:string}){
  const [info,set]=useState<Info>(),[latest,show]=useState<Snapshot|null>(),[error,fail]=useState("");
  const [infoError,reportInfo]=useState("");
  const [pollError,warn]=useState(""),[message,say]=useState(""),[sending,busy]=useState(false);
  const [revision,refresh]=useState(0),[tick,poll]=useState(0),[task,choose]=useState("daily");
  const [o,edit]=useState<Options>(),[n,days]=useState(30),[day,date]=useState(iso(selected));
  const done=latest&&latest.status!=="running"?latest.id:"";
  useEffect(()=>{
    if(!info?.clock?.refresh_in)return;
    const timer=window.setTimeout(()=>refresh(x=>x+1),info.clock.refresh_in*1000);
    return ()=>clearTimeout(timer);
  },[info]);
  useEffect(()=>{
    const c=new AbortController();
    workspace<Info>("sync-info",undefined,c.signal).then(v=>{
      if(c.signal.aborted)return;
      set(v);reportInfo("");edit(prev=>prev||v.presets.daily);
      if(!selected) date(d=>d||iso(String(v.metrics.eod_max_date||"")));
    }).catch(e=>{if(!c.signal.aborted)reportInfo("同步配置和覆盖情况待核。"+failure(e))});
    return ()=>c.abort();
  },[revision,done,selected]);
  useEffect(()=>{
    const c=new AbortController();let timer=0;
    async function check(){
      try{
        const r=await workspace<{latest:Snapshot|null}>("sync-current",undefined,c.signal);
        if(c.signal.aborted)return;
        show(r.latest);warn("");
      }catch(e){if(!c.signal.aborted)warn("进度待核。"+failure(e))}
      if(!c.signal.aborted)timer=window.setTimeout(check,3000);
    }
    void check();return ()=>{c.abort();clearTimeout(timer)};
  },[tick,revision]);
  const locked=sending||latest===undefined||latest?.status==="running"||!!pollError;
  async function submit(key:string,range?:object) {
    if(locked||!info)return;
    const extra=key==="custom"?{options:{...o,sync_5m:false}}:key==="minutes"?{days:n}:key==="day"?{date:day.replace(/-/g,"")}:{};
    busy(true);fail("");say("");
    try{
      const r=await workspace<{job:string}>("sync-launch",{task:key,direct:network(info.direct),...extra,...range});
      say("已入队 · "+r.job+"，执行结果请看任务状态。");show(undefined);
    }catch(e){fail(failure(e))}finally{busy(false);poll(x=>x+1)}
  }
  const m=info?.metrics;
  const dailyBlocked=task==="daily"&&info?.clock?.daily_ready===false;
  return <div className="tools">
    <section className="panel">
      <div className="panel-head"><ChartTitle chart="status" />
        <button onClick={()=>{fail("");refresh(x=>x+1)}}>刷新状态</button></div>
      {[error,pollError,infoError].map((text,i)=>text&&<div key={i} className="notice" role="alert">{text}</div>)}
      {message&&<div className="notice" role="status">{message}</div>}
      <div className="tool-body">
        {latest?<><div className="tool-row"><strong>{latest.title} · {resultText(latest)}</strong>
          {latest.started} · {latest.id}</div>
          {latest.status==="running"?<div className="tool-row"><progress value={latest.progress} max="100"/>
            {latest.stage} · {latest.progress}%</div>:<details key={latest.id} open={latest.status==="failed"}><summary>本次结果 · {latest.errors} 项错误 · {latest.warnings} 条告警</summary>
            <Details job={latest}/></details>}
          {latest.audit_failed&&<div role="alert">任务日志未完整确认，请核对本地记录。</div>}</>:
          latest===null?"本服务暂无运行记录。":"正在检查任务…"}
      </div>
    </section>
    {info&&!infoError&&m&&o&&<>
      <section className="panel"><div className="panel-head"><ChartTitle chart="coverage" /><span>本机双库</span></div>
        <div className="tool-body"><div className="tool-chips">
          {Object.entries({eod_days:"盘后天数",eod_max_date:"最新盘后",daily_bars_bulk_days:"批量日线天数",
            daily_bars_max_date:"最新日线",rebuilt_emotion_days:"情绪天数",rebuilt_emotion_max_date:"最新情绪",f10_stocks:"F10 个股",
            active_concepts:"有效概念",theme_waves_count:"波段",bars_5m_pairs:"5 分钟缓存",
            index_max_date:"最新指数",round_trips_count:"交易回合"}).map(([k,label])=><span key={k}>{label} {fmt(m[k])}</span>)}
        </div>
        {info.gap.missing_dates.length>0&&<div>日线覆盖待核 · {info.gap.missing_dates.join("、")}
          {info.gap.needs_manual_backfill&&" · 建议回溯 "+info.gap.suggested_backfill_days+" 天"}</div>}
        <Connection initial={info.direct}/></div>
        <details open={info.cold}><summary>首次使用 · 初始化数据包</summary>
          <div className="tool-body packs">{info.packs.map(p=><div key={p.key}>
            <h3>{p.title} {p.key===info.recommended&&"· 推荐"}</h3>
            {p.includes.map(v=><p className="muted" key={v}>{v}</p>)}
            {p.estimate&&<p className="muted">{p.estimate}</p>}
            <button disabled={locked} onClick={()=>submit(p.key)}>启动 · 约 {p.eta}</button>
          </div>)}</div></details>
      </section>
      {info.clock&&<HistoryBackfill invalidate={[info.clock.today,info.clock.upper,revision,latest?.id,done].join("-")}
        clock={info.clock} through={[String(m.eod_max_date),String(m.daily_bars_max_date)]}
        direct={info.direct} locked={locked} submit={range=>void submit("backfill",range)}/>}
      <div className="tool-pair">
        <section className="panel"><div className="panel-head"><ChartTitle chart="unified" /></div>
          <form className="tool-body" onSubmit={e=>{e.preventDefault();if(!dailyBlocked)void submit(task)}}>
            <label>同步方案<select value={task} onChange={e=>{choose(e.target.value);edit(info.presets[e.target.value]||o)}}>
              {["daily","evening","deep","custom"].map(k=><option value={k} key={k}>{info.labels[k]}</option>)}</select></label>
            {task==="custom"?<Custom o={o} set={edit}/>:<div className="muted">
              {task==="daily"?"建议 15:35 后。智能补日线，跳过波段。":task==="evening"?"建议 17:30 后。近 30 天回溯并重算波段。":`全市场 ${o.history_years} 年日线、全量情绪汇总，已有波段时增量重算近 ${o.wave_incremental_days} 天。`}
              同步 {o.eod_days} 日盘后池、近 {o.concept_lookback_days} 天 F10 并刷新归因。</div>}
            {["full_market","recent_n_days"].includes(o.history_mode)?
              <div className="muted">{info.estimates?.[o.history_mode==="full_market"?250*o.history_years:o.history_lookback_days]}
                {!o.history_repair_gaps&&" 默认只拉缺失或残缺的日线。"}</div>:
              ["smart_gap","active_core","trades_only"].includes(o.history_mode)&&
                <div className="muted">按缺口或选股范围请求，标的数未确定，流量待核。</div>}
            <div className="muted">批量同步已暂停下载 5 分钟线，已有缓存仍可用。</div>
            {dailyBlocked&&<div className="notice" role="status">
              {info.clock.upper<info.clock.today?"今日尚未收盘，盘后快同步将在交易日 15:00 后开放。":"周末不执行当日快同步。"}
              <button type="button" onClick={()=>{
                const input=document.getElementById("backfill-start");
                input?.scrollIntoView({block:"center"});input?.focus({preventScroll:true});
              }}>去历史数据回补</button>
            </div>}
            <button className="primary" disabled={locked||dailyBlocked||!(o.sync_eod||o.history_mode!=="none"||o.sync_concepts||o.rebuild_waves||o.refresh_trades)}>启动同步</button>
          </form>
        </section>
        <section className="panel"><div className="panel-head"><ChartTitle chart="maintenance" /></div>
          <div className="tool-body">
            <div className="tool-row">
              {["waves","full"].map(k=><button key={k} disabled={locked||!m.active_concepts} onClick={()=>submit(k)}>{info.labels[k]}</button>)}
            </div>
            <form className="tool-fields" onSubmit={e=>{e.preventDefault();void submit("minutes")}}>
              <label>分时回溯天数<input type="number" min={10} max={180} step={10} required value={n||""} onChange={e=>days(+e.target.value)}/></label>
              <button disabled={locked||!m.active_concepts}>波段与剪枝 5 分钟</button></form>
            {!m.active_concepts&&<div className="muted">波段与分钟线维护需要有效概念。</div>}
            <form className="tool-fields" onSubmit={e=>{e.preventDefault();void submit("day")}}>
              <label>复盘日<input type="date" value={day} required onChange={e=>date(e.target.value)}/></label>
              <button disabled={locked}>刷新单日盘后与归因</button></form>
            <div className="tool-row">
              <button disabled={locked||!m.daily_bars_count} onClick={()=>submit("emotion")}>全量情绪重算</button>
              <button disabled={locked} onClick={()=>submit("attribution")}>刷新交割单归因</button>
            </div>
          </div>
        </section>
      </div>
    </>}
    <History info={info} revision={revision} key={done}/>
  </div>;
}
