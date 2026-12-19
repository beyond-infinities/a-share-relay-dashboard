"""Exercise the skill's actual arguments offline, including local storage and logging."""

from dataclasses import replace
from datetime import datetime, timedelta
import json
from pathlib import Path
import re
from unittest.mock import Mock

import pytest
import requests

from src import review_intraday as review
from src.config import load_local_config
from src.history_store import get_history_connection, init_history_db


DATE = "20240108"
BASE = ["--date", DATE, "--codes", "000001"]


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.delenv("ASHARE_DATA_DIR", raising=False)
    config = load_local_config(tmp_path / "empty.toml", base_dir=tmp_path)
    monkeypatch.setattr(review, "load_local_config", lambda: config)
    init_history_db(config.history_db_path)
    with get_history_connection(config.history_db_path) as conn:
        for code in ("000001", "600000"):
            conn.execute(
                "INSERT INTO daily_bars (trade_date,code,open,high,low,close,volume) "
                "VALUES (?, ?, 10, 12, 9, 11, 23800)", [DATE, code],
            )
    return config


@pytest.fixture
def rows():
    start = datetime(2024, 1, 8, 9, 31)
    times = [start + timedelta(minutes=i) for i in range(120)]
    times.extend(datetime(2024, 1, 8, 13, 1) + timedelta(minutes=i) for i in range(117))
    times.append(datetime(2024, 1, 8, 15))
    return [
        dict(day=str(stamp), open="10", high="12", low="9", close="11", volume="100",
             amount="1000" if i < 30 else "1100")
        for i, stamp in enumerate(times)
    ]


@pytest.fixture
def http(rows, monkeypatch):
    get = Mock()
    get.return_value.json.return_value = [dict(rows[0], day="2024-01-05 15:00:00"), *rows]
    monkeypatch.setattr(requests.Session, "get", get)
    return get


def _file(cfg):
    return cfg.data_dir / "review_intraday" / DATE / "000001.json"


def _result(capsys):
    return [json.loads(s) for s in capsys.readouterr().out.splitlines()]


def test_skill_command_and_repeat_offline(cfg, http, capsys):
    skill = Path(__file__).resolve().parents[1] / ".agents/skills/relay-discussion/SKILL.md"
    commands = re.findall(r"^```powershell\n(.+?)\n```", skill.read_text(encoding="utf-8"), re.M)
    line, = [line for line in commands if "review_intraday" in line]
    prefix, args = line.split(" --", 1)
    assert prefix.split() == ["&", "$python", "-m", review.__name__]
    values = {"$tradeDate": DATE, "$codes": "000001 600000 000001", "$at": "10:30:29"}
    # Never let Markdown invoke a shell in the test runner.
    argv = [arg for token in ("--" + args).split() for arg in values.get(token, token).split()]
    assert review.main(argv) == 0
    first, second = _result(capsys)
    assert [first["status"], second["status"]] == ["synced", "synced"]
    assert [c.kwargs["params"]["symbol"] for c in http.call_args_list] == ["sz000001", "sh600000"]
    assert http.call_args.kwargs["params"]["scale"] == 1 and http.call_args.kwargs["timeout"]
    assert len(first["bars"]) == 5
    assert first["bars"][-1]["time"] == "10:30" and first["bars"][-1]["vwap"] == 10.5
    target = _file(cfg)
    before = target.stat().st_mtime_ns
    assert len(json.loads(target.read_bytes())["bars"]) == 238
    assert review.main(argv) == 0
    assert all(item["status"] == "cached" for item in _result(capsys))
    assert http.call_count == 2 and target.stat().st_mtime_ns == before
    log, = cfg.log_dir.glob("sync_jobs_*.jsonl")
    audit = json.loads(log.read_text(encoding="utf-8"))
    assert audit["status"] == "completed" and audit["trigger_source"] == "review_intraday"
    assert audit["db_delta"]["step_metrics"]["bars_written"] == 476
    assert "10:30:29" not in str(audit) and "000001" not in str(audit["params"])


def test_bounds_and_cumulative_average(cfg, http, rows, capsys):
    rows[0].update(volume=0, amount=0)
    assert review.main(BASE + ["--sync", "--at", "09:30:59"]) == 0
    assert _result(capsys)[0]["bars"] == []
    # A resting order and the later fill have different information cutoffs.
    for at, expected in [("09:31", "09:31"), ("09:48:20", "09:48"), ("09:54:10", "09:54"), ("13:00", "11:30"),
                         ("14:59:59", "14:57"), ("15:00", "15:00")]:
        assert review.main(BASE + ["--at", at]) == 0
        bar, = _result(capsys)[0]["bars"]
        assert bar["time"] == expected
        if at == "09:31":
            assert bar["vwap"] is None
    assert http.call_count == 1


def test_no_unrequested_network_or_write(cfg, http, capsys):
    assert review.main(BASE) == 1
    assert _result(capsys)[0]["status"] == "missing"
    assert review.main(["--date", DATE, "--codes", "000002", "--sync"]) == 1
    assert _result(capsys)[0]["status"] == "no_daily"
    for volume in (float("nan"), float("inf"), 0):
        with get_history_connection(cfg.history_db_path) as conn:
            conn.execute("UPDATE daily_bars SET volume = ? WHERE code = '000001'", [volume])
        assert review.main(BASE + ["--sync"]) == 1
        assert _result(capsys)[0]["status"] == "no_daily"
    http.assert_not_called()
    assert not _file(cfg).parent.exists() and not cfg.market_db_path.exists()


@pytest.mark.parametrize("bad, status", [
    ("late", "incomplete"), ("duplicate", "bad_timeline"), ("ohlc", "daily_mismatch"),
    ("nan", "bad_values"), ("units", "bad_turnover"), ("empty", "date_unavailable"),
    ("timeout", "network_error"),
])
def test_no_replacement_on_fetch_failure(cfg, rows, http, capsys, bad, status):
    target = _file(cfg)
    target.parent.mkdir(parents=True)
    old = json.dumps(dict(schema_version=1, source="sina_1m", code="000001", trade_date=DATE, bars=[]))
    target.write_text(old, encoding="utf-8")
    if bad == "late":
        http.return_value.json.return_value = rows[:-1]
    if bad == "duplicate":
        rows[3]["day"] = rows[2]["day"]
    if bad == "ohlc":
        rows[-1]["close"] = "10"
    if bad == "nan":
        rows[1]["volume"] = "NaN"
    if bad == "units":
        for row in rows:
            row["volume"] = "1"
    if bad == "empty":
        http.return_value.json.return_value = [dict(rows[0], day="2024-01-09 09:31:00")]
    if bad == "timeout":
        http.side_effect = requests.Timeout("DO_NOT_LOG_THIS")
    assert review.main(BASE + ["--sync"]) == 1
    assert _result(capsys) == [dict(code="000001", trade_date=DATE, status=status)]
    assert target.read_text(encoding="utf-8") == old
    log, = cfg.log_dir.glob("sync_jobs_*.jsonl")
    assert "DO_NOT_LOG_THIS" not in log.read_text(encoding="utf-8")


def test_cache_identity_and_repair(cfg, http, capsys):
    target = _file(cfg)
    target.parent.mkdir(parents=True)
    old = dict(schema_version=1, source="sina_1m", code="000001", trade_date="20240105", bars=[])
    target.write_text(json.dumps(old), encoding="utf-8")
    assert review.main(BASE + ["--sync"]) == 1
    assert _result(capsys)[0]["status"] == "cache_mismatch"
    http.assert_not_called()
    old["trade_date"] = DATE
    target.write_text(json.dumps(old), encoding="utf-8")
    assert review.main(BASE + ["600000", "--sync"]) == 0
    assert len(json.loads(target.read_bytes())["bars"]) == 238


def test_bad_inputs_are_offline(cfg, http, capsys):
    for argv in [BASE + ["--at", "10:67"], BASE + ["--last", "0"], BASE + ["../test"],
                 ["--date", "20240231", "--codes", "000001"], ["--date", "29990101", "--codes", "000001"]]:
        with pytest.raises(SystemExit) as exc:
            review.main(argv + ["--sync"])
        assert exc.value.code == 2
        captured = capsys.readouterr()
        assert not captured.out and captured.err
    http.assert_not_called()


@pytest.mark.parametrize("failure", ["forbidden", "unreadable"])
def test_batch_failure_precedes_symbol_output(cfg, monkeypatch, http, capsys, failure):
    if failure == "forbidden":
        blocked = replace(cfg, forbidden_legacy_paths=(str(cfg.data_dir),))
        monkeypatch.setattr(review, "load_local_config", lambda: blocked)
        monkeypatch.setattr(review, "_daily", lambda *a: pytest.fail("unexpected database read"))
        expected = "禁止回写"
    else:
        # An existing but corrupt DuckDB file must not be treated like missing rows.
        broken = cfg.data_dir / "broken.duckdb"
        broken.write_bytes(b"DO_NOT_LOG_THIS")
        monkeypatch.setattr(review, "load_local_config", lambda: replace(cfg, history_db_path=broken))
        expected = "日线库不可读"
    assert review.main(BASE + ["600000", "--sync"]) == 1
    captured = capsys.readouterr()
    assert not captured.out and expected in captured.err
    assert "DO_NOT_LOG_THIS" not in captured.err and str(cfg.data_dir) not in captured.err
    assert not _file(cfg).parent.exists() and not cfg.log_dir.exists()
    assert not cfg.market_db_path.exists()
    http.assert_not_called()


def test_missing_database_still_outputs_each_unique_symbol(cfg, monkeypatch, http, capsys):
    missing = cfg.data_dir / "absent.duckdb"
    monkeypatch.setattr(review, "load_local_config", lambda: replace(cfg, history_db_path=missing))
    assert review.main(BASE + ["600000", "000001", "--sync"]) == 1
    assert _result(capsys) == [
        dict(code=code, trade_date=DATE, status="no_daily") for code in ("000001", "600000")
    ]
    assert not missing.exists() and not cfg.market_db_path.exists()
    http.assert_not_called()


def test_log_failure_retains_successful_output_and_cache(cfg, monkeypatch, http, capsys):
    def refuse_log(**kwargs):
        raise OSError("DO_NOT_LOG_THIS")

    monkeypatch.setattr(review, "record_standalone_job_log", refuse_log)
    assert review.main(BASE + ["600000", "--sync"]) == 1
    captured = capsys.readouterr()
    assert "日志写入失败" in captured.err and "DO_NOT_LOG_THIS" not in captured.err
    saved = [json.loads(line) for line in captured.out.splitlines()]
    assert [(row["code"], row["status"]) for row in saved] == [("000001", "synced"), ("600000", "synced")]
    assert review.main(BASE + ["600000"]) == 0
    cached = _result(capsys)
    assert cached == [dict(row, status="cached") for row in saved]
    assert http.call_count == 2


def test_partial_sync_and_failed_atomic_replace(cfg, http, capsys, monkeypatch):
    def refuse(source, target):
        if target.name == "000001.json":
            raise PermissionError("DO_NOT_LOG_THIS")
        return original(source, target)

    original = Path.replace
    monkeypatch.setattr(Path, "replace", refuse)
    assert review.main(BASE + ["600000", "--sync"]) == 1
    assert [s["status"] for s in _result(capsys)] == ["file_error", "synced"]
    target = _file(cfg)
    assert list(target.parent.iterdir()) == [target.with_name("600000.json")]
    log, = cfg.log_dir.glob("sync_jobs_*.jsonl")
    audit = json.loads(log.read_text(encoding="utf-8"))
    assert audit["status"] == "failed"
    assert audit["db_delta"]["step_metrics"]["written"] == 1


def test_reject_before_close(cfg, http, monkeypatch):
    class BeforeClose(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2024, 1, 8, 14, 59, 59, tzinfo=tz)

    monkeypatch.setattr(review, "datetime", BeforeClose)
    with pytest.raises(SystemExit):
        review.main(BASE + ["--sync"])
    http.assert_not_called()


def test_daily_budget_spans_cli_and_draft_ignores_cache_and_requires_specific_approval(cfg, http, capsys):
    codes = [f"600{i:03d}" for i in range(1, 13)]
    with get_history_connection(cfg.history_db_path) as conn:
        conn.executemany(
            "INSERT INTO daily_bars (trade_date,code,open,high,low,close,volume) VALUES (?,?,10,12,9,11,23800)",
            [(DATE, code) for code in codes],
        )
    http.side_effect = requests.Timeout()
    assert review.sync_review_code(DATE, codes[0]) == "network_error"
    http.side_effect = None
    assert review.main(["--date", DATE, "--codes", *codes[1:9], "--sync"]) == 0
    _result(capsys)
    assert review.main(["--date", DATE, "--codes", codes[1], codes[9], codes[9], codes[10], "--sync"]) == 1
    assert [r["status"] for r in _result(capsys)] == ["cached", "synced", "approval_required"]
    assert http.call_count == 10
    assert review.sync_review_code(DATE, codes[0]) == "synced"
    assert review.main(["--date", DATE, "--codes", *codes[10:], "--sync", "--approve-extra", codes[10]]) == 1
    assert [r["status"] for r in _result(capsys)] == ["synced", "approval_required"]
    assert review.sync_review_code(DATE, codes[-1]) == "approval_required"
    assert http.call_count == 12
    assert review.cached_evidence(cfg, DATE, codes)[codes[10]]["high_time"] == "09:31"
    assert review.sync_review_code(DATE, codes[-1], approved=True) == "synced"
    assert review.sync_review_code(DATE, codes[-1]) == "cached"
    assert http.call_count == 13
