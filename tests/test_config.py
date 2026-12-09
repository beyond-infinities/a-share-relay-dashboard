"""Unit tests for machine-local TOML configuration loading (`src/config.py`)."""

from pathlib import Path

from src.config import load_local_config


def test_load_local_config_defaults_when_missing(tmp_path, monkeypatch):
    monkeypatch.delenv("ASHARE_CONFIG_PATH", raising=False)
    monkeypatch.delenv("ASHARE_DATA_DIR", raising=False)

    cfg = load_local_config(base_dir=tmp_path)
    assert cfg.repo_root == tmp_path.resolve()
    assert cfg.data_dir == tmp_path.resolve() / "data"
    assert cfg.market_db_path == tmp_path.resolve() / "data" / "market.db"
    assert cfg.history_db_path == tmp_path.resolve() / "data" / "history.duckdb"
    assert cfg.bypass_proxy is True
    assert cfg.webhook_url == ""
    assert cfg.git_remote_name == "origin"
    assert cfg.git_default_branch == "main"


def test_load_local_config_custom_toml_values(tmp_path, monkeypatch):
    monkeypatch.delenv("ASHARE_CONFIG_PATH", raising=False)
    monkeypatch.delenv("ASHARE_DATA_DIR", raising=False)

    custom_data = tmp_path / "external_store"
    cfg_file = tmp_path / "config.local.toml"
    cfg_file.write_text(
        f"""
[paths]
data_dir = "{custom_data.as_posix()}"
market_db = "custom_sub/my_market.db"
forbidden_legacy_paths = ["old_dir_a", "old_dir_b"]

[network]
bypass_proxy = false
git_push_proxy = "http://127.0.0.1:7890"

[git]
safe_directory = "{tmp_path.as_posix()}"
remote_name = "upstream"
default_branch = "develop"

[notifications]
webhook_url = "https://open.feishu.cn/open-apis/bot/v2/hook/demo-token"
""".strip(),
        encoding="utf-8",
    )

    cfg = load_local_config(base_dir=tmp_path)
    assert cfg.data_dir == custom_data
    assert cfg.market_db_path == tmp_path.resolve() / "custom_sub" / "my_market.db"
    assert cfg.history_db_path == custom_data / "history.duckdb"
    assert cfg.forbidden_legacy_paths == ("old_dir_a", "old_dir_b")
    assert cfg.bypass_proxy is False
    assert cfg.git_push_proxy == "http://127.0.0.1:7890"
    assert cfg.git_safe_directory == tmp_path.as_posix()
    assert cfg.git_remote_name == "upstream"
    assert cfg.git_default_branch == "develop"
    assert cfg.webhook_url == "https://open.feishu.cn/open-apis/bot/v2/hook/demo-token"


def test_load_local_config_env_overrides_and_corrupt_toml_fallback(tmp_path, monkeypatch):
    bad_cfg = tmp_path / "broken.toml"
    bad_cfg.write_text("[paths\nnot valid toml ====", encoding="utf-8")
    env_data = tmp_path / "env_data"

    monkeypatch.setenv("ASHARE_CONFIG_PATH", str(bad_cfg))
    monkeypatch.setenv("ASHARE_DATA_DIR", str(env_data))

    cfg = load_local_config(base_dir=tmp_path)
    assert cfg.data_dir == Path(env_data)
    assert cfg.market_db_path == Path(env_data) / "market.db"
    assert cfg.history_db_path == Path(env_data) / "history.duckdb"
    assert cfg.bypass_proxy is True
