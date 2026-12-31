import { ChartTitle } from "./ChartTitle";
import { chartLink, titles } from "./catalog";
import { useEffect, useState } from "react";
import { fetchRotation } from "../api/client";
import { fixed } from "../format";
import type { OpenStock, RotationPayload, RotationSet } from "../types";
import { Labels, StockButton } from "./RelayLadderTable";
import Chart from "./Chart";
import TopicStudy from "./TopicStudy";
import "./rotation.css";

function Ranking({ groups }: { groups: RotationSet["groups"] }) {
  const rows = groups.slice(0, 15);
  const option = {
    grid: { top: 6, bottom: 25, left: 108, right: 36 },
    xAxis: { type: "value", minInterval: 1, splitLine: { lineStyle: { color: "#edf1f7" } } },
    yAxis: { type: "category", inverse: true, data: rows.map(r => r.name),
      axisTick: { show: false }, axisLine: { show: false },
      axisLabel: { width: 96, overflow: "truncate", interval: 0, color: "#32496c" } },
    series: [
      { name: "连板", type: "bar", stack: "涨停", barMaxWidth: 14, itemStyle: { color: "#db5152" },
        data: rows.map(r => r.boards) },
      { name: "首板", type: "bar", stack: "涨停", barMaxWidth: 14, itemStyle: { color: "#ffbb6a" },
        data: rows.map(r => r.count - r.boards),
        label: { show: true, position: "right", formatter: (p: {dataIndex: number}) => rows[p.dataIndex].count } },
    ],
  };
  return <section className="panel rank-panel">
    <div className="panel-head"><ChartTitle chart="ranking" />
      <div className="legend"><span style={{color:"#c63c42"}}>连板</span><span style={{color:"#b2660f"}}>首板</span></div>
    </div>
    <Chart label="涨停数量排名，最多十五组" option={option} />
  </section>;
}

function Heatmap({ view }: { view: RotationSet }) {
  const max = Math.max(1, ...view.heat.flatMap(row => row.values));
  return <section className="panel rotation-heat">
    <div className="panel-head"><ChartTitle chart="continuity" /><small>近 {view.dates.length} 日 · 单位为家</small></div>
    {view.dates.length < 2 ? <div className="empty">至少需要两个有数据的日期才能对比。</div> :
      !view.heat.length ? <div className="empty">所示日期内各组涨停数均为零。</div> :
      <div className="table-wrap"><table aria-label="涨停持续性热力图">
        <thead><tr><th>累计前 15</th>{view.dates.map(d => <th key={d}>{d.slice(4, 6)}/{d.slice(6)}</th>)}</tr></thead>
        <tbody>{view.heat.map(row => <tr key={row.name}>
          <td title={row.name}>{row.name}</td>
          {row.values.map((n, i) => <td key={view.dates[i]} title={row.name + " · " + view.dates[i] + " · " + n + " 家"}
            style={{backgroundColor: n ? `rgba(179, 24, 48, ${0.06 + 0.94 * n / max})` : "#f4f7fb",
              color: n / max >= 0.72 ? "#fff" : n ? "#2f1017" : "#607089"}}>{n}</td>)}
        </tr>)}</tbody>
      </table></div>}
  </section>;
}

function Rotation({ data, open }: { data: RotationPayload; open: OpenStock }) {
  const [mode, switchMode] = useState<"concept" | "industry">(data.tagged_count ? "concept" : "industry");
  const [selection, select] = useState("");
  const view = data[mode];
  const group = view.groups.find(g => g.name === selection) ?? view.groups[0];
  const concept = mode === "concept";
  return <>
    <div className="rotation-mode">
      <a className="accent" href={chartLink("radar", "waves")}>{titles.waves} →</a>
      <div className="switches" role="group" aria-label="统计口径">
        <button aria-pressed={concept} onClick={() => {switchMode("concept"); select("");}}>概念多标签</button>
        <button aria-pressed={!concept} onClick={() => {switchMode("industry"); select("");}}>所属行业</button>
      </div>
      <span>{data.stocks.length} 只涨停股 · {concept ?
        `其中 ${data.tagged_count} 只已匹配概念。同一只股票可属于多个概念，概念与当日归因分开统计。` : "每只股票仅计入一个行业"}</span>
    </div>
    {!group ? <div className="panel empty">所选日暂无可核概念标签，可切换到所属行业。</div> : <>
      <div className="rotation-grid"><Ranking groups={view.groups} /><Heatmap view={view} /></div>
      <section className="panel rotation-stocks">
        <div className="panel-head">
          <ChartTitle chart="limits" />
          <select aria-label={concept ? "选择概念" : "选择行业"} value={group.name}
            onChange={e => select(e.target.value)}>
            {view.groups.map(g => <option key={g.name} value={g.name}>{g.name}（{g.count} 家）</option>)}
          </select>
          <span className="muted">连板 {group.boards} 家 · 最高 {group.height} 板 · 封单 {fixed(group.seal_yi, " 亿")}</span>
        </div>
        <div className="table-wrap"><table>
          <thead><tr>{["股票","高度","行业","概念标签","板型","涨停统计","首封","炸板","封单 (亿)","换手","成交 (亿)"].map(s =>
            <th key={s}>{s}</th>)}</tr></thead>
          <tbody>{data.stocks.filter(s => group.codes.includes(s.code)).map(s => <tr key={s.code}>
            <td><StockButton stock={s} open={open} /></td><td><span className="height">{s.lianban_count} 板</span></td>
            <td>{s.industry}</td><td className="label-cell"><Labels items={s.concept_tags} /></td>
            <td>{s.board_shape}</td><td>{s.limit_stat || "—"}</td><td>{s.first_seal_time || "待核"}</td>
            <td>{s.bomb_count ?? "待核"}</td><td>{fixed(s.seal_yi)}</td>
            <td>{fixed(s.turnover_rate, "%")}</td><td>{fixed(s.amount_yi)}</td>
          </tr>)}</tbody>
        </table></div>
      </section>
    </>}
  </>;
}

export default function RotationPage({ date, open }: { date: string; open: OpenStock }) {
  const [data, setData] = useState<RotationPayload>();
  const [error, setError] = useState(false);
  const [attempt, retry] = useState(0);
  useEffect(() => {
    let current = true;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 15000);
    setError(false);
    fetchRotation(date, controller.signal).then(result => {
      if (current) setData(result);
    }).catch(() => { if (current) setError(true); }).finally(() => clearTimeout(timeout));
    return () => { current = false; clearTimeout(timeout); controller.abort(); };
  }, [date, attempt]);

  if (error) return <div className="panel notice" role="alert">无法核对轮动数据<button onClick={() => retry(n => n + 1)}>重试</button></div>;
  if (data?.trade_date !== date) return <div className="panel notice" role="status">正在读取题材与行业…</div>;
  if (data.status === "unavailable") return <div className="panel notice" role="alert">暂时无法读取涨停池，请刷新重试。</div>;
  if (!data.stocks.length) return <div className="panel empty">所选日无可核涨停明细。</div>;
  return <><TopicStudy date={date}/><Rotation data={data} open={open} /></>;
}
