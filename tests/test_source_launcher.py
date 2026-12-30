"""Source entry behavior with synthetic assets and private temporary paths only."""
from __future__ import annotations

from contextlib import closing
from http.client import HTTPConnection
import json
import os

import pytest

from scripts import experience_frontend as http
from scripts import light_launcher
from scripts import source_launcher as start


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    monkeypatch.setattr(start, "ROOT", tmp_path)
    monkeypatch.setattr(light_launcher, "ROOT", tmp_path)
    monkeypatch.setattr("src.experience_workspace.DEFAULT_CONFIG_PATH", tmp_path / "config.local.toml")
    monkeypatch.delenv("ASHARE_CONFIG_PATH", raising=False)
    monkeypatch.delenv("ASHARE_DATA_DIR", raising=False)
    ui = tmp_path / "frontend"
    source = {name: b"input" for name in start.INPUTS}
    source.update({"src/main.tsx": b"test", "src/components/WorkbenchExtension.tsx": b"standard"})
    assets = {"index.html": b'<script src="/assets/app.js"></script><link href="/assets/a.css">',
              "assets/app.js": b'import("./lazy.js")', "assets/lazy.js": b"chunk", "assets/a.css": b"style"}
    receipt = {"version": 1, "source": start.digest(source), "assets": start.digest(assets)}
    for folder, files in ((ui, source), (ui / "dist", assets)):
        for name, data in files.items():
            path = folder / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(data)
    (ui / "dist/relay-build.json").write_text(json.dumps(receipt))
    return tmp_path


@pytest.mark.parametrize("name,change", [
    ("dist/relay-build.json", None), ("dist/relay-build.json", b"broken"),
    ("dist/index.html", None), ("dist/assets/a.css", None), ("dist/assets/lazy.js", b"other"),
    ("dist/assets/extra.js", b"unknown"), ("src/new.ts", b"new"), ("src/main.tsx", None),
    ("src/components/WorkbenchExtension.tsx", b"modified"), ("vite.config.ts", b"other"),
    ("package-lock.json", b"other"), ("index.html", b"changed"),
])
def test_missing_or_stale_build_never_launches_or_installs(checkout, monkeypatch, name, change):
    path = checkout / "frontend" / name
    if change is None:
        path.unlink()
    else:
        stamp = path.stat().st_mtime_ns if path.exists() else 1
        path.write_bytes(change)
        os.utime(path, ns=(stamp, stamp))
    monkeypatch.setattr(http, "run_server", lambda **kw: pytest.fail("unexpected server"))
    monkeypatch.setattr(start.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected install or UI"))
    with pytest.raises(start.LaunchError, match="npm run build") as error:
        start.main(["--bootstrap"])
    assert "LIGHT_INSTALL" in str(error.value) and "--streamlit" not in str(error.value)
    assert not (checkout / "data").exists()


def test_linked_lazy_chunk_is_rejected_even_with_identical_bytes(checkout):
    path = checkout / "frontend/dist/assets/lazy.js"
    (checkout / "outside").hardlink_to(path)
    with pytest.raises(start.LaunchError):
        start.load_build(checkout)


@pytest.mark.parametrize("body", [None, "broken=[", '[paths]\nhistory_db="data/market.db"',
                                  '[paths]\nforbidden_legacy_paths=["data"]'])
def test_bad_config_blocks_launch_and_check(checkout, monkeypatch, body):
    config = checkout / "explicit.toml"
    monkeypatch.setenv("ASHARE_CONFIG_PATH", str(config))
    if body is not None:
        config.write_text(body)
    monkeypatch.setattr(start.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected launch"))
    monkeypatch.setattr(http, "run_server", lambda **kw: pytest.fail("unexpected server"))
    for args in ([], ["--bootstrap"], ["--check"]):
        with pytest.raises(start.LaunchError):
            start.main(args)
    assert not (checkout / "data").exists()


def test_explicit_config_and_data_override_are_preserved(checkout, monkeypatch):
    config = checkout / "selected.toml"
    config.write_text('[paths]\nhistory_db="archive/h.duckdb"')
    monkeypatch.setenv("ASHARE_CONFIG_PATH", str(config))
    monkeypatch.setenv("ASHARE_DATA_DIR", str(checkout / "custom"))
    seen = {}
    monkeypatch.setattr(http, "run_server", lambda **kw: seen.update(kw))
    assert start.main(["--check", "--bootstrap"]) == 0 and not seen
    assert start.main([]) == 0 and seen["open_browser"]
    assert seen["db_path"] == checkout / "custom/market.db"
    assert seen["history_db_path"] == checkout / "archive/h.duckdb"
    assert seen["checked_config"].config_file == config
    assert seen["checked_assets"]["assets/lazy.js"] == b"chunk"
    assert not (checkout / "data").exists()


@pytest.mark.parametrize("flag", ["--streamlit", "--other"])
def test_unknown_flags_never_bootstrap_or_start(checkout, monkeypatch, flag):
    monkeypatch.setattr(start.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected install"))
    monkeypatch.setattr(http, "run_server", lambda **kw: pytest.fail("unexpected server"))
    with pytest.raises(SystemExit) as error:
        start.main([flag, "--bootstrap"])
    assert error.value.code == 2 and not (checkout / ".venv").exists()


def test_install_failure_does_not_open_ui_or_repair_existing_environment(checkout, monkeypatch):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if "pip" in cmd:
            raise start.subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(start.subprocess, "run", run)
    with pytest.raises(start.subprocess.CalledProcessError):
        start.main(["--bootstrap"])
    assert len(calls) == 2 and "venv" in calls[0] and "pip" in calls[1]
    (checkout / ".venv").mkdir()
    with pytest.raises(start.LaunchError):
        start.main(["--bootstrap"])
    assert len(calls) == 2


def test_default_pins_validated_assets_and_never_serves_extra_files(checkout, monkeypatch):
    import webbrowser
    cfg = start.source_config(checkout)
    monkeypatch.setattr(http, "load_local_config", lambda: cfg)
    monkeypatch.setattr("src.experience_workspace.load_local_config", lambda: cfg)
    opened = []
    monkeypatch.setattr(webbrowser, "open", opened.append)
    original = http.run_server
    port = []

    def check(server):
        addr = server.server_address
        port.append(addr[1])
        assert addr[0] == "127.0.0.1" and opened == [f"http://127.0.0.1:{addr[1]}/"]
        dist = checkout / "frontend/dist"
        (dist / "index.html").unlink()
        (dist / "assets/lazy.js").write_bytes(b"replacement")
        (dist / "assets/unlisted.js").write_bytes(b"unlisted")

        def get(path, status=200):
            with closing(HTTPConnection(*addr, timeout=5)) as conn:
                conn.request("GET", path)
                server.handle_request()
                response = conn.getresponse()
                assert response.status == status
                return response.read()

        for path in ("/", "/index.html", "/experience/"):
            assert get(path).startswith(b"<script")
        assert get("/assets/lazy.js") == b"chunk"
        get("/assets/unlisted.js", 404)
        assert get("/?classic=1").decode() == http.HTML
        assert json.loads(get("/healthz"))["ok"]

    monkeypatch.setattr(http.LoopbackHTTPServer, "serve_forever", check)
    monkeypatch.setattr(http, "run_server", lambda **kw: original(port=0, **kw))
    assert start.main([]) == 0 and len(port) == 1
    assert not (checkout / "data").exists()


def test_switch_between_handler_and_workspace_creation_never_binds(checkout, monkeypatch):
    from dataclasses import replace
    (checkout / "config.local.toml").write_text("[paths]\n")
    cfg = start.source_config(checkout)
    changed = replace(cfg, forbidden_legacy_paths=(str(cfg.data_dir),))
    monkeypatch.setattr(http, "load_local_config", lambda: cfg)
    monkeypatch.setattr("src.experience_workspace.load_local_config", lambda: changed)
    monkeypatch.setattr(http, "LoopbackHTTPServer", lambda *_: pytest.fail("unexpected listener"))
    with pytest.raises(start.LaunchError, match="配置"):
        start.main([])
    assert not cfg.data_dir.exists()


def test_database_aliases_never_launch_or_install(checkout, monkeypatch):
    data = checkout / "data"
    data.mkdir()
    first = data / "market.db"
    first.write_bytes(b"do not touch")
    (data / "history.duckdb").hardlink_to(first)
    monkeypatch.setattr(start.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected install"))
    monkeypatch.setattr(http, "run_server", lambda **kw: pytest.fail("unexpected server"))
    for args in ([], ["--check"], ["--bootstrap"]):
        with pytest.raises(start.LaunchError):
            start.main(args)
    assert first.read_bytes() == b"do not touch"


@pytest.mark.parametrize("options,expected", [([], 18765), (["--port", "0"], 0), (["--port", "18766"], 18766)])
def test_light_and_development_ports(checkout, monkeypatch, options, expected):
    monkeypatch.chdir(checkout)
    monkeypatch.setattr(light_launcher.sys, "argv", ["light", "--runtime", *options])
    monkeypatch.setattr(light_launcher, "check_bundle", lambda root: None)
    ports = []
    monkeypatch.setattr(light_launcher, "runtime", lambda args, cfg: ports.append(args.port))
    monkeypatch.setattr(http, "run_server", lambda host, port, *_: ports.append(port))
    assert light_launcher.main() == http.main(options) == 0
    assert ports == [expected, expected]
    if not options:
        vite = (http.FRONTEND_DIST.parent / "vite.config.ts").read_text(encoding="utf-8")
        assert f'target: "http://127.0.0.1:{expected}"' in vite


def test_running_service_owns_port_until_close(checkout, monkeypatch):
    from http.server import ThreadingHTTPServer

    cfg = start.source_config(checkout)
    monkeypatch.setattr(http, "load_local_config", lambda: cfg)
    monkeypatch.setattr("src.experience_workspace.load_local_config", lambda: cfg)
    addresses = []

    def try_duplicate(server):
        addresses.append(server.server_address)
        with pytest.raises(OSError):
            with ThreadingHTTPServer(server.server_address, server.RequestHandlerClass):
                pytest.fail("second listener on an active dashboard port")

    monkeypatch.setattr(ThreadingHTTPServer, "serve_forever", try_duplicate)
    paths = dict(db_path=checkout / "empty.db", history_db_path=checkout / "empty.duckdb")
    http.run_server(port=0, **paths)
    http.run_server(port=addresses[0][1], **paths)
    assert len(addresses) == 2 and addresses[0] == addresses[1]


def test_drift_or_occupied_port_never_opens_a_browser(checkout, monkeypatch):
    import webbrowser
    from dataclasses import replace
    cfg = start.source_config(checkout)
    monkeypatch.setattr(webbrowser, "open", lambda *_: pytest.fail("unexpected browser"))
    monkeypatch.setattr("src.experience_workspace.load_local_config", lambda: cfg)
    monkeypatch.setattr(http, "load_local_config", lambda: replace(cfg, log_dir=checkout / "moved"))
    attempts = []

    def occupied(*args):
        attempts.append(args[0])
        raise OSError

    monkeypatch.setattr(http, "LoopbackHTTPServer", occupied)
    with pytest.raises(start.LaunchError, match="配置"):
        start.main([])
    assert not attempts
    monkeypatch.setattr(http, "load_local_config", lambda: cfg)
    with pytest.raises(start.LaunchError, match="18765"):
        start.main([])
    assert attempts == [("127.0.0.1", 18765)]
    assert not (checkout / "data").exists()
