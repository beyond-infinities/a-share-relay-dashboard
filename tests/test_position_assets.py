"""Long-only exposures from isolated, explicitly scoped statements."""
import json
import pytest

from src.experience_workspace import WorkspaceError
from src.position_evidence import read_evidence

ID = dict(date="20240105", account="模拟", currency="CNY")
PLAN = dict(**ID, version="早盘", at="09:10:00", source="当时计划", reason="示例", target=40, cap=50)
A = dict(code="600001", value=2500, groups=["甲", "甲", "乙"])
B = dict(code="000001", value=2000, groups=["甲"])
CLOSE = dict(**ID, at="15:00:00", kind="收盘", event_at=None, source="合成", scope="普通股票多头",
             complete=True, equity=10000, stock_value=4500, positions=[A, B])


def _evaluate(*rows, **changes):
    data = dict(**ID, version=1, plans=[PLAN], decisions=[], as_of="15:00:00", snapshots=list(rows)) | changes
    return read_evidence(dict(date=ID["date"], text=json.dumps(data)))["snapshots"]


def test_plan_is_not_a_ceiling_and_duplicate_group_is_counted_once():
    result = _evaluate(CLOSE)[0]
    m = result["metrics"]
    assert (m["actual"], m["target_delta"], m["cap_delta"], m["excess"], m["over_cap"]) == (45, 5, -5, 0, False)
    assert [s["pct"] for s in m["stocks"]] == [20, 25]
    groups = {g["label"]: g for g in m["groups"]}
    assert groups["甲"]["stock_pct"] == 100 and groups["甲"]["equity_pct"] == 45
    assert groups["乙"]["stock_pct"] == 55.56
    assert _evaluate(CLOSE, plans=[])[0]["metrics"]["over_cap"] is None
    zero = _evaluate(CLOSE | dict(stock_value=0, positions=[]))[0]["metrics"]
    assert zero["actual"] == 0 and zero["groups"] == []


def test_before_after_and_revised_plan_do_not_use_end_of_day_evidence():
    before = CLOSE | dict(at="10:29:59", kind="成交前", event_at="10:30:00", positions=[A], stock_value=2500)
    after = CLOSE | dict(at="10:30:01", kind="成交后", event_at="10:30:00")
    plans = [PLAN, PLAN | dict(version="调整", at="13:00:00", target=None, cap=35)]
    early = _evaluate(CLOSE, after, before, plans=plans, as_of="11:00:00")
    assert len(early) == 2 and early[1]["metrics"]["change"] == 20
    assert _evaluate(before, after, CLOSE, plans=plans, as_of="10:29:59") == []
    groups = {g["label"]: g for g in early[1]["metrics"]["groups"]}
    assert groups["甲"]["change"] == 20 and groups["乙"]["change"] == 0
    assert early[1]["metrics"]["cap_delta"] == -5
    end = _evaluate(before, after, CLOSE, plans=plans)[-1]["metrics"]
    assert end["excess"] == 10 and end["over_cap"] and end["target_delta"] is None


def test_partial_assignment_and_sub_basis_point_excess():
    partial = CLOSE | dict(positions=[A, B | {"groups": []}], equity=8999.99)
    row = _evaluate(partial)[0]["metrics"]
    assert row["over_cap"] and row["excess"] == 0 and row["unassigned"] == 1
    assert all(g["stock_pct"] == 55.56 for g in row["groups"])


@pytest.mark.parametrize("change", [dict(complete=False), dict(equity=None), dict(equity=0), dict(equity=-1), dict(equity=2000),
                                    dict(scope="含融资"), dict(stock_value=0), dict(positions=None)])
def test_missing_or_inconsistent_coverage_has_no_computed_weights(change):
    row = _evaluate(CLOSE | change)[0]
    assert row["metrics"] is None and row["plan"]["target"] == 40


@pytest.mark.parametrize("change", [dict(date="20240104"), dict(account="乙"), dict(currency="USD"),
                                    dict(positions=[A, A]), dict(at="14:00:00"), dict(equity=True),
                                    dict(complete=False, positions=[A, A]), dict(equity=None, positions=[A, A]),
                                    dict(equity=0, positions=[A, A]), dict(complete=False, stock_value=True),
                                    dict(complete=1), dict(stock_value=float("nan")),
                                    dict(kind="成交前", event_at="15:00:00"),
                                    dict(positions=[A | {"at": "10:00:00"}, B])])
def test_fail_closed_on_mismatch_or_conflicting_time(change):
    with pytest.raises(WorkspaceError):
        _evaluate(CLOSE | change)
    with pytest.raises(WorkspaceError):
        _evaluate(CLOSE, CLOSE)
