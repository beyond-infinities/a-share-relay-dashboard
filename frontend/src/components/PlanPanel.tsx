import { ChartTitle } from "./ChartTitle";
import { useEffect, useState } from "react";
import { assumptions, observations, loadPlans, savePlan } from "../api/plans";
import type { Book, Entry, Fields, Plans } from "../api/plans";
import "./plans.css";

import { updateDraft, useDrafts, useSaveCounter, type Draft } from "./planDrafts";

function Editor({ date, book, id }: { date: string; book: Book; id?: string }) {
  const key = [date, book.date, id ?? "new"].join("-");
  const drafts = useDrafts();
  const [confirmed, confirmNext] = useState(false);
  const draft = drafts.get(key);
  const labels: Fields = id ? observations : assumptions;
  const fields: Fields = draft?.fields ?? (id ? {} : { action: "空仓" });
  const conflict = !!draft && draft.revision !== book.revision;

  const update = (next?: Draft) => updateDraft(key, next);
  async function submit() {
    if (!draft || draft.busy || draft.error || conflict || (id && !confirmed)) return;
    const values = { ...fields };
    Object.keys(labels).forEach(k => { values[k] = (fields[k] || "").trim(); });
    update({ ...draft, busy: true });
    try {
      await savePlan(date, book.date, draft.revision, values, id);
      updateDraft(key, undefined, date);
      confirmNext(false);
    } catch {
      update({ ...draft, error: true });
    }
  }
  const change = (name: string, value: string) => update({
    revision: draft?.revision ?? book.revision, fields: { ...fields, [name]: value }, error: draft?.error,
  });
  return <form onSubmit={event => { event.preventDefault(); void submit(); }}>
    <fieldset disabled={draft?.busy}>
      {!id && <label>计划动作<select value={fields.action} onChange={e => change("action", e.target.value)}>
        {["空仓", "买入", "卖出"].map(a => <option key={a}>{a}</option>)}</select></label>}
      <div className="plan-fields">{Object.entries(labels).map(([name, label]) => <label key={name}>{label}
        <textarea required={!id} maxLength={2000} rows={2} value={fields[name] ?? ""}
          placeholder={id ? "缺证留空，标为待核" : "必填"} onChange={e => change(name, e.target.value)}/>
      </label>)}</div>
      {id && <label><input type="checkbox" checked={confirmed} onChange={e => confirmNext(e.target.checked)} />
        我已核实 {date} 是 {book.date} 的下一交易日</label>}
      {draft && (conflict || draft.error) && <div role="alert" className="amber">
        {conflict ? "版本已变，请对照已存记录。" : "未能确认保存结果，请重新读取核对。"}
        <button type="button" onClick={() => update({ fields, revision: book.revision })}>已对照，继续编辑</button>
      </div>}
      <button className="primary" disabled={!draft || conflict || !!draft.error || (id ?
        !confirmed || !Object.values(fields).some(v => v.trim()) : !Object.keys(labels).every(k => fields[k]?.trim()))}>
        {draft?.busy ? "正在保存…" : id ? "追加核对记录" : "保存一份预案"}</button>
      {draft && <button type="button" onClick={() => update()}>放弃本次编辑</button>}
      {draft && <span className="muted"> 未保存 · 仅在当前标签页暂存</span>}
    </fieldset>
  </form>;
}

function Evidence({ labels, values }: { labels: Fields; values: Fields }) {
  return <dl>{Object.entries(labels).map(([key, title]) =>
    <div key={key}><dt>{title}</dt><dd>{values[key] || "待核"}</dd></div>)}</dl>;
}

function Plan({ item, book }: { item: Entry; book: Book }) {
  const late = item.at.slice(0, 10).replace(/-/g, "") > book.date;
  return <>
    <strong>{item.plan.action} · {item.plan.subject}</strong>
    <div className="muted">{item.at} 记录{late && " · 跨日补记，事前性待核"}</div>
    <Evidence labels={assumptions} values={item.plan}/>
    {item.reviews.map((entry, index) => <div key={index}>
      <strong>{entry.day} 核对 · 第 {index + 1} 条</strong> <span className="muted">{entry.at}</span>
      {book.next !== entry.day && <div className="amber">入库日期已变化，原核对日待复核</div>}
      <Evidence labels={observations} values={entry.notes}/>
    </div>)}
  </>;
}

export default function PlanPanel({ date }: { date: string }) {
  const drafts = useDrafts();
  const saved = useSaveCounter(date);
  const [plans, set] = useState<Plans>();
  const [message, report] = useState("");
  const [version, reload] = useState(0);
  useEffect(() => {
    set(undefined);
    const controller = new AbortController();
    loadPlans(date, controller.signal).then(p => { if (!controller.signal.aborted) set(p); })
      .catch(() => { if (!controller.signal.aborted) report("预案暂不可读，原文件保留。"); });
    return () => controller.abort();
  }, [date, version, saved]);
  const previous = plans?.previous;
  const detached = [...drafts].filter(([key]) => {
    const [day, source, id] = key.split("-");
    return plans && date === day && id !== "new" &&
      (source !== previous?.date || !previous.items.some(item => item.id === id));
  });
  return <section className="panel plans">
    <div className="panel-head"><ChartTitle chart="plan" /><button onClick={() => { report(""); reload(v => v + 1); }}>重读预案</button></div>
    <div className="journal-body">
      {message && !plans && <p role="alert">{message}</p>}
      {saved > 0 && plans && <p role="status">本页已保存 {saved} 次，已读回最新记录。</p>}
      {detached.map(([key, draft]) => <article key={key}>
        <strong>日期或预案已变化 · 未提交的核对草稿</strong>
        <p>原核对日 / 预案日 / 编号　{key}</p>
        <Evidence labels={observations} values={draft.fields}/>
        <button disabled={draft.busy} onClick={() => updateDraft(key)}>放弃此草稿</button>
      </article>)}
      {!plans && !message && <p>正在读取预案…</p>}
      {previous && previous.items.length > 0 && <>
        <h3>回看 {previous.date} 的预案</h3>
        <p className="muted">上一入库日可能跨过缺失交易日。请先核对日期，再分别记录判断、机会、执行与结果。</p>
        {previous.items.map(item => <article key={item.id}>
          <Plan item={item} book={previous}/>
          <details><summary>按 {date} 核对</summary>
            <Editor date={date} book={previous} id={item.id}/>
          </details>
        </article>)}
      </>}
      {plans && <>
        <h3>{date} 收盘后 · 下一交易日</h3>
        <p className="muted">每份计划单独记录，保留原文和保存时间。不会自动采纳、评分或下单。</p>
        {plans.today.items.map(item => <article key={item.id}><Plan item={item} book={plans.today}/></article>)}
        <details><summary>新增预案</summary><Editor date={date} book={plans.today}/></details>
      </>}
    </div>
  </section>;
}
