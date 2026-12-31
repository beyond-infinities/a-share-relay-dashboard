import { ChartTitle } from "./ChartTitle";
import { useEffect, useState } from "react";
import { failure, workspace } from "../api/workspace";
import "./HandbookPage.css";

type Entry = {
  id: string; title: string; category: string; scope: string; reason: string;
  example: string; limit: string; adoption: string; evidence: string;
  source: string; revision: string;
};
type Handbook = {
  status: "ready" | "missing" | "invalid";
  categories: string[]; entries: Entry[]; pending: string[];
};

function Reading({ entry }: { entry: Entry }) {
  return <details className="handbook-entry">
    <summary>
      <span className="handbook-id">{entry.id}</span>
      <strong>{entry.title}</strong>
      <span className="handbook-tags">
        <span data-adoption={entry.adoption}>{entry.adoption}</span>
        <span>{entry.evidence}</span>
      </span>
    </summary>
    <div className="handbook-reading">
      <dl>
        <dt>适用情境</dt><dd>{entry.scope || "适用范围待核"}</dd>
        <dt>为什么</dt><dd>{entry.reason || "暂无说明"}</dd>
        <dt>例证</dt><dd>{entry.example || "尚缺例证"}</dd>
        <dt>反例或边界</dt><dd>{entry.limit || "失效条件待核"}</dd>
      </dl>
      <div className="handbook-source">出处　{entry.source}　·　{entry.revision ? "修订于 " + entry.revision : "修订日期待核"}</div>
    </div>
  </details>;
}

export default function HandbookPage() {
  const [book, setBook] = useState<Handbook>();
  const [category, choose] = useState("");
  const [error, report] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    workspace<Handbook>("handbook", undefined, controller.signal)
      .then(data => { if (!controller.signal.aborted) setBook(data); })
      .catch(e => { if (!controller.signal.aborted) report(failure(e)); });
    return () => controller.abort();
  }, []);

  if (!book) return <div className="notice" role="status">{error || "正在读取本机守则…"}</div>;
  if (book.status !== "ready") return <div className="notice" role="status">
    {book.status === "invalid" ? "本机阅读索引格式有误，请核对条目和编号。" : "未找到可读的本机守则索引，暂时没有条目可展示。"}
  </div>;

  const visible = book.entries.filter(entry => !category || entry.category === category);
  return <div className="handbook">
    <aside aria-label="守则分类">
      {["", ...book.categories].map(name => <button key={name} aria-pressed={category === name}
          onClick={() => choose(name)}>
        {name || "全部条目"}
        <span>{book.entries.filter(entry => !name || entry.category === name).length}</span>
      </button>)}
    </aside>
    <section aria-label="守则条目">
      <div className="handbook-heading">
        <ChartTitle chart="rules" zoom={false}><small>{category || "全部条目"} · {visible.length} 条 · 本机只读</small></ChartTitle>
        <p>展开查看情境、例证和出处。第一个标签表示采纳状态，第二个表示证据情况。研究结论不会自动成为纪律。</p>
      </div>
      {book.pending.length > 0 && <div className="notice" role="status">
        这些条目的原文缺失或有变动，已暂缓展示，需重新核对。{book.pending.join("、")}
      </div>}
      {!visible.length && <p className="notice">本类暂无可核对的条目。</p>}
      {book.categories.map(name => {
        const group = visible.filter(entry => entry.category === name);
        return group.length > 0 && <section key={name} className="handbook-group">
          {!category && <h3>{name}</h3>}
          {group.map(entry => <Reading entry={entry} key={entry.id} />)}
        </section>;
      })}
    </section>
  </div>;
}
