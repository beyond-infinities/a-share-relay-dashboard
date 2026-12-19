import json

import pandas as pd
import pytest

from src.trade_analytics import match_round_trips
from src.trade_execution_evidence import build_execution_evidence
from src.trade_result_evidence import build_result_evidence


UNKNOWN = {"state": "unknown", "rows": []}


def _row(seq, side="BUY", quantity=100, price=10, **changes):
    return dict(id=seq, code="600001", trade_date="20240108", trade_time="09:35:00",
                side=side, quantity=quantity, price=price, amount=price * quantity,
                commission=1.25, transfer_fee=0.02, stamp_duty=0.05,
                notes="私有备注", account="私有账户", order_id="私有委托") | changes


def _snapshot(*rows):
    executions = pd.DataFrame(rows)
    trips = pd.DataFrame(match_round_trips(executions))
    trips["id"] = range(1, len(trips) + 1)
    return executions, trips.iloc[::-1]


def test_same_second_fifo_oversell_and_unmatched_sells_are_isolated():
    executions, trips = _snapshot(
        _row(7, price=11), _row(6, "SELL"), _row(5, "SELL", 250, 12),
        _row(4, "SELL", 40), _row(3, quantity=150), _row(2), _row(1, "SELL"),
    )
    result = build_execution_evidence(executions, trips, 1)
    assert result["state"] == "partial"
    assert [r["matchedQuantity"] for r in result["rows"]] == [100, 150, 40, 210]
    assert result["rows"][-1] == dict(day="20240108", time="09:35:00", side="SELL", price=12,
                                      quantity=250, matchedQuantity=210, amount=3000, fees=1.32)
    assert build_execution_evidence(executions, trips, 2) == {
        "state": "matched",
        "rows": [dict(day="20240108", time="09:35:00", side="BUY", price=11,
                      quantity=100, matchedQuantity=100, amount=1100, fees=1.32)],
    }


def test_all_trips_of_selected_stock_must_agree_even_when_target_itself_matches():
    executions, trips = _snapshot(_row(1), _row(2, "SELL"), _row(3), _row(4, code="600002"))
    trips.loc[trips.id == 3, "buy_qty"] = 500
    assert build_execution_evidence(executions, trips, 1)["state"] == "matched"
    assert build_execution_evidence(executions, trips[trips.id != 2], 1) == UNKNOWN
    for field, value in [("entry_date", "20240109"), ("total_fees", 0), ("trip_key", "600001|20240108|1")]:
        stale = trips.copy()
        stale.loc[stale.id == 2, field] = value
        assert build_execution_evidence(executions, stale, 1) == UNKNOWN


def test_raw_amount_is_preserved_and_missing_fees_cannot_mask_stale_total():
    executions, trips = _snapshot(
        _row(1, amount=999.99), _row(2, "SELL", trade_date="20240109", trade_time=""),
    )
    result = build_execution_evidence(executions, trips, 1)
    assert result["state"] == "matched"
    assert result["rows"][0]["amount"] == 999.99
    assert result["rows"][1]["time"] is None
    assert build_execution_evidence(executions.drop(columns="commission"), trips, 1) == UNKNOWN


@pytest.mark.parametrize("time", [None, "", "00:00:00", "9:35:00", "24:00:00", "09:60:00", "09:35:60", "私有"])
def test_optional_fields_are_null_without_exposing_raw_record(time):
    executions, trips = _snapshot(_row(1, trade_time=time, transfer_fee=0))
    result = build_execution_evidence(executions.assign(transfer_fee=float("nan")), trips, 1)
    assert json.loads(json.dumps(result, allow_nan=False)) == {
        "state": "matched",
        "rows": [dict(day="20240108", time=None, side="BUY", price=10,
                      quantity=100, matchedQuantity=100, amount=1000, fees=None)],
    }


@pytest.mark.parametrize(("column", "invalid"), [
    ("price", float("inf")), ("price", 0), ("amount", float("nan")), ("amount", -1),
    ("quantity", 100.5), ("quantity", True), ("side", "OTHER"), ("trade_date", "20240230"),
    ("commission", float("inf")), ("transfer_fee", -1), ("id", 1.5),
])
def test_invalid_execution_fails_closed(column, invalid):
    executions, trips = _snapshot(_row(1))
    assert build_execution_evidence(executions.assign(**{column: invalid}), trips, 1) == UNKNOWN


def test_missing_or_ambiguous_identity_never_falls_back_to_date():
    executions, trips = _snapshot(_row(1), _row(2, "SELL"))
    assert build_execution_evidence(executions, trips, 2) == UNKNOWN
    assert build_execution_evidence(executions.assign(id=1), trips, 1) == UNKNOWN
    assert build_execution_evidence(executions, pd.concat([trips, trips]), 1) == UNKNOWN
    assert build_execution_evidence(executions.drop(columns="id"), trips, 1) == UNKNOWN
    assert build_execution_evidence(executions.iloc[:1], trips, 1) == UNKNOWN


@pytest.mark.parametrize("commission,transfer", [(10.20, 0.02), (5.10, 5.12)])
def test_return_rounding_uses_unrounded_fifo_fee_sum(commission, transfer):
    executions, trips = _snapshot(
        _row(1, price=3.4818, amount=348.18, commission=commission, stamp_duty=0, transfer_fee=transfer),
        _row(2, "SELL", price=3.6064, amount=360.64, commission=0, stamp_duty=0, transfer_fee=0),
    )
    trip = trips.to_dict("records")[0]
    assert trip["return_pct"] == 0.63
    result = build_result_evidence(trip, build_execution_evidence(executions, trips, 1))
    assert result["reason"] == "verified"
    assert result["fees"] == 10.22 and result["returnPct"] == trip["return_pct"]
