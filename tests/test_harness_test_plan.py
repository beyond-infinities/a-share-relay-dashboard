"""Risk selection and the preview-to-delivery boundary in disposable checkouts."""
import json
import subprocess

import pytest

from scripts import agent_coordination as desk
from scripts import harness_test_evidence as evidence
from scripts import harness_test_plan as plans
from scripts import harness_validation as validation
from tests.test_agent_coordination import appoint, checkout, details
from tests.test_harness_review import act, ready
from tests.test_harness_validation import review

REAL_PYTHON = validation._python
REAL_ENVIRONMENT = evidence.environment


def source(name, code="pass"):
    path = desk.local_path(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(code, encoding="utf-8")
    return desk.digest(path.read_bytes())


def test_reverse_graph_covers_indirect_relative_and_local_imports(checkout):
    files = {
        "src/leaf.py": "answer=1",
        "src/features/helper.py": "from ..leaf import answer",
        "src/console.py": "def run():\n    from src.features import helper",
        "tests/test_console.py": "import src.console",
        "tests/test_other.py": "from tests.test_console import run",
        "tests/test_unrelated.py": "pass",
        "tests/test_leaf.py": "pass",
        plans.CONTRACT: "pass",
    }
    public = {name: source(name, code) for name, code in files.items()}
    plan = plans.select(["src/leaf.py"], public)
    assert plan["risk"] == "L2" and plan["suite"] == "targeted"
    assert plan["tests"] == sorted([plans.CONTRACT, "tests/test_console.py", "tests/test_other.py",
                                   "tests/test_leaf.py"])
    public["src/uncovered.py"] = source("src/uncovered.py")
    assert plans.select(["src/leaf.py", "src/uncovered.py"], public)["suite"] == "full"
    for code in ("unparseable = ", "importlib.import_module(variable)"):
        public["src/console.py"] = source("src/console.py", code)
        assert plans.select(["src/leaf.py"], public)["reason"] == "unresolved_dependency"


def test_document_style_web_and_mixed_contracts(checkout):
    md, css, page = "docs/guide.md", "frontend/src/demo.css", "frontend/src/demo.tsx"
    public = {p: source(p) for p in (md, css, page, plans.CONTRACT, plans.FRONTEND,
                                    "tests/test_experience_frontend.py")}
    assert plans.select([md], public) == dict(risk="L0", suite="targeted", tests=[plans.CONTRACT],
                                             reason="static", frontend=False)
    assert plans.select([css], public)["risk"] == "L0" and plans.select([css], public)["frontend"]
    assert plans.select([page], public)["risk"] == "L2"
    assert set(plans.select([md, css], public)["tests"]) == {plans.CONTRACT, plans.FRONTEND}
    del public[plans.FRONTEND]
    assert plans.select([css], public)["suite"] == "full"


@pytest.mark.parametrize("component", ["WorkbenchExtension", "StrategyPage"])
def test_each_extension_entry_selects_isolation_and_web_checks(component):
    page = f"frontend/src/components/{component}.tsx"
    isolation = "tests/test_workbench_extension.py"
    required = {isolation, plans.FRONTEND, plans.CONTRACT, "tests/test_experience_frontend.py"}
    # For TSX the selector uses only public manifest membership, not source contents.
    public = dict.fromkeys(required | {page}, "0" * 64)
    plan = plans.select([page], public)
    assert plan["suite"] == "targeted" and plan["frontend"]
    assert required <= set(plan["tests"])
    del public[isolation]
    fallback = plans.select([page], public)
    assert fallback["suite"] == "full" and fallback["frontend"]


@pytest.mark.parametrize(("name", "test"), [
    ("README.md", "tests/test_config.py"),
    ("docs/AI_COLLABORATION.md", "tests/test_agent_coordination.py"),
    ("scripts/experience_frontend.py", plans.FRONTEND),
])
def test_file_readers_are_included_without_imports(checkout, name, test):
    public = {p: source(p) for p in (name, test, plans.CONTRACT, "tests/test_experience_frontend.py")}
    plan = plans.select([name], public)
    assert plan["suite"] == "targeted" and {test, plans.CONTRACT} <= set(plan["tests"])
    del public[test]
    assert plans.select([name], public)["suite"] == "full"


@pytest.mark.parametrize("name", [
    "src/experience_trades.py", "src/experience_workspace.py", "src/workspace_contract.py",
    "src/experience_corrections.py", "src/experience_themes.py",
    "src/strategy_contract.py", "src/research_trace.py", "src/research_runs.py",
    "src/trade_matching.py", "src/trade_ledger.py",
])
def test_critical_paths_require_full_validation_even_with_a_peer_test(checkout, name):
    peer = name.replace("src/", "tests/test_")
    plan = plans.select([name], {p: source(p) for p in (name, peer, plans.CONTRACT)})
    assert plan == plans.full("critical")


def test_environment_keeps_real_paths_but_ignores_per_command_sandbox_ids(checkout, monkeypatch):
    def digest(prefix, run):
        monkeypatch.setenv("CODEX_TOOL_CALL_ID", run)
        for key in ("TEMP", "TMP", "TMPDIR", "LOCALAPPDATA"):
            path = prefix + "/#!sandbox.{" + run + "}/Temp"
            monkeypatch.setenv(key, path)
            assert evidence.child_environment()[key] == path
        return evidence.environment()

    a, b = "12345678-1234-1234-1234-123456789abc", "abcdefab-abcd-abcd-abcd-abcdefabcdef"
    original = digest("root", a)
    assert original and original == digest("root", b)
    assert original != digest("other", b)
    monkeypatch.setenv("PYTHONPATH", "other-site")
    assert original != digest("root", b)


@pytest.mark.parametrize("name", ["src/analytics.py", "src/storage/x.py", "src/common/new.py",
                                  "src/migrations.py", "scripts/harness_validation.py",
                                  "tests/conftest.py", "frontend/package-lock.json", "unknown.conf"])
def test_critical_and_unknown_never_narrow(name):
    assert plans.select([name], {name: "digest"})["suite"] == "full"


def test_focused_delta_cannot_hide_a_dirty_base_or_unknown_history():
    public = {"docs/guide.md": "doc", plans.CONTRACT: "contract", "src/analytics.py": "formula"}
    snap = dict(paths=["src/analytics.py", "docs/guide.md"], manifest={"index": ""})
    delta = dict(paths=["docs/guide.md"], scope="opening")
    assert plans.required(snap, delta, public)["risk"] == "L3"
    assert plans.required(snap, delta, public, trusted_opening=True)["risk"] == "L0"
    for option in (dict(team=True), dict(force=True)):
        assert plans.required(snap, delta, public, trusted_opening=True, **option)["suite"] == "full"
    for change in (dict(scope="workspace"), dict(requiresHistoryReview=True), dict(paths=["deleted.py"])):
        assert plans.required(snap, delta | change, public, trusted_opening=True)["suite"] == "full"
    snap["manifest"]["index"] = "changed"
    assert plans.required(snap, delta, public, trusted_opening=True)["suite"] == "full"


@pytest.fixture
def isolated(checkout, monkeypatch):
    """Simulate tracked tests plus one dirty source. Keep all controller guards live."""
    key = ready(appoint())
    files = ["src/sample.py", "tests/test_sample.py", "tests/test_more.py", plans.CONTRACT]
    source(files[1], "import src.sample")
    source(files[2])
    source(plans.CONTRACT)
    native = desk.git

    def git(*args):
        if args[0] == "-c":
            return ""
        if args[0] == "ls-files" and "--cached" in args:
            return "\0".join(files)
        return native(*args)

    calls = []

    def record(*args, output=None, **kwargs):
        if args[0] == "pytest":
            selected = tuple(p for p in args if p.startswith("tests/"))
            calls.append(selected)
            for path in selected:
                output.write(f"{path}::test_case PASSED   [100%]\n".encode())
            output.write(f"=== {len(selected) or 99} passed in 0.50s ===\n".encode())

    monkeypatch.setattr(validation, "_python", record)
    monkeypatch.setattr(desk, "git", git)
    monkeypatch.setattr(evidence, "environment", lambda: "a" * 64)
    act(key, "begin", "--paths", *files, "src/analytics.py", "frontend/src/demo.css", plans.FRONTEND)
    checkout["new"] = files[0]
    source(files[0], "x = 1")
    return key, calls, files


def deliver(key, packet, *options):
    return act(key, "validate", "--finish", "--preview-run", packet["runId"],
               *review(packet["candidate"]), *options)


def test_reuses_only_test_results_and_keeps_independent_review_and_scoped_proof(isolated):
    key, calls, _ = isolated
    plan = act(key, "impact")["plan"]
    assert plan["risk"] == "L1" and plan["tests"] == ["tests/test_sample.py"]
    packet = act(key, "preview", "--for-review")
    with pytest.raises(desk.Denied):
        deliver(key, packet, "--review-result", "blocked")
    result = deliver(key, packet, "--jobs", "4")
    assert result["result"] == "closed" and result["plan"] == plan
    assert result["runId"] != packet["runId"] == result["reusedFrom"]
    assert calls == [("tests/test_sample.py",)]
    row = details(key)
    assert row["history"][-2]["validation"]["plan"] == plan
    assert "targeted" in row["receipt"]["review"]["tests"] and packet["runId"] in row["receipt"]["review"]["tests"]
    assert set(result["stageMs"]) == set(validation.STAGES)
    assert validation.progress(key)["plan"] == plan


def test_real_pytest_is_executed_once_for_review_and_delivery(isolated, monkeypatch):
    key, _, files = isolated
    source(files[1], "import src.sample\n\ndef test_value():\n    assert src.sample.x == 1\n")
    source("src/config.py")
    files.append("src/config.py")
    monkeypatch.setattr(validation, "_python", REAL_PYTHON)
    monkeypatch.setattr(evidence, "environment", REAL_ENVIRONMENT)
    packet = act(key, "preview", "--for-review")
    result = deliver(key, packet)
    assert result["passed"] == 1 and result["reusedFrom"] == packet["runId"]
    assert desk.file(f"preview-{packet['runId']}/pytest.log").is_file()
    assert not desk.file(f"validation-{result['runId']}/pytest.log").exists()


def test_frontend_validation_retains_offline_build_even_if_pytest_reused(isolated, checkout, monkeypatch):
    key, _, files = isolated
    files.extend(["frontend/src/demo.css", plans.FRONTEND])
    source(files[-2], "body {}")
    source(files[-1])
    checkout["new"] = files[-2]
    seen = []
    monkeypatch.setattr(validation, "_build_frontend", lambda folder: seen.append(folder))
    packet = act(key, "preview", "--for-review")
    result = deliver(key, packet)
    assert seen and result["plan"]["frontend"] and result["reusedFrom"] == packet["runId"]


@pytest.mark.parametrize("change", ["environment", "log", "proof", "missing", "failed"])
def test_unsafe_or_incomplete_preview_evidence_reruns_required_suite(isolated, monkeypatch, change):
    key, calls, _ = isolated
    packet = act(key, "preview", "--for-review")
    if change == "environment":
        monkeypatch.setattr(evidence, "environment", lambda: "b" * 64)
    elif change == "log":
        desk.file(f"preview-{packet['runId']}/pytest.log").write_bytes(b"=== 1 passed in 0.50s ===")
    elif change == "proof":
        desk.file(evidence.CACHE).write_bytes(b"bad data")
    elif change == "missing":
        desk.file(evidence.CACHE).unlink()
    else:
        with monkeypatch.context() as patch:
            def fail(*args):
                raise subprocess.CalledProcessError(1, "pytest")
            patch.setattr(validation, "run_tests", fail)
            with pytest.raises(desk.Denied, match="preview failed"):
                act(key, "preview")
    result = deliver(key, packet)
    assert calls == [("tests/test_sample.py",)] * 2 and result["reusedFrom"] is None


@pytest.mark.parametrize("flag", ["--release", "--full"])
def test_force_full_ignores_targeted_receipt(isolated, flag):
    key, calls, _ = isolated
    packet = act(key, "preview", "--for-review")
    result = deliver(key, packet, flag)
    assert result["plan"]["suite"] == "full" and result["passed"] == 99
    assert calls == [("tests/test_sample.py",), ()] and result["reusedFrom"] is None


def test_focus_does_not_narrow_formal_dependencies(isolated, checkout):
    key, calls, files = isolated
    source(files[2], "from src import sample")
    checkout["new"] += "\0" + files[1]
    packet = act(key, "preview", "--for-review", "--focus", files[1])
    result = deliver(key, packet)
    assert calls == [(files[1],), (files[2], files[1])]
    assert result["reusedFrom"] is None and result["passed"] == 2


def test_approved_dirty_baseline_is_bound_to_prior_verified_state(isolated, checkout):
    key, _, files = isolated
    files.append("src/analytics.py")
    checkout["new"] += "\0src/analytics.py"
    source("src/analytics.py")
    packet = act(key, "preview", "--for-review", "--focus", "src/sample.py")
    assert deliver(key, packet)["plan"]["suite"] == "full"
    follow = ready(desk.status()["revision"])
    act(follow, "begin", "--paths", "src/sample.py")
    source("src/sample.py", "x = 2")
    assert act(follow, "impact")["plan"]["risk"] == "L1"
    source("src/analytics.py", "x = 3")
    assert act(follow, "impact")["plan"]["risk"] == "L3"


def test_old_receipt_is_readable_but_cannot_masquerade_as_reuse():
    old = dict(candidate="0" * 64, runId="a" * 32, elapsedMs=50, passed=1)
    assert desk.flow._validation_fields(old)
    assert desk.flow.test_summary(old) == f"pytest 1 passed, 0 warnings (run {old['runId']})"
    stamp = dict(old, plan=plans.full("critical"), reusedFrom="b" * 32, verifiedState=None)
    assert not desk.flow._validation_fields(stamp)
    stamp.update(reusedFrom=None)
    stamp["plan"].update(suite="targeted", risk="L1", tests=["../unexpected"])
    assert not desk.flow._validation_fields(stamp)
    assert "unexpected" not in json.dumps(desk.flow.test_summary(stamp))
