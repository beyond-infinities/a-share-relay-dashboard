"""Synthetic selected trips and execution evidence, with no ledger access."""

import pytest

from src.trade_result_evidence import build_result_evidence


TRIP = dict(status="CLOSED", buy_qty=300, sell_qty=300, buy_amount=3000, sell_amount=3300,
            avg_buy_price=10, avg_sell_price=11, total_fees=4, net_pnl=296, return_pct=9.85,
            review_note="private", strategy_tag="tag")


def _row(side, qty, amount, fees):
    return dict(day="20240108" if side == "BUY" else "20240109", time=None,
                side=side, price=round(amount / qty, 4), quantity=qty,
                matchedQuantity=qty, amount=amount, fees=fees, notes="private")


@pytest.fixture()
def evidence():
    return dict(state="matched", rows=[
        _row("BUY", 100, 1000, 2.1), _row("BUY", 200, 2000, 0.1),
        _row("SELL", 240, 2640, 1.1), _row("SELL", 60, 660, 0.7),
    ])


def _empty(reason):
    return dict(state="open" if reason == "open" else "unknown", reason=reason,
                buyAmount=None, sellAmount=None, fees=None, netPnl=None, returnPct=None)


def test_split_sells_and_fee_inclusive_basis_only_expose_verified_totals(evidence):
    assert build_result_evidence(TRIP, evidence) == dict(
        state="closed", reason="verified", buyAmount=3000, sellAmount=3300,
        fees=4, netPnl=296, returnPct=9.85)


@pytest.mark.parametrize("sale, fees, pnl, pct", [
    (3000, 0, 0, 0), (3004, 4, 0, 0), (2704, 4, -300, -9.99),
])
def test_closed_breakeven_and_loss(sale, fees, pnl, pct):
    trip = dict(TRIP, sell_amount=sale, avg_sell_price=round(sale / 300, 4),
                total_fees=fees, net_pnl=pnl, return_pct=pct)
    rows = [_row("BUY", 300, 3000, 0), _row("SELL", 300, sale, fees)]
    assert build_result_evidence(trip, dict(state="matched", rows=rows)) == dict(
        state="closed", reason="verified", buyAmount=3000, sellAmount=sale,
        fees=fees, netPnl=pnl, returnPct=pct)


def test_open_even_if_ledger_has_placeholder_zero_or_evidence_missing(evidence):
    trip = dict(TRIP, status="OPEN", net_pnl=0, return_pct=0)
    assert build_result_evidence(trip, evidence) == _empty("open")
    assert build_result_evidence(trip, {}) == _empty("open")


def test_incomplete_or_inconsistent_membership_hides_every_number(evidence):
    for state in ("partial", "unknown"):
        assert build_result_evidence(TRIP, dict(evidence, state=state)) == _empty("membership")
    first, second, sale, last = evidence["rows"]
    for rows in ([], [first, second, sale], [first, sale, second, last],
                 [first, second, sale, _row("SELL", 61, 660, 0.7)],
                 [first, second, sale, dict(last, quantity=61)],
                 [first, _row("SELL", 100, 1100, 1.1), second, _row("SELL", 200, 2200, 0.7)]):
        assert build_result_evidence(TRIP, dict(evidence, rows=rows)) == _empty("membership")


@pytest.mark.parametrize("field, value, reason", [
    ("side", "OTHER", "membership"), ("quantity", 100.0, "membership"),
    ("matchedQuantity", None, "membership"), ("matchedQuantity", 99, "membership"),
    ("price", float("nan"), "mismatch"), ("amount", None, "mismatch"),
    ("amount", 1000.01, "mismatch"), ("amount", float("inf"), "mismatch"),
    ("fees", None, "fees"), ("fees", False, "fees"), ("fees", -1, "fees"),
])
def test_invalid_or_changed_execution(evidence, field, value, reason):
    evidence["rows"][0][field] = value
    assert build_result_evidence(TRIP, evidence) == _empty(reason)


@pytest.mark.parametrize("field, value", [
    ("status", "UNKNOWN"), ("buy_qty", 299), ("sell_qty", 301),
    ("buy_amount", 3000.01), ("sell_amount", None), ("total_fees", 4.01),
    ("avg_buy_price", 10.0001), ("avg_sell_price", 11.0001),
    ("net_pnl", 296.01), ("return_pct", 9.86), ("return_pct", float("nan")),
])
def test_stale_or_invalid_round_trip(evidence, field, value):
    assert build_result_evidence({**TRIP, field: value}, evidence) == _empty("mismatch")


def test_missing_trip_fees(evidence):
    assert build_result_evidence(dict(TRIP, total_fees=None), evidence) == _empty("fees")
