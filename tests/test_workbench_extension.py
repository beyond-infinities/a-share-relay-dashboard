"""A separate launcher may bind its own assets and service to one server."""
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from threading import Thread

from scripts.experience_frontend import WORKSPACE, make_handler
from src.experience_workspace import Workspace


class Example(Workspace):
    def __init__(self, *args):
        super().__init__(*args)
        self.reads.add("demo-view")
        self.posts.add("example")
        self.writes.add("example")

    def request(self, action, args):
        if action == "example":
            return {"kind": "example"}
        return super().request(action, args)


@contextmanager
def serve(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        client = HTTPConnection(*server.server_address, timeout=5)
        try:
            yield client, f"http://127.0.0.1:{server.server_port}"
        finally:
            client.close()
            server.shutdown()
            thread.join()


def test_handlers_cannot_activate_or_share_extensions(tmp_path):
    root = tmp_path / "assets"
    root.mkdir()
    (root / "index.html").write_text("demo", encoding="utf-8")
    paths = (tmp_path / "market.db", tmp_path / "history.duckdb")
    custom = make_handler(*paths, workspace_type=Example, asset_root=root)
    standard = make_handler(*paths)
    assert "demo-view" not in standard.workspace.reads
    assert not ({"example"} & (Workspace.posts | Workspace.writes))
    with serve(custom) as (client, origin), serve(standard) as (other, other_origin):
        for conn, host, enabled in [(other, other_origin, False), (client, origin, True)]:
            conn.request("GET", "/?extension=example")
            assert (conn.getresponse().read() == b"demo") is enabled
            conn.request("GET", "/healthz")
            assert (b"workspace/example" in conn.getresponse().read()) is enabled
            headers = {"Origin": host, "X-Relay-Workspace": "1", "Content-Type": "application/json"}
            conn.request("POST", WORKSPACE + "example", "{}", headers)
            response = conn.getresponse()
            assert response.status == (200 if enabled else 404)
            response.read()
        headers["Origin"] = other_origin
        client.request("POST", WORKSPACE + "example", "{}", headers)
        assert client.getresponse().status == 403
    assert not any(path.exists() for path in paths)


def test_default_frontend_slot_is_inert():
    from pathlib import Path
    ui = Path(__file__).resolve().parents[1] / "frontend/src/components"
    assert "<WorkbenchExtension/>" in (ui / "StrategyPage.tsx").read_text(encoding="utf-8")
    slot = (ui / "WorkbenchExtension.tsx").read_text(encoding="utf-8")
    assert "return null" in slot and "import " not in slot and "fetch(" not in slot
