"""Bounded, one-use pytest evidence for this local controller. Never cache review decisions."""
from __future__ import annotations

from importlib import metadata
import os
import re
import sys

from scripts import agent_coordination as desk


CACHE = "harness-test-cache.json"
POLICY = 1
_SANDBOX_RUN = re.compile(r"#!sandbox\.\{[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\}(?=[\\/]|$)", re.I)


def child_environment():
    env = os.environ.copy()
    for key in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "CODEX_THREAD_ID", "RELAY_AGENT_SESSION",
                "PYTEST_CURRENT_TEST", "CODEX_TOOL_CALL_ID"):
        env.pop(key, None)
    env["COLUMNS"] = "100"
    return env


def environment():
    """Never persist configuration, environment values or package paths in a receipt."""
    try:
        cfg = desk.write_config()
        config = desk.digest(cfg.config_file.read_bytes()) if cfg.config_loaded else None
        packages = sorted((d.name, d.version, str(d.locate_file(""))) for d in metadata.distributions())
        # Different tool calls get new ephemeral roots. Keep the real paths for subprocesses.
        env = child_environment()
        for key in ("TEMP", "TMP", "TMPDIR", "LOCALAPPDATA"):
            if key in env:
                env[key] = _SANDBOX_RUN.sub("#!sandbox.{temporary}", env[key])
        return desk.digest(desk.encode(dict(policy=POLICY, python=sys.executable, runtime=sys.version,
                                            platform=sys.platform, paths=sys.path, packages=packages,
                                            environment=env, config=config)))
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def state_key(manifest, public, environment_key):
    """Only carry already signed-off dirty files into an identical opening on the same HEAD."""
    if not environment_key:
        return None
    return desk.digest(desk.encode(dict(head=desk.git("rev-parse", "HEAD"), files=manifest["files"],
                                        index=manifest["index"], public=public, environment=environment_key)))


def approved_opening(manifest, public, previous):
    if previous.get("status") != "verified" or manifest["index"]:
        return None
    try:
        row, journal = desk.request_view(previous["requestId"])
        if row["receipt"]["status"] != "done":
            return None
        event = next(e for e in reversed(journal["events"]) if e["status"] == "verify")
        stamp = event["validation"]
        env = environment()
        if (env and stamp["runId"] == previous["runId"] and stamp["candidate"] == previous["candidate"]
                and stamp.get("verifiedState") == state_key(manifest, public, env)):
            return env
    except (OSError, ValueError, TypeError, KeyError, StopIteration, desk.Denied):
        pass
    return None


def log_digest(path, tests, passed):
    raw = path.read_bytes()
    # A green summary alone does not prove that every selected module was collected.
    executed = re.findall(rb"^(tests/test_[a-zA-Z0-9_]+\.py)::.*? PASSED\s+\[", raw, re.M)
    if len(executed) != passed or {name.decode("ascii") for name in executed} != set(tests):
        return None
    return desk.digest(raw)


def _proof(receipt, plan, env):
    if not env or plan["suite"] != "targeted":
        return None
    run = receipt["runId"]
    digest = log_digest(desk.file(f"preview-{run}/pytest.log"), plan["tests"], receipt["passed"])
    if digest:
        return desk.digest(desk.encode(dict(receipt=desk.digest(desk.encode(receipt)), plan=plan,
                                            environment=env, log=digest)))
    return None


def clear():
    desk.check_location(desk.file(CACHE), desk.write_config())
    desk.save(CACHE, desk.encode(dict(proof=None)))


def remember(receipt, plan, env):
    try:
        proof = _proof(receipt, plan, env)
    except (OSError, ValueError):
        return
    if proof:
        desk.save(CACHE, desk.encode(dict(proof=proof)))


def consume(receipt, plan, env):
    """Under the controller lock, invalidate before trying the formal run, even on a miss."""
    try:
        raw = desk.file(CACHE).read_bytes()
    except OSError:
        raw = b""
    clear()
    if receipt and raw:
        try:
            proof = _proof(receipt, plan, env)
            if proof and raw == desk.encode(dict(proof=proof)):
                return receipt["runId"]
        except (OSError, ValueError):
            pass
    return None
