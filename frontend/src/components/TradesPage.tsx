import { ChartTitle } from "./ChartTitle";
import { useCallback, useEffect, useMemo, useState } from "react";
import { workspace, failure } from "../api/workspace";
import { usePageLeaveGuard } from "./MarketToolbar";
import type { StockHistory } from "../types";
import Chart from "./Chart";
import StockChart, { type TradePoint } from "./StockChart";
import { TradeEntry, Executions, type Execution, type Write } from "./TradeEditor";
import TripEvidence from "./TripEvidence";
import TradeDefense from "./TradeDefense";
import { PositionReview } from "./PositionReview";

type Trip = { id: number; code: string; name: string; tags: string[]; status: string; entry_date: string; exit_date: string;
  buy_qty: number; avg_buy_price: number; avg_sell_price: number; net_pnl: number; return_pct: number; holding_days: number;
  entry_emotion_phase: string; entry_emotion_score: number; entry_amount_ratio: number; entry_sector_rank: number;
  entry_tier_label: string; entry_bs_diagnosis: string; exit_bs_diagnosis: string; post_exit_3d_max_pct: number;
  strategy_tag: string; mistake_tag: string; review_note: string };
type Ledger = { revision: string; tag: string; tags: Record<string, number>; trips: Trip[]; executions: Execution[];
  kpi: Record<string, number>; groups: Record<string, Record<string,string|number>[]>;
  history: { exit_date:string; name:string; code:string; net_pnl:number; cumulative:number }[] };
type Replay = Pick<StockHistory, "bars"> & {id:number; code:string; missing:number; points:TradePoint[]; truncated?:boolean};
const dims = {entry_emotion_phase:"买入情绪阶段",entry_tier_label:"买入连板层级",entry_bs_diagnosis:"自动买点画像",
  exit_bs_diagnosis:"自动卖点画像",strategy_tag:"主观策略标签"};
const num = (n:number, suffix="") => Number.isFinite(n) ? n.toFixed(2) + suffix : "—";
const pnl = (n:number) => n > 0 ? "up" : n < 0 ? "down" : "";
function dual(names:string[], bars:number[], line:number[], labels:string[]) {
  return {grid:{left:65,right:63,top:45,bottom:65},legend:{top:4},tooltip:{trigger:"axis",renderMode:"richText",confine:true},
    xAxis:{type:"category",data:names,axisLabel:{rotate:25}},yAxis:[{type:"value"},{type:"value"}],
    series:[{name:labels[0],type:"bar",barMaxWidth:44,color:"#d94343",
      data:bars.map(value=>({value,itemStyle:{color:value>=0?"#d94343":"#00846a"}}))},
      {name:labels[1],type:"line",yAxisIndex:1,data:line,color:"#2563eb"}]};
}

type Draft = {strategy:string;mistake:string;note:string;label:string};
type Defense = {dirty:boolean;saving:boolean};
type ReviewProps = {
  trip:Trip; revision:string; write:Write; busy:boolean; draft?:Draft;
  remember:(draft?:Draft)=>void; track:(state:Defense)=>void;
};

function Review({trip,revision,write,busy,draft,remember,track}:ReviewProps) {
  const [chart,setChart] = useState<Replay>(), [error,setError] = useState("");
  // Preserve the original CRLF bytes when only a label changes.
  const original={strategy:trip.strategy_tag ?? "",mistake:trip.mistake_tag ?? "",note:trip.review_note ?? "",
    label:trip.name+" "+trip.code+" · "+trip.entry_date+" · 回合 "+trip.id};
  const fields=draft ?? original;
  function edit(change:Partial<Draft>){
    const next={...fields,...change};
    remember(next.strategy===original.strategy && next.mistake===original.mistake && next.note===original.note ? undefined : next);
  }
  useEffect(()=>{
    const c = new AbortController();
    workspace<Replay>("trade-chart",{id:trip.id,revision},c.signal).then(data=>{
      if (data.id !== trip.id || data.code !== trip.code) throw new TypeError();
      if (!c.signal.aborted) setChart(data);
    }).catch(e=>{if(!c.signal.aborted)setError(failure(e));});
    return ()=>c.abort();
  },[trip.id,trip.code,revision]);
  return <section className="panel">
    <div className="panel-head"><h2>{trip.name} {trip.code} · 回合复盘</h2><small>{trip.entry_date} — {trip.exit_date || "持仓中"}</small></div>
    <div className="tool-body">
      <TripEvidence id={trip.id} code={trip.code} revision={revision} />
      <TradeDefense id={trip.id} revision={revision} locked={busy} track={track} />
      {chart?.bars.length ? <>
        <small>前复权买卖点 · 同股全部成交（含其他回合） · B 买入 / S 卖出 · 日线截至 {chart.bars[chart.bars.length-1].trade_date}{" "}
          {chart.truncated && "仅展示连续复权区间。"}{chart.missing > 0 && chart.missing + " 笔缺同日日线，未标点。"}</small>
        <StockChart history={chart} points={chart.points} line={null} />
      </> : <p className="muted">{error || (chart ? "本地无可核日线，买卖点待核。" : "正在读取日线…")}</p>}
      <form className="tool-fields" onSubmit={e=>{
        e.preventDefault();
        write("trade-tags",{id:trip.id, strategy:fields.strategy, mistake:fields.mistake, note:fields.note});
      }}>
        <label>策略模式标签<select name="strategy" value={fields.strategy} disabled={busy} onChange={e=>edit({strategy:e.target.value})}>
          {[...new Set(["","1进2接力","2进3接力","高标龙头","冰点低吸","首阴反包","主线首板","分歧转一致","其他",trip.strategy_tag || ""])].map(v=>
            <option key={v} value={v}>{v || "未标注"}</option>)}</select></label>
        <label>失误与教训<select name="mistake" value={fields.mistake} disabled={busy} onChange={e=>edit({mistake:e.target.value})}>
          {[...new Set(["","无明显失误","高潮追高","逆情绪硬顶","退潮未止损","卖飞","打板炸板","仓位过重",trip.mistake_tag || ""])].map(v=>
            <option key={v} value={v}>{v || "未标注"}</option>)}</select></label>
        <label>交易心得<textarea rows={3} value={fields.note} disabled={busy} onChange={e=>edit({note:e.target.value})}/></label>
        <button className="primary" disabled={busy}>保存交易标签</button>
      </form>
    </div>
  </section>;
}

export default function TradesPage() {
  const [data,setData] = useState<Ledger>(), [tag,setTag] = useState(""), [dim,setDim]=useState("entry_emotion_phase");
  const [selected,select] = useState(0), [nonce,refresh] = useState(0), [writing,setBusy]=useState(false);
  const [drafts,setDrafts]=useState<Record<string,Draft>>({});
  const [defense,track]=useState<Defense>({dirty:false,saving:false});
  const [reading,setReading]=useState(false), [entryDirty,markEntry]=useState(false);
  const busy=writing || reading || defense.saving;
  const hasDrafts=Object.keys(drafts).length>0;
  const dirty=defense.dirty || entryDirty || hasDrafts;
  usePageLeaveGuard(dirty, busy, "离开交割单将放弃本页未保存的内容，继续？");
  const canLeaveReview=useCallback(()=>!busy && (!defense.dirty || window.confirm("这笔答辩未保存，放弃答辩修改并继续？")),[busy,defense.dirty]);
  const remember=useCallback((key:string,draft?:Draft)=>{
    setDrafts(current=>{
      const next={...current};
      if(draft)next[key]=draft;else delete next[key];
      return next;
    });
  },[]);
  const [error,setError] = useState(""),[message,setMessage] = useState("");
  const reload = useCallback((label:string) => {setData(undefined);setTag(label);refresh(n=>n+1);},[]);
  useEffect(()=>{
    const c=new AbortController(); setError("");
    workspace<Ledger>(tag?"trade-filter":"trades",tag?{tag}:undefined,c.signal).then(row=>{
      if (row.tag !== tag || !row.revision || !Array.isArray(row.trips)) throw new TypeError();
      if(!c.signal.aborted)setData(row);
    }).catch(e=>{if(!c.signal.aborted)setError(failure(e));});
    return ()=>c.abort();
  },[tag,nonce]);
  const trip=data?.trips.find(t=>t.id===selected)||data?.trips[0];
  const draftKey=data && trip ? data.revision+":"+trip.id : "";
  const write:Write=useCallback(async(action,args)=>{
    if (!data || !canLeaveReview()) return false;
    if(action==="trade-clear" && hasDrafts && !window.confirm("清空账本也将放弃本页标签与心得草稿，继续？"))return false;
    setBusy(true);setError("");setMessage("");
    try{
      const result=await workspace<{inserted:number;duplicates:number;skipped:number;trips:number;cleared?:boolean;saved?:boolean}>(
        action,{revision:data.revision,...args});
      if (action==="trade-tags" ? result.saved!==true : action==="trade-clear" ? result.cleared!==true : !Number.isInteger(result.trips)) throw new TypeError();
      const adding=action==="trade-add" || action==="trade-import";
      if(adding && (!Number.isInteger(result.inserted) || result.inserted<0)) throw new TypeError();
      setMessage(result.saved?"交易标签与心得已保存。":result.cleared?"已清空交割单。":action==="trade-delete"?"已删除并重新撮合。":
        "新增 "+result.inserted+" 笔，跳过同键 "+result.duplicates+" 笔，忽略 "+result.skipped+" 行。当前 "+result.trips+" 个回合。");
      if(action==="trade-tags")remember(draftKey);
      if(action==="trade-clear")setDrafts({});
      reload(result.saved?tag:"");
      return !adding || result.inserted>0;
    } catch(e){setError(failure(e));return false;} finally{setBusy(false);}
  },[data,canLeaveReview,hasDrafts,remember,draftKey,reload,tag]);
  // Editing one note must not redraw the complete ledger on every keystroke.
  const executions=useMemo(()=>data?.executions.length
    ? <Executions rows={data.executions} write={write} busy={busy}/> : null,[data,write,busy]);
  const summary=useMemo(()=>{
    if(!trip || !data?.kpi)return null;
    const k=data.kpi, groups=data.groups[dim] || [];
    return <>
        <section className="metrics">{[["已平仓 / 持仓",k.closed_count+" / "+k.open_count],["账面净盈亏（元）",k.closed_count ? num(k.total_pnl) : "—"],
          ["回合胜率",k.closed_count ? num(k.win_rate,"%") : "—"],["盈亏比",k.closed_count ? num(k.profit_factor) : "—"],["平均持有",k.closed_count ? num(k.avg_holding_days," 天") : "—"],["费用（元）",num(k.total_fees)]]
          .map(([label,value])=><article key={label}><span>{label}</span><strong>{value}</strong></article>)}</section>
        <small>账面收益按已平仓回合计算，费用含持仓。{k.closed_count ? <>均幅 {num(k.avg_return_pct,"%")} · 平均盈利 {num(k.avg_win_pct,"%")} · 平均亏损 {num(k.avg_loss_pct,"%")}</> : "暂无已平仓回合。"}</small>
        {!!data.history.length && <div className="tool-pair">
          <section className="panel"><div className="panel-head"><ChartTitle chart="closed" /></div>
            <Chart label="累计盈亏" option={dual(data.history.map(r=>r.exit_date+" "+(r.name||r.code)),data.history.map(r=>r.net_pnl),data.history.map(r=>r.cumulative),["单笔净盈亏","累计盈亏"])} /></section>
          <section className="panel"><div className="panel-head"><ChartTitle chart="attribution" />
            <select aria-label="归因维度" value={dim} onChange={e=>setDim(e.target.value)}>{Object.entries(dims).map(([key,title])=>
              <option key={key} value={key}>{title}</option>)}</select></div>
            <Chart label="分组盈亏与胜率" option={dual(groups.map(g=>String(g[dim])),groups.map(g=>Number(g["总盈亏"])),groups.map(g=>Number(g["胜率"])),["总盈亏","胜率 (%)"])} />
            <div className="table-wrap"><table><thead><tr>{["分组","笔数","总盈亏","胜率","平均收益率","平均持有天数"].map(t=><th key={t}>{t}</th>)}</tr></thead>
              <tbody>{groups.map(g=><tr key={String(g[dim])}>{[dim,"交易笔数","总盈亏","胜率","平均收益率","平均持有天数"].map(key=><td key={key}>{g[key]}</td>)}</tr>)}</tbody></table></div>
          </section>
        </div>}
        <section className="panel"><div className="panel-head"><ChartTitle chart="trips" /><small>点击股票核对本回合流水、结果与标签</small></div>
          <div className="table-wrap"><table className="tool-table"><thead><tr>{["股票","买入日","卖出日","买入股数","买均价","卖均价","账面净盈亏","账面收益率","持有天","概念标签","买入情绪","情绪分","量能比","行业排名","板型","盘后买点画像","盘后卖点画像","卖后3日最高","策略","失误"].map(t=><th key={t}>{t}</th>)}</tr></thead>
            <tbody>{data.trips.map(t=><tr key={t.id} aria-selected={t.id===trip.id}>
              <td><button onClick={()=>{if(t.id!==trip.id && canLeaveReview())select(t.id);}} disabled={busy}>{t.code} {t.name}</button></td>
              <td>{t.entry_date}</td><td>{t.exit_date || "持仓中"}</td><td>{t.buy_qty}</td>
              <td>{num(t.avg_buy_price)}</td><td>{num(t.avg_sell_price)}</td>
              <td className={t.status === "CLOSED" ? pnl(t.net_pnl) : ""}>{t.status === "CLOSED" ? num(t.net_pnl) : t.status === "OPEN" ? "未结算" : "待核"}</td>
              <td>{t.status === "CLOSED" ? num(t.return_pct,"%") : "—"}</td><td>{t.status === "CLOSED" ? t.holding_days : "—"}</td>
              <td title={t.tags.join("、")}>{t.tags.slice(0,5).join("、")}</td>
              <td>{t.entry_emotion_phase}</td><td>{t.entry_emotion_score}</td><td>{t.entry_amount_ratio}</td><td>{t.entry_sector_rank}</td>
              <td>{t.entry_tier_label}</td><td>{t.entry_bs_diagnosis}</td><td>{t.exit_bs_diagnosis}</td><td>{num(t.post_exit_3d_max_pct,"%")}</td>
              <td>{t.strategy_tag}</td><td>{t.mistake_tag}</td>
            </tr>)}</tbody></table></div>
        </section>
    </>;
  },[data,trip,dim,busy,canLeaveReview]);
  const inactive=Object.entries(drafts).filter(([key])=>key!==draftKey);
  return <div className="tools">
    <div className="tool-row"><strong>本机账本 · 全部日期</strong>
      <select aria-label="按概念标签筛选" disabled={busy} value={tag} onChange={e=>{if(canLeaveReview()){select(0);reload(e.target.value);}}}>
        <option value="">全部概念标签</option>
        {Object.entries(data?.tags||{}).map(([label,n])=><option value={label} key={label}>{label} ({n})</option>)}
      </select><button disabled={busy} onClick={()=>{if(canLeaveReview())reload("");}}>刷新账本</button></div>
    {(error || message || busy) && <div className="notice" role={error?"alert":"status"}>{error || message || "正在处理…"}</div>}
    <TradeEntry write={write} busy={busy||!data} setReading={setReading} markEntry={markEntry}/>
    {inactive.map(([key,d])=><details key={key} className="panel">
      <summary>未保存的标签与心得 · {d.label}</summary>
      <div className="tool-body">
        <small>仅供核对。相同账本版本的原回合可继续编辑，版本变动后请核对流水并手动填写。</small>
        <p>策略 {d.strategy || "未标注"} · 失误 {d.mistake || "未标注"}</p>
        <pre style={{whiteSpace:"pre-wrap"}}>{d.note}</pre>
        <button type="button" disabled={busy} onClick={()=>{
          if(window.confirm("放弃这份未保存的标签与心得？"))remember(key);
        }}>放弃这份草稿</button>
      </div>
    </details>)}
    {data && <>
      {!trip && <div className="notice">{tag?"没有匹配的回合。":data.executions.length?"暂无回合，请核对归因任务。":"暂无成交记录。可导入交割单或手工补录。"}</div>}
      {trip && data.kpi && <>
        {summary}
        <Review key={draftKey} trip={trip} revision={data.revision} write={write} busy={busy}
          draft={drafts[draftKey]} remember={draft=>remember(draftKey,draft)} track={track}/>
        <PositionReview key={"position:" + data.revision + ":" + trip.id} date={trip.entry_date} exit={trip.exit_date} />
      </>}
      {executions}
    </>}
    {!data && !error && <div className="notice">正在读取本地账本…</div>}
  </div>;
}
