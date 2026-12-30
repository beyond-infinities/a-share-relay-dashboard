"""Deterministic pytest selection over the audited public checkout, without importing it."""
from __future__ import annotations

import ast
from collections import defaultdict
from pathlib import PurePosixPath
import re

from scripts import agent_coordination as desk


CONTRACT = "tests/test_contracts.py"
FRONTEND = "tests/test_frontend_architecture.py"
# These tests read files directly, without a Python import edge.
FILE_TESTS = {
    "README.md": "tests/test_config.py",
    "docs/AI_COLLABORATION.md": "tests/test_agent_coordination.py",
    "scripts/experience_frontend.py": FRONTEND,
    "frontend/src/components/WorkbenchExtension.tsx": "tests/test_workbench_extension.py",
    "frontend/src/components/StrategyPage.tsx": "tests/test_workbench_extension.py",
}
CRITICAL = {
    "analytics", "anomaly_monitor", "anomaly_projection", "config", "db", "history_store",
    "history_sync", "migrations", "pipeline", "sync", "sync_jobs", "quick_sync", "strategy_engine",
    "strategy_contract", "research_trace", "research_runs", "trade_matching", "trade_ledger",
    "strategies", "theme_engine", "trade_analytics", "trade_importer", "tzzb_reconciliation",
    "position_assets", "position_review", "position_fields", "trade_result_evidence", "review_files",
    "review_automation", "review_schedule", "job_logger", "notifier", "kline_engine", "concept_sync",
    "cycle_evidence", "market_breadth", "relay_market_sample", "trade_execution_evidence",
    "diagnostics", "experience_journal", "experience_strategy", "experience_sync",
    "experience_trades", "experience_workspace", "review_discussion", "review_plans",
    "workspace_contract", "experience_corrections", "experience_themes",
    "review_draft", "review_intraday",
}
TEST_NAME = re.compile(r"tests/test_[A-Za-z0-9_]+\.py")


def full(reason, frontend=False):
    return dict(risk="L3", suite="full", tests=[], reason=reason, frontend=frontend)


def _module(path):
    return path[:-3].replace("/", ".").removesuffix(".__init__")


def _imports(path, tree):
    package = path.split("/")[:-1]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (n.name for n in node.names)
        elif isinstance(node, ast.ImportFrom):
            parts = []
            if node.level:
                if node.level > len(package):
                    raise ValueError("unresolved relative import")
                parts = package[:len(package) + 1 - node.level]
            if node.module:
                parts.append(node.module)
            base = ".".join(parts)
            yield base
            for item in node.names:
                if item.name != "*":
                    yield base + "." + item.name
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "id", None) or getattr(node.func, "attr", None)
            if name in ("import_module", "__import__", "run_module"):
                value = getattr(node.args[0], "value", None) if node.args else None
                if not isinstance(value, str) or value.startswith("."):
                    raise ValueError("unresolved dynamic import")
                yield value
            elif name == "run_path":
                # Existing fixture reuse via Path(__file__).with_name("test_*.py").
                arg = node.args[0] if node.args else None
                names = [n.value for n in ast.walk(arg) if isinstance(n, ast.Constant)
                         and isinstance(n.value, str) and re.fullmatch(r"test_\w+\.py", n.value)] if arg else []
                if not path.startswith("tests/") or len(names) != 1:
                    raise ValueError("unresolved file dependency")
                yield "tests." + names[0][:-3]


def _reverse_graph(public):
    reverse = defaultdict(set)
    sources = {p for p in public if p.endswith(".py") and
               (p.startswith(("src/", "ui/", "scripts/", "tests/")) or "/" not in p)}
    modules = {_module(p): p for p in sources}
    for path in sorted(sources):
        code = desk.local_path(path).read_bytes()
        if desk.digest(code) != public[path]:
            raise ValueError("input changed")
        for module in _imports(path, ast.parse(code, filename=path)):
            while module:
                if module in modules:
                    reverse[modules[module]].add(path)
                module = module.rpartition(".")[0]
    return reverse


def _dependents(path, graph):
    seen, pending = set(), [path]
    while pending:
        item = pending.pop()
        if item not in seen:
            seen.add(item)
            pending.extend(graph.get(item, ()))
    return seen


def _critical(path):
    stem = PurePosixPath(path).stem.removeprefix("test_")
    return (path.startswith(("src/storage/", "src/common/", ".agents/", ".codex/"))
            or path in ("app.py", "AGENTS.md", "GEMINI.md")
            or path.startswith("scripts/") and path != "scripts/experience_frontend.py"
            or path.endswith(("/__init__.py", "/conftest.py"))
            or stem in CRITICAL or stem.startswith(("harness_", "agent_coordination", "inbox_")))


def select(paths, public):
    """Every changed executable needs coverage of its own, not just one test in the union."""
    paths = sorted(set(paths))
    frontend = any(p.startswith("frontend/") for p in paths)
    if not paths or any(p not in public for p in paths):
        return full("missing_or_deleted", frontend)
    if any(_critical(p) for p in paths):
        return full("critical", frontend)
    tests, python = set(), []
    web_code = False
    for path in paths:
        if path in FILE_TESTS:
            tests.add(FILE_TESTS[path])
        if path.endswith(".md"):
            tests.add(CONTRACT)
        elif path.startswith("frontend/src/") and path.endswith((".ts", ".tsx", ".css")):
            tests.add(FRONTEND)
            web_code |= not path.endswith(".css")
        elif TEST_NAME.fullmatch(path) or path.startswith(("src/", "ui/", "scripts/")) and path.endswith(".py"):
            python.append(path)
        else:
            return full("unmapped", frontend)

    cross = web_code or (FRONTEND in tests and bool(python)) or sum(not p.startswith("tests/") for p in python) > 1
    if web_code:
        tests.add("tests/test_experience_frontend.py")
    if python:
        try:
            graph = _reverse_graph(public)
        except (SyntaxError, ValueError, OSError, RecursionError):
            return full("unresolved_dependency", frontend)
        for path in python:
            affected = _dependents(path, graph)
            covered = {p for p in affected if TEST_NAME.fullmatch(p)}
            peer = "tests/test_" + PurePosixPath(path).name
            if not path.startswith("tests/") and peer in public:
                covered.add(peer)
            if not covered:
                return full("uncovered_module", frontend)
            tests.update(covered)
            cross |= any(not p.startswith("tests/") and p != path for p in affected)
    if cross:
        tests.add(CONTRACT)
    if not tests or not all(p in public and TEST_NAME.fullmatch(p) for p in tests):
        return full("missing_test", frontend)
    risk, reason = ("L2", "dependencies") if cross else ("L1", "module") if python else ("L0", "static")
    return dict(risk=risk, suite="targeted", reason=reason, tests=sorted(tests), frontend=frontend)


def required(snapshot, delta, public, *, force=False, team=False, trusted_opening=False):
    """Manual focus is never an input to the delivery plan."""
    paths = set(delta["paths"])
    if not trusted_opening or delta["scope"] != "opening":
        paths.update(snapshot["paths"])
    frontend = any(p.startswith("frontend/") for p in paths)
    if force or team:
        return full("forced" if force else "team", frontend)
    if delta["scope"] == "workspace" or delta.get("requiresHistoryReview"):
        return full("uncertain_baseline", frontend)
    if snapshot["manifest"]["index"] or not paths.issubset(snapshot["paths"]):
        return full("index_or_reversion", frontend)
    return select(paths, public)
