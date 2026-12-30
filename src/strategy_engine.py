"""Cross-sectional A-share strategy framework and T+1 backtest engine powered by DuckDB."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from math import sqrt
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from src.common.price_limits import limit_prices
from src.common.stock_codes import classify_board_and_limit
from src.history_store import DEFAULT_HISTORY_DB_PATH, get_history_connection
from src.storage import availability
from src.storage.derived_state import MARKET_WITH_PREVIOUS
from src import research_evidence as evidence
from src.research_trace import RunTrace
from src.strategy_contract import BacktestConfig, BaseStrategy, ParamSpec
from src.research_events import DecisionLog, candidate_reason, unavailable


RESEARCH_BASIS = ("盘后模型重建，留存前的目录为近似值，日线按现存值计算（含补录和更正）。"
                  "历史股票池、行业、题材成员的完整性及实际发布时间待核。")
DRAGON_BASIS = "旧波段可能缺少失败题材的早期观察，分钟证据仅限已有缓存。"
ENGINE_VERSION = "eod-v3"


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
    availability_note: str = ""
    evidence: dict = field(default_factory=dict)
    engine_version: str = ENGINE_VERSION
    replay: dict = field(default_factory=dict)

    @property
    def research_basis(self) -> str:
        notes = [evidence.describe(self.evidence), RESEARCH_BASIS, self.availability_note]
        if self.strategy_name == "dragon_initiative":
            notes.append(DRAGON_BASIS)
        if self.config.entry_mode == "signal_close":
            notes.append("信号日收盘买入仅供事后对照，不能按盘后判断在该收盘成交。")
        if self.config.exit_mode == "close":
            notes.append("收盘退出按日终结果模拟，未验证收盘价成交。")
        return "".join(notes)

    def saved_params(self) -> dict[str, Any]:
        return {**self.params, **asdict(self.config), "engine_version": self.engine_version,
                "research_basis": self.research_basis, "evidence": self.evidence,
                **({"replay": self.replay} if self.replay else {})}


def load_strategy_tags(frame, day=None, history_db_path=DEFAULT_HISTORY_DB_PATH):
    if frame.empty or not Path(history_db_path).is_file():
        return [[] for _ in range(len(frame))]
    dates = [day] * len(frame) if day else frame["signal_date"].astype(str)
    pairs = list(zip(dates, frame.code.astype(str), strict=True))
    with get_history_connection(history_db_path, read_only=True) as conn:
        return availability.dated_tags(conn, pairs)


def load_backtest_panel(
    start_date: str,
    end_date: str,
    history_db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Load enriched daily stock panel and market daily table from DuckDB in one fast query."""
    if not Path(history_db_path).exists():
        return pd.DataFrame(), pd.DataFrame()

    with get_history_connection(history_db_path, read_only=True) as conn:
        floor = availability.install_views(conn)
        market_df = conn.execute(
            f"""
            WITH m AS ({MARKET_WITH_PREVIOUS})
            SELECT m.*, COALESCE(d.expected, 0) AS expected_dragons
            FROM m LEFT JOIN (
                SELECT trade_date, count(*) AS expected FROM dragon_candidates
                WHERE trade_date BETWEEN ? AND ? GROUP BY trade_date
            ) d USING (trade_date)
            WHERE m.trade_date >= ? ORDER BY m.trade_date ASC
            """,
            [end_date, end_date, start_date, end_date, start_date],
        ).df()

        panel_df = conn.execute(
            """
            WITH prior_keys AS (
                -- An arbitrarily long suspension can precede a query. Keep the five
                -- stored keys per security, including rows with no amount.
                SELECT code, unnest(max(trade_date, 5)) AS trade_date
                FROM daily_bars WHERE trade_date < ? GROUP BY code
            ), window_input AS (
                SELECT code, trade_date, amount, is_zt, pct_chg, lianban_count
                FROM daily_bars JOIN prior_keys USING (code, trade_date)
                UNION ALL
                SELECT code, trade_date, amount, is_zt, pct_chg, lianban_count
                FROM daily_bars WHERE trade_date BETWEEN ? AND ?
            ), prior AS (
                SELECT b.trade_date, b.code,
                    LAG(b.lianban_count) OVER (PARTITION BY b.code ORDER BY b.trade_date) AS prev_lianban,
                    LAG(b.is_zt) OVER (PARTITION BY b.code ORDER BY b.trade_date) AS prev_is_zt,
                    LAG(b.pct_chg) OVER (PARTITION BY b.code ORDER BY b.trade_date) AS prev_pct_chg,
                    AVG(b.amount) OVER (
                        PARTITION BY b.code ORDER BY b.trade_date ROWS BETWEEN 5 PRECEDING AND 1 PRECEDING
                    ) AS avg_amt_5d
                FROM window_input b
            ),
            raw AS (
                SELECT
                    b.trade_date,
                    b.code,
                    COALESCE(m.name, '') AS name,
                    COALESCE(NULLIF(m.industry, ''), '未分类') AS industry,
                    m.board, m.limit_pct, prev.limit_pct AS opening_limit_pct,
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
                    p.prev_lianban, p.prev_is_zt, p.prev_pct_chg, p.avg_amt_5d
                FROM daily_bars b
                JOIN prior p USING (trade_date, code)
                LEFT JOIN dated_stocks m ON b.code = m.code
                    AND b.trade_date >= m.valid_from AND b.trade_date < m.valid_to
                LEFT JOIN dated_stocks prev ON b.code = prev.code
                    AND b.trade_date > prev.day_seen AND b.trade_date <= prev.valid_to
                WHERE b.trade_date BETWEEN ? AND ?
            ),
            observations AS (
                SELECT * FROM dragon_candidates WHERE trade_date BETWEEN ? AND ?
            ),
            progress AS (
                -- Mirror replay_waves on each prefix, never use the terminal summary.
                SELECT w.wave_id, cd.trade_date,
                       count(*) OVER prefix AS day_num,
                       count(*) FILTER (WHERE cd.zt_count >= 1) OVER prefix AS active_days,
                       max(cd.max_height) OVER prefix AS height
                FROM theme_waves w
                JOIN (SELECT wave_id, max(trade_date) AS last_day FROM observations GROUP BY wave_id) o
                  ON o.wave_id = w.wave_id
                JOIN concept_daily cd ON cd.concept_code = w.concept_code
                    AND cd.trade_date BETWEEN w.launch_date AND o.last_day
                WINDOW prefix AS (PARTITION BY w.wave_id ORDER BY cd.trade_date
                                  ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)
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
                    CASE WHEN p.day_num = dc.wave_day_num THEN
                        CAST(p.day_num >= 3 AND p.active_days >= 2 AND p.height >= 2 AS INTEGER)
                    END AS dragon_sustained_3d,
                    w.has_launch_resonance AS dragon_has_resonance,
                    ROW_NUMBER() OVER (
                        PARTITION BY dc.trade_date, dc.code
                        ORDER BY dc.total_dragon_score DESC, dc.gain_rank_in_theme ASC,
                                 dc.concept_code, dc.wave_id
                    ) AS rn
                FROM observations dc
                INNER JOIN theme_waves w ON dc.wave_id = w.wave_id AND dc.concept_code = w.concept_code
                    AND w.launch_date <= dc.trade_date
                LEFT JOIN progress p ON dc.wave_id = p.wave_id AND dc.trade_date = p.trade_date
            ),
            dragon_tags AS (
                SELECT trade_date, code,
                       STRING_AGG(DISTINCT dragon_concept, '、' ORDER BY dragon_concept) AS dragon_all_concepts,
                       bool_and(dragon_sustained_3d IS NOT NULL) AS confirmation_known,
                       count(dragon_score) AS joined_observations
                FROM best_dragon
                GROUP BY trade_date, code
            )
            SELECT
                r.*,
                COALESCE(ind.rank_by_zt, 999) AS rank_by_zt,
                ind.rank_by_zt IS NOT NULL AS industry_rank_known,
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
                CASE WHEN bd.code IS NULL THEN 0 ELSE bd.dragon_sustained_3d END AS dragon_sustained_3d,
                dt.confirmation_known AS dragon_confirmation_known,
                COALESCE(dt.joined_observations, 0) AS joined_dragons,
                COALESCE(bd.dragon_has_resonance, 0) AS dragon_has_resonance
            FROM raw r
            LEFT JOIN hist_industry_daily ind
              ON r.trade_date = ind.trade_date AND r.industry = ind.industry
            LEFT JOIN best_dragon bd
              ON r.trade_date = bd.trade_date AND r.code = bd.code AND bd.rn = 1
            LEFT JOIN dragon_tags dt
              ON r.trade_date = dt.trade_date AND r.code = dt.code
            ORDER BY r.trade_date ASC, r.code ASC
            """,
            [start_date, start_date, end_date, start_date, end_date, start_date, end_date],
        ).df()
        # Include auctions on dates without sentiment. Never synthesize a market row
        # that could authorize a new signal on one of those dates.
        dates = sorted(set(panel_df.trade_date) | set(market_df.trade_date))
        coverage, checks = evidence.inspect_coverage(conn, dates, floor, start_date, end_date)
        if not coverage.empty:
            market_df = market_df.merge(coverage, on="trade_date", how="left")
            market_df.attrs["availability_note"] = availability.coverage_note(coverage)
            market_df.attrs["coverage"] = coverage.set_index("trade_date").to_dict("index")
            market_df.attrs["checks"] = checks

    if not panel_df.empty:
        missing = panel_df.limit_pct.isna() | panel_df.board.isna()
        opening_missing = panel_df.opening_limit_pct.isna()
        if (missing | opening_missing).any():
            refs = {code: classify_board_and_limit(code)
                    for code in panel_df.loc[missing | opening_missing, "code"].unique()}
            if missing.any():
                panel_df.loc[missing, "board"] = panel_df.loc[missing, "code"].map(lambda c: refs[c][0])
                panel_df.loc[missing, "limit_pct"] = panel_df.loc[missing, "code"].map(lambda c: refs[c][1])
            if opening_missing.any():
                panel_df.loc[opening_missing, "opening_limit_pct"] = panel_df.loc[
                    opening_missing, "code"
                ].map(lambda c: refs[c][1])
        panel_df["prev_lianban"] = panel_df["prev_lianban"].fillna(0).astype(int)
        panel_df["prev_is_zt"] = panel_df["prev_is_zt"].fillna(0).astype(int)
        panel_df["prev_pct_chg"] = panel_df["prev_pct_chg"].fillna(0.0)
    return panel_df, market_df


def _opening_price(bar: dict[str, Any] | None, *, buy: bool) -> float | None:
    return _opening_check(bar, buy=buy)[0]


def _opening_check(bar: dict[str, Any] | None, *, buy: bool) -> tuple[float | None, str]:
    """Use only auction evidence. A later move cannot establish a queue fill."""
    if not bar or bar.get("tradestatus") != 1:
        return None, unavailable(bar)
    price = float(bar.get("open") or 0.0)
    if not np.isfinite(price) or price <= 0:
        return None, "开盘价无效"
    limit = bar.get("opening_limit_pct", bar.get("limit_pct", 10.0))
    if bar.get("is_st") == 1 and limit == 10.0:
        limit = 5.0
    up, down = limit_prices(bar.get("preclose"), limit)
    if not (np.isfinite(up) and np.isfinite(down)):
        return None, "前收或限幅不可核"
    if (buy and price >= up - 0.005) or (not buy and price <= down + 0.005):
        return None, (f"涨停开盘，开盘 {price:g} 元，涨停价 {up:g} 元" if buy else
                      f"跌停开盘，开盘 {price:g} 元，跌停价 {down:g} 元，保留持仓")
    return price, ""


def _calc_buy_fee(amount: float, cfg: BacktestConfig) -> float:
    return max(cfg.min_commission, amount * cfg.commission_rate)


def _calc_sell_fee(amount: float, cfg: BacktestConfig) -> float:
    return max(cfg.min_commission, amount * cfg.commission_rate) + amount * cfg.stamp_duty_rate


def run_backtest(
    strategy: BaseStrategy,
    params: dict[str, Any],
    config: BacktestConfig,
    history_db_path: Path | str = DEFAULT_HISTORY_DB_PATH,
    *,
    record_events: bool = True,
) -> BacktestResult:
    """Run an A-share T+1 cross-sectional backtest over DuckDB history."""
    config, params = replace(config), dict(params)
    trace = RunTrace()
    log = DecisionLog(record_events)
    panel_df, market_df = load_backtest_panel(
        config.start_date, config.end_date, history_db_path=history_db_path
    )
    result = BacktestResult(
        strategy_name=strategy.name,
        strategy_title=strategy.title,
        params=dict(params),
        config=config,
        engine_version=ENGINE_VERSION,
        availability_note=market_df.attrs.get("availability_note", ""),
    )
    market_by_date = {str(r["trade_date"]): r for r in market_df.to_dict("records")}
    bars_by_date = {} if panel_df.empty else {
        str(td): grp for td, grp in panel_df.groupby("trade_date", sort=False)
    }
    # A missing derived sentiment row cannot move an auction to a later session.
    trade_dates = sorted(market_by_date.keys() | bars_by_date.keys())
    coverage = market_df.attrs.get("coverage", {})
    checks = market_df.attrs.get("checks", {})
    empty = pd.DataFrame()
    result.evidence = evidence.summarize([
        evidence.assess_day(strategy, params, day, bars_by_date.get(day, empty),
                            market_by_date.get(day), coverage.get(day, {}), checks.get(day, {}))
        for day in sorted(set(trade_dates) | coverage.keys()) if config.start_date <= day <= config.end_date
    ])
    if panel_df.empty or market_df.empty:
        result.metrics = _empty_metrics(config.initial_capital)
        return result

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
        log.day = td
        day_df = bars_by_date.get(td, pd.DataFrame())
        mkt_row = market_by_date.get(td, {})
        bar_lookup: dict[str, dict[str, Any]] = (
            {str(r["code"]): r for r in day_df.to_dict("records")} if not day_df.empty else {}
        )

        # 1. Execute exits scheduled for OPEN today (if exit_mode == "open")
        if config.exit_mode == "open" and positions:
            still_open: list[dict[str, Any]] = []
            for pos in positions:
                held_days = day_idx - pos["entry_idx"]
                if held_days < max(1, config.hold_days):
                    log.add("open", pos, "hold", f"已持有 {held_days} 日，未满 {max(1, config.hold_days)} 日")
                    still_open.append(pos)
                    continue
                open_px, reason = _opening_check(bar_lookup.get(pos["code"]), buy=False)
                if open_px is None:
                    log.add("open", pos, "blocked", reason)
                    still_open.append(pos)
                    continue
                exec_px = open_px * (1.0 - slip)
                gross = exec_px * pos["shares"]
                fee = _calc_sell_fee(gross, config)
                trace.fill("sell", "open", pos["code"], pos["signal_date"], pos["shares"], exec_px, fee)
                log.fill("open", pos, "sell", open_px, pos["shares"], fee)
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
                        "entry_reference": pos["entry_reference"],
                        "exit_reference": open_px,
                        "entry_slippage": round(pos["entry_reference"] * slip * pos["shares"], 2),
                        "exit_slippage": round(open_px * slip * pos["shares"], 2),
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
            for index, sig in enumerate(pending_signals):
                if len(positions) >= config.max_positions:
                    log.full("open", pending_signals[index:])
                    break
                code = sig["code"]
                if code in held_codes:
                    log.add("open", sig, "unused", "已有持仓，未重复买入")
                    continue
                bar = bar_lookup.get(code)
                open_px, reason = _opening_check(bar, buy=True)
                if open_px is None or bar.get("open_gap_pct", 0) > config.max_open_gap_pct:
                    log.add("open", sig, "skip", reason or
                            f"开盘涨幅 {bar.get('open_gap_pct', 0):g}%，超过上限 {config.max_open_gap_pct:g}%")
                    skipped_signals += 1
                    continue

                slots_left = max(1, config.max_positions - len(positions))
                target_alloc = cash / slots_left
                exec_px = open_px * (1.0 + slip)
                shares = int(target_alloc // (exec_px * 100.0)) * 100
                if shares < 100:
                    log.add("open", sig, "skip", "可分配资金不足一手")
                    skipped_signals += 1
                    continue
                gross = exec_px * shares
                fee = _calc_buy_fee(gross, config)
                if gross + fee > cash:
                    shares = max(0, shares - 100)
                    if shares < 100:
                        log.add("open", sig, "skip", "计入费用后资金不足一手")
                        skipped_signals += 1
                        continue
                    gross = exec_px * shares
                    fee = _calc_buy_fee(gross, config)
                cash -= gross + fee
                trace.fill("buy", "open", code, sig["signal_date"], shares, exec_px, fee)
                log.fill("open", sig, "buy", open_px, shares, fee)
                positions.append(
                    {
                        "code": code,
                        "name": sig["name"] or str(bar.get("name") or ""),
                        "signal_date": sig["signal_date"],
                        "entry_date": td,
                        "entry_idx": day_idx,
                        "entry_price": exec_px,
                        "entry_reference": open_px,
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
                    log.add("close", pos, "hold", f"已持有 {held_days} 日，未满 {max(1, config.hold_days)} 日")
                    still_open.append(pos)
                    continue
                bar = bar_lookup.get(pos["code"])
                if not bar or int(bar.get("tradestatus") or 0) != 1:
                    log.add("close", pos, "blocked", unavailable(bar))
                    still_open.append(pos)
                    continue
                # 涨停续持 (keep holding if stock closes at limit-up, capped at 10 trading days)
                if config.keep_holding_if_zt and int(bar.get("is_zt") or 0) == 1 and held_days < 10:
                    log.add("close", pos, "keep", f"到期收盘涨停，已持有 {held_days} 日，未达续持上限 10 日")
                    still_open.append(pos)
                    continue
                # Cannot sell if locked at one-word limit-down
                if int(bar.get("is_dt") or 0) == 1 and float(bar["high"]) == float(bar["low"]):
                    log.add("close", pos, "blocked", "一字跌停，保留持仓")
                    still_open.append(pos)
                    continue
                close_px = float(bar["close"] or 0.0)
                if not np.isfinite(close_px) or close_px <= 0:
                    log.add("close", pos, "blocked", "收盘价无效，保留持仓")
                    still_open.append(pos)
                    continue
                exec_px = close_px * (1.0 - slip)
                gross = exec_px * pos["shares"]
                fee = _calc_sell_fee(gross, config)
                trace.fill("sell", "close", pos["code"], pos["signal_date"], pos["shares"], exec_px, fee)
                log.fill("close", pos, "sell", close_px, pos["shares"], fee)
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
                        "entry_reference": pos["entry_reference"],
                        "exit_reference": close_px,
                        "entry_slippage": round(pos["entry_reference"] * slip * pos["shares"], 2),
                        "exit_slippage": round(close_px * slip * pos["shares"], 2),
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
        candidates = pd.DataFrame()
        if mkt_row and not day_df.empty and 0 <= mkt_row.get("emotion_score", 50) <= 100:
            candidates = strategy.select_candidates(td, day_df, mkt_row, params)
        if not candidates.empty:
            top_cands = [row for _, row in candidates.head(config.max_positions * 2).iterrows()]
            log.shortlist(top_cands)
            if config.entry_mode == "signal_close":
                held_codes = {p["code"] for p in positions}
                for index, cand in enumerate(top_cands):
                    if len(positions) >= config.max_positions:
                        log.full("retro", top_cands[index:])
                        break
                    code = str(cand["code"])
                    if code in held_codes:
                        log.add("retro", cand, "unused", "已有持仓，未重复买入")
                        continue
                    bar = bar_lookup.get(code)
                    if not bar or int(bar.get("tradestatus") or 0) != 1:
                        log.add("retro", cand, "skip", unavailable(bar))
                        skipped_signals += 1
                        continue
                    # Cannot buy one-word limit-up on signal close
                    if int(bar.get("is_zt") or 0) == 1 and float(bar["high"]) == float(bar["low"]):
                        log.add("retro", cand, "skip", "一字涨停，收盘价对照不计买入")
                        skipped_signals += 1
                        continue
                    close_px = float(bar["close"] or 0.0)
                    if not np.isfinite(close_px) or close_px <= 0:
                        log.add("retro", cand, "unused", "收盘价无效，未计入跳过")
                        continue
                    slots_left = max(1, config.max_positions - len(positions))
                    target_alloc = cash / slots_left
                    exec_px = close_px * (1.0 + slip)
                    shares = int(target_alloc // (exec_px * 100.0)) * 100
                    if shares < 100:
                        log.add("retro", cand, "skip", "可分配资金不足一手")
                        skipped_signals += 1
                        continue
                    gross = exec_px * shares
                    fee = _calc_buy_fee(gross, config)
                    if gross + fee > cash:
                        shares = max(0, shares - 100)
                        if shares < 100:
                            log.add("retro", cand, "skip", "计入费用后资金不足一手")
                            skipped_signals += 1
                            continue
                        gross = exec_px * shares
                        fee = _calc_buy_fee(gross, config)
                    cash -= gross + fee
                    trace.fill("buy", "close", code, td, shares, exec_px, fee)
                    log.fill("retro", cand, "buy", close_px, shares, fee)
                    positions.append(
                        {
                            "code": code,
                            "name": str(cand.get("name") or bar.get("name") or ""),
                            "signal_date": td,
                            "entry_date": td,
                            "entry_idx": day_idx,
                            "entry_price": exec_px,
                            "entry_reference": close_px,
                            "shares": shares,
                            "cost_basis": gross + fee,
                            "entry_emotion_phase": str(mkt_row.get("emotion_phase") or ""),
                            "entry_sector_rank": int(bar.get("rank_by_zt") or 999),
                            "reason": candidate_reason(cand),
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
                        "reason": candidate_reason(cand),
                    }
                    for cand in top_cands
                ]

        # 5. Mark-to-market daily equity
        pos_val = 0.0
        for pos in positions:
            bar = bar_lookup.get(pos["code"])
            mark_px = float(bar.get("close") or 0) if bar else 0
            if np.isfinite(mark_px) and mark_px > 0:
                pos["last_close"] = mark_px
                pos["last_close_day"] = td
                source = "当日收盘"
            elif "last_close" in pos:
                source = f"缺有效收盘，沿用 {pos['last_close_day']} 收盘"
            else:
                source = "缺有效收盘，沿用含滑点买价"
            mark = pos.get("last_close", pos["entry_price"])
            pos_val += mark * pos["shares"]
            log.add("mark", pos, "value", f"{source} {mark:.15g} 元 × {pos['shares']} 股")
        equity = cash + pos_val
        equity_rows.append(
            {
                "trade_date": td,
                "equity": round(equity, 2),
                "cash": round(cash, 2),
                "open_positions": len(positions),
                "emotion_score": float(mkt_row.get("emotion_score", np.nan)),
            }
        )
        trace.record(td, day_df, mkt_row, coverage.get(td, {}), candidates, skipped_signals, equity_rows[-1])

    eq_df = pd.DataFrame(equity_rows)
    if not eq_df.empty:
        eq_df["cum_return_pct"] = ((eq_df["equity"] / config.initial_capital - 1.0) * 100.0).round(2)
        eq_df["peak"] = eq_df["equity"].cummax()
        eq_df["drawdown_pct"] = ((eq_df["equity"] / eq_df["peak"] - 1.0) * 100.0).round(2)

    trades_df = pd.DataFrame(closed_trades)
    result.equity_curve = eq_df
    result.trades = trades_df
    result.skipped_signals = skipped_signals
    sample = {}
    result.metrics = _compute_backtest_metrics(eq_df, trades_df, config.initial_capital, sample=sample)
    log.finish(pending_signals, positions)
    result.replay = trace.finish(result, sample, log)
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
    eq_df: pd.DataFrame, trades_df: pd.DataFrame, initial_capital: float, *, sample: dict | None = None
) -> dict[str, Any]:
    if eq_df.empty:
        return _empty_metrics(initial_capital)
    final_eq = float(eq_df["equity"].iloc[-1])
    total_ret = round((final_eq / initial_capital - 1.0) * 100.0, 2)
    n_days = max(1, len(eq_df))
    ann_ret = round(((final_eq / initial_capital) ** (242.0 / n_days) - 1.0) * 100.0, 2) if final_eq > 0 else -100.0
    max_dd = round(float(eq_df["drawdown_pct"].min()), 2)

    daily_ret = eq_df["equity"].pct_change().dropna()
    volatility = daily_ret.std()
    valid_sharpe = not daily_ret.empty and float(volatility) > 1e-9
    sharpe = round(float(daily_ret.mean() / volatility * sqrt(242.0)), 2) if valid_sharpe else 0.0
    if sample is not None:
        sample.update(wins=0, losses=0, sharpe="ok" if valid_sharpe else "short" if len(daily_ret) < 2 else "flat")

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
    if sample is not None:
        sample.update(wins=len(wins), losses=len(losses))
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
    mkt_row = market_df.iloc[-1].to_dict() if not market_df.empty else {}
    assessment = evidence.summarize([evidence.assess_day(
        strategy, params, target_td, panel_df, mkt_row,
        market_df.attrs.get("coverage", {}).get(target_td, {}), market_df.attrs.get("checks", {}).get(target_td, {}),
    )])
    basis = evidence.describe(assessment) + RESEARCH_BASIS + market_df.attrs.get("availability_note", "")
    if strategy.name == "dragon_initiative":
        basis += DRAGON_BASIS
    mkt_row.update(engine_version=ENGINE_VERSION, research_basis=basis, evidence=assessment,
                   sample_ready=assessment["grade"] != "insufficient")
    if panel_df.empty or market_df.empty or not 0 <= mkt_row["emotion_score"] <= 100:
        return target_td, mkt_row, pd.DataFrame()
    cands = strategy.select_candidates(target_td, panel_df, mkt_row, params)
    if cands.empty:
        return target_td, mkt_row, pd.DataFrame()
    return target_td, mkt_row, cands.head(top_n).reset_index(drop=True)
