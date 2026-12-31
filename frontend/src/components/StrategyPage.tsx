import { ChartTitle } from "./ChartTitle";
import { useEffect, useState } from "react";
import WorkbenchExtension from "./WorkbenchExtension";
import { workspace, failure } from "../api/workspace";
import { StockChartDialog } from "./StockChartDialog";
import { usePageLeaveGuard } from "./MarketToolbar";
import Chart from "./Chart";
import StrategyEvents from "./StrategyEvents";
import StrategyComparison, { type Review } from "./StrategyComparison";

type Spec = { name:string; kind:string; label:string; help_text:string; min_val:number; max_val:number; default:number|boolean };
type Model = { name:string; title:string; description:string; specs:Spec[] };
type MetricDisplay = { days:number|null; win_rate:string; profit_factor:string; annualized_return_pct:string;
  avg_return_pct:string; avg_holding_days:string; sharpe_ratio:string };
type Run = { run_id:string; comparable:boolean; open_positions?:number; strategy_name:string; start_date:string; end_date:string; created_at:string; trade_count:number;
  metric_display?:Pick<MetricDisplay,"win_rate"|"profit_factor">;
  event_count?:number|null;
  total_return_pct:number; max_drawdown_pct:number; profit_factor:number; win_rate:number; params_json:string; evidence_label:string };
type Catalog = { enabled:boolean; hint:string; start:string; end:string; default:string; days:number; stocks:number; bars:number;
  configured:boolean; models:Model[]; runs:Run[]; catalog_available?:boolean };
type Item = { code:string; name:string; tags:string[]; reason:string; score:number; entry_date:string; exit_date:string;
  signal_date:string; shares:number; entry_price:number; exit_price:number; holding_days:number; net_pnl:number; return_pct:number;
  entry_reference:number; exit_reference:number; entry_slippage:number; exit_slippage:number;
  entry_emotion_phase:string; entry_sector_rank:number; industry:string;rank_by_zt:number;lianban_count:number;close:number;
  pct_chg:number;turnover:number;amount:number };
type EvidenceDay = { date:string; grade:string; label:string; reasons:string[] };
type Evidence = { label:string; days:EvidenceDay[] };
type Result = { title:string; token:string; rows:Item[]; research_basis:string; engine_version:string; evidence?:Evidence };
type Comparison = { summary:string; first_date:string|null; changes:{label:string;before:string;after:string;derived?:boolean}[];
  groups:{label:string;dates:string[]}[]; review:Review };
type Test = Result & { execution_note:string; comparison?:Comparison; baseline?:string;
  metric_display?:MetricDisplay;
  event_count?:number|null; savedId?:string;
  config:{start_date:string;end_date:string}; metrics:Record<string,number>; skipped:number;
  curve:{trade_date:string;cum_return_pct:number;drawdown_pct:number}[] };
type Probe = Result & {day:string; preview:string;market:{emotion_phase:string;emotion_score:number;zt_count:number;dt_count:number;zb_rate:number}};
const iso=(v:string)=>v.replace(/^(\d{4})(\d{2})(\d{2})$/, "$1-$2-$3");
const pct=(v:number)=>Number.isFinite(v)?v.toFixed(2)+"%":"—";

function ChangeTable({changes}:{changes:Comparison["changes"]}) {
  if (!changes.length) return null;
  return <div className="table-wrap" tabIndex={0}>
    <table className="tool-table"><thead><tr><th>变化项</th><th>基准</th><th>对照</th></tr></thead>
      <tbody>{changes.map((c,i)=><tr key={i}><td>{c.label}</td><td>{c.before}</td><td>{c.after}</td></tr>)}</tbody>
    </table>
  </div>;
}

function Differences({report, title}:{report:Comparison; title:string}) {
  const derived = report.changes.filter(c=>c.derived);
  return <div className="tool-body strategy-diff" role="region" aria-label={title}>
    <strong>{title}</strong>
    <div>{report.summary} {report.first_date && <>首个差异日 <b>{iso(report.first_date)}</b></>}</div>
    {report.review && <StrategyComparison review={report.review}/>}
    <ChangeTable changes={report.changes.filter(c=>!c.derived)}/>
    {report.groups.map(g=><details key={g.label}>
      <summary>{g.label} · {g.dates.length} 日 · 首次 {iso(g.dates[0])}</summary>
      <p>{g.dates.map(iso).join("、")}</p>
    </details>)}
    {derived.length > 0 && <details><summary>年化与夏普变化 · 按 242 个交易日折算</summary>
      <ChangeTable changes={derived}/></details>}
    <small>日期按实际记录对齐。差异只说明哪些记录发生变化，不能据此确定因果。</small>
  </div>;
}

function Performance({test}:{test:Test}) {
  const {metrics:m, metric_display:d} = test;
  return <div className="strategy-performance">
    <h3>模拟账户 · {d?.days ?? "待核"} 个交易日</h3>
    <dl>{[
      ["累计收益（含持仓估值）",pct(m.total_return_pct)], ["最大回撤",pct(m.max_drawdown_pct)],
      ["期末权益（元）",m.final_equity?.toLocaleString("zh-CN",{minimumFractionDigits:2}) ?? "待核"]
    ].map(([label,value])=><div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
    <p>{test.execution_note} 引擎计入跳过 {test.skipped} 个信号。</p>
    <h3>已平仓表现 · {m.trade_count} 笔</h3>
    <dl>
      <div><dt>胜率（盈利 / 已平仓）</dt><dd>{d?.win_rate ?? "样本待核"}</dd></div>
      <div><dt>平均每笔收益</dt><dd>{d?.avg_return_pct ?? "样本待核"}</dd></div>
      <div><dt>盈利因子</dt><dd>{d?.profit_factor ?? "样本待核"}</dd></div>
    </dl>
    <p>盈利因子为总盈利除以总亏损绝对值。单笔结果不能说明长期胜率。</p>
    <details key={test.token || "saved"}>
      <summary>年化收益、夏普与计算说明</summary>
      <p>年化收益 {d?.annualized_return_pct ?? "待核"}　夏普 {d?.sharpe_ratio ?? "待核"}</p>
      <p>年化按本次 {d?.days ?? "待核"} 个模拟交易日的账户收益复合外推至 242 日。夏普按日收益均值与标准差折算。短期外推可能放大偶然波动。</p>
      <details><summary>核查原始指标（含计算占位值）</summary><pre>{JSON.stringify(m,null,2)}</pre></details>
    </details>
  </div>;
}

function EvidenceDetails({evidence}:{evidence?:Evidence}) {
  const [gapsOnly, setGapsOnly] = useState(false);
  if (!evidence?.days.length) return null;
  const days = evidence.days.filter(row => !gapsOnly || row.reasons.length);
  return <details className="tool-body strategy-evidence">
    <summary>逐日选股依据 · {evidence.days.length} 日</summary>
    <label><input type="checkbox" checked={gapsOnly} onChange={e=>setGapsOnly(e.target.checked)}/> 只看有待核项的日期</label>
    {days.length ? <div className="table-wrap" tabIndex={0} role="region" aria-label="逐日选股依据">
      <table className="tool-table"><thead><tr><th>日期</th><th>选股依据</th><th>待核项</th></tr></thead>
        <tbody>{days.map(row=><tr key={row.date}><td>{iso(row.date)}</td>
          <td>{row.label}</td><td>{row.reasons.join("、") || "—"}</td></tr>)}</tbody>
      </table>
    </div> : <p>当前区间没有待核日期。</p>}
  </details>;
}

function Results({rows, day, evidence}:{rows:Item[]; day?:string; evidence?:Evidence}) {
  const byDay = new Map(evidence?.days.map(row=>[row.date,row.label]));
  const [stock,open]=useState<Item>();
  return rows.length ? <div className="table-wrap"><table className="tool-table">
    <thead><tr>{["股票",...(day?["评分","行业","行业排名","连板","收盘价","涨幅","换手","成交额（亿）"]:["信号日","选股依据","买入","卖出","买入参考价","卖出参考价","股数","持有天","净盈亏","收益率","买入滑点(元)","卖出滑点(元)","含滑点买价","含滑点卖价","情绪","行业排名"]),"概念","原因"].map(h=><th key={h}>{h}</th>)}</tr></thead>
    <tbody>{rows.map((r,i)=><tr key={i}><td><button onClick={()=>open(r)}>{r.code} {r.name}</button></td>
      {day?<><td>{r.score?.toFixed(2)}</td><td>{r.industry}</td><td>{r.rank_by_zt===999?"—":r.rank_by_zt}</td>
        <td>{r.lianban_count}</td><td>{r.close}</td><td>{pct(r.pct_chg)}</td><td>{pct(r.turnover)}</td>
        <td>{Number.isFinite(r.amount)?(r.amount/1e8).toFixed(2):"—"}</td></>:<><td>{r.signal_date}</td><td>{byDay.get(r.signal_date) || "未分级"}</td><td>{r.entry_date}</td><td>{r.exit_date}</td>
        <td>{r.entry_reference ?? "待核"}</td><td>{r.exit_reference ?? "待核"}</td><td>{r.shares}</td><td>{r.holding_days}</td>
        <td>{r.net_pnl}</td><td>{pct(r.return_pct)}</td><td>{r.entry_slippage ?? "待核"}</td><td>{r.exit_slippage ?? "待核"}</td>
        <td>{r.entry_price.toFixed(3)}</td><td>{r.exit_price.toFixed(3)}</td><td>{r.entry_emotion_phase}</td><td>{r.entry_sector_rank}</td></>}
      <td>{r.tags.join("、")}</td><td>{r.reason}</td></tr>)}</tbody></table>
    {stock && <StockChartDialog stock={{name:stock.name,code:stock.code}} date={day||stock.exit_date} onClose={()=>open(undefined)}/>}
  </div>:<p className="tool-body muted">{day?"本次样本中没有命中候选。":"区间内没有已平仓的模拟交易。"}</p>;
}

export default function StrategyPage(){
  const [data,setData]=useState<Catalog>(),[index,choose]=useState(0);
  const [pending,setPending]=useState<"save"|"request">();
  const busy=!!pending;
  const [test,setTest]=useState<Test>(),[probe,setProbe]=useState<Probe>();
  usePageLeaveGuard(!!test?.token, pending==="save", "本次回测尚未保存，离开后将丢失这份报告。继续？");
  const [retained,setRetained]=useState(false);
  const [base,setBase]=useState(""),[other,setOther]=useState("");
  const [diff,setDiff]=useState<Comparison>();
  const [error,setError]=useState(""),[message,setMessage]=useState(""),[retry,setRetry]=useState(0);
  useEffect(()=>{
    const c=new AbortController();setError("");
    workspace<Catalog>("strategies",undefined,c.signal).then(row=>{if(!c.signal.aborted)setData(row);})
      .catch(e=>{if(!c.signal.aborted)setError(failure(e));});
    return ()=>c.abort();
  },[retry]);
  const model=data?.models[index];
  const records=data?.runs.filter(r=>r.comparable) ?? [];
  const baseline=records.find(r=>r.run_id===base);
  const target=records.find(r=>r.run_id===other);
  function identify(r:Run){
    const name=data?.models.find(m=>m.name===r.strategy_name)?.title ?? r.strategy_name;
    return name+" · "+r.start_date+"–"+r.end_date+" · "+r.created_at+" · "+r.run_id.slice(-8);
  }
  async function run(task:()=>Promise<void>, kind:"save"|"request"="request"){
    if(busy)return;
    setPending(kind);setError("");setMessage("");
    try{await task();}catch(e){setError(failure(e));}finally{setPending(undefined);}
  }
  async function backtestReport(input:object, label?:string){
    setRetained(!!test);
    const result=await workspace<Test>("strategy-backtest",input);
    setTest(label?{...result,baseline:label}:result);
    setRetained(false);
  }
  function calculate(form:HTMLFormElement, backtest:boolean) {
    if(!model)return;
    const values=new FormData(form), date=(key:string)=>String(values.get(key)||"").replace(/-/g,"");
    const params=Object.fromEntries(model.specs.map(s=>[s.name,s.kind==="bool"?values.has("p_"+s.name):Number(values.get("p_"+s.name))]));
    const config={start_date:date("start"),end_date:date("end"),entry_mode:values.get("entry"),exit_mode:values.get("exit"),
      hold_days:Number(values.get("hold")),max_positions:Number(values.get("positions")),max_open_gap_pct:Number(values.get("gap")),
      keep_holding_if_zt:values.has("keep")};
    run(async()=>{
      if(backtest){
        await backtestReport({name:model.name,params,config});
      }else{
        setProbe(undefined);setProbe(await workspace<Probe>("strategy-probe",{name:model.name,params,date:date("date")}));
      }
    });
  }
  return <div className="tools">
    <WorkbenchExtension/>
    {error && <div className="notice" role="alert">{error}{!data && <button onClick={()=>setRetry(n=>n+1)}>重试</button>}</div>}
    {(busy||message||(!data&&!error)) && <div className="notice" role="status">{busy||!data?"正在处理本地请求…":message}</div>}
    {data && model && <>
      <div className="tool-row"><strong>日线 {data.start||"—"} 至 {data.end||"—"} · {data.stocks} 只 · 历史情绪 {data.days} 日</strong>
        <a className="accent" href="#sync">数据同步与任务 ↗</a></div>
      {data.hint && <p className="amber">{data.hint}</p>}
      {data.enabled && <form className="panel" onSubmit={e=>{e.preventDefault();calculate(e.currentTarget,(e.nativeEvent as SubmitEvent).submitter?.id!=="probe");}}>
        <div className="panel-head"><ChartTitle chart="conditions" />
          <select aria-label="策略模型" value={index} disabled={busy} onChange={e=>choose(+e.target.value)}>{data.models.map((m,i)=>
            <option key={m.name} value={i}>{m.title}</option>)}</select></div>
        <div className="tool-body">
          <p className="muted">{model.description}</p>
          <div className="tool-fields" key={model.name}>{model.specs.map(s=><label key={s.name} title={s.help_text}>{s.label}
            {s.kind==="bool"?<input type="checkbox" name={"p_"+s.name} defaultChecked={!!s.default}/>:
              <input name={"p_"+s.name} type="number" min={s.min_val??0} max={s.max_val??999} required step={s.kind==="int"?1:"any"} defaultValue={Number(s.default)}/>}
          </label>)}</div>
          <strong>交易约束与回测区间</strong>
          <div className="tool-fields">
            {["start","end"].map((name,i)=><label key={name}>{i?"结束日期":"开始日期"}<input required name={name} type="date"
              min={iso(data.start)} max={iso(data.end)} defaultValue={iso(i?data.end:data.default)}/></label>)}
            <label>买入时机<select name="entry"><option value="next_open">次日开盘</option><option value="signal_close">信号日收盘价（仅事后对照）</option></select></label>
            <label>卖出时机<select name="exit"><option value="close">到期收盘</option><option value="open">到期开盘</option></select></label>
            <label>基础持有交易日<input required name="hold" type="number" min={1} max={10} defaultValue={1}/></label>
            <label>最大同时持仓<input required name="positions" type="number" min={1} max={10} defaultValue={3}/></label>
            <label>次日最大高开 (%)<input required name="gap" type="number" min={-5} max={20} step={0.5} defaultValue={7.5}/></label>
            <label>涨停续持 / 断板卖出<input name="keep" type="checkbox" defaultChecked/></label>
          </div>
          <div className="tool-row"><button disabled={busy} className="primary">运行历史回测</button>
            <input type="date" name="date" aria-label="探测日期"/><button disabled={busy} id="probe">探测收盘信号</button>
            <small>日期留空取最新历史情绪日。探测会更新本地信号记录。</small></div>
        </div>
      </form>}
      {test && <section className="panel"><div className="panel-head"><ChartTitle chart="backtest"><small>{test.title} · {test.config.start_date} — {test.config.end_date}</small></ChartTitle>
        <button disabled={busy||!test.token} onClick={()=>run(async()=>{
          const receipt=await workspace<{saved:boolean;run_id:string;runs:Run[];catalog_available?:boolean}>("strategy-save",{token:test.token});
          if(!receipt.saved||!receipt.run_id)throw new TypeError();
          setData({...data,runs:receipt.runs,catalog_available:receipt.catalog_available});
          setTest({...test,token:"",savedId:receipt.run_id});
          setMessage("回测记录已保存。");
        },"save")}>{test.token?"保存本次回测":"已保存"}</button></div>
        {retained && <p className="tool-body amber">这里保留的是上一次成功生成的报告，保存操作也对应这份报告。</p>}
        <p className="tool-body amber">{test.research_basis}</p>
        <EvidenceDetails evidence={test.evidence}/>
        <StrategyEvents key={test.token||test.savedId} count={test.event_count} token={test.token} runId={test.savedId}/>
        {test.comparison && <Differences report={test.comparison} title={"原配置复跑 · 基准 "+test.baseline}/>}
        <div className="tool-body">
          <Performance test={test}/>
          <Chart label="收益与回撤" option={{legend:{},xAxis:{type:"category",data:test.curve.map(p=>p.trade_date)},yAxis:[{type:"value"},{type:"value"}],
            series:[{type:"line",name:"累计收益率 (%)",showSymbol:false,data:test.curve.map(p=>p.cum_return_pct),color:"#d94343"},
              {type:"line",name:"动态回撤 (%)",yAxisIndex:1,areaStyle:{opacity:0.12},showSymbol:false,data:test.curve.map(p=>p.drawdown_pct),color:"#00846a"}]}}/>
          {test.rows.length > 0 && <small>参考价取模拟时点行情。滑点为每笔模拟成本，已计入净盈亏。含滑点价格可能超出涨跌停范围，不能作为市场成交价。</small>}
          <Results key={test.token||test.savedId} rows={test.rows} evidence={test.evidence}/>
        </div>
      </section>}
      {probe && <section className="panel"><div className="panel-head"><h2>{probe.day} · {probe.title}</h2></div>
        <p className="tool-body amber">{probe.research_basis}</p>
        <p className="tool-body muted">{probe.market.emotion_phase} · 情绪评分 {probe.market.emotion_score?.toFixed(1)} · 涨停 {probe.market.zt_count} · 跌停 {probe.market.dt_count} · 炸板率 {pct(probe.market.zb_rate)}</p>
        <Results rows={probe.rows} day={probe.day}/>
        <details><summary>查看消息与手动推送</summary>
          <form className="tool-body" onSubmit={e=>{
            e.preventDefault();const url=String(new FormData(e.currentTarget).get("url")||"").trim();
            if(!window.confirm("确认向"+(url?"填写的机器人":"本机默认机器人")+"发送上方预览内容？"))return;
            run(async()=>{
              setProbe({...probe,token:""});
              const r=await workspace<{sent:boolean;marked:boolean}>("strategy-send",{token:probe.token,confirm:true,url});
              setMessage(!r.sent?"未确认送达，不会自动重发。":r.marked?"机器人返回成功。":"已发送，记录发生变化，通知状态待核。");
            });
          }}>
            <p style={{whiteSpace:"pre-wrap"}}>{probe.preview}</p>
            <label>飞书、企业微信或钉钉机器人地址<input name="url" autoComplete="off" type="password" required={!data.configured}
              placeholder={data.configured?"留空使用本机配置":"填写 HTTPS 地址"}/></label>
            <button disabled={busy||!probe.token}>发送预览内容</button>
          </form>
        </details>
      </section>}
      <section className="panel"><div className="panel-head"><ChartTitle chart="saved"><small>最近 20 条</small></ChartTitle></div>
        {data.runs.length>0 && <div className="tool-body strategy-archives">
          <small>仅完整留存运行摘要的记录可对照。复跑使用原配置、当前引擎与本地数据，保留原记录，结果需另行保存。</small>
          {records.length>0 && <>
            <label>基准记录<select disabled={busy} value={baseline?.run_id ?? ""} onChange={e=>{
              setBase(e.target.value);setOther("");setDiff(undefined);
            }}>
              <option value="">选择基准记录</option>
              {records.map(r=><option key={r.run_id} value={r.run_id}>{identify(r)}</option>)}
            </select></label>
            {baseline && <StrategyEvents key={baseline.run_id} count={baseline.event_count} runId={baseline.run_id}/>}
            <div className="tool-row"><button disabled={busy||!baseline||!data.enabled} onClick={()=>{
              if(baseline)run(async()=>{
                await backtestReport({run_id:baseline.run_id},identify(baseline));
                setDiff(undefined);setMessage("复跑完成，差异见上方回测报告。");
              });
            }}>按基准配置复跑</button></div>
            {records.length>1 && <>
              <label>对照记录<select disabled={busy||!baseline} value={target?.run_id ?? ""} onChange={e=>{
                setOther(e.target.value);setDiff(undefined);
              }}>
                <option value="">选择另一条已保存回测</option>
                {records.filter(r=>r.run_id!==base).map(r=><option key={r.run_id} value={r.run_id}>{identify(r)}</option>)}
              </select></label>
              <div className="tool-row"><button disabled={busy||!baseline||!target} onClick={()=>run(async()=>{
                setDiff(undefined);setDiff(await workspace<Comparison>("strategy-compare",{before:base,after:other}));
              })}>对照两份存档</button></div>
            </>}
          </>}
        </div>}
        {baseline && target && diff && <Differences report={diff} title="存档差异"/>}
        {data.catalog_available===false?<div className="tool-row">
          <span className="amber" role="status">回测已保存，记录列表刷新失败。请重新读取列表，无需再次保存。</span>
          <button disabled={busy} onClick={()=>run(async()=>setData(await workspace<Catalog>("strategies")))}>重新读取列表</button>
        </div>:!data.runs.length?<p className="tool-body muted">暂无保存记录。</p>:<div className="table-wrap"><table className="tool-table">
          <thead><tr>{["策略","选股依据","区间","账户收益率","胜率","盈利因子","回撤","已平仓","期末持仓","保存时间","对照编号","参数"].map(s=><th key={s}>{s}</th>)}</tr></thead>
          <tbody>{data.runs.map(r=><tr key={r.run_id}><td>{r.strategy_name}</td><td>{r.evidence_label || "未分级"}</td><td>{r.start_date} — {r.end_date}</td>
            <td>{pct(r.total_return_pct)}</td><td>{r.metric_display?.win_rate ?? "样本待核"}</td><td>{r.metric_display?.profit_factor ?? "样本待核"}</td><td>{pct(r.max_drawdown_pct)}</td>
            <td>{r.trade_count}</td><td>{r.open_positions ?? "—"}</td><td>{r.created_at}</td><td>{r.comparable?r.run_id.slice(-8):"不可核对"}</td><td><details className="strategy-params">
              <summary>查看存档</summary><p>原始指标可能含占位值。胜率 {r.win_rate}% · 盈利因子 {r.profit_factor}</p><pre>{r.params_json}</pre>
            </details></td></tr>)}</tbody></table></div>}
      </section>
    </>}
  </div>;
}
