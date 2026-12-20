"""Private context stays independent of the local execution ledger."""
import json
import pytest

from src.experience_workspace import Workspace, WorkspaceError
from src.position_evidence import read_evidence


ID = dict(date="20240105", account="模拟", currency="CNY")
PLAN = dict(**ID, version="初版", at="09:10:00", source="当时计划", reason="假设", target=40, cap=50)
DECISION = dict(**ID, at="10:30:00", code="600001", role="原仓", reason="依据", intent="待核",
                thesis="判断甲", invalidation="反证")


def _book(**changes):
    return dict(**ID, version=1, as_of="15:00:00", plans=[PLAN], decisions=[DECISION]) | changes


def _read(book):
    return read_evidence({"date": ID["date"], "text": json.dumps(book)})


def test_plan_revision_is_bound_to_account_and_observation_time():
    assert "trade-position-evidence" in Workspace.posts - Workspace.writes
    new = PLAN | dict(at="14:00:00", version="新版", target=30)
    recalled = PLAN | dict(at="13:00:00", version="回忆", source="事后回忆")
    suggested = PLAN | dict(at="12:00:00", version="建议", source="模型建议")
    book = _book(plans=[new, recalled, suggested, PLAN])
    row = _read(book | dict(as_of="14:00:00"))
    assert row["effective"]["version"] == "初版" and len(row["plans"]) == 4
    assert _read(book)["effective"]["version"] == "新版"
    assert _read(book | dict(as_of="10:00:00"))["decisions"] == []
    assert _read(_book(plans=[recalled, suggested]))["effective"] is None


@pytest.mark.parametrize("change", [dict(account="另户"), dict(currency="USD"), dict(date="20240104"),
                                    dict(at="25:59:00"), dict(target=True), dict(target=60)])
def test_plan_conflicts_do_not_produce_percentages(change):
    with pytest.raises(WorkspaceError):
        _read(_book(plans=[PLAN | change]))


def test_reject_ambiguous_context_and_unscoped_decisions():
    for book in (_book(plans=[PLAN, PLAN]), _book(decisions=[DECISION | dict(account="乙")])):
        with pytest.raises(WorkspaceError):
            _read(book)
    with pytest.raises(WorkspaceError):
        read_evidence({"date": ID["date"], "text": '{"date":"a","date":"b"}'})
