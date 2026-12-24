import { useEffect, useState } from "react";
import { workspace, failure } from "../api/workspace";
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

function Review({trip, revision, write, busy}:{trip:Trip;revision:string;write:Write;busy:boolean}) {
  const [chart,setChart] = useState<Replay>(), [error,setError] = useState("");
  // The DOM normalizes CRLF. Keep the original value until the user edits it.
  const [note,setNote] = useState(trip.review_note ?? "");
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
      <TradeDefense id={trip.id} revision={revision} />
      {chart?.bars.length ? <>
        <small>前复权买卖点 · 同股全部成交（含其他回合） · B 买入 / S 卖出 · 日线截至 {chart.bars[chart.bars.length-1].trade_date}{" "}
          {chart.truncated && "仅展示连续复权区间。"}{chart.missing > 0 && chart.missing + " 笔缺同日日线，未标点。"}</small>
        <StockChart history={chart} points={chart.points} line={null} />
      </> : <p className="muted">{error || (chart ? "本地无可核日线，买卖点待核。" : "正在读取日线…")}</p>}
      <form className="tool-fields" onSubmit={e=>{
        e.preventDefault();
        const fields = new FormData(e.currentTarget);
        write("trade-tags",{id:trip.id, strategy:fields.get("strategy"), mistake:fields.get("mistake"), note});
      }}>
        <label>策略模式标签<select name="strategy" defaultValue={trip.strategy_tag || ""}>
          {[...new Set(["","1进2接力","2进3接力","高标龙头","冰点低吸","首阴反包","主线首板","分歧转一致","其他",trip.strategy_tag || ""])].map(v=>
            <option key={v} value={v}>{v || "未标注"}</option>)}</select></label>
        <label>失误与教训<select name="mistake" defaultValue={trip.mistake_tag || ""}>
          {[...new Set(["","无明显失误","高潮追高","逆情绪硬顶","退潮未止损","卖飞","打板炸板","仓位过重",trip.mistake_tag || ""])].map(v=>
            <option key={v} value={v}>{v || "未标注"}</option>)}</select></label>
        <label>交易心得<textarea rows={3} value={note} disabled={busy} onChange={e=>setNote(e.target.value)}/></label>
        <button className="primary" disabled={busy}>保存交易标签</button>
      </form>
    </div>
  </section>;
}

export default function TradesPage() {
  const [data,setData] = useState<Ledger>(), [tag,setTag] = useState(""), [dim,setDim]=useState("entry_emotion_phase");
  const [selected,select] = useState(0), [nonce,refresh] = useState(0), [busy,setBusy]=useState(false);
  const [error,setError] = useState(""),[message,setMessage] = useState("");
  const reload = (label:string) => {setData(undefined);setTag(label);refresh(n=>n+1);};
  useEffect(()=>{
    const c=new AbortController(); setError("");
    workspace<Ledger>(tag?"trade-filter":"trades",tag?{tag}:undefined,c.signal).then(row=>{
      if (row.tag !== tag || !row.revision || !Array.isArray(row.trips)) throw new TypeError();
      if(!c.signal.aborted)setData(row);
    }).catch(e=>{if(!c.signal.aborted)setError(failure(e));});
    return ()=>c.abort();
  },[tag,nonce]);
  const write:Write=async(action,args)=>{
    if (!data || busy) return false;
    setBusy(true);setError("");setMessage("");
    try{
      const result=await workspace<{inserted:number;duplicates:number;skipped:number;trips:number;cleared?:boolean;saved?:boolean}>(
        action,{revision:data.revision,...args});
      if (action==="trade-tags" ? result.saved!==true : action==="trade-clear" ? result.cleared!==true : !Number.isInteger(result.trips)) throw new TypeError();
      setMessage(result.saved?"交易标签与心得已保存。":result.cleared?"已清空交割单。":action==="trade-delete"?"已删除并重新撮合。":
        "新增 "+result.inserted+" 笔，跳过同键 "+result.duplicates+" 笔，忽略 "+result.skipped+" 行。当前 "+result.trips+" 个回合。");
      reload(result.saved?tag:"");
      return true;
    } catch(e){setError(failure(e));return false;} finally{setBusy(false);}
  };
  const trip=data?.trips.find(t=>t.id===selected)||data?.trips[0], k=data?.kpi, groups=data?.groups[dim] || [];
  return <div className="tools">
    <div className="tool-row"><strong>本机账本 · 全部日期</strong>
      <select aria-label="按概念标签筛选" disabled={busy} value={tag} onChange={e=>{select(0);reload(e.target.value);}}>
        <option value="">全部概念标签</option>
        {Object.entries(data?.tags||{}).map(([label,n])=><option value={label} key={label}>{label} ({n})</option>)}
      </select><button disabled={busy} onClick={()=>reload("")}>刷新账本</button></div>
    {(error || message || busy) && <div className="notice" role={error?"alert":"status"}>{error || message || "正在处理…"}</div>}
    <TradeEntry write={write} busy={busy||!data}/>
    {data && <>
      {!trip && <div className="notice">{tag?"没有匹配的回合。":data.executions.length?"暂无回合，请核对归因任务。":"暂无成交记录。可导入交割单或手工补录。"}</div>}
      {trip && k && <>
        <section className="metrics">{[["已平仓 / 持仓",k.closed_count+" / "+k.open_count],["账面净盈亏（元）",k.closed_count ? num(k.total_pnl) : "—"],
          ["回合胜率",k.closed_count ? num(k.win_rate,"%") : "—"],["盈亏比",k.closed_count ? num(k.profit_factor) : "—"],["平均持有",k.closed_count ? num(k.avg_holding_days," 天") : "—"],["费用（元）",num(k.total_fees)]]
          .map(([label,value])=><article key={label}><span>{label}</span><strong>{value}</strong></article>)}</section>
        <small>账面收益按已平仓回合计算，费用含持仓。{k.closed_count ? <>均幅 {num(k.avg_return_pct,"%")} · 平均盈利 {num(k.avg_win_pct,"%")} · 平均亏损 {num(k.avg_loss_pct,"%")}</> : "暂无已平仓回合。"}</small>
        {!!data.history.length && <div className="tool-pair">
          <section className="panel"><div className="panel-head"><h2>已平仓盈亏</h2></div>
            <Chart label="累计盈亏" option={dual(data.history.map(r=>r.exit_date+" "+(r.name||r.code)),data.history.map(r=>r.net_pnl),data.history.map(r=>r.cumulative),["单笔净盈亏","累计盈亏"])} /></section>
          <section className="panel"><div className="panel-head"><h2>盈亏归因</h2>
            <select aria-label="归因维度" value={dim} onChange={e=>setDim(e.target.value)}>{Object.entries(dims).map(([key,title])=>
              <option key={key} value={key}>{title}</option>)}</select></div>
            <Chart label="分组盈亏与胜率" option={dual(groups.map(g=>String(g[dim])),groups.map(g=>Number(g["总盈亏"])),groups.map(g=>Number(g["胜率"])),["总盈亏","胜率 (%)"])} />
            <div className="table-wrap"><table><thead><tr>{["分组","笔数","总盈亏","胜率","平均收益率","平均持有天数"].map(t=><th key={t}>{t}</th>)}</tr></thead>
              <tbody>{groups.map(g=><tr key={String(g[dim])}>{[dim,"交易笔数","总盈亏","胜率","平均收益率","平均持有天数"].map(key=><td key={key}>{g[key]}</td>)}</tr>)}</tbody></table></div>
          </section>
        </div>}
        <section className="panel"><div className="panel-head"><h2>逐笔交易回合</h2><small>点击股票核对本回合流水、结果与标签</small></div>
          <div className="table-wrap"><table className="tool-table"><thead><tr>{["股票","买入日","卖出日","买入股数","买均价","卖均价","账面净盈亏","账面收益率","持有天","概念标签","买入情绪","情绪分","量能比","行业排名","板型","盘后买点画像","盘后卖点画像","卖后3日最高","策略","失误"].map(t=><th key={t}>{t}</th>)}</tr></thead>
            <tbody>{data.trips.map(t=><tr key={t.id} aria-selected={t.id===trip.id}>
              <td><button onClick={()=>select(t.id)} disabled={busy}>{t.code} {t.name}</button></td>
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
        <Review key={data.revision+":"+trip.id} trip={trip} revision={data.revision} write={write} busy={busy}/>
        <PositionReview key={"position:" + data.revision + ":" + trip.id} date={trip.entry_date} exit={trip.exit_date} />
      </>}
      {!!data.executions.length && <Executions rows={data.executions} write={write} busy={busy}/>}
    </>}
    {!data && !error && <div className="notice">正在读取本地账本…</div>}
  </div>;
}
