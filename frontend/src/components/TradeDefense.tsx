import { useEffect, useLayoutEffect, useState } from "react";
import { failure, workspace } from "../api/workspace";
import "./TradeDefense.css";

type Answer = {source:string; text:string};
type Citation = {id:string; current:boolean};
type Rule = {id:string; title:string; scope:string; reason:string; category:string; example:string; limit:string;
  source:string; adoption:string; evidence:string; revision:string};
type Review = {
  id:number; index:number; revision:string; stamp:string; tag:string;
  rows:{day:string; time:string|null; side:string; quantity:number; price:number}[];
  history:{at:string; answers:Answer[]; citations:Citation[]}[];
  handbook:{entries:Rule[]; pending:string[]; status:string};
  examples:{code:string; day:string; pnl:number}[];
};
const questions = ["当时为什么做这笔交易？", "属于哪个事先认可的模式？", "当时有哪些支持或反对的证据？",
  "有何相似的成功或失败案例？", "这次经历值得修订哪条守则？"];
const prompts = ["决策时间、触发因素和原计划", "模式内临场选股，还是计划外交易？", "核对当时可见的事实和失效条件",
  "相似在哪里？还有什么差异？", "只记想法，不会自动修改守则"];
const sources = ["未答","同期记录","事后回忆","记不清"];

function related(rules:Rule[], terms:string) {
  const words:string[] = [];
  for (const token of terms.toLowerCase().matchAll(/(?=([\u4e00-\u9fff]{2}|[a-z]+\d+))/g))
    if (!words.includes(token[1])) words.push(token[1]);
  return rules.map(rule=>{
    const summary = [rule.id,rule.title,rule.scope,rule.reason].join(" ").toLowerCase();
    return {rule,hits:words.filter(w=>w && summary.includes(w))};
  }).filter(r=>r.hits.length).sort((a,b)=>b.hits.length-a.hits.length).slice(0,4);
}

export default function TradeDefense({id,revision,locked,track}:{
  id:number;revision:string;locked:boolean;track:(state:{dirty:boolean;saving:boolean})=>void;
}) {
  const [open,show]=useState(false), [index,pick]=useState(0), [reload,refresh]=useState(0);
  const [fills,setFills]=useState<Review["rows"]>([]);
  const [view,setView]=useState<Review>(), [answers,edit]=useState<Answer[]>([]), [refs,cite]=useState<string[]>([]);
  const [error,fail]=useState(""), [notice,note]=useState(""), [saving,save]=useState(false);
  const [dirty,change]=useState(false), [search,query]=useState("");
  useLayoutEffect(()=>{
    track({dirty:open&&dirty,saving});
    return ()=>track({dirty:false,saving:false});
  },[track,open,dirty,saving]);
  const load=(r:Review)=>{
    if(r.id!==id || r.revision!==revision || r.index!==index || !r.rows[index] || !r.stamp) throw new TypeError();
    const last=r.history[r.history.length-1];
    setView(r); setFills(r.rows); edit(last?.answers ?? questions.map(()=>({source:"未答",text:""})));
    cite(last?.citations.filter(c=>c.current).map(c=>c.id) || []); change(false); query("");
  };
  useEffect(()=>{
    if(!open)return;
    const c=new AbortController();
    setView(undefined); fail(""); note("");
    workspace<Review>("trade-defense",{id,revision,index},c.signal).then(r=>{if(!c.signal.aborted)load(r);})
      .catch(async e=>{
        if(c.signal.aborted)return;
        fail(failure(e));
        // A damaged answer file must not block navigation to other matched fills.
        try {
          const ledger=await workspace<{revision:string;execution:{state:string;rows:Review["rows"]}}>("trade-review",{id,revision},c.signal);
          if(!c.signal.aborted && ledger.revision===revision && ledger.execution.state==="matched")setFills(ledger.execution.rows);
        } catch { /* Keep the original interview error. */ }
      });
    return ()=>c.abort();
  },[open,id,revision,index,reload]);
  const submit=async()=>{
    if(!view || saving || locked)return;
    save(true); fail(""); note("");
    try{
      const data=await workspace<Review>("trade-defense-save",{id,revision,index,stamp:view.stamp,answers,citations:refs});
      const last=data.history[data.history.length-1];
      if(!last || last.answers.length!==5 || last.answers.some((a,i)=>a.source!==answers[i].source||a.text!==answers[i].text)
        || last.citations.length!==refs.length || last.citations.some(c=>!c.current || !refs.includes(c.id))) throw new TypeError();
      load(data); note("已核对本机存档 · 第 "+data.history.length+" 版");
    }catch(e){fail(failure(e));}finally{save(false);}
  };
  const leave=()=>{
    if(dirty && !window.confirm("这笔答辩未保存，放弃本次修改？"))return false;
    change(false);
    return true;
  };
  const rules=view?.handbook.entries || [];
  const automatic=related(rules,[view?.tag,...answers.slice(0,3).map(a=>a.text)].join(" "));
  const matches=search.trim()? rules.filter(r=>[r.title,r.id,r.category,r.scope].join(" ").toLowerCase()
    .includes(search.trim().toLowerCase())).slice(0,12):automatic.map(x=>x.rule);
  const displayed=[...new Set([...rules.filter(r=>refs.includes(r.id)),...matches])];
  const row=view?.rows[index], count=answers.filter(a=>a.source!=="未答").length;
  return <section className="defense">
    <div className="tool-row"><strong>逐笔答辩</strong><small>成交时间仅作定位 · 自述与当时证据分列</small>
      <button type="button" disabled={saving||locked} onClick={()=>{if(!open||leave())show(!open);}}>{open?"收起":"开始 / 续答"}</button></div>
    {open && error && <p role="alert">{error} <button disabled={saving||locked} onClick={()=>{if(leave())refresh(n=>n+1);}}>重新读取</button></p>}
    {open && !view && error && fills.length>1 && <select disabled={locked} aria-label="切换到其他成交" value={index} onChange={e=>pick(Number(e.target.value))}>
      {fills.map((r,i)=><option key={i} value={i}>第 {i+1} 笔 · {r.day} {r.time||"时间待核"}</option>)}
    </select>}
    {open && !view && !error && <p>正在核对成交归属…</p>}
    {open && view && row && <fieldset disabled={saving||locked}>
      <div className="tool-row"><select aria-label="选择答辩成交" value={index} onChange={e=>{if(leave()){setView(undefined);pick(Number(e.target.value));}}}>
        {view.rows.map((r,i)=><option key={i} value={i}>第 {i+1} 笔 · {r.day} {r.time||"时间待核"} · {r.side==="BUY"?"买":"卖"} {r.quantity} 股 × {r.price}</option>)}
      </select><small>{count}/5 已回应 · {view.history.length} 个版本</small></div>
      <div className="defense-grid"><div>{questions.map((q,i)=>{
        const a=answers[i];
        function update(source:string,text:string){
          edit(answers.map((item,j)=>j===i?{source,text}:item));change(true);note("");
        }
        return <div key={q} className="defense-q"><div className="tool-row"><strong>{i+1}. {q}</strong>
          <select value={a.source} aria-label={q+" 资料来源"} onChange={e=>{
            const s=e.target.value, reset=s==="记不清"||s==="未答";
            if(reset && a.text && !window.confirm("这会清空此题的本次文字，继续？"))return;
            update(s,reset?"":a.text);
          }}>{sources.map(s=><option key={s}>{s}</option>)}</select></div>
          {a.source!=="记不清" && <textarea aria-label={q} rows={2} maxLength={1200} placeholder={prompts[i]}
            value={a.text} onChange={e=>update(a.source==="未答"?"事后回忆":a.source,e.target.value)}/>}</div>;
      })}</div>
      <aside><h4>守则对照</h4><small>按当前策略标签和前三题的相同词组查找。仅供核对，不判定违规。最多引用 5 条。</small>
        <input aria-label="搜索守则" value={search} onChange={e=>query(e.target.value)} placeholder="搜编号、关键词、分类" />
        {!displayed.length && <p>{rules.length?"暂无匹配，可补充理由或搜索。":"本机守则缺失或待核，仍可答辩。"}</p>}
        {!!view.handbook.pending.length && <p>原文待复核，已排除 {view.handbook.pending.length} 条。</p>}
        {displayed.map(r=><div className="defense-rule" key={r.id}>
          <label><input type="checkbox" checked={refs.includes(r.id)} disabled={refs.length>=5&&!refs.includes(r.id)}
            onChange={e=>{cite(e.target.checked?[...refs,r.id]:refs.filter(k=>k!==r.id));change(true);note("");}}/>
            {r.id} · {r.title}</label>
          <small>{r.adoption} · {r.evidence} · {r.revision && r.revision.replace(/-/g,"")<row.day?"较早修订，仍需核实适用范围":"仅作今天对照"}</small>
          <details><summary>查看依据与反例</summary>
            {automatic.find(x=>x.rule===r) && <small>匹配词 · {automatic.find(x=>x.rule===r)?.hits.slice(0,4).join("、")}</small>}
            <p>{r.scope} {r.reason}</p><p>例证 · {r.example||"待补"}</p><p>边界 · {r.limit||"待核"}</p>
            <small>{r.source} · {r.revision||"修订日待核"}</small></details>
        </div>)}
        <h4>同标签历史 · {view.tag||"未标注"}</h4>
        <small>仅对照本回合前最近 20 个同标签已平仓回合，每种盈亏取最近可核一例。标签可能为事后补记。</small>
        {view.examples.map((e,i)=><p key={i}>{e.code} · {e.day} · 净盈亏 {e.pnl.toFixed(2)}</p>)}
        {!view.examples.length && <p>暂无可核案例</p>}
      </aside></div>
      <div className="tool-row"><button type="button" className="primary" disabled={!count||!dirty||answers.some(a=>["同期记录","事后回忆"].includes(a.source)&&!a.text.trim())} onClick={submit}>
        {saving?"正在保存…":"保存本笔答辩"}</button><small role="status">{notice || (dirty?"未保存，切换回合或离开前请先保存":"只保存到本机，保留原版本")}</small></div>
      {view.history.slice().reverse().map((v,i)=><details key={i}><summary>第 {view.history.length-i} 版 · {new Date(v.at).toLocaleString()}
        {v.citations.some(c=>!c.current)?" · 引用有变，需复核":""}</summary>
        {v.answers.map((a,j)=><p key={j}>{j+1}. {a.source}　{a.text}</p>)}
        <small>{v.citations.map(c=>c.id+(c.current?"":"（待核）")).join("、")}</small></details>)}
    </fieldset>}
  </section>;
}
