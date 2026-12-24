import { lazy } from "react";

const research = {
  "#handbook": { title: "交易守则", Page: lazy(() => import("./HandbookPage")) },
  "#events": { title: "事件日历", Page: lazy(() => import("./EventCalendar")) },
  "#library": { title: "精选题材库", Page: lazy(() => import("./ThemeLibrary")) },
  "#trades": { title: "交割单归因", Page: lazy(() => import("./TradesPage")) },
  "#strategy": { title: "策略实验室", Page: lazy(() => import("./StrategyPage")) },
};
const system = {
  "#sync": { title: "数据同步与任务", Page: lazy(() => import("./SyncPage")) },
  "#settings": { title: "使用频次与设置", Page: lazy(() => import("./SettingsPage")) },
};
const tools = {...research, ...system};
export function selectedTool(anchor:string) {
  return Object.prototype.hasOwnProperty.call(tools,anchor) ? tools[anchor as keyof typeof tools] : null;
}

export function WorkspaceNav({anchor}:{anchor:string}){
  return <>
    <nav aria-label="工作区" className="workspace-nav">
      {[research,system].map((group,i)=><div key={i} className="nav-group">
        {Object.entries(group).map(([id,item])=>
          <a key={id} href={id} aria-current={id===anchor?"page":undefined}>{item.title}</a>)}
      </div>)}
    </nav>
    <select className="tool-menu" aria-label="切换工作区" value={selectedTool(anchor)?anchor:""}
      onChange={e=>{window.location.hash=e.target.value||"#overview"}}>
      <option value="">{selectedTool(anchor)?"返回总览":"更多工作区"}</option>
      {Object.entries(tools).map(([id,item])=><option key={id} value={id}>{item.title}</option>)}
    </select>
  </>;
}
