"""Unit tests for short-term relay analytics."""

import json
import pandas as pd

from src.analytics import (
    annotate_prev_zt_promotions,
    build_broken_high_boards,
    build_daily_summary,
    classify_board_shape,
    compute_emotion_score_and_phase,
    compute_tier_promotions,
    enrich_zt_pool,
    generate_daily_brief,
    prepare_prev_lianban_display,
)


def test_classify_board_shape():
    assert classify_board_shape("09:25:00", 0, 0.8) == "一字板"
    assert classify_board_shape("09:25:00", 1, 5.2) == "T字板"
    assert classify_board_shape("09:32:10", 0, 6.0) == "早盘秒板"
    assert classify_board_shape("10:15:00", 2, 12.0) == "烂板回封"
    assert classify_board_shape("10:15:00", 1, 12.0) == "分歧回封"
    assert classify_board_shape("14:42:00", 0, 8.0) == "尾盘偷袭"
    assert classify_board_shape("10:25:00", 0, 8.0) == "换手封板"


def test_promotions_and_summary_metrics():
    zt_df = pd.DataFrame(
        [
            {
                "code": "000001",
                "name": "龙一",
                "pct_chg": 10.0,
                "close_price": 11.0,
                "amount": 5e8,
                "float_mv": 50e8,
                "total_mv": 60e8,
                "turnover_rate": 10.0,
                "seal_amount": 2e8,
                "first_seal_time": "09:33:00",
                "last_seal_time": "09:33:00",
                "bomb_count": 0,
                "limit_stat": "4/4",
                "lianban_count": 4,
                "industry": "半导体",
            },
            {
                "code": "000002",
                "name": "二板A",
                "pct_chg": 10.0,
                "close_price": 8.8,
                "amount": 3e8,
                "float_mv": 30e8,
                "total_mv": 35e8,
                "turnover_rate": 8.0,
                "seal_amount": 1e8,
                "first_seal_time": "10:10:00",
                "last_seal_time": "10:10:00",
                "bomb_count": 1,
                "limit_stat": "2/2",
                "lianban_count": 2,
                "industry": "软件",
            },
            {
                "code": "000003",
                "name": "首板A",
                "pct_chg": 10.0,
                "close_price": 5.5,
                "amount": 2e8,
                "float_mv": 20e8,
                "total_mv": 25e8,
                "turnover_rate": 6.0,
                "seal_amount": 0.5e8,
                "first_seal_time": "13:05:00",
                "last_seal_time": "13:05:00",
                "bomb_count": 0,
                "limit_stat": "1/1",
                "lianban_count": 1,
                "industry": "软件",
            },
        ]
    )

    prev_zt_df = pd.DataFrame(
        [
            {"code": "000001", "name": "龙一", "pct_chg": 10.0, "yesterday_lianban": 3, "industry": "半导体", "amount": 5e8},
            {"code": "000002", "name": "二板A", "pct_chg": 10.0, "yesterday_lianban": 1, "industry": "软件", "amount": 3e8},
            {"code": "000004", "name": "掉队首板", "pct_chg": -3.0, "yesterday_lianban": 1, "industry": "医药", "amount": 2e8},
            {"code": "000005", "name": "核按钮高标", "pct_chg": -9.8, "yesterday_lianban": 4, "industry": "消费", "amount": 4e8},
        ]
    )

    zb_df = pd.DataFrame([{"code": "000099", "name": "炸板股"}])
    dt_df = pd.DataFrame([{"code": "000098", "name": "跌停股"}])

    annotated = annotate_prev_zt_promotions(prev_zt_df, zt_df)
    assert annotated.loc[annotated["code"] == "000001", "today_promoted"].iloc[0] == 1
    assert annotated.loc[annotated["code"] == "000005", "today_promoted"].iloc[0] == 0

    promos = compute_tier_promotions(annotated)
    tier1 = promos[promos["from_tier"] == 1].iloc[0]
    assert tier1["from_count"] == 2
    assert tier1["promoted_count"] == 1
    assert tier1["promotion_rate"] == 50.0
    assert json.loads(tier1["promoted_stocks_json"])[0]["code"] == "000002"

    tier3 = promos[promos["from_tier"] == 3].iloc[0]
    assert tier3["promotion_rate"] == 100.0

    summary = build_daily_summary(
        zt_df=zt_df,
        prev_zt_df=annotated,
        zb_df=zb_df,
        dt_df=dt_df,
        promotions_df=promos,
        index_info={"sh_index_close": 3300.0, "sh_index_pct": 0.5, "total_amount": 1.5e12},
    )
    assert summary["zt_count"] == 3
    assert summary["lianban_count"] == 2
    assert summary["max_height"] == 4
    assert summary["zb_rate"] == 25.0  # 1 / (3 + 1)
    assert summary["promo_1_to_2_rate"] == 50.0
    assert summary["promo_lb_rate"] == 50.0  # 1 out of 2 (codes 000001 and 000005)

    broken = build_broken_high_boards(annotated)
    assert len(broken) == 1
    assert broken.iloc[0]["code"] == "000005"

    enriched = enrich_zt_pool(zt_df)
    assert enriched.loc[enriched["code"] == "000001", "seal_ratio_pct"].iloc[0] == 4.0
    assert enriched.loc[enriched["code"] == "000001", "board_shape"].iloc[0] == "早盘秒板"


def test_emotion_score_freeze_and_hot():
    freeze_score, freeze_phase = compute_emotion_score_and_phase(
        {
            "max_height": 2,
            "zt_count": 18,
            "dt_count": 40,
            "zb_rate": 55.0,
            "prev_lb_avg_pct": -4.5,
            "promo_lb_rate": 5.0,
        }
    )
    assert freeze_score < 22
    assert "冰点" in freeze_phase

    hot_score, hot_phase = compute_emotion_score_and_phase(
        {
            "max_height": 8,
            "zt_count": 110,
            "dt_count": 0,
            "zb_rate": 10.0,
            "prev_lb_avg_pct": 6.5,
            "promo_lb_rate": 55.0,
        }
    )
    assert hot_score >= 78
    assert "高潮" in hot_phase


def test_prev_lianban_display_does_not_use_first_board_as_proxy():
    first_board = pd.DataFrame(
        {
            "yesterday_lianban": [1, 1],
            "pct_chg": [6.25, 6.25],
            "today_promoted": [0, 0],
        }
    )
    today = pd.DataFrame({"name": ["高标", "首板"], "lianban_count": [3, 1]})
    summary = build_daily_summary(today, first_board, pd.DataFrame(index=[0]), pd.DataFrame(), pd.DataFrame())
    assert summary["prev_lb_count"] == 0
    assert (summary["prev_lb_avg_pct"], summary["prev_lb_win_rate"]) == (6.25, 100.0)
    display = prepare_prev_lianban_display(summary, first_board)
    assert display["prev_lb_sample_status"] == "missing"
    assert display["prev_lb_avg_pct"] is None
    assert display["prev_lb_win_rate"] is None
    assert display["promo_lb_rate"] is None


def test_prev_lianban_display_keeps_valid_sample_values():
    summary = {"prev_lb_count": 2, "prev_lb_avg_pct": 1.5, "prev_lb_win_rate": 50.0, "promo_lb_rate": 50.0}
    valid = pd.DataFrame({"yesterday_lianban": [2, 3], "pct_chg": [2.0, -1.0], "today_promoted": [1, 0]})
    display = prepare_prev_lianban_display(summary, valid)
    assert display["prev_lb_sample_status"] == "ready"
    assert display["prev_lb_avg_pct"] == 1.5
    assert display["prev_lb_sample_count"] == 2


def test_prev_lianban_display_marks_unverifiable_input_pending():
    display = prepare_prev_lianban_display({"prev_lb_count": 2, "prev_lb_avg_pct": 1.5}, pd.DataFrame({"pct_chg": [1.0]}))
    assert display["prev_lb_sample_status"] == "pending"
    assert display["prev_lb_avg_pct"] is None


def test_prev_lianban_display_marks_missing_returns_pending():
    display = prepare_prev_lianban_display(
        {"prev_lb_count": 1, "prev_lb_avg_pct": 1.5},
        pd.DataFrame({"yesterday_lianban": [2], "pct_chg": [None]}),
    )
    assert display["prev_lb_sample_status"] == "pending"
    assert display["prev_lb_avg_pct"] is None


def test_prev_lianban_display_rejects_invalid_promotion_flag():
    display = prepare_prev_lianban_display(
        {"prev_lb_count": 1, "prev_lb_avg_pct": 1.5},
        pd.DataFrame(
            {
                "yesterday_lianban": [2],
                "pct_chg": [1.0],
                "today_promoted": [2],
            }
        ),
    )
    assert display["prev_lb_sample_status"] == "pending"
    assert display["prev_lb_avg_pct"] is None


def test_prev_lianban_display_rejects_nonfinite_return():
    display = prepare_prev_lianban_display(
        {"prev_lb_count": 1, "prev_lb_avg_pct": 1.5},
        pd.DataFrame(
            {
                "yesterday_lianban": [2],
                "pct_chg": [float("inf")],
                "today_promoted": [1],
            }
        ),
    )
    assert display["prev_lb_sample_status"] == "pending"


def test_build_broken_high_boards_without_amount_is_safe():
    broken = build_broken_high_boards(
        pd.DataFrame(
            {
                "yesterday_lianban": [3],
                "today_promoted": [0],
                "pct_chg": [-5.0],
            }
        )
    )
    assert broken.loc[0, "amount_yi"] is pd.NA


def test_daily_brief_marks_missing_yesterday_lianban_sample():
    brief = generate_daily_brief(
        "2026-12-19",
        {"trade_date": "20261219", "emotion_phase": "分歧", "emotion_score": 50, "zt_count": 2, "lianban_count": 1, "dt_count": 0, "zb_rate": 0, "zb_count": 0, "prev_lb_count": 0, "prev_lb_avg_pct": 6.25, "prev_lb_win_rate": 100},
        pd.DataFrame([{"name": "甲", "lianban_count": 1, "industry": "软件", "code": "600001"}]),
        pd.DataFrame([{"from_count": 2, "promoted_count": 2, "promotion_rate": 100.0, "avg_pct": 5.0, "tier_label": "昨日2板"}]),
        pd.DataFrame(),
    )
    assert "昨日连板样本 **待核**" in brief
    assert "昨日连板样本待核，未展示晋级表现" in brief


def test_daily_brief_uses_source_sample_status_when_summary_count_is_stale():
    brief = generate_daily_brief(
        "2026-12-19",
        {"trade_date": "20261219", "emotion_phase": "分歧", "emotion_score": 50, "zt_count": 2, "lianban_count": 1, "dt_count": 0, "zb_rate": 0, "zb_count": 0, "prev_lb_count": 2, "prev_lb_avg_pct": 6.25, "prev_lb_win_rate": 100},
        pd.DataFrame(), pd.DataFrame(), pd.DataFrame(),
        pd.DataFrame({"yesterday_lianban": [2], "pct_chg": [None]}),
    )
    assert "昨日连板样本 **待核**" in brief
