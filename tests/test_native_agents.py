"""Offline contract tests. Never start a model, read private notes or modify the real inbox."""
import json
import shutil
from pathlib import Path

import pytest

from scripts import agent_coordination as desk


ROOT = Path(__file__).resolve().parents[1]
ROLES = {
    "relay_pm": ("product", "产品评审稿", "triage"),
    "relay_engineer": ("engineer", "工程评估稿", "audit"),
    "relay_journal": ("review", "盘后复盘草稿", "request review"),
    "relay_sync": ("sync", "数据核对清单", "request sync"),
    "relay_qa": ("readonly", "独立复核结论", "证据不足"),
}


def invoke(*argv):
    return desk.run(desk.parser().parse_args(argv))


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(desk, "ROOT", tmp_path)
    monkeypatch.setenv("CODEX_THREAD_ID", "synthetic-parent")
    monkeypatch.setenv("ASHARE_CONFIG_PATH", str(tmp_path / "missing.toml"))
    monkeypatch.delenv("ASHARE_DATA_DIR", raising=False)
    (tmp_path / ".git").mkdir()

    def git(*args):
        if args[0] == "ls-files":
            return ""
        if args[0] == "check-ignore":
            return args[-1] if args[-1].startswith(".agent-local/") else ""
        if args[0] == "symbolic-ref":
            return "main"
        assert args[0] == "rev-parse"
        return "a" * 40

    monkeypatch.setattr(desk, "git", git)
    for name in ROLES:
        rel = f".codex/agents/{name}.toml"
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, tmp_path / rel)
    return tmp_path


def test_native_profile_contract_and_readonly_discovery(isolated):
    result = invoke("roles")
    assert {p["name"]: p["role"] for p in result["profiles"]} == {
        name: role for name, (role, _, _) in ROLES.items()
    }
    for name, (_, header, purpose) in ROLES.items():
        profile, = invoke("roles", name)["profiles"]
        assert profile["access"] == "readonly"
        config = desk.tomllib.loads((isolated / desk.PROFILE_FILES[name]).read_text(encoding="utf8"))
        instructions = config["developer_instructions"]
        for marker in (header, purpose, "只读", "父会话", "不得再委派", "禁止使用 --by-user"):
            assert marker in instructions
        assert config["features"].get("shell_tool") is (
            None if name in ("relay_engineer", "relay_qa") else False)
    assert not (isolated / desk.LOCAL).exists()


def test_exact_engineer_scope_only_and_no_role_aliases(isolated):
    paths = list(desk.PROFILE_FILES.values())
    assert set(paths) == {f".codex/agents/{name}.toml" for name in ROLES}
    rev = invoke("claim", "--expect", "empty", "--task", "roles", "--by-user", *paths)["revision"]
    assert invoke("check", "--expect", rev, "engineer", *paths)["allowed"]
    for role in ("product", "sync", "review", "readonly"):
        with pytest.raises(desk.Denied):
            invoke("check", role, paths[0])
    for name in ROLES:
        with pytest.raises(SystemExit):
            invoke("request", name, "no role escalation")
        with pytest.raises(SystemExit):
            invoke("check", name, paths[0])
    for path in (".codex/config.toml", ".codex/agents/other.toml", ".codex/agents/relay_pm.toml.bak",
                 ".codex/agents/x/relay_pm.toml", ".codex/agents/../config.toml"):
        with pytest.raises(desk.Denied):
            invoke("plan", "--expect", rev, "--task", "wider scope", path)
    assert invoke("status")["revision"] == rev


def test_ticket_handoff_filters_private_text_and_cannot_impersonate_owner(isolated, monkeypatch):
    rev = invoke("claim", "--expect", "empty", "--task", "synthetic", "--by-user", "AGENTS.md")["revision"]
    key = invoke("request", "review", "private narrative", "--kind", "BUG", "--steps", "private steps",
                 "--criteria", "private check", "--expected", "private result")["id"]
    row, = invoke("inbox", "--id", key)["items"]
    ticket = invoke("triage", "product", key, "private note", "--priority", "P1",
                    "--blocking", "partial", "--target", "private milestone", "--ticket", row["ticket"])
    monkeypatch.setenv("CODEX_THREAD_ID", "synthetic-child")
    folder = isolated / desk.LOCAL
    before = {p.name: p.read_bytes() for p in folder.iterdir()}
    for name in ROLES:
        bundle = invoke("roles", name, "--id", key)
        assert bundle["request"] == dict(id=key, source="review", stage="proposed",
                                         kind="BUG", priority="P1", blocking="partial")
        assert "private" not in json.dumps(bundle)
        assert set(bundle) == {"profiles", "request"}
    with pytest.raises(desk.Denied):
        invoke("reply", key, "deferred", "no", "--ticket", ticket["ticket"], "--expect", rev)
    with pytest.raises(desk.Denied):
        invoke("roles", "relay_pm", "--id", "../invalid")
    assert before == {p.name: p.read_bytes() for p in folder.iterdir()}


def test_handoff_and_inbox_reject_the_same_damaged_primary(isolated):
    first = invoke("request", "review", "private source")
    second = invoke("request", "product", "private primary")
    key = first["id"]
    invoke("duplicate", "product", key, second["id"], "private note", "--ticket", first["ticket"])
    lookup = ("roles", "relay_pm", "--id", key)
    view = invoke(*lookup)
    assert view["request"]["stage"] == "duplicate"
    assert "private" not in json.dumps(view) and second["id"] not in json.dumps(view)
    original = desk.file(second["id"] + ".request.json")
    raw = original.read_bytes()
    original.unlink()
    for command in (lookup, ("inbox", "--id", key)):
        with pytest.raises((desk.Denied, FileNotFoundError)):
            invoke(*command)
    original.write_bytes(raw)
    # Emulate a damaged on-disk chain, bypassing the normal guard on creation.
    cycle = dict(status="duplicate", role="product", actor="test", note="private",
                 updated="today", by_user=False, duplicate_of=key)
    desk.save(second["id"] + ".receipt.json", desk.encode(dict(
        version=2, id=second["id"], request_hash=desk.digest(raw), legacy=None, events=[cycle])))
    for command in (lookup, ("inbox", "--id", key)):
        with pytest.raises(desk.Denied):
            invoke(*command)


def test_profile_drift_is_not_silently_accepted(isolated):
    path = isolated / desk.PROFILE_FILES["relay_pm"]
    original = path.read_text(encoding="utf8")
    for broken in (original.replace("relay_pm", "other"),
                   original.replace("shell_tool = false", "shell_tool = true"),
                   original.replace("shell_tool = false", "shell_tool = 0"),
                   original.replace("developer_instructions =", "missing ="),
                   'sandbox_mode = "workspace-write"\n' + original,
                   original + "\n[extra]\nx = 1\n", "bad = ["):
        path.write_text(broken, encoding="utf8")
        with pytest.raises((desk.Denied, ValueError)):
            invoke("roles", "relay_pm")
    path.unlink()
    with pytest.raises(FileNotFoundError):
        invoke("roles")
    assert invoke("roles", "relay_qa")["profiles"][0]["name"] == "relay_qa"
    assert not (isolated / desk.LOCAL).exists()
