"""Synthetic reading notes only. Never point an isolated server at a real journal."""
from contextlib import closing
from dataclasses import replace
import hashlib
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import PureWindowsPath
import stat
from threading import Thread
from types import SimpleNamespace

import pytest

from scripts import experience_frontend as server
from src import experience_handbook as book
from src.config import load_local_config
from src.experience_workspace import Workspace, WorkspaceError


MANUAL = "**P88　测试句** 已确认\n\nPRIVATE-MANUAL"
NOTE = '<a id="example"></a>\n### 研究\nPRIVATE-NOTE'


def row(source="P88", **overrides):
    rule = source == "P88"
    return dict(id="P88" if rule else "R01", source=source, title="合成条目", scope="假设场景",
                reason="说明", example="合成例证", limit="", category="交易纪律" if rule else "研究与假设",
                adoption="已确认" if rule else "未采纳", evidence="待验证", revision="2024-02-29",
                digest=hashlib.sha256((MANUAL if rule else NOTE).encode()).hexdigest()) | overrides


def seed(root, rows):
    (root / "TRADING_PRINCIPLES.local.md").write_text(MANUAL + "\n## 另一段\n正文", encoding="utf-8")
    text = f"PRIVATE-PREAMBLE\n{book.INDEX}\n{json.dumps(rows)}\n~~~\n{NOTE}\n## 其他资料\nPRIVATE-END"
    (root / "DISCUSSIONS.local.md").write_text(text, encoding="utf-8")


@pytest.fixture()
def cfg(tmp_path):
    return replace(load_local_config(), repo_root=tmp_path, data_dir=tmp_path,
                   market_db_path=tmp_path / "market.db", history_db_path=tmp_path / "history.duckdb",
                   log_dir=tmp_path / "logs")


def test_only_index_fields_survive_and_sources_are_independent(tmp_path):
    seed(tmp_path, [row(limit="   "), row("example")])
    packet = book.read_handbook(tmp_path)
    first, second = packet["entries"]
    assert packet["categories"] == list(book.CATEGORIES) and not packet["pending"]
    assert first["adoption"] == "已确认" and first["evidence"] == "待验证"
    assert second["adoption"] == "未采纳" and second["source"] == "讨论档 · #example"
    assert "PRIVATE" not in str(packet) and "digest" not in first and first["limit"] == ""
    for content in (MANUAL + "变更", MANUAL + "\n" + MANUAL, "", "x" * (book.MAX_BYTES + 1)):
        (tmp_path / "TRADING_PRINCIPLES.local.md").write_text(content, encoding="utf-8")
        assert book.read_handbook(tmp_path) == dict(packet, entries=[second], pending=["P88"])


@pytest.mark.parametrize("rows", [
    [row(), row()], [row("example", adoption="已确认")], [row(revision="2024-02-31")],
    [row(extra="PRIVATE")], [row(category="未知")], [row(reason="a" * 501)],
])
def test_invalid_index_never_falls_back_to_personal_text(tmp_path, rows):
    seed(tmp_path, rows)
    packet = book.read_handbook(tmp_path)
    assert packet["status"] == "invalid" and not packet["entries"] and "PRIVATE" not in str(packet)


def test_missing_corrupt_and_unsafe_sources(tmp_path, monkeypatch):
    assert book.read_handbook(tmp_path)["status"] == "missing"
    seed(tmp_path, [row()])
    path = tmp_path / "DISCUSSIONS.local.md"
    # Some Windows sandboxes deny creating links even inside the test directory.
    linked = SimpleNamespace(st_mode=path.stat().st_mode, st_nlink=2)
    original = type(path).lstat
    with monkeypatch.context() as sandbox:
        sandbox.setattr(type(path), "lstat", lambda p: linked if p == path else original(p))
        assert book.read_handbook(tmp_path)["status"] == "missing"
    with monkeypatch.context() as sandbox:
        redirected = SimpleNamespace(st_mode=tmp_path.stat().st_mode,
                                     st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
        sandbox.setattr(type(path), "lstat", lambda p: redirected if p == tmp_path else original(p))
        sandbox.setattr(book, "_read", lambda p: pytest.fail("unexpected read"))
        assert book.read_handbook(tmp_path)["status"] == "missing"
        assert book.read_handbook(PureWindowsPath("//example/share"))["status"] == "missing"
    path.write_bytes(b"\xff")
    assert book.read_handbook(tmp_path)["status"] == "missing"


def test_handbook_unpaired(cfg):
    seed(cfg.repo_root, [row()])
    other = Workspace(cfg.market_db_path, cfg.repo_root / "other", cfg)
    with pytest.raises(WorkspaceError) as error:
        other.request("handbook", {})
    assert error.value.status == 403


def test_handbook_http_is_private_readonly_without_databases(cfg, monkeypatch, capsys):
    monkeypatch.setattr(server, "load_local_config", lambda: cfg)
    seed(cfg.repo_root, [row(title="DISPLAY-ONLY")])
    before = {p: p.read_bytes() for p in cfg.repo_root.iterdir()}
    handler = server.make_handler(cfg.market_db_path, cfg.history_db_path)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as http:
        thread = Thread(target=http.serve_forever, daemon=True)
        thread.start()

        def get(path=server.WORKSPACE + "handbook", method="GET", **headers):
            with closing(HTTPConnection(*http.server_address, timeout=5)) as conn:
                conn.request(method, path, headers={"X-Relay-Workspace": "1"} | headers)
                response = conn.getresponse()
                body = response.read().decode()
                assert "PRIVATE" not in body and "digest" not in body
                assert response.getheader("Cache-Control") == "no-store"
                return response.status, "DISPLAY-ONLY" in body

        try:
            assert get() == (200, True)
            for headers in ({"Host": "other.invalid"}, {"Origin": "null"}, {"X-Relay-Workspace": "0"},
                            {"Sec-Fetch-Site": "cross-site"}):
                assert get(**headers) == (403, False)
            assert get(server.WORKSPACE + "handbook?path=elsewhere") == (400, False)
            assert get(method="POST") == (404, False)
            assert get("/healthz") == (200, False)
        finally:
            http.shutdown()
            thread.join()
    assert before == {p: p.read_bytes() for p in cfg.repo_root.iterdir()}
    captured = capsys.readouterr()
    assert all(word not in captured.out + captured.err for word in ("DISPLAY-ONLY", "PRIVATE"))
