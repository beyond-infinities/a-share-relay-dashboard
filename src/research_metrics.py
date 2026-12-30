"""Backtest interpretation, shared by live reports, both UIs and saved comparisons."""
from __future__ import annotations

import math


def valid_sample(trace):
    """Called inside read_archive after verifying the stored digest."""
    m = trace["metrics"]
    n = m["trade_count"]
    if (type(n) is not int or n < 0
            or any(type(v) not in (int, float) or not math.isfinite(v) for v in m.values())):
        return False
    if trace["version"] == 1:
        return "sample" not in trace
    sample = trace["sample"]
    if not isinstance(sample, dict) or sample.keys() != {"wins", "losses", "sharpe"}:
        return False
    wins, losses = sample["wins"], sample["losses"]
    if not all(type(v) is int and v >= 0 for v in (wins, losses)) or wins + losses > n:
        return False
    if not n and (m["avg_return_pct"] or m["avg_holding_days"]):
        return False
    if not losses and m["profit_factor"] != (99.0 if wins else 0.0):
        return False
    if not wins and m["profit_factor"] != 0:
        return False
    if m["win_rate"] != (round(wins / n * 100., 1) if n else 0.0):
        return False
    status = sample["sharpe"]
    return (status in ("ok", "short", "flat")
            and (status == "ok" or m["sharpe_ratio"] == 0)
            and (len(trace["days"]) >= 3 or status == "short"))


def metric_display(trace):
    """Interpret verified fields only. Old summaries have neither loss counts nor volatility flags."""
    if not trace:
        return dict(days=None, win_rate="样本待核", profit_factor="样本待核")
    m = trace["metrics"]
    n = m["trade_count"]
    sample = trace.get("sample")
    days = len(trace["days"])
    shown = dict(days=days, annualized_return_pct=f'{m["annualized_return_pct"]:,.2f}%')
    sharpe = m["sharpe_ratio"]
    if sample:
        shown["sharpe_ratio"] = {"short": "日收益样本不足", "flat": "日收益波动不足",
                                 "ok": f"{sharpe or 0.:.2f}"}[sample["sharpe"]]
    else:
        shown["sharpe_ratio"] = f"{sharpe:.2f}" if sharpe else "旧档波动条件待核"
    if not n:
        for key in ("win_rate", "profit_factor", "avg_return_pct", "avg_holding_days"):
            shown[key] = "暂无平仓样本"
        return shown
    count = f'{sample["wins"]}/{n}' if sample else f"共 {n} 笔"
    shown["win_rate"] = f'{m["win_rate"]:.1f}%（{count}）'
    shown["avg_return_pct"] = f'{m["avg_return_pct"]:.2f}%'
    shown["avg_holding_days"] = f'{m["avg_holding_days"]:.1f} 天'
    pf = m["profit_factor"]
    if sample and not sample["losses"]:
        shown["profit_factor"] = "无亏损样本，无法计算"
    elif not sample and pf in (0, 99):
        shown["profit_factor"] = "旧档亏损样本待核"
    else:
        shown["profit_factor"] = f"{pf:.2f}"
    return shown
