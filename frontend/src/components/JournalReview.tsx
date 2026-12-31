import { ChartTitle } from "./ChartTitle";
import { useEffect, useState } from "react";
import { fetchReview, refreshDraft, type Discussion, type Draft, type Question, type Review } from "../api/journal";

export function CopyText({ text, label }: { text: string; label: string }) {
  const [result, setResult] = useState("");
  useEffect(() => {
    if (!result) return;
    const timer = window.setTimeout(() => setResult(""), 2400);
    return () => window.clearTimeout(timer);
  }, [result]);
  async function copy() {
    try {
      await navigator.clipboard.writeText(text);
      setResult("已复制");
    } catch { setResult("复制失败"); }
  }
  return <button className="accent" onClick={copy} aria-live="polite">{result || label}</button>;
}

function progress(q: Question) {
  return q.disposition || (!q.minutes.length ? "待讨论" : q.pending ? "已讨论 · 证据待核" : "已讨论");
}

function DiscussionPanel({ date, discussion: d, sections }: {
  date: string; discussion: Discussion; sections: Review["report"]["sections"];
}) {
  const [choice, setChoice] = useState("");
  const questions = d.questions;
  const current = questions.find(q => q.id === d.current);
  const chosen = questions.find(q => q.id === choice) || current || questions.find(q => q.id === d.next_question) || questions[0];
  const title = (q: Question) => sections.find(s => s.key === q.section)?.title;
  const thread = chosen ? chosen.thread : d.thread;
  const done = questions.filter(q => q.minutes.length || q.disposition).length;
  const prompt = [
    `请在源码主工作树中用 $relay-discussion 接续 ${date} 的复盘。`,
    chosen ? `章节 ${chosen.section}，题号 ${chosen.id}。` : "请先读取当日清单。",
    `原稿指纹 ${d.revision}`,
    "此消息仅用于定位。请先核对目标数据目录、原稿和最新讨论。目标不明、版本不符或没有当日保存授权时保持只读。",
  ].join("\n");

  return <aside className="journal-discussion">
    <h3>逐题讨论 <span className="tag">已归位或讨论 {done}/{questions.length}</span></h3>
    <p>{d.source}</p>
    {!d.checked && <small>缺少记录不能确认没有交易，成交时间也不能确定决策时点。</small>}
    {current && <p>当前题　{current.id} · {current.title}</p>}
    {d.next_question && <p>下一步　继续处理 {d.next_question}</p>}
    {!d.stage_end ? <small>尚未收尾，完成当前题后请检查遗漏。</small> :
      d.stage_end.can_switch ? <p>本轮无遗漏，可以考虑换会话。</p> :
      <p className="amber">尚未归位　{d.stage_end.omissions.join("、")}，暂不建议换会话。</p>}
    {chosen ? <select aria-label="按重要程度选择讨论题" value={chosen.id} onChange={e => setChoice(e.target.value)}>
      {questions.map(q => <option key={q.id} value={q.id}>{title(q)} · {q.id} · {progress(q)}　{q.title}</option>)}
    </select> : <p>当前清单为空，接续语仅定位当日原稿。</p>}
    <div className="journal-actions">
      <CopyText key={prompt} text={prompt} label="复制接续语" />
      {thread && <a className="accent" href={"codex://threads/" + thread}>在 Codex 打开复盘会话 ↗</a>}
    </div>
    <small>请手动粘贴接续语。原会话无法打开时，在源码主工作树中新开复盘会话。
      复制或打开会话不会授权写入。</small>
    <details><summary>查看接续语</summary><p>{prompt}</p></details>
    <div className="journal-decisions">
      {d.decisions.map(item => <div key={item.title}>
        <div className="journal-actions">{item.title}<span className={item.entries.length ? "accent" : "muted"}>
          {item.entries.length ? "已确认" : "未确认"}</span></div>
        {item.entries.map((entry, i) => <p key={i}>{entry}</p>)}
      </div>)}
    </div>
  </aside>;
}

function Report({ date, data }: { date: string; data: Review }) {
  const { report, discussion } = data;
  if (report.status !== "ready") return <p className="journal-body muted">{report.status === "missing"
    ? "当前数据目录中没有当日原稿。仍可编辑笔记或生成本地五段草稿。"
    : report.status === "date_mismatch" ? "原稿日期与所选日不符，已隐藏内容。" : "原稿格式异常或无法读取，已隐藏内容。"}</p>;
  return <div className="journal-body report-grid">
    <div>{report.sections.map((s, i) => <article key={s.key}>
      <h3><span>{i + 1}</span>{s.title}</h3>
      <p>{s.body}</p>
      {discussion.status === "ready" && discussion.questions.filter(q => q.section === s.key).map(q =>
        <div className="journal-minute" key={q.id}>
          <strong>{q.id} · {progress(q)}　{q.title}</strong>
          {q.minutes.map((m, index) => <div key={index}>
            <p>纪要 {index + 1}{m.pending && " · 待核"}　{m.summary}</p>
            {m.disagreement && <p>分歧　{m.disagreement}</p>}
          </div>)}
          {q.disposition_reason && <p>去处　{q.disposition_reason}</p>}
        </div>)}
    </article>)}</div>
    {discussion.status === "ready" ?
      <DiscussionPanel key={discussion.revision} date={date} discussion={discussion} sections={report.sections} /> :
      <p className="muted">{discussion.status === "missing" ? "当日暂无复盘讨论。" : "讨论与原稿不匹配或无法读取，已隐藏纪要。"}</p>}
  </div>;
}

function DraftPanel({ date, draft, reload }: { date: string; draft: Draft; reload: () => void }) {
  const [busy, setBusy] = useState(false);
  const [selection, select] = useState("");
  const [approval, setApproval] = useState<{ code: string; revision: string; token: string }>();
  const [receipt, setReceipt] = useState<{ revision?: string; message?: string }>();
  const ready = draft.status === "ready";
  const code = ready && (draft.codes.includes(selection) ? selection : draft.codes[0]);
  const token = approval && approval.code === code && approval.revision === draft.revision ? approval.token : "";
  const invalid = !ready && draft.status !== "missing";

  async function submit(intraday: boolean) {
    if (busy || invalid || (intraday && !code)) return;
    setBusy(true);
    setReceipt(undefined);
    setApproval(undefined);
    try {
      const result = await refreshDraft(date, intraday && code ? { code, revision: draft.revision, approval: token } : undefined);
      if (result.prompt && code) setApproval({ code, revision: draft.revision, token: result.prompt });
      else {
        setReceipt(result);
        reload();
      }
    } catch {
      setReceipt({ message: "未能确认结果，请重新读取草稿并核对分时记录。不会自动重试。" });
      reload();
    } finally { setBusy(false); }
  }

  return <section className="panel">
    <div className="panel-head"><ChartTitle chart="draft"><span className="tag">独立草稿</span></ChartTitle>
      <button disabled={busy || invalid} onClick={() => submit(false)}>生成 / 刷新本地五段草稿</button></div>
    <div className="journal-body">
      <p className="muted">仅手动生成，不覆盖原稿、讨论或笔记。{ready && "生成于 " + draft.generated_at}</p>
      <p role="status" className="accent">{busy ? "正在处理…" :
        receipt && (!receipt.revision || receipt.revision === draft.revision) ? receipt.message : ""}</p>
      {invalid && <p className="amber">草稿无效或无法读取，已保留原文件。请检查格式或目录权限。</p>}
      {ready && <>
        {draft.warnings.map((warning, i) => <p key={i} className="amber">{warning}</p>)}
        {code && <div className="journal-intraday">
          <label>按需核对分时 <select disabled={busy} value={code} onChange={e => {
            select(e.target.value); setApproval(undefined); setReceipt(undefined);
          }}>{draft.codes.map(c => <option key={c} value={c}>{c}</option>)}</select></label>
          <button disabled={busy} onClick={() => submit(true)}>{token ? "批准本次超额补取 " + code : "联网补取 " + code + " 分时"}</button>
          {token && <strong className="amber">{date} 已累计请求 10 只。再补 {code} 将超出范围，仅本次批准后联网。</strong>}
        </div>}
        {draft.sections.map((s, i) => <article key={s.key}><h3><span>{i + 1}</span>{s.title} · 草稿</h3><p>{s.body}</p></article>)}
      </>}
    </div>
  </section>;
}

export default function JournalReview({ date }: { date: string }) {
  const [review, setReview] = useState<Review>();
  const [collapsed, setCollapsed] = useState(false);
  const [error, setError] = useState(false);
  const [nonce, setNonce] = useState(0);
  const reload = () => setNonce(n => n + 1);
  useEffect(() => {
    const controller = new AbortController();
    let timer: number;
    async function read() {
      try {
        const result = await fetchReview(date, controller.signal);
        if (!controller.signal.aborted) { setReview(result); setError(false); }
      } catch {
        if (!controller.signal.aborted) { setReview(undefined); setError(true); }
      } finally {
        if (!controller.signal.aborted) timer = window.setTimeout(read, 3000);
      }
    }
    read();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [date, nonce]);
  return <>
    <section className="panel">
      <div className="panel-head"><ChartTitle chart="report"><span className="tag">只读</span></ChartTitle>
        <div className="controls"><span className="muted">每 3 秒刷新</span>
          <button onClick={reload}>重新读取报告</button>
          {review?.report.status === "ready" && <button aria-expanded={!collapsed} onClick={() => setCollapsed(!collapsed)}>
            {collapsed ? "展开报告" : "收起报告"}</button>}
        </div></div>
      <p className="journal-scope">轻量版可查看已有原稿与纪要。仅获授权的源码复盘会话能自动保存纪要。
        两版默认使用不同的数据目录，记录不会自动互传。</p>
      {review ? <div hidden={collapsed && review.report.status === "ready"}><Report date={date} data={review} /></div> :
        <p className="journal-body muted">{error ? "报告与草稿暂时无法读取，请检查服务是否使用本机配置的双库。" : "正在读取当日复盘…"}</p>}
    </section>
    {review && <DraftPanel date={date} draft={review.draft} reload={reload} />}
  </>;
}
