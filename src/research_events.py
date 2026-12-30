"""Decision observations from the simulator. No quote lookups or execution rules here."""
from __future__ import annotations

import base64
from collections import Counter
import json
import zlib

import pandas as pd


PHASES = {"open": "开盘", "close": "收盘模拟", "signal": "盘后", "retro": "收盘价对照",
          "mark": "日终估值", "end": "区间结束"}
ACTIONS = {"selected": "进入候选", "buy": "模拟买入", "sell": "模拟卖出",
           "skip": "计入跳过", "unused": "未执行", "hold": "未到期",
           "keep": "涨停续持", "blocked": "退出受阻", "value": "持仓估值",
           "pending": "等待开盘", "unclosed": "期末持仓"}
PAGE_SIZE = 80
EVENT_ERRORS = (KeyError, ValueError, TypeError, RecursionError, zlib.error)
_BLOCK = 512
_BLOCK_BYTES = 4 * 1024 * 1024


def candidate_reason(row):
    """A missing optional explanation must not affect an order or its log."""
    value = row.get("reason")
    if isinstance(value, str):
        return value
    return "" if pd.api.types.is_scalar(value) and pd.isna(value) else str(value or "")


def unavailable(bar):
    if not bar:
        return "缺少当日行情"
    return "停牌" if bar.get("tradestatus") == 0 else "交易状态不可核"


class DecisionLog:
    """Keep the actual evaluation order, including multiple events for one signal."""
    def __init__(self, enabled):
        self.enabled = enabled
        self.day = ""
        self.rows = []

    def add(self, phase, subject, action, detail):
        if self.enabled:
            signal = self.day if phase in ("signal", "retro") else subject["signal_date"]
            self.rows.append((self.day, phase, str(subject["code"]), signal, action, detail))

    def shortlist(self, candidates):
        if self.enabled:
            for rank, row in enumerate(candidates, 1):
                reason = candidate_reason(row)
                if len(reason) > 512:
                    reason = reason[:512] + "…（理由已截短）"
                self.add("signal", {"code": row["code"]}, "selected", f"第 {rank} 名 · {reason}" if reason else f"第 {rank} 名")

    def full(self, phase, remaining):
        if self.enabled:
            for subject in remaining:
                self.add(phase, subject, "unused", "仓位已满，未尝试买入")

    def fill(self, phase, subject, side, reference, shares, fee):
        if self.enabled:
            prefix = "到期执行，" if side == "sell" else ""
            self.add(phase, subject, side, f"{prefix}参考价 {reference:g} 元，{shares} 股，费用 {fee:.2f} 元")

    def finish(self, pending, positions):
        if self.enabled:
            for sig in pending:
                self.add("end", sig, "pending", "信号尚未到下一次开盘")
            for pos in positions:
                self.add("end", pos, "unclosed", f"仍持有 {pos['shares']} 股，计入期末估值")

    def pack(self):
        # Keep catalogs small. Only the requested report needs to inflate the detail.
        payload = []
        for start in range(0, len(self.rows), _BLOCK):
            raw = json.dumps(self.rows[start:start + _BLOCK], ensure_ascii=False, separators=(",", ":")).encode()
            payload.append(base64.b64encode(zlib.compress(raw, 1)).decode("ascii"))
        return dict(count=len(self.rows), payload=payload)


def valid_header(trace):
    if trace["version"] != 3:
        return "events" not in trace
    events = trace["events"]
    return (isinstance(events, dict) and events.keys() == {"count", "payload"}
            and type(events["count"]) is int and events["count"] >= 0
            and isinstance(events["payload"], list)
            and len(events["payload"]) == (events["count"] + _BLOCK - 1) // _BLOCK
            and all(isinstance(part, str) and part for part in events["payload"]))


def valid_filter(code, day):
    from src.review_report import _valid_date

    return (isinstance(code, str) and (not code or len(code) == 6 and code.isascii() and code.isdigit())
            and isinstance(day, str) and (not day or _valid_date(day)))


def iter_events(trace):
    """Consumers must drain the generator before publishing even the first page."""
    if not valid_header(trace):
        raise ValueError
    events = trace["events"]
    counts = Counter()
    previous = ""
    for index, part in enumerate(events["payload"]):
        decoder = zlib.decompressobj()
        raw = decoder.decompress(base64.b64decode(part, validate=True), _BLOCK_BYTES)
        if not decoder.eof or decoder.unused_data:
            raise ValueError
        block = json.loads(raw)
        if not isinstance(block, list) or len(block) != min(_BLOCK, events["count"] - index * _BLOCK):
            raise ValueError
        for row in block:
            if not isinstance(row, list) or len(row) != 6 or not all(isinstance(v, str) for v in row):
                raise ValueError
            day, phase, code, signal, action, detail = row
            if (not code or not detail or phase not in PHASES or action not in ACTIONS
                    or day not in trace["days"] or signal not in trace["days"] or signal > day or day < previous):
                raise ValueError
            counts[action] += 1
            previous = day
            yield row
    if (counts["buy"] != trace["buys"] or counts["sell"] != trace["metrics"]["trade_count"]
            or counts["skip"] != trace["skipped"] or counts["unclosed"] != trace["open_positions"]
            or counts["selected"] != counts["buy"] + counts["skip"] + counts["unused"] + counts["pending"]):
        raise ValueError


def unpack(trace, *, code="", day="", offset=None):
    """Without an offset return complete rows for offline checks. UI reads retain one page only."""
    if not trace or trace["version"] != 3:
        return None
    try:
        if offset is None:
            return list(iter_events(trace))
        total = 0
        items = []
        for d, phase, stock, signal, action, detail in iter_events(trace):
            if (code and stock != code) or (day and d != day):
                continue
            if offset <= total < offset + PAGE_SIZE:
                items.append(dict(date=d, phase=PHASES[phase], code=stock, signal_date=signal,
                                  action=ACTIONS[action], detail=detail))
            total += 1
        return dict(total=total, offset=offset, size=PAGE_SIZE, rows=items)
    except EVENT_ERRORS:
        return None
