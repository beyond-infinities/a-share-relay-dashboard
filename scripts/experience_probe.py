"""Emit a synthetic read-only home and relay payload for the D16 pilot."""

from __future__ import annotations

import argparse
import json

import pandas as pd

from src.experience_readonly import build_home_relay_payload


def _fixture() -> dict:
    return {
        "summary": {
            "trade_date": "20261219",
            "zt_count": 4,
            "lianban_count": 3,
            "dt_count": 1,
            "zb_count": 2,
            "zb_rate": 33.3,
            "max_height": 3,
            "sh_index_close": 3311.2,
            "sh_index_pct": 0.82,
            "total_amount": 987654321000,
            "emotion_score": 68.0,
            "emotion_phase": "分歧",
            "synced_at": "2026-12-19T15:40:00+08:00",
            "notes": "private note must not cross the adapter",
        },
        "zt_pool": pd.DataFrame(
            [
                {"code": "600001", "name": "甲公司", "industry": "软件", "lianban_count": 3,
                 "amount": 180000000, "float_mv": 5000000000, "seal_amount": 90000000,
                 "first_seal_time": "09:35", "last_seal_time": "14:20", "bomb_count": 1,
                 "turnover_rate": 8.5, "limit_stat": "3/3", "_concept_list": ["人工智能"]},
                {"code": "000002", "name": "乙公司", "industry": "汽车", "lianban_count": 2,
                 "amount": 120000000, "float_mv": 4000000000, "seal_amount": 60000000,
                 "first_seal_time": "10:01", "last_seal_time": "13:10", "bomb_count": 0,
                 "turnover_rate": 5.0, "limit_stat": "2/2", "_concept_list": ["新能源"]},
                {"code": "300003", "name": "丙公司", "industry": "软件", "lianban_count": 1,
                 "amount": 60000000, "float_mv": 2000000000, "seal_amount": 30000000,
                 "first_seal_time": "09:48", "last_seal_time": "09:48", "bomb_count": 0,
                 "turnover_rate": 4.0, "limit_stat": "1/1", "_concept_list": ["人工智能"]},
            ]
        ),
        "daily_attribution": {
            "600001": ["算力扩散"],
        },
        "prev_zt_pool": pd.DataFrame(
            [{"code": "600009", "name": "丁公司", "industry": "软件", "yesterday_lianban": 2,
              "today_promoted": 0, "today_lianban": 0, "pct_chg": -4.2, "amount": 70000000}],
        ),
        "tier_promotions": pd.DataFrame(
            [{"tier_label": "昨日2板", "from_count": 2, "promoted_count": 1,
              "promotion_rate": 50.0, "avg_pct": 2.1, "win_rate": 50.0,
              "promoted_stocks": [{"code": "000002", "today_lianban": 2}]}]
        ),
        "zb_pool": pd.DataFrame([{"code": "000010", "name": "戊公司", "industry": "化工", "pct_chg": 3.2,
                                  "bomb_count": 2, "first_seal_time": "09:40", "limit_stat": "1/3"}]),
        "dt_pool": pd.DataFrame([{"code": "000011", "name": "己公司", "industry": "医药", "pct_chg": -10.0,
                                  "bomb_count": 0, "first_seal_time": "", "limit_stat": "1/1"}]),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", default="20261219")
    parser.add_argument("--min-lianban", type=int, default=2)
    parser.add_argument("--concept", default="")
    parser.add_argument("--show-first-board", action="store_true")
    args = parser.parse_args(argv)
    payload = build_home_relay_payload(
        _fixture(), args.date, min_lianban=args.min_lianban,
        concept=args.concept, show_first_board=args.show_first_board,
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
