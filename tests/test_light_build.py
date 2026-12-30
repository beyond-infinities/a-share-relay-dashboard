import json

import pytest

from scripts import build_light as build, light_launcher as launch


def inventory():
    return build.FIXED | {build.EXTENSION, "src/config.py", "src/common/price_limits.py"}


def test_archive_selection_is_explicit():
    public = inventory()
    excluded = {"config.local.toml", "STATUS.local.md", "frontend/.env", "data/private.py",
                "data/trades.csv", "frontend/dist/assets/local.js", "scripts/ops.py",
                "frontend/src/extension.local.ts", "src/secrets.local.py", "src/private/trade.py",
                "venv/tools.py", "ui/app.py", ".agent-local/a.py", "src/../bad.py"}
    assert set(build.inputs(public | excluded, excluded, [])) == public
    pending = {"src/storage/price.py", "frontend/src/components/Chart.tsx"}
    with pytest.raises(ValueError):
        build.inputs(public, pending, ["src/storage/price.py"])
    with pytest.raises(ValueError):
        build.inputs(public, excluded, ["config.local.toml"])
    assert set(build.inputs(public, pending | excluded, pending)) == public | pending
    with pytest.raises(ValueError):
        build.inputs(public - {build.EXTENSION}, [], [])


def test_light_package_keeps_report_readers_without_engineering_commands():
    readers = {"src/review_report.py", "src/review_discussion.py", "src/experience_journal.py"}
    commands = {"scripts/review_discussion.py", "scripts/agent_coordination.py", "AGENTS.md",
                ".agents/skills/relay-discussion/SKILL.md", ".git/config"}
    assert set(build.inputs(inventory() | readers | commands, [], [])) == inventory() | readers
    for name in commands:
        with pytest.raises(ValueError):
            build.inputs(inventory(), [name], [name])


def test_public_extension_guard(tmp_path, monkeypatch):
    for name in inventory():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"changed")
    monkeypatch.setattr(build.desk, "ROOT", tmp_path)
    monkeypatch.setattr(build.desk, "git", lambda *args: "\0".join(inventory()) if "--cached" in args else "")
    from src.config import load_local_config
    with pytest.raises(ValueError, match="扩展槽"):
        build.public_sources([], load_local_config(base_dir=tmp_path, config_path=tmp_path / "unused"))


def bundle(root):
    files = build.assemble({name: b"public" for name in inventory()}, {
        launch.INDEX: b'<script src="/assets/main.js"></script><link href="/assets/main.css">',
        "frontend/dist/assets/main.js": b"import('./lazy.js')",
        "frontend/dist/assets/lazy.js": b"chunk",
        "frontend/dist/assets/main.css": b"style",
    })
    assert files["start-light.bat"] and files["README.md"]
    assert "docs/LIGHT_INSTALL.md" not in files
    for name, blob in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(blob)
    launch.check_bundle(root)


@pytest.mark.parametrize("target", [launch.REQUIREMENTS, launch.INDEX, "src/config.py",
                                    "frontend/dist/assets/main.css", "frontend/dist/assets/lazy.js"])
def test_reject_modified_or_missing_assets(tmp_path, target):
    bundle(tmp_path)
    (tmp_path / target).write_bytes(b"mixed version")
    with pytest.raises(launch.LaunchError):
        launch.check_bundle(tmp_path)
    (tmp_path / target).unlink()
    with pytest.raises(launch.LaunchError):
        launch.check_bundle(tmp_path)


def test_reject_invalid_manifest_and_unlisted_entrypoint(tmp_path):
    bundle(tmp_path)
    path = tmp_path / launch.MANIFEST
    manifest = json.loads(path.read_bytes())
    for invalid in ([], {}, {**manifest, "scripts/../hidden": "bad"},
                    {k: v for k, v in manifest.items() if not k.endswith("/main.js")}):
        path.write_text(json.dumps(invalid), encoding="utf-8")
        with pytest.raises(launch.LaunchError):
            launch.check_bundle(tmp_path)
