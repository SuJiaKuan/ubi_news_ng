"""Assemble Slack Block Kit messages and send them (batches when over the block limit)."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import requests

logger = logging.getLogger(__name__)

_TAIPEI_TZ = ZoneInfo("Asia/Taipei")

_MAX_BLOCKS_PER_MESSAGE = 50
_OVERVIEW_BLOCKS = 2  # section(overview line) + divider, only on the first message
_MAX_SECTION_TEXT_CHARS = 3000  # Slack's limit for one section's text

_MAX_RETRIES = 3
_BACKOFF_BASE_SECONDS = 2.0
_HTTP_TIMEOUT = 10.0


class SlackSendError(Exception):
    pass


@dataclass
class PushItem:
    title_zh: str
    url: str
    source_name: str
    published: datetime | None
    summary_zh: str


@dataclass
class PushGroup:
    """Items covering the same topic. A group of one renders exactly like a plain item."""

    topic_zh: str
    items: list[PushItem]


def singleton_groups(items: list[PushItem]) -> list[PushGroup]:
    """The ungrouped fallback: every item is its own group, in the original order."""
    return [PushGroup(topic_zh="", items=[item]) for item in items]


def _escape(text: str) -> str:
    """Escape the characters Slack treats as control characters in mrkdwn."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _format_date(published: datetime | None) -> str:
    if published is None:
        return "日期不明"
    return published.astimezone(_TAIPEI_TZ).strftime("%Y-%m-%d")


def _build_item_blocks(item: PushItem) -> list[dict[str, Any]]:
    date_str = _format_date(item.published)
    return [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f"*<{item.url}|{_escape(item.title_zh)}>*",
            },
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": f"{item.source_name} ・ {date_str}",
                }
            ],
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": item.summary_zh,
            },
        },
        {"type": "divider"},
    ]


def _build_group_blocks(group: PushGroup) -> list[dict[str, Any]]:
    """The lead item is shown in full; the other items of the group collapse to one line each."""
    lead, *others = group.items
    if not others:
        return _build_item_blocks(lead)

    topic = _escape(group.topic_zh or lead.title_zh)
    blocks: list[dict[str, Any]] = [
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": f":pushpin: *{topic}*（共 {len(group.items)} 篇）"},
        }
    ]
    blocks.extend(_build_item_blocks(lead)[:-1])  # without its divider; the group gets one below

    header = f"另有 {len(others)} 篇相關報導："
    text = header
    for o in others:
        line = f"\n• <{o.url}|{_escape(o.title_zh)}> ・ {o.source_name}"
        if len(text) + len(line) > _MAX_SECTION_TEXT_CHARS:
            break  # drop whole lines rather than cut a link in half
        text += line
    blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": text}})
    blocks.append({"type": "divider"})
    return blocks


def _build_overview_blocks(groups: list[PushGroup]) -> list[dict[str, Any]]:
    """One line on top of the digest: how many articles, and how many topics they fall into."""
    article_count = sum(len(g.items) for g in groups)
    if article_count < 2:
        return []
    if len(groups) < article_count:
        text = f"今日共 {article_count} 則新聞，分為 {len(groups)} 個主題"
    else:
        text = f"今日共 {article_count} 則新聞"
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": text}},
        {"type": "divider"},
    ]


def _chunk_groups(groups: list[PushGroup]) -> tuple[list[list[dict[str, Any]]], list[list[PushGroup]]]:
    """Pack groups into messages of at most 50 blocks, never splitting a group across messages.
    The overview goes at the top of the first message. Returns the block lists and, in parallel,
    the groups each message carries."""
    messages: list[list[dict[str, Any]]] = []
    current_groups: list[PushGroup] = []
    current: list[dict[str, Any]] = _build_overview_blocks(groups)
    current_blocks = len(current)
    messages_groups: list[list[PushGroup]] = []

    for group in groups:
        blocks = _build_group_blocks(group)
        if current_groups and current_blocks + len(blocks) > _MAX_BLOCKS_PER_MESSAGE:
            messages.append(current)
            messages_groups.append(current_groups)
            current_groups, current, current_blocks = [], [], 0
        current_groups.append(group)
        current.extend(blocks)
        current_blocks += len(blocks)

    if current_groups:
        messages.append(current)
        messages_groups.append(current_groups)
    return messages, messages_groups


def _post_with_retry(webhook_url: str, payload: dict[str, Any]) -> None:
    last_error: Exception | None = None
    for attempt in range(1, _MAX_RETRIES + 1):
        try:
            resp = requests.post(webhook_url, json=payload, timeout=_HTTP_TIMEOUT)
            resp.raise_for_status()
            return
        except Exception as exc:
            last_error = exc
            if attempt >= _MAX_RETRIES:
                break
            backoff = _BACKOFF_BASE_SECONDS * (2 ** (attempt - 1))
            logger.warning("Slack send failed, retrying in %.1fs (attempt %d)", backoff, attempt)
            time.sleep(backoff)
    raise SlackSendError(f"Slack message send failed: {last_error}") from last_error


def post_news_items(webhook_url: str, groups: list[PushGroup]) -> list[PushItem]:
    """Send groups in messages, respecting Slack's 50-block-per-payload limit.

    Best-effort delivery: a failed message doesn't stop other messages from being
    attempted. Returns the items that were actually sent successfully, so the
    caller can persist only those to seen.json and decide whether to exit with
    a non-zero code if any message ultimately failed.
    """
    succeeded: list[PushItem] = []
    messages, messages_groups = _chunk_groups(groups)
    for blocks, batch_groups in zip(messages, messages_groups):
        batch_items = [item for group in batch_groups for item in group.items]
        try:
            _post_with_retry(webhook_url, {"blocks": blocks})
            succeeded.extend(batch_items)
        except SlackSendError:
            logger.error(
                "Slack message send ultimately failed, skipping this batch of %d item(s)", len(batch_items), exc_info=True
            )
    return succeeded


def post_no_news_message(webhook_url: str) -> None:
    payload = {
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": "今天沒有新的 UBI 相關消息。",
                },
            }
        ]
    }
    _post_with_retry(webhook_url, payload)
