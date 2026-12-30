"""Unit tests for machine-local configuration (`src/config.py`), AI rules metadata, and GPLv3 license guardrails."""

from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
import posixpath
import re
from unittest.mock import patch

import pytest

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
        names = re.findall(r"^name:[ \t]*(\S+)[ \t]*$", fm, re.MULTILINE)
        assert names == [skill_file.parent.name], f"{skill_file} must match its directory"
        # Support both inline and indented YAML descriptions without a runtime YAML dependency.
        descriptions = re.findall(r"^description:[ \t]*(.*(?:\n[ \t]+.*)*)", fm, re.MULTILINE)
        assert len(descriptions) == 1 and descriptions[0].strip(" \t\n>|-+"), skill_file


def _check_guidance_path(relative: PurePath) -> None:
    if not relative.parts or relative.parts[0].lower() in {"..", "data", ".agent-local"}:
        raise ValueError(relative)
    if relative.as_posix() != "config.local.example.toml" and any(".local." in p.lower() for p in relative.parts):
        raise ValueError(relative)


def _guidance_target(source: Path, path: str) -> Path:
    # Reject rooted paths, shares and traversal before any filesystem lookup.
    if PureWindowsPath(path).anchor or PurePosixPath(path).anchor or ":" in path:
        raise ValueError(path)
    base = source.parent.relative_to(REPO_ROOT).as_posix()
    relative = PurePosixPath(posixpath.normpath(posixpath.join(base, path.replace("\\", "/"))))
    _check_guidance_path(relative)
    target = (REPO_ROOT / relative).resolve()
    # A link with a public name can still point outside the project or to a private handoff.
    _check_guidance_path(target.relative_to(REPO_ROOT))
    return target


def test_invalid_guidance_paths_are_rejected_before_resolving():
    source = REPO_ROOT / "AGENTS.md"
    with patch.object(Path, "resolve") as resolve:
        for path in ("//host/share/doc.md", r"\\host\share\doc.md", "/doc.md", "Z:doc.md",
                     "../doc.md", "docs/../../doc.md", "data/doc.md", "STATUS.local.md"):
            with pytest.raises(ValueError):
                _guidance_target(source, path)
        resolve.assert_not_called()


def test_guidance_links_cannot_resolve_to_private_files():
    for destination in (REPO_ROOT / "STATUS.local.md", REPO_ROOT / "data/doc.md", REPO_ROOT.parent / "doc.md"):
        with patch.object(Path, "resolve", return_value=destination), pytest.raises(ValueError):
            _guidance_target(REPO_ROOT / "AGENTS.md", "docs/guide.md")


def test_agent_guidance_links_resolve_inside_project():
    agents = REPO_ROOT / ".agents"
    sources = [REPO_ROOT / "AGENTS.md", *agents.glob("rules/*.md"), *agents.glob("skills/*/SKILL.md")]
    for source in sources:
        for link in re.findall(r"\]\(([^()\s]+)\)", source.read_text(encoding="utf-8")):
            if "://" in link or link.startswith(("mailto:", "#")):
                continue
            path, _, anchor = link.partition("#")
            target = _guidance_target(source, path)
            assert target.exists(), (source, link)
            # These links use stable explicit anchors, independent of heading slug conventions.
            if anchor and target.suffix == ".md":
                assert f'<a id="{anchor}"></a>' in target.read_text(encoding="utf-8"), (source, link)


def test_gplv3_license_present_and_documented():
    license_path = REPO_ROOT / "LICENSE"
    assert license_path.is_file()
    license_text = license_path.read_text(encoding="utf-8")
    assert "GNU GENERAL PUBLIC LICENSE" in license_text
    assert "Version 3, 29 June 2007" in license_text

    readme_text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "GPL-3.0-or-later" in readme_text
    assert "(LICENSE)" in readme_text
