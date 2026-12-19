import json
import os
import sqlite3
from dataclasses import replace

import pytest

from src.config import load_local_config
from src.experience_journal import Journal, JournalError
from src.review_plans import read_plans

DAY, NEXT = "20240105", "20240108"
PLAN = dict(action="空仓", subject="全市场", market="偏弱", reason="无持续性", invalidation="出现连续修复")
NOTES = dict(judgment="原判断被推翻", opportunity="符合手法的机会未出现", execution="空仓", outcome="")


@pytest.fixture
def cfg(tmp_path):
    config = replace(load_local_config(), data_dir=tmp_path, market_db_path=tmp_path / "local.db",
                     history_db_path=tmp_path / "test.duckdb")
    with sqlite3.connect(config.market_db_path) as db:
        db.execute("create table daily_summary(trade_date text, notes text)")
        db.executemany("insert into daily_summary values (?, 'original')", [(DAY,), (NEXT,)])
    return config


def service(cfg):
    return Journal(cfg.market_db_path, cfg.history_db_path, cfg).request


def add(cfg, **changes):
    revision = read_plans(cfg, DAY)["today"]["revision"]
    return dict(date=DAY, source=DAY, revision=revision, change={"plan": {**PLAN, **changes}})


def test_plan_keeps_original_separate_and_uses_version(cfg):
    api = service(cfg)
    args = add(cfg)
    receipt = api("plan", args)
    with pytest.raises(JournalError) as exc:
        api("plan", args)
    assert exc.value.status == 409
    for action in ("卖出", "买入"):
        api("plan", add(cfg, action=action))
    previous = api("plans", {"date": NEXT})["previous"]
    assert previous["date"] == DAY and len(previous["items"]) == 3
    assert len({row["id"] for row in previous["items"]}) == 3
    review = dict(id=receipt["id"], notes=NOTES, next_confirmed=True)
    args = dict(date=NEXT, source=DAY, revision=previous["revision"], change=review)
    for change in (dict(review, next_confirmed=False), dict(review, id="x"), dict(review, notes={})):
        with pytest.raises(JournalError):
            api("plan", dict(args, change=change))
    response = api("plan", args)
    args["revision"] = response["revision"]
    api("plan", dict(args, change=dict(review, notes=dict(NOTES, outcome="已核对"))))
    saved = api("plans", {"date": DAY})["today"]["items"][0]
    assert saved["plan"] == PLAN and saved["at"] and len(saved["reviews"]) == 2
    assert saved["reviews"][0]["notes"] == NOTES and saved["reviews"][1]["day"] == NEXT
    assert "原判断" not in str(api("review", {"date": DAY}))
    with sqlite3.connect(cfg.market_db_path) as db:
        assert db.execute("select distinct notes from daily_summary").fetchall() == [("original",)]


@pytest.mark.parametrize("field", PLAN)
def test_blank_or_invalid_plan_rejected(cfg, field):
    with pytest.raises(JournalError):
        service(cfg)("plan", add(cfg, **{field: " "}))
    assert not read_plans(cfg, DAY)["today"]["items"]


def test_wrong_day_and_unpaired_or_forbidden_path(cfg):
    api = service(cfg)
    receipt = api("plan", add(cfg))
    with sqlite3.connect(cfg.market_db_path) as db:
        db.execute("insert into daily_summary values ('20240109','')")
    with pytest.raises(JournalError):
        api("plan", dict(date="20240109", source=DAY, revision=receipt["revision"],
                         change=dict(id=receipt["id"], notes=NOTES, next_confirmed=True)))
    with pytest.raises(JournalError):
        service(replace(cfg, forbidden_legacy_paths=(cfg.data_dir,)))("plan", add(cfg))
    with pytest.raises(JournalError):
        Journal(cfg.market_db_path, cfg.data_dir / "other", cfg).request("plans", {"date": DAY})


def test_corrupt_or_linked_original_is_not_replaced(cfg):
    api = service(cfg)
    args = add(cfg)
    api("plan", args)
    path = cfg.data_dir / "review_reports" / (DAY + ".plans.json")
    record = json.loads(path.read_text("utf8"))
    record["date"] = NEXT
    path.write_text(json.dumps(record), encoding="utf8")
    before = path.read_bytes()
    with pytest.raises(JournalError):
        api("plan", args)
    assert path.read_bytes() == before
    os.link(path, cfg.data_dir / "alias")
    with pytest.raises(OSError):
        read_plans(cfg, DAY)
