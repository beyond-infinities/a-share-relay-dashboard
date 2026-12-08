"""Cross-sectional A-share strategy framework and T+1 backtest engine powered by DuckDB."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from math import sqrt
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from src.history_store import DEFAULT_HISTORY_DB_PATH, get_history_connection, init_history_db


@dataclass(frozen=True)
class ParamSpec:
    """Declarative parameter metadata used to auto-render Streamlit controls."""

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
    entry_mode: str = "next_open"  # "next_open" (zero lookahead) or "signal_close"
    exit_mode: str = "close"  # "close" or "open"
    hold_days: int = 1  # trading days held (strict T+1 minimum)
    keep_holding_if_zt: bool = True  # 涨停续持，断板卖出
    max_open_gap_pct: float = 7.5  # Skip chasing extreme gap-ups in next_open mode
    commission_rate: float = 0.0003
    min_commission: float = 5.0
    stamp_duty_rate: float = 0.0005
    slippage_bps: float = 10.0  # 0.10% each side


@dataclass
class BacktestResult:
    strategy_name: str
    strategy_title: str
    params: dict[str, Any]
    config: BacktestConfig
    metrics: dict[str, Any] = field(default_factory=dict)
    equity_curve: pd.DataFrame = field(default_factory=pd.DataFrame)
    trades: pd.DataFrame = field(default_factory=pd.DataFrame)
    skipped_signals: int = 0


def load_backtest_panel(
    start_date: str,
    end_date: str,
    history_db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Load enriched daily stock panel and market daily table from DuckDB in one fast query."""
    if not Path(history_db_path).exists():
        return pd.DataFrame(), pd.DataFrame()
    init_history_db(history_db_path)

    # Pad 25 calendar days earlier so DuckDB window lags (prev_lianban, avg_amt_5d) are warm at start_date
    padded_start = (datetime.strptime(start_date, "%Y%m%d") - timedelta(days=25)).strftime("%Y%m%d")

    with get_history_connection(history_db_path, read_only=True) as conn:
        market_df = conn.execute(
            """
            WITH m AS (
                SELECT *,
                       LAG(emotion_score) OVER (ORDER BY trade_date) AS prev_emotion_score,
                       LAG(emotion_phase) OVER (ORDER BY trade_date) AS prev_emotion_phase
                FROM hist_market_daily
                WHERE trade_date >= ? AND trade_date <= ?
            )
            SELECT * FROM m WHERE trade_date >= ? ORDER BY trade_date ASC
            """,
            [padded_start, end_date, start_date],
        ).df()

        panel_df = conn.execute(
            """
            WITH raw AS (
                SELECT
                    b.trade_date,
                    b.code,
                    COALESCE(m.name, '') AS name,
                    COALESCE(NULLIF(m.industry, ''), '未分类') AS industry,
                    COALESCE(m.board, 'MAIN') AS board,
                    COALESCE(m.limit_pct, 10.0) AS limit_pct,
                    b.open,
                    b.high,
                    b.low,
                    b.close,
                    b.preclose,
                    b.amount,
                    b.turnover,
                    b.pct_chg,
                    b.is_st,
                    b.tradestatus,
                    b.is_zt,
                    b.is_dt,
                    b.touched_zt,
                    b.lianban_count,
                    LAG(b.lianban_count) OVER (PARTITION BY b.code ORDER BY b.trade_date) AS prev_lianban,
                    LAG(b.is_zt) OVER (PARTITION BY b.code ORDER BY b.trade_date) AS prev_is_zt,
                    LAG(b.pct_chg) OVER (PARTITION BY b.code ORDER BY b.trade_date) AS prev_pct_chg,
                    AVG(b.amount) OVER (
                        PARTITION BY b.code ORDER BY b.trade_date ROWS BETWEEN 5 PRECEDING AND 1 PRECEDING
                    ) AS avg_amt_5d
                FROM daily_bars b
                LEFT JOIN stock_meta m ON b.code = m.code
                WHERE b.trade_date >= ? AND b.trade_date <= ?
            ),
            best_dragon AS (
                SELECT
                    dc.trade_date,
                    dc.code,
                    dc.concept_name AS dragon_concept,
                    dc.wave_day_num AS dragon_wave_day,
                    dc.cum_ret_since_launch AS dragon_cum_ret,
                    dc.gain_rank_in_theme AS dragon_gain_rank,
                    dc.is_divergence_day AS dragon_is_div,
                    dc.total_dragon_score AS dragon_score,
                    dc.evidence_tags AS dragon_evidence,
                    dc.close_above_vwap AS dragon_close_above_vwap,
                    dc.first_mover_rank AS dragon_first_mover_rank,
                    w.sustained_3d AS dragon_sustained_3d,
                    w.has_launch_resonance AS dragon_has_resonance,
                    ROW_NUMBER() OVER (
                        PARTITION BY dc.trade_date, dc.code
                        ORDER BY dc.total_dragon_score DESC, dc.gain_rank_in_theme ASC
                    ) AS rn
                FROM dragon_candidates dc
                INNER JOIN theme_waves w ON dc.wave_id = w.wave_id
                WHERE dc.trade_date >= ? AND dc.trade_date <= ?
            ),
            dragon_tags AS (
                SELECT
                    trade_date,
                    code,
                    STRING_AGG(DISTINCT concept_name, '、') AS dragon_all_concepts
                FROM dragon_candidates
                WHERE trade_date >= ? AND trade_date <= ?
                GROUP BY trade_date, code
            )
            SELECT
                r.*,
                COALESCE(ind.rank_by_zt, 999) AS rank_by_zt,
                COALESCE(ind.zt_count, 0) AS ind_zt_count,
                CASE WHEN r.preclose > 0 THEN ROUND((r.open - r.preclose) / r.preclose * 100.0, 2) ELSE 0.0 END AS open_gap_pct,
                CASE WHEN r.avg_amt_5d > 0 THEN ROUND(r.amount / r.avg_amt_5d, 2) ELSE 1.0 END AS stock_amt_ratio,
                COALESCE(bd.dragon_concept, '') AS dragon_concept,
                COALESCE(dt.dragon_all_concepts, '') AS dragon_all_concepts,
                COALESCE(bd.dragon_wave_day, 0) AS dragon_wave_day,
                COALESCE(bd.dragon_cum_ret, 0.0) AS dragon_cum_ret,
                COALESCE(bd.dragon_gain_rank, 999) AS dragon_gain_rank,
                COALESCE(bd.dragon_is_div, 0) AS dragon_is_div,
                COALESCE(bd.dragon_score, 0.0) AS dragon_score,
                COALESCE(bd.dragon_evidence, '') AS dragon_evidence,
                bd.dragon_close_above_vwap,
                bd.dragon_first_mover_rank,
                COALESCE(bd.dragon_sustained_3d, 0) AS dragon_sustained_3d,
                COALESCE(bd.dragon_has_resonance, 0) AS dragon_has_resonance
            FROM raw r
            LEFT JOIN hist_industry_daily ind
              ON r.trade_date = ind.trade_date AND r.industry = ind.industry
            LEFT JOIN best_dragon bd
              ON r.trade_date = bd.trade_date AND r.code = bd.code AND bd.rn = 1
            LEFT JOIN dragon_tags dt
              ON r.trade_date = dt.trade_date AND r.code = dt.code
            WHERE r.trade_date >= ?
            ORDER BY r.trade_date ASC, r.code ASC
            """,
            [padded_start, end_date, start_date, end_date, start_date, end_date, start_date],
        ).df()

    if not panel_df.empty:
        panel_df["prev_lianban"] = panel_df["prev_lianban"].fillna(0).astype(int)
        panel_df["prev_is_zt"] = panel_df["prev_is_zt"].fillna(0).astype(int)
        panel_df["prev_pct_chg"] = panel_df["prev_pct_chg"].fillna(0.0)
    return panel_df, market_df


def _effective_limits(bar: dict[str, Any]) -> tuple[float, float]:
    pre = float(bar.get("preclose") or 0.0)
    if pre <= 0:
        return 0.0, 0.0
    lim = float(bar.get("limit_pct") or 10.0)
    if int(bar.get("is_st") or 0) == 1 and lim == 10.0:
        lim = 5.0
    return round(pre * (1.0 + lim / 100.0), 2), round(pre * (1.0 - lim / 100.0), 2)


def _calc_buy_fee(amount: float, cfg: BacktestConfig) -> float:
    return max(cfg.min_commission, amount * cfg.commission_rate)


def _calc_sell_fee(amount: float, cfg: BacktestConfig) -> float:
    return max(cfg.min_commission, amount * cfg.commission_rate) + amount * cfg.stamp_duty_rate


def run_backtest(
    strategy: BaseStrategy,
    params: dict[str, Any],
    config: BacktestConfig,
    history_db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> BacktestResult:
    """Run an A-share T+1 cross-sectional backtest over DuckDB history."""
    panel_df, market_df = load_backtest_panel(
        config.start_date, config.end_date, history_db_path=history_db_path
    )
    result = BacktestResult(
        strategy_name=strategy.name,
        strategy_title=strategy.title,
        params=dict(params),
        config=config,
    )
    if panel_df.empty or market_df.empty:
        result.metrics = _empty_metrics(config.initial_capital)
        return result

    trade_dates = market_df["trade_date"].astype(str).tolist()
    market_by_date = {str(r["trade_date"]): r.to_dict() for _, r in market_df.iterrows()}
    bars_by_date: dict[str, pd.DataFrame] = {
        str(td): grp for td, grp in panel_df.groupby("trade_date", sort=False)
    }

    cash = float(config.initial_capital)
    # Active positions: list of dicts
    positions: list[dict[str, Any]] = []
    # Pending signals generated at day T close to be executed at day T+1 open (for next_open mode)
    pending_signals: list[dict[str, Any]] = []
    closed_trades: list[dict[str, Any]] = []
    equity_rows: list[dict[str, Any]] = []
    skipped_signals = 0
    slip = config.slippage_bps / 10_000.0

    for day_idx, td in enumerate(trade_dates):
        day_df = bars_by_date.get(td, pd.DataFrame())
        mkt_row = market_by_date[td]
        bar_lookup: dict[str, dict[str, Any]] = (
            {str(r["code"]): r for r in day_df.to_dict("records")} if not day_df.empty else {}
        )

        # 1. Execute exits scheduled for OPEN today (if exit_mode == "open")
        if config.exit_mode == "open" and positions:
            still_open: list[dict[str, Any]] = []
            for pos in positions:
                held_days = day_idx - pos["entry_idx"]
                if held_days < max(1, config.hold_days):
                    still_open.append(pos)
                    continue
                bar = bar_lookup.get(pos["code"])
                if not bar or int(bar.get("tradestatus") or 0) != 1:
                    still_open.append(pos)
                    continue
                _, limit_down = _effective_limits(bar)
                open_px = float(bar["open"] or 0.0)
                if open_px <= 0 or (limit_down > 0 and open_px <= limit_down + 0.005 and float(bar["high"]) == float(bar["low"])):
                    still_open.append(pos)
                    continue
                exec_px = open_px * (1.0 - slip)
                gross = exec_px * pos["shares"]
                fee = _calc_sell_fee(gross, config)
                cash += gross - fee
                net_pnl = (gross - fee) - pos["cost_basis"]
                ret_pct = (net_pnl / pos["cost_basis"] * 100.0) if pos["cost_basis"] > 0 else 0.0
                closed_trades.append(
                    {
                        "code": pos["code"],
                        "name": pos["name"],
                        "signal_date": pos["signal_date"],
                        "entry_date": pos["entry_date"],
                        "exit_date": td,
                        "entry_price": round(pos["entry_price"], 3),
                        "exit_price": round(exec_px, 3),
                        "shares": pos["shares"],
                        "holding_days": held_days,
                        "net_pnl": round(net_pnl, 2),
                        "return_pct": round(ret_pct, 2),
                        "entry_emotion_phase": pos["entry_emotion_phase"],
                        "entry_sector_rank": pos["entry_sector_rank"],
                        "reason": pos["reason"],
                    }
                )
            positions = still_open

        # 2. Execute pending next_open entries from yesterday's signals
        if config.entry_mode == "next_open" and pending_signals:
            held_codes = {p["code"] for p in positions}
            for sig in pending_signals:
                if len(positions) >= config.max_positions:
                    break
                code = sig["code"]
                if code in held_codes:
                    continue
                bar = bar_lookup.get(code)
                if not bar or int(bar.get("tradestatus") or 0) != 1:
                    skipped_signals += 1
                    continue
                limit_up, _ = _effective_limits(bar)
                open_px = float(bar["open"] or 0.0)
                open_gap = float(bar.get("open_gap_pct") or 0.0)
                # Cannot buy one-word limit-up open or excessive gap-up
                if open_px <= 0 or (limit_up > 0 and open_px >= limit_up - 0.005) or open_gap > config.max_open_gap_pct:
                    skipped_signals += 1
                    continue

                slots_left = max(1, config.max_positions - len(positions))
                target_alloc = cash / slots_left
                exec_px = open_px * (1.0 + slip)
                shares = int(target_alloc // (exec_px * 100.0)) * 100
                if shares < 100:
                    skipped_signals += 1
                    continue
                gross = exec_px * shares
                fee = _calc_buy_fee(gross, config)
                if gross + fee > cash:
                    shares = max(0, shares - 100)
                    if shares < 100:
                        skipped_signals += 1
                        continue
                    gross = exec_px * shares
                    fee = _calc_buy_fee(gross, config)
                cash -= gross + fee
                positions.append(
                    {
                        "code": code,
                        "name": sig["name"] or str(bar.get("name") or ""),
                        "signal_date": sig["signal_date"],
                        "entry_date": td,
                        "entry_idx": day_idx,
                        "entry_price": exec_px,
                        "shares": shares,
                        "cost_basis": gross + fee,
                        "entry_emotion_phase": sig["signal_emotion_phase"],
                        "entry_sector_rank": sig["signal_sector_rank"],
                        "reason": sig["reason"],
                    }
                )
                held_codes.add(code)
            pending_signals = []

        # 3. Execute exits scheduled for CLOSE today (if exit_mode == "close")
        if config.exit_mode == "close" and positions:
            still_open = []
            for pos in positions:
                held_days = day_idx - pos["entry_idx"]
                if held_days < max(1, config.hold_days):
                    still_open.append(pos)
                    continue
                bar = bar_lookup.get(pos["code"])
                if not bar or int(bar.get("tradestatus") or 0) != 1:
                    still_open.append(pos)
                    continue
                # 涨停续持 (keep holding if stock closes at limit-up, capped at 10 trading days)
                if config.keep_holding_if_zt and int(bar.get("is_zt") or 0) == 1 and held_days < 10:
                    still_open.append(pos)
                    continue
                # Cannot sell if locked at one-word limit-down
                if int(bar.get("is_dt") or 0) == 1 and float(bar["high"]) == float(bar["low"]):
                    still_open.append(pos)
                    continue
                close_px = float(bar["close"] or 0.0)
                if close_px <= 0:
                    still_open.append(pos)
                    continue
                exec_px = close_px * (1.0 - slip)
                gross = exec_px * pos["shares"]
                fee = _calc_sell_fee(gross, config)
                cash += gross - fee
                net_pnl = (gross - fee) - pos["cost_basis"]
                ret_pct = (net_pnl / pos["cost_basis"] * 100.0) if pos["cost_basis"] > 0 else 0.0
                closed_trades.append(
                    {
                        "code": pos["code"],
                        "name": pos["name"],
                        "signal_date": pos["signal_date"],
                        "entry_date": pos["entry_date"],
                        "exit_date": td,
                        "entry_price": round(pos["entry_price"], 3),
                        "exit_price": round(exec_px, 3),
                        "shares": pos["shares"],
                        "holding_days": held_days,
                        "net_pnl": round(net_pnl, 2),
                        "return_pct": round(ret_pct, 2),
                        "entry_emotion_phase": pos["entry_emotion_phase"],
                        "entry_sector_rank": pos["entry_sector_rank"],
                        "reason": pos["reason"],
                    }
                )
            positions = still_open

        # 4. Generate today's EOD signals
        candidates = strategy.select_candidates(td, day_df, mkt_row, params) if not day_df.empty else pd.DataFrame()
        if not candidates.empty:
            top_cands = candidates.head(config.max_positions * 2)
            if config.entry_mode == "signal_close":
                held_codes = {p["code"] for p in positions}
                for _, cand in top_cands.iterrows():
                    if len(positions) >= config.max_positions:
                        break
                    code = str(cand["code"])
                    if code in held_codes:
                        continue
                    bar = bar_lookup.get(code)
                    if not bar or int(bar.get("tradestatus") or 0) != 1:
                        skipped_signals += 1
                        continue
                    # Cannot buy one-word limit-up on signal close
                    if int(bar.get("is_zt") or 0) == 1 and float(bar["high"]) == float(bar["low"]):
                        skipped_signals += 1
                        continue
                    close_px = float(bar["close"] or 0.0)
                    if close_px <= 0:
                        continue
                    slots_left = max(1, config.max_positions - len(positions))
                    target_alloc = cash / slots_left
                    exec_px = close_px * (1.0 + slip)
                    shares = int(target_alloc // (exec_px * 100.0)) * 100
                    if shares < 100:
                        skipped_signals += 1
                        continue
                    gross = exec_px * shares
                    fee = _calc_buy_fee(gross, config)
                    if gross + fee > cash:
                        shares = max(0, shares - 100)
                        if shares < 100:
                            skipped_signals += 1
                            continue
                        gross = exec_px * shares
                        fee = _calc_buy_fee(gross, config)
                    cash -= gross + fee
                    positions.append(
                        {
                            "code": code,
                            "name": str(cand.get("name") or bar.get("name") or ""),
                            "signal_date": td,
                            "entry_date": td,
                            "entry_idx": day_idx,
                            "entry_price": exec_px,
                            "shares": shares,
                            "cost_basis": gross + fee,
                            "entry_emotion_phase": str(mkt_row.get("emotion_phase") or ""),
                            "entry_sector_rank": int(bar.get("rank_by_zt") or 999),
                            "reason": str(cand.get("reason") or ""),
                        }
                    )
                    held_codes.add(code)
            else:
                pending_signals = [
                    {
                        "code": str(cand["code"]),
                        "name": str(cand.get("name") or ""),
                        "signal_date": td,
                        "signal_emotion_phase": str(mkt_row.get("emotion_phase") or ""),
                        "signal_sector_rank": int(bar_lookup.get(str(cand["code"]), {}).get("rank_by_zt") or 999),
                        "reason": str(cand.get("reason") or ""),
                    }
                    for _, cand in top_cands.iterrows()
                ]

        # 5. Mark-to-market daily equity
        pos_val = 0.0
        for pos in positions:
            bar = bar_lookup.get(pos["code"])
            mark_px = float(bar["close"]) if (bar and bar.get("close")) else pos["entry_price"]
            pos_val += mark_px * pos["shares"]
        equity = cash + pos_val
        equity_rows.append(
            {
                "trade_date": td,
                "equity": round(equity, 2),
                "cash": round(cash, 2),
                "open_positions": len(positions),
                "emotion_score": float(mkt_row.get("emotion_score") or 50.0),
            }
        )

    eq_df = pd.DataFrame(equity_rows)
    if not eq_df.empty:
        eq_df["cum_return_pct"] = ((eq_df["equity"] / config.initial_capital - 1.0) * 100.0).round(2)
        eq_df["peak"] = eq_df["equity"].cummax()
        eq_df["drawdown_pct"] = ((eq_df["equity"] / eq_df["peak"] - 1.0) * 100.0).round(2)

    trades_df = pd.DataFrame(closed_trades)
    result.equity_curve = eq_df
    result.trades = trades_df
    result.skipped_signals = skipped_signals
    result.metrics = _compute_backtest_metrics(eq_df, trades_df, config.initial_capital)
    return result


def _empty_metrics(initial_capital: float) -> dict[str, Any]:
    return {
        "final_equity": initial_capital,
        "total_return_pct": 0.0,
        "annualized_return_pct": 0.0,
        "max_drawdown_pct": 0.0,
        "sharpe_ratio": 0.0,
        "trade_count": 0,
        "win_rate": 0.0,
        "profit_factor": 0.0,
        "avg_return_pct": 0.0,
        "avg_holding_days": 0.0,
    }


def _compute_backtest_metrics(
    eq_df: pd.DataFrame, trades_df: pd.DataFrame, initial_capital: float
) -> dict[str, Any]:
    if eq_df.empty:
        return _empty_metrics(initial_capital)
    final_eq = float(eq_df["equity"].iloc[-1])
    total_ret = round((final_eq / initial_capital - 1.0) * 100.0, 2)
    n_days = max(1, len(eq_df))
    ann_ret = round(((final_eq / initial_capital) ** (242.0 / n_days) - 1.0) * 100.0, 2) if final_eq > 0 else -100.0
    max_dd = round(float(eq_df["drawdown_pct"].min()), 2)

    daily_ret = eq_df["equity"].pct_change().dropna()
    sharpe = (
        round(float(daily_ret.mean() / daily_ret.std() * sqrt(242.0)), 2)
        if (not daily_ret.empty and float(daily_ret.std()) > 1e-9)
        else 0.0
    )

    if trades_df.empty:
        return {
            "final_equity": round(final_eq, 2),
            "total_return_pct": total_ret,
            "annualized_return_pct": ann_ret,
            "max_drawdown_pct": max_dd,
            "sharpe_ratio": sharpe,
            "trade_count": 0,
            "win_rate": 0.0,
            "profit_factor": 0.0,
            "avg_return_pct": 0.0,
            "avg_holding_days": 0.0,
        }

    wins = trades_df[trades_df["net_pnl"] > 0]
    losses = trades_df[trades_df["net_pnl"] < 0]
    gross_p = float(wins["net_pnl"].sum()) if not wins.empty else 0.0
    gross_l = abs(float(losses["net_pnl"].sum())) if not losses.empty else 0.0
    pf = round(gross_p / gross_l, 2) if gross_l > 0 else (99.0 if gross_p > 0 else 0.0)

    return {
        "final_equity": round(final_eq, 2),
        "total_return_pct": total_ret,
        "annualized_return_pct": ann_ret,
        "max_drawdown_pct": max_dd,
        "sharpe_ratio": sharpe,
        "trade_count": int(len(trades_df)),
        "win_rate": round(float((trades_df["net_pnl"] > 0).mean() * 100.0), 1),
        "profit_factor": pf,
        "avg_return_pct": round(float(trades_df["return_pct"].mean()), 2),
        "avg_holding_days": round(float(trades_df["holding_days"].mean()), 1),
    }


def run_eod_probe(
    strategy: BaseStrategy,
    params: dict[str, Any],
    trade_date: str | None = None,
    top_n: int = 10,
    history_db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> tuple[str, dict[str, Any], pd.DataFrame]:
    """Run a strategy on a single trading day (default latest in DuckDB) for EOD signal probing."""
    if not Path(history_db_path).exists():
        return "", {}, pd.DataFrame()
    with get_history_connection(history_db_path, read_only=True) as conn:
        target_td = trade_date or conn.execute("SELECT MAX(trade_date) FROM hist_market_daily").fetchone()[0]
    if not target_td:
        return "", {}, pd.DataFrame()
    target_td = str(target_td)
    panel_df, market_df = load_backtest_panel(target_td, target_td, history_db_path=history_db_path)
    if panel_df.empty or market_df.empty:
        return target_td, {}, pd.DataFrame()
    mkt_row = market_df.iloc[-1].to_dict()
    cands = strategy.select_candidates(target_td, panel_df, mkt_row, params)
    if cands.empty:
        return target_td, mkt_row, pd.DataFrame()
    return target_td, mkt_row, cands.head(top_n).reset_index(drop=True)
