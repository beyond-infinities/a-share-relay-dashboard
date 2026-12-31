import { useEffect, useRef, useState, type MouseEventHandler } from "react";
import { boardIds, boards, chartLink, groups, groupOf, shared, titles, type BoardId, type ChartId } from "./catalog";

const paths = {
  chart: "M4 3h16q1 0 1 2v14q0 2-2 2H5q-2 0-2-2V5q0-2 1-2M8 16v-4m4 4V8m4 8v-6",
  layers: "m12 3 10 5-10 5L2 8zM2 12l10 5 10-5M2 16l10 5 10-5",
  flask: "M8 3h8m-6 0v6l-6 9q-1.4 3 2 3h12q3.4 0 2-3l-6-9V3M7 14h10",
  data: "M3.5 6a8.5 3.5 0 1 0 17 0a8.5 3.5 0 1 0-17 0v12a8.5 3.5 0 0 0 17 0V6m-17 6a8.5 3.5 0 0 0 17 0",
  arrow: "m9 5 7 7-7 7",
  search: "M17 10a7 7 0 1 1-14 0 7 7 0 0 1 14 0m-2 5 6 6",
  close: "m6 6 12 12M6 18 18 6",
  panel: "M3 4h18v16H3zM9 4v16m7-11-3 3 3 3",
  open: "M3 4h18v16H3zM9 4v16m4-11 3 3-3 3",
  map: "M9 3h6v5H9zM2 16h6v5H2zm14 0h6v5h-6zM12 8v4m-7 4v-4h14v4",
  copy: "M8 8h12v12H8zM5 16H3V3h13v2",
};
export function Icon({ name }: { name: keyof typeof paths }) {
  return <svg className={"nav-icon icon-" + name} viewBox="0 0 24 24" fill="none" stroke="currentColor"
    strokeLinecap="round" strokeLinejoin="round" strokeWidth="1.8" aria-hidden="true"><path d={paths[name]} /></svg>;
}

function Brand() {
  return <a className="nav-brand" href="#overview" title="返回行情总览">
    <svg width="32" height="32" viewBox="0 0 32 32" aria-hidden="true">
      <rect width="32" height="32" rx="8" fill="#3275ec"/>
      <path d="M8 16v9m8-17v16m8-20v15" stroke="white" strokeWidth="1.5"/>
      <path d="M8 18v5m8-11v8m8-13v9" stroke="white" strokeWidth="4"/>
    </svg><span>A股短线复盘台</span>
  </a>;
}

type DirectoryProps = {
  board: BoardId; active?: ChartId; folded: boolean; expand: () => void;
  close?: () => void; follow: MouseEventHandler;
};
export function OverviewNav({ board, active, folded, expand, close, follow }: DirectoryProps) {
  const [closed, setClosed] = useState<string[]>([]);
  const [query, setQuery] = useState("");
  const [hiddenMatches, hideMatches] = useState<string[]>([]);
  const tree = useRef<HTMLElement>(null);
  const focusGroup = useRef("");
  const q = query.trim().toUpperCase();
  const hidden = q ? hiddenMatches : closed;
  const toggle = (id: string) => (q ? hideMatches : setClosed)(items =>
    items.includes(id) ? items.filter(v => v !== id) : [...items, id]);

  function filter(value: string) {
    setQuery(value);
    hideMatches([]);
  }
  function depth(n: number) {
    filter("");
    setClosed(n === 1 ? groups.map(g => g.name) : n === 2 ? boardIds : []);
    tree.current?.scrollTo(0, 0);
  }
  function matches(id: BoardId) {
    return boards[id].charts.filter(key => !q || [groupOf(id).name, boards[id].title, titles[key]]
      .some(value => value.toUpperCase().includes(q)));
  }
  const level = groups.every(g => hidden.includes(g.name)) ? 1 :
    boardIds.every(id => hidden.includes(id)) ? 2 : !hidden.length ? 3 : 0;

  useEffect(() => {
    if (folded || !tree.current) return;
    if (focusGroup.current) {
      const target = tree.current.querySelector<HTMLButtonElement>('[data-group="' + focusGroup.current + '"]');
      target?.scrollIntoView({ block: "start" });
      target?.focus({ preventScroll: true });
      focusGroup.current = "";
    } else if (!q) {
      const current = tree.current.querySelector('[aria-current="location"]') ||
        tree.current.querySelector('[aria-current="page"]') || tree.current.querySelector(".selected-group");
      current?.scrollIntoView({ block: "nearest" });
    }
  }, [board, active, folded, q]);

  function onLink(event: React.MouseEvent) {
    const link = (event.target as Element).closest("a");
    if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    if (q) {
      const key = link.dataset.board;
      if (key) setClosed(items => items.filter(id => id !== key && id !== groupOf(key as BoardId).name));
      filter("");
    }
    follow(event);
  }
  const found = boardIds.some(id => matches(id).length);
  return <div className="directory" onClick={onLink}>
    <div className="nav-top"><Brand />{close && <button title="关闭目录" onClick={close}><Icon name="close" /></button>}</div>
    {folded ? <nav className="icon-rail" aria-label="功能快捷入口">
      {groups.map(group => <button key={group.name} title={group.name} className={groupOf(board) === group ? "current" : ""}
        onClick={() => {
          filter("");
          setClosed(items => items.filter(id => id !== group.name));
          focusGroup.current = group.name;
          expand();
        }}><Icon name={group.icon} /></button>)}
    </nav> : <>
      <label className="nav-search"><Icon name="search" />
        <input type="search" placeholder="搜索看板或图表" aria-label="搜索目录" value={query}
          onChange={e => filter(e.target.value)} onKeyDown={e => {
            if (e.key === "Escape" && query) { e.preventDefault(); filter(""); }
            if (q && e.key === "Enter" && !e.nativeEvent.isComposing && tree.current) {
              const links = [...tree.current.querySelectorAll<HTMLAnchorElement>("a")];
              const exact = links.filter(link => link.textContent?.toUpperCase() === q);
              const firstMatch = links.find(link => link.textContent?.toUpperCase().includes(q));
              (exact.find(link => link.dataset.board === board) ?? exact[0] ?? firstMatch ?? links[0])?.click();
            }
          }} />
      </label>
      <div className="nav-depth">展开至
        {["功能", "看板", "图表"].map((name, i) => <button key={name} aria-pressed={level === i + 1}
          onClick={() => depth(i + 1)}>{name}</button>)}
      </div>
      <nav ref={tree} className="nav-tree" aria-label="功能、看板与图表">
        {!found && <p role="status">没有匹配的看板或图表</p>}
        {groups.map(group => {
          const ids = group.ids.filter(id => matches(id).length);
          if (!ids.length) return null;
          const open = !hidden.includes(group.name);
          return <div key={group.name} className="nav-group">
            <button data-group={group.name} className={"group-head" + (groupOf(board) === group ? " selected-group" : "")}
              aria-expanded={open} onClick={() => toggle(group.name)}>
              <Icon name={group.icon} />{group.name}<Icon name="arrow" />
            </button>
            {open && ids.map(id => {
              const {title} = boards[id];
              const show = !hidden.includes(id);
              return <div className="nav-branch" key={id}>
                <div className={"board-row" + (id === board ? " current" : "")}>
                  <a href={"#" + id} data-board={id} aria-current={id === board ? "page" : undefined}>{title}</a>
                  <button aria-label={(show ? "收起" : "展开") + title} aria-expanded={show} onClick={() => toggle(id)}>
                    <Icon name="arrow" />
                  </button>
                </div>
                {show && <div className="nav-leaves">{matches(id).map(key =>
                  <a key={key} data-board={id} href={chartLink(id, key)}
                    aria-current={id === board && key === active ? "location" : undefined}>{titles[key]}</a>)}</div>}
              </div>;
            })}
          </div>;
        })}
      </nav>
    </>}
  </div>;
}

export function DirectoryMap({ follow, close }: { follow: MouseEventHandler; close: () => void }) {
  return <>
    <div className="map-bar"><h2 id="map-title">目录全图</h2>
      <span><Icon name="copy" /> 跨看板复用</span><button onClick={close}>返回看板</button>
    </div>
    <div className="map-key"><b>一级 · 功能块</b><b>二级 · 看板</b><b>三级 · 图表与独立内容</b></div>
    <nav onClick={follow} aria-label="全部功能">
      {groups.map(g => <div key={g.name} className="map-group">
        <h3 style={{gridRow: "1 / span " + g.ids.length}}><Icon name={g.icon} />{g.name}</h3>
        {g.ids.map(id => <div className="map-board" key={id}>
          <a href={"#" + id}>{boards[id].title} <Icon name="arrow" /></a>
          <div>{boards[id].charts.map(key => <a key={key} href={chartLink(id, key)}>
            {titles[key]}{shared(key) && <Icon name="copy" />}</a>)}</div>
        </div>)}
      </div>)}
    </nav>
  </>;
}
