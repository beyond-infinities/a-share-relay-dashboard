import { ChartTitle } from "./ChartTitle";
import { useEffect, useState } from "react";
import { workspace, failure } from "../api/workspace";

type Member = { code: string; name: string };
type Theme = { code: string; name: string; updated: string; members: Member[]; revision: string };
type Preview = { code: string; name: string; previous: Theme | null; matched: Member[]; unmatched: string[]; revision: string };
type Library = { rows: Theme[]; stocks: boolean };
function Members({ list }: { list: Member[] }) {
  return <div className="tool-chips">{list.map(m => <span key={m.code}>{m.name} {m.code}</span>)}</div>;
}

export default function ThemeLibrary() {
  const [library, setLibrary] = useState<Library>();
  const [name, setName] = useState(""), [text, setText] = useState("");
  const [preview, setPreview] = useState<Preview>();
  const [busy, setBusy] = useState(false), [message, setMessage] = useState("");
  const [error, setError] = useState(""), [reload, setReload] = useState(0);
  useEffect(() => {
    const controller = new AbortController();
    workspace<Library>("themes", undefined, controller.signal).then(data => {
      if (!controller.signal.aborted) setLibrary(data);
    }).catch(e => { if (!controller.signal.aborted) setError(failure(e)); });
    return () => controller.abort();
  }, [reload]);

  function refresh() {
    setLibrary(undefined); setPreview(undefined); setError(""); setReload(n => n + 1);
  }
  async function run(action: string, theme?: Theme) {
    if (busy || !library) return;
    if (theme && !window.confirm("确认删除「" + theme.name + "」及其 " + theme.members.length + " 条成分关系？")) return;
    setBusy(true); setMessage(""); setError("");
    try {
      if (action === "theme-preview") {
        setPreview(await workspace<Preview>(action, { name, text }));
        return;
      }
      const args = theme ? { code: theme.code, revision: theme.revision } : { name, text, revision: preview?.revision };
      const result = await workspace<{ code: string; job: string | null }>(action, args);
      if (result.code !== (theme || preview)?.code || !(result.job === null || typeof result.job === "string")) throw new TypeError();
      setMessage((theme ? "已删除「" + theme.name : "已保存「" + name.trim()) + "」。" +
        (result.job ? "近 60 日波段重算已提交。" : "波段重算未入队，请检查后台任务。"));
      refresh();
    } catch (e) { setError(failure(e)); setPreview(undefined); }
    finally { setBusy(false); }
  }
  const removed = preview?.previous?.members.filter(m => !preview.matched.some(x => x.code === m.code)) || [];

  return <div className="tools">
    {message && <div className="notice" role="status">{message}</div>}
    {error && <div role="alert" className="notice">{error}</div>}
    <div className="tool-pair">
      <section className="panel">
        <div className="panel-head"><ChartTitle chart="importer" /><small>使用本地股票代码表</small></div>
        <div className="tool-body">
          <label>题材名称<input value={name} disabled={busy} placeholder="输入题材名称" onChange={e => {
            setName(e.target.value); setPreview(undefined);
          }} /></label>
          <label>成分股<textarea rows={7} value={text} disabled={busy}
            placeholder="粘贴股票简称或六位代码，用空格、逗号、顿号或换行分隔" onChange={e => {
              setText(e.target.value); setPreview(undefined);
            }} /></label>
          <small>同名保存会替换成分股。个股可以属于多个题材，F10 同步保留精选题材。</small>
          {!preview && <button className="primary" disabled={busy || !library?.stocks || !text.trim() || !name.trim()}
            onClick={() => run("theme-preview")}>核对成分股</button>}
          {preview && <>
            <strong>{preview.name} · 匹配 {preview.matched.length} 只</strong>
            <Members list={preview.matched} />
            {!!preview.unmatched.length && <p className="amber">未匹配，保存时跳过　{preview.unmatched.join("、")}</p>}
            {!!removed.length && <><p className="amber">本次将移除 {removed.length} 只</p><Members list={removed} /></>}
            <button disabled={busy || !preview.matched.length} className="primary" onClick={() => run("theme-save")}>
              {preview.previous ? "确认替换成分并重算波段" : "保存题材并重算波段"}</button>
          </>}
        </div>
      </section>
      <section className="panel">
        <div className="panel-head"><ChartTitle chart="collection"><span className="tag">{library?.rows.length ?? "…"}</span></ChartTitle>
          <button onClick={() => { refresh(); setMessage(""); }} disabled={busy}>刷新清单</button></div>
        {!library?.stocks && library && <p className="tool-body amber">本地股票代码表为空。<a className="accent" href="#sync">前往数据同步，查看极速上手包</a></p>}
        {library?.stocks && !library.rows.length && <p className="tool-body muted">暂无精选题材，可粘贴首组股票。</p>}
        {library?.rows.map(row => <article className="tool-body" key={row.code}>
          <div className="tool-row"><strong>{row.name}　<span className="tag">{row.members.length} 只</span></strong>
            <button disabled={busy} onClick={() => {
              setName(row.name); setText(row.members.map(m => m.code).join(" ")); setPreview(undefined); setMessage(""); setError("");
            }}>编辑</button>
            <button className="up" disabled={busy} onClick={() => run("theme-delete", row)}>删除</button>
          </div>
          <small>{row.code} · {row.updated}</small>
          <Members list={row.members} />
        </article>)}
      </section>
    </div>
  </div>;
}
