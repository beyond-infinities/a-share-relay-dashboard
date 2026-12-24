"""From quote wire format to coverage checks, without any network access."""
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from src import history_sync as h
from src.common import tx_quotes as tx
from src.history_store import get_history_connection, load_daily_bars_coverage_summary
from src.sync_target import read_target_evidence
from tests.test_history_sync import _make_tx_bar, _seed_meta


DAY = "20261210"
NOW = datetime(2026, 12, 10, 15, 36)


def _raw(**changes):
    fields = ["0"] * 45
    for index, value in {1:"A", 2:"000001", 3:"10", 4:"10", 5:"10", 6:"500",
                         30:DAY+"150001", 32:"0", 33:"11", 34:"9", 37:"50"}.items():
        fields[index] = value
    for key, value in changes.items():
        fields[int(key)] = value
    return 'v_sz000001="' + "~".join(fields) + '";'


@pytest.mark.parametrize("field,value", [
    (2, "1"), (2, "000002"), (5, ""), (6, ""), (6, "-1"), (6, "NaN"), (6, "1e308"),
    (30, DAY), (30, DAY+"250000"), (30, DAY+"150001bad"), (30, "20260230150001"),
    (33, "9"), (34, "11"), (37, "0"), (37, "NaN"),
])
def test_malformed_quotes_never_become_usable_prices_or_suspensions(field, value):
    assert tx.parse_tx_spot_quote_line(_raw(**{str(field): value}), include_suspended=True) is None


def _quote(code="000001", **changes):
    bar = _make_tx_bar(code, DAY, close=11., preclose=10.)
    bar.update(changes)
    return bar


@pytest.fixture
def snapshot(tmp_path, monkeypatch):
    db = tmp_path / "tx.duckdb"

    def run(rows, n=1, target=DAY, now=NOW, **kw):
        codes = [f"{i:06d}" for i in range(1, 1+n)]
        _seed_meta(db, codes)
        monkeypatch.setattr(h, "fetch_tx_spot_bars_batch", Mock(return_value=rows))
        return h.sync_daily_bars_today_tx(db_path=db, codes=codes, now_dt=now, target_date=target,
                                           rebuild_emotion=False, **kw)

    return db, run


def _data(db):
    with get_history_connection(db, read_only=True) as conn:
        return conn.execute("SELECT trade_date,code,tradestatus,close FROM daily_bars ORDER BY 1,2").fetchall()


@pytest.mark.parametrize("changes", [
    dict(quote_hms=""), dict(quote_hms="999999"), dict(quote_hms="15000x"), dict(amount=0),
    dict(close=float("inf")), dict(low=12), dict(high=10), dict(volume=float("nan")),
    dict(volume=-1), dict(tradestatus=0), dict(tradestatus=2), dict(amount="bad"),
])
def test_invalid_rows_never_write(snapshot, changes):
    db, run = snapshot
    assert run([_quote(**changes)]).failed
    assert _data(db) == []


def test_implicit_today_does_not_write_a_stale_snapshot(snapshot):
    db, run = snapshot
    result = run([_quote(trade_date="20261209")], target=None)
    assert result.failed and result.skipped_reason.startswith("quote_date_mismatch")
    assert not _data(db)


def test_historical_target_requires_a_final_price_too(snapshot):
    db, run = snapshot
    result = run([_quote(trade_date="20261209", quote_hms="145500")], target="20261209")
    assert result.failed and not result.bars_written and not _data(db)


def test_unrequested_rows_have_no_vote_on_snapshot_date(snapshot):
    db, run = snapshot
    rows = [_quote(), _quote("000002", trade_date="20261209"), _quote("000003", trade_date="20261209")]
    assert not run(rows).failed
    assert _data(db) == [(DAY, "000001", 1, 11.)]


def test_conflicts_preserve_prior_trading_status_and_avoid_choosing_last_duplicate(snapshot):
    db, run = snapshot
    assert run([_quote()]).bars_written == 1
    blocked = run([_quote(tradestatus=0, volume=0., amount=0., close=10.)])
    assert blocked.failed and blocked.bars_written == 0
    conflict = run([_quote(), _quote(open=10., high=11., low=10., close=10.)])
    assert conflict.failed and not conflict.bars_written
    assert _data(db) == [(DAY, "000001", 1, 11.)]


def test_odd_threshold_is_shared_by_sync_diagnostics_and_receipt(snapshot):
    db, run = snapshot
    result = run([_quote(), _quote()], n=3)
    assert result.failed and result.skipped_reason == "partial_batch_failure" and not _data(db)
    with get_history_connection(db) as conn:
        conn.execute("INSERT INTO daily_bars(trade_date,code) VALUES (?, '000001')", [DAY])
    status = load_daily_bars_coverage_summary(db_path=db, as_of=DAY)
    evidence = read_target_evidence(DAY, db.with_suffix(".db"), db)["history"]
    assert status["bulk_threshold"] == evidence["bulk_threshold"] == 2
    assert not evidence["covered"] and not status["bulk_max_date"]
    assert not run([_quote(), _quote("000002")], n=3).failed


def test_target_evidence_ignores_future_bars_in_the_denominator(snapshot):
    db, run = snapshot
    assert not run([_quote()]).failed
    with get_history_connection(db) as conn:
        conn.executemany("INSERT INTO daily_bars(trade_date,code) VALUES ('20261211', ?)",
                         [("000002",), ("000003",), ("000004",)])
    evidence = read_target_evidence(DAY, db.with_suffix(".db"), db)["history"]
    assert evidence["bulk_threshold"] == 1 and evidence["covered"]


def test_wire_rejects_invalid_or_foreign_data_before_batch_merge(monkeypatch):
    bad = _raw(**{"5": ""})
    other = _raw().replace("000001", "000002")
    response = Mock(status_code=200, text=bad+"\n"+other)
    fake_session = Mock()
    fake_session.get.return_value = response
    monkeypatch.setattr("src.common.http_client.requests.Session", lambda: fake_session)
    errors = []
    assert not tx.fetch_tx_spot_bars_batch(["000001"], include_suspended=True, errors_out=errors)
    assert errors and "000001" not in str(errors) and "000002" not in str(errors)


def test_bad_quote_survives_as_a_warning_when_batch_still_passes_threshold(monkeypatch, tmp_path):
    db = tmp_path / "snapshot.duckdb"
    rows = [_raw(**{"5": ""}), _raw().replace("000001", "000002"), _raw().replace("000001", "000003")]
    fake = Mock()
    fake.get.return_value = Mock(status_code=200, text="\n".join(rows))
    monkeypatch.setattr("src.common.http_client.requests.Session", lambda: fake)
    result = h.sync_daily_bars_today_tx(db_path=db, codes=["000001", "000002", "000003"], now_dt=NOW)
    assert result.failed and result.errors and result.bars_written == 2 and not result.rebuilt_days
    assert [r[1] for r in _data(db)] == ["000002", "000003"]


def test_confirmed_intraday_only_skips_today_and_future_never_queries(snapshot):
    db, run = snapshot
    result = run([_quote(quote_hms="145958")])
    assert not result.failed and result.skipped_reason.startswith("intraday")
    result = run([_quote(trade_date="20261211")], target="20261211")
    assert result.failed and not _data(db)
    h.fetch_tx_spot_bars_batch.assert_not_called()


def test_positive_turnover_and_zero_volume_cannot_establish_suspension(snapshot):
    db, run = snapshot
    assert run([_quote(volume=0, amount=100000)]).failed
    assert not _data(db)


@pytest.mark.parametrize("amount", ["-1", "", "nan", "bad"])
def test_negative_or_unknown_amount_cannot_confirm_halt(monkeypatch, tmp_path, amount):
    db = tmp_path / "suspended.duckdb"
    fake = Mock()
    fake.get.return_value = Mock(status_code=200, text=_raw(**{"6": "0", "37": amount}))
    monkeypatch.setattr("src.common.http_client.requests.Session", lambda: fake)
    result = h.sync_daily_bars_today_tx(db_path=db, codes=["000001"], now_dt=NOW)
    assert result.failed and not result.bars_written and not result.rebuilt_days and not _data(db)


@pytest.mark.parametrize("explicit_clock", [False, True])
def test_smart_sync_and_direct_snapshot_use_shanghai_time(tmp_path, monkeypatch, explicit_clock):
    utc_clock = datetime(2026, 12, 10, 7, 36, tzinfo=timezone.utc)

    class UTCMachine(datetime):
        @classmethod
        def now(cls, tz=None):
            return utc_clock.astimezone(tz) if tz else utc_clock.replace(tzinfo=None)

    assert utc_clock.astimezone(timezone(timedelta(hours=8))).hour == 15
    monkeypatch.setattr(h, "datetime", UTCMachine)
    fetch = Mock(return_value=[_quote()])
    monkeypatch.setattr(h, "fetch_tx_spot_bars_batch", fetch)
    clock = utc_clock if explicit_clock else None
    for smart in (True, False):
        db = tmp_path / f"clock-{smart}.duckdb"
        _seed_meta(db, ["000001"])
        args = dict(target_date=DAY, db_path=db, now_dt=clock, rebuild_emotion=False)
        if smart:
            result = h.sync_recent_gap_smart(recent_trade_dates=[DAY], market_db_path=db.with_suffix(".db"), **args)
            assert result.tx_bars_written == 1 and not result.errors
        else:
            assert h.sync_daily_bars_today_tx(**args).bars_written == 1
    assert fetch.call_count == 2
