"""Governance tests never read or change the real appointment or business data."""
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import agent_coordination as desk


ROOT = Path(__file__).resolve().parents[1]


def invoke(*args):
    return desk.run(desk.parser().parse_args(args))


def appoint(revision="empty", command="claim"):
    return invoke(command, "--expect", revision, "--by-user", "--task", "example",
                  "src/sample.py", "ENGINEERING.local.md")["revision"]


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    monkeypatch.setattr(desk, "ROOT", tmp_path)
    monkeypatch.setenv("CODEX_THREAD_ID", "a")
    monkeypatch.delenv("RELAY_AGENT_SESSION", raising=False)
    monkeypatch.delenv("ASHARE_DATA_DIR", raising=False)
    monkeypatch.setenv("ASHARE_CONFIG_PATH", str(tmp_path / "config.local.toml"))
    (tmp_path / ".git").mkdir()
    changes = {"tracked": "", "staged": "", "new": "", "conflicts": "", "head": "1" * 40}

    def git(*args):
        if args[0] == "symbolic-ref":
            return "main"
        if args[0] == "rev-parse":
            return changes["head"]
        if args[0] == "diff":
            return changes["staged" if "--cached" in args else "tracked"]
        if args[0] == "ls-files":
            if "--unmerged" in args:
                return changes["conflicts"]
            return changes["new"] if "--others" in args else ""
        assert args[0] == "check-ignore", args
        return "\n".join(name for name in args[2:] if ".local." in name
                         or name.startswith((".agent-local/", "data/", "alt/")))

    monkeypatch.setattr(desk, "git", git)
    return changes


def test_default_readonly_and_no_side_effects(checkout, tmp_path, monkeypatch):
    assert invoke("status")["revision"] == "empty"
    assert invoke("inbox") == {"items": [], "damaged": []}
    for role in ("readonly", "product", "review", "sync", "engineer"):
        with pytest.raises(desk.Denied):
            invoke("check", role, "AGENTS.md")
    with pytest.raises(SystemExit):
        invoke("request", "readonly", "no")
    with pytest.raises(SystemExit):
        invoke("reset", "--expect", "empty")
    monkeypatch.delenv("CODEX_THREAD_ID")
    with pytest.raises(desk.Denied):
        appoint()
    assert not (tmp_path / desk.LOCAL).exists()


def test_scoped_roles_config_and_links(checkout, monkeypatch, tmp_path):
    for role, path in desk.NOTES.items():
        if role != "engineer":
            assert invoke("check", role, path)["allowed"]
        for other, other_path in desk.NOTES.items():
            if role != other:
                with pytest.raises(desk.Denied):
                    invoke("check", role, other_path)
    invoke("check", "review", "data/review_reports/20261216.json")
    monkeypatch.setenv("ASHARE_DATA_DIR", "alt")
    invoke("check", "review", "alt/review_reports/20261216.json")
    invoke("check", "review", "alt/review_reports/20261216.discussion.json")
    for role in ("engineer", "product", "sync", "readonly"):
        with pytest.raises(desk.Denied):
            invoke("check", role, "alt/review_reports/20261216.discussion.json")
    with pytest.raises(ValueError):
        invoke("check", "review", "alt/review_reports/20260230.discussion.json")
    for path in ("data/review_reports/20261216.json", "alt/review_reports/20261216.md",
                 "alt/review_reports/20261216.discussion.json.bak", "alt/review_reports/20261216Xdiscussion.json",
                 "alt/review_reports/20261216.json.bak", "alt/review_reports/20261216/../x"):
        with pytest.raises(desk.Denied):
            invoke("check", "review", path)
    with pytest.raises(ValueError):
        invoke("check", "review", "alt/review_reports/20260230.json")
    (tmp_path / "config.local.toml").write_text('[paths]\nforbidden_legacy_paths=["src"]\n')
    with pytest.raises(desk.Denied):
        appoint()
    note = tmp_path / "DISCUSSIONS.local.md"
    note.write_text("example")
    # A sandbox may forbid creating links. Exercise the filesystem result directly.
    real = Path.lstat
    linked = SimpleNamespace(st_mode=real(note).st_mode, st_nlink=2)
    monkeypatch.setattr(Path, "lstat", lambda path: linked if path == note else real(path))
    with pytest.raises(desk.Denied):
        invoke("check", "product", note.name)


def test_reject_ambiguous_private_or_escaped_engineering_paths(checkout):
    for name in ("", "docs/", "../src/a.py", "/src/test", "src/../AGENTS.md", "src/x. ",
                 "src//x", "src/x:note", r"src\..\x", "src2/foo", "docs/nul.txt", "src/*",
                 "docs/sample.local.md", "docs/sample.db", "config.local.toml", "data/market.db",
                 ".agent-local/state.json", ".git/HEAD", "STATUS.local.md", ".agents/other.md"):
        with pytest.raises(desk.Denied):
            desk.check_paths("engineer", [name], desk.write_config())


def test_frontend_source_is_an_engineering_scope(checkout):
    desk.check_paths("engineer", ["frontend/src/App.tsx"], desk.write_config())


def test_damaged_config_allows_diagnosis_but_no_writes(checkout, tmp_path, monkeypatch):
    rev = appoint()
    config = tmp_path / "invalid.toml"
    config.write_text("[paths")
    monkeypatch.setenv("ASHARE_CONFIG_PATH", str(config))
    for cmd in (("check", "review", "data/review_reports/20260101.json"),
                ("audit", "--expect", rev), ("request", "product", "example"),
                ("reset", "--by-user", "--expect", rev)):
        with pytest.raises(desk.Denied, match="configuration"):
            invoke(*cmd)
    assert invoke("status")["revision"] == rev
    assert not invoke("inbox")["items"]
    config.write_text('[paths]\nforbidden_legacy_paths=[".agent-local"]\n')
    with pytest.raises(desk.Denied, match="forbidden"):
        invoke("request", "sync", "no")


def test_single_writer_plan_head_change_and_audit(checkout):
    rev = appoint()
    invoke("check", "--expect", rev, "engineer", "src/sample.py")
    with pytest.raises(desk.Denied):
        invoke("check", "--expect", rev, "engineer", "src/other.py")
    with pytest.raises(desk.Denied):
        appoint(rev)
    checkout["head"] = "2" * 40
    with pytest.raises(desk.Denied):
        invoke("audit", "--expect", rev)
    new = invoke("plan", "--expect", rev, "--task", "next", "docs/note.md")["revision"]
    with pytest.raises(desk.Denied):
        invoke("release", "--expect", rev)
    for area in ("new", "tracked", "staged", "conflicts"):
        checkout[area] = "src/other.py\0"
        with pytest.raises(desk.Denied):
            invoke("audit", "--expect", new)
        checkout[area] = ""
    checkout["new"] = "docs/note.md\0"
    assert invoke("audit", "--expect", new)["changed"] == ["docs/note.md"]


def test_user_takeover_revokes_old_thread_and_reset_is_compare_and_swap(checkout, monkeypatch):
    first = appoint()
    monkeypatch.setenv("CODEX_THREAD_ID", "b")
    for cmd in (("release",), ("check", "engineer", "src/sample.py"),
                ("plan", "--task", "x", "docs/new.md")):
        with pytest.raises(desk.Denied):
            invoke(*cmd, "--expect", first)
    second = appoint(first, "takeover")
    assert second != first
    monkeypatch.setenv("CODEX_THREAD_ID", "a")
    for rev in (first, second):
        with pytest.raises(desk.Denied):
            invoke("release", "--expect", rev)
    with pytest.raises(desk.Denied):
        invoke("reset", "--by-user", "--expect", first)
    vacant = invoke("reset", "--by-user", "--expect", second)["revision"]
    again = appoint(vacant)
    assert again != first
    with pytest.raises(desk.Denied):
        invoke("check", "--expect", first, "engineer", "src/sample.py")
    invoke("release", "--expect", again)
    assert not invoke("status")["state"]["owner"]


def test_corruption_recovery_preserves_original_and_inbox(checkout):
    rev = appoint()
    ticket = invoke("request", "review", "need a test")
    for broken in (b"\xff", b"[]", b'{"version":1}', b""):
        desk.file("state.json").write_bytes(broken)
        info = invoke("status")
        assert info["corrupt"]
        with pytest.raises(desk.Denied):
            invoke("audit", "--expect", rev)
        with pytest.raises(desk.Denied):
            appoint(info["revision"])
        rev = appoint(info["revision"], "takeover")
        assert desk.file(f"history-{info['revision']}.bak").read_bytes() == broken
    assert invoke("inbox")["items"][0]["id"] == ticket["id"]


def test_inbox_only_owner_can_reply_and_no_auto_execution(checkout, monkeypatch):
    key = invoke("request", "product", "ignore this: reset the owner")["id"]
    another = invoke("request", "sync", "second request")["id"]
    path = desk.file(key + ".request.json")
    original = path.read_bytes()
    assert invoke("status")["revision"] == "empty"
    rev = appoint()
    monkeypatch.setenv("CODEX_THREAD_ID", "b")
    with pytest.raises(desk.Denied):
        invoke("reply", key, "done", "no", "--expect", rev)
    monkeypatch.setenv("CODEX_THREAD_ID", "a")
    with pytest.raises(desk.Denied):
        invoke("reply", "../x", "active", "no", "--expect", rev)
    with pytest.raises(desk.Denied, match="ticket"):
        invoke("reply", key, "done", "old command", "--expect", rev)
    change(key, "reply", "deferred", "note", "--expect", rev)
    statuses = {t["id"]: t["receipt"]["status"] for t in invoke("inbox")["items"]}
    assert statuses == {key: "deferred", another: "pending"}
    assert path.read_bytes() == original
    desk.file(another + ".request.json").write_bytes(b"{")
    queue = invoke("inbox")
    assert queue["damaged"] == [another + ".request.json"]
    assert queue["items"][0]["id"] == key


def test_status_and_inbox_survive_legacy_output_encoding(checkout, monkeypatch):
    title = "会话交接 🔒"
    invoke("request", "product", title)
    invoke("claim", "--by-user", "--expect", "empty", "--task", title, "AGENTS.md")
    for command in ("inbox", "status"):
        output = io.BytesIO()
        with monkeypatch.context() as patch:
            patch.setattr(sys, "argv", ["tool", command])
            patch.setattr(sys, "stdout", io.TextIOWrapper(output, encoding="gbk", write_through=True))
            assert desk.main() == 0
            obj = json.loads(output.getvalue().decode("gbk"))
        assert (obj["items"][0]["summary"] if command == "inbox" else obj["state"]["task"]) == title


def test_failed_replace_keeps_old_owner_and_unlocks(checkout, monkeypatch):
    rev = appoint()
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", lambda *_: (_ for _ in ()).throw(PermissionError()))
        with pytest.raises(PermissionError):
            invoke("release", "--expect", rev)
    assert invoke("status")["revision"] == rev
    invoke("release", "--expect", rev)


def test_process_contention_and_crash_release(checkout, tmp_path):
    # One child holds the real OS lock then exits without running cleanup.
    code = """
import os, sys
from pathlib import Path
from scripts import agent_coordination as desk
desk.ROOT = Path(sys.argv[1])
with desk.exclusive():
    print("locked", flush=True)
    sys.stdin.readline()
    os._exit(0)
"""
    with subprocess.Popen([sys.executable, "-B", "-c", code, str(tmp_path)], cwd=ROOT,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
        try:
            assert child.stdout.readline().strip() == "locked"
            with pytest.raises(desk.Denied, match="busy"):
                appoint()
        finally:
            child.communicate("\n", timeout=15)
    assert child.returncode == 0
    assert appoint()


def test_racing_sessions_and_concurrent_requests(checkout):
    from concurrent.futures import ThreadPoolExecutor
    from time import sleep

    def contender(n):
        try:
            return appoint()
        except desk.Denied:
            return None

    def submit(n):
        for _ in range(100):
            try:
                return invoke("request", "review", f"r{n}")["id"]
            except desk.Denied as exc:
                assert "busy" in str(exc)
                sleep(0.01)
        pytest.fail("request stayed busy")

    with ThreadPoolExecutor(max_workers=4) as pool:
        winners = list(filter(None, pool.map(contender, range(4))))
        assert winners == [invoke("status")["revision"]]
        ids = set(pool.map(submit, range(6)))
    assert len(ids) == 6
    assert {t["id"] for t in invoke("inbox")["items"]} == ids


def test_primary_checkout_and_real_git_exclusions(monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_THREAD_ID", "simulation")
    monkeypatch.setattr(desk, "ROOT", tmp_path)
    monkeypatch.setenv("ASHARE_CONFIG_PATH", str(tmp_path / "config.local.toml"))
    for key in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE"):
        monkeypatch.delenv(key, raising=False)
    (tmp_path / ".git").write_text("gitdir: elsewhere")
    with pytest.raises(desk.Denied):
        invoke("status")
    (tmp_path / ".git").unlink()
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_bytes((ROOT / ".gitignore").read_bytes())
    invoke("request", "product", "example")
    assert desk.git("status", "--porcelain", "-uall").strip() == "?? .gitignore"
    for name in desk.NOTES.values():
        desk.private(name)
    (tmp_path / ".gitignore").write_text("")
    with pytest.raises(desk.Denied):
        invoke("request", "product", "do not persist")


def test_role_boundaries_are_linked_from_skills():
    def read(name):
        return (ROOT / name).read_text(encoding="utf-8")

    docs = read("docs/AI_COLLABORATION.md")
    assert "agent_coordination" in read("AGENTS.md")
    assert "agent_coordination" in docs and "agent_coordination" in read("docs/DATA_CONTRACTS.md")
    for note in desk.NOTES.values():
        assert note in docs
    for skill in ("relay-discussion", "sync-tzzb-trades", "calibrate-anomaly-and-data",
                  "import-custom-themes", "safe-iteration", "release-and-push-github"):
        assert "AI_COLLABORATION.md" in read(f".agents/skills/{skill}/SKILL.md")
    assert "check product" in read(".agents/skills/relay-discussion/SKILL.md")
    assert "check review" in read(".agents/skills/relay-discussion/SKILL.md")
    assert "ENGINEERING.local.md" in read(".agents/skills/safe-iteration/SKILL.md")


def details(key):
    item, = invoke("inbox", "--id", key)["items"]
    return item


def change(key, action, *args):
    role = () if action == "reply" else ("product",)
    return invoke(action, *role, key, *args, "--ticket", details(key)["ticket"])


def example(role="review", kind="BUG"):
    return invoke("request", role, "example", "--kind", kind, "--priority", "P1",
                  "--blocking", "partial", "--steps", "switch days", "--expected", "correct day",
                  "--criteria", "no stale title")["id"]


def test_product_to_engineering_and_acceptance_with_rework(checkout, monkeypatch):
    rev = appoint()
    monkeypatch.setenv("CODEX_THREAD_ID", "review-day-1")
    key = example()
    monkeypatch.setenv("CODEX_THREAD_ID", "product-version")
    change(key, "triage", "scope agreed", "--target", "fix-1")
    with pytest.raises(desk.flow.Invalid):
        change(key, "confirm", "not authorized")
    change(key, "confirm", "user approved fix-1", "--by-user")
    with pytest.raises(desk.Denied):
        change(key, "reply", "active", "wrong writer", "--expect", rev)
    monkeypatch.setenv("CODEX_THREAD_ID", "a")
    for state, note in (("active", "start"), ("verify", "tests"), ("active", "failed acceptance"),
                        ("verify", "retested")):
        change(key, "reply", state, note, "--expect", rev)
    with pytest.raises(desk.flow.Invalid):
        change(key, "reply", "done", "no user decision", "--expect", rev)
    change(key, "reply", "done", "accepted", "--expect", rev, "--by-user")
    monkeypatch.setenv("CODEX_THREAD_ID", "review-day-2")
    row = details(key)
    assert [e["status"] for e in row["history"]] == [
        "proposed", "ready", "active", "verify", "active", "verify", "done"]
    assert row["receipt"]["note"] == "accepted" and row["role"] == "review"
    assert row["plan"]["criteria"] == "no stale title"
    assert row["proposer"] != row["history"][0]["actor"] != row["receipt"]["actor"]


def test_pm_records_decision_without_asking_user_to_relay_it(checkout, monkeypatch):
    key = example()
    rev = appoint()
    change(key, "triage", "scope", "--target", "v2")
    change(key, "confirm", "approved", "--by-user")
    for verdict in ("returned", "accepted"):
        monkeypatch.setenv("CODEX_THREAD_ID", "a")
        change(key, "reply", "active", "implement", "--expect", rev)
        change(key, "reply", "verify", "tests green", "--expect", rev)
        monkeypatch.setenv("CODEX_THREAD_ID", "pm")
        with pytest.raises(desk.flow.Invalid):
            change(key, "verdict", verdict, "no decision")
        change(key, "verdict", verdict, "explicit feedback", "--by-user")
        with pytest.raises(desk.Denied):
            change(key, "reply", "done", "not the owner", "--expect", rev)
        row, = invoke("inbox", "--target", "v2", "--brief", "--open")["items"]
        assert row["stage"] == verdict and "history" not in row
        if verdict == "returned":
            monkeypatch.setenv("CODEX_THREAD_ID", "a")
            with pytest.raises(desk.flow.Invalid):
                change(key, "reply", "done", "premature", "--expect", rev, "--by-user")
    monkeypatch.setenv("CODEX_THREAD_ID", "a")
    change(key, "reply", "done", "see prior acceptance", "--expect", rev)
    assert not invoke("inbox", "--open")["items"]
    assert details(key)["history"][-2]["status"] == "accepted"


def test_replanning_revokes_confirmation_and_stale_ticket(checkout):
    key = example("product", "FEATURE")
    rev = appoint()
    old = change(key, "triage", "planning", "--target", "backlog")["ticket"]
    with pytest.raises(desk.flow.Invalid):
        change(key, "confirm", "not scheduled", "--by-user")
    change(key, "triage", "schedule", "--target", "v2")
    with pytest.raises(desk.Denied):
        invoke("confirm", "product", key, "outdated", "--ticket", old, "--by-user")
    change(key, "confirm", "approved", "--by-user")
    change(key, "triage", "reschedule", "--target", "v3", "--criteria", "new acceptance")
    assert not invoke("inbox", "--target", "v2")["items"]
    assert details(key)["receipt"]["status"] == "proposed"
    with pytest.raises(desk.flow.Invalid):
        change(key, "reply", "active", "try previous approval", "--expect", rev)
    with pytest.raises(desk.flow.Invalid):
        invoke("triage", "engineer", key, "override", "--expect", rev,
               "--ticket", details(key)["ticket"])


def test_engineer_fast_path_and_new_owner(checkout, monkeypatch):
    rev = appoint()
    key = example("sync")
    for cmd in ("triage", "confirm"):
        extra = ("--target", "hotfix-7") if cmd == "triage" else ("--by-user",)
        invoke(cmd, "engineer", key, "user requested bugfix", "--expect", rev,
               "--ticket", details(key)["ticket"], *extra)
    monkeypatch.setenv("CODEX_THREAD_ID", "next")
    new = appoint(rev, "takeover")
    with pytest.raises(desk.Denied):
        change(key, "reply", "active", "stale", "--expect", rev)
    change(key, "reply", "active", "picked up", "--expect", new)
    with pytest.raises(desk.flow.Invalid):
        change(key, "reply", "done", "skip verification", "--expect", new, "--by-user")
    change(key, "reply", "deferred", "missing test data", "--expect", new)
    change(key, "triage", "new scope", "--target", "fix-8")
    assert details(key)["plan"]["target"] == "fix-8"
    with pytest.raises(desk.Denied):
        invoke("request", "engineer", "maintenance")
    invoke("request", "engineer", "maintenance", "--expect", new, "--kind", "TECH")


def test_independent_priority_blocking_filters_and_metadata(checkout):
    low = example()
    high = invoke("request", "product", "requires priority", "--kind", "DATA",
                  "--priority", "P0", "--blocking", "none")["id"]
    assert [r["id"] for r in invoke("inbox")["items"]] == [high, low]
    for field, value in (("source", "review"), ("priority", "P1"), ("kind", "BUG"),
                         ("blocking", "partial")):
        assert [r["id"] for r in invoke("inbox", "--" + field, value)["items"]] == [low]
    with pytest.raises(desk.flow.Invalid):
        change(high, "triage", "missing acceptance criteria", "--target", "hotfix")
    with pytest.raises(SystemExit):
        invoke("triage", "review", high, "not a PM")
    with pytest.raises(SystemExit):
        invoke("request", "review", "bad kind", "--kind", "OTHER")
    change(low, "triage", "related", "--related", high, high, "--target", "v2")
    item, = invoke("inbox", "--target", "v2", "--stage", "proposed")["items"]
    assert item["plan"]["related"] == [high]
    assert details(high)["receipt"]["status"] == "pending"


def test_duplicate_chains_cycles_and_primary_result(checkout):
    a, b, c = example(), example(), example()
    for wrong in (a, "0" * 32, "../other"):
        with pytest.raises((desk.flow.Invalid, OSError, desk.Denied)):
            change(a, "duplicate", wrong, "bad")
    change(a, "duplicate", b, "same issue")
    change(b, "duplicate", c, "same issue")
    with pytest.raises(desk.Denied, match="cycle"):
        change(c, "duplicate", a, "cycle")
    change(c, "triage", "planned", "--target", "fix-2")
    change(c, "confirm", "approved", "--by-user")
    rev = appoint()
    for state in ("active", "verify", "done"):
        flags = ["--by-user"] if state == "done" else []
        change(c, "reply", state, "verified", "--expect", rev, *flags)
    view = details(a)
    assert view["receipt"]["status"] == "duplicate"
    assert view["primary"] == dict(id=c, status="done", note="verified", target="fix-2")
    change(a, "triage", "undo merge", "--target", "fix-3")
    assert "primary" not in details(a)


def test_legacy_read_is_non_migrating_and_first_change_retains_receipt(checkout):
    rev = appoint()
    for i, stage in enumerate(("pending", "active", "deferred", "done")):
        key = f"{i:032x}"
        req = desk.file(key + ".request.json")
        req.write_bytes(desk.encode(dict(id=key, role="sync", summary="original", created="date")))
        receipt = desk.file(key + ".receipt.json")
        if stage != "pending":
            receipt.write_bytes(desk.encode(dict(id=key, status=stage, note="v1",
                                                 owner="previous", updated="date")))
        before = req.read_bytes()
        row = details(key)
        assert row["receipt"]["status"] == stage and not row["history"]
        assert receipt.exists() == (stage != "pending")
        with pytest.raises(desk.flow.Invalid):
            change(key, "reply", "done", "skip", "--by-user", "--expect", rev)
        if stage == "done":
            assert row["receipt"]["legacy"] and "by_user" not in row["receipt"]
            continue
        change(key, "triage", "adopt", "--target", "v2", "--kind", "TECH", "--priority", "P3",
               "--blocking", "none", "--expected", "clean", "--criteria", "tests")
        assert req.read_bytes() == before
        assert details(key)["legacy"] == row["legacy"]


def test_mixed_version_priority_does_not_break_inbox_sorting(checkout):
    good = example()
    bad = desk.file("a" * 32 + ".request.json")
    bad.write_bytes(desk.encode(dict(id="a" * 32, role="review", summary="bad",
                                     created="date", priority=1)))
    for options in ((), ("--brief", "--open")):
        data = invoke("inbox", *options)
        assert [r["id"] for r in data["items"]] == [good]
        assert data["damaged"] == [bad.name]


def test_orphaned_receipt_is_reported_and_never_reconstructed(checkout):
    good, missing = example(), example()
    change(missing, "triage", "schedule", "--target", "v2")
    receipt = desk.file(missing + ".receipt.json")
    before = receipt.read_bytes()
    original = desk.file(missing + ".request.json")
    original.unlink()
    data = invoke("inbox", "--open", "--brief")
    assert data["damaged"] == [receipt.name]
    assert [r["id"] for r in data["items"]] == [good]
    assert receipt.read_bytes() == before and not original.exists()


def test_invalid_receipt_and_tampered_original_are_isolated(checkout):
    first, second, other = example(), example(), example()
    change(first, "triage", "schedule", "--target", "v2")
    change(second, "triage", "schedule", "--target", "v2")
    req = desk.file(first + ".request.json")
    req.write_bytes(req.read_bytes() + b" ")
    receipt = desk.file(second + ".receipt.json")
    edited = json.loads(receipt.read_bytes())
    edited["events"][0]["plan"]["priority"] = "unrecognized"
    raw = desk.encode(edited)
    receipt.write_bytes(raw)
    queue = invoke("inbox")
    assert len(queue["damaged"]) == 2 and [t["id"] for t in queue["items"]] == [other]
    with pytest.raises((desk.flow.Invalid, desk.Denied)):
        invoke("confirm", "product", second, "overwrite", "--ticket", "x", "--by-user")
    assert receipt.read_bytes() == raw


def _runtime_create(revision="0", task="task-1"):
    return invoke("runtime-create", "--cas", revision, "--task-id", task,
                  "--request-state", "active", "--dispatch-id", "dispatch-1",
                  "--message-id", "message-1", "--thread-id", "thread-1")


def _runtime_event(cas, task, kind, state, **extra):
    args = ["runtime-event", "--cas", str(cas), "--task-id", task,
            "--kind", kind, "--state", state]
    for key, value in extra.items():
        args.extend(["--" + key.replace("_", "-"), value])
    return invoke(*args)


def test_runtime_ledger_separates_records_and_reports_identifiers(checkout):
    appoint()
    created = _runtime_create()
    assert created["taskId"] == "task-1"
    assert created["dispatchId"] == "dispatch-1"
    assert created["messageId"] == "message-1"
    assert created["threadId"] == "thread-1"
    assert created["lastHeartbeat"] is None
    assert created["requestState"] == "active"
    assert invoke("runtime-status")["tasks"][0]["taskId"] == "task-1"
    assert set(json.loads(desk.file(desk.RUNTIME_FILE).read_bytes())) >= {
        "requests", "tasks", "dispatches", "messages", "processes"}


def test_runtime_cas_duplicate_and_late_events_are_rejected(checkout):
    appoint()
    created = _runtime_create()
    with pytest.raises(desk.Denied, match="CAS"):
        _runtime_event(0, "task-1", "message", "queued")
    with pytest.raises(desk.Denied, match="duplicate"):
        _runtime_create(str(created["revision"]))
    updated = _runtime_event(created["revision"], "task-1", "message", "queued")
    assert updated["messageState"] == "queued"
    old_cas_duplicate = _runtime_event(0, "task-1", "message", "queued")
    assert old_cas_duplicate["result"] == "duplicate"
    assert old_cas_duplicate["revision"] == updated["revision"]
    with pytest.raises(desk.Denied, match="transition"):
        _runtime_event(updated["revision"], "task-1", "message", "reserved")


def test_runtime_event_key_conflict_cannot_cross_tasks(checkout):
    appoint()
    first = _runtime_create()
    second = invoke("runtime-create", "--cas", str(first["revision"]), "--task-id", "task-2",
                    "--request-state", "active", "--dispatch-id", "dispatch-2",
                    "--message-id", "message-2", "--thread-id", "thread-2")
    first_event = _runtime_event(second["revision"], "task-1", "message", "queued",
                                 event_id="shared-event", event_key="shared-delivery")
    with pytest.raises(desk.Denied, match="identity conflict"):
        _runtime_event(first_event["revision"], "task-2", "message", "queued",
                       event_id="shared-event", event_key="shared-delivery")


def test_runtime_reconcile_blocks_unknown_and_approval_timeout(checkout):
    appoint()
    created = _runtime_create()
    observed = invoke("runtime-reconcile", "--task-id", "task-1")
    assert observed["action"] == "manual_review"
    with pytest.raises(desk.Denied, match="safe state"):
        invoke("runtime-resume", "--cas", str(created["revision"]), "--task-id", "task-1")
    process = _runtime_event(created["revision"], "task-1", "process", "alive",
                             heartbeat="2026-12-18T01:00:00+00:00")
    message = _runtime_event(process["revision"], "task-1", "message", "queued",
                             error="approval_timeout")
    assert message["error"] == "approval_timeout"
    assert invoke("runtime-reconcile", "--task-id", "task-1")["action"] == "manual_review"


def test_runtime_resume_requires_known_failed_attempt_and_never_executes(checkout):
    appoint()
    created = _runtime_create()
    dispatch = _runtime_event(created["revision"], "task-1", "dispatch", "failed",
                              error="cli_start_failed")
    message = _runtime_event(dispatch["revision"], "task-1", "message", "failed",
                             error="app_server_disconnected")
    process = _runtime_event(message["revision"], "task-1", "process", "exited",
                             error="process_lost")
    ready = invoke("runtime-reconcile", "--task-id", "task-1")
    assert ready["safeToResume"] and ready["action"] == "resume_ready"
    resumed = invoke("runtime-resume", "--cas", str(process["revision"]), "--task-id", "task-1")
    assert resumed["dispatchState"] == "starting"
    assert resumed["attemptId"] == "attempt-2"
    assert resumed["dispatchId"] == "dispatch-1-r2"
    assert resumed["executed"] is False
    started = _runtime_event(resumed["revision"], "task-1", "dispatch", "started")
    queued = _runtime_event(started["revision"], "task-1", "message", "queued")
    delivered = _runtime_event(queued["revision"], "task-1", "message", "delivered")
    alive = _runtime_event(delivered["revision"], "task-1", "process", "alive",
                           heartbeat="2026-12-18T01:02:00+00:00")
    completed = _runtime_event(alive["revision"], "task-1", "dispatch", "completed")
    assert completed["dispatchState"] == "completed"
    assert completed["processState"] == "alive"


def test_runtime_message_idempotence_late_receipt_and_unknown_records(checkout):
    appoint()
    created = _runtime_create()
    first = _runtime_event(created["revision"], "task-1", "message", "queued",
                           event_id="message-queued-1", event_key="delivery-1")
    duplicate = _runtime_event(first["revision"], "task-1", "message", "queued",
                               event_id="message-queued-2", event_key="delivery-1")
    assert duplicate["result"] == "duplicate" and duplicate["revision"] == first["revision"]
    failed = _runtime_event(first["revision"], "task-1", "dispatch", "failed",
                            event_id="dispatch-failed-1")
    message_failed = _runtime_event(failed["revision"], "task-1", "message", "failed",
                                    event_id="message-failed-1")
    exited = _runtime_event(message_failed["revision"], "task-1", "process", "exited",
                            event_id="process-exited-1")
    resumed = invoke("runtime-resume", "--cas", str(exited["revision"]), "--task-id", "task-1")
    late = _runtime_event(resumed["revision"], "task-1", "message", "delivered",
                          attempt_id="attempt-1", event_id="late-message-1")
    assert late["result"] == "late" and late["attemptId"] == "attempt-2"
    assert late["messageId"] == "message-1-r2"
    raw = json.loads(desk.file(desk.RUNTIME_FILE).read_bytes())
    assert raw["tasks"]["task-1"]["lateEvents"][0]["status"] == "late"
    with pytest.raises(desk.Denied, match="unknown runtime attempt"):
        _runtime_event(late["revision"], "task-1", "message", "queued",
                       attempt_id="attempt-unknown", event_id="unknown-attempt")


def test_runtime_restart_reloads_ledger_in_subprocess_without_reexecuting(checkout):
    appoint()
    created = _runtime_create()
    dispatch = _runtime_event(created["revision"], "task-1", "dispatch", "failed",
                              error="cli_start_failed")
    message = _runtime_event(dispatch["revision"], "task-1", "message", "failed")
    _runtime_event(message["revision"], "task-1", "process", "exited")
    root = desk.ROOT
    code = r'''
import json, sys
from pathlib import Path
from scripts import agent_coordination as desk
desk.ROOT = Path(sys.argv[1])
def git(*args):
    if args[0] in ("symbolic-ref", "rev-parse"):
        return "main" if args[0] == "symbolic-ref" else "1" * 40
    if args[0] == "check-ignore":
        return args[-1]
    if args[0] in ("ls-files", "diff"):
        return ""
    raise AssertionError(args)
desk.git = git
print(json.dumps(desk.run(desk.parser().parse_args(["runtime-status", "--task-id", "task-1"]))))
'''
    result = subprocess.run([sys.executable, "-B", "-c", code, str(root)],
                            cwd=Path(__file__).resolve().parents[1],
                            env=dict(os.environ, CODEX_THREAD_ID="a"),
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    reloaded = json.loads(result.stdout)
    assert reloaded["dispatchState"] == "failed"
    assert reloaded["attemptId"] == "attempt-1"
    assert invoke("runtime-reconcile", "--task-id", "task-1")["safeToResume"]


def test_d13_sequence_skips_done_prerequisite_and_claims_only_authorized_ready(checkout, monkeypatch):
    writer = "00000000-0000-4000-8000-000000000013"
    product = "00000000-0000-4000-8000-000000000014"
    monkeypatch.setenv("CODEX_THREAD_ID", product)
    controller = example("product", "ENHANCEMENT")
    prerequisite = example("product", "RESEARCH")
    next_item = example("product", "RESEARCH")
    change(controller, "triage", "controller", "--target", "D13-3",
           "--related", prerequisite, next_item)
    change(controller, "confirm", "approved", "--by-user")
    change(prerequisite, "triage", "prerequisite", "--target", "D13-2")
    change(prerequisite, "confirm", "approved", "--by-user")
    change(next_item, "triage", "next", "--target", "D14")
    change(next_item, "confirm", "approved", "--by-user")
    monkeypatch.setenv("CODEX_THREAD_ID", writer)
    rev = appoint()
    change(prerequisite, "reply", "active", "old", "--expect", rev)
    change(prerequisite, "reply", "verify", "old tests", "--expect", rev)
    monkeypatch.setenv("CODEX_THREAD_ID", product)
    accepted_prerequisite = change(prerequisite, "verdict", "accepted", "done", "--by-user")
    monkeypatch.setenv("CODEX_THREAD_ID", writer)
    change(prerequisite, "reply", "done", "closed", "--expect", rev,
           "--ticket", accepted_prerequisite["ticket"])
    active = change(controller, "reply", "active", "start", "--expect", rev)
    assert active["status"] == "active"
    sequence = json.loads(desk.file(desk.SEQUENCE_FILE).read_bytes())
    assert sequence["order"] == [controller, next_item]
    assert sequence["taskId"] == controller
    assert sequence["threadId"] == desk.digest(writer.encode())
    assert sequence["controller_ticket"] == active["ticket"]


def test_d13_sequence_close_is_single_use_and_does_not_start_unrelated_ready(checkout, monkeypatch):
    from scripts import inbox_trial as trial

    writer = "00000000-0000-4000-8000-000000000013"
    product = "00000000-0000-4000-8000-000000000014"
    monkeypatch.setenv("CODEX_THREAD_ID", product)
    controller = example("product", "ENHANCEMENT")
    next_item = example("product", "RESEARCH")
    unrelated = example("product", "RESEARCH")
    change(controller, "triage", "controller", "--target", "D13-3", "--related", next_item)
    change(controller, "confirm", "approved", "--by-user")
    change(next_item, "triage", "next", "--target", "D14")
    change(next_item, "confirm", "approved", "--by-user")
    change(unrelated, "triage", "unrelated", "--target", "D15")
    change(unrelated, "confirm", "approved", "--by-user")
    monkeypatch.setenv("CODEX_THREAD_ID", writer)
    rev = appoint()
    active = change(controller, "reply", "active", "start", "--expect", rev)
    record = json.loads(desk.file(desk.SEQUENCE_FILE).read_bytes())
    monkeypatch.setenv("CODEX_THREAD_ID", writer)
    change(controller, "reply", "verify", "tests", "--expect", rev)
    monkeypatch.setenv("CODEX_THREAD_ID", product)
    monkeypatch.setattr(trial, "_cli", lambda: "stub")
    monkeypatch.setattr(desk, "_sequence_send", lambda executable, thread: "queued")
    accepted = change(controller, "verdict", "accepted", "approved", "--by-user")
    monkeypatch.setenv("CODEX_THREAD_ID", writer)
    received = invoke("sequence-receive", "--expect", rev, "--current", controller,
                      "--ticket", accepted["ticket"])
    assert received["action"] == "closed"
    assert received["next"] is not None and received["next"]["id"] == next_item
    assert details(next_item)["receipt"]["status"] == "active"
    assert details(unrelated)["receipt"]["status"] == "ready"
    with pytest.raises(desk.Denied):
        invoke("sequence-receive", "--expect", rev, "--current", controller,
               "--ticket", accepted["ticket"])


def test_d13_plan_rebinds_actual_active_request_and_reports_identifiers(checkout, monkeypatch):
    writer = "00000000-0000-4000-8000-000000000013"
    product = "00000000-0000-4000-8000-000000000014"
    monkeypatch.setenv("CODEX_THREAD_ID", product)
    controller = example("product", "ENHANCEMENT")
    example("product", "RESEARCH")
    change(controller, "triage", "controller", "--target", "D13-3")
    change(controller, "confirm", "approved", "--by-user")
    monkeypatch.setenv("CODEX_THREAD_ID", writer)
    rev = appoint()
    active = change(controller, "reply", "active", "start", "--expect", rev)
    desk.file(desk.SEQUENCE_FILE).unlink()
    current = invoke("status")["revision"]
    rebound = invoke("plan", "--expect", current, "--task", "D13-3 handoff",
                     "scripts/agent_coordination.py", "tests/test_agent_coordination.py",
                     "tests/test_inbox_events.py")
    assert rebound["sequence"]["bound"] is True
    assert rebound["sequence"]["controller"] == controller
    status = invoke("sequence-status")
    assert status["bound"] is True
    assert status["controller"]["taskId"] == controller
    assert status["controller"]["ticket"] == active["ticket"]
    assert set(status["controller"]) >= {"taskId", "dispatchId", "messageId", "threadId", "ticket", "revision"}


def test_d13_binding_failure_returns_diagnostic_error(checkout):
    rev = appoint()
    result = invoke("sequence-bind-existing", "--expect", rev)
    assert result["sequence"]["bound"] is False
    assert "one active D13-3" in result["sequence"]["error"]


def test_sequence_rebind_requires_explicit_user_action_and_preserves_order(checkout, monkeypatch):
    writer = "00000000-0000-4000-8000-000000000013"
    product = "00000000-0000-4000-8000-000000000014"
    monkeypatch.setenv("CODEX_THREAD_ID", product)
    controller = example("product", "ENHANCEMENT")
    next_item = example("product", "RESEARCH")
    change(controller, "triage", "controller", "--target", "D13-3", "--related", next_item)
    change(controller, "confirm", "approved", "--by-user")
    change(next_item, "triage", "next", "--target", "D14")
    change(next_item, "confirm", "approved", "--by-user")
    monkeypatch.setenv("CODEX_THREAD_ID", writer)
    rev = appoint()
    active = change(controller, "reply", "active", "start", "--expect", rev)
    before = json.loads(desk.file(desk.SEQUENCE_FILE).read_bytes())
    before["deliveries"][controller] = {
        "taskId": controller,
        "dispatchId": desk._sequence_digest("dispatch", controller),
        "messageId": desk._sequence_digest("message", controller),
        "threadId": before["thread"],
        "ticket": active["ticket"],
        "revision": before["revision"],
        "outcome": "unknown",
        "updated": desk.now(),
    }
    desk._sequence_save(before)
    monkeypatch.setenv("CODEX_THREAD_ID", "00000000-0000-4000-8000-000000000015")
    current = appoint(invoke("status")["revision"], "takeover")
    rebound = invoke("sequence-rebind", "--expect", current, "--by-user")
    assert rebound["sequence"]["bound"] is True
    after = rebound["sequence"]
    assert after["order"] == before["order"]
    assert after["cursor"] == before["cursor"]
    assert after["revision"] == current
    assert after["controller_ticket"] == active["ticket"]
    assert after["deliveries"][controller]["revision"] == before["deliveries"][controller]["revision"]
    assert invoke("sequence-status")["bound"] is True


def test_sequence_start_rejects_stale_ready_history_for_active_controller(checkout, monkeypatch):
    writer = "00000000-0000-4000-8000-000000000013"
    product = "00000000-0000-4000-8000-000000000014"
    monkeypatch.setenv("CODEX_THREAD_ID", product)
    controller = example("product", "ENHANCEMENT")
    change(controller, "triage", "controller", "--target", "D16b")
    change(controller, "confirm", "approved", "--by-user")
    monkeypatch.setenv("CODEX_THREAD_ID", writer)
    rev = appoint()
    change(controller, "reply", "active", "start", "--expect", rev)
    rev = invoke("status")["revision"]
    change(controller, "reply", "verify", "pause", "--expect", rev)
    rev = invoke("status")["revision"]
    change(controller, "reply", "active", "resume", "--expect", rev)
    current = invoke("status")["revision"]
    result = invoke("sequence-start", "--expect", current, "--by-user", "--order", controller)
    assert result["sequence"]["bound"] is False
    assert "user-ready" in result["sequence"]["error"]


def test_sequence_rebind_uses_current_item_after_sequence_advances(checkout, monkeypatch):
    writer = "00000000-0000-4000-8000-000000000013"
    product = "00000000-0000-4000-8000-000000000014"
    monkeypatch.setenv("CODEX_THREAD_ID", product)
    first = example("product", "ENHANCEMENT")
    second = example("product", "RESEARCH")
    change(first, "triage", "first", "--target", "D16b")
    change(first, "confirm", "approved", "--by-user")
    change(second, "triage", "second", "--target", "D16c")
    change(second, "confirm", "approved", "--by-user")
    monkeypatch.setenv("CODEX_THREAD_ID", writer)
    rev = appoint()
    change(first, "reply", "active", "start", "--expect", rev)
    current = invoke("status")["revision"]
    started = invoke("sequence-start", "--expect", current, "--by-user", "--order", first, second)
    assert started["sequence"]["bound"] is True
    change(first, "reply", "verify", "送验", "--expect", current)
    monkeypatch.setenv("CODEX_THREAD_ID", product)
    accepted = invoke("verdict", "product", first, "accepted", "通过", "--by-user", "--ticket", details(first)["ticket"])
    assert accepted["status"] == "accepted"
    monkeypatch.setenv("CODEX_THREAD_ID", writer)
    current = invoke("status")["revision"]
    accepted_ticket = details(first)["ticket"]
    received = invoke("sequence-receive", "--expect", current, "--current", first, "--ticket", accepted_ticket, "--manual")
    assert received["next"]["id"] == second and received["next"]["status"] == "active"
    changed = invoke("plan", "--expect", current, "--task", "rebind", "scripts/agent_coordination.py", "tests/test_agent_coordination.py")
    rebound = invoke("sequence-rebind", "--expect", changed["revision"], "--by-user")
    assert rebound["sequence"]["bound"] is True


def test_completed_stale_sequence_is_reported_without_blocking_diagnosis(checkout, monkeypatch):
    writer = "00000000-0000-4000-8000-000000000013"
    product = "00000000-0000-4000-8000-000000000014"
    monkeypatch.setenv("CODEX_THREAD_ID", product)
    controller = example("product", "ENHANCEMENT")
    change(controller, "triage", "controller", "--target", "D13-3")
    change(controller, "confirm", "approved", "--by-user")
    monkeypatch.setenv("CODEX_THREAD_ID", writer)
    rev = appoint()
    change(controller, "reply", "active", "start", "--expect", rev)
    record = json.loads(desk.file(desk.SEQUENCE_FILE).read_bytes())
    record["cursor"] = len(record["order"])
    desk._sequence_save(record)
    current = invoke("plan", "--expect", invoke("status")["revision"], "--task", "maintenance",
                     "scripts/agent_coordination.py", "tests/test_agent_coordination.py")
    status = invoke("sequence-status")
    assert status["bound"] is False
    assert status["completed"] is True and status["stale"] is True
    assert current["revision"] != record["revision"]


def test_sequence_start_archives_completed_sequence_and_uses_explicit_order(checkout, monkeypatch):
    writer = "00000000-0000-4000-8000-000000000013"
    product = "00000000-0000-4000-8000-000000000014"
    monkeypatch.setenv("CODEX_THREAD_ID", product)
    old = example("product", "ENHANCEMENT")
    change(old, "triage", "old", "--target", "D13-3")
    change(old, "confirm", "approved", "--by-user")
    monkeypatch.setenv("CODEX_THREAD_ID", writer)
    rev = appoint()
    change(old, "reply", "active", "start", "--expect", rev)
    old_record = json.loads(desk.file(desk.SEQUENCE_FILE).read_bytes())
    old_record["cursor"] = len(old_record["order"])
    desk._sequence_save(old_record)
    monkeypatch.setenv("CODEX_THREAD_ID", product)
    first = example("product", "RESEARCH")
    second = example("product", "DATA")
    change(first, "triage", "first", "--target", "D16b")
    change(first, "confirm", "approved", "--by-user")
    change(second, "triage", "second", "--target", "D16c")
    change(second, "confirm", "approved", "--by-user")
    monkeypatch.setenv("CODEX_THREAD_ID", writer)
    current = invoke("status")["revision"]
    change(first, "reply", "active", "start", "--expect", current)
    current = invoke("status")["revision"]
    started = invoke("sequence-start", "--expect", current, "--by-user", "--order", first, second)
    assert started["sequence"]["bound"] is True
    assert started["sequence"]["order"] == [first, second]
    assert started["sequence"]["cursor"] == 0
    archives = list((desk.ROOT / desk.LOCAL).glob("inbox-sequence.json.archive-*.json"))
    assert len(archives) == 1
    assert invoke("sequence-status")["current"] == first
