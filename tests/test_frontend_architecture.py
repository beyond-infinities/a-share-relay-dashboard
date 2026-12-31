from __future__ import annotations

import json
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_frontend_is_a_separate_vite_typescript_app():
    package = json.loads((ROOT / "frontend/package.json").read_text(encoding="utf-8"))
    assert package["scripts"]["build"] == "tsc -b && vite build"
    assert "react" in package["dependencies"]
    assert "echarts" in package["dependencies"]
    assert (ROOT / "frontend/src/App.tsx").is_file()
    assert (ROOT / "frontend/src/api/client.ts").is_file()
    assert (ROOT / "frontend/vite.config.ts").is_file()
    assert (ROOT / "frontend/tsconfig.json").is_file()


def test_frontend_uses_versioned_readonly_api_and_professional_chart():
    client = (ROOT / "frontend/src/api/client.ts").read_text(encoding="utf-8")
    chart = (ROOT / "frontend/src/components/ActivityStageChart.tsx").read_text(encoding="utf-8")
    deviation = (ROOT / "frontend/src/components/DeviationSpaceChart.tsx").read_text(encoding="utf-8")
    cycle = (ROOT / "frontend/src/components/CycleObservationPanel.tsx").read_text(encoding="utf-8")
    backend = (ROOT / "scripts/experience_frontend.py").read_text(encoding="utf-8")
    assert "/api/v1/home-relay" in client
    shared = (ROOT / "frontend/src/components/Chart.tsx").read_text(encoding="utf-8")
    assert "echarts.init" in shared and "chart.dispose()" in shared and "ResizeObserver" in shared
    assert "echarts/core" in shared and "echarts/charts" in shared
    assert all('import("./Chart")' in component for component in (chart, deviation))
    assert "row.paths" in deviation and "line_30" in deviation
    assert "signal" in client and "anomaly_space?.schema_version" in client
    assert 'chart="cycle"' in cycle
    assert "/api/v1/home-relay" in backend
    assert "/api/v1/market-context" in backend and "/api/v1/market-context" in client
    hook = (ROOT / "frontend/src/components/useMarketSnapshot.ts").read_text(encoding="utf-8")
    assert "controller.abort()" in hook and 'mode === "off"' in hook and "fetchSnapshot(" in hook
    app = (ROOT / "frontend/src/App.tsx").read_text(encoding="utf-8")
    assert "show_first_board" in app and "board_shape" in app

def test_relay_feedback_and_on_demand_daily_chart_use_market_only_contract():
    src = ROOT / "frontend/src"
    app = (src / "App.tsx").read_text(encoding="utf-8")
    feedback = (src / "components/RelayFeedback.tsx").read_text(encoding="utf-8")
    dialog = (src / "components/StockChartDialog.tsx").read_text(encoding="utf-8")
    chart = (src / "components/StockChart.tsx").read_text(encoding="utf-8")
    client = (src / "api/client.ts").read_text(encoding="utf-8")
    assert all(key in feedback for key in ("broken_high", "limit_up_failed", "limit_down", "prev_lb_sample_status"))
    assert "RelayFeedback" in app and "stock && <StockChartDialog" in app
    assert 'import("./StockChart")' in dialog and "fetchStockHistory(stock.code, date" in dialog
    assert "controller.abort()" in dialog and "selected?.status" in dialog
    assert "/api/v1/stock-kline" in client and "data.trade_date !== date" in client
    assert all(key in chart for key in ("CandlestickChart", "DataZoomComponent", "qfq_open", "amount_yi"))
    assert "POST" not in client and "fetch(" not in chart


def test_stock_sync_is_separate_from_chart_reads_and_tracks_the_submitted_job():
    components = ROOT / "frontend/src/components"
    dialog = (components / "StockChartDialog.tsx").read_text(encoding="utf-8")
    control = (components / "StockDailySync.tsx").read_text(encoding="utf-8")
    assert 'key={stock.code + "/" + date}' in dialog and "onWritten=" in dialog
    assert '"sync-launch"' not in dialog
    assert "pendingEstimates.has(stock.code)" in dialog and "pendingEstimates.add(stock.code)" in dialog
    assert "if (anomaly)" not in dialog.split("onConfirm=", 1)[1].split("onWritten=", 1)[0]
    assert control.index("onConfirm();") < control.index('"sync-launch"')
    assert "未联网补取" not in dialog
    assert 'onClick={() => void act(plan)}' in control and control.count('"sync-launch"') == 1
    assert '"sync-stock-plan"' in control and 'task: "stock"' in control
    assert "latest?.id === id" in control and "job.id === id" in control
    assert "request.current?.abort()" in control and 'job.status !== "completed"' in control
    assert 'if (write.rows) onWritten()' in control


def test_emotion_is_loaded_on_demand_with_distinct_timelines():
    src = ROOT / "frontend/src"
    app = (src / "App.tsx").read_text(encoding="utf-8")
    page = (src / "components/EmotionPage.tsx").read_text(encoding="utf-8")
    charts = (src / "components/EmotionCharts.tsx").read_text(encoding="utf-8")
    client = (src / "api/client.ts").read_text(encoding="utf-8")
    assert 'import("./components/EmotionPage")' in app and 'page === "emotion"' in app
    assert "/api/v1/emotion" in client and "day?.trade_date !== date" in client
    assert "fetchEmotion(date" in page and "controller.abort()" in page
    assert "day.rebuilt_counts" in page and "prev_lb_sample_status" in page
    assert "day.samples" in charts and "connectNulls: false" in charts
    assert "echarts.disconnect" in charts and "fetch(" not in charts


def test_rotation_uses_dated_readonly_endpoint_and_shared_stock_dialog():
    src = ROOT / "frontend/src"
    app = (src / "App.tsx").read_text(encoding="utf-8")
    page = (src / "components/RotationPage.tsx").read_text(encoding="utf-8")
    client = (src / "api/client.ts").read_text(encoding="utf-8")
    assert 'import("./components/RotationPage")' in app and 'page === "rotation"' in app
    assert "/api/v1/rotation" in client and "rotation_readonly" in client
    assert "fetchRotation(date" in page and "controller.abort()" in page
    assert "StockButton" in page and "group.codes.includes" in page
    assert "view.heat" in page and "view.dates" in page and "fetch(" not in page


def test_radar_loads_on_demand_and_binds_charts_to_candidate_day():
    src = ROOT / "frontend/src"
    app = (src / "App.tsx").read_text(encoding="utf-8")
    page = (src / "components/RadarPage.tsx").read_text(encoding="utf-8")
    charts = (src / "components/RadarCharts.tsx").read_text(encoding="utf-8")
    client = (src / "api/client.ts").read_text(encoding="utf-8")
    assert 'import("./components/RadarPage")' in app and 'page === "radar"' in app
    assert "radar && date && (payload || error)" in app
    assert "/api/v1/radar-day" in client and "data.day !== day" in client and "data.wave_ids" in client
    assert "fetchRadarDay(date, day, ids" in page and "controller.abort()" in page
    assert "StockChartDialog stock={stock} date={day}" in page
    assert "connectNulls: false" in charts and "slice(0, 6)" in charts and "fetch(" not in charts
    assert "symbolSize" in charts and "values[i - 1]" in charts and "values[i + 1]" in charts


def test_directory_is_a_single_catalog_with_unique_boards_and_shared_chart_titles():
    src = ROOT / "frontend/src"
    catalog = (src / "components/catalog.ts").read_text(encoding="utf-8")
    titles = dict(re.findall(r'(\w+): "([^"]+)"', catalog.split("export type ChartId")[0]))
    groups = re.findall(r'ids: \[([^\]]+)\]', catalog)
    members = [key for ids in groups for key in re.findall(r'"(\w+)"', ids)]
    entries = re.findall(r'(\w+): board\("[^"]+", ([^)]+)\)', catalog)
    boards = {name: re.findall(r'"(\w+)"', items) for name, items in entries}
    assert len(groups) == 4 and len(members) == len(set(members)) == 13
    assert set(members) == set(boards)
    assert all(charts and len(charts) == len(set(charts)) for charts in boards.values())
    assert set(titles) == {key for charts in boards.values() for key in charts}
    assert set(boards["overview"]) & set(boards["emotion"]) == {"summary", "comparison", "cycle"}
    for key, component, pages in (
        ("position", "PositionReview", {"overview": "App", "journal": "JournalPage", "trades": "TradesPage"}),
        ("cycle", "CycleObservationPanel", {"overview": "App", "emotion": "EmotionPage"}),
        ("comparison", "RelayComparison", {"overview": "App", "emotion": "EmotionPage"}),
    ):
        assert {name for name, charts in boards.items() if key in charts} == set(pages)
        mounted = {path.stem for path in src.rglob("*.tsx")
                   if f"<{component} " in path.read_text(encoding="utf-8")}
        assert mounted == set(pages.values())
    assert "backfill" in boards["sync"] and "waves" in boards["radar"]
    assert not any(token in catalog for token in ("import(", "fetch(", "workspace("))
    components = "\n".join(p.read_text(encoding="utf-8") for p in src.rglob("*.tsx"))
    headings = re.findall(r'<ChartTitle chart="(\w+)"', components)
    assert sorted(headings) == sorted(titles)
    for board in ("overview", "emotion"):
        assert f'<BoardCharts board="{board}"' in components
    assert "titles[chart]" in components and "titles[key]" in components


def test_board_navigation_keeps_legacy_links_guards_and_usage_scope():
    src = ROOT / "frontend/src"
    app = (src / "App.tsx").read_text(encoding="utf-8")
    directory = (src / "components/OverviewNav.tsx").read_text(encoding="utf-8")
    frame = (src / "components/PageFrame.tsx").read_text(encoding="utf-8")
    catalog = (src / "components/catalog.ts").read_text(encoding="utf-8")
    legacy = catalog.split("const legacy:", 1)[1].split("};", 1)[0]
    assert dict(re.findall(r'(\w+): "#(\w+)"', legacy)) == {
        "ladder": "ladder", "themes": "themes", "comparison": "comparison", "promotion": "feedback",
        "space": "space", "cycle": "cycle", "position": "position",
    }
    tracked = catalog.split("const trackedOverview", 1)[1].split(";", 1)[0]
    assert set(re.findall(r'"#(\w+)"', tracked)) == {"overview", "ladder", "feedback", "space"}
    assert 'board !== "events" && board !== "handbook"' in catalog
    assert 'board === "overview" && legacy[chart]' in catalog and 'board + "/" + chart' in catalog
    assert 'switching = routeFor(next).board !== page' in app
    assert app.index("switching && !canNavigate()") < app.index("usagePage(anchor, next)")
    assert "window.history.replaceState" in app and 'window.addEventListener("hashchange"' in app
    assert 'id === board && key === active' in directory and 'aria-expanded={show}' in directory
    assert 'chartLink(id, key)' in directory and "hiddenMatches" in directory
    assert 'routes.set("#" + board + "/" + chart' in catalog
    # The old short link and the full URL can resolve to the very same chart.
    assert "anchor={anchor}" in app and "[anchor, board, chart, jump, date]" in frame
    assert "exact.find(" in directory and "!e.nativeEvent.isComposing" in directory
    assert "MutationObserver" in frame and "resize.disconnect()" in frame and "observer.disconnect()" in frame
    assert 'aria-controls="directory"' in frame and "showModal()" in frame
    assert all(token not in directory + frame for token in ("workspace(", "fetch(", "dangerouslySetInnerHTML"))
    css = (src / "components/frame.css").read_text(encoding="utf-8")
    assert not re.search(r"^\s*header\s*\{[^}]*position:\s*sticky", css, re.M)
    assert "icon-" in directory and ".nav-icon.icon-arrow" in css
    assert ".panel:only-child" in css


def test_fullscreen_excludes_forms_whose_receipts_are_outside_the_panel():
    path = ROOT / "frontend/src/components/ChartTitle.tsx"
    source = path.read_text(encoding="utf-8")
    assert "zoom = standalone.has(chart)" in source
    assert "panel.showPopover()" in source and "panel.popover = null" in source
    zoomable = set(re.findall(r'"(\w+)"', source.split("new Set<ChartId>(", 1)[1].split(");", 1)[0]))
    assert {"promotion", "themes", "risk", "history"} <= zoomable
    assert not zoomable.intersection({"conditions", "backtest", "saved", "backfill", "unified",
                                     "maintenance", "notes", "importer", "trips"})


def test_market_wide_scan_stays_separate_from_home_projection():
    src = ROOT / "frontend/src"
    app = (src / "App.tsx").read_text(encoding="utf-8")
    page = (src / "components/AnomalyScanPage.tsx").read_text(encoding="utf-8")
    client = (src / "api/client.ts").read_text(encoding="utf-8")
    assert 'import("./components/AnomalyScanPage")' in app and 'page === "anomaly"' in app
    assert 'space: <AnomalyPanel' in app and "AnomalyPanel rows={payload.anomaly_space.rows}" in app
    assert "/api/v1/anomaly?" in client and "data.min10 !== min10" in client and "data.min30 !== min30" in client
    assert "r.steps.length !== 5" in client and "r.data_date" in client
    assert "controller.abort()" in page and "data.rows.filter(r => r.in_pool)" in page
    assert "row.steps.map" in page and "StockChartDialog stock={stock} date={data.trade_date}" in page


def test_journal_private_actions_are_lazy_and_separate_from_market_reads():
    src = ROOT / "frontend/src"
    app = (src / "App.tsx").read_text(encoding="utf-8")
    api = (src / "api/journal.ts").read_text(encoding="utf-8")
    page = (src / "components/JournalPage.tsx").read_text(encoding="utf-8")
    review = (src / "components/JournalReview.tsx").read_text(encoding="utf-8")
    assert 'import("./components/JournalPage")' in app and 'page === "journal"' in app
    assert "journal && ready" in app and "edit={edits[date]}" in app
    assert 'target="_blank" rel="noopener noreferrer"' in app
    assert '!local.saving && local.text === row.note' in page
    assert '"X-Frame-Options": "DENY"' in (ROOT / "frontend/vite.config.ts").read_text(encoding="utf-8")
    assert "/api/v1/journal" in api and "X-Relay-Journal" in api and "data.trade_date !== date" in api
    assert 'result.status !== "saved"' in api and "saveNote(date, text, edit.revision)" in page
    assert "edit?.text ?? data.note" in page and "onClick={save}" in page and "text={data.brief}" in page
    assert "fetchReview(date" in review and "controller.abort()" in review and "setTimeout(read, 3000)" in review
    assert "fetchJournal" not in review and "approval.revision === draft.revision" in review
    assert all(k not in page + review + api for k in ("localStorage", "sessionStorage", "dangerouslySetInnerHTML"))
    assert "journal" not in (src / "api/client.ts").read_text(encoding="utf-8")


def test_journal_handoff_is_a_locator_without_consent_or_private_text():
    component = (ROOT / "frontend/src/components/JournalReview.tsx").read_text(encoding="utf-8")
    prompt = component.split("const prompt =", 1)[1].split("return <aside", 1)[0]
    for token in ("${date}", "${chosen.section}", "${chosen.id}", "${d.revision}", "目标数据目录", "保持只读"):
        assert token in prompt
    for token in ("title", ".body", ".minutes", ".summary", ".thread", "我想追加", "授权保存"):
        assert token not in prompt
    assert "请先读取当日清单" in prompt and "接续语" in component
    assert "轻量版" in component and "不同的数据目录" in component
    assert 'thread && <a' in component and '"codex://threads/" + thread' in component
    assert '<JournalPage key={date}' in (ROOT / "frontend/src/App.tsx").read_text(encoding="utf-8")


def test_cycle_comparison_is_bound_to_selected_day_and_both_pages_use_the_panel():
    src = ROOT / "frontend/src"
    for module in ("App.tsx", "components/EmotionPage.tsx"):
        assert "<CycleObservationPanel" in (src / module).read_text(encoding="utf-8")
    panel = (src / "components/CycleObservationPanel.tsx").read_text(encoding="utf-8")
    assert "comparison?.as_of === observation.trade_date" in panel
    view = (src / "components/CycleComparison.tsx").read_text(encoding="utf-8")
    assert "fetch(" not in view and "workspace(" not in view and "dangerouslySetInnerHTML" not in view
    assert all(key in view for key in ("contributions", "history_only", "snapshot_only", "excluded_st", "unknown"))


def test_workspace_pages_share_private_transport_and_leave_home_readonly():
    src = ROOT / "frontend/src"
    nav = (src / "components/WorkspaceNav.tsx").read_text(encoding="utf-8")
    transport = (src / "api/workspace.ts").read_text(encoding="utf-8")
    assert all(token in transport for token in ("same-origin", "no-store", "X-Relay-Workspace", "body.kind !== action"))
    for name in ("ThemeLibrary", "TradesPage", "StrategyPage", "SyncPage", "SettingsPage", "HandbookPage"):
        assert f'import("./{name}")' in nav
        page = (src / f"components/{name}.tsx").read_text(encoding="utf-8")
        assert "workspace" in page and "fetch(" not in page
    handbook = (src / "components/HandbookPage.tsx").read_text(encoding="utf-8")
    assert '<details' in handbook and 'aria-pressed' in handbook and '"handbook", undefined' in handbook
    assert 'board !== "handbook"' in (src / "components/catalog.ts").read_text(encoding="utf-8")
    assert all(name not in handbook for name in ("dangerouslySetInnerHTML", "localStorage", "console.", ".local.md"))
    correction = (src / "components/Correction.tsx").read_text(encoding="utf-8")
    assert "revision:match.revision" in correction and "r.date!==date" in correction
    assert all(s in correction for s in ("usePageLeaveGuard(dirty, dirty && pending,", "discard()",
                                        "m.revision!==match.revision", "choose(e.target.value,true)", "write && review"))
    assert "if (!savedMessage && !canNavigate())" in (src / "App.tsx").read_text(encoding="utf-8")
    assert "value!==current || custom" in correction
    assert "!select(day)) event.preventDefault()" in (src / "components/MarketToolbar.tsx").read_text(encoding="utf-8")
    assert "workspace" not in (src / "api/client.ts").read_text(encoding="utf-8")
    trades = (src / "components/TradesPage.tsx").read_text(encoding="utf-8")
    assert 'note:trip.review_note ?? ""' in trades and 'value={fields.note}' in trades
    assert 'fields.get("note")' not in trades and '交易心得<textarea' in trades


def test_backtest_chart_belongs_to_one_report_and_pending_save_protects_the_page():
    components = ROOT / "frontend/src/components"
    strategy = (components / "StrategyPage.tsx").read_text(encoding="utf-8")
    guard = (components / "MarketToolbar.tsx").read_text(encoding="utf-8")
    assert '<Results key={test.token||test.savedId} rows={test.rows}' in strategy
    assert 'usePageLeaveGuard(!!test?.token, pending==="save",' in strategy
    assert '},"save")}>{test.token?' in strategy and "setPending(kind)" in strategy
    assert 'setTest({...test,token:"",savedId:receipt.run_id})' in strategy
    assert 'useUnsavedWarning(dirty || pending)' in guard
    assert 'pending || !window.confirm(message)' in guard and 'event.preventDefault()' in guard
    assert 'addEventListener("relay-before-navigate", guard)' in guard
    assert 'removeEventListener("relay-before-navigate", guard)' in guard


def test_ledger_retains_revision_scoped_drafts_and_locks_related_controls():
    folder = ROOT / "frontend/src/components"
    page = (folder / "TradesPage.tsx").read_text(encoding="utf-8")
    forms = (folder / "TradeEditor.tsx").read_text(encoding="utf-8")
    defense = (folder / "TradeDefense.tsx").read_text(encoding="utf-8")
    assert all(key in page for key in ('data.revision+":"+trip.id', 'drafts[draftKey]', 'd.note',
                                       'canLeaveReview()', 'usePageLeaveGuard(dirty, busy,', 'defense.saving', 'result.inserted>0'))
    assert 'relay-before-navigate' in (folder.parent / "App.tsx").read_text(encoding="utf-8")
    assert 'disabled={busy}' in forms and '<fieldset' in forms and 'setReading(true)' in forms
    assert 'locked' in defense and 'track({dirty:open&&dirty,saving})' in defense
    for source in (page, forms, defense):
        assert all(k not in source for k in ('localStorage', 'sessionStorage', 'dangerouslySetInnerHTML', 'console.'))


def test_trip_review_distinguishes_selected_fills_from_stock_chart():
    components = ROOT / "frontend/src/components"
    page = (components / "TradesPage.tsx").read_text(encoding="utf-8")
    review = (components / "TripEvidence.tsx").read_text(encoding="utf-8")
    assert "同股全部成交（含其他回合）" in page and "未结算" in page
    assert '<TripEvidence id={trip.id} code={trip.code} revision={revision}' in page
    assert 'workspace<Evidence>("trade-review"' in review and "fetch(" not in review
    assert all(part in review for part in ("data.id !== id", "data.code !== code", "data.revision !== revision",
                                           "abort.signal.aborted", "流水时间", "计入股数", "单笔无法判定"))


def test_selected_day_relay_comparison_is_shared_and_read_only():
    src = ROOT / "frontend/src"
    for name in ("App.tsx", "components/EmotionPage.tsx"):
        assert '<RelayComparison key={date} date={date}' in (src / name).read_text(encoding="utf-8")
    panel = (src / "components/RelayComparison.tsx").read_text(encoding="utf-8")
    api = (src / "api/relayComparison.ts").read_text(encoding="utf-8")
    assert "fetch(" not in panel and "controller.abort()" in panel and "data?.trade_date === date" in panel
    assert '"/api/v1/relay-comparison?' in api and "data.trade_date !== date" in api and "data.read_only !== true" in api
    assert "共同样本" in panel and "全市场可核复牌" in panel and "不参与评分" in panel


def test_defense_is_explicit_private_and_distinguishes_recall():
    ui = ROOT / "frontend/src/components"
    assert "<TradeDefense id={trip.id}" in (ui / "TradesPage.tsx").read_text(encoding="utf-8")
    panel = (ui / "TradeDefense.tsx").read_text(encoding="utf-8")
    assert all(s in panel for s in ("同期记录", "事后回忆", "记不清", "仅作今天对照", "引用有变",
                                    "trade-defense-save", "stamp:view.stamp", "c.abort()", "last.answers"))
    assert "fetch(" not in panel and "localStorage" not in panel and "dangerouslySetInnerHTML" not in panel
    assert "切换到其他成交" in panel and "ledger.execution.state===" in panel


def test_calendar_has_only_an_explicit_remote_action():
    folder = ROOT / "frontend/src/components"
    page = (folder / "EventCalendar.tsx").read_text(encoding="utf-8")
    assert '"#events"' in (folder / "WorkspaceNav.tsx").read_text(encoding="utf-8")
    assert 'board !== "events"' in (folder / "catalog.ts").read_text(encoding="utf-8")
    assert page.count('"calendar-fed"') == 1 and '"calendar-fed",{fetch:true}' in page
    assert "onClick={refresh}" in page and "提前天数" in page and "美国东部日期" in page
    assert not any(s in page for s in ["dangerouslySetInnerHTML", "setInterval", "localStorage", "fetch("])


def test_backfill_is_previewed_separately_and_daily_is_guarded():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "frontend" / "src" / "components"
    form = (root / "HistoryBackfill.tsx").read_text(encoding="utf-8")
    page = (root / "SyncPage.tsx").read_text(encoding="utf-8")
    assert 'workspace<Plan>("sync-backfill-plan"' in form and 'type="date"' in form
    assert "submit({start:p.start, end:p.end, direct:p.direct, revision:p.revision})" in form
    assert "sync-launch" not in form and "confirm(plan)" in form
    assert "clear();setStart" in form and "clear();setEnd" in form and "signal.aborted" in form
    assert "clock?.daily_ready" in page and "disabled={locked||dailyBlocked" in page
    assert 'submit("backfill",range)' in page and "去历史数据回补" in page
