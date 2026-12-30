"""Observe effective inputs and execution while a backtest runs, without loading saved runs."""
from __future__ import annotations

import hashlib
import json
import math
import platform

import duckdb
import numpy as np
import pandas as pd


# Keep receipt metadata separate from the numeric panel. A coverage-only
# correction must not masquerade as a price revision or a new trading session.
_PRICES = frozenset("""code open high low close preclose amount turnover pct_chg is_st tradestatus
    is_zt is_dt touched_zt lianban_count prev_lianban prev_is_zt prev_pct_chg avg_amt_5d
    stock_amt_ratio open_gap_pct opening_limit_pct""".split())
_CURVE = ["trade_date", "equity", "cum_return_pct", "drawdown_pct"]


def _json(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False).encode()


def _digest(obj):
    return hashlib.blake2b(_json(obj), digest_size=16).hexdigest()


def _frame(frame, columns):
    """Stable ordering and missing values, independent of index and nullable integer dtypes."""
    digest = hashlib.blake2b(digest_size=16)
    digest.update(_json(len(frame)))
    for key in sorted(columns):
        col = frame[key]
        digest.update(_json(key))
        if pd.api.types.is_numeric_dtype(col):
            values = col.to_numpy(dtype="<f8", na_value=np.nan, copy=True)
            values[np.isnan(values)] = np.nan
            digest.update(b"N" + values.tobytes())
        else:
            digest.update(b"S" + _json(col.astype(object).where(col.notna(), None).tolist()))
    return digest.hexdigest()


class RunTrace:
    """Observe the existing simulation without repeating queries or running a selector twice."""

    def __init__(self):
        self.days = {}
        self.fills = []
        self.buys = 0
        self.skipped = 0

    def fill(self, side, session, code, signal, shares, price, fee):
        self.fills.append((side, session, code, signal, int(shares), float(price), float(fee)))
        self.buys += int(side == "buy")

    def record(self, day, bars, market, coverage, candidates, skipped, equity):
        columns = set(bars.columns) - {"trade_date"}
        inputs = {k: v if pd.notna(v) else None for k, v in market.items() if k not in coverage}
        for key, value in inputs.items():
            if isinstance(value, float) and not math.isfinite(value):
                inputs[key] = ["nonfinite", str(value)]
        self.days[day] = [
            _frame(bars, columns & _PRICES),
            _digest([_frame(bars, columns - _PRICES), inputs.pop("expected_dragons", None)]),
            _digest(inputs),
            _frame(candidates, candidates.columns) if not candidates.empty else _digest([]),
            _digest([self.fills, skipped - self.skipped]),
            _digest([equity[k] for k in ("cash", "open_positions", "equity")]),
        ]
        self.fills.clear()
        self.skipped = skipped

    def finish(self, result, sample, log):
        curve = result.equity_curve[_CURVE].to_dict("records")
        for point in curve:
            row = self.days[point["trade_date"]]
            row[-1] = _digest([row[-1], point])
        trace = dict(version=2, sample=sample, strategy=result.strategy_name, parameters=sorted(result.params),
                     runtime=[platform.python_version(), duckdb.__version__, pd.__version__, np.__version__],
                     days=self.days, curve=_digest(curve), buys=self.buys, skipped=self.skipped,
                     open_positions=int(result.equity_curve.open_positions.iloc[-1]), metrics=dict(result.metrics))
        if log.enabled:
            trace.update(version=3, events=log.pack())
        trace["id"] = _digest([result.saved_params(), trace])
        return trace
