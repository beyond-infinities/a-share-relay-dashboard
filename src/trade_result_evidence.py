"""Reconcile a selected round trip with its ordered execution evidence."""

from collections import deque
from sys import float_info


def _empty(reason: str) -> dict:
    return dict(state="open" if reason == "open" else "unknown", reason=reason,
                buyAmount=None, sellAmount=None, fees=None, netPnl=None, returnPct=None)


def _number(value) -> bool:
    return type(value) in (int, float) and -float_info.max <= value <= float_info.max


def build_result_evidence(trip: dict, evidence: dict) -> dict:
    """Expose monetary results only for a fully accounted, reconciled close."""
    if trip.get("status") == "OPEN":
        return _empty("open")
    if trip.get("status") != "CLOSED":
        return _empty("mismatch")
    rows = evidence.get("rows")
    if evidence.get("state") != "matched" or not isinstance(rows, list) or not rows:
        return _empty("membership")
    if not _number(trip.get("total_fees")) or trip["total_fees"] < 0:
        return _empty("fees")

    lots = deque()
    buy_qty = 0
    buy_amount = sell_amount = fees = 0.0
    for row in rows:
        if not isinstance(row, dict) or row.get("side") not in ("BUY", "SELL"):
            return _empty("membership")
        qty = row.get("quantity")
        matched = row.get("matchedQuantity")
        if (type(qty) is not int or not 0 < qty <= float_info.max
                or type(matched) is not int or matched != qty):
            return _empty("membership")
        amount, price, fee = row.get("amount"), row.get("price"), row.get("fees")
        if not _number(amount) or amount <= 0 or not _number(price) or price <= 0:
            return _empty("mismatch")
        if not _number(fee) or fee < 0:
            return _empty("fees")

        # Broker amounts can be supplied independently of the rounded price.
        if row["side"] == "BUY":
            if buy_qty and not lots:  # A subsequent buy starts another round trip.
                return _empty("membership")
            lots.append(qty)
            buy_qty += qty
            buy_amount += amount
            fees += fee
            continue

        # Preserve match_round_trips' operation order through split fills.
        unit_amount, unit_fee = amount / qty, fee / qty
        remaining = qty
        while remaining:
            if not lots:
                return _empty("membership")
            taken = min(remaining, lots[0])
            lots[0] -= taken
            remaining -= taken
            sell_amount += taken * unit_amount
            fees += taken * unit_fee
            if not lots[0]:
                lots.popleft()

    if lots:
        return _empty("membership")
    if any(type(trip.get(k)) is not int or trip[k] != buy_qty for k in ("buy_qty", "sell_qty")):
        return _empty("mismatch")

    # As in trade_analytics._build_trip_record, round profit before the return,
    # retaining the full cost basis until the final percentage is calculated.
    pnl = round(sell_amount - buy_amount - fees, 2)
    pct = round(pnl / (buy_amount + fees) * 100.0, 2)
    expected = dict(buy_amount=round(buy_amount, 2), sell_amount=round(sell_amount, 2),
                    total_fees=round(fees, 2), net_pnl=pnl, return_pct=pct)
    for key, amount in (("avg_buy_price", buy_amount), ("avg_sell_price", sell_amount)):
        if key in trip:
            expected[key] = round(amount / buy_qty, 4)
    if any(not _number(trip.get(k)) or trip[k] != v for k, v in expected.items()):
        return _empty("mismatch")
    return dict(state="closed", reason="verified", buyAmount=expected["buy_amount"],
                sellAmount=expected["sell_amount"], fees=expected["total_fees"],
                netPnl=pnl, returnPct=pct)
