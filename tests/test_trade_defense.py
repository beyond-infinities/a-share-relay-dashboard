"""Synthetic ledgers only."""
import json

import pytest

from src import trade_defense
from src.experience_workspace import Workspace, WorkspaceError
from tests.test_experience_handbook import cfg, row, seed
from tests.test_experience_trades import BUY, call, write


@pytest.fixture
def api(cfg):
    seed(cfg.repo_root, [row(), row("research")])
    result = Workspace(cfg.market_db_path, cfg.history_db_path, cfg)
    write(result, **BUY)
    write(result, **dict(BUY, trade_time="09:36:00"))
    return result


def review(api, index=0):
    ledger = call(api)
    return call(api, "trade-defense", revision=ledger["revision"], id=ledger["trips"][0]["id"], index=index)


def save(api, view, **overrides):
    args = {k: view[k] for k in ("id", "index", "revision", "stamp")}
    args.update(answers=[dict(source="事后回忆", text="合成交易理由"), dict(source="记不清", text="")]
                + [dict(source="未答", text="")] * 3, citations=["P88"])
    return call(api, "trade-defense-save", **(args | overrides))


def test_persistence_revision_and_source_drift(api):
    before = call(api)
    view = review(api)
    assert not view["history"] and "PRIVATE" not in str(view)
    assert "exec_hash" not in str(view) and "私有备注" not in str(view)
    saved = save(api, view)
    assert len(saved["history"]) == 1 and save(api, saved)["history"] == saved["history"]
    assert not review(api, 1)["history"] and review(api)["history"] == saved["history"]
    with pytest.raises(WorkspaceError, match="changed"):
        save(api, view)
    updated = save(api, saved, citations=[])
    assert len(updated["history"]) == 2 and call(api) == before
    (api.config.repo_root / "TRADING_PRINCIPLES.local.md").write_text("新版本", encoding="utf8")
    assert not review(api)["history"][0]["citations"][0]["current"]
    with pytest.raises(WorkspaceError, match="changed"):
        save(api, updated, citations=[])
    with pytest.raises(WorkspaceError):
        save(api, review(api))


def test_rebuild_keeps_fill_and_rejects_stale_or_partial(api):
    first = save(api, review(api))
    write(api, **dict(BUY, trade_time="09:34:00"))
    with pytest.raises(WorkspaceError, match="changed"):
        save(api, first)
    assert review(api, 1)["history"] == first["history"] and not review(api)["history"]
    write(api, **dict(BUY, trade_time="10:40:00", side="SELL", quantity=500))
    with pytest.raises(WorkspaceError, match="no_sample"):
        review(api)


def test_corrupt_history_and_failed_save_never_overwrite(api, monkeypatch):
    view = review(api)
    with monkeypatch.context() as patch:
        def fail(*args):
            raise OSError("do not expose local paths")
        patch.setattr(trade_defense, "write_json", fail)
        with pytest.raises(WorkspaceError, match="defense_unverified"):
            save(api, view)
    assert not review(api)["history"]
    save(api, view)
    path, = (api.config.data_dir / "review_reports").glob("defense-*.json")
    raw = path.read_bytes()
    for changes in (dict(at="2024-01-01"), dict(answers=[dict(source="未答", text="")] * 5)):
        malformed = json.loads(raw)
        malformed["edits"][0].update(changes)
        bad = json.dumps(malformed).encode()
        path.write_bytes(bad)
        for action in (lambda: review(api), lambda: save(api, view)):
            with pytest.raises(WorkspaceError, match="defense_invalid"):
                action()
            assert path.read_bytes() == bad
        assert not review(api, 1)["history"]
    path.write_bytes(b"{")
    with pytest.raises(WorkspaceError, match="defense_invalid"):
        save(api, view)
    assert path.read_bytes() == b"{"


def test_invalid_body_and_unpaired_store(api, tmp_path):
    view = review(api)
    for edits in [dict(answers=[]), dict(answers=[dict(source="记不清", text="确认")] * 5),
                  dict(index=True), dict(index=1), dict(citations=["P88", "P88"]),
                  dict(answers=[dict(source="未答", text="")] * 5), dict(path="unsafe")]:
        with pytest.raises(WorkspaceError):
            save(api, view, **edits)
    api.history = tmp_path / "other.db"
    with pytest.raises(WorkspaceError, match="unpaired"):
        review(api)


def test_example_requires_earlier_reconciled_close_and_current_tag(api):
    def label():
        write(api, "trade-tags", id=call(api)["trips"][0]["id"], strategy="合成模式", mistake="", note="")
    write(api, **dict(BUY, trade_date="2024-01-09", price=12, side="SELL", quantity=200))
    label()
    assert review(api)["examples"] == []
    write(api, **dict(BUY, trade_date="2024-01-10"))
    assert not review(api)["examples"]
    label()
    prior, = review(api)["examples"]
    assert prior["day"] == "20240109" and prior["pnl"] > 0
    for day, price in [(11, 10.02), (15, 9), (17, 12)]:
        write(api, **dict(BUY, trade_date=f"2024-01-{day}", price=price, side="SELL"))
        write(api, **dict(BUY, trade_date=f"2024-01-{day+1}"))
        label()
    assert [r["pnl"] for r in review(api)["examples"]] == [198, -102, 0]
