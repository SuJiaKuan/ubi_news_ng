"""LLM relevance judgment + title translation + summary. Provider is swappable; Gemini is implemented here."""

from __future__ import annotations

import abc
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gemini-2.5-flash"
_API_VERSION = "v1beta"
_MAX_RETRIES = 3
_BACKOFF_BASE_SECONDS = 2.0

SYSTEM_PROMPT = """\
You are a news editing assistant for UBI Taiwan. You help internal colleagues keep track of news \
related to Universal Basic Income (UBI) / basic income / guaranteed income.

Rules:
1. Always respond in Taiwanese Traditional Chinese (台灣繁體中文). Use plain, matter-of-fact wording \
— no marketing tone, no exclamatory language.
2. Write summary_zh as up to 5 sentences (use fewer if the source material doesn't support that much \
detail — never pad or repeat). Cover every concrete detail present in the title/excerpt: what program or \
action took place, who/where is involved, eligibility or target population, funding/payment amounts, \
timeline or phase, comparison to prior phases, and any stated outcomes/conclusions/quotes from the \
source. Do not add a sentence explaining how the news relates to UBI / basic income / guaranteed \
income — just summarize what the article itself reports.
3. No hallucination: answer only based on the title and excerpt provided by the user. If information \
is insufficient, say so plainly rather than guessing at numbers or conclusions.
4. Judge whether this news item is genuinely related to UBI / universal basic income / guaranteed \
income, filtering out noise that only matched on keywords (e.g. articles purely about other welfare \
programs, stocks, or unrelated income topics).
5. Output pure JSON only — no markdown code fence (e.g. ```json), and no surrounding explanation text.

Output format (must conform to this JSON schema):
{
  "relevant": true or false,
  "title_zh": "title in Traditional Chinese",
  "summary_zh": "2-3 sentence summary in Traditional Chinese"
}
"""


GROUPING_SYSTEM_PROMPT = """\
You are a news editing assistant for UBI Taiwan. You receive today's numbered list of news items \
(each with a Traditional Chinese title and summary) and cluster the ones that cover the same topic, \
so colleagues can skim the daily digest more easily.

Rules:
1. Group items only when they report the same event, program, policy or story (for example, several \
outlets covering the same pilot, or follow-ups on the same announcement). Do not group items merely \
because they are all about UBI or basic income, or share a country or a broad theme.
2. An item with no real counterpart is its own group of one. When unsure, keep items separate.
3. Every item index must appear in exactly one group. Do not invent indices.
4. Within a group, list the index of the most informative and complete item first.
5. topic_zh is a short noun phrase in Taiwanese Traditional Chinese (at most 20 characters) naming the \
shared topic. For a group of one, use that item's own topic.
6. Output pure JSON only — no markdown code fence, no surrounding explanation text.

Output format:
{"groups": [{"topic_zh": "...", "indices": [0, 3]}, {"topic_zh": "...", "indices": [1]}]}
"""


def _build_user_prompt(title: str, raw_summary: str, source_name: str) -> str:
    clean_summary = re.sub(r"<[^>]+>", " ", raw_summary or "").strip()
    clean_summary = re.sub(r"\s+", " ", clean_summary)
    return (
        f"Source: {source_name}\n"
        f"Original title: {title}\n"
        f"Original excerpt: {clean_summary or '(no excerpt available)'}\n"
    )


def _strip_code_fence(text: str) -> str:
    text = text.strip()
    match = re.match(r"^```(?:json)?\s*(.*?)\s*```$", text, re.DOTALL)
    if match:
        return match.group(1).strip()
    return text


def safe_parse_json(text: str) -> dict[str, Any] | None:
    try:
        data = json.loads(_strip_code_fence(text))
    except (json.JSONDecodeError, TypeError):
        logger.warning("LLM response could not be parsed as JSON: %r", text)
        return None

    if not isinstance(data, dict):
        return None
    if "relevant" not in data or "title_zh" not in data or "summary_zh" not in data:
        logger.warning("LLM response JSON is missing required fields: %r", data)
        return None
    return data


def _build_grouping_prompt(entries: list[tuple[str, str]]) -> str:
    lines = [f"[{i}] {title}\n    {summary}" for i, (title, summary) in enumerate(entries)]
    return "News items:\n" + "\n".join(lines) + "\n"


def normalize_group_plan(data: Any, item_count: int) -> list[tuple[str, list[int]]] | None:
    """Validate the LLM's grouping answer and turn it into [(topic_zh, [item indices])].

    Lenient on purpose: invalid or repeated indices are dropped (first occurrence wins) and items
    the model forgot become groups of their own, so a sloppy answer still yields a usable plan.
    Returns None only when the answer has no usable structure at all. Groups are ordered by the
    smallest index they contain, which keeps the digest in its original order."""
    if not isinstance(data, dict) or not isinstance(data.get("groups"), list):
        return None

    used: set[int] = set()
    plan: list[tuple[str, list[int]]] = []
    for group in data["groups"]:
        if not isinstance(group, dict) or not isinstance(group.get("indices"), list):
            continue
        indices: list[int] = []
        for idx in group["indices"]:
            if isinstance(idx, bool) or not isinstance(idx, int):
                continue
            if 0 <= idx < item_count and idx not in used:
                used.add(idx)
                indices.append(idx)
        if indices:
            plan.append((str(group.get("topic_zh") or "").strip(), indices))

    if not plan:
        return None

    plan.extend(("", [idx]) for idx in range(item_count) if idx not in used)
    plan.sort(key=lambda g: min(g[1]))
    return plan


@dataclass
class SummaryResult:
    relevant: bool
    title_zh: str
    summary_zh: str


class BaseSummarizer(abc.ABC):
    @abc.abstractmethod
    def summarize(self, title: str, raw_summary: str, source_name: str) -> SummaryResult | None:
        """Returns None if the call or parsing failed; caller should skip this item without aborting the run."""

    def group_topics(self, entries: list[tuple[str, str]]) -> list[tuple[str, list[int]]] | None:
        """Cluster (title_zh, summary_zh) entries by topic. Returns [(topic_zh, [indices])], or None
        if grouping is unsupported or failed; the caller then falls back to an ungrouped digest."""
        return None


class GeminiSummarizer(BaseSummarizer):
    def __init__(self, api_key: str, model: str) -> None:
        from google import genai  # lazy import so a missing SDK doesn't break unrelated imports

        self._genai = genai
        self._types = __import__("google.genai.types", fromlist=["types"])
        # Pin the API version explicitly: google-genai 3.x switched its default from v1beta
        # to v1, and v1 rejects system_instruction and JSON mode with a 400, which made every
        # call fail (and the daily pipeline silently push nothing).
        self._client = genai.Client(
            api_key=api_key,
            http_options=self._types.HttpOptions(api_version=_API_VERSION),
        )
        self._model = model

    def _generate_json_text(self, system_prompt: str, prompt: str, label: str) -> str | None:
        """One JSON-mode LLM call with retries and backoff. Returns the raw response text, or None
        if every attempt failed."""
        for attempt in range(1, _MAX_RETRIES + 1):
            try:
                response = self._client.models.generate_content(
                    model=self._model,
                    contents=prompt,
                    config=self._types.GenerateContentConfig(
                        system_instruction=system_prompt,
                        response_mime_type="application/json",
                    ),
                )
                return response.text or ""
            except Exception:
                if attempt >= _MAX_RETRIES:
                    logger.warning("LLM call failed (retried %d times), giving up: %s", attempt, label, exc_info=True)
                    return None
                backoff = _BACKOFF_BASE_SECONDS * (2 ** (attempt - 1))
                logger.warning("LLM call failed, retrying in %.1fs (attempt %d): %s", backoff, attempt, label)
                time.sleep(backoff)
        return None

    def summarize(self, title: str, raw_summary: str, source_name: str) -> SummaryResult | None:
        text = self._generate_json_text(SYSTEM_PROMPT, _build_user_prompt(title, raw_summary, source_name), title)
        if text is None:
            return None
        data = safe_parse_json(text)
        if data is None:
            return None
        return SummaryResult(
            relevant=bool(data.get("relevant", False)),
            title_zh=str(data.get("title_zh", "")),
            summary_zh=str(data.get("summary_zh", "")),
        )

    def group_topics(self, entries: list[tuple[str, str]]) -> list[tuple[str, list[int]]] | None:
        text = self._generate_json_text(GROUPING_SYSTEM_PROMPT, _build_grouping_prompt(entries), "topic grouping")
        if text is None:
            return None
        try:
            data = json.loads(_strip_code_fence(text))
        except (json.JSONDecodeError, TypeError):
            logger.warning("Grouping response could not be parsed as JSON: %r", text)
            return None
        plan = normalize_group_plan(data, len(entries))
        if plan is None:
            logger.warning("Grouping response had no usable groups: %r", text)
        return plan


def get_summarizer() -> BaseSummarizer:
    api_key = os.environ["GEMINI_API_KEY"]
    # GitHub Actions sets unset `vars.*` to an empty string rather than omitting the
    # key entirely, so `os.environ.get(..., DEFAULT_MODEL)` alone would not fall back.
    model = os.environ.get("LLM_MODEL") or DEFAULT_MODEL
    return GeminiSummarizer(api_key=api_key, model=model)
