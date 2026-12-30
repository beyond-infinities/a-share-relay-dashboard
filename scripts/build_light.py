"""Assemble a local Windows light ZIP from reviewed public sources and a clean Vite build."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile

from scripts import agent_coordination as desk
from scripts.light_launcher import INDEX, MANIFEST, REQUIREMENTS, check_bundle, local

FIXED = {
    "LICENSE", "docs/LIGHT_INSTALL.md", "scripts/start-light.bat", "scripts/experience_frontend.py",
    "scripts/light_launcher.py", REQUIREMENTS, "frontend/index.html", "frontend/package.json",
    "frontend/package-lock.json", "frontend/vite.config.ts", "frontend/tsconfig.json",
    "frontend/tsconfig.app.json", "frontend/tsconfig.node.json",
}
EXTENSION = "frontend/src/components/WorkbenchExtension.tsx"
EMPTY_EXTENSION = "a0ac02cfa07ab40b1ba58cb9da714614b0700f4715810baa57cb97170ab93a00"


def eligible(name):
    return (name in FIXED or bool(re.fullmatch(
        r"src/(?:(?:common|storage)/)?[A-Za-z0-9_]+\.py|"
        r"frontend/src/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+\.(?:tsx?|css)", name)))


def inputs(tracked, untracked, reviewed):
    pending = {p for p in untracked if eligible(p)}
    if pending != set(reviewed):
        raise ValueError("请逐项核对未跟踪的运行源码，并用 --include-reviewed 明确列出全部已复核的包内文件。")
    names = {p for p in tracked if eligible(p)} | pending
    if not FIXED.issubset(names) or EXTENSION not in names or "src/config.py" not in names:
        raise ValueError("缺少公版构建输入。")
    return sorted(names)


def public_sources(reviewed, cfg):
    tracked = desk.git("ls-files", "--cached", "-z").split("\0")
    others = desk.git("ls-files", "--others", "--exclude-standard", "-z").split("\0")
    sources = {}
    for name in inputs(tracked, others, reviewed):
        path = desk.local_path(name)
        desk.check_location(path, cfg)
        if path.resolve().is_relative_to(cfg.data_dir.resolve()):
            raise ValueError("构建输入与本地数据路径冲突。")
        sources[name] = path.read_bytes()
    if desk.digest(sources[EXTENSION].replace(b"\r\n", b"\n")) != EMPTY_EXTENSION:
        raise ValueError("公版扩展槽已变化，请先复核。")
    return sources


def compile_frontend(work, sources, offline):
    for name, body in sources.items():
        if name.startswith("frontend/"):
            target = work / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
    ui = work / "frontend"
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("VITE_", "NODE_", "NPM_"))}
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    node = shutil.which("node")
    if not npm or not node:
        raise ValueError("构建机需要 Node.js 和 npm。")

    def run(*cmd):
        subprocess.run(cmd, cwd=ui, env=env, check=True, timeout=360, stdin=subprocess.DEVNULL)

    run(npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund", *(["--offline"] if offline else []))
    run(node, "node_modules/typescript/bin/tsc", "-b")
    run(node, "--input-type=module", "-e",
        "import { build } from 'vite'; await build({build:{sourcemap:false},logLevel:'warn'})")
    dist = ui / "dist"
    files = {INDEX: local(dist, "index.html").read_bytes()}
    for path in (dist / "assets").iterdir():
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+\.(?:js|css)", path.name):
            raise ValueError("检测到意外资源类型。")
        content = local(dist, "assets/" + path.name).read_bytes()
        if b"sourceMappingURL=" in content or str(work).encode() in content:
            raise ValueError("构建产物含源码映射或本机路径。")
        files["frontend/dist/assets/" + path.name] = content

    # Keep third-party notices with the JS that is distributed, never node_modules itself.
    packages = json.loads(sources["frontend/package-lock.json"])["packages"]
    for folder, info in packages.items():
        if not folder or info.get("dev"):
            continue
        package = local(ui, folder)
        notices = [n for n in ("LICENSE", "LICENSE.txt", "NOTICE", "CopyrightNotice.txt")
                   if local(package, n).is_file()]
        if not any(n.startswith("LICENSE") for n in notices):
            raise ValueError("前端运行依赖缺少许可证。")
        for name in notices:
            files[f"licenses/{package.name}/{name}"] = (package / name).read_bytes()
    return files


def assemble(sources, generated):
    files = dict(sources)
    files["README.md"] = files.pop("docs/LIGHT_INSTALL.md")
    files["start-light.bat"] = files.pop("scripts/start-light.bat").replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    files.update(generated)
    manifest = {name: desk.digest(blob) for name, blob in files.items()
                if name.startswith(("src/", "scripts/", "frontend/dist/"))}
    files[MANIFEST] = json.dumps(manifest, sort_keys=True, indent=2).encode()
    return files


def build(reviewed, offline):
    cfg = desk.write_config()
    base = desk.local_path(".agent-local")
    desk.check_location(base, cfg)
    if base.resolve().is_relative_to(cfg.data_dir.resolve()):
        raise ValueError("构建输出与数据目录冲突。")
    base.mkdir(exist_ok=True)
    sources = public_sources(reviewed, cfg)
    with tempfile.TemporaryDirectory(dir=base) as temp:
        work = Path(temp)
        files = assemble(sources, compile_frontend(work, sources, offline))
        if sources != public_sources(reviewed, cfg):
            raise ValueError("构建期间源码变化，请重新核对。")
        archive = work / "relay-light.zip"
        with ZipFile(archive, "x", ZIP_DEFLATED) as z:
            for name, blob in sorted(files.items()):
                local(work / "check", name)
                z.writestr(name, blob)
        with ZipFile(archive) as z:
            z.extractall(work / "check")
        check_bundle(work / "check")
        target = Path(tempfile.mkdtemp(prefix="light-", dir=base)) / archive.name
        archive.rename(target)
        print(target.relative_to(desk.ROOT).as_posix())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--include-reviewed", nargs="+", default=[])
    parser.add_argument("--offline", action="store_true", help="require a populated npm cache")
    options = parser.parse_args()
    build(options.include_reviewed, options.offline)
