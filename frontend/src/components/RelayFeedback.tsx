import { ChartTitle } from "./ChartTitle";
import { lazy, Suspense, useState } from "react";
import type { HomeRelayPayload, OpenStock, RiskPools, RiskRow, Tier } from "../types";
import { Labels, StockButton } from "./RelayLadderTable";
import { fixed } from "../format";

const Chart = lazy(() => import("./Chart"));
const pct = (value?: number | null) => fixed(value, "%");
const sign = (value: number | null) => !value ? "" : value > 0 ? "up" : "down";
const groups = [
  ["broken_high", "高标断板"], ["limit_up_failed", "炸板"], ["limit_down", "跌停"],
] as const;
const columns = {
  broken_high: ["昨日高度", "换手", "成交额 (亿)", "F10 概念"],
  limit_up_failed: ["首封", "炸板次数", "涨停统计", "成交额 (亿)"],
  limit_down: ["连续跌停", "开板次数", "末封", "封单 (亿)"],
};

function PromotionChart({ rows }: { rows: Tier[] }) {
  const option = {
    grid: { top: 24, bottom: 32, left: 49, right: 53 },
    xAxis: { type: "category", data: rows.map(row => row.tier_label),
      axisLine: { show: false }, axisTick: { show: false }, axisLabel: { hideOverlap: true } },
    yAxis: [
      { type: "value", min: 0, max: 100, interval: 25, axisLabel: { formatter: "{value}%" },
        splitLine: { lineStyle: { color: "#edf1f7" } } },
      { type: "value", splitNumber: 4, axisLabel: { formatter: "{value}%" }, splitLine: { show: false } },
    ],
    series: [
      { name: "晋级率 (%)", type: "bar", barMaxWidth: 34, itemStyle: { color: "#487ddf", borderRadius: 3 },
        data: rows.map(row => row.promotion_rate) },
      { name: "平均涨幅 (%)", type: "line", yAxisIndex: 1, symbolSize: 8, itemStyle: { color: "#d77a24" },
        data: rows.map(row => row.avg_pct), connectNulls: false },
    ],
  };
  return <Suspense fallback={<div className="chart">载入图表…</div>}>
    <Chart label="昨日各层级的晋级率与平均涨幅，空样本留空" option={option} />
  </Suspense>;
}

function Funnel({ rows, gap, open }: { rows: Tier[]; gap: string; open: OpenStock }) {
  if (gap || !rows.length) return <div className="empty">{gap || "当日晋级统计待核"}</div>;
  return <>
    <PromotionChart rows={rows} />
    <details className="chart-data"><summary>查看各梯队明细</summary>
    <div className="table-wrap"><table>
      <thead><tr><th>层级</th><th>晋级 / 样本</th><th>晋级率</th><th>平均涨幅</th><th>红盘率</th><th>晋级标的</th></tr></thead>
      <tbody>{rows.map(row => <tr key={row.tier_label}>
        <td>{row.tier_label}</td>
        <td>{row.from_count > 0 ? `${row.promoted_count ?? "待核"} / ${row.from_count}` : "缺样本"}</td>
        <td>{pct(row.promotion_rate)}</td><td className={sign(row.avg_pct)}>{pct(row.avg_pct)}</td>
        <td>{pct(row.win_rate)}</td>
        <td>{row.promoted_stocks.length ? <details className="promotions">
          <summary>查看 {row.promoted_stocks.length} 只</summary>
          {row.promoted_stocks.map(stock => <StockButton key={stock.code} stock={stock} open={open} compact />)}
        </details> : row.promoted_count > 0 ? "待核" : "—"}</td>
      </tr>)}</tbody>
    </table></div></details>
  </>;
}

function RiskCells({ row, pool }: { row: RiskRow; pool: keyof RiskPools }) {
  switch (pool) {
    case "broken_high": return <>
      <td>{row.yesterday_lianban} 板</td><td>{pct(row.turnover_rate)}</td><td>{fixed(row.amount_yi)}</td>
      <td className="label-cell"><Labels items={row.concept_tags ?? []} /></td>
    </>;
    case "limit_up_failed": return <>
      <td>{row.first_seal_time || "待核"}</td><td>{row.bomb_count ?? "待核"}</td>
      <td>{row.limit_stat || "—"}</td><td>{fixed(row.amount_yi)}</td>
    </>;
    case "limit_down": return <>
      <td>{row.continuous_dt ?? "待核"}</td><td>{row.open_count ?? "待核"}</td>
      <td>{row.last_seal_time || "待核"}</td><td>{fixed(row.seal_yi)}</td>
    </>;
  }
}

type Props = { payload: HomeRelayPayload; open: OpenStock };

export function PromotionPanel({ payload, open }: Props) {
  const sample = payload.home.prev_lb_sample_status;
  const gap = sample === "ready" ? "" : sample === "missing" ? "昨日连板样本缺失" : "昨日连板样本待核";
  return <section className="panel feedback">
    <div className="panel-head"><ChartTitle chart="promotion" />
      <div className="legend"><span>晋级率</span><span style={{color: "#ae580b"}}>平均涨幅</span></div>
    </div>
    <Funnel rows={payload.relay.funnel} gap={gap} open={open} />
  </section>;
}

export function RiskPanel({ payload, open }: Props) {
  const [pool, setPool] = useState<keyof RiskPools>("broken_high");
  const { risk, broken_summary: summary } = payload.relay;
  const rows = risk[pool];
  const sample = payload.home.prev_lb_sample_status;
  const gap = sample === "ready" ? "" : sample === "missing" ? "昨日连板样本缺失" : "昨日连板样本待核";
  const broken = pool === "broken_high";
  return <section className="panel feedback risk-panel">
      <div className="panel-head"><ChartTitle chart="risk" />
        <div className="switches" role="group" aria-label="风险类别">
          {groups.map(([id, label]) => <button key={id} aria-pressed={pool === id} onClick={() => setPool(id)}>
            {label}{risk[id].length > 0 && <span> {risk[id].length}</span>}
          </button>)}
        </div>
      </div>
      <p className="hint">{broken ? "昨日 2 板及以上 · 今日未晋级" : "当日全市场 · 独立于昨日晋级样本"}
        {broken && summary && <>　红盘 {summary.positive} 家 · 跌幅 ≥ 8% {summary.down_8_or_more} 家</>}
      </p>
      {broken && gap ? <div className="empty">{gap}，断板反馈待核</div> :
        !rows.length ? <div className="empty">{broken ? "当前可核样本暂无断板明细" : "当日未取得明细，覆盖待核"}</div> :
        <div className="table-wrap"><table>
          <thead><tr><th>股票</th><th>涨幅</th>{columns[pool].map(c => <th key={c}>{c}</th>)}<th>行业</th></tr></thead>
          <tbody>{rows.map(row => <tr key={row.code}>
            <td><StockButton stock={row} open={open} /></td><td className={sign(row.pct_chg)}>{pct(row.pct_chg)}</td>
            <RiskCells row={row} pool={pool} /><td>{row.industry || "—"}</td>
          </tr>)}</tbody>
        </table></div>}
  </section>;
}
