import { useEffect, useLayoutEffect, useRef, useState, type MouseEvent, type ReactNode } from "react";
import { boards, groupOf, titles, type ChartId, type Route } from "./catalog";
import { DirectoryMap, Icon, OverviewNav } from "./OverviewNav";
import "./frame.css";

const compact = window.matchMedia("(max-width: 900px)");

// Lazy pages, delayed data and conditional charts can all mount after the hash changes.
// Stop following layout shifts as soon as the reader interacts with the page.
function usePosition({board, chart}: Route, anchor: string, jump: number, date: string) {
  const [active, highlight] = useState<ChartId>();
  const [missing, setMissing] = useState(false);
  useLayoutEffect(() => {
    const main = document.querySelector("main")!;
    const popover = main.querySelector<HTMLElement>("[popover]");
    if (popover?.matches(":popover-open")) popover.hidePopover();
    const bar = document.querySelector<HTMLElement>(".frame-bar")!;
    let following = true;
    let frame = 0;
    let target: HTMLElement | null = null;
    function locate() {
      target = chart ? main.querySelector<HTMLElement>('[data-chart="' + chart + '"]') : null;
      setMissing(!!chart && !target);
      if (!following) return;
      target?.closest(".panel, [data-zoom-panel]")?.classList.add("chart-target");
      highlight(chart ?? boards[board].charts[0]);
      if (!target) window.scrollTo(0, 0);
      else {
        const top = target.getBoundingClientRect().top - bar.offsetHeight - 23;
        if (Math.abs(top) > 1) window.scrollBy(0, top);
      }
    }
    function track() {
      if (following || frame) return;
      frame = requestAnimationFrame(() => {
        frame = 0;
        const headings = [...main.querySelectorAll<HTMLElement>("[data-chart]")];
        const line = bar.offsetHeight + 46;
        const first = headings.find(h => h.getBoundingClientRect().top > line);
        const previous = headings.slice(0, first ? headings.indexOf(first) : headings.length);
        const last = previous[previous.length - 1]?.getBoundingClientRect().top;
        const current = previous.find(h => last != null && Math.abs(h.getBoundingClientRect().top - last) < 8);
        highlight((current ?? first)?.dataset.chart as ChartId | undefined);
      });
    }
    function release() {
      following = false;
      target?.closest(".panel, [data-zoom-panel]")?.classList.remove("chart-target");
    }
    locate();
    const resize = new ResizeObserver(() => { if (following) locate(); });
    resize.observe(main);
    resize.observe(bar);
    const observer = new MutationObserver(() => {
      if (chart && (!target || !target.isConnected)) locate();
    });
    if (chart) observer.observe(main, {childList:true, subtree:true});
    const events = ["pointerdown", "touchstart", "wheel", "keydown"];
    events.forEach(name => window.addEventListener(name, release, {passive:true}));
    window.addEventListener("scroll", track);
    return () => {
      release();
      resize.disconnect();
      observer.disconnect();
      events.forEach(name => window.removeEventListener(name, release));
      window.removeEventListener("scroll", track);
      cancelAnimationFrame(frame);
    };
  }, [anchor, board, chart, jump, date]);
  return { active, missing };
}

export function PageFrame({ route, anchor, toolbar, children, date }: {
  route: Route; anchor: string; toolbar?: ReactNode; children: ReactNode; date: string;
}) {
  const { board, chart } = route;
  const [folded, fold] = useState(false);
  const [mobile, setMobile] = useState(compact.matches);
  const [jump, repeat] = useState(0);
  const { active, missing } = usePosition(route, anchor, jump, date);
  const drawer = useRef<HTMLDialogElement>(null);
  const map = useRef<HTMLDialogElement>(null);
  const [showTop, setTop] = useState(false);
  const close = () => { drawer.current?.close(); map.current?.close(); };
  useEffect(() => {
    function change() { close(); setMobile(compact.matches); }
    function search(e: KeyboardEvent) {
      if (e.key !== "/" || e.ctrlKey || e.metaKey || e.altKey ||
          (e.target as HTMLElement)?.closest("input, textarea, select, [contenteditable], dialog") ||
          document.querySelector("dialog[open], [popover]") || document.fullscreenElement) return;
      e.preventDefault();
      if (compact.matches) drawer.current?.showModal();
      else fold(false);
      requestAnimationFrame(() => document.querySelector<HTMLInputElement>(".nav-search input")?.focus());
    }
    const scroll = () => setTop(window.scrollY > 250);
    compact.addEventListener("change", change);
    window.addEventListener("keydown", search);
    window.addEventListener("scroll", scroll);
    return () => {
      compact.removeEventListener("change", change);
      window.removeEventListener("keydown", search);
      window.removeEventListener("scroll", scroll);
    };
  }, []);
  useEffect(close, [board, chart]);
  function follow(e: MouseEvent) {
    const link = (e.target as Element).closest("a");
    if (!link || e.ctrlKey || e.shiftKey || e.metaKey || e.altKey) return;
    close();
    if (link.hash === window.location.hash || (!window.location.hash && link.hash === "#overview")) {
      e.preventDefault();
      repeat(n => n + 1);
    }
  }
  const expanded = mobile || !folded;
  const directory = <OverviewNav board={board} active={active} folded={!expanded} expand={() => fold(false)}
    follow={follow} close={mobile ? close : undefined} />;
  return <div className={"page-frame" + (!expanded ? " folded" : "")}>
    {mobile ? <dialog ref={drawer} id="directory" aria-label="目录" onClick={e => {
      if (e.target === e.currentTarget) close();
    }}>{directory}</dialog> : <aside id="directory">{directory}</aside>}
    <div className="frame-body">
      <header className="frame-bar">
        <button className="frame-toggle" title={mobile || folded ? "展开目录" : "收起目录"}
          aria-controls="directory" aria-expanded={mobile ? undefined : expanded}
          onClick={() => mobile ? drawer.current?.showModal() : fold(!folded)}>
          <Icon name={mobile || folded ? "open" : "panel"} />
        </button>
        <span className="crumb">{groupOf(board).name}<Icon name="arrow" /></span>
        <h1>{boards[board].title}</h1>
        {toolbar}
        <button className="map-toggle" title="目录全图" onClick={() => map.current?.showModal()}>
          <Icon name="map" /><span>目录全图</span>
        </button>
      </header>
      <main tabIndex={-1} data-board={board} data-current={active}>
        {chart && missing && <div className="notice" role="status">
          「{titles[chart]}」尚未显示。请检查数据状态或先完成该看板的选择，目录跳转不会执行操作。
        </div>}
        {children}
      </main>
      {showTop && <a className="frame-top" href={"#" + board} onClick={follow} title="返回看板顶部">↑</a>}
    </div>
    <dialog className="directory-map" ref={map} aria-labelledby="map-title">
      <DirectoryMap follow={follow} close={close} />
    </dialog>
  </div>;
}
