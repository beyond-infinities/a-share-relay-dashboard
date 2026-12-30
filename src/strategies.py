"""Built-in A-share short-term strategies for Relay (连板接力), Freeze (情绪冰点), and Pullback (首阴低吸)."""

from __future__ import annotations

from typing import Any

import pandas as pd

from src.strategy_contract import BaseStrategy, ParamSpec


class RelayMainThemeStrategy(BaseStrategy):
    """连板接力 · 主线前排换手板策略."""

    name = "relay_main_theme"
    title = "🔥 连板接力 · 主线前排换手板"
    description = (
        "在大盘情绪处于温和修复至主升阶段时，筛选处于当日涨停热度前排行业、非一字板且换手充分的连板/首板核心标的。"
    )
    param_specs = (
        ParamSpec("min_emotion", "最低情绪分", "int", 35, 0, 90, 5, "过滤情绪极端退潮/冰点日"),
        ParamSpec("max_emotion", "最高情绪分", "int", 78, 30, 100, 5, "避免情绪高潮过热日盲目接力"),
        ParamSpec("min_lianban", "最低连板数", "int", 2, 1, 5, 1, "1=包含首板，2=聚焦2板及以上接力"),
        ParamSpec("max_lianban", "最高连板数", "int", 4, 1, 8, 1, "控制接力高度，避免过度追高"),
        ParamSpec("max_sector_rank", "行业热度排名≤", "int", 5, 1, 20, 1, "要求所属行业进入当日涨停热度前N"),
        ParamSpec("min_turnover", "最低换手率(%)", "float", 4.0, 0.5, 20.0, 0.5, "过滤无量一字板"),
        ParamSpec("max_turnover", "最高换手率(%)", "float", 22.0, 8.0, 50.0, 1.0, "过滤死亡换手/筹码过度发散"),
        ParamSpec("min_amount_yi", "最低成交额(亿)", "float", 2.0, 0.5, 20.0, 0.5, "保证基础流动性"),
        ParamSpec("exclude_st", "排除 ST 股", "bool", True),
    )

    def select_candidates(
        self,
        trade_date: str,
        day_bars: pd.DataFrame,
        market_row: dict[str, Any],
        params: dict[str, Any],
    ) -> pd.DataFrame:
        emo = float(market_row["emotion_score"])
        if not params["min_emotion"] <= emo <= params["max_emotion"]:
            return pd.DataFrame()

        df = day_bars[
            (day_bars["tradestatus"] == 1)
            & (day_bars["is_zt"] == 1)
            & (day_bars["high"] > day_bars["low"])  # exclude dead one-word boards
            & (day_bars["lianban_count"] >= params["min_lianban"])
            & (day_bars["lianban_count"] <= params["max_lianban"])
            & (day_bars["rank_by_zt"] <= params["max_sector_rank"])
            & (day_bars["turnover"] >= params["min_turnover"])
            & (day_bars["turnover"] <= params["max_turnover"])
            & (day_bars["amount"] >= params["min_amount_yi"] * 1e8)
        ].copy()
        if params.get("exclude_st", True):
            df = df[df["is_st"] == 0]
        if df.empty:
            return pd.DataFrame()

        # Higher score for top-ranked sector, moderate lianban, strong turnover & liquidity
        df["score"] = (
            (params["max_sector_rank"] + 1 - df["rank_by_zt"]) * 15.0
            + df["lianban_count"] * 10.0
            + df["ind_zt_count"] * 3.0
            - (df["turnover"] - 10.0).abs() * 0.6
        ).round(2)
        df["reason"] = df.apply(
            lambda r: f"{int(r['lianban_count'])}板 | {r['industry']}(第{int(r['rank_by_zt'])}) | 换手{r['turnover']:.1f}%",
            axis=1,
        )
        return df.sort_values(["score", "code"], ascending=[False, True])[
            ["code", "name", "industry", "rank_by_zt", "lianban_count", "close", "pct_chg", "turnover", "amount", "score", "reason"]
        ].reset_index(drop=True)


class FreezeReversalStrategy(BaseStrategy):
    """情绪冰点 · 抗跌活口/首板试错策略."""

    name = "freeze_reversal"
    title = "🧊 情绪冰点 · 抗跌活口试错"
    description = (
        "仅在大盘情绪跌入冰点区（或昨日冰点今日情绪初现拐头）时出手，捕捉逆势封板、主线活跃且具备放量承接的先手活口。"
    )
    param_specs = (
        ParamSpec("freeze_threshold", "冰点情绪阈值≤", "int", 28, 10, 45, 2, "当日或前一日情绪分低于此值触发"),
        ParamSpec("require_rebound", "要求情绪较昨日回升", "bool", False, help_text="勾选=冰点次日拐头确认后再出手；不勾选=冰点当日拿先手"),
        ParamSpec("max_sector_rank", "行业热度排名≤", "int", 8, 1, 25, 1),
        ParamSpec("min_amount_yi", "最低成交额(亿)", "float", 1.5, 0.5, 15.0, 0.5),
        ParamSpec("max_turnover", "最高换手率(%)", "float", 25.0, 10.0, 50.0, 1.0),
    )

    def select_candidates(
        self,
        trade_date: str,
        day_bars: pd.DataFrame,
        market_row: dict[str, Any],
        params: dict[str, Any],
    ) -> pd.DataFrame:
        emo = float(market_row["emotion_score"])
        prev_emo = market_row.get("prev_emotion_score")
        prev_emo_val = float(prev_emo) if pd.notna(prev_emo) else emo

        if params.get("require_rebound", False):
            triggered = 0 <= prev_emo_val <= params["freeze_threshold"] and emo > prev_emo_val
        else:
            triggered = emo <= params["freeze_threshold"]
        if not triggered:
            return pd.DataFrame()

        df = day_bars[
            (day_bars["tradestatus"] == 1)
            & (day_bars["is_st"] == 0)
            & (day_bars["is_zt"] == 1)
            & (day_bars["high"] > day_bars["low"])
            & (day_bars["rank_by_zt"] <= params["max_sector_rank"])
            & (day_bars["amount"] >= params["min_amount_yi"] * 1e8)
            & (day_bars["turnover"] <= params["max_turnover"])
        ].copy()
        if df.empty:
            return pd.DataFrame()

        df["score"] = (
            df["lianban_count"] * 20.0
            + (params["max_sector_rank"] + 1 - df["rank_by_zt"]) * 10.0
            + df["stock_amt_ratio"].clip(0, 5) * 4.0
        ).round(2)
        df["reason"] = df.apply(
            lambda r: f"冰点(分{emo:.0f})逆势{int(r['lianban_count'])}板 | {r['industry']}(第{int(r['rank_by_zt'])})",
            axis=1,
        )
        return df.sort_values(["score", "code"], ascending=[False, True])[
            ["code", "name", "industry", "rank_by_zt", "lianban_count", "close", "pct_chg", "turnover", "amount", "score", "reason"]
        ].reset_index(drop=True)


class FirstYinPullbackStrategy(BaseStrategy):
    """主线高标 · 断板首阴/分歧承接低吸策略."""

    name = "first_yin_pullback"
    title = "⚡ 主线高标 · 断板首阴承接"
    description = (
        "捕捉昨日 2 板及以上主线高标今日温和断板（未跌停、有承接换手）的首阴反包机会，验证次日弱转强胜率。"
    )
    param_specs = (
        ParamSpec("min_prev_lianban", "昨日最低连板数", "int", 2, 2, 6, 1),
        ParamSpec("min_pct_chg", "今日最低涨幅(%)", "float", -6.0, -9.5, 2.0, 0.5, "过滤跌停闷杀核按钮"),
        ParamSpec("max_pct_chg", "今日最高涨幅(%)", "float", 4.0, -2.0, 8.0, 0.5, "筛选温和回调或小阳分歧"),
        ParamSpec("min_emotion", "最低大盘情绪分", "int", 30, 0, 80, 5),
        ParamSpec("max_sector_rank", "行业热度排名≤", "int", 8, 1, 25, 1),
        ParamSpec("min_amount_yi", "最低成交额(亿)", "float", 3.0, 0.5, 20.0, 0.5),
    )

    def select_candidates(
        self,
        trade_date: str,
        day_bars: pd.DataFrame,
        market_row: dict[str, Any],
        params: dict[str, Any],
    ) -> pd.DataFrame:
        emo = float(market_row["emotion_score"])
        if not params["min_emotion"] <= emo <= 100:
            return pd.DataFrame()

        df = day_bars[
            (day_bars["tradestatus"] == 1)
            & (day_bars["is_st"] == 0)
            & (day_bars["prev_lianban"] >= params["min_prev_lianban"])
            & (day_bars["is_zt"] == 0)
            & (day_bars["is_dt"] == 0)
            & (day_bars["pct_chg"] >= params["min_pct_chg"])
            & (day_bars["pct_chg"] <= params["max_pct_chg"])
            & (day_bars["rank_by_zt"] <= params["max_sector_rank"])
            & (day_bars["amount"] >= params["min_amount_yi"] * 1e8)
        ].copy()
        if df.empty:
            return pd.DataFrame()

        # Prefer higher prior lianban, stronger intraday resilience (pct_chg closer to positive), and top sector
        df["score"] = (
            df["prev_lianban"] * 18.0
            + (params["max_sector_rank"] + 1 - df["rank_by_zt"]) * 8.0
            + df["pct_chg"] * 2.0
        ).round(2)
        df["reason"] = df.apply(
            lambda r: f"昨{int(r['prev_lianban'])}板断板({r['pct_chg']:+.1f}%) | {r['industry']}(第{int(r['rank_by_zt'])})",
            axis=1,
        )
        return df.sort_values(["score", "code"], ascending=[False, True])[
            ["code", "name", "industry", "rank_by_zt", "lianban_count", "close", "pct_chg", "turnover", "amount", "score", "reason"]
        ].reset_index(drop=True)


class DragonInitiativeStrategy(BaseStrategy):
    """主线龙头 · 概念启动涨幅前3 + 分歧日主动性策略."""

    name = "dragon_initiative"
    title = "🐉 主线龙头 · 涨幅前3+分歧主动性"
    description = (
        "基于概念题材波段状态机与剪枝 5 分钟 VWAP 主动性引擎：筛选持续性主线题材中启动后涨幅前 3、"
        "且在分歧日展现主动性证据（逆势上板、收盘站稳均价线、率先拉起带动）的核心龙头。"
    )
    param_specs = (
        ParamSpec("require_sustained_3d", "要求题材通过3日持续性确认", "bool", True),
        ParamSpec("max_gain_rank", "波段启动后涨幅排名≤", "int", 3, 1, 5, 1, "只做题材波段涨幅前N核心"),
        ParamSpec("require_divergence_day", "仅在分歧日主动性确认后触发", "bool", True, help_text="利用分歧日检验谁是真龙头"),
        ParamSpec("min_dragon_score", "最低龙头辨识度总分", "float", 42.0, 15.0, 95.0, 2.0, "未拉5分钟线时满分60；拉完5分钟线后满分100"),
        ParamSpec("require_vwap_hold", "要求5分钟收盘站稳均价线(需已同步5m)", "bool", False),
        ParamSpec("require_resonance", "要求启动日20cm+10cm共振", "bool", False),
        ParamSpec("min_emotion", "最低大盘情绪分", "int", 25, 0, 80, 5),
        ParamSpec("max_emotion", "最高大盘情绪分", "int", 85, 40, 100, 5),
    )

    def select_candidates(
        self,
        trade_date: str,
        day_bars: pd.DataFrame,
        market_row: dict[str, Any],
        params: dict[str, Any],
    ) -> pd.DataFrame:
        emo = float(market_row["emotion_score"])
        if not params["min_emotion"] <= emo <= params["max_emotion"]:
            return pd.DataFrame()
        if "dragon_score" not in day_bars.columns:
            return pd.DataFrame()

        df = day_bars[
            (day_bars["tradestatus"] == 1)
            & (day_bars["is_st"] == 0)
            & (day_bars["dragon_gain_rank"] <= params["max_gain_rank"])
            & (day_bars["dragon_score"] >= params["min_dragon_score"])
        ].copy()
        if params.get("require_sustained_3d", True):
            df = df[df["dragon_sustained_3d"] == 1]
        if params.get("require_divergence_day", True):
            df = df[df["dragon_is_div"] == 1]
        if params.get("require_resonance", False):
            df = df[df["dragon_has_resonance"] == 1]
        if params.get("require_vwap_hold", False):
            df = df[df["dragon_close_above_vwap"] == 1]
        if df.empty:
            return pd.DataFrame()

        df["score"] = df["dragon_score"].round(2)
        df["reason"] = df.apply(
            lambda r: (
                f"[{r['dragon_all_concepts'] or r['dragon_concept']}] {r['dragon_evidence']}"
                if r.get("dragon_all_concepts")
                else f"[{r['dragon_concept']}] {r['dragon_evidence']}"
            ),
            axis=1,
        )
        return df.sort_values(["score", "dragon_cum_ret", "code"], ascending=[False, False, True])[
            ["code", "name", "industry", "rank_by_zt", "lianban_count", "close", "pct_chg", "turnover", "amount", "score", "reason"]
        ].reset_index(drop=True)


STRATEGY_REGISTRY: dict[str, BaseStrategy] = {
    s.name: s
    for s in (
        DragonInitiativeStrategy(),
        RelayMainThemeStrategy(),
        FreezeReversalStrategy(),
        FirstYinPullbackStrategy(),
    )
}
