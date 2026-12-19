import { useState } from "react";
import type { OpenStock, RadarDay } from "../types";
import Chart from "./Chart";

const colors = ["#3269d7", "#d24c3d", "#008477", "#8b57db", "#c37a11", "#bb407c", "#1f92c2", "#6b8031"];
const line = (name: string, values: (number | null)[], dashed = false) => ({
  type: "line", name, data: values, connectNulls: false,
  symbol: "circle", showAllSymbol: true,
  symbolSize: (_: unknown, { dataIndex: i }: { dataIndex: number }) =>
    values[i] != null && values[i - 1] == null && values[i + 1] == null ? 7 : 0,
  lineStyle: { width: 2, type: dashed ? "dashed" : "solid" },
});

export function RadarCharts({ data, open }: { data: RadarDay; open: OpenStock }) {
  const { peers, rows, times } = data;
  const [codes, choose] = useState(() => peers.slice(0, 6).map(p => p.code));
  const [detail, select] = useState("");
  const stocks = new Map(rows.map(row => [row.code, row]));
  if (!peers.length) return <div className="panel radar-empty">
    <h2>5 分钟分时</h2>
    <span>{data.minutes_available ? "候选日暂无可核的 5 分钟缓存" : "分时表暂不可读"}。<a className="accent" href="#sync">检查分歧日数据</a></span>
  </div>;
  const visible = peers.filter(p => codes.includes(p.code));
  const peer = visible.find(p => p.code === detail) ?? visible[0];
  const name = (code: string) => stocks.get(code)?.name || code;
  const stock = peer && stocks.get(peer.code);
  const options = {
    grid: { left: 54, right: 28, top: 18, bottom: 34 },
    xAxis: { type: "category", data: times, boundaryGap: false,
      axisTick: { show: false }, axisLine: { lineStyle: { color: "#dce4ef" } },
      axisLabel: { hideOverlap: true, showMinLabel: true, showMaxLabel: true,
        interval: (i: number) => i === 47 || (i < 44 && i % 6 === 0) } },
    yAxis: { type: "value", scale: true, splitLine: { lineStyle: { color: "#edf1f7" } } },
  };
  return <section className="panel radar-intraday">
    <div className="panel-head"><h2>5 分钟分时</h2>
      <span className="muted">候选日 {data.day.slice(0,4)}-{data.day.slice(4,6)}-{data.day.slice(6)} · 已缓存 {peers.length} / {stocks.size} 只</span>
      {peers.length > 6 && <details>
        <summary>选择对比股票（{visible.length}）</summary>
        <div className="peer-list">{peers.map(p => <label key={p.code}>
          <input type="checkbox" checked={codes.includes(p.code)}
            onChange={e => choose(e.target.checked ? [...codes, p.code] : codes.filter(c => c !== p.code))} />
          {name(p.code)} {p.code}
        </label>)}</div>
      </details>}
    </div>
    {!peer || !stock ? <div className="empty">请至少选择一只股票。</div> :
      <div className="radar-charts">
        <div>
          <h3>日内涨幅对比</h3>
          <div className="legend">{visible.map((p, i) =>
            <span key={p.code} style={{color:colors[i % colors.length]}}>{name(p.code)}
              {p.basis === "open" ? "（较开盘）" : p.basis === "missing" ? "（基准缺失）" : ""}</span>)}</div>
          {visible.some(p => p.changes.some(n => n != null)) ?
            <Chart label="核心候选 5 分钟涨幅对比" option={{...options, color: colors,
              yAxis: {...options.yAxis, axisLabel: { formatter: "{value}%" }},
              series: visible.map(p => line(name(p.code) + " " + p.code + " (%)", p.changes))}} /> :
            <div className="empty">前收和首个时段开盘均缺失，涨幅待核。</div>}
        </div>
        <div>
          <div className="radar-peer"><h3>价格与均价线</h3>
            <select aria-label="查看均价线" value={peer.code} onChange={e => select(e.target.value)}>
              {visible.map(p => <option key={p.code} value={p.code}>{name(p.code)} {p.code}</option>)}
            </select>
            <button type="button" className="stock-link" onClick={() => open(stock)}
              aria-label={`查看 ${stock.name} ${stock.code} 日K线`}>日 K ↗</button>
          </div>
          <div className="legend"><span style={{color:"#d24c3d"}}>5 分钟收盘价</span>
            <span style={{color:"#b77911"}}>均价线 VWAP</span></div>
          <Chart label={name(peer.code) + " 收盘价格与分时均价线"} option={{ ...options, color: ["#d24c3d", "#c3871c"],
            series: [line("收盘价", peer.prices), line("VWAP", peer.vwap, true)] }} />
        </div>
      </div>}
    <p className="hint bottom">涨幅按前收计算，缺前收时标明开盘基准。分时缺价处断线，累计量额缺失后的均价留空。</p>
  </section>;
}
