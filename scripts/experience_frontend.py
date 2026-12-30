"""Run the dashboard and its isolated journal endpoints on localhost."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import socket
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from src.experience_anomaly import load_anomaly_readonly
from src.experience_emotion import load_emotion_readonly
from src.experience_relay_comparison import load_relay_comparison
from src.short_feedback import load_short_feedback
from src.experience_radar import load_radar_day_readonly, load_radar_readonly
from src.experience_rotation import load_rotation_readonly
from src.experience_kline import load_stock_chart_readonly
from src.config import DEFAULT_HTTP_PORT, LocalConfig, get_default_history_db_path, get_default_market_db_path, load_local_config
from src.experience_journal import Journal, JournalError
from src.experience_workspace import Workspace, WorkspaceError
from src.review_report import _unique_fields
from src.storage.duckdb_core import history_read_request
from src.experience_context import read_snapshot
from src.experience_study import load_study
from src.experience_readonly import (
    build_home_relay_payload,
    snapshot_cycle,
    load_concept_tags_readonly,
    load_anomaly_space_readonly,
    load_theme_observations_readonly,
    payload_json,
)


FRONTEND_DIST = Path(__file__).resolve().parents[1] / "frontend" / "dist"
JOURNAL = "/api/v1/journal"
WORKSPACE = "/api/v1/workspace/"
JOURNAL_WRITES = {f"{JOURNAL}/{action}": action for action in ("note", "draft", "intraday", "plan")}


HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>A股短线复盘台 · 独立前端试点</title>
  <style>
    :root { color-scheme: dark; font-family: "Segoe UI", "Microsoft YaHei", sans-serif; }
    body { margin: 0; background: #0b1120; color: #e5e7eb; }
    main { max-width: 1320px; margin: 0 auto; padding: 28px 22px 50px; }
    header { display: flex; justify-content: space-between; gap: 18px; align-items: end; margin-bottom: 20px; }
    h1 { margin: 0; font-size: 28px; } h2 { margin: 0 0 12px; font-size: 18px; }
    .muted { color: #94a3b8; font-size: 13px; } .badge { border-radius: 999px; padding: 4px 9px; background: #12365a; color: #7dd3fc; font-size: 12px; }
    .toolbar, .panel { background: #111827; border: 1px solid #243244; border-radius: 14px; padding: 16px; margin-bottom: 16px; }
    .toolbar { display: grid; grid-template-columns: repeat(6, minmax(105px, 1fr)); gap: 10px; align-items: end; }
    label { display: grid; gap: 5px; color: #94a3b8; font-size: 12px; } input, select, button { box-sizing: border-box; width: 100%; border: 1px solid #334155; border-radius: 8px; padding: 8px 9px; background: #0f172a; color: #e5e7eb; }
    button { cursor: pointer; background: #0e7490; border-color: #0891b2; font-weight: 600; } button:hover { background: #155e75; }
    .checkbox { display: flex; align-items: center; gap: 7px; height: 34px; } .checkbox input { width: auto; }
    .status { padding: 10px 12px; border-radius: 9px; background: #172033; margin-bottom: 16px; }
    .status.missing { background: #3b241b; color: #fed7aa; }
    .cards { display: grid; grid-template-columns: repeat(6, minmax(120px, 1fr)); gap: 10px; margin-bottom: 16px; }
    .card { background: #111827; border: 1px solid #243244; border-radius: 12px; padding: 13px; } .card strong { display: block; font-size: 23px; margin-top: 5px; }
    .grid { display: grid; grid-template-columns: 1.25fr .75fr; gap: 16px; } .section { margin-top: 16px; }
    table { width: 100%; border-collapse: collapse; font-size: 13px; } th, td { text-align: left; border-bottom: 1px solid #243244; padding: 9px 7px; white-space: nowrap; } th { color: #94a3b8; font-weight: 500; }
    .scroll { overflow-x: auto; } .risk { display: grid; gap: 8px; } .risk-row { display: flex; justify-content: space-between; gap: 12px; padding: 9px 10px; border-radius: 8px; background: #172033; }
    .positive { color: #fca5a5; } .negative { color: #86efac; } .empty { color: #94a3b8; padding: 15px 0; }
    @media (max-width: 900px) { header, .grid { display: block; } .toolbar { grid-template-columns: repeat(2, 1fr); } .cards { grid-template-columns: repeat(3, 1fr); } header > div:last-child { margin-top: 10px; } }
  </style>
</head>
<body>
<main>
  <header>
    <div><div class="muted">D16 · 首页与连板梯队</div><h1>A股短线复盘台</h1></div>
    <div><span class="badge">只读独立前端试点 · 兼容页</span><div id="data-meta" class="muted" style="margin-top:8px">正在读取本地快照…</div></div>
  </header>
  <section class="toolbar" aria-label="筛选条件">
    <label>复盘日期<input id="trade-date" inputmode="numeric" maxlength="8" placeholder="YYYYMMDD"></label>
    <label>最低连板<select id="min-lianban"><option value="1">1 板</option><option value="2" selected>2 板</option><option value="3">3 板</option><option value="4">4 板</option></select></label>
    <label>概念标签<input id="concept" placeholder="可选"></label>
    <label>行业<input id="industry" placeholder="可选"></label>
    <label>板型<input id="board-shape" placeholder="可选"></label>
    <div><label class="checkbox"><input id="show-first-board" type="checkbox">展开首板</label><button id="reload" type="button">刷新只读快照</button></div>
  </section>
  <div id="status" class="status">正在加载…</div>
  <section id="cards" class="cards"></section>
  <section class="panel"><h2>题材观察</h2><div class="muted" style="margin-bottom:10px">活跃度、资金证据和波段阶段分开显示，缺证留待核。</div><div id="theme-observation" class="scroll"></div></section>
  <section class="panel"><h2>双层周期观察</h2><div class="muted" style="margin-bottom:10px">市场大周期与题材新旧周期分开，主升需持续性证据。</div><div id="cycle-observation" class="scroll"></div></section>
  <section class="panel"><h2>高标异动空间观察</h2><div class="muted" style="margin-bottom:10px">盘中和收盘显示原始距离与回落幅度，不做自动评级。</div><div id="anomaly-space" class="scroll"></div></section>
  <section class="panel"><h2>今日高标</h2><div id="high-board" class="scroll"></div></section>
  <section class="panel"><h2>当日归因</h2><div class="muted">本页只读。需要纠正时，请在新版「行情总览」中核对股票和原题材后保存。</div></section>
  <div class="grid">
    <section class="panel"><h2>连板梯队</h2><div id="ladder" class="scroll"></div><div class="section"><h2>晋级漏斗</h2><div id="funnel" class="scroll"></div></div></section>
    <section class="panel"><h2>风险池</h2><div id="risk"></div><div class="section"><h2>首板</h2><div id="first-board" class="scroll"></div></div></section>
  </div>
</main>
<script>
const $ = (id) => document.getElementById(id);
const fmt = (value, fallback = "—") => value === null || value === undefined || value === "" ? fallback : value;
const pctClass = (value) => Number(value) >= 0 ? "positive" : "negative";
function escapeHtml(value) { return String(fmt(value, "")).replace(/[&<>\"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'\"':"&quot;", "'":"&#39;"}[c])); }
const percent = value => Number.isFinite(value) ? escapeHtml(value) + "%" : "待核";
function renderCards(home) {
  const entries = [["涨停家数", home.zt_count], ["连板股", home.lianban_count], ["最高板", home.max_height], ["跌停家数", home.dt_count], ["炸板率", home.zb_rate == null ? null : `${home.zb_rate}%`], ["情绪", home.emotion_phase || home.emotion_score]];
  $("cards").innerHTML = entries.map(([name, value]) => `<div class="card"><span class="muted">${name}</span><strong>${escapeHtml(value)}</strong></div>`).join("");
}
function table(headers, rows, renderRow) {
  if (!rows || !rows.length) return `<div class="empty">当前筛选没有可展示样本</div>`;
  return `<table><thead><tr>${headers.map((h) => `<th>${h}</th>`).join("")}</tr></thead><tbody>${rows.map(renderRow).join("")}</tbody></table>`;
}
function renderRelay(relay) {
  const ladder = relay.ladder || [];
  const maxBoard = ladder.length ? Math.max(...ladder.map((row) => Number(row.lianban_count) || 0)) : 0;
  const highBoard = ladder.filter((row) => Number(row.lianban_count) === maxBoard);
  $("high-board").innerHTML = table(["板数", "代码", "名称", "行业", "概念标签", "当日归因", "监管"], highBoard, (r) => `<tr><td>${escapeHtml(r.lianban_count)}</td><td>${escapeHtml(r.code)}</td><td>${escapeHtml(r.name)}</td><td>${escapeHtml(r.industry)}</td><td>${escapeHtml((r.concept_tags || []).join("、"))}</td><td>${escapeHtml((r.daily_attribution || []).join("、"))}</td><td>${escapeHtml(r.anomaly_badge)}</td></tr>`);
  $("ladder").innerHTML = table(["板数", "代码", "名称", "行业", "概念标签", "当日归因", "板型", "监管"], ladder, (r) => `<tr><td>${escapeHtml(r.lianban_count)}</td><td>${escapeHtml(r.code)}</td><td>${escapeHtml(r.name)}</td><td>${escapeHtml(r.industry)}</td><td>${escapeHtml((r.concept_tags || []).join("、"))}</td><td>${escapeHtml((r.daily_attribution || []).join("、"))}</td><td>${escapeHtml(r.board_shape)}</td><td>${escapeHtml(r.anomaly_badge)}</td></tr>`);
  $("funnel").innerHTML = table(["层级", "样本", "晋级", "晋级率", "平均涨幅"], relay.funnel, (r) => `<tr><td>${escapeHtml(r.tier_label)}</td><td>${escapeHtml(r.from_count)}</td><td>${escapeHtml(r.promoted_count)}</td><td>${percent(r.promotion_rate)}</td><td class="${pctClass(r.avg_pct)}">${percent(r.avg_pct)}</td></tr>`);
  $("first-board").innerHTML = table(["代码", "名称", "行业", "概念标签", "当日归因", "板型"], relay.first_board, (r) => `<tr><td>${escapeHtml(r.code)}</td><td>${escapeHtml(r.name)}</td><td>${escapeHtml(r.industry)}</td><td>${escapeHtml((r.concept_tags || []).join("、"))}</td><td>${escapeHtml((r.daily_attribution || []).join("、"))}</td><td>${escapeHtml(r.board_shape)}</td></tr>`);
  const risk = relay.risk || {};
  const groups = [["断板高标", risk.broken_high], ["炸板", risk.limit_up_failed], ["跌停", risk.limit_down]];
  $("risk").innerHTML = groups.map(([label, items]) => `<div><div class="muted" style="margin:8px 0 5px">${label} · ${(items || []).length}</div>${(items || []).length ? (items || []).map((r) => `<div class="risk-row"><span>${escapeHtml(r.code)} ${escapeHtml(r.name)}</span><span class="${pctClass(r.pct_chg)}">${percent(r.pct_chg)}</span></div>`).join("") : `<div class="empty">暂无</div>`}</div>`).join("");
}
function renderThemeObservation(observation) {
  const rows = observation && observation.rows ? observation.rows : [];
  $("theme-observation").innerHTML = table(["题材", "活跃度", "资金方向", "阶段", "证据状态", "提示"], rows, (r) => `<tr><td>${escapeHtml(r.concept_name)}</td><td>${escapeHtml(r.activity?.zt_count)} 涨停 · ${escapeHtml(r.activity?.lianban_count)} 连板</td><td>${escapeHtml(r.funds?.direction)}</td><td>${escapeHtml(r.stage)}</td><td>${escapeHtml(r.funds?.status === "pending" ? "待核" : "已提供")}</td><td>${escapeHtml((r.alerts || []).join("；"))}</td></tr>`);
}
function renderCycleObservation(observation) {
  const market = observation && observation.cycles ? (observation.cycles.market || {}) : {};
  const rows = [{
    scope: "市场整体",
    phase: market.phase || "待核",
    small: market.small_phase || "待核",
    confirmed: market.confirmed ? "已满足" : "候选/待核",
    support: (market.support || []).join("；"),
    counter: (market.counter_evidence || []).join("；"),
    unmet: (market.unmet || []).join("；"),
    missing: (market.missing || []).join("、"),
  }];
  $("cycle-observation").innerHTML = table(["范围", "大周期", "小周期", "确认状态", "支持证据", "反证", "未满足", "缺项"], rows, (r) => `<tr><td>${escapeHtml(r.scope)}</td><td>${escapeHtml(r.phase)}</td><td>${escapeHtml(r.small)}</td><td>${escapeHtml(r.confirmed)}</td><td>${escapeHtml(r.support)}</td><td>${escapeHtml(r.counter)}</td><td>${escapeHtml(r.unmet)}</td><td>${escapeHtml(r.missing)}</td></tr>`);
}
function renderAnomalySpace(observation) {
  const rows = observation && observation.rows ? observation.rows : [];
  const group = r => r.status !== "ready" ? "待核" : [
    r.first_start && "首板 T+" + r.first_start, r.pair_start && "两板始于 T+" + r.pair_start
  ].filter(Boolean).join(" / ") || "完整路径未见";
  $("anomaly-space").innerHTML = table(
    ["代码", "板数", "10日原始偏离", "30日原始偏离", "T+1空间", "收盘距离", "收盘回落", "盘中距离", "盘中回落", "未触线分组"],
    rows, r => `<tr><td>${escapeHtml(r.code)} ${escapeHtml(r.name)}</td><td>${escapeHtml(r.lianban_count)}</td>
      <td>${percent(r.raw_deviation_10d_pct)}</td><td>${percent(r.raw_deviation_30d_pct)}</td>
      <td>${percent(r.trigger_line_headroom_pct)}</td><td>${percent(r.distance?.close_pct)}</td>
      <td>${percent(r.pullback?.close_pct)}</td><td>${percent(r.distance?.intraday_pct)}</td>
      <td>${percent(r.pullback?.intraday_pct)}</td><td>${escapeHtml(group(r))}</td></tr>`
  );
}
let revision = 0;
async function load() {
  const current = ++revision;
  const params = new URLSearchParams();
  const date = $("trade-date").value.trim(); if (date) params.set("date", date);
  params.set("min_lianban", $("min-lianban").value); params.set("concept", $("concept").value.trim()); params.set("industry", $("industry").value.trim()); params.set("board_shape", $("board-shape").value.trim()); params.set("show_first_board", $("show-first-board").checked ? "1" : "0");
  history.replaceState(null, "", `?classic=1&${params.toString()}`);
  $("status").textContent = "正在读取本地只读快照…"; $("status").className = "status";
  try {
    const response = await fetch(`/api/home-relay?${params.toString()}`, {cache: "no-store"});
    const payload = await response.json(); if (current !== revision) return; if (!response.ok) throw new Error(payload.error || "接口读取失败");
    if (payload.trade_date && !$("trade-date").value) $("trade-date").value = payload.trade_date;
    $("data-meta").textContent = payload.trade_date ? `数据日 ${payload.trade_date} · ${payload.read_only ? "只读" : "未知"}` : "未找到本地快照";
    if (payload.status === "missing") { $("status").textContent = `暂无 ${payload.trade_date || "目标日"} 快照，接口保留页面外壳。`; $("status").className = "status missing"; $("cards").innerHTML = ""; renderThemeObservation(payload.theme_observation); renderCycleObservation(payload.cycle_observation); renderAnomalySpace(payload.anomaly_space); renderRelay({ladder: [], funnel: [], first_board: [], risk: {}}); return; }
    $("status").textContent = "已加载本地日快照，归因仅供查看。"; renderCards(payload.home || {}); renderThemeObservation(payload.theme_observation); renderCycleObservation(payload.cycle_observation); renderAnomalySpace(payload.anomaly_space); renderRelay(payload.relay || {});
  } catch (error) {
    if (current !== revision) return;
    for (const id of ["cards", "ladder", "first-board", "high-board", "risk", "funnel", "theme-observation", "cycle-observation", "anomaly-space"]) {
      if ($(id)) $(id).replaceChildren();
    }
    $("data-meta").textContent = "快照待核";
    $("status").textContent = `读取失败：${error.message}`; $("status").className = "status missing"; }
}
const query = new URLSearchParams(location.search); ["trade-date", "concept", "industry", "board-shape"].forEach((key) => { const value = query.get(key) || query.get({"trade-date":"date","board-shape":"board_shape"}[key] || key); if (value) $(key).value = value; }); if (query.get("min_lianban")) $("min-lianban").value = query.get("min_lianban"); $("show-first-board").checked = query.get("show_first_board") === "1";
$("reload").addEventListener("click", load); ["min-lianban", "concept", "industry", "board-shape", "show-first-board"].forEach((id) => $(id).addEventListener("change", load)); $("trade-date").addEventListener("keydown", (event) => { if (event.key === "Enter") load(); }); load();
</script>
</body>
</html>"""


def _int_param(params: dict[str, list[str]], name: str, default: int) -> int:
    try:
        return max(1, min(20, int(params.get(name, [str(default)])[0])))
    except (TypeError, ValueError):
        return default


def _bool_param(params: dict[str, list[str]], name: str) -> bool:
    return params.get(name, [""])[0].strip().lower() in {"1", "true", "yes", "on"}


def _attach_concept_tags(data: dict[str, Any] | None, history_db_path: Path) -> dict[str, Any] | None:
    if not data:
        return data
    frames = [data.get("zt_pool"), data.get("prev_zt_pool")]
    codes = [str(row["code"]) for frame in frames if hasattr(frame, "to_dict") for row in frame.to_dict(orient="records")]
    tag_map = load_concept_tags_readonly(codes, history_db_path)
    if not tag_map:
        return data
    for key in ("zt_pool", "prev_zt_pool"):
        frame = data.get(key)
        if not hasattr(frame, "copy"):
            continue
        enriched = frame.copy()
        if "code" in enriched:
            enriched["_concept_list"] = enriched["code"].astype(str).str.zfill(6).map(
                lambda code: tag_map.get(code, [])
            )
        data[key] = enriched
    return data


def build_api_payload(
    query: str,
    db_path: Path | str | None = None,
    history_db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Build the same JSON response used by ``/api/home-relay`` without a socket."""
    params = parse_qs(query, keep_blank_values=True)
    path = Path(db_path) if db_path is not None else get_default_market_db_path()
    concept_path = Path(history_db_path) if history_db_path is not None else get_default_history_db_path()
    requested_date = params.get("date", [""])[0].strip()
    context, data = read_snapshot(path, requested_date)
    trade_date = context["trade_date"]
    with history_read_request(concept_path):
        data = _attach_concept_tags(data, concept_path)
        theme_observation = load_theme_observations_readonly(trade_date, concept_path)
        cycle_observation = snapshot_cycle(data, trade_date, theme_observation.get("rows", []), concept_path)
        candidate_rows = []
        if data is not None and hasattr(data.get("zt_pool"), "to_dict"):
            candidate_rows = data["zt_pool"].to_dict(orient="records")
        anomaly_space = load_anomaly_space_readonly(trade_date, candidate_rows, concept_path)
    return build_home_relay_payload(
        data,
        trade_date,
        min_lianban=_int_param(params, "min_lianban", 2),
        concept=params.get("concept", [""])[0].strip(),
        industry=params.get("industry", [""])[0].strip(),
        board_shape=params.get("board_shape", [""])[0].strip(),
        show_first_board=_bool_param(params, "show_first_board"),
        theme_observation=theme_observation,
        anomaly_space=anomaly_space,
        cycle_observation=cycle_observation,
    ) | {key: context[key] for key in ("navigation", "pool_issues")}


class ExperienceRequestHandler(BaseHTTPRequestHandler):
    """Local dashboard snapshots and separately scoped workspace actions."""

    db_path: Path = get_default_market_db_path()
    history_db_path: Path = get_default_history_db_path()
    server_version = "RelayExperience/1.2"
    journal: Journal
    workspace: Workspace
    asset_root: Path | None = None
    checked_assets: dict[str, bytes] | None = None

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send(self, body: bytes, content_type: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        try:
            self.end_headers()
            self.wfile.write(body)
        except ConnectionError:
            # A tab switch cancels the old response. Never run the handler twice.
            self.close_connection = True

    def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
        self._send(payload_json(payload).encode("utf-8"), "application/json; charset=utf-8", status)

    def _send_frontend_asset(self, path: str) -> bool:
        name = path.lstrip("/")
        if self.checked_assets is not None:
            body = self.checked_assets.get(name)
            if body is None:
                return False
            suffix = Path(name).suffix
        else:
            root = (self.asset_root or FRONTEND_DIST).resolve()
            candidate = (root / name).resolve()
            if not candidate.is_relative_to(root) or not candidate.is_file():
                return False
            body = candidate.read_bytes()
            suffix = candidate.suffix
        content_types = {
            ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8", ".json": "application/json; charset=utf-8",
            ".svg": "image/svg+xml", ".png": "image/png", ".ico": "image/x-icon",
        }
        self._send(body, content_types.get(suffix.lower(), "application/octet-stream"))
        return True

    def _post_body(self, limit_mb: int) -> bytes | None:
        # Drain bounded bodies even before rejecting a route. Unread bytes can
        # reset the connection on Windows and hide the error from old clients.
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if (len(self.headers.get_all("Content-Length", [])) != 1
                    or self.headers.get("Transfer-Encoding") or not 0 < length <= limit_mb * 1024 * 1024):
                return None
            self.connection.settimeout(10)
            body = self.rfile.read(length)
            return body if len(body) == length else None
        except (ValueError, OSError):
            return None

    def _private_request(self, action: str, query: str, *, workspace: bool = False) -> None:
        header = "X-Relay-Workspace" if workspace else "X-Relay-Journal"
        invalid = "invalid" if workspace else "invalid_journal_request"
        host = self.headers.get("Host", "")
        origins = self.headers.get_all("Origin", [])
        write = self.command == "POST"
        port = self.server.server_port
        if write:
            body = self._post_body(32 if workspace and action == "trade-import" else 1)
            if body is None:
                self._send_json({"error": invalid}, 400)
                return
        if (host not in {f"127.0.0.1:{port}", f"localhost:{port}", "127.0.0.1:5173"}
                or len(self.headers.get_all("Host", [])) != 1
                or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"
                or self.headers.get_all(header) != ["1"]
                or ((write or origins) and origins != [f"http://{host}"])):
            self._send_json({"error": "workspace_forbidden" if workspace else "journal_forbidden"}, 403)
            return
        try:
            if write:
                if query or self.headers.get_content_type() != "application/json":
                    raise ValueError
                args = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields)
            else:
                args = {k: v[0] for k, v in parse_qs(query, max_num_fields=1, keep_blank_values=True,
                                                     strict_parsing=True).items()}
        except (ValueError, RecursionError):
            self._send_json({"error": invalid}, 400)
            return
        try:
            if write and (not workspace or action in self.workspace.writes):
                # Custom launchers can use make_handler without run_server.
                if self.workspace.config != self.workspace._startup:
                    raise WorkspaceError("unpaired", 403)
                if not workspace:
                    self.workspace.check_write()
            service = self.workspace if workspace else self.journal
            payload = service.request(action, args)
            body = payload_json(payload).encode("utf-8")
        except WorkspaceError as exc:
            error = {"error": exc.code}
            if (workspace and action in ("strategy-probe", "strategy-backtest")
                    and exc.code == "no_sample" and exc.evidence_note):
                error["evidence_note"] = exc.evidence_note
            self._send_json(error, exc.status)
        except JournalError as exc:
            self._send_json({"error": "journal_rejected"}, exc.status)
        except Exception:
            # Keep local file names, exceptions and private text out of HTTP errors.
            self._send_json({"error": "workspace_unavailable" if workspace else "journal_unavailable"}, 503)
        else:
            self._send(body, "application/json; charset=utf-8")

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
        parsed = urlparse(self.path)
        if parsed.path in (JOURNAL, JOURNAL + "/review", JOURNAL + "/plans") and not parsed.params:
            self._private_request(parsed.path.rsplit("/", 1)[1], parsed.query)
            return
        if parsed.path.startswith(WORKSPACE) and parsed.path[len(WORKSPACE):] in self.workspace.reads and not parsed.params:
            self._private_request(parsed.path[len(WORKSPACE):], parsed.query, workspace=True)
            return
        if parsed.path in {"/", "/experience/", "/index.html"}:
            classic = parse_qs(parsed.query).get("classic") == ["1"]
            if not classic and self._send_frontend_asset("index.html"):
                return
            self._send(HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if parsed.path == "/healthz":
            self._send_json(
                {
                    "ok": True,
                    "read_only": False,
                    "kind": "home_relay_readonly",
                    "write_paths": [*JOURNAL_WRITES,
                                    *(WORKSPACE + key for key in sorted(self.workspace.writes))],
                }
            )
            return
        if parsed.path.startswith("/assets/") and self._send_frontend_asset(parsed.path):
            return
        if parsed.path == "/api/v1/anomaly":
            try:
                params = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=3, strict_parsing=True)
                if ("date" not in params or set(params) - {"date", "min10", "min30"}
                        or any(len(values) != 1 for values in params.values())):
                    raise ValueError
                result = load_anomaly_readonly(
                    params["date"][0], self.db_path, self.history_db_path,
                    float(params.get("min10", ["65"])[0]), float(params.get("min30", ["150"])[0]),
                )
            except ValueError:
                self._send_json({"error": "invalid_anomaly_query"}, 400)
                return
            self._send_json(result)
            return
        if parsed.path in {"/api/v1/radar", "/api/v1/radar-day"}:
            try:
                params = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=122, strict_parsing=True)
                if len(params.get("date", [])) != 1:
                    raise ValueError
                date = params["date"][0]
                if parsed.path == "/api/v1/radar" and set(params) == {"date"}:
                    result = load_radar_readonly(date, self.history_db_path)
                elif (parsed.path == "/api/v1/radar-day" and set(params) == {"date", "day", "wave"}
                      and len(params["day"]) == 1):
                    result = load_radar_day_readonly(date, params["day"][0], params["wave"], self.history_db_path)
                else:
                    raise ValueError
            except ValueError:
                self._send_json({"error": "invalid_radar_query"}, 400)
                return
            self._send_json(result)
            return
        if parsed.path == "/api/v1/topic-study":
            try:
                params = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=3, strict_parsing=True)
                if set(params) != {"date", "mode", "target"}:
                    raise ValueError
                result = load_study(params["date"][0], params["mode"][0], params["target"][0], self.db_path)
            except ValueError:
                self._send_json({"error": "invalid_study_query"}, 400)
                return
            self._send_json(result)
            return
        readers = {"/api/v1/emotion": load_emotion_readonly, "/api/v1/rotation": load_rotation_readonly,
                   "/api/v1/short-feedback": load_short_feedback,
                   "/api/v1/relay-comparison": load_relay_comparison}
        if parsed.path in readers:
            view = parsed.path.rsplit("/", 1)[1]
            reader = readers[parsed.path]
            params = parse_qs(parsed.query, keep_blank_values=True)
            try:
                if set(params) != {"date"} or len(params["date"]) != 1:
                    raise ValueError
                result = reader(params["date"][0], self.db_path, self.history_db_path)
            except ValueError:
                self._send_json({"error": f"invalid_{view}_query"}, 400)
                return
            self._send_json(result)
            return
        if parsed.path == "/api/v1/stock-kline":
            params = parse_qs(parsed.query, keep_blank_values=True)
            try:
                if set(params) != {"code", "date"} or any(len(values) != 1 for values in params.values()):
                    raise ValueError("invalid_chart_query")
                result = load_stock_chart_readonly(params["code"][0], params["date"][0], self.history_db_path)
            except ValueError:
                self._send_json({"error": "invalid_chart_query"}, 400)
                return
            self._send_json(result)
            return
        try:
            if parsed.path == "/api/v1/market-context":
                params = parse_qs(parsed.query, keep_blank_values=True, max_num_fields=1, strict_parsing=True)
                if set(params) - {"date"}:
                    raise ValueError
                result, _ = read_snapshot(self.db_path, params.get("date", [""])[0], context_only=True)
            elif parsed.path in {"/api/home-relay", "/api/v1/home-relay"}:
                result = build_api_payload(parsed.query, self.db_path, self.history_db_path)
            else:
                self._send_json({"error": "not_found"}, 404)
                return
        except ValueError:
            self._send_json({"error": "invalid_market_query"}, 400)
        except (OSError, sqlite3.Error):
            self._send_json({"error": "market_unavailable"}, 503)
        else:
            self._send_json(result)

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
        parsed = urlparse(self.path)
        if parsed.path in JOURNAL_WRITES and not parsed.params:
            self._private_request(JOURNAL_WRITES[parsed.path], parsed.query)
            return
        if parsed.path.startswith(WORKSPACE) and parsed.path[len(WORKSPACE):] in self.workspace.posts and not parsed.params:
            self._private_request(parsed.path[len(WORKSPACE):], parsed.query, workspace=True)
            return
        if parsed.path == "/api/attribution-corrections":
            self._post_body(1)
            self._send_json({"error": "classic_read_only"}, 410)
            return
        self._send_json({"error": "not_found"}, 404)


def make_handler(
    db_path: Path | str | None = None,
    history_db_path: Path | str | None = None,
    *,
    workspace_type: type[Workspace] = Workspace,
    asset_root: Path | None = None,
) -> type[ExperienceRequestHandler]:
    """Bind the service and its build at startup. Never discover plugins from requests."""
    class BoundExperienceRequestHandler(ExperienceRequestHandler):
        pass

    config = load_local_config()
    BoundExperienceRequestHandler.db_path = Path(db_path) if db_path is not None else config.market_db_path
    BoundExperienceRequestHandler.history_db_path = (
        Path(history_db_path) if history_db_path is not None else config.history_db_path
    )
    paths = (BoundExperienceRequestHandler.db_path, BoundExperienceRequestHandler.history_db_path, config)
    BoundExperienceRequestHandler.journal = Journal(*paths)
    BoundExperienceRequestHandler.workspace = workspace_type(*paths)
    BoundExperienceRequestHandler.asset_root = asset_root.resolve(strict=True) if asset_root else None
    return BoundExperienceRequestHandler


class LoopbackHTTPServer(ThreadingHTTPServer):
    """Prevent two Windows dashboard processes from listening at the same address."""

    def server_bind(self) -> None:
        if sys.platform == "win32":
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def run_server(
    host: str = "127.0.0.1",
    port: int = DEFAULT_HTTP_PORT,
    db_path: Path | str | None = None,
    history_db_path: Path | str | None = None,
    *,
    open_browser: bool = False,
    checked_assets: dict[str, bytes] | None = None,
    checked_config: LocalConfig | None = None,
) -> None:
    if host not in {"127.0.0.1", "localhost"}:
        raise ValueError("D16 frontend only binds to localhost")
    handler = make_handler(db_path, history_db_path)
    # The ZIP and direct development server also take two startup snapshots.
    if handler.workspace.config != handler.workspace._startup:
        raise ValueError("configuration changed")
    if checked_config is not None:
        if handler.workspace.config != checked_config:
            raise ValueError("configuration changed")
        try:
            handler.workspace.check_write()
        except WorkspaceError as exc:
            raise ValueError("unpaired startup paths") from exc
    if checked_assets is not None:
        if not checked_assets.get("index.html"):
            raise ValueError("missing checked frontend")
        handler.checked_assets = dict(checked_assets)
    server = LoopbackHTTPServer((host, port), handler)
    try:
        url = f"http://{host}:{server.server_address[1]}/"
        print(f"Local experience frontend: {url}", flush=True)
        if open_browser:
            import webbrowser
            try:
                webbrowser.open(url)
            except (OSError, webbrowser.Error):
                print("请在浏览器打开上方本机地址。", flush=True)
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=DEFAULT_HTTP_PORT)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--history-db", type=Path)
    args = parser.parse_args(argv)
    run_server(args.host, args.port, args.db, args.history_db)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
