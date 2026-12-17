"""Optional D13 CLI experiment. No real daemon, account, project or thread."""

from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import threading
import uuid

from scripts.inbox_trial import NOTICE, classify
from scripts.inbox_events import NOTICE as EVENT_NOTICE


def exercise(executable, mode, message):
    # This optional diagnostic uses the locally installed CLI and websockets.
    # The ordinary offline test suite requires neither and never runs a CLI.
    from websockets.exceptions import ConnectionClosed
    from websockets.sync.server import serve

    target = str(uuid.uuid4())
    methods = []
    errors = []
    with tempfile.TemporaryDirectory(prefix="d13-") as base:
        root = Path(base)
        home, work = root / "cli", root / "work"
        home.mkdir()
        work.mkdir()
        env = {k: v for k, v in os.environ.items()
               if k.upper() in {"SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT"}}
        env.update(CODEX_HOME=str(home), HOME=str(home), USERPROFILE=str(home),
                   TMP=str(work), TEMP=str(work), TMPDIR=str(work), NO_PROXY="*", OTEL_SDK_DISABLED="true")

        def reply(method, params):
            if method == "initialize":
                return dict(userAgent="test", codexHome=str(home), platformFamily="windows", platformOs="windows")
            if params["threadId"] != target:
                raise ValueError("unexpected thread")
            methods.append(method)
            if method == "thread/queue/add":
                body, = params["input"]
                if body["type"] != "text" or body["text"] != message:
                    raise ValueError("unexpected input")
                if mode != "rejected":
                    return {"queuedSubmission": dict(id=str(uuid.uuid4()), input=[body],
                                                     clientUserMessageId=params["clientUserMessageId"])}
            elif method == "thread/read":
                return {"thread": dict(id=target, sessionId=target, projectId="test", cwd=str(work),
                                       cliVersion="test", createdAt=0, updatedAt=0, ephemeral=False,
                                       modelProvider="test", preview="", status={"type": mode}, turns=[], source="cli")}
            # Reject resume deliberately. Never implement a real turn.
            return None

        def handle(ws):
            import json
            try:
                for raw in ws:
                    rpc = json.loads(raw)
                    if "id" not in rpc:
                        continue
                    result = reply(rpc["method"], rpc.get("params") or {})
                    data = {"jsonrpc": "2.0", "id": rpc["id"]}
                    if result is None:
                        data["error"] = {"code": -32000, "message": "synthetic rejection"}
                    else:
                        data["result"] = result
                    ws.send(json.dumps(data))
            except ConnectionClosed:
                pass
            except Exception as exc:
                errors.append(type(exc).__name__)

        with serve(handle, "127.0.0.1", 0) as server:
            receiver = threading.Thread(target=server.serve_forever, daemon=True)
            receiver.start()
            try:
                address = "ws://127.0.0.1:" + str(server.socket.getsockname()[1])
                result = subprocess.run(
                    [executable, "queue", "--remote", address, "--thread", target, "--message", message, "--resume"],
                    env=env, cwd=work, capture_output=True, timeout=15,
                )
            finally:
                server.shutdown()
                receiver.join(timeout=3)

        outcome = classify(result, target)
        expected = ["thread/queue/add"]
        if mode != "rejected":
            expected.append("thread/read")
        if mode == "notLoaded":
            expected.append("thread/resume")
        print(mode, "exit", result.returncode, "outcome", outcome, "calls", methods)
        if (errors or methods != expected or (result.returncode == 0) != (mode != "rejected")
                or outcome != {"rejected": "failed", "idle": "queued", "notLoaded": "queued_resume_failed"}[mode]):
            raise RuntimeError("Unexpected response from the isolated CLI probe")


if __name__ == "__main__":
    cli = shutil.which("codex.exe" if os.name == "nt" else "codex")
    if not cli:
        raise SystemExit("Local Codex CLI not installed")
    for label, body in (("trial", NOTICE), ("event", EVENT_NOTICE)):
        print(label)
        for scenario in ("rejected", "idle", "notLoaded"):
            exercise(cli, scenario, body)
