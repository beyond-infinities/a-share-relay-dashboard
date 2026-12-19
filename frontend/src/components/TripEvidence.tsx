import { useEffect, useState } from "react";
import { failure, workspace } from "../api/workspace";
import "./tripEvidence.css";

type Selection = { id: number; code: string; revision: string };
type Fill = {
  day: string; time: string | null; side: "BUY" | "SELL"; price: number;
  quantity: number; matchedQuantity: number; amount: number; fees: number | null;
};
type Evidence = Selection & {
  execution: { state: "matched" | "partial" | "unknown"; rows: Fill[] };
  result: {
    state: "closed" | "open" | "unknown"; reason: "verified" | "open" | "membership" | "fees" | "mismatch";
    buyAmount: number | null; sellAmount: number | null; fees: number | null;
    netPnl: number | null; returnPct: number | null;
  };
};

const explanation = {
  open: "仍在持仓，暂不展示整笔回合盈亏。",
  membership: "流水与回合的归属尚未核实。",
  fees: "费用记录不足，净收益待核。",
  mismatch: "数量或金额与回合汇总不一致，请核对原流水。",
};
const number = (value: number | null, decimals = 2) =>
  typeof value === "number" && Number.isFinite(value) ? value.toFixed(decimals) : "待核";

function Outcome({ result }: Pick<Evidence, "result">) {
  const { netPnl, returnPct, state, reason } = result;
  const settled = state === "closed" && reason === "verified" &&
    [netPnl, returnPct, result.buyAmount, result.sellAmount, result.fees].every(Number.isFinite);
  return <div>
    <h3>回合结果 · 按账面费用</h3>
    {settled && netPnl !== null ? <>
      <strong className={netPnl > 0 ? "up" : netPnl < 0 ? "down" : ""}>
        {number(netPnl)} 元 · {number(returnPct)}%
      </strong>
      <small>买入 {number(result.buyAmount)} · 卖出 {number(result.sellAmount)} · 费用 {number(result.fees)} 元</small>
      <small>导入时缺填的费用可能记为零，请以交割单为准。</small>
    </> : <>
      <strong>{state === "open" ? "未结算" : "待核"}</strong>
      <small>{reason === "verified" ? "回合结果不完整。" : explanation[reason]}</small>
    </>}
  </div>;
}

function Fills({ execution }: Pick<Evidence, "execution">) {
  const { rows, state } = execution;
  if (!rows.length || state === "unknown") return null;
  return <details>
    <summary>查看本回合 {rows.length} 笔流水</summary>
    <small>时间取自流水，可能是委托时间。决策时间待核。金额和费用按原笔列示。</small>
    <div className="table-wrap"><table className="tool-table">
      <thead><tr>{["日期", "流水时间", "方向", "价格", "原股数", "计入股数", "原金额（元）", "原费用（元）"]
        .map(label => <th key={label}>{label}</th>)}</tr></thead>
      <tbody>{rows.map((row, i) => <tr key={i}>
        <td>{row.day}</td><td>{row.time || "待核"}</td>
        <td>{row.side === "BUY" ? "买入" : "卖出"}</td><td>{number(row.price, 4)}</td>
        <td>{row.quantity}</td><td className={row.quantity !== row.matchedQuantity ? "trip-warning" : ""}>{row.matchedQuantity}</td>
        <td>{number(row.amount)}</td><td>{number(row.fees)}</td>
      </tr>)}</tbody>
    </table></div>
  </details>;
}

export default function TripEvidence({ id, code, revision }: Selection) {
  const [value, setValue] = useState<Evidence>();
  const [error, setError] = useState("");
  useEffect(() => {
    const abort = new AbortController();
    setValue(undefined);
    setError("");
    workspace<Evidence>("trade-review", { id, revision }, abort.signal).then(data => {
      if (data.id !== id || data.code !== code || data.revision !== revision ||
          !Array.isArray(data.execution?.rows) || !data.result) throw new TypeError();
      if (!abort.signal.aborted) setValue(data);
    }).catch(e => { if (!abort.signal.aborted) setError(failure(e)); });
    return () => abort.abort();
  }, [id, code, revision]);

  if (error) return <p className="notice" role="alert">本回合待核 · {error}</p>;
  if (!value) return <p className="muted" role="status">正在核对本回合流水…</p>;
  const { execution, result } = value;
  return <section className="trip-evidence" aria-label="本回合证据">
    <div className="trip-summary">
      <div>
        <h3>执行事实 · 本回合</h3>
        <strong>{execution.state === "unknown" ? "归属待核" : execution.rows.length + " 笔流水"}</strong>
        <small>{execution.state === "unknown" ? "同股流水和回合无法逐一对应。"
          : execution.state === "partial" ? "有卖出仅部分计入，请核对原股数。"
          : "按账本撮合归属。是否按计划执行仍需当时记录。"}</small>
      </div>
      <Outcome result={result}/>
      <div>
        <h3>规则有效性</h3>
        <strong>单笔无法判定</strong>
        <small>买卖点画像使用盘后信息。缺少事前证据时，不推断交易动机或违规。</small>
      </div>
    </div>
    <Fills execution={execution}/>
  </section>;
}
