"""D16d comparison must leave the legacy result and previous stage intact."""

import pandas as pd

from src.experience_readonly import build_cycle_observation, snapshot_cycle, load_cycle_observation_readonly
from src.history_store import init_history_db, get_history_connection


def _row(day, score, phase, **changes):
    return dict(trade_date=day, emotion_score=score, emotion_phase=phase, total_amount=100,
                max_height=3, lianban_count=2, dt_count=5, zb_rate=22,
                prev_lb_avg_pct=1, prev_lb_win_rate=50, prev_lb_count=2) | changes


def _observe(rows, themes=(), topics=(), pool=()):
    day = rows[-1]["trade_date"]
    return snapshot_cycle(dict(summary=rows[-1], cycle_history=pd.DataFrame(rows[:-1]),
                               prior_topics=pd.DataFrame(topics), prev_zt_pool=pd.DataFrame(pool) if pool else None),
                          day, list(themes))


def test_cross_band_and_immediate_risk_with_old_model_unchanged():
    rows = [_row("20240105", 65, "主升发酵期"), _row("20240108", 81, "高潮过热期", total_amount=120)]
    observation = _observe(rows)
    axes = observation["axes"]
    assert axes["feedback"]["strong_days"] == 2
    assert axes["environment"]["amount_change"] == 20
    assert axes["environment"]["advances"] is None
    assert observation["cycles"]["market"]["phase"] == build_cycle_observation(rows, "20240108")["cycles"]["market"]["phase"]
    rows.append(_row("20240109", 33, "弱修复 / 试错期", dt_count=60))
    axes = _observe(rows)["axes"]
    assert axes["background"] == "主升"
    assert axes["feedback"]["change"] == "走弱 · 修复未证实"
    assert "跌停 60家" in axes["feedback"]["risks"]


def test_recovery_needs_positive_premium_and_contiguous_session():
    rows = [_row("20240104", 20, "冰点期"), _row("20240105", 15, "冰点期"),
            _row("20240108", 33, "弱修复 / 试错期")]
    axes = _observe(rows)["axes"]
    assert axes["background"] == "主跌"
    assert axes["feedback"]["change"] == "修复观察"
    rows[-1]["prev_lb_avg_pct"] = -1
    assert _observe(rows)["axes"]["feedback"]["change"] == "分数回升 · 修复待核"
    rows[-1]["trade_date"] = "20240109"
    assert _observe(rows)["axes"]["feedback"]["delta"] is None
    assert _observe(rows)["axes"]["background"] is None


def test_topic_overlap_missing_late_and_future_are_separate():
    day = "20240108"
    rows = [_row("20240105", 70, "主升发酵期"), _row(day, 45, "震荡分歧期")]
    themes = [dict(trade_date=day, concept_name="甲", stage="持续"),
              dict(trade_date=day, concept_name="乙", stage="启动"),
              dict(trade_date="20240109", concept_name="丙", stage="启动")]
    base = dict(trade_date="20240105", topic="甲", source_status="available",
                evidence_time="2024-01-05 15:30:00", updated_at="2024-01-05 15:31:00")
    topics = [base | dict(code="1"), base | dict(code="2"), base | dict(code="2", topic="乙"),
              base | dict(code="3", evidence_time="2024-01-09 12:00:00"),
              base | dict(code="4", source_status="post_close"), base | dict(code="5", topic="乙"),
              base | dict(code="6", updated_at="2024-01-08 08:30:00"), base | dict(code="7", updated_at=None),
              base | dict(code="8", evidence_time="2024-01-05"), base | dict(code="9", updated_at="2024-01-05")]
    pool = [dict(trade_date=day, code=str(i), pct_chg=-1 if i < 5 else 3,
                 yesterday_lianban=2, today_promoted=0) for i in range(1, 10)]
    axes = _observe(rows, themes, topics, pool)["axes"]
    assert len(axes["themes"]["stages"]) == 2
    groups = {r["scope"]: r for r in axes["themes"]["outcomes"]}
    assert groups["老方向"]["front_negative"] == 1
    assert groups["新候选"]["negative"] == 0
    assert groups["重叠"]["total"] == 1 and groups["缺归因"]["total"] == 6
    assert axes["background"] == "主升" and "走弱" in axes["feedback"]["change"]


def test_history_fallback_does_not_establish_recovery(tmp_path):
    path = tmp_path / "history.duckdb"
    init_history_db(path)
    with get_history_connection(path) as conn:
        conn.execute("""
            INSERT INTO hist_market_daily(trade_date, emotion_score, emotion_phase, prev_lb_avg_pct, promo_lb_rate)
            VALUES ('20240105', 20, '冰点期', 0, 0), ('20240108', 33, '弱修复 / 试错期', 4, NULL)
        """)
    result = load_cycle_observation_readonly("20240108", path)
    assert result["rows"][-1]["emotion_score"] == 33
    assert result["axes"]["feedback"]["premium"] is None
    assert result["axes"]["feedback"]["change"] == "分数回升 · 修复待核"
