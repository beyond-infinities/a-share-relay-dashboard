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


def test_history_does_not_inherit_date_or_confuse_times_and_distinct_fills():
    row = {"委托时间": "09:35", "成交时间": "10:01", "委托价": 10, "成交价": 9,
           "数量": 100, "成交数量": 100, "代码": "000001"}
    review = analyze_screenshot_evidence([{
        "image_type": "历史成交", "trade_date": "20261210",
        "rows": [{**row, "成交编号": i} for i in ("A", "B")] + [{**row, "类型": "未成交"}],
    }])
    assert review.dates == ("待核",)
    order, first, second = review.by_date[0][1]
    assert (order.event_kind, order.event_time, order.price) == ("委托", "09:35", 10)
    assert first.event_time == second.event_time == "10:01"
    assert first.price == 9


def test_different_codes_are_not_duplicates_and_cutoff_is_not_row_date():
    fill = {"类型": "历史成交", "成交时间": "10:01", "成交价": 9, "成交数量": 100}
    review = analyze_screenshot_evidence([{
        "trade_date": "20261210", "rows": [
            {**fill, "代码": "000001", "日期": "20261209"}, {**fill, "代码": "000002"},
            {**fill, "代码": "000003"},
        ],
    }])
    assert review.dates == ("20261209", "待核")
    assert {event.code for event in review.by_date[-1][1]} == {"000002", "000003"}
