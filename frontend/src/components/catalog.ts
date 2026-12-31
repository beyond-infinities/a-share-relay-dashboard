// A board owns placement, a chart owns its title. Never import a lazy page here.
export const titles = {
  summary: "行情摘要", promotion: "昨日梯队晋级", themes: "题材活跃度", ladder: "连板梯队",
  comparison: "昨日连板对照", risk: "风险池", space: "异动空间测算", cycle: "双层周期观察", position: "仓位与风险复盘",
  trend: "历史趋势", breadth: "市场广度与涨幅分布", profit: "接力盈亏与容错", history: "历史日度对比",
  scan: "全市场扫描", candidates: "异动候选", forecast: "五日空间测算",
  brief: "系统盘后简报", notes: "复盘笔记与明日预案", report: "本地 AI 复盘报告", draft: "本地五段草稿", plan: "次日预案与核对",
  ranking: "当日涨停排名", continuity: "涨停持续性", limits: "涨停明细",
  waves: "主线波段榜", leaders: "龙头证据评分", importer: "导入与更新", collection: "已入库题材",
  closed: "已平仓盈亏", attribution: "盈亏归因", trips: "逐笔交易回合",
  conditions: "选股与情绪过滤", backtest: "回测结果", saved: "已保存回测",
  rules: "守则条目", calendar: "本机日历", fed: "美联储 · 官方信息",
  status: "任务状态", coverage: "数据覆盖", backfill: "历史数据回补",
  unified: "统一同步", maintenance: "独立维护", tasks: "任务历史", usage: "本地使用频次", configs: "本机配置",
};
export type ChartId = keyof typeof titles;

function board<Ids extends ChartId[]>(title: string, ...charts: Ids) {
  return { title, charts };
}

export const boards = {
  overview: board("行情总览", "summary", "promotion", "themes", "ladder", "comparison", "risk", "space", "cycle", "position"),
  emotion: board("情绪周期", "summary", "trend", "breadth", "cycle", "comparison", "profit", "history"),
  anomaly: board("异动扫描", "scan", "candidates", "forecast"),
  journal: board("简报与笔记", "brief", "notes", "report", "draft", "plan", "position"),
  rotation: board("题材轮动", "ranking", "continuity", "limits"),
  radar: board("龙头雷达", "waves", "leaders"),
  library: board("精选题材库", "importer", "collection"),
  trades: board("交割单归因", "closed", "attribution", "trips", "position"),
  strategy: board("策略实验室", "conditions", "backtest", "saved"),
  handbook: board("交易守则", "rules"),
  events: board("事件日历", "calendar", "fed"),
  sync: board("数据同步与任务", "status", "coverage", "backfill", "unified", "maintenance", "tasks"),
  settings: board("使用频次与设置", "usage", "configs"),
};
export type BoardId = keyof typeof boards;

export const groups = [
  { name: "每日复盘", icon: "chart", ids: ["overview", "emotion", "anomaly", "journal"] },
  { name: "题材与龙头", icon: "layers", ids: ["rotation", "radar", "library"] },
  { name: "交易与研究", icon: "flask", ids: ["trades", "strategy", "handbook", "events"] },
  { name: "数据与系统", icon: "data", ids: ["sync", "settings"] },
] as const satisfies readonly {name: string; icon: string; ids: readonly BoardId[]}[];

export type Route = { board: BoardId; chart?: ChartId };
export const boardIds = groups.flatMap(group => [...group.ids]);
export const groupOf = (board: BoardId) => groups.find(group => group.ids.some(id => id === board))!;
export const shared = (chart: ChartId) => boardIds.filter(id => boards[id].charts.some(key => key === chart)).length > 1;

// Keep published overview fragments. Shared charts elsewhere use the board prefix.
const legacy: Partial<Record<ChartId, string>> = {
  ladder: "#ladder", themes: "#themes", comparison: "#comparison", promotion: "#feedback",
  space: "#space", cycle: "#cycle", position: "#position",
};
export function chartLink(board: BoardId, chart: ChartId) {
  return (board === "overview" && legacy[chart]) || "#" + board + "/" + chart;
}
const routes = new Map<string, Route>();
for (const board of boardIds) {
  routes.set("#" + board, { board });
  for (const chart of boards[board].charts) {
    routes.set("#" + board + "/" + chart, { board, chart });
    routes.set(chartLink(board, chart), { board, chart });
  }
}
export const routeFor = (hash: string): Route => routes.get(hash) ?? { board: "overview" };

const trackedOverview = new Set(["#overview", "#ladder", "#feedback", "#space"]);
export function usagePage(from: string, to: string) {
  if (from === to || !routes.has(to)) return;
  const { board } = routeFor(to);
  if (board === "overview" && trackedOverview.has(to)) return to.slice(1);
  if (board !== routeFor(from).board && board !== "events" && board !== "handbook") return board;
}
