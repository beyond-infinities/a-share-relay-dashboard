"""The local coach receives only the requested, reconciled fills and relevant snippets."""
import json
import sys

import pytest

from src import config
from src.storage.sqlite_core import init_db
from src.trade_coach import lookup, main
from tests.test_experience_handbook import cfg, row, seed
from tests.test_experience_trades import BUY, call, write
from tests.test_trade_defense import api, review, save

DAY, CODE = "20240108", BUY["code"]


def test_matches_reconciled_interviews_without_returning_raw_notes(api):
    seed(api.config.repo_root, [row(), row("example", title="交易理由"), row("example", id="R02", title="无关")])
    save(api, review(api))
    other = save(api, review(api, 1), answers=[dict(source="同期记录", text="第二笔")] * 5, citations=[])
    assert other["history"]
    write(api, **dict(BUY, code="600003", notes="其他私有"))
    before = call(api)
    result = lookup(api.config, DAY, CODE)
    assert result["status"] == "ready"
    a, b = result["rows"]
    assert a["ordinal"] == 1 and a["answers"][0]["source"] == "事后回忆"
    assert a["cited"][0]["item"]["id"] == "P88" and a["cited"][0]["timing"] == "仅作今天对照"
    assert a["candidates"][0]["item"]["id"] == "R01" and not b["cited"]
    assert b["ordinal"] == 2 and b["answers"][0]["text"] == "第二笔"
    assert not any(k in str(result) for k in ("exec_hash", "PRIVATE", "私有", "R02", "600003"))
    assert call(api) == before
    assert lookup(api.config, "20240109", CODE)["status"] == "no_records"
    write(api, **dict(BUY, trade_date="2024-01-09", price=12, quantity=500, side="SELL"))
    mismatch = lookup(api.config, DAY, CODE)
    assert mismatch["status"] == "partial" and all(item == {"state":"pending"} for item in mismatch["rows"])


def test_stale_citation_or_broken_file_never_becomes_a_rule(api):
    save(api, review(api))
    seed(api.config.repo_root, [row(title="新版本")])
    result = lookup(api.config, DAY, CODE)
    first = result["rows"][0]
    assert first["pending"] == ["P88"] and not first["cited"] and not first["candidates"]
    path, = (api.config.data_dir / "review_reports").glob("defense*.json")
    path.write_bytes(b"[]")
    result = lookup(api.config, DAY, CODE)
    assert result["status"] == "partial"
    assert result["rows"][0]["state"] == "pending" and result["rows"][1]["state"] == "unanswered"
    assert path.read_bytes() == b"[]"


def test_no_store_or_unmatched_does_not_create_or_fall_back_to_real_data(cfg):
    assert lookup(cfg, DAY, CODE) == {"status":"pending", "rows":[]}
    assert not cfg.market_db_path.exists()
    with pytest.raises(ValueError):
        lookup(cfg, DAY, "12/345")


def test_cli_defaults_only_when_configuration_truly_absent(tmp_path, monkeypatch, capsysbinary):
    monkeypatch.setattr(config, "REPO_ROOT", tmp_path.resolve())
    monkeypatch.delenv("ASHARE_CONFIG_PATH", raising=False)
    monkeypatch.delenv("ASHARE_DATA_DIR", raising=False)
    monkeypatch.setattr(sys, "argv", ["trade_coach", "--date", DAY, "--code", CODE])
    init_db(tmp_path / "data" / "market.db")

    def expect(exit_code, status):
        assert main() == exit_code
        assert json.loads(capsysbinary.readouterr().out) == {"status": status, "rows": []}

    expect(0, "no_records")
    monkeypatch.setenv("ASHARE_CONFIG_PATH", str(tmp_path / "missing.toml"))
    expect(1, "pending")
    monkeypatch.delenv("ASHARE_CONFIG_PATH")
    (tmp_path / config.DEFAULT_CONFIG_FILENAME).write_text("[broken", encoding="utf-8")
    expect(1, "pending")
