const messages: Record<string, string> = {
  busy: "任务未入队，本机可能已有写入任务。请先核对进度。",
  no_sample: "所选区间或日期缺少可核样本，原记录保留。",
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
  if (!response.ok || body.kind !== action || body.schema_version !== 1 || body.data == null)
    throw new Error(messages[body.error] || "操作结果未确认，请刷新核对本机数据与任务。");
  return body.data;
}

export const failure = (e: unknown) => e instanceof Error && e.name === "Error" ? e.message : "本地服务异常，请刷新核对。";
