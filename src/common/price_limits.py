"""Tick-accurate reference prices for unadjusted daily A-share bars."""

from decimal import Decimal, ROUND_HALF_UP

import numpy as np


def limit_prices(preclose: np.ndarray, percent: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Return upper/lower reference prices, with half cents rounded upward.

    The caller determines the applicable whole percentage and eligibility.
    A missing/nonpositive price does not establish either limit.
    """
    prices, rates = np.broadcast_arrays(np.asarray(preclose, float), np.asarray(percent, float))
    valid = np.isfinite(prices) & (prices > 0) & np.isfinite(rates) & (rates > 0) & (rates < 100)
    values = np.where(valid, prices, 0.0)
    cents = np.rint(values * 100)
    ordinary = valid & (cents / 100 == values) & (rates == np.floor(rates))
    exceptional = np.flatnonzero(valid & ~ordinary)

    def price(sign: int) -> np.ndarray:
        # Whole-cent inputs give exact integer products before division.
        factor = 100 + sign * np.where(valid, rates, 0)
        result = np.where(ordinary, (cents * factor + 50) // 100 / 100, np.nan)
        for index in exceptional:
            reference = Decimal(str(values.flat[index]))
            multiplier = 1 + sign * Decimal(str(rates.flat[index])) / 100
            result.flat[index] = float((reference * multiplier).quantize(Decimal("0.01"), ROUND_HALF_UP))
        # At very low prices a band narrower than one tick still moves one cent.
        return np.where(ordinary & (result == values), (cents + sign) / 100, result)

    return price(1), price(-1)
