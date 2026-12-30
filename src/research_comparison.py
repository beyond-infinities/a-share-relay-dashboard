"""Read-only comparison of two validated simulation receipts. Never infer fills from prose."""
from __future__ import annotations

from src.research_events import ACTIONS, EVENT_ERRORS, iter_events


# Open exits precede entries. Within one step there is no common ordering across runs.
_STEPS = ("开盘持仓判断", "开盘买入判断", "收盘模拟", "盘后入选", "收盘价对照", "日终估值", "区间结束")
_ENTRY = {"buy", "unused", "skip"}
_EXIT = {"hold", "sell", "blocked"}


def _step(phase, action):
    if phase == "open" and action in _EXIT:
        return 0
    if phase == "open" and action in _ENTRY:
        return 1
    if phase == "close" and (action in _EXIT or action == "keep"):
        return 2
    if (phase, action) == ("signal", "selected"):
        return 3
    if phase == "retro" and action in _ENTRY:
        return 4
    if (phase, action) == ("mark", "value"):
        return 5
    if phase == "end" and action in ("unclosed", "pending"):
        return 6
    raise ValueError


def _steps(run):
    """Require a unique path for each signal, including valuations and terminal rows."""
    trace = run["replay"]
    days = sorted(trace["days"])
    stream = iter_events(trace)
    row = next(stream, None)
    pending, held = set(), set()
    entry = {"next_open": 1, "signal_close": 4}[run["entry_mode"]]
    exit_step = {"open": 0, "close": 2}[run["exit_mode"]]
    for day in days:
        batches = [{} for _ in _STEPS]
        previous = -1
        while row and row[0] == day:
            _, phase, code, signal, action, detail = row
            step = _step(phase, action)
            key = signal, code
            if step < previous or key in batches[step] or (action == "selected" and signal != day):
                raise ValueError
            batches[step][key] = (action, detail)
            previous = step
            row = next(stream, None)

        for step, batch in enumerate(batches):
            if step == 3:
                pending = set(batch)
            elif step == entry:
                if pending != batch.keys():
                    raise ValueError
                held.update(k for k, (act, _) in batch.items() if act == "buy")
                pending.clear()
            elif step == exit_step:
                if held != batch.keys():
                    raise ValueError
                held.difference_update(k for k, (act, _) in batch.items() if act == "sell")
            elif step == 5:
                if held != batch.keys():
                    raise ValueError
            elif step == 6 and day == days[-1]:
                for expected, action in ((held, "unclosed"), (pending, "pending")):
                    if expected != {k for k, (act, _) in batch.items() if act == action}:
                        raise ValueError
            elif batch:
                raise ValueError
            if step not in (3, 5):
                yield day, step, batch


def _first_action(before, after):
    """Retain one example and bounded follow-up. Drain both streams even after a match."""
    first = None
    sides = ("before", "after")
    for (day, step, left), (_, _, right) in zip(_steps(before), _steps(after), strict=True):
        pair = left, right
        if first is None:
            if step == 6:
                continue
            changed = [k for k in left.keys() | right.keys()
                       if left.get(k, (None,))[0] != right.get(k, (None,))[0]]
            if not changed:
                continue
            key = min(changed)
            first = dict(date=day, phase=_STEPS[step], signal_date=key[0], code=key[1], count=len(changed))
            for name, batch in zip(sides, pair):
                act, detail = batch.get(key, (None, ""))
                first[name] = dict(action=act, label=ACTIONS.get(act, "该时点未见对应记录"),
                                   detail=detail, later=[])
            continue
        for name, batch in zip(sides, pair):
            if key not in batch:
                continue
            act, detail = batch[key]
            later = first[name]["later"]
            if act == "hold" or any(e["action"] == act for e in later):
                continue
            later.append(dict(date=day, phase=_STEPS[step], action=act, label=ACTIONS[act], detail=detail))
    return first


def _holding_case(before, after, first, days, limits):
    """Single closed next-open entry, identical through entry, with only the exit switch varied."""
    a, b = before["replay"], after["replay"]
    switch = "keep_holding_if_zt"
    if (not first or first["phase"] != _STEPS[2] or first["count"] != 1
            or before["entry_mode"] != "next_open" or before["exit_mode"] != "close"
            or any(r["buys"] != 1 or r["open_positions"] for r in (a, b))
            or before["evidence"]["grade"] != "supported"
            or type(before["hold_days"]) is not int or before["hold_days"] < 1
            or {k: v for k, v in before.items() if k not in (switch, "replay")}
            != {k: v for k, v in after.items() if k not in (switch, "replay")}
            or any(a[k] != b[k] for k in ("strategy", "parameters", "runtime"))
            or any(row[:4] != b["days"][day][:4] or day < first["date"] and row != b["days"][day]
                   for day, row in a["days"].items())):
        return ""
    for side, run in (("before", before), ("after", after)):
        if type(run[switch]) is not bool or first[side]["action"] != ("keep" if run[switch] else "sell"):
            return ""
    if before[switch] == after[switch]:
        return ""
    # A blocked exit can postpone both sides. A later limit-up does not answer
    # the question about the scheduled exit. Count simulation sessions, not weekdays.
    entry = days.index(first["signal_date"]) + 1
    scheduled = entry + before["hold_days"]
    if days.index(first["date"]) != scheduled:
        if scheduled < len(days):
            limits.append(f"原定到期日为 {days[scheduled]}，操作在其他日期分歧，无法检验到期当天涨停的假设。")
        return ""
    limits.append(f"仅切换涨停续持，输入和候选一致。{days[entry]} 开盘买入相同，双方各平仓一笔。不能推断长期表现。")
    held, sold = (a, b) if before[switch] else (b, a)
    kept, due = held["metrics"]["final_equity"], sold["metrics"]["final_equity"]
    balances = f"期末权益 · 续持组 {kept:,.2f} 元，到期退出组 {due:,.2f} 元，续持减到期 {kept-due:+,.2f} 元。"
    if kept < due:
        return balances + "单笔模拟反例。续持组期末权益较低，推翻了“到期当天涨停，续持每笔都能保住到期退出收益”的说法。"
    return balances + "一笔不能证明每次都能保住收益。"


def _evidence(run):
    counts = run["evidence"]["counts"]
    return f"支持 {counts['supported']} 日、近似重建 {counts['reconstructed']} 日、证据不足 {counts['insufficient']} 日"


def review(before, after):
    """Account results and data changes remain separate from action evidence."""
    a, b = before["replay"], after["replay"]
    x, y = a["days"], b["days"]
    common = sorted(x.keys() & y.keys())
    inputs = next((d for d in common if x[d][:3] != y[d][:3]), None)
    candidates = next((d for d in common if x[d][3] != y[d][3]), None)
    limits, questions = [], []
    result = dict(input_date=inputs, candidate_date=candidates, process="checked", decision=None, account=None, finding="",
                  evidence=f"选股依据 · 基准{_evidence(before)}。对照{_evidence(after)}。",
                  limits=limits, questions=questions)
    if before["evidence"]["grade"] != "supported" or after["evidence"]["grade"] != "supported":
        limits.append("选股依据含近似重建或缺证日，仅供核对模拟记录。")
    if any(r["entry_mode"] == "signal_close" for r in (before, after)):
        limits.append("信号日收盘买入仅作事后对照。")
    if any(r["exit_mode"] == "close" for r in (before, after)):
        limits.append("收盘退出按日终结果模拟，未验证收盘价成交。")
    if (x.keys() != y.keys() or before["start_date"] != after["start_date"]
            or before["end_date"] != after["end_date"]):
        result["process"] = "unaligned"
        result["status"] = "区间或模拟日期不一致。只标共同日期的输入与候选差异，不配对操作或计算收益差。"
        questions.append("固定相同起止日后，两边实际参与模拟的日期能否对齐？")
        return result

    left, right = (r["metrics"]["total_return_pct"] for r in (a, b))
    result["account"] = (f"模拟账户累计收益 · 基准 {left:+.2f}% → 对照 {right:+.2f}%"
                         f"（对照减基准 {right-left:+.2f} 个百分点）")
    if a["buys"] != 1 or b["buys"] != 1:
        limits.append(f"账户范围 · 基准买入 {a['buys']} 笔、平仓 {a['metrics']['trade_count']} 笔，"
                      f"对照买入 {b['buys']} 笔、平仓 {b['metrics']['trade_count']} 笔。")
    if a["open_positions"] or b["open_positions"]:
        limits.append(f"期末持仓 · 基准 {a['open_positions']} 只、对照 {b['open_positions']} 只。账户含估值，尚未全部平仓。")
        questions.append("延长到模拟退出后，结果与期末估值相差多少？")
    if a["version"] != 3 or b["version"] != 3:
        result["process"] = "missing"
        result["status"] = "旧档缺少模拟过程，无法定位首次操作分歧。"
        return result
    try:
        first = _first_action(before, after)
    except EVENT_ERRORS:
        result["process"] = "invalid"
        result["status"] = "模拟过程校验失败或信号无法唯一对应，无法定位操作分歧。"
        return result
    result["decision"] = first
    if first:
        result["status"] = "首次操作分歧"
        limits.append("参考价未计滑点。账户结果按配置计入滑点和费用，不能直接用参考价还原净盈亏。")
        if first["before"]["later"] or first["after"]["later"]:
            limits.append("后续仅列各类操作首次记录，略去未到期判断和每日估值。逐日经过请查模拟过程。")
        result["finding"] = _holding_case(before, after, first, common, limits)
        if result["finding"]:
            questions.append("在事先选定的其他样本里，续持多赚的部分能否覆盖回落损失？有多少次退出受阻或仍未平仓？")
        else:
            limits.append("账户差额不能归给这一笔。操作先后不能证明因果。")
            if any(first[side]["action"] is None for side in ("before", "after")):
                limits.append("单边缺记录不能推断为跳过或拒绝。")
            if not questions:
                questions.append("固定输入和其他设置，只改变一项条件，还能观察到这处分歧吗？")
    else:
        result["status"] = ("两边都没有执行范围内的候选或持仓事件。" if not a["events"]["count"] and not b["events"]["count"]
                            else "未发现操作类型分歧。价格、数量、理由与排序另核。")
        if inputs or candidates or any(x[d][4:] != y[d][4:] for d in common):
            questions.append("变化是否只涉及候选、成交条件或估值，而未改变操作类型？")
    return result
