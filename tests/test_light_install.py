"""Offline tests for the Windows light archive installer."""
import os
import subprocess
from types import SimpleNamespace

import pytest

from scripts import light_launcher as launch
from src.config import load_local_config


def fixture_paths(root):
    env = root / "venv/relay-light"
    env.mkdir(parents=True)
    req = root / launch.REQUIREMENTS
    req.parent.mkdir()
    req.write_bytes(b"demo")
    return env, req


@pytest.mark.parametrize("fail_step", [0, 1, 2])
def test_interrupted_install_retries_then_reuses(tmp_path, monkeypatch, fail_step):
    env, req = fixture_paths(tmp_path)
    commands = []
    python = env / "Scripts/python.exe"

    def run(cmd, check):
        assert check
        commands.append(cmd)
        if "venv" in cmd:
            python.parent.mkdir(exist_ok=True)
            python.touch()
        if len(commands) == fail_step + 1:
            raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(launch.subprocess, "run", run)
    with pytest.raises(subprocess.CalledProcessError):
        launch.prepare(tmp_path, env)
    assert not (env / "ready.txt").read_bytes()
    assert launch.prepare(tmp_path, env) == (python, True)
    assert commands[-2][-3:] == ["install", "-r", str(req)]
    assert "--require-virtualenv" in commands[-2]
    assert commands[-1][-2:] == ["--runtime", "--check"]
    count = len(commands)
    assert launch.prepare(tmp_path, env) == (python, False)
    assert len(commands) == count
    req.write_bytes(b"changed")
    assert launch.prepare(tmp_path, env) == (python, True)
    assert launch.prepare(tmp_path, env, repair=True) == (python, True)
    assert len(commands) == count + 6


def test_unrelated_environment_is_not_reused(tmp_path):
    env, _ = fixture_paths(tmp_path)
    existing = env / "personal"
    existing.write_bytes(b"preserve")
    with pytest.raises(launch.LaunchError):
        launch.prepare(tmp_path, env, repair=True)
    assert existing.read_bytes() == b"preserve"
    assert not (env / "ready.txt").exists()


def test_supplied_runtime_skips_installer_and_venv(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delenv("ASHARE_DATA_DIR", raising=False)
    monkeypatch.delenv("ASHARE_CONFIG_PATH", raising=False)
    monkeypatch.setattr(launch, "ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)
    checked = []
    monkeypatch.setattr(launch, "check_bundle", checked.append)
    monkeypatch.setattr(launch, "runtime", lambda args, cfg: checked.append(args.check))
    monkeypatch.setattr(launch.sys, "argv", ["light", "--runtime", "--check"])
    assert launch.main() == 0
    assert checked == [tmp_path, True]
    assert not list(tmp_path.iterdir())


def test_packaged_runtime_pins_preflight_before_binding(tmp_path, monkeypatch):
    from dataclasses import replace
    from scripts import experience_frontend as http

    monkeypatch.delenv("ASHARE_DATA_DIR", raising=False)
    monkeypatch.delenv("ASHARE_CONFIG_PATH", raising=False)
    cfg = load_local_config(base_dir=tmp_path)
    changed = replace(cfg, log_dir=tmp_path / "other")
    monkeypatch.setattr(http, "load_local_config", lambda: changed)
    monkeypatch.setattr("src.experience_workspace.load_local_config", lambda: changed)
    monkeypatch.setattr(http, "LoopbackHTTPServer", lambda *a: pytest.fail("unexpected listener"))
    with pytest.raises(launch.LaunchError, match="配置"):
        launch.runtime(SimpleNamespace(check=False, port=0, no_browser=True), cfg)
    assert not cfg.data_dir.exists()


@pytest.mark.parametrize("key", ["ASHARE_DATA_DIR", "ASHARE_CONFIG_PATH"])
def test_no_accidental_external_overrides(tmp_path, monkeypatch, key):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(launch, "ROOT", tmp_path)
    monkeypatch.setattr(launch, "check_bundle", lambda _: None)
    monkeypatch.setattr(launch.sys, "argv", ["light", "--check"])
    monkeypatch.setenv(key, str(tmp_path / "another"))
    with pytest.raises(launch.LaunchError, match="外部"):
        launch.main()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("body", [
    'forbidden_legacy_paths=["venv"]', 'forbidden_legacy_paths=["venv/relay-light/Lib"]',
    'data_dir="venv"', 'log_dir="venv/relay-light/logs"', 'invalid=[',
])
def test_preflight_runs_before_setup_lock(tmp_path, monkeypatch, body):
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(launch, "ROOT", tmp_path)
    monkeypatch.setattr(launch, "check_bundle", lambda _: None)
    monkeypatch.setattr(launch.sys, "argv", ["light", "--check"])
    monkeypatch.delenv("ASHARE_DATA_DIR", raising=False)
    monkeypatch.delenv("ASHARE_CONFIG_PATH", raising=False)
    (tmp_path / "config.local.toml").write_text("[paths]\n" + body, encoding="utf8")
    with pytest.raises(launch.LaunchError):
        launch.main()
    assert not (tmp_path / "venv").exists()


def test_light_database_aliases_are_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(launch, "ROOT", tmp_path)
    monkeypatch.delenv("ASHARE_DATA_DIR", raising=False)
    monkeypatch.delenv("ASHARE_CONFIG_PATH", raising=False)
    config = load_local_config(base_dir=tmp_path)
    config.data_dir.mkdir()
    config.market_db_path.write_bytes(b"original")
    config.history_db_path.hardlink_to(config.market_db_path)
    with pytest.raises(launch.LaunchError, match="同一文件"):
        launch.preflight(None)
    assert config.market_db_path.read_bytes() == b"original"


def test_config_conflicts_stop_before_start(tmp_path, monkeypatch):
    monkeypatch.setattr(launch, "ROOT", tmp_path)
    monkeypatch.delenv("ASHARE_DATA_DIR", raising=False)
    monkeypatch.delenv("ASHARE_CONFIG_PATH", raising=False)
    cfg = lambda: load_local_config(base_dir=tmp_path)
    launch.validate_config(cfg())
    path = tmp_path / "config.local.toml"
    for text in ("broken = [", '[paths]\nhistory_db="data/market.db"',
                 '[paths]\nforbidden_legacy_paths=["data"]'):
        path.write_text(text, encoding="utf8")
        with pytest.raises(launch.LaunchError):
            launch.validate_config(cfg())
    assert not (tmp_path / "data").exists()


def test_interrupted_check_does_not_return_success(tmp_path, monkeypatch):
    env, _ = fixture_paths(tmp_path)

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(launch, "main", lambda: launch.prepare(tmp_path, env))
    monkeypatch.setattr(launch.subprocess, "run", interrupted)
    assert launch.cli() == 130
    assert not (env / "ready.txt").read_bytes()


@pytest.mark.parametrize("target", ["pyvenv.cfg", "Lib/site-packages/pkg/demo.py"])
def test_repair_cannot_overwrite_linked_files(tmp_path, monkeypatch, target):
    env, _ = fixture_paths(tmp_path)
    (env / "ready.txt").touch()
    original = tmp_path / "protected"
    original.write_bytes(b"keep")
    path = env / target
    path.parent.mkdir(parents=True, exist_ok=True)
    path.hardlink_to(original)
    monkeypatch.setattr(launch.subprocess, "run", lambda *a, **kw: pytest.fail("installer called"))
    with pytest.raises(launch.LaunchError):
        launch.prepare(tmp_path, env, repair=True)
    assert original.read_bytes() == b"keep"


def test_environment_link_rejected(tmp_path):
    original = tmp_path / "protected"
    original.write_bytes(b"keep")
    (tmp_path / "ready.txt").hardlink_to(original)
    with pytest.raises(launch.LaunchError):
        launch.local(tmp_path, "ready.txt")
    assert original.read_bytes() == b"keep"


if os.name == "nt":
    def test_windows_install_lock_releases_after_error(tmp_path):
        with pytest.raises(launch.LaunchError):
            with launch.install_lock(tmp_path), launch.install_lock(tmp_path):
                pytest.fail("second lock succeeded")
        with launch.install_lock(tmp_path):
            assert (tmp_path / "setup.lock").exists()


def test_browser_opens_after_bind_and_failure_is_nonfatal(tmp_path, monkeypatch, capsys):
    import webbrowser
    from scripts import experience_frontend as ui
    monkeypatch.delenv("ASHARE_CONFIG_PATH", raising=False)
    monkeypatch.delenv("ASHARE_DATA_DIR", raising=False)
    cfg = load_local_config(base_dir=tmp_path)
    monkeypatch.setattr(ui, "load_local_config", lambda: cfg)
    monkeypatch.setattr("src.experience_workspace.load_local_config", lambda: cfg)
    seen = []

    def bind(address, handler):
        seen.append(address)
        return SimpleNamespace(server_address=("127.0.0.1", 12345),
                               serve_forever=lambda: seen.append("serve"),
                               server_close=lambda: seen.append("close"))

    def browser(url):
        seen.append(url)
        raise webbrowser.Error()

    monkeypatch.setattr(ui, "LoopbackHTTPServer", bind)
    monkeypatch.setattr(webbrowser, "open", browser)
    for auto in (False, True):
        seen.clear()
        ui.run_server(port=0, db_path=tmp_path / "empty.db", history_db_path=tmp_path / "empty.duckdb",
                      open_browser=auto)
        url = "http://127.0.0.1:12345/"
        assert seen == [("127.0.0.1", 0)] + ([url] if auto else []) + ["serve", "close"]
        assert url in capsys.readouterr().out
    assert not list(tmp_path.iterdir())
