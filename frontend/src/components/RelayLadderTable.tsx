import type { LadderRow, OpenStock, Stock } from "../types";

function Labels({ items }: { items: string[] }) {
  if (!items?.length) return null;
  if (items.length <= 2) return <>{items.join("、")}</>;
  return <details><summary>{items.slice(0, 2).join("、")} <b>+{items.length - 2}</b></summary>
    <span>{items.slice(2).join("、")}</span></details>;
}

export function StockButton({ stock, open, compact }: { stock: Stock; open: OpenStock; compact?: boolean }) {
  const label = stock.name || stock.code;
  return <button type="button" className="stock-link" onClick={() => open(stock)}
    aria-label={`查看 ${label} ${stock.code} 日K线`} title={`${stock.code} · 查看日K线`}>
    <strong>{label}</strong>{!compact && <small>{stock.code}</small>}
  </button>;
}

export function RelayLadderTable({ rows, firstBoard = false, open }: {
  rows: LadderRow[]; firstBoard?: boolean; open: OpenStock;
}) {
  if (!rows.length) return <div className="empty">筛选范围内没有可展示的股票</div>;
  return <div className="table-wrap ladder"><table>
    <thead><tr><th>高度</th><th>股票</th><th>当日归因</th><th>F10 概念</th><th>板型</th><th>首封</th></tr></thead>
    <tbody>{rows.map(row => <tr key={row.code}>
      <td><span className="height">{firstBoard ? 1 : row.lianban_count ?? "—"} 板</span></td>
      <td><StockButton stock={row} open={open} />{row.anomaly_badge}</td>
      <td className="label-cell"><Labels items={row.daily_attribution} /></td>
      <td className="label-cell muted"><Labels items={row.concept_tags} /></td>
      <td>{row.board_shape || "—"}</td><td>{row.first_seal_time?.slice(0, 5) || "—"}</td>
    </tr>)}</tbody>
  </table></div>;
}
