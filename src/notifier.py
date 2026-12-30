"""Optional Webhook notification helper for EOD Probe signals (Feishu / WeCom / DingTalk / Generic)."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

import pandas as pd
import requests


def format_probe_markdown(
    trade_date: str,
    strategy_title: str,
    market_row: dict[str, Any],
    signals_df: pd.DataFrame,
) -> str:
    """Format EOD probe candidate signals into a concise Markdown message."""
    td_fmt = f"{trade_date[:4]}-{trade_date[4:6]}-{trade_date[6:]}" if len(trade_date) == 8 else trade_date
    emo = market_row.get("emotion_score", 0.0)
    phase = market_row.get("emotion_phase", "")
    lines = [
        f"**{td_fmt} 盘后策略探测 · {strategy_title}**",
        str(market_row.get("research_basis") or "盘后模型重建，历史可得性待核。"),
        f"大盘情绪: {phase}（评分 {emo:.1f}） | 命中候选: {len(signals_df)} 只",
        "",
    ]
    if signals_df.empty:
        lines.append("- 今日未触发符合条件的候选标的。")
    else:
        for idx, r in signals_df.head(10).iterrows():
            lines.append(
                f"{idx + 1}. `{r['code']}` **{r['name']}** | 评分 {float(r['score']):.1f} | {r['reason']}"
            )
    return "\n".join(lines)


def build_webhook_payload(webhook_url: str, title: str, markdown_body: str) -> dict[str, Any]:
    """Build channel-appropriate JSON payload based on webhook URL domain."""
    lower = webhook_url.lower()
    if "open.feishu.cn" in lower or "open.larksuite.com" in lower:
        return {
            "msg_type": "interactive",
            "card": {
                "header": {"title": {"tag": "plain_text", "content": title}},
                "elements": [{"tag": "markdown", "content": markdown_body}],
            },
        }
    if "qyapi.weixin.qq.com" in lower:
        return {
            "msgtype": "markdown",
            "markdown": {"content": markdown_body},
        }
    if "oapi.dingtalk.com" in lower:
        return {
            "msgtype": "markdown",
            "markdown": {"title": title, "text": markdown_body},
        }
    return {"title": title, "content": markdown_body}


def send_webhook_notification(
    webhook_url: str,
    title: str,
    markdown_body: str,
    timeout: int = 10,
) -> tuple[bool, str]:
    """POST formatted Markdown alert to a configured Webhook URL."""
    url = (webhook_url or "").strip()
    if not url:
        return False, "请先填写 Webhook URL"
    payload = build_webhook_payload(url, title, markdown_body)
    try:
        resp = requests.post(url, json=payload, timeout=timeout, allow_redirects=False)
        if 200 <= resp.status_code < 300:
            host = urlsplit(url).hostname
            known = host in {"open.feishu.cn", "open.larksuite.com", "qyapi.weixin.qq.com", "oapi.dingtalk.com"}
            try:
                result = resp.json()
            except ValueError:
                result = None
            statuses = [result[k] for k in ("errcode", "code", "StatusCode")
                        if isinstance(result, dict) and k in result]
            if (known and not statuses) or any(str(code) != "0" for code in statuses):
                return False, "未收到机器人成功回执"
            return True, f"推送成功 (HTTP {resp.status_code})"
        return False, f"推送失败 (HTTP {resp.status_code})"
    except Exception:
        return False, "推送异常，未确认送达"
