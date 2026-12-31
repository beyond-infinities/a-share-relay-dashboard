import { lazy } from "react";

const tools = {
  "#handbook": { Page: lazy(() => import("./HandbookPage")) },
  "#events": { Page: lazy(() => import("./EventCalendar")) },
  "#library": { Page: lazy(() => import("./ThemeLibrary")) },
  "#trades": { Page: lazy(() => import("./TradesPage")) },
  "#strategy": { Page: lazy(() => import("./StrategyPage")) },

  "#sync": { Page: lazy(() => import("./SyncPage")) },
  "#settings": { Page: lazy(() => import("./SettingsPage")) },
};
export function selectedTool(anchor:string) {
  return Object.prototype.hasOwnProperty.call(tools,anchor) ? tools[anchor as keyof typeof tools] : null;
}
