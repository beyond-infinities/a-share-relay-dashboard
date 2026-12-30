import { useLayoutEffect, useRef, useState } from "react";
import { failure, workspace } from "../api/workspace";

type Plan = { code: string; start: string; end: string };
type Receipt = {
  id: string; status: string; audit_failed?: boolean; awaiting_terminal?: boolean; partial?: boolean;
  steps: { ok: boolean; issue?: string; daily_write?: { rows: number; through: string } }[];
};

const day = (v: string) => v.replace(/^(\d{4})(\d\d)(\d\d)$/, "$1-$2-$3");

async function receipt(id: string, signal: AbortSignal) {
  const { latest } = await workspace<{ latest: Receipt | null }>("sync-current", undefined, signal);
  if (latest?.id === id) return latest;
  const jobs = await workspace<Receipt[]>("sync-history", { kind: "single_stock_kline", status: "", limit: 20 }, signal);
  return jobs.find(job => job.id === id);
}

type Props = { code: string; date: string; enabled: boolean; onConfirm: () => void; onWritten: () => void };

// The parent keys this control by stock and review date. Closing only cancels observation.
export function StockDailySync({ code, date, enabled, onConfirm, onWritten }: Props) {
  const [plan, setPlan] = useState<Plan>();
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const request = useRef<AbortController>();
  useLayoutEffect(() => () => request.current?.abort(), []);

  async function act(confirm?: Plan) {
    if (!enabled || request.current) return;
    const controller = new AbortController();
    request.current = controller;
    const { signal } = controller;
    const timeout = window.setTimeout(() => controller.abort("timeout"), confirm ? 90000 : 15000);
    setBusy(true);
    setPlan(undefined);
    setNote(confirm ? "正在提交单股日线任务…" : "正在核对本地回查范围…");
    let id = "";
    try {
      if (!confirm) {
        const next = await workspace<Plan>("sync-stock-plan", { code }, signal);
        if (signal.aborted) return;
        if (next.code !== code || !/^\d{8}$/.test(next.start) || !/^\d{8}$/.test(next.end) || next.start > next.end)
          throw new Error("回查范围无法核对。");
        setPlan(next);
        setNote("");
        return;
      }
      onConfirm();
      const result = await workspace<{ job: string }>("sync-launch", { task: "stock", ...confirm }, signal);
      if (signal.aborted) return;
      if (!/^[a-f0-9]{8,32}$/.test(result.job)) throw new Error("任务号待核，请先查看同步页。");
      id = result.job;
      setNote(`任务 ${id} 已提交，关闭弹窗后仍会执行。`);
      while (!signal.aborted) {
        const job = await receipt(id, signal);
        if (signal.aborted) return;
        if (!job || job.partial || job.awaiting_terminal) break;
        if (job.status === "running") {
          await new Promise(resolve => window.setTimeout(resolve, 1000));
          continue;
        }
        const write = job.steps[0]?.daily_write;
        if (job.status === "failed" && job.steps[0]?.issue === "history_gap") {
          setNote(`任务 ${id} · 已知交易日仍有缺行，原行情保留。请到同步页核对缺失日期。`);
          return;
        }
        if (job.status !== "completed" || !job.steps[0]?.ok || !write) break;
        const audit = job.audit_failed ? " 任务日志未完整保存。" : "";
        setNote(`任务 ${id} · ${write.rows ? "日线已写入，按原复盘日重读。覆盖情况以图中日期为准。" : "数据源未返回日线，原行情保留。"}${audit}`);
        if (write.rows) onWritten();
        return;
      }
      if (!signal.aborted) setNote(`任务 ${id} 未完成或回执不全，请先在同步页核对，勿重复提交。`);
    } catch (error) {
      if (!signal.aborted) setNote(id ? `任务 ${id} 结果待核，请先查看同步页。` : failure(error));
    } finally {
      window.clearTimeout(timeout);
      if (signal.reason === "timeout")
        setNote(confirm ? `任务 ${id} 回执超时，请先在同步页核对，勿重复提交。` : "核对回查范围超时。");
      request.current = undefined;
      if (!signal.aborted || signal.reason === "timeout") setBusy(false);
    }
  }

  return <div className="stock-sync">
    {plan ? <>
      <span>仅 {code} · Baostock 日线 · {day(plan.start)} 至 {day(plan.end)}。将写入本地并更新重叠行情，图表仍截至 {day(date)}。</span>
      {(date < plan.start || date > plan.end) && <strong>复盘日不在本次回查范围内。</strong>}
      <button type="button" onClick={() => setPlan(undefined)}>取消</button>
      <button type="button" disabled={!enabled} onClick={() => void act(plan)}>确认联网补齐 {code}</button>
    </> : <button type="button" disabled={!enabled || busy} onClick={() => void act()}>补齐该股日线</button>}
    <span role="status">{note}</span>
  </div>;
}
