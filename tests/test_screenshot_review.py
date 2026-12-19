"""Synthetic, session-only screenshot evidence tests."""

from src.screenshot_review import analyze_screenshot_evidence, format_screenshot_timeline


def test_groups_by_trade_date_and_separates_order_fill_decision_times():
    review = analyze_screenshot_evidence(
        [
            {
                "source_id": "order-page-1",
                "image_type": "当日委托截图",
                "rows": [
                    {
                        "trade_date": "2026-12-10",
                        "event_time": "09:31:02",
                        "decision_time": "09:29",
                        "code": "000001",
                        "side": "买入",
                        "order_qty": 1000,
                        "filled_qty": 400,
                        "price": 10.2,
                        "order_id": "O1",
                    },
                    {
                        "trade_date": "2026-12-11",
                        "event_kind": "成交",
                        "event_time": "10:02",
                        "code": "000001",
                        "filled_qty": 600,
                        "price": 10.1,
                        "order_id": "O1",
                    },
                ],
            }
        ]
    )
    assert review.dates == ("20261210", "20261211")
    first = review.by_date[0][1][0]
    assert first.order_qty == 1000 and first.filled_qty == 400
    assert first.decision_time == "09:29" and first.status == "partial"
    second = review.by_date[1][1][0]
    assert second.event_kind == "成交" and second.filled_qty == 600 and second.status == "pending"
    assert "委托量" in format_screenshot_timeline(review)


def test_duplicate_cancel_and_ambiguous_rows_are_not_counted_as_new_fills():
    row = {
        "trade_date": "20261210",
        "event_kind": "成交",
        "event_time": "10:00",
        "code": "600000",
        "filled_qty": 100,
        "price": 8.0,
    }
    review = analyze_screenshot_evidence(
        [
            {"source_id": "a", "rows": [row, {**row, "source_id": "ignored"}]},
            {"source_id": "b", "rows": [{**row, "event_kind": "撤单", "event_time": "10:01"}]},
            {"source_id": "c", "rows": [{"trade_date": "20261210", "event_kind": "成交", "code": "600000"}]},
        ]
    )
    events = review.by_date[0][1]
    assert len(events) == 3
    assert any(event.status == "duplicate" for event in events)
    assert any(event.event_kind == "撤单" and "不计为成交" in event.note for event in events)
    assert review.status == "pending"
    assert any("重复" in warning for warning in review.warnings)


def test_empty_and_invalid_date_never_become_zero_trade_claim():
    empty = analyze_screenshot_evidence([])
    assert empty.status == "empty" and "不能推断没有成交" in format_screenshot_timeline(empty)
    invalid = analyze_screenshot_evidence(
        [{"source_id": "x", "rows": [{"trade_date": "20260230", "event_kind": "委托", "event_time": "99:00"}]}]
    )
    event = invalid.by_date[0][1][0]
    assert event.trade_date == "待核" and event.event_time == "待核" and invalid.status == "pending"


def test成交类部分数量_is_pending_without_inference():
    review = analyze_screenshot_evidence(
        [
            {
                "source_id": "fill-page",
                "rows": [
                    {
                        "trade_date": "20261210",
                        "event_kind": "成交",
                        "event_time": "10:00",
                        "decision_time": "09:58",
                        "code": "000001",
                        "order_qty": 1000,
                        "filled_qty": 400,
                    }
                ],
            }
        ]
    )
    event = review.by_date[0][1][0]
    assert event.status == "partial" and event.filled_qty == 400
