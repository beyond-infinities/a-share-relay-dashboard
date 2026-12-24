"""Two public Federal Reserve sources. Called only by an explicit refresh."""
from __future__ import annotations

from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
from xml.etree import ElementTree

from bs4 import BeautifulSoup
import requests
from requests.adapters import HTTPAdapter

CALENDAR = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
NEWS = "https://www.federalreserve.gov/feeds/press_monetary.xml"
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def _fetch(url):
    if url not in (CALENDAR, NEWS):
        raise ValueError
    # No session cookies, proxy credentials, redirects, retries or arbitrary source URLs.
    with requests.Session() as client:
        client.trust_env = False
        client.mount("https://", HTTPAdapter(max_retries=0))
        with client.get(url, stream=True, allow_redirects=False, timeout=(4, 8)) as response:
            if response.status_code != 200:
                raise ValueError("response")
            data = bytearray()
            for part in response.iter_content(16384):
                if len(data) + len(part) > 1024 * 1024:
                    raise ValueError("too large")
                data.extend(part)
            return bytes(data).decode("utf-8-sig")


def meetings(text, today):
    html = BeautifulSoup(text, "html.parser")
    rows = {}
    year = None
    current_year = False
    for node in html.select(".panel-heading, .fomc-meeting"):
        if "panel-heading" in node["class"]:
            match = re.fullmatch(r"(\d{4}) FOMC Meetings", node.get_text(" ", strip=True))
            year = int(match[1]) if match else None
            continue
        if year is None or not today.year <= year <= today.year + 1:
            continue
        m, d = node.select_one(".fomc-meeting__month"), node.select_one(".fomc-meeting__date")
        if not m or not d:
            raise ValueError
        days = d.get_text(" ", strip=True).rstrip("*").strip()
        if "(notation vote)" in days:
            continue
        if not re.fullmatch(r"[0-9]{1,2}(-[0-9]{1,2})?", days):
            raise ValueError
        labels = m.get_text(strip=True).lower().split("/")
        months = [MONTHS.index(label.strip()[:3]) + 1 for label in labels]
        start = date(year, months[0], int(days.split("-")[0]))
        end = date(year, months[-1], int(days.split("-")[-1]))
        if (end - start).days not in (0, 1):
            raise ValueError
        current_year |= year == today.year
        if end >= today:
            rows[start] = dict(start=start.isoformat(), end=end.isoformat(),
                               title="美联储 FOMC 议息会议", link=CALENDAR)
    if not current_year or not rows:
        raise ValueError("incomplete")
    return [rows[k] for k in sorted(rows)]


def announcements(text):
    if re.search(r"<!DOCTYPE|<!ENTITY", text, re.I):
        raise ValueError
    root = ElementTree.fromstring(text)
    rows = {}
    for node in root.findall("./channel/item"):
        link = (node.findtext("link") or "").strip()
        url = urlsplit(link)
        title = " ".join((node.findtext("title") or "").split())
        when = parsedate_to_datetime((node.findtext("pubDate") or "").strip())
        if (not title or len(title) > 600 or not when.tzinfo or url.scheme != "https"
                or url.netloc != "www.federalreserve.gov" or url.query or url.fragment
                or not re.fullmatch(r"/newsevents/pressreleases/[A-Za-z0-9_-]+\.htm", url.path)):
            raise ValueError
        rows[link] = dict(at=when.astimezone(timezone.utc).isoformat(), title=title, link=link)
    if not rows:
        raise ValueError
    return sorted(rows.values(), key=lambda r: r["at"], reverse=True)[:20]


def refresh(now):
    eastern_day = now.astimezone(ZoneInfo("America/New_York")).date()
    result = {"checked": now.isoformat(), "easternDay": eastern_day.isoformat()}
    for key, url in (("meetings", CALENDAR), ("news", NEWS)):
        try:
            raw = _fetch(url)
            items = meetings(raw, eastern_day) if key == "meetings" else announcements(raw)
            result[key] = dict(state="ready", items=items)
        except (requests.RequestException, OSError, ValueError, TypeError, OverflowError, IndexError,
                ElementTree.ParseError, RecursionError):
            result[key] = dict(state="pending", items=[])
    return result
