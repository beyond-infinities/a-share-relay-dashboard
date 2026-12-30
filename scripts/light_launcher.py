"""Light package bootstrap. Only the standard library is required before setup."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
REQUIREMENTS = "scripts/requirements-light.txt"
MANIFEST = "light-manifest.json"
INDEX = "frontend/dist/index.html"


class LaunchError(Exception):
    pass


def reject_link(info):
    if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or (not stat.S_ISDIR(info.st_mode) and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))):
        raise LaunchError("运行目录包含链接或异常文件，请使用独立目录。")


def local(root, name):
    """Never follow an archive entry or an environment junction out of the package."""
    path = root
    for part in name.split("/"):
        if part in ("", ".", "..") or not re.fullmatch(r"[A-Za-z0-9_.-]+", part):
            raise LaunchError("包内路径无效，请重新解压到新目录。")
        path = path / part
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        reject_link(info)
    return path


def check_install_targets(folder):
    # An interrupted venv may already contain files that venv and pip will overwrite.
    with os.scandir(folder) as entries:
        for entry in entries:
            # Windows DirEntry.stat() reports zero links even for ordinary files.
            info = os.stat(entry.path, follow_symlinks=False)
            reject_link(info)
            if stat.S_ISDIR(info.st_mode):
                check_install_targets(entry.path)


def check_bundle(root):
    try:
        files = json.loads(local(root, MANIFEST).read_bytes())
        required = {INDEX, REQUIREMENTS, "src/config.py", "scripts/experience_frontend.py", "scripts/light_launcher.py"}
        if not isinstance(files, dict) or not required.issubset(files):
            raise ValueError
        for name, expected in files.items():
            if not name.startswith(("src/", "scripts/", "frontend/dist/")):
                raise ValueError
            if hashlib.sha256(local(root, name).read_bytes()).hexdigest() != expected:
                raise ValueError
        index = (root / INDEX).read_text(encoding="utf-8")
        assets = re.findall(r'(?:src|href)="(/assets/[^"]+)"', index)
        if not any(p.endswith(".js") for p in assets) or not all("frontend/dist" + p in files for p in assets):
            raise ValueError
    except (OSError, ValueError, TypeError) as exc:
        raise LaunchError("轻量包不完整或版本混用。请将完整 ZIP 解压到新目录，保留原目录和数据。") from exc


@contextmanager
def install_lock(folder):
    # The OS releases this lock even if the installer is killed.
    import msvcrt

    with local(folder, "setup.lock").open("a+b") as stream:
        stream.seek(0)
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise LaunchError("已有轻量版正在安装或运行，请查看原窗口。") from exc
        yield


def prepare(root, env, *, repair=False):
    python = local(env, "Scripts/python.exe")
    ready = local(env, "ready.txt")
    previous = ready.read_text(encoding="ascii") if ready.is_file() else None
    if ((previous is None and any(p.name != "setup.lock" for p in env.iterdir()))
            or (previous and not re.fullmatch(r"[0-9a-f]{64}", previous))):
        raise LaunchError("专用环境路径已有其他文件，请将轻量包解压到新目录。")
    req = root / REQUIREMENTS
    stamp = hashlib.sha256(req.read_bytes() + sys.implementation.cache_tag.encode()).hexdigest()
    if not repair and python.is_file() and previous == stamp:
        return python, False
    check_install_targets(env)
    print("正在准备轻量版专用环境。首次安装需要联网，请勿关闭窗口。", flush=True)
    # An interrupted venv or pip run must never count as a completed installation.
    ready.write_text("")
    subprocess.run([sys.executable, "-I", "-B", "-m", "venv", str(env)], check=True)
    subprocess.run([str(python), "-I", "-B", "-m", "pip", "--isolated", "--require-virtualenv",
                    "--disable-pip-version-check", "--timeout", "90", "install", "-r", str(req)], check=True)
    subprocess.run([str(python), "-I", "-B", str(Path(__file__).resolve()), "--runtime", "--check"], check=True)
    ready.write_text(stamp)
    return python, True


def validate_config(cfg, env=None):
    if not cfg.config_loaded and os.path.lexists(ROOT / "config.local.toml"):
        raise LaunchError("指定的配置无法读取或解析，请先核对配置，未启动服务。")
    paths = (cfg.data_dir, cfg.market_db_path, cfg.history_db_path, cfg.log_dir)
    blocked = [(cfg.repo_root / item).resolve() for item in cfg.forbidden_legacy_paths]
    if cfg.market_db_path.resolve() == cfg.history_db_path.resolve() or any(
        p.resolve().is_relative_to(parent) for p in paths for parent in blocked
    ):
        raise LaunchError("数据路径冲突或指向禁写目录，请先核对本机配置。")
    # Different resolved names can still identify the same file on NTFS.
    try:
        if cfg.market_db_path.samefile(cfg.history_db_path):
            raise LaunchError("行情库与历史库指向同一文件。请检查本机配置和硬链接。")
    except FileNotFoundError:
        pass  # An empty checkout need not have either database.
    if env is not None and any(
        env.resolve().is_relative_to(path.resolve()) or path.resolve().is_relative_to(env.resolve())
        for path in (*paths, *blocked)
    ):
        raise LaunchError("安装位置与数据或禁写目录重叠，请先核对本机配置。")


def preflight(env):
    # This import must stay usable before pip or the package environment exists.
    from src.config import load_local_config, tomllib

    config = local(ROOT, "config.local.toml")
    if config.exists() and tomllib is None:
        raise LaunchError("当前解释器无法读取包根配置。请使用 Python 3.11+ 或已安装 tomli 的解释器。")
    cfg = load_local_config(base_dir=ROOT)
    validate_config(cfg, env)
    return cfg


def runtime(args, cfg):
    # Also the entry point for a separately supplied Python runtime with dependencies.
    import akshare, baostock, bs4, duckdb, numpy, openpyxl, pandas, requests, xlrd  # noqa: F401
    from scripts.experience_frontend import run_server

    if args.check:
        print("轻量包、Python 依赖和配置核对通过。未启动服务或同步。")
        return
    try:
        run_server(port=args.port, open_browser=not args.no_browser, checked_config=cfg)
    except ValueError as exc:
        raise LaunchError("启动时配置发生变化，请核对配置后重试。") from exc
    except OSError as exc:
        raise LaunchError(f"无法监听本机端口 {args.port}，请检查已有窗口或使用 --port 指定其他端口。") from exc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime", action="store_true", help="use an already provisioned interpreter")
    parser.add_argument("--check", action="store_true", help="prepare and check, without starting the server")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--repair", action="store_true", help="repeat installation in the managed environment")
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    if (args.port is not None and not 0 <= args.port <= 65535) or (args.runtime and args.repair):
        parser.error("invalid port or conflicting options")
    os.chdir(ROOT)
    if sys.version_info < (3, 10):
        raise LaunchError("需要 Python 3.10 或更新版本。")
    check_bundle(ROOT)
    if any(os.environ.get(key, "").strip() for key in ("ASHARE_CONFIG_PATH", "ASHARE_DATA_DIR")):
        raise LaunchError("检测到外部配置或数据目录变量。请用未设置这两个变量的终端启动，详见 README。")
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    env = None if args.runtime else local(ROOT, "venv/relay-light")
    cfg = preflight(env)
    if args.port is None:
        # Import package code only after verifying the bundle. Zero requests a free port.
        from src.config import DEFAULT_HTTP_PORT
        args.port = DEFAULT_HTTP_PORT
    if args.runtime:
        runtime(args, cfg)
        return 0
    env.mkdir(parents=True, exist_ok=True)
    with install_lock(env):
        python, checked = prepare(ROOT, env, repair=args.repair)
        if checked and args.check:
            return 0
        command = [str(python), "-I", "-B", str(Path(__file__).resolve()), "--runtime",
                   "--port", str(args.port)]
        if args.no_browser:
            command.append("--no-browser")
        if args.check:
            command.append("--check")
        return subprocess.run(command).returncode


def cli():
    try:
        return main()
    except KeyboardInterrupt:
        return 130
    except LaunchError as exc:
        print(exc, file=sys.stderr)
    except subprocess.CalledProcessError:
        print("环境未准备好。请检查网络和 Python 安装后重试，不要删除数据。", file=sys.stderr)
    except Exception:
        print("启动失败，请核对目录权限和依赖。可按说明使用 --repair 修复专用环境。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(cli())
