"""Only synthetic events and stubbed network responses."""
from datetime import datetime, timezone

import pytest

from src import fed_events as fed
from src import event_calendar
from src.experience_workspace import Workspace, WorkspaceError
from tests.test_experience_handbook import cfg


HTML = """
<div class="panel-heading">2026 FOMC Meetings</div>
<div class="row fomc-meeting">
  <div class="fomc-meeting__month">Apr/May</div>
  <div class="fomc-meeting__date">30-1*</div>
</div>
<div class="panel-heading">2027 FOMC Meetings</div>
<div class="row fomc-meeting">
  <div class="fomc-meeting__month">January</div>
  <div class="fomc-meeting__date">12-13</div>
</div>
"""
RSS = """<rss><channel><item><title>Example FOMC notice</title>
<link>https://www.federalreserve.gov/newsevents/pressreleases/monetary20260318a.htm</link>
<pubDate>Wed, 18 Mar 2026 18:00:00 GMT</pubDate>
<description>&lt;img src="https://invalid.invalid"&gt;</description>
</item></channel></rss>"""
NOW = datetime(2026, 4, 1, 0, 20, tzinfo=timezone.utc)
REAL_FETCH = fed._fetch
EVENT = dict(op="add", title="合成事件", day="2026-04-02", note="本机标记")


@pytest.fixture
def api(cfg, monkeypatch):
    monkeypatch.setattr(fed, "_fetch", lambda *_: pytest.fail("unexpected network"))
    return Workspace(cfg.market_db_path, cfg.history_db_path, cfg)


def local(api, before=None, **kwargs):
    if before is None:
        return api.request("calendar", {})["data"]
    return api.request("calendar-save", dict(revision=before["revision"], **kwargs))["data"]


def test_local_calendar_stale_save_and_explicit_removal(api):
    empty = local(api)
    assert not empty["events"] and not (api.config.data_dir / "review_reports").exists()
    saved = local(api, empty, **EVENT)
    assert saved == local(api)
    with pytest.raises(WorkspaceError, match="changed"):
        local(api, empty, op="watch", watches=[], days=3)
    with pytest.raises(WorkspaceError, match="calendar_duplicate"):
        local(api, saved, **EVENT)
    watched = local(api, saved, op="watch", days=2, watches=[dict(term="事件", focus="本地关注")])
    assert watched["watches"][0]["focus"] == "本地关注" and watched["days"] == 2
    after = local(api, watched, op="remove", key=watched["events"][0]["key"])
    assert after["watches"] == watched["watches"] and after["events"] == []
    assert not api.market.exists() and not api.history.exists()


def test_invalid_save_corruption_and_failed_write(api, monkeypatch):
    saved = local(api, local(api), **EVENT)
    for bad in (EVENT | dict(day="2026-02-31"), EVENT | dict(title=""),
                dict(op="watch", days=True, watches=[]),
                dict(op="watch", days=3, watches=[dict(term=t, focus="测试") for t in ("USD", "usd")])):
        with pytest.raises(WorkspaceError):
            local(api, saved, **bad)
    assert local(api) == saved
    with monkeypatch.context() as temp:
        def fail(*_):
            raise OSError("private")
        temp.setattr(event_calendar, "write_json", fail)
        with pytest.raises(WorkspaceError, match="calendar_unverified"):
            local(api, saved, op="watch", watches=[], days=3)
    assert local(api) == saved
    path = api.config.data_dir / "review_reports" / event_calendar.FILENAME
    path.write_bytes(b"{")
    with pytest.raises(WorkspaceError, match="calendar_invalid"):
        local(api, saved, op="watch", watches=[], days=3)
    assert path.read_bytes() == b"{"


def test_fed_refresh_has_no_personal_parameters_and_never_follows_redirects(api, monkeypatch):
    saved = local(api, local(api), **EVENT)
    for args in ({}, {"fetch":1}, {"fetch":True,"term":"本机标记"}):
        with pytest.raises(WorkspaceError):
            api.request("calendar-fed", args)
    assert "calendar-fed" not in api.writes | api.reads
    calls = []
    class Response:
        status_code = 302
        def __enter__(self):
            return self
        def __exit__(self,*_):
            pass
    def get(session, url, **options):
        assert not session.trust_env and options == dict(allow_redirects=False, stream=True, timeout=(4, 8))
        assert not session.cookies
        calls.append(url)
        return Response()
    monkeypatch.setattr(fed, "_fetch", REAL_FETCH)
    monkeypatch.setattr(fed.requests.Session, "get", get)
    result = api.request("calendar-fed", {"fetch":True})["data"]
    assert calls == [fed.CALENDAR, fed.NEWS] and "本机标记" not in str(result)
    assert all(result[k]["state"] == "pending" for k in ("news", "meetings"))
    assert local(api) == saved


def test_meeting_month_range_release_time_and_partial_failure(monkeypatch):
    monkeypatch.setattr(fed, "_fetch", lambda url: HTML if url == fed.CALENDAR else RSS)
    result = fed.refresh(NOW)
    assert result["easternDay"] == "2026-03-31"
    assert [m["end"] for m in result["meetings"]["items"]] == ["2026-05-01", "2027-01-13"]
    assert result["news"]["items"][0]["at"] == "2026-03-18T18:00:00+00:00"
    assert "img" not in str(result)
    for bad in (RSS.replace("www.federalreserve.gov", "invalid.invalid"), "<!DOCTYPE test>"+RSS,
                RSS.replace("pubDate", "other"), "<broken>"):
        monkeypatch.setattr(fed, "_fetch", lambda url: HTML if url == fed.CALENDAR else bad)
        result = fed.refresh(NOW)
        assert result["news"]["state"] == "pending" and result["meetings"]["state"] == "ready"
    monkeypatch.setattr(fed, "_fetch", lambda url: "changed" if url == fed.CALENDAR else RSS)
    result = fed.refresh(NOW)
    assert result["meetings"]["state"] == "pending" and result["news"]["state"] == "ready"
