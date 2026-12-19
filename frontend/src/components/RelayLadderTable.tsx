export function RelayLadderTable({ rows }: { rows: Record<string, unknown>[] }) {
  return <div className="table-wrap"><table><thead><tr><th>板数</th><th>代码</th><th>名称</th><th>概念标签</th><th>当日归因</th><th>板型</th><th>监管</th></tr></thead><tbody>
    {rows.map((row, index) => <tr key={`${String(row.code)}-${index}`}><td>{String(row.lianban_count ?? "—")}</td><td>{String(row.code ?? "—")}</td><td>{String(row.name ?? "—")}</td><td>{Array.isArray(row.concept_tags) ? row.concept_tags.join("、") : "—"}</td><td>{Array.isArray(row.daily_attribution) ? row.daily_attribution.join("、") : "—"}</td><td>{String(row.board_shape ?? "—")}</td><td>{String(row.anomaly_badge ?? "—")}</td></tr>)}
  </tbody></table>{rows.length === 0 && <div className="empty">当前筛选没有可展示样本</div>}</div>;
}
