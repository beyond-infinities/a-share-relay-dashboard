"""Evidence boundaries of the optional review. All paths and prices are invented."""
from copy import deepcopy

import pytest

from src import research_events as events
from src.research_comparison import review
from src.research_runs import compare, read_archive
from src.strategies import STRATEGY_REGISTRY
from src.strategy_engine import BacktestConfig, run_backtest
from tests.test_research_journey import (
    DAYS, FAVORABLE, FILTERS, MODEL, PATHS, append_sessions, isolated_config, settings,
)
from tests.test_research_runs import archive


def _run(db, start, end, keep, **options):
    model = STRATEGY_REGISTRY[MODEL]
    params = {**model.default_params(), **FILTERS}
    config = BacktestConfig(**{**settings(start, end, keep), **options})
    return read_archive(archive(run_backtest(model, params, config, db)))


@pytest.fixture(scope="module")
def scenarios(tmp_path_factory):
    with pytest.MonkeyPatch.context() as mp:
        cfg = isolated_config(tmp_path_factory.mktemp("paired"), mp)
        db = cfg.history_db_path
        mp.setitem(PATHS[FAVORABLE], 5, (14.3, 14.1))
        append_sessions(db, mp, range(12))
        return {name: tuple(_run(db, start, end, keep) for keep in (False, True))
                for name, start, end in (("gain", 2, 5), ("open", 7, 10), ("multi", 2, 11))}


def test_smaller_positive_gain_also_refutes_always_preserves(scenarios):
    sold, held = scenarios["gain"]
    assert sold["replay"]["metrics"]["total_return_pct"] > held["replay"]["metrics"]["total_return_pct"] > 0
    case = compare(sold, held)["review"]
    assert "单笔模拟反例" in case["finding"] and "对照 +" in case["account"]
    assert "115,056.02 元" in case["finding"] and "-4,366.13 元" in case["finding"]
    assert "参考价未计滑点" in "".join(case["limits"])
    assert case["decision"]["after"]["later"][0]["date"] == DAYS[5]
    assert "单笔模拟反例" in review(held, sold)["finding"]


def test_limit_up_only_after_both_could_not_exit_on_schedule(tmp_path, monkeypatch):
    db = isolated_config(tmp_path, monkeypatch).history_db_path
    for day, prices in enumerate([(11.98, 11.98), (12., 13.18), (13., 12.80)], start=4):
        monkeypatch.setitem(PATHS[FAVORABLE], day, prices)
    append_sessions(db, monkeypatch, range(7))
    for hold_days, action in [(1, "blocked"), (2, "hold")]:
        pair = [_run(db, 2, 6, keep, hold_days=hold_days) for keep in (False, True)]
        for run in pair:
            rows = events.unpack(run["replay"])
            assert [act for d, phase, _, _, act, _ in rows if d == DAYS[4] and phase == "close"] == [action]
        for case in (review(*pair), review(*reversed(pair))):
            assert case["decision"]["date"] == DAYS[5] and case["account"]
            if hold_days == 1:
                assert not case["finding"] and f"原定到期日为 {DAYS[4]}" in "".join(case["limits"])
            else:
                assert "单笔模拟反例" in case["finding"]


def test_summary_is_not_an_exit_attempt_count(tmp_path, monkeypatch):
    db = isolated_config(tmp_path, monkeypatch).history_db_path
    for day, prices in enumerate([(13.18, 13.18), (11.86, 11.86), (11.90, 11.90)], start=5):
        monkeypatch.setitem(PATHS[FAVORABLE], day, prices)
    append_sessions(db, monkeypatch, range(8))
    sold, held = [_run(db, 2, 7, keep) for keep in (False, True)]
    full = events.unpack(held["replay"])
    assert [row[0] for row in full if row[4] == "blocked"] == DAYS[5:7]
    case = review(sold, held)
    assert [(r["date"], r["action"]) for r in case["decision"]["after"]["later"]] == [
        (DAYS[5], "blocked"), (DAYS[7], "sell")]
    assert "各类操作首次记录" in "".join(case["limits"])


def test_no_position_attribution_or_follow_up_from_other_signals(scenarios):
    multi = compare(*scenarios["multi"])["review"]
    assert multi["decision"]["code"] == FAVORABLE
    assert [r["date"] for r in multi["decision"]["after"]["later"]] == [DAYS[5]]
    assert not multi["finding"] and "不能归给" in "".join(multi["limits"])
    assert "基准买入 2 笔、平仓 2 笔" in "".join(multi["limits"])
    current = compare(*scenarios["open"])["review"]
    assert not current["finding"] and "含估值" in "".join(current["limits"])
    assert [r["action"] for r in current["decision"]["after"]["later"]] == ["blocked", "unclosed"]
    assert "+7.81%" in current["account"] and current["questions"]


@pytest.mark.parametrize("change", ["inputs", "candidate", "entry", "parameter", "runtime", "evidence"])
def test_one_more_change_precludes_the_inference(scenarios, change):
    sold, held = deepcopy(scenarios["gain"])
    trace = held["replay"]
    if change in ("inputs", "candidate", "entry"):
        index = {"inputs": 0, "candidate": 3, "entry": 4}[change]
        trace["days"][DAYS[3]][index] = "1" * 32
    elif change == "runtime":
        trace["runtime"][0] = "other"
    elif change == "evidence":
        for run in sold, held:
            run["evidence"]["grade"] = "reconstructed"
            run["evidence"]["counts"].update(supported=3, reconstructed=1)
    else:
        held["max_positions"] += 1
    case = review(sold, held)
    assert not case["finding"] and case["decision"]["date"] == DAYS[4]
    if change == "inputs":
        assert case["input_date"] == DAYS[3]
    if change == "evidence":
        assert "近似重建 1 日" in case["evidence"] and "仅供核对" in "".join(case["limits"])


@pytest.mark.parametrize("change", ["range", "missing", "legacy"])
def test_unpaired_period_and_old_record(scenarios, change):
    sold, held = deepcopy(scenarios["gain"])
    if change == "range":
        held["start_date"] = DAYS[1]
    elif change == "missing":
        del held["replay"]["days"][DAYS[3]]
    else:
        held["replay"]["version"] = 2
        held["replay"].pop("events")
    case = review(sold, held)
    assert case["decision"] is None and not case["finding"]
    assert bool(case["account"]) == (change == "legacy")


@pytest.mark.parametrize("damage", ["tail", "wrong_signal", "wrong_phase", "duplicates", "lost_mark"])
def test_never_publish_a_prefix_or_guess_an_ambiguous_match(scenarios, monkeypatch, damage):
    sold, held = deepcopy(scenarios["gain"])
    rows = events.unpack(held["replay"])
    if damage == "wrong_signal":
        rows[-1][3] = DAYS[3]
    if damage == "wrong_phase":
        rows[-1][1] = "signal"
    if damage == "duplicates":
        rows.insert(-1, rows[-1])
    if damage == "lost_mark":
        del rows[-2]
    if damage == "tail":
        log = events.DecisionLog(True)
        log.rows = events.unpack(sold["replay"])
        monkeypatch.setattr(events, "_BLOCK", 2)
        sold["replay"]["events"] = log.pack()
    log = events.DecisionLog(True)
    log.rows = rows
    held["replay"]["events"] = log.pack()
    if damage == "tail":
        held["replay"]["events"]["payload"][-1] = "!"
    case = review(sold, held)
    assert "校验失败" in case["status"] and case["decision"] is None and not case["finding"]
    checked = compare(held, held)
    assert not checked["same"] and "过程待核" in checked["summary"]


def test_same_step_lists_one_example_and_does_not_assume_rejection(scenarios):
    sold = deepcopy(scenarios["gain"][0])
    empty = deepcopy(sold)
    empty["replay"].update(events=events.DecisionLog(True).pack(), buys=0)
    empty["replay"]["metrics"]["trade_count"] = 0
    log = events.DecisionLog(True)
    log.rows = events.unpack(sold["replay"])
    second = [*log.rows[0]]
    second[2] = "000004"
    log.rows.insert(0, second)
    log.rows.insert(2, [DAYS[3], "open", second[2], DAYS[2], "unused", "没有买入"])
    sold["replay"]["events"] = log.pack()
    case = review(sold, empty)
    first = case["decision"]
    assert first["count"] == 2 and first["code"] == FAVORABLE
    assert first["before"]["action"] == "buy" and first["after"]["action"] is None
    assert "单边缺记录" in "".join(case["limits"]) and not case["finding"]


@pytest.mark.parametrize("entry", ["next_open", "signal_close"])
@pytest.mark.parametrize("exit_mode", ["open", "close"])
def test_action_identity_ignores_detail_and_tracks_repeated_signals(scenarios, entry, exit_mode):
    # Same code selected on successive dates. A holding and a new signal may coexist.
    a = deepcopy(scenarios["gain"][0])
    a.update(entry_mode=entry, exit_mode=exit_mode)
    log = events.DecisionLog(True)
    for index, day in enumerate(DAYS[2:6]):
        log.day = day
        stock = dict(code=FAVORABLE, signal_date=DAYS[2])
        repeated = dict(code=FAVORABLE, signal_date=DAYS[3])
        if exit_mode == "open" and (index >= 2 or index == 1 and entry == "signal_close"):
            log.add("open", stock, "sell" if index == 3 else "hold", "持仓")
        if entry == "next_open" and index in (1, 2):
            log.add("open", stock if index == 1 else repeated, "buy" if index == 1 else "unused", "买入判断")
        if exit_mode == "close" and index:
            log.add("close", stock, "sell" if index == 3 else "hold", "持仓")
        if index in (0, 1):
            log.shortlist([stock])
            if entry == "signal_close":
                log.add("retro", stock, "buy" if index == 0 else "unused", "买入判断")
        if index < 3 and (index or entry == "signal_close"):
            log.add("mark", stock, "value", "估值")
    a["replay"]["events"] = log.pack()
    b = deepcopy(a)
    log.rows = [(*r[:5], "另一段说明") for r in log.rows]
    b["replay"]["events"] = log.pack()
    assert "未发现操作" in review(a, b)["status"]
    log.rows = [(*r[:4], "skip" if r[4] == "unused" else r[4], r[5]) for r in log.rows]
    b["replay"].update(events=log.pack(), skipped=1)
    first = review(a, b)["decision"]
    assert first["signal_date"] == DAYS[3] and first["after"]["action"] == "skip"
    assert not first["after"]["later"] and not first["before"]["later"]
