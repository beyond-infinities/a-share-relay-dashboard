"""Source checkout entry point. A missing or stale build never selects another UI."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from scripts.light_launcher import LaunchError, local, reject_link, validate_config
from src.config import DEFAULT_CONFIG_FILENAME, DEFAULT_HTTP_PORT, load_local_config

INPUTS = ("index.html", "package.json", "package-lock.json", "vite.config.ts",
          "tsconfig.json", "tsconfig.app.json", "tsconfig.node.json")
REBUILD = """新版前端缺失、过期或不完整。请在源码根目录执行
  npm ci --prefix frontend
  npm run build --prefix frontend
完成后再次运行 run.bat。也可用独立轻量包，见 docs/LIGHT_INSTALL.md。"""


def digest(files: dict[str, bytes]) -> str:
    """Match the ordered, raw-byte digest in frontend/vite.config.ts."""
    total = hashlib.sha256()
    for name, data in sorted(files.items()):
        total.update(f"{name}\0{hashlib.sha256(data).hexdigest()}\n".encode("ascii"))
    return total.hexdigest()


def _source(frontend: Path) -> str:
    files = {name: local(frontend, name).read_bytes() for name in INPUTS}

    def walk(folder):
        for path in folder.iterdir():
            reject_link(path.lstat())
            if path.is_dir():
                walk(path)
            elif path.suffix in {".tsx", ".ts", ".css"}:
                files[path.relative_to(frontend).as_posix()] = path.read_bytes()
            else:
                raise ValueError

    walk(local(frontend, "src"))
    return digest(files)


def load_build(root: Path) -> dict[str, bytes]:
    """Pin checked bytes. Never serve a later build, a source map or an extra file."""
    try:
        frontend = local(root, "frontend")
        dist = local(frontend, "dist")
        receipt = json.loads(local(dist, "relay-build.json").read_bytes())
        assets = {"index.html": local(dist, "index.html").read_bytes()}
        for path in local(dist, "assets").iterdir():
            if re.fullmatch(r"[A-Za-z0-9_.-]+\.(js|css)", path.name):
                name = "assets/" + path.name
                assets[name] = local(dist, name).read_bytes()
        if receipt != {"version": 1, "source": _source(frontend), "assets": digest(assets)}:
            raise ValueError
        html = assets["index.html"].decode("utf-8")
        refs = re.findall(r'(?:src|href)="/(assets/[^"]+)"', html)
        if not any(p.endswith(".js") for p in refs) or not all(assets.get(p) for p in refs):
            raise ValueError
        return assets
    except (LaunchError, OSError, ValueError, RecursionError) as exc:
        raise LaunchError(REBUILD) from exc


def source_config(root: Path):
    selected = os.environ.get("ASHARE_CONFIG_PATH", "").strip()
    cfg = load_local_config(base_dir=root)
    if not cfg.config_loaded and (selected or os.path.lexists(root / DEFAULT_CONFIG_FILENAME)):
        raise LaunchError("无法读取指定配置。请检查配置路径和 TOML 内容，不会改用默认数据目录。")
    validate_config(cfg)
    return cfg


def bootstrap(root: Path) -> int:
    """Install only on first use, never repair or replace an existing environment."""
    env = root / ".venv"
    if os.path.lexists(env):
        raise LaunchError("已有 .venv 但解释器不可用。请核对环境，原文件已保留。")
    print("首次运行，创建 .venv 并安装 Python 依赖。", flush=True)
    subprocess.run([sys.executable, "-I", "-m", "venv", str(env)], check=True, cwd=root)
    python = env / "Scripts" / "python.exe"
    subprocess.run([str(python), "-I", "-m", "pip", "install", "-r", "requirements.txt"], check=True, cwd=root)
    cmd = [str(python), "-I", "-B", "-X", "utf8", "scripts/source_launcher.py"]
    return subprocess.run(cmd, cwd=root).returncode


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--check", action="store_true", help="check build and paths only")
    parser.add_argument("--bootstrap", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if sys.version_info < (3, 10):
        raise LaunchError("请安装 Python 3.10 或更高版本。")
    cfg = source_config(ROOT)
    assets = load_build(ROOT)
    if args.check:
        print("源码与前端构建匹配，配置检查通过。未启动服务。")
        return 0
    if args.bootstrap:
        validate_config(cfg, ROOT / ".venv")
        return bootstrap(ROOT)

    from scripts.experience_frontend import run_server

    try:
        run_server(db_path=cfg.market_db_path, history_db_path=cfg.history_db_path,
                   open_browser=True, checked_assets=assets, checked_config=cfg)
    except ValueError as exc:
        raise LaunchError("启动时配置发生变化或数据路径不匹配，请核对后重试。") from exc
    except OSError as exc:
        raise LaunchError(f"新版启动失败，请核对 {DEFAULT_HTTP_PORT} 端口是否已占用及目录权限。") from exc
    return 0


def cli():
    try:
        return main()
    except KeyboardInterrupt:
        return 130
    except LaunchError as exc:
        print(exc, file=sys.stderr)
    except (ImportError, subprocess.CalledProcessError):
        print(r"请核对 Python 环境和网络，再用 .venv\Scripts\python.exe -m pip install -r requirements.txt 安装依赖。",
              file=sys.stderr)
    except (OSError, RuntimeError, ValueError, TypeError):
        print("启动失败，请核对配置、目录权限和 Python 环境。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(cli())
