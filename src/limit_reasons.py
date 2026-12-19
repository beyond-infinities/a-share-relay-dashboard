"""Verify dated public post-close stock cards. Never infer topics from commentary or F10."""

from __future__ import annotations

from datetime import datetime
import json
import re

from bs4 import BeautifulSoup
import pandas as pd
import requests


def review_url(day: str) -> str:
    if not re.fullmatch(r"[0-9]{8}", day):
        raise ValueError("invalid trade date")
    datetime.strptime(day, "%Y%m%d")
    return f"https://www.zhiguwang.cn/static/reviews/{day}.html"


def parse_review(html: str, day: str, pool: pd.DataFrame) -> dict[str, str]:
    """Only accept a unique card matching exchange code, name and exact first seal."""
    page = BeautifulSoup(html, "html.parser")
    meta = page.select_one('script[type="application/ld+json"]')
    if not meta:
        return {}
    dataset = json.loads(meta.get_text())
    if (not isinstance(dataset, dict) or dataset.get("@type") != "Dataset"
            or dataset.get("datePublished") != datetime.strptime(day, "%Y%m%d").date().isoformat()
            or dataset.get("url") != f"https://zhiguwang.cn/review/{day}"):
        return {}
    expected = {str(row["code"]): (row["name"], row["first_seal_time"]) for row in pool.to_dict("records")
                if row.get("trade_date", day) == day and not str(row.get("daily_attribution") or "").strip()}
    matches: dict[str, str] = {}
    seen = set()
    for card in page.select("div.stock"):
        code, name, reason, detail = (card.select_one(s) for s in
                                      (".stock-h .scode", ".stock-h .sname", ".sreason", ".smeta"))
        if not code:
            continue
        symbol = code.get_text(strip=True)
        if symbol in seen:
            matches.pop(symbol, None)
            continue
        seen.add(symbol)
        if not name or not reason or not detail or not re.fullmatch(r"[0-9]{6}", symbol):
            continue
        seal = re.search(r"首封\s+([0-2]\d:[0-5]\d:[0-5]\d)\b", detail.get_text())
        if not seal or expected.get(symbol) != (name.get_text(strip=True), seal[1]):
            continue
        text = reason.get_text(strip=True)
        if text not in {"", "-", "—", "暂无", "无", "未知", "待核"} and len(text) <= 200:
            matches[symbol] = text
    return matches


def fetch_review(day: str, pool: pd.DataFrame, *, bypass_proxy: bool) -> dict[str, str]:
    """One optional request per missing day, only during an authorized sync."""
    with requests.Session() as session:
        session.trust_env = not bypass_proxy
        response = session.get(review_url(day), timeout=(3, 6), allow_redirects=False)
        if response.status_code != 200:
            return {}
        return parse_review(response.content.decode("utf-8"), day, pool)


def review_records(day: str, pool: pd.DataFrame) -> list[dict]:
    records = []
    for row in pool.to_dict("records"):
        raw = row.get("post_close_reason")
        if not isinstance(raw, str) or row.get("trade_date", day) != day or row.get("daily_attribution"):
            continue
        for topic in dict.fromkeys(part.strip() for part in re.split(r"[+＋、]", raw) if part.strip()):
            records.append({
                "trade_date": day, "code": row["code"], "topic": topic, "raw_reason": raw,
                "source_name": "智股网 · 盘后复盘", "source_ref": review_url(day),
                "source_time": f"{day} 盘后", "source_status": "post_close",
                "limit_up_time": row["first_seal_time"],
            })
    return records
