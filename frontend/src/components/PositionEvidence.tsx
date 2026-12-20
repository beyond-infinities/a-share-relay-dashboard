import { useEffect, useRef, useState } from "react";
import { workspace } from "../api/workspace";
import { PositionAssets, type Snapshot } from "./PositionAssets";

type Plan = { at: string; version: string; target: number | null; cap: number | null; reason: string; source: string };
type Decision = { at: string; code: string; role: string; reason: string; invalidation: string; intent: string; thesis: string };
type Evidence = {
  snapshots: Snapshot[];
  date: string; read_only: true; as_of: string; account: string; currency: "CNY";
  plans: Plan[]; effective: Plan | null; decisions: Decision[];
};

function example(date: string) {
  const identity = { date, account: "演示账户", currency: "CNY" };
  return JSON.stringify({
    ...identity, version: 1, as_of: "15:00:00",
    plans: [{ ...identity, version: "初版", at: "09:05:00", target: 40, cap: 50, source: "当时计划", reason: "示例计划" }],
    decisions: [{ ...identity, at: "10:00:00", code: "000001", role: "新交易", reason: "示例依据",
      invalidation: "示例反证", intent: "待核", thesis: "判断甲" }],
    snapshots: [{ ...identity, at: "15:00:00", kind: "收盘", event_at: null, source: "演示资产单",
      scope: "普通股票多头", complete: true, equity: 10000, stock_value: 4500,
      positions: [{ code: "000001", value: 2500, groups: ["判断甲"] },
        { code: "600001", value: 2000, groups: ["判断甲"] }] }],
  }, null, 2);
}

const pct = (n?: number | null) => n == null ? "待核" : n + "%";

function Context({ result }: { result: Evidence }) {
  const plan = result.effective;
  return <div>
    <h3>{result.account} · {result.as_of} · {result.currency}</h3>
    <p>当时计划 {pct(plan?.target)}　上限 {pct(plan?.cap)}　{plan ? "采用 " + plan.version : "无可核事前版本"}</p>
    <PositionAssets snapshots={result.snapshots} />
    <details><summary>计划版本与理由</summary>
      {result.plans.map(p => <p key={p.version}>{p.at} · {p.version} · {p.source}　计划 {pct(p.target)} / 上限 {pct(p.cap)}　{p.reason}</p>)}
    </details>
    {result.decisions.map((d, i) => <article key={i}>
      <p><b>{d.at} · {d.role} {d.code} · {d.thesis}</b>　集中意图 {d.intent}</p>
      <p>当时依据 · {d.reason}　失效条件 · {d.invalidation}</p>
    </article>)}
    <small>仅按本次提供的账户和时间复盘。未同本地交割单绑定，成交归属与决策是否执行仍待核。</small>
  </div>;
}

export function PositionEvidence({ date }: { date: string }) {
  const [data, show] = useState<Evidence>();
  const [notice, report] = useState("");
  const request = useRef<AbortController>();
  useEffect(() => () => request.current?.abort(), []);
  function clear() {
    request.current?.abort();
    request.current = undefined;
    show(undefined);
    report("");
  }
  async function review(file?: File) {
    clear();
    if (!file) return;
    const control = new AbortController();
    request.current = control;
    report("正在核对本地材料…");
    const timer = window.setTimeout(() => control.abort(), 15000);
    try {
      if (file.size > 400000) throw Error();
      const text = new TextDecoder("utf-8", {fatal: true}).decode(await file.arrayBuffer());
      if (control.signal.aborted) throw Error();
      const result = await workspace<Evidence>("trade-position-evidence", { date, text }, control.signal);
      if (result.read_only !== true || result.date !== date || result.currency !== "CNY" ||
          !Array.isArray(result.plans) || !Array.isArray(result.decisions) ||
          !Array.isArray(result.snapshots) || !result.snapshots.every(s =>
            s.at <= result.as_of && (s.metrics === null || (Number.isFinite(s.metrics.actual) &&
            Array.isArray(s.metrics.stocks) && Array.isArray(s.metrics.groups))))) throw Error();
      if (control.signal.aborted) throw Error();
      show(result); report("");
    } catch {
      if (request.current === control) report("材料无法核对，请检查日期、账户、时间、版本和字段。未保存。");
    } finally {
      window.clearTimeout(timer);
    }
  }
  return <details className="position-input">
    <summary>对照本地计划、交易理由与资产（可选）</summary>
    <p>无资产时省略 snapshots。分组只填自己确认的共同判断，未知用空数组。收盘快照不代替盘中仓位。</p>
    <p>选择 UTF-8 JSON，限 10 万字符。仅交给本机服务本次计算。请用账户别名，切换日期即清除。</p>
    <details><summary>查看脱敏格式示例</summary><pre>{example(date)}</pre></details>
    <input type="file" accept=".json,application/json" aria-label="选择本地仓位证据" onChange={e => {
      const file = e.target.files?.[0]; e.target.value = ""; void review(file);
    }} />
    {data && <button onClick={clear}>清除材料</button>}
    {notice && <p role="status">{notice}</p>}
    {data && <Context result={data} />}
  </details>;
}
