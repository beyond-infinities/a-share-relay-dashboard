"""Full and incremental feeds must use the same half-up tick boundary."""

from decimal import Decimal, ROUND_HALF_UP

import numpy as np
import pandas as pd

from src.common.price_limits import limit_prices
from src.history_sync import annotate_bars_limit_and_lianban


def _bar(day, high, close, previous=22.95, status=1):
    return dict(trade_date=day, code="000001", open=previous, high=high, low=min(close, previous),
                close=close, preclose=previous, volume=1000, amount=10000, turnover=1, pct_chg=0,
                is_st=0, tradestatus=status)


def test_half_cent_not_one_tick_early():
    raw = pd.DataFrame([
        _bar("20240102", 25.24, 23.59), _bar("20240103", 25.24, 25.24),
        _bar("20240104", 25.25, 25.24), _bar("20240105", 25.25, 25.25),
        _bar("20240108", 27.78, 27.78, 25.25), _bar("20240109", 10.05, 9.05, 10.05),
        _bar("20240110", 10.05, 9.06, 10.05), _bar("20240111", 22.95, 0),
        _bar("20240112", 25.25, 25.25, status=0),
    ])
    run = annotate_bars_limit_and_lianban(raw)
    assert run.is_zt.tolist() == [0, 0, 0, 1, 1, 0, 0, 0, 0]
    assert run.touched_zt.tolist() == [0, 0, 1, 0, 0, 0, 0, 0, 0]
    assert run.is_dt.tolist() == [0, 0, 0, 0, 0, 1, 0, 0, 0]
    assert run.lianban_count.tolist() == [0, 0, 0, 1, 2, 0, 0, 0, 0]
    first = annotate_bars_limit_and_lianban(raw.iloc[:4])
    rest = annotate_bars_limit_and_lianban(raw.iloc[4:], prev_lianban_map={"000001": first.lianban_count.iloc[-1]})
    pd.testing.assert_frame_equal(run, pd.concat([first, rest], ignore_index=True))


def test_narrow_band_moves_at_least_one_tick():
    up, down = limit_prices(np.array([.10]), np.array([5]))
    assert up[0] == .11 and down[0] == .09
    raw = pd.DataFrame([_bar("20240102", .10, .10, .10), _bar("20240103", .10, .09, .10)]).assign(is_st=1)
    run = annotate_bars_limit_and_lianban(raw)
    assert run.is_dt.tolist() == [0, 1]
    assert run.is_zt.tolist() == [0, 0]


def test_reference_prices_match_decimal_for_all_board_rates():
    values = np.array([.02, .10, 2.55, 4.55, 10.05, 22.95, 11.23, 14.005, 1234.56])
    for rate in (5, 10, 20, 30):
        for sign, actual in zip((1, -1), limit_prices(values, np.full(len(values), rate))):
            for val, price in zip(values, actual):
                pre = Decimal(str(val))
                value = (pre * (100 + sign * rate) / 100).quantize(Decimal(".01"), ROUND_HALF_UP)
                if value == pre:
                    value += sign * Decimal(".01")
                assert price == float(value)
    for prices in limit_prices(np.array([0, np.nan, -1, np.inf]), np.array([10])):
        assert np.isnan(prices).all()
