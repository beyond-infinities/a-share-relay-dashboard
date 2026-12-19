import { useState, useEffect } from "react";
import { fetchStudy, type Mode, type Study } from "../api/study";
import { fixed } from "../format";

const states = {
  unverified: "无法核实当日盘后留存时间或涨停池总数，历史重抓不能代替当时记录。",
  missing: "当日没有涨停样本。",
  changed: "期间有新日期入库，请重新选择口径并核对日期。",
  unavailable: "归因或股池暂不可读。",
};

function Comparison({ data }: { data: Study }) {
  const paired = data.mode === "paired";
  const partner = new Map(data.pairs.flatMap(([a, b]) => [[a, b] as const, [b, a] as const]));
  const rows = paired ? data.rows.filter(r => partner.has(r.code)) : data.rows;
  return <>
    <p>当日涨停 {data.rows.length} 家 · 归因缺证 {data.missing} 家
      {paired && <> · 已配对 {data.pairs.length} 组 · 未配对 {data.rows.length - rows.length} 家</>}</p>
    {paired && <p className="muted">同板位内按多题材股流通市值升序，就近匹配单题材股，不重复使用。次日换手仅作关注度代理，每项指标只比较双方都有证据的配对。</p>}
    {data.target && !!rows.length && <div className="table-wrap"><table>
      <thead><tr><th>分组</th><th>样本</th><th>晋级 / 可核</th><th>晋级率</th>
        {paired && <><th>平均换手</th><th>换手可核</th></>}</tr></thead>
      <tbody>{data.groups.map(g => <tr key={g.label}><td>{g.label}</td><td>{g.count}</td>
        <td>{g.known ? g.promoted + " / " + g.known : "待核"}</td>
        <td>{g.known ? fixed(g.promoted / g.known * 100, "%") : "待核"}</td>
        {paired && <><td>{fixed(g.turnover, "%")}</td><td>{g.measured}</td></>}</tr>)}</tbody>
    </table></div>}
    {rows.length > 0 && <div className="table-wrap"><table>
      <thead><tr><th>代码</th><th>板位</th><th>流通市值（亿）</th><th>组数</th><th>题材与其他支撑股</th>
        {paired && <th>对照</th>}{data.target && <th>次日晋级</th>}{paired && data.target && <th>次日换手</th>}</tr></thead>
      <tbody>{rows.map(r => <tr key={r.code}><td>{r.code}</td><td>{r.tier ?? "待核"}</td>
        <td>{fixed(r.size ? r.size / 1e8 : null)}</td><td>{r.count ?? "待核"}</td>
        <td>{r.support.map(s => s.labels.join(" / ") + " · " + s.peers.join("、")).join(" ｜ ") || "—"}</td>
        {paired && <td>{partner.get(r.code)}</td>}
        {data.target && <td>{r.promoted == null ? "待核" : r.promoted ? "是" : "否"}</td>}
        {paired && data.target && <td>{fixed(r.turnover, "%")}</td>}</tr>)}</tbody>
    </table></div>}
  </>;
}

export default function TopicStudy({ date }: { date: string }) {
  const [query, select] = useState<{ mode: Mode; target: string }>();
  const [data, set] = useState<Study>();
  const [failed, fail] = useState(false);
  useEffect(() => {
    if (!query) return;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 15000);
    let active = true;
    fetchStudy(date, query.mode, query.target, controller.signal)
      .then(value => { if (active) set(value); }).catch(() => { if (active) fail(true); })
      .finally(() => clearTimeout(timeout));
    return () => { active = false; clearTimeout(timeout); controller.abort(); };
  }, [query, date]);
  function run(mode: Mode, target = "") {
    set(undefined);
    fail(false);
    select({ mode, target });
  }
  return <details className="notice">
    <summary>多热点研究 · 手动选择比较口径</summary>
    <p className="muted">仅看当日盘后留证的涨停归因。剔除自身，至少有一家其他涨停股支撑才计入，支撑股集合相同的题材合并。只描述可核样本，缺证可能低估组数。不会改变评分或选股。</p>
    <div className="controls">
      <button aria-pressed={query?.mode === "groups"} onClick={() => run("groups")}>分板位查看</button>
      <button aria-pressed={query?.mode === "paired"} onClick={() => run("paired")}>按流通市值配对</button>
    </div>
    {failed ? <p role="alert">读取失败，请重新选择。</p> : query && !data && <p>正在核对当日归因…</p>}
    {data?.status === "ready" && data.missing === data.rows.length && <p role="status" className="amber">
      当日 {data.missing} 家涨停股均缺少符合时点要求的归因，暂时无法比较。
      请核对当日来源、取证和入库时间。盘后补录或事后纠正可以在梯队中查看，无法据此还原当时的题材组合。
    </p>}
    {data?.status === "ready" && data.missing < data.rows.length && <>
      {data.next ? <p><label><input type="checkbox" checked={!!data.target}
        onChange={e => run(data.mode, e.target.checked ? data.next : "")}/>
        我已核实 {data.next} 是下一交易日，查看次日结果</label></p> :
        <p>暂无下一入库日，次日表现待核。</p>}
      <Comparison data={data}/>
    </>}
    {data && data.status !== "ready" && <p>{states[data.status]}</p>}
  </details>;
}
