import { useEffect, useState } from "react";
import WorkbenchExtension from "./WorkbenchExtension";
import { workspace, failure } from "../api/workspace";
import { StockChartDialog } from "./StockChartDialog";
import Chart from "./Chart";

type Spec = { name:string; kind:string; label:string; help_text:string; min_val:number; max_val:number; default:number|boolean };
type Model = { name:string; title:string; description:string; specs:Spec[] };
type Run = { strategy_name:string; start_date:string; end_date:string; created_at:string; trade_count:number;
  total_return_pct:number; max_drawdown_pct:number; profit_factor:number; win_rate:number; params_json:string };
type Catalog = { enabled:boolean; hint:string; start:string; end:string; default:string; days:number; stocks:number; bars:number;
  configured:boolean; models:Model[]; runs:Run[] };
type Item = { code:string; name:string; tags:string[]; reason:string; score:number; entry_date:string; exit_date:string;
  signal_date:string; shares:number; entry_price:number; exit_price:number; holding_days:number; net_pnl:number; return_pct:number;
  entry_emotion_phase:string; entry_sector_rank:number; industry:string;rank_by_zt:number;lianban_count:number;close:number;
  pct_chg:number;turnover:number;amount:number };
type Result = { title:string; token:string; rows:Item[] };
type Test = Result & { config:{start_date:string;end_date:string}; metrics:Record<string,number>; skipped:number;
  curve:{trade_date:string;cum_return_pct:number;drawdown_pct:number}[] };
type Probe = Result & {day:string; preview:string;market:{emotion_phase:string;emotion_score:number;zt_count:number;dt_count:number;zb_rate:number}};
const iso=(v:string)=>v.replace(/^(\d{4})(\d{2})(\d{2})$/, "$1-$2-$3");
const pct=(v:number)=>Number.isFinite(v)?v.toFixed(2)+"%":"—";

function Results({rows, day}:{rows:Item[]; day?:string}) {
  const [stock,open]=useState<Item>();
  return rows.length ? <div className="table-wrap"><table className="tool-table">
    <thead><tr>{["股票",...(day?["评分","行业","行业排名","连板","收盘价","涨幅","换手","成交额（亿）"]:["信号日","买入","卖出","买价","卖价","股数","持有天","净盈亏","收益率","情绪","行业排名"]),"概念","原因"].map(h=><th key={h}>{h}</th>)}</tr></thead>
    <tbody>{rows.map((r,i)=><tr key={i}><td><button onClick={()=>open(r)}>{r.code} {r.name}</button></td>
      {day?<><td>{r.score?.toFixed(2)}</td><td>{r.industry}</td><td>{r.rank_by_zt===999?"—":r.rank_by_zt}</td>
        <td>{r.lianban_count}</td><td>{r.close}</td><td>{pct(r.pct_chg)}</td><td>{pct(r.turnover)}</td>
        <td>{Number.isFinite(r.amount)?(r.amount/1e8).toFixed(2):"—"}</td></>:<><td>{r.signal_date}</td><td>{r.entry_date}</td><td>{r.exit_date}</td>
        <td>{r.entry_price}</td><td>{r.exit_price}</td><td>{r.shares}</td><td>{r.holding_days}</td>
        <td>{r.net_pnl}</td><td>{pct(r.return_pct)}</td><td>{r.entry_emotion_phase}</td><td>{r.entry_sector_rank}</td></>}
      <td>{r.tags.join("、")}</td><td>{r.reason}</td></tr>)}</tbody></table>
    {stock && <StockChartDialog stock={{name:stock.name,code:stock.code}} date={day||stock.exit_date} onClose={()=>open(undefined)}/>}
  </div>:<p className="tool-body muted">{day?"本次样本中没有命中候选。":"区间内没有已平仓的模拟交易。"}</p>;
}

export default function StrategyPage(){
  const [data,setData]=useState<Catalog>(),[index,choose]=useState(0),[busy,setBusy]=useState(false);
  const [test,setTest]=useState<Test>(),[probe,setProbe]=useState<Probe>();
  const [error,setError]=useState(""),[message,setMessage]=useState(""),[retry,setRetry]=useState(0);
  useEffect(()=>{
    const c=new AbortController();setError("");
    workspace<Catalog>("strategies",undefined,c.signal).then(row=>{if(!c.signal.aborted)setData(row);})
      .catch(e=>{if(!c.signal.aborted)setError(failure(e));});
    return ()=>c.abort();
  },[retry]);
  const model=data?.models[index];
  async function run(task:()=>Promise<void>){
    if(busy)return;
    setBusy(true);setError("");setMessage("");
    try{await task();}catch(e){setError(failure(e));}finally{setBusy(false);}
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
        setTest(undefined);setTest(await workspace<Test>("strategy-backtest",{name:model.name,params,config}));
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
        <div className="panel-head"><h2>选股与情绪过滤</h2>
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
            <label>买入时机<select name="entry"><option value="next_open">次日开盘</option><option value="signal_close">信号日收盘</option></select></label>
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
      {test && <section className="panel"><div className="panel-head"><h2>{test.title} · {test.config.start_date} — {test.config.end_date}</h2>
        <button disabled={busy||!test.token} onClick={()=>run(async()=>{
          const response=await workspace<{saved:boolean;runs:Run[]}>("strategy-save",{token:test.token});
          if(!response.saved)throw new TypeError();
          setData({...data,runs:response.runs});setTest({...test,token:""});setMessage("回测记录已保存。");
        })}>{test.token?"保存本次回测":"已保存"}</button></div>
        <div className="tool-body">
          <div className="tool-chips">{Object.entries({total_return_pct:"累计收益",annualized_return_pct:"年化收益",max_drawdown_pct:"最大回撤",win_rate:"胜率",
            avg_return_pct:"均幅",sharpe_ratio:"夏普",profit_factor:"盈亏比",trade_count:"成交笔数",final_equity:"期末权益"}).map(([key,label])=>
            <span key={key}>{label}　{key.endsWith("pct")?pct(test.metrics[key]):test.metrics[key]}</span>)}<span>跳过 {test.skipped} 个信号</span></div>
          <Chart label="收益与回撤" option={{legend:{},xAxis:{type:"category",data:test.curve.map(p=>p.trade_date)},yAxis:[{type:"value"},{type:"value"}],
            series:[{type:"line",name:"累计收益率 (%)",showSymbol:false,data:test.curve.map(p=>p.cum_return_pct),color:"#d94343"},
              {type:"line",name:"动态回撤 (%)",yAxisIndex:1,areaStyle:{opacity:0.12},showSymbol:false,data:test.curve.map(p=>p.drawdown_pct),color:"#00846a"}]}}/>
          <Results rows={test.rows}/>
        </div>
      </section>}
      {probe && <section className="panel"><div className="panel-head"><h2>{probe.day} · {probe.title}</h2></div>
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
      <section className="panel"><div className="panel-head"><h2>已保存回测 · 最近 20 条</h2></div>
        {!data.runs.length?<p className="tool-body muted">暂无保存记录。</p>:<div className="table-wrap"><table className="tool-table">
          <thead><tr>{["策略","区间","收益率","胜率","盈亏比","回撤","成交笔数","保存时间","参数"].map(s=><th key={s}>{s}</th>)}</tr></thead>
          <tbody>{data.runs.map((r,i)=><tr key={i}><td>{r.strategy_name}</td><td>{r.start_date} — {r.end_date}</td>
            <td>{pct(r.total_return_pct)}</td><td>{pct(r.win_rate)}</td><td>{r.profit_factor}</td><td>{pct(r.max_drawdown_pct)}</td>
            <td>{r.trade_count}</td><td>{r.created_at}</td><td>{r.params_json}</td></tr>)}</tbody></table></div>}
      </section>
    </>}
  </div>;
}
