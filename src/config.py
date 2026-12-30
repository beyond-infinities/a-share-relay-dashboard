"""Optional machine-local configuration loader (`config.local.toml`).

Keeps local directory paths, network proxy defaults, Git helpers, and private
webhook URLs outside version control while allowing zero-config startup when
`config.local.toml` is absent.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Any

try:
    import tomllib  # Python 3.11+ standard library
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    try:
        import tomli as tomllib  # type: ignore[no-redef]
    except ModuleNotFoundError:
        tomllib = None  # type: ignore[assignment]

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_HTTP_PORT = 18765
DEFAULT_CONFIG_FILENAME = "config.local.toml"
DEFAULT_CONFIG_PATH = REPO_ROOT / DEFAULT_CONFIG_FILENAME


@dataclass(frozen=True)
class LocalConfig:
    """Resolved local environment configuration with safe repository defaults."""

    repo_root: Path
    venv_python: str
    data_dir: Path
    market_db_path: Path
    history_db_path: Path
    log_dir: Path
    forbidden_legacy_paths: tuple[str, ...]
    bypass_proxy: bool
    git_push_proxy: str
    git_safe_directory: str
    git_remote_name: str
    git_default_branch: str
    webhook_url: str
    config_file: Path | None = None
    config_loaded: bool = False


def _resolve_path(raw: str | None, base_dir: Path, default_path: Path) -> Path:
    if not raw or not str(raw).strip():
        return default_path
    p = Path(str(raw).strip()).expanduser()
    if p.is_absolute():
        return p
    return base_dir / p


def _parse_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    return default


def _read_toml_file(path: Path) -> tuple[dict[str, Any], bool]:
    if tomllib is None or not path.is_file():
        return {}, False
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
        data = tomllib.loads(raw_text)
        if isinstance(data, dict):
            return data, True
        return {}, False
    except Exception:
        return {}, False


def load_local_config(
    config_path: Path | str | None = None,
    *,
    base_dir: Path | None = None,
) -> LocalConfig:
    """Load `config.local.toml` if present and merge with safe defaults."""
    root = Path(base_dir).resolve() if base_dir is not None else REPO_ROOT

    if config_path is not None:
        cfg_file = Path(config_path)
    else:
        env_cfg = os.environ.get("ASHARE_CONFIG_PATH", "").strip()
        cfg_file = Path(env_cfg).expanduser() if env_cfg else (root / DEFAULT_CONFIG_FILENAME)

    raw, loaded = _read_toml_file(cfg_file)
    paths_sec = raw.get("paths") if isinstance(raw.get("paths"), dict) else {}
    net_sec = raw.get("network") if isinstance(raw.get("network"), dict) else {}
    git_sec = raw.get("git") if isinstance(raw.get("git"), dict) else {}
    notify_sec = raw.get("notifications") if isinstance(raw.get("notifications"), dict) else {}

    resolved_repo_root = _resolve_path(paths_sec.get("repo_root"), root, root)
    venv_python = str(paths_sec.get("venv_python") or ".venv/Scripts/python.exe").strip()

    env_data_dir = os.environ.get("ASHARE_DATA_DIR", "").strip()
    raw_data_dir = env_data_dir or paths_sec.get("data_dir")
    data_dir = _resolve_path(raw_data_dir, root, root / "data")

    market_db_path = _resolve_path(paths_sec.get("market_db"), root, data_dir / "market.db")
    history_db_path = _resolve_path(paths_sec.get("history_db"), root, data_dir / "history.duckdb")
    log_dir = _resolve_path(paths_sec.get("log_dir"), root, data_dir / "logs")

    raw_forbidden = paths_sec.get("forbidden_legacy_paths")
    if isinstance(raw_forbidden, list):
        forbidden = tuple(str(item).strip() for item in raw_forbidden if str(item).strip())
    else:
        forbidden = ()

    bypass_proxy = _parse_bool(net_sec.get("bypass_proxy"), default=True)
    git_push_proxy = str(net_sec.get("git_push_proxy") or "").strip()

    git_safe_directory = str(git_sec.get("safe_directory") or "").strip()
    git_remote_name = str(git_sec.get("remote_name") or "origin").strip() or "origin"
    git_default_branch = str(git_sec.get("default_branch") or "main").strip() or "main"

    webhook_url = str(notify_sec.get("webhook_url") or "").strip()

    return LocalConfig(
        repo_root=resolved_repo_root,
        venv_python=venv_python,
        data_dir=data_dir,
        market_db_path=market_db_path,
        history_db_path=history_db_path,
        log_dir=log_dir,
        forbidden_legacy_paths=forbidden,
        bypass_proxy=bypass_proxy,
        git_push_proxy=git_push_proxy,
        git_safe_directory=git_safe_directory,
        git_remote_name=git_remote_name,
        git_default_branch=git_default_branch,
        webhook_url=webhook_url,
        config_file=cfg_file.resolve() if loaded else None,
        config_loaded=loaded,
    )


def format_config_summary(cfg: LocalConfig | None = None) -> str:
    """Return a human/agent-readable diagnostic summary with sensitive URLs masked."""
    c = cfg or load_local_config()
    webhook_state = "<configured (masked)>" if c.webhook_url else "<not set>"
    push_proxy_state = "<configured>" if c.git_push_proxy else "<not set>"
    lines = [
        f"config_loaded: {c.config_loaded}",
        f"config_file: {c.config_file if c.config_file else '<default relative mode>'}",
        f"repo_root: {c.repo_root}",
        f"venv_python: {c.venv_python}",
        f"data_dir: {c.data_dir}",
        f"market_db_path: {c.market_db_path} (exists={c.market_db_path.exists()})",
        f"history_db_path: {c.history_db_path} (exists={c.history_db_path.exists()})",
        f"log_dir: {c.log_dir}",
        f"forbidden_legacy_paths: {list(c.forbidden_legacy_paths)}",
        f"bypass_proxy: {c.bypass_proxy}",
        f"git_push_proxy: {push_proxy_state}",
        f"git_safe_directory: {c.git_safe_directory or '<not set>'}",
        f"git_target: {c.git_remote_name}/{c.git_default_branch}",
        f"webhook_url: {webhook_state}",
    ]
    return "\n".join(lines)


def get_default_market_db_path() -> Path:
    """Return configured SQLite `market.db` path (defaults to `<repo>/data/market.db`)."""
    return load_local_config().market_db_path


def get_default_history_db_path() -> Path:
    """Return configured DuckDB `history.duckdb` path (defaults to `<repo>/data/history.duckdb`)."""
    return load_local_config().history_db_path


def get_default_log_dir() -> Path:
    """Return configured structured job-log directory (defaults to `<data_dir>/logs`)."""
    return load_local_config().log_dir


def get_default_bypass_proxy() -> bool:
    """Return default sidebar setting for bypassing local system HTTP proxies."""
    return load_local_config().bypass_proxy


def get_default_webhook_url() -> str:
    """Return optional default Webhook URL for EOD strategy notifications."""
    return load_local_config().webhook_url


def main() -> None:
    """CLI diagnostics entry point: `python -m src.config`."""
    print(format_config_summary())


if __name__ == "__main__":
    main()
