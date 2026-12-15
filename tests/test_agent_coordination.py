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
        name = args[-1]
        return name if ".local." in name or name.startswith((".agent-local/", "data/", "alt/")) else ""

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
    for path in ("data/review_reports/20261216.json", "alt/review_reports/20261216.md",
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
    for progress in ("active", "deferred", "done"):
        invoke("reply", key, progress, "note", "--expect", rev)
        statuses = {t["id"]: t["receipt"]["status"] for t in invoke("inbox")["items"]}
        assert statuses == {key: progress, another: "pending"}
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
