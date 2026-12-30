"""Local backtest comparison. Receipts describe effective inputs, not a copy of past quotes."""
from __future__ import annotations

import json
import math

from src.research_trace import RunTrace, _digest, _json
from src.strategy_contract import BacktestConfig
from src.research_evidence import saved_summary, summarize
from src.research_metrics import metric_display, valid_sample
from src.research_events import valid_header
from src.research_comparison import review


_SERIES = ("行情、判板及前置窗口", "证券、行业与题材", "市场与前日情绪", "候选及排序", "模拟买卖与跳过", "资金与持仓估值")
_SAVED_METRICS = ("total_return_pct", "win_rate", "profit_factor", "max_drawdown_pct", "trade_count")
_METRICS = dict(total_return_pct="累计收益率 (%)", max_drawdown_pct="最大回撤 (%)", trade_count="已平仓笔数",
                final_equity="期末权益", annualized_return_pct="年化收益率", win_rate="胜率",
                sharpe_ratio="夏普", profit_factor="盈利因子", avg_return_pct="平均收益率",
                avg_holding_days="平均持有天数")
_CONFIG = dict(start_date="开始日", end_date="结束日", initial_capital="初始资金", max_positions="最大持仓",
               entry_mode="买入方式", exit_mode="卖出方式", hold_days="持有天数",
               keep_holding_if_zt="涨停续持", max_open_gap_pct="高开限制 (%)", commission_rate="佣金率",
               min_commission="最低佣金", stamp_duty_rate="印花税率", slippage_bps="滑点 (bp)")


def execution_note(trace, config):
    if not trace:
        return "未留存模拟成交摘要。"
    buy = "次日开盘买入" if config.entry_mode == "next_open" else "信号日收盘价仅作事后对照"
    sell = "到期开盘卖出，跌停开盘顺延" if config.exit_mode == "open" else "到期收盘模拟卖出"
    return (f"模拟成交 · {buy}，{sell}。买入 {trace['buys']} 笔，已平仓 {trace['metrics']['trade_count']} 笔，"
            f"期末持仓 {trace['open_positions']} 只。事后收益含期末持仓估值，胜率仅计已平仓交易。")


def read_archive(row):
    """Fail closed on an old, damaged or incompatible record. Do not consult today's market."""
    try:
        data = json.loads(row["params_json"])
        trace = data.pop("replay")
        stamp = trace.pop("id")
        curve = json.loads(row["equity_curve_json"])
        if (type(trace["version"]) is not int or trace["version"] not in (1, 2, 3)
                or _digest([data, trace]) != stamp or trace["strategy"] != row["strategy_name"]
                or _digest(curve) != trace["curve"] or [p["trade_date"] for p in curve] != sorted(trace["days"])
                or any(data[key] != row[key] for key in ("start_date", "end_date"))
                or any(trace["metrics"][key] != row[key] for key in _SAVED_METRICS)
                or set(trace["metrics"]) != set(_METRICS)
                or not valid_sample(trace)
                or not valid_header(trace)
                or saved_summary(row["params_json"]) == "未分级"):
            return None
        if (not isinstance(trace["days"], dict) or not trace["days"]
                or not isinstance(trace["parameters"], list) or not isinstance(trace["strategy"], str)
                or not isinstance(trace["runtime"], list) or not all(isinstance(v, str) for v in trace["runtime"])
                or any(type(trace[k]) is not int or trace[k] < 0 for k in ("open_positions", "buys", "skipped"))
                or trace["open_positions"] + trace["metrics"]["trade_count"] != trace["buys"]
                or not trace["days"].keys() <= {e["date"] for e in data["evidence"]["days"]}
                or any(not isinstance(v, list) or len(v) != len(_SERIES) for v in trace["days"].values())
                or set(data) != set(trace["parameters"]) | _CONFIG.keys() | {"engine_version", "research_basis", "evidence"}):
            return None
        trace["id"] = stamp
        return dict(data, replay=trace)
    except (ValueError, TypeError, KeyError, RecursionError, AttributeError, OverflowError):
        return None


def display_params(raw):
    """Hide machine digests even on failed validation. Never modify the archived JSON."""
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return "{}"
        # A damaged key can move the entire receipt into an unknown parameter.
        # Public model inputs are scalars. Rebuild the sole structured field
        # from verified evidence columns, never forward arbitrary subtrees.
        shown = {k: v for k, v in data.items() if k != "replay" and type(v) in (int, float, bool, str)}
        if saved_summary(raw) != "未分级":
            shown["evidence"] = summarize([
                {k: day[k] for k in ("date", "grade", "label", "reasons")}
                for day in data["evidence"]["days"]
            ])
        return _json(shown).decode("utf-8")
    except (ValueError, TypeError, RecursionError, OverflowError):
        return "{}"


def _num(value, low, high, integer=False):
    return (type(value) in ((int,) if integer else (int, float)) and low <= value <= high
            and math.isfinite(value))


def valid_parameters(model, params):
    if not isinstance(params, dict) or params.keys() != model.default_params().keys():
        return False
    return all(type(params[s.name]) is bool if s.kind == "bool" else _num(
        params[s.name], s.min_val if s.min_val is not None else 0,
        s.max_val if s.max_val is not None else 999, s.kind == "int") for s in model.param_specs)


def valid_config(cfg, start, end):
    from src.review_report import _valid_date

    return (_valid_date(cfg.start_date) and _valid_date(cfg.end_date) and start <= cfg.start_date <= cfg.end_date <= end
            and cfg.entry_mode in ("next_open", "signal_close") and cfg.exit_mode in ("open", "close")
            and _num(cfg.hold_days, 1, 10, True) and _num(cfg.max_positions, 1, 10, True)
            and _num(cfg.max_open_gap_pct, -5, 20) and type(cfg.keep_holding_if_zt) is bool)


def replay_settings(archive, start, end):
    """Only registered strategies and settings available to the existing local controls."""
    from src.strategies import STRATEGY_REGISTRY

    model = STRATEGY_REGISTRY.get(archive["replay"]["strategy"])
    params = {k: archive[k] for k in archive["replay"]["parameters"]}
    cfg = BacktestConfig(**{k: archive[k] for k in _CONFIG})
    if not model or not valid_parameters(model, params) or not valid_config(cfg, start, end):
        return None
    defaults = BacktestConfig(start, end)
    for key in ("initial_capital", "commission_rate", "stamp_duty_rate", "min_commission", "slippage_bps"):
        if getattr(cfg, key) != getattr(defaults, key):
            return None
    return model, params, cfg

def compare(before, after):
    """Compare two already validated records, by date, never by row position."""
    from src.strategies import STRATEGY_REGISTRY

    a, b = before["replay"], after["replay"]
    changes = []

    def difference(label, left, right):
        if left != right:
            changes.append(dict(label=label, before=str(left), after=str(right)))

    difference("策略", a["strategy"], b["strategy"])
    difference("引擎", before["engine_version"], after["engine_version"])
    difference("Python / DuckDB / pandas / NumPy", " / ".join(a["runtime"]), " / ".join(b["runtime"]))
    labels = {s.name: s.label for m in STRATEGY_REGISTRY.values() for s in m.param_specs}
    for key in [*_CONFIG, *sorted(set(a["parameters"]) | set(b["parameters"]))]:
        difference(_CONFIG.get(key, labels.get(key, key)), before.get(key, "—"), after.get(key, "—"))
    settings_changed = bool(changes)
    x, y = a["days"], b["days"]
    groups = []

    def dates(label, days):
        if days:
            groups.append(dict(label=label, dates=sorted(days)))

    dates("仅基准有模拟记录", x.keys() - y.keys())
    dates("仅对照有模拟记录", y.keys() - x.keys())
    for i, label in enumerate(_SERIES):
        dates(label, [day for day in x.keys() & y.keys() if x[day][i] != y[day][i]])
    ev1, ev2 = ({r["date"]: r for r in data["evidence"]["days"]} for data in (before, after))
    dates("选股依据等级或待核项", [d for d in ev1.keys() | ev2.keys() if ev1.get(d) != ev2.get(d)])
    for key, label in (("buys", "买入笔数"), ("skipped", "引擎计入跳过的信号"), ("open_positions", "期末持仓数")):
        difference(label, a[key], b[key])
    left, right = metric_display(a), metric_display(b)
    legacy = 1 in (a["version"], b["version"])
    if not legacy:
        difference("亏损笔数", a["sample"]["losses"], b["sample"]["losses"])
    for key, label in _METRICS.items():
        raw_a, raw_b = a["metrics"][key], b["metrics"][key]
        if raw_a == raw_b and (legacy or left.get(key) == right.get(key)):
            continue
        va, vb = left.get(key, raw_a), right.get(key, raw_b)
        if va == vb:
            va, vb = f"{va}（原值 {raw_a}）", f"{vb}（原值 {raw_b}）"
        change = dict(label=label, before=str(va), after=str(vb))
        if key in ("annualized_return_pct", "sharpe_ratio"):
            change["derived"] = True
            change["before"] += f" · {left['days']} 日"
            change["after"] += f" · {right['days']} 日"
        changes.append(change)
    same = not changes and not groups
    summary = ("所核对的运行条件、逐日输入和模拟结果一致。" if same else
               "运行条件不同，不能把收益差异单独归因于策略。" if settings_changed else
               "运行条件相同，发现记录差异。请从首个差异日核对。" if groups else
               "逐日摘要相同，但汇总结果有差异，请核对指标计算。")
    if legacy:
        summary += " 旧档未留存盈亏笔数和夏普计算条件，仅核对共同记录。"
    analysis = review(before, after)
    if same and analysis["process"] == "invalid":
        summary = "逐日摘要和指标一致，模拟过程待核。"
        same = False
    if same and analysis["decision"]:
        summary = "逐日摘要和指标一致，模拟操作记录有差异。"
        same = False
    return dict(same=same, summary=summary, changes=changes, groups=groups, review=analysis,
                first_date=min((g["dates"][0] for g in groups), default=None))
