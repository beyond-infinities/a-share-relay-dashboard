"""Unit tests for machine-local configuration (`src/config.py`), AI rules metadata, and GPLv3 license guardrails."""

from pathlib import Path
import re

from src.config import REPO_ROOT, format_config_summary, load_local_config


def _extract_frontmatter(md_text: str) -> str:
    match = re.match(r"^---\r?\n(.*?)\r?\n---(?:\r?\n|$)", md_text, flags=re.DOTALL)
    return match.group(1) if match else ""


def test_load_local_config_defaults_when_missing(tmp_path, monkeypatch):
    monkeypatch.delenv("ASHARE_CONFIG_PATH", raising=False)
    monkeypatch.delenv("ASHARE_DATA_DIR", raising=False)

    cfg = load_local_config(base_dir=tmp_path)
    assert cfg.config_loaded is False
    assert cfg.config_file is None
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
    assert cfg.config_loaded is True
    assert cfg.config_file == cfg_file.resolve()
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
    assert cfg.config_loaded is False
    assert cfg.config_file is None
    assert cfg.data_dir == Path(env_data)
    assert cfg.market_db_path == Path(env_data) / "market.db"
    assert cfg.history_db_path == Path(env_data) / "history.duckdb"
    assert cfg.bypass_proxy is True


def test_format_config_summary_masks_secrets(tmp_path, monkeypatch):
    monkeypatch.delenv("ASHARE_CONFIG_PATH", raising=False)
    monkeypatch.delenv("ASHARE_DATA_DIR", raising=False)

    cfg_file = tmp_path / "config.local.toml"
    cfg_file.write_text(
        """
[network]
git_push_proxy = "http://127.0.0.1:9999"

[notifications]
webhook_url = "https://open.feishu.cn/open-apis/bot/v2/hook/super-secret-xyz"
""".strip(),
        encoding="utf-8",
    )

    cfg = load_local_config(base_dir=tmp_path)
    summary = format_config_summary(cfg)
    assert "config_loaded: True" in summary
    assert "<configured (masked)>" in summary
    assert "super-secret-xyz" not in summary
    assert "127.0.0.1:9999" not in summary


def test_repo_example_toml_parses_cleanly(monkeypatch):
    monkeypatch.delenv("ASHARE_CONFIG_PATH", raising=False)
    monkeypatch.delenv("ASHARE_DATA_DIR", raising=False)

    example_path = REPO_ROOT / "config.local.example.toml"
    assert example_path.is_file()
    cfg = load_local_config(config_path=example_path, base_dir=REPO_ROOT)
    assert cfg.config_loaded is True
    assert cfg.data_dir == REPO_ROOT / "data"
    assert cfg.bypass_proxy is True
    assert cfg.webhook_url == ""


def test_agent_rules_have_valid_trigger_frontmatter():
    rules_dir = REPO_ROOT / ".agents" / "rules"
    rule_files = sorted(rules_dir.glob("*.md"))
    assert len(rule_files) >= 3

    valid_triggers = {"always_on", "glob", "model_decision", "manual"}
    for rule_file in rule_files:
        fm = _extract_frontmatter(rule_file.read_text(encoding="utf-8"))
        assert fm, f"{rule_file.name} missing YAML frontmatter"
        trig_match = re.search(r"^trigger:\s*(\S+)\s*$", fm, flags=re.MULTILINE)
        assert trig_match, f"{rule_file.name} missing 'trigger:' frontmatter key"
        assert trig_match.group(1) in valid_triggers, f"Unexpected trigger in {rule_file.name}"
        assert re.search(r"^description:\s*.+$", fm, flags=re.MULTILINE), f"{rule_file.name} missing description"

    # Ensure root constitution & Gemini bridge both reference local config contract
    agents_md = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
    gemini_md = (REPO_ROOT / "GEMINI.md").read_text(encoding="utf-8")
    assert "config.local.toml" in agents_md and "STATUS.local.md" in agents_md
    assert "AGENTS.md" in gemini_md and "config.local.toml" in gemini_md


def test_agent_skills_have_valid_frontmatter():
    skills_dir = REPO_ROOT / ".agents" / "skills"
    skill_files = sorted(skills_dir.glob("*/SKILL.md"))
    assert len(skill_files) >= 4

    for skill_file in skill_files:
        fm = _extract_frontmatter(skill_file.read_text(encoding="utf-8"))
        assert fm, f"{skill_file} missing YAML frontmatter"
        assert re.search(r"^name:\s*\S+", fm, flags=re.MULTILINE), f"{skill_file} missing name"
        assert re.search(r"^description:", fm, flags=re.MULTILINE), f"{skill_file} missing description"


def test_gplv3_license_present_and_documented():
    license_path = REPO_ROOT / "LICENSE"
    assert license_path.is_file()
    license_text = license_path.read_text(encoding="utf-8")
    assert "GNU GENERAL PUBLIC LICENSE" in license_text
    assert "Version 3, 29 June 2007" in license_text

    readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "GPL-3.0-or-later" in readme_text
    assert "(LICENSE)" in readme_text
