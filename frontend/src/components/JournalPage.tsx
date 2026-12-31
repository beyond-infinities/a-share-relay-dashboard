import { ChartTitle } from "./ChartTitle";
import { useEffect, useState, type Dispatch, type SetStateAction } from "react";
import { fetchJournal, Rejected, saveNote, type Journal } from "../api/journal";
import JournalReview, { CopyText } from "./JournalReview";
import PlanPanel from "./PlanPanel";
import { PositionReview } from "./PositionReview";
import "./journal.css";

type Edit = { text: string; revision: string; saving?: boolean; error?: string };
export type NoteEdits = Record<string, Edit | undefined>;
type Props = { date: string; edit?: Edit; setEdits: Dispatch<SetStateAction<NoteEdits>> };

function Brief({ text }: { text: string }) {
  if (!text) return <p className="amber journal-body">简报数据待核，暂时无法生成。</p>;
  const lines = text.split("\n").slice(1).filter(Boolean);
  return <div className="journal-body brief-lines">
    {lines.map((line, i) => {
      const parts = /^- \*\*(.+?)\*\*: (.*)$/.exec(line);
      const value = parts ? parts[2] : line.replace(/^- /, "");
      return <div key={i} className={parts ? "brief-row" : "brief-promotion"}>
        {parts && <span>{parts[1]}</span>}
        <div>{value.split("**").map((part, j) => j % 2 ? <strong key={j}>{part}</strong> : part)}</div>
      </div>;
    })}
    <details><summary>查看 Markdown 原文</summary>
      <textarea aria-label="简报原文" readOnly rows={8} value={text} onFocus={e => e.target.select()} />
    </details>
  </div>;
}

export default function JournalPage({ date, edit, setEdits }: Props) {
  const [packet, setPacket] = useState<Journal>();
  const [error, setError] = useState(false);
  const [reload, setReload] = useState(0);
  const [saved, setSaved] = useState(false);
  // Returning mid-save must not resurrect the pre-commit snapshot.
  const waiting = !!edit?.saving && !packet;
  useEffect(() => {
    if (waiting) return;
    const controller = new AbortController();
    setError(false);
    fetchJournal(date, controller.signal).then(row => {
      if (controller.signal.aborted) return;
      setPacket(row);
      // Another window (or a save with a lost receipt) may have stored
      // exactly this text. Never rebase a different draft on a newer revision.
      setEdits(previous => {
        const local = previous[date];
        return local && !local.saving && local.text === row.note ? { ...previous, [date]: undefined } : previous;
      });
    }).catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [date, waiting, reload, setEdits]);

  if (!packet) return <div className="notice" role="status">
    {error ? <>无法读取当日简报和笔记，请核对本地服务和所选日。
      <button onClick={() => setReload(n => n + 1)}>重新读取</button></> :
      waiting ? "正在等待当日笔记保存结果…" : "正在读取当日简报与笔记…"}
  </div>;

  const data = packet;
  const text = edit?.text ?? data.note;
  const conflict = edit && edit.revision !== data.revision && text !== data.note;
  const dirty = text !== data.note;
  const change = (value: string, revision = conflict ? edit.revision : data.revision) => {
    setSaved(false);
    setEdits(previous => ({ ...previous, [date]: value === data.note && !edit?.saving ? undefined :
      { text: value, revision, saving: edit?.saving } }));
  };

  async function save() {
    if (!edit || !dirty || conflict || edit.saving) return;
    setSaved(false);
    setEdits(previous => ({ ...previous, [date]: { ...edit, saving: true, error: "" } }));
    try {
      const revision = await saveNote(date, text, edit.revision);
      setPacket({ ...data, note: text, revision });
      setSaved(true);
      setEdits(previous => {
        const latest = previous[date]?.text ?? text;
        return { ...previous, [date]: latest === text ? undefined : { text: latest, revision } };
      });
    } catch (err) {
      const stale = err instanceof Rejected && err.status === 409;
      const message = stale ? "笔记已在其他窗口更新，请对照后再保存。" : "未能确认保存结果，请刷新核对。草稿仍在本页。";
      setEdits(previous => ({ ...previous, [date]: {
        text: previous[date]?.text ?? text, revision: edit.revision, error: message,
      } }));
      if (stale) {
        setPacket(undefined);
        setReload(n => n + 1);
      }
    }
  }

  return <div className="journal">
    <div className="journal-grid">
      <section className="panel">
        <div className="panel-head"><ChartTitle chart="brief" />
          {data.brief && <CopyText label="复制简报" text={data.brief} />}</div>
        <Brief text={data.brief} />
      </section>
      <section className="panel note-panel">
        <div className="panel-head"><ChartTitle chart="notes" htmlFor="personal-note" />
          <span className="muted">仅保存在本机</span></div>
        <div className="journal-body note-editor">
          {conflict && <div className="journal-conflict" role="alert">
            <strong>其他窗口已更新笔记。请先对照本地原文，合并要保留的内容。</strong>
            <p>{data.note || "（空笔记）"}</p>
            <button onClick={() => change(text, data.revision)}>已对照，继续编辑</button>
          </div>}
          <textarea id="personal-note" value={text} onChange={e => change(e.target.value)}
            placeholder={"今日主线、龙头强弱与分歧…\n\n明日备选、仓位和预案…"} spellCheck={false} autoComplete="off" />
          <div className="journal-actions">
            <span role="status" className={edit?.error || dirty ? "amber" : "muted"}>
              {edit?.saving ? "正在保存…" : conflict ? "本页草稿已保留" : edit?.error ||
                (dirty ? "未保存 · 切日保留，关闭或重载网页会丢失" : saved ? date + " 笔记已保存" : "编辑后请手动保存")}
            </span>
            <button className="primary" disabled={!dirty || !!edit?.saving || conflict} onClick={save}>保存复盘笔记</button>
          </div>
        </div>
      </section>
    </div>
    <JournalReview date={date} />
    <PlanPanel date={date} />
    <PositionReview date={date} />
  </div>;
}
