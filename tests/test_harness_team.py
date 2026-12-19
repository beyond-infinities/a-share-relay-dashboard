"""Offline team-controller tests using only synthetic registrations and local repositories."""

import pytest

from scripts import agent_coordination as desk
from scripts import harness_queue as queue


def test_tier_and_order():
    assert queue.route("small") == "solo"
    assert queue.route("module") == "solo_review"
    assert queue.route("architecture") == "agree_interfaces"
    assert queue.route("parallel", True) == "worktrees"
    spec = [dict(id=k, paths=[f"src/{k}.py"], needs=["a", "b"] if k == "d" else []) for k in "dabc"]
    jobs = queue.parse_jobs(spec, [item["paths"][0] for item in spec])
    assert [j["id"] for j in queue.ready(jobs)] == ["a", "b"]
    jobs[0]["state"] = "open"
    assert queue.ready(jobs) == []
    jobs[0]["state"] = jobs[1]["state"] = "integrated"
    assert [j["id"] for j in queue.ready(jobs)] == ["c", "d"]


@pytest.mark.parametrize("key,other,needs", [
    ("a", "src/b.py", []), ("b", "src/A.py", []), ("b", "src/a.py/x.py", []),
    ("b", "src/../private.py", []), ("b", "data/a.py", []), ("b", "src/b.py", ["b"]),
    ("b", "src/b.py", ["unknown"]), ("b", "src/.git/x.py", []), ("b", "src/private.local.py", []),
])
def test_queue_rejects_collisions_aliases_and_bad_graph(key, other, needs):
    with pytest.raises(desk.Denied):
        queue.parse_jobs([dict(id="a", paths=["src/a.py"]), dict(id=key, paths=[other], needs=needs)],
                         ["src/a.py", other])


@pytest.fixture
def repository(tmp_path, monkeypatch):
    """A new local Git repository with synthetic committed, edited and untracked sources."""
    from scripts import harness_worktrees as trees

    monkeypatch.setattr(desk, "ROOT", tmp_path)
    monkeypatch.setenv("CODEX_THREAD_ID", "synthetic")
    monkeypatch.setenv("ASHARE_CONFIG_PATH", str(tmp_path / "config.local.toml"))
    monkeypatch.delenv("ASHARE_DATA_DIR", raising=False)
    trees._git(tmp_path, "init", "--quiet", "-b", "main")
    (tmp_path / ".gitignore").write_text("/.agent-local/\n*.local.md\nconfig.local.toml\ndata/\n")
    (tmp_path / "src").mkdir()
    source = tmp_path / "src/sample.py"
    source.write_bytes(b"value = 1\n")
    trees._git(tmp_path, "add", ".gitignore", "src/sample.py")
    trees._git(tmp_path, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
               "commit", "-q", "-m", "synthetic")
    source.write_bytes(b"value = 2\n")
    (tmp_path / "src/new.py").write_text("value = 3\n")
    (tmp_path / "ENGINEERING.local.md").write_text("private")
    (tmp_path / desk.LOCAL).mkdir()
    return tmp_path


def test_real_two_worktrees_have_dirty_snapshot_and_no_private_files(repository):
    from scripts import harness_worktrees as trees

    head = desk.baseline()["head"]
    token = "b" * 32
    files = trees.public_files()
    original = desk.git("worktree", "list")
    trees.create(token, [{"id": "a"}, {"id": "b"}], head, files)
    first, second = (trees.directory(token, key) for key in ("a", "b"))
    assert not (first / "ENGINEERING.local.md").exists()
    assert (first / "src/sample.py").read_text() == "value = 2\n"
    assert (second / "src/new.py").is_file()
    (first / "src/sample.py").write_text("changed")
    assert trees.scan(token, "a", head) != files
    assert trees.scan(token, "b", head) == trees.public_files() == files
    assert desk.git("worktree", "list") == original
    trees._git(first, "add", "src/sample.py")
    import subprocess
    with pytest.raises(subprocess.CalledProcessError):
        trees.scan(token, "a", head)


@pytest.fixture
def active_team(repository):
    from scripts import harness_team as team
    from tests.test_agent_coordination import invoke, details
    from tests.test_harness_review import ready, act

    revision = invoke("claim", "--expect", "empty", "--by-user", "--task", "team",
                      "src/sample.py", "src/new.py", "src/a.py", "src/b.py", "ENGINEERING.local.md")["revision"]
    key = ready(revision)
    act(key, "start")

    def call(op, *extra, spec=None):
        args = team.parser().parse_args([op, "--id", key, "--ticket", details(key)["ticket"],
                                         "--expect", revision, *extra])
        return team.run(args, spec)

    return key, call


def team_plan(call, needs=False):
    jobs = [dict(id="a", paths=["src/a.py"]),
            dict(id="b", paths=["src/b.py"], needs=["a"] if needs else [])]
    return call("plan", "--tier", "parallel", "--interfaces-ready", "--by-user", spec=jobs)


def test_permissions_queue_and_verify_guard(active_team):
    from tests.test_harness_review import act
    key, call = active_team
    assert call("plan", "--tier", "small")["workers"] == 0
    assert call("plan", "--tier", "architecture")["mode"] == "agree_interfaces"
    with pytest.raises(desk.Denied):
        call("plan", "--tier", "parallel", "--interfaces-ready", spec=[dict(id="a", paths=["src/a.py"])])
    assert team_plan(call, True)["ready"] == ["a"]
    with pytest.raises(desk.Denied):
        team_plan(call)
    with pytest.raises(desk.Denied, match="integrate"):
        act(key, "verify", "--note", "not ready")
    assert call("stop")["phase"] == "stopped"
    assert team_plan(call)["ready"] == ["a", "b"]


def fill(call, repository):
    opened = call("open")
    dirs = {}
    for assignment in opened["assignments"]:
        key = assignment["id"]
        dirs[key] = folder = repository / assignment["directory"]
        (folder / f"src/{key}.py").write_text(f"name = '{key}'\n")
    return dirs


def passed(*args):
    return dict(passed=1, suite="targeted", elapsedMs=12, logId="test-synthetic")


def test_integration_conflicts_and_resume(active_team, repository, monkeypatch):
    from scripts import harness_team as team
    from scripts import harness_worktrees as trees
    from tests.test_harness_review import act

    key, call = active_team
    team_plan(call)
    dirs = fill(call, repository)
    with pytest.raises(desk.Denied):
        call("open")
    unexpected = dirs["a"] / "src/new.py"
    originally = unexpected.read_bytes()
    unexpected.write_text("wrong")
    with pytest.raises(desk.Denied):
        call("check")
    unexpected.write_bytes(originally)
    first = dirs["a"] / "src/a.py"
    saved_first = first.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(team, "_test_one", lambda *args: pytest.fail("invalid bytes reached pytest"))
        for invalid in (b"binary\x00", b"\xff"):
            first.write_bytes(invalid)
            with pytest.raises(desk.Denied):
                call("check")
        assert call("status")["phase"] == "open"
    first.write_bytes(saved_first)
    with monkeypatch.context() as patch:
        patch.setattr(team, "_test_one", lambda *args: dict(passed(*args), passed=0))
        assert call("check")["phase"] == "open"
        with pytest.raises(desk.Denied):
            call("integrate")
    monkeypatch.setattr(team, "_test_one", passed)
    assert call("check")["phase"] == "passed"
    source = dirs["b"] / "src/b.py"
    saved = source.read_bytes()
    source.write_text("new version")
    with pytest.raises(desk.Denied):
        call("integrate")
    assert not (repository / "src/a.py").exists()
    source.write_bytes(saved)
    parent = repository / "src/sample.py"
    saved = parent.read_bytes()
    parent.write_text("keep my edits")
    with pytest.raises(desk.Denied):
        call("integrate")
    assert parent.read_text() == "keep my edits"
    parent.write_bytes(saved)
    original = trees.apply_file
    with monkeypatch.context() as patch:
        def interrupt(name, data, before):
            if name == "src/b.py":
                raise OSError
            original(name, data, before)
        patch.setattr(trees, "apply_file", interrupt)
        with pytest.raises(OSError):
            call("integrate")
    assert call("status")["phase"] == "integrating"
    assert call("integrate")["phase"] == "complete"
    assert (repository / "src/b.py").read_bytes() == source.read_bytes()
    assert call("status")["metrics"]["retries"] == 1
    with pytest.raises(desk.Denied):
        call("integrate")
    with pytest.raises(desk.Denied, match="full validate"):
        act(key, "verify", "--note", "bypass full suite")
    monkeypatch.setattr(team.validation, "_python", lambda *args: None)
    monkeypatch.setattr(team.validation, "run_tests", lambda folder: 2)
    assert act(key, "validate")["requestStage"] == "verify"


def test_dependency_sees_integrated_parent(active_team, repository, monkeypatch):
    from scripts import harness_team as team
    _, call = active_team
    team_plan(call, True)
    monkeypatch.setattr(team, "_test_one", passed)
    assert set(fill(call, repository)) == {"a"}
    call("check")
    assert call("integrate")["ready"] == ["b"]
    integrated = repository / "src/a.py"
    expected = integrated.read_bytes()
    integrated.unlink()
    with pytest.raises(desk.Denied, match="dependency baseline changed"):
        call("open")
    assert not integrated.exists()
    integrated.write_bytes(expected)
    dirs = fill(call, repository)
    assert set(dirs) == {"b"} and (dirs["b"] / "src/a.py").exists()
    call("check")
    assert call("integrate")["metrics"]["rounds"] == 2
