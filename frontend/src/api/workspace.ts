export const backfillMessages: Record<string, string> = {
  backfill_range: "日期超出可补范围，请选择近 30 天内已收盘的日期，开始日期不能晚于结束日期。",
  backfill_no_sessions: "日历未找到交易日，请检查日期范围。",
  backfill_empty: "请先通过初始化数据包建立行情库和历史库。",
  backfill_changed: "交易日或数据缺口已变化，未执行回补。请重新预览。",
  backfill_calendar: "两份交易日历不一致，已暂停回补。",
  backfill_unavailable: "无法核对日历、股票名单或本地覆盖，请检查网络和数据库后重新预览。",
};
const messages: Record<string, string> = {
  ...backfillMessages,
  daily_unavailable: "当前无法执行当日盘后快同步。请刷新状态，用「历史数据回补」补齐已收盘日期。",
  unsupported_stock: "单股补齐仅支持数据源可识别的沪深 A 股。",
  stock_window_unavailable: "暂时无法核对本地日线范围，请检查历史库后重试。",
  calendar_invalid: "日历存档无法核对，已保留原件。",
  calendar_unverified: "本机日历结果未确认，请重读记录。",
  calendar_duplicate: "相同事件已在日历中。",
  defense_invalid: "答辩存档未通过校验，已保留原件，请核对。",
  defense_unverified: "答辩结果未确认，请重新读取后核对，避免重复提交。",
  busy: "任务未入队，本机可能已有写入任务。请先核对进度。",
  no_sample: "所选区间或日期缺少可核样本，原记录保留。",
  invalid_archive: "存档依据或原配置无法核对，请检查存档版本、参数和当前样本日期范围。",
  tag_conflict: "此次改动可能改变已打标回合的归属，已回滚。请先核对原回合与心得。",
  invalid_file: "无法解析交割单，请核对文件格式和列名。",
  invalid: "参数无效，请检查输入。", changed: "本地数据已有变化，请刷新并核对后重试。",
  unpaired: "请使用本机配置的数据库和目录。", no_stocks: "请先在数据同步中初始化股票代码表。",
  collision: "题材编号已被其他名称占用，请核对名称。"
};

export async function workspace<T>(action: string, args?: object, signal?: AbortSignal): Promise<T> {
  const response = await fetch("/api/v1/workspace/" + action, {
    mode: "same-origin", redirect: "error", cache: "no-store", signal,
    headers: { "X-Relay-Workspace": "1", "Content-Type": "application/json" },
    ...(args && { method: "POST", body: JSON.stringify(args) }),
  });
  const body = await response.json();
  if (response.status === 409 && body.error === "no_sample" &&
      (action === "strategy-probe" || action === "strategy-backtest") && typeof body.evidence_note === "string")
    throw new Error(body.evidence_note + " " + messages.no_sample);
  if (!response.ok || body.kind !== action || body.schema_version !== 1 || body.data == null)
    throw new Error(messages[body.error] || "操作结果未确认，请刷新核对本机数据与任务。");
  return body.data;
}

export const failure = (e: unknown) => e instanceof Error && e.name === "Error" ? e.message : "本地服务异常，请刷新核对。";
