"""Strategy definitions and simulation inputs, independent of storage and execution."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

import pandas as pd


@dataclass(frozen=True)
class ParamSpec:
    """Parameter metadata shared by the two strategy interfaces."""

    name: str
    label: str
    kind: str  # "int", "float", "bool"
    default: Any
    min_val: float | int | None = None
    max_val: float | int | None = None
    step: float | int | None = None
    help_text: str = ""


class BaseStrategy(ABC):
    """Base class for Python cross-sectional strategies (powers both Backtest and EOD Probe)."""

    name: str = ""
    title: str = ""
    description: str = ""
    param_specs: tuple[ParamSpec, ...] = ()

    def default_params(self) -> dict[str, Any]:
        return {spec.name: spec.default for spec in self.param_specs}

    @abstractmethod
    def select_candidates(
        self,
        trade_date: str,
        day_bars: pd.DataFrame,
        market_row: dict[str, Any],
        params: dict[str, Any],
    ) -> pd.DataFrame:
        """Select and score candidate stocks on `trade_date` after market close.

        Must return a DataFrame containing at least ['code', 'name', 'score', 'reason']
        sorted descending by 'score'. Return an empty DataFrame if no signal triggers.
        """


@dataclass
class BacktestConfig:
    start_date: str
    end_date: str
    initial_capital: float = 100_000.0
    max_positions: int = 3
    entry_mode: str = "next_open"  # signal_close is a retrospective price comparison only.
    exit_mode: str = "close"  # "close" or "open"
    hold_days: int = 1  # trading days held (strict T+1 minimum)
    keep_holding_if_zt: bool = True  # 涨停续持，断板卖出
    max_open_gap_pct: float = 7.5  # Skip chasing extreme gap-ups in next_open mode
    commission_rate: float = 0.0003
    min_commission: float = 5.0
    stamp_duty_rate: float = 0.0005
    slippage_bps: float = 10.0  # 0.10% each side
