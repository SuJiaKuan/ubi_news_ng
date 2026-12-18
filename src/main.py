"""Main pipeline: fetch sources -> dedup -> relevance judgment & summarize -> push to Slack -> update state."""

from __future__ import annotations

import logging
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import dedup
import slack
import sources
import summarize

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = REPO_ROOT / "config" / "sources.yaml"
SEEN_PATH = REPO_ROOT / "state" / "seen.json"

SEEN_MAX_AGE_DAYS = 60
DEFAULT_LOOKBACK_DAYS = 3

logger = logging.getLogger("ubi_news")


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stdout,
    )


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        logger.warning("Env var %s=%r is not a valid integer, falling back to default %d", name, value, default)
        return default


def _emit_partial_failure_warning(
    *,
    failed_sources: list[str],
    unresolved_link_count: int,
    article_fetch_failed_count: int,
    llm_failed_count: int,
    llm_judged_count: int,
    grouping_failed: bool,
) -> None:
    """Surface partial failures as a GitHub Actions warning annotation.

    These failures are deliberately non-fatal (one bad source or article must not block the
    whole daily push), so the job stays green; the annotation makes them visible on the run page."""
    problems: list[str] = []
    if failed_sources:
        problems.append(f"{len(failed_sources)} source(s) failed to fetch ({', '.join(failed_sources)})")
    if unresolved_link_count:
        problems.append(f"{unresolved_link_count} Google News link(s) could not be resolved")
    if article_fetch_failed_count:
        problems.append(f"{article_fetch_failed_count} article page(s) could not be fetched")
    if llm_failed_count:
        problems.append(f"{llm_failed_count}/{llm_judged_count} LLM call(s) failed")
    if grouping_failed:
        problems.append("topic grouping failed (digest pushed ungrouped)")
    if problems:
        print(f"::warning title=UBI news pipeline partial failures::{'; '.join(problems)}", flush=True)


def _build_groups(summarizer: summarize.BaseSummarizer, push_items: list[slack.PushItem]) -> tuple[list[slack.PushGroup], bool]:
    """Cluster the day's items by topic. Returns the groups and whether grouping failed.

    Grouping is a readability nicety, so any failure falls back to the plain ungrouped digest
    rather than blocking the push."""
    if len(push_items) < 2:
        return slack.singleton_groups(push_items), False

    plan = summarizer.group_topics([(item.title_zh, item.summary_zh) for item in push_items])
    if plan is None:
        logger.warning("Topic grouping failed; pushing the digest ungrouped")
        return slack.singleton_groups(push_items), True

    groups = [
        slack.PushGroup(topic_zh=topic, items=[push_items[i] for i in indices])
        for topic, indices in plan
    ]
    logger.info("Grouped %d item(s) into %d topic(s)", len(push_items), len(groups))
    return groups, False


def run() -> int:
    _setup_logging()

    webhook_url = os.environ["SLACK_WEBHOOK_URL"]
    lookback_days = _env_int("LOOKBACK_DAYS", DEFAULT_LOOKBACK_DAYS)
    post_when_empty = _env_bool("POST_WHEN_EMPTY", False)

    raw_items, failed_sources = sources.collect_all_items(CONFIG_PATH)
    logger.info("Fetch complete: %d item(s) (before dedup)", len(raw_items))

    seen = dedup.load_seen(SEEN_PATH)
    cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)

    candidates: list[tuple[str, sources.NewsItem]] = []
    seen_hashes_this_run: set[str] = set()
    unresolved_link_count = 0

    for item in raw_items:
        if item.published is not None and item.published < cutoff:
            continue
        # Conservative policy for items without a publish date: skip them outright,
        # to avoid mistaking an old article for fresh news.
        if item.published is None:
            logger.info("Skipping item with no publish date: %s", item.title)
            continue

        resolved_link = dedup.resolve_google_news_url(item.link)
        if dedup.is_unresolved_google_news_link(item.link) and dedup.is_unresolved_google_news_link(resolved_link):
            unresolved_link_count += 1
        normalized = dedup.normalize_url(resolved_link)
        url_hash = dedup.compute_hash(normalized)

        if url_hash in seen or url_hash in seen_hashes_this_run:
            continue

        # Safety net for when Google News redirect resolution fails (e.g. rate limited):
        # the same story picked up from another source would otherwise get a different
        # hash and be pushed twice. Match on title instead in that case, preferring
        # whichever copy has an actual resolved article URL.
        duplicate_of = None
        for existing_index, (existing_hash, existing_item) in enumerate(candidates):
            if dedup.is_likely_same_story(item.title, existing_item.title):
                duplicate_of = existing_index
                break

        if duplicate_of is not None:
            existing_hash, existing_item = candidates[duplicate_of]
            if dedup.is_unresolved_google_news_link(existing_item.link) and not dedup.is_unresolved_google_news_link(normalized):
                seen_hashes_this_run.discard(existing_hash)
                item.link = normalized
                seen_hashes_this_run.add(url_hash)
                candidates[duplicate_of] = (url_hash, item)
            else:
                logger.info("Skipping duplicate (same story as another candidate this run): %s", item.title)
            continue

        seen_hashes_this_run.add(url_hash)
        item.link = normalized
        candidates.append((url_hash, item))

    logger.info("After dedup and time filtering: %d item(s) to judge", len(candidates))

    summarizer = summarize.get_summarizer()
    push_items: list[slack.PushItem] = []
    hash_by_url: dict[str, str] = {}
    judged_count = 0
    failed_count = 0
    article_fetch_failed_count = 0
    grouping_failed = False

    for url_hash, item in candidates:
        # An unresolved news.google.com link serves Google's own page, whose date metadata is
        # meaningless (it would make fresh articles look stale), so only fetch real article URLs.
        article = None if dedup.is_unresolved_google_news_link(item.link) else sources.fetch_article_content(item.link)
        if article is None and not dedup.is_unresolved_google_news_link(item.link):
            article_fetch_failed_count += 1
        article_text = article.text if article else None
        content = article_text if article_text and len(article_text) > len(item.raw_summary) else item.raw_summary

        # The article page's own date metadata (when available) overrides the RSS pubDate for
        # freshness: Google News occasionally reports a recent crawl date for an old article.
        true_published = article.published if article and article.published else item.published
        if true_published < cutoff:
            logger.info(
                "Skipping stale article (page date %s predates lookback window, RSS said %s): %s",
                true_published.date(), item.published.date() if item.published else None, item.title,
            )
            continue

        judged_count += 1
        result = summarizer.summarize(item.title, content, item.source_name)
        if result is None:
            failed_count += 1
            continue
        if not result.relevant:
            logger.info("Judged not relevant, skipping: %s", item.title)
            continue
        push_items.append(
            slack.PushItem(
                title_zh=result.title_zh,
                url=item.link,
                source_name=item.source_name,
                published=true_published,
                summary_zh=result.summary_zh,
            )
        )
        hash_by_url[item.link] = url_hash

    logger.info("After relevance judgment: %d item(s) ready to push", len(push_items))

    exit_code = 0

    # If every single LLM call failed, the run would otherwise look like an ordinary
    # "no news today" and stay green. Surface it so a broken LLM setup is noticed.
    if judged_count > 0 and failed_count == judged_count:
        logger.error("All %d LLM call(s) failed; the LLM setup is probably broken", judged_count)
        exit_code = 1

    if push_items:
        groups, grouping_failed = _build_groups(summarizer, push_items)
        succeeded = slack.post_news_items(webhook_url, groups)
        logger.info("Successfully pushed %d / %d item(s)", len(succeeded), len(push_items))
        if len(succeeded) < len(push_items):
            exit_code = 1

        now_iso = datetime.now(timezone.utc).isoformat()
        for item in succeeded:
            url_hash = hash_by_url[item.url]
            seen[url_hash] = now_iso
    elif post_when_empty:
        try:
            slack.post_no_news_message(webhook_url)
            logger.info("No news today; posted the placeholder message")
        except slack.SlackSendError:
            logger.error("Failed to post the 'no news today' message", exc_info=True)
            exit_code = 1
    else:
        logger.info("No news today, and POST_WHEN_EMPTY is false; not posting")

    seen = dedup.prune_seen(seen, max_age_days=SEEN_MAX_AGE_DAYS)
    dedup.save_seen(SEEN_PATH, seen)

    _emit_partial_failure_warning(
        failed_sources=failed_sources,
        unresolved_link_count=unresolved_link_count,
        article_fetch_failed_count=article_fetch_failed_count,
        llm_failed_count=failed_count,
        llm_judged_count=judged_count,
        grouping_failed=grouping_failed,
    )

    return exit_code


if __name__ == "__main__":
    sys.exit(run())
