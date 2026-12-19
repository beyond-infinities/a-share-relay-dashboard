"""Session-only normalization of screenshot evidence for trade review.

The caller supplies rows already visible in the conversation. This module never
stores image bytes, writes the trade ledger, or infers missing facts.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import math
import re
from typing import Any, Iterable, Mapping


_DATE_KEYS = ("trade_date", "date", "交易日", "日期")
_TIME_KEYS = ("event_time", "time", "时间")
_DECISION_KEYS = ("decision_time", "决策时间", "decision")
_KIND_KEYS = ("event_kind", "kind", "type", "image_type", "类型", "记录类型", "截图类型")
_CODE_KEYS = ("code", "代码", "证券代码", "股票代码")
_NAME_KEYS = ("name", "证券名称", "股票名称")
_SIDE_KEYS = ("side", "方向", "买卖")
_ORDER_QTY_KEYS = ("order_qty", "委托量", "委托数量", "quantity", "数量")
_FILLED_QTY_KEYS = ("filled_qty", "成交量", "成交数量", "filled_quantity")
_ORDER_ID_KEYS = ("order_id", "委托编号", "订单号")


@dataclass(frozen=True)
class ScreenshotEvent:
    trade_date: str
    event_time: str
    decision_time: str
    event_kind: str
    code: str
    name: str
    side: str
    order_qty: int | None
    filled_qty: int | None
    price: float | None
    order_id: str
    status: str
    source_refs: tuple[str, ...]
    note: str


@dataclass(frozen=True)
class ScreenshotReview:
    status: str
    by_date: tuple[tuple[str, tuple[ScreenshotEvent, ...]], ...]
    warnings: tuple[str, ...]
    source_count: int
    event_count: int

    @property
    def dates(self) -> tuple[str, ...]:
        return tuple(day for day, _ in self.by_date)


def _first(row: Mapping[str, Any], keys: Iterable[str], default: Any = None) -> Any:
    for key in keys:
        if key in row and row[key] not in (None, ""):
            return row[key]
    return default


def _date(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.strftime("%Y%m%d")
    text = str(value or "").strip().replace("-", "").replace("/", "")
    if not re.fullmatch(r"[0-9]{8}", text):
        return None
    try:
        datetime.strptime(text, "%Y%m%d")
    except ValueError:
        return None
    return text


def _time(value: Any) -> str | None:
    text = str(value or "").strip()
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9](?::[0-5][0-9])?", text):
        return None
    return text[:8]


def _number(value: Any, *, integer: bool = False) -> int | float | None:
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        number = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    if integer:
        if not number.is_integer():
            return None
        return int(number)
    return number


def _kind(value: Any) -> str:
    text = str(value or "").strip().lower()
    if any(word in text for word in ("撤", "cancel")):
        return "撤单"
    if any(word in text for word in ("未成交", "未成", "unfilled")):
        return "委托"
    if any(word in text for word in ("成交", "fill", "deal")):
        return "成交"
    if any(word in text for word in ("委托", "下单", "order", "entrust")):
        return "委托"
    return "未知"


def _expand_sources(sources: Iterable[Mapping[str, Any]]) -> list[tuple[str, Mapping[str, Any]]]:
    expanded: list[tuple[str, Mapping[str, Any]]] = []
    for number, source in enumerate(sources, 1):
        if not isinstance(source, Mapping):
            continue
        source_id = str(source.get("source_id") or source.get("来源") or f"screenshot-{number}")
        rows = source.get("rows")
        if isinstance(rows, list):
            for line_no, row in enumerate(rows, 1):
                if isinstance(row, Mapping):
                    entry = dict(row)
                    if not any(key in row for key in _KIND_KEYS):
                        entry["image_type"] = _first(source, _KIND_KEYS)
                    historical = any("历史" in str(item.get(key, "")) for item in (source, row) for key in _KIND_KEYS)
                    if not historical and not any(key in row for key in _DATE_KEYS):
                        entry["trade_date"] = _first(source, _DATE_KEYS)
                    expanded.append((f"{source_id}#L{line_no}", entry))
        else:
            expanded.append((source_id, source))
    return expanded


def analyze_screenshot_evidence(sources: Iterable[Mapping[str, Any]]) -> ScreenshotReview:
    """Normalize conversation-provided screenshot rows into a read-only timeline."""
    warnings: list[str] = []
    events: list[ScreenshotEvent] = []
    source_ids: set[str] = set()
    seen_line_refs: set[str] = set()
    seen_facts: dict[tuple[Any, ...], int] = {}
    expanded = _expand_sources(sources)
    if not expanded:
        return ScreenshotReview("empty", (), ("未提供截图逐行证据，不能推断没有成交。",), 0, 0)

    for ref, row in expanded:
        source_ids.add(ref.split("#", 1)[0])
        if ref in seen_line_refs:
            warnings.append(f"重复来源 {ref} 已忽略。")
            continue
        seen_line_refs.add(ref)
        trade_date = _date(_first(row, _DATE_KEYS))
        decision_time = _time(_first(row, _DECISION_KEYS)) or ""
        kind = _kind(_first(row, _KIND_KEYS))
        specific = {"成交": "成交时间", "委托": "委托时间", "撤单": "撤单时间"}.get(kind, "")
        event_time = _time(_first(row, (specific, *_TIME_KEYS)))
        code = str(_first(row, _CODE_KEYS, "") or "").strip()
        name = str(_first(row, _NAME_KEYS, "") or "").strip()
        side = str(_first(row, _SIDE_KEYS, "") or "").strip()
        order_qty = _number(_first(row, _ORDER_QTY_KEYS), integer=True)
        filled_qty = _number(_first(row, _FILLED_QTY_KEYS), integer=True)
        price = _number(_first(row, (("成交价" if kind == "成交" else "委托价"), "price", "价格")))
        fill_id = str(_first(row, ("fill_id", "成交编号", "成交序号"), ""))
        order_id = str(_first(row, _ORDER_ID_KEYS, "") or "").strip()
        notes: list[str] = []
        status = "confirmed"
        if not trade_date or not event_time:
            status = "pending"
            notes.append("交易日或事件时间模糊")
        if not re.fullmatch("[0-9]{6}", code) or not side:
            status = "pending"
            notes.append("代码或方向待核")
        if kind == "未知":
            status = "pending"
            notes.append("记录类型待核")
        if kind != "撤单" and not decision_time:
            status = "pending"
            notes.append("决策时间待核")
        if kind != "撤单" and order_qty is None and filled_qty is None:
            status = "pending"
            notes.append("数量待核")
        if kind == "成交" and (not filled_qty or not price):
            notes.append("成交数量或价格待核")
            status = "pending"
        if order_qty is not None and filled_qty is not None and filled_qty > order_qty:
            status = "pending"
            notes.append("成交量超过委托量，待核")
        elif kind in {"委托", "成交"} and order_qty is not None and filled_qty is not None and 0 < filled_qty < order_qty:
            status = "partial"
            notes.append("部分成交")
        if kind == "撤单":
            notes.append("撤单不计为成交")
        fact_key = (trade_date, event_time, kind, code, side, order_qty, filled_qty, price, order_id, fill_id)
        refs = (ref,)
        if fact_key in seen_facts:
            prior = events[seen_facts[fact_key]]
            merged_refs = tuple(dict.fromkeys((*prior.source_refs, ref)))
            events[seen_facts[fact_key]] = ScreenshotEvent(
                prior.trade_date, prior.event_time, prior.decision_time, prior.event_kind,
                prior.code, prior.name, prior.side, prior.order_qty, prior.filled_qty,
                prior.price, prior.order_id, "duplicate", merged_refs,
                (prior.note + "；重复截图来源，未重复计数").strip("；"),
            )
            warnings.append(f"重复截图证据 {ref} 与已有行相同，未重复计数。")
            continue
        seen_facts[fact_key] = len(events)
        events.append(ScreenshotEvent(
            trade_date or "待核", event_time or "待核", decision_time, kind, code, name, side,
            order_qty, filled_qty, price, order_id, status, refs, "；".join(notes),
        ))

    grouped: dict[str, list[ScreenshotEvent]] = {}
    for event in events:
        grouped.setdefault(event.trade_date, []).append(event)
    ordered = tuple(
        (day, tuple(sorted(items, key=lambda item: (item.event_time == "待核", item.event_time, item.source_refs))))
        for day, items in sorted(grouped.items())
    )
    if any(event.status in {"pending", "duplicate", "partial"} for event in events):
        warnings.append("存在模糊、重复或部分成交证据，保留待核状态。")
    status = "ready" if events and not any(event.status in {"pending", "duplicate", "partial"} for event in events) else "pending"
    return ScreenshotReview(status, ordered, tuple(dict.fromkeys(warnings)), len(source_ids), len(events))


def format_screenshot_timeline(review: ScreenshotReview) -> str:
    """Return a concise, source-preserving text block for the current discussion."""
    if review.status == "empty":
        return "截图证据为空，不能推断没有成交。"
    lines = [f"截图证据整理状态：{review.status}。共 {review.event_count} 行，来源 {review.source_count} 组。"]
    for day, events in review.by_date:
        lines.append(f"交易日 {day}")
        for event in events:
            qty = f"委托量={event.order_qty if event.order_qty is not None else '待核'}"
            filled = f"成交量={event.filled_qty if event.filled_qty is not None else '待核'}"
            decision = event.decision_time or "决策时间待核"
            note = f"；{event.note}" if event.note else ""
            lines.append(
                f"- {event.event_time} {event.event_kind} {event.code or '代码待核'} "
                f"{event.side or '方向待核'} {qty} {filled} 决策时间={decision} "
                f"状态={event.status} 来源={'、'.join(event.source_refs)}{note}"
            )
    lines.extend(f"- {warning}" for warning in review.warnings)
    return "\n".join(lines)
