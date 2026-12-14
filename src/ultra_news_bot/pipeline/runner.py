"""End-to-end digest pipeline orchestrator."""

import asyncio
import logging
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

from ..config import Settings, load_sources_config
from ..db import BotDatabase
from ..models import DigestPayload, NewsItem
from ..scrapers import fetch_github, fetch_hackernews, fetch_reddit, fetch_rss_feeds
from .cover import build_daily_cover
from .extractor import enrich_selected_items
from .formatter import render_cover_caption, render_digest_messages, render_weekly_messages
from .llm import GeminiRouter
from .ranker import deduplicate_and_rank, normalize_url

logger = logging.getLogger(__name__)

_UNSUPPORTED_IMAGE_EXTS = (".avif", ".svg", ".ico", ".heic", ".heif")


def is_telegram_compatible_image(url: str | None) -> bool:
    """Reject image formats Telegram Bot API sendPhoto cannot render (e.g. AVIF/SVG)."""
    if not url or not url.startswith(("http://", "https://")):
        return False
    parts = urlsplit(url.strip())
    path_lower = parts.path.lower()
    if any(path_lower.endswith(ext) for ext in _UNSUPPORTED_IMAGE_EXTS):
        return False
    query_lower = parts.query.lower()
    if "format=avif" in query_lower or "format=svg" in query_lower:
        return False
    return True


async def run_digest_pipeline(
    settings: Settings,
    db: BotDatabase,
    dry_run: bool = False,
) -> DigestPayload:
    """Collect sources, rank algorithmically, run 2-step Gemini batch, and format."""
    sources_cfg = load_sources_config(settings.sources_path)
    categories_cfg = sources_cfg.get("categories", {})
    since = datetime.now(timezone.utc) - timedelta(hours=settings.lookback_hours)

    async with httpx.AsyncClient(timeout=settings.http_timeout_seconds) as client:
        hn_cfg = sources_cfg.get("hackernews", {})
        hn_task = (
            fetch_hackernews(
                client,
                since=since,
                limit=int(hn_cfg.get("limit", 20)),
                min_score=int(hn_cfg.get("min_score", 150)),
                default_category=str(hn_cfg.get("default_category") or "ai_tech"),
            )
            if hn_cfg.get("enabled", True)
            else asyncio.sleep(0, result=[])
        )
        reddit_task = fetch_reddit(client, sources_cfg.get("reddit", {}), since=since)
        github_task = fetch_github(
            client, sources_cfg.get("github", {}), github_token=settings.github_token
        )
        rss_task = fetch_rss_feeds(client, sources_cfg.get("rss", []), since=since)

        hn_items, reddit_items, github_items, rss_items = await asyncio.gather(
            hn_task, reddit_task, github_task, rss_task
        )
        all_items: list[NewsItem] = [*hn_items, *reddit_items, *github_items, *rss_items]
        logger.info("Collected %d raw items", len(all_items))

        pool_cap_per_source = max(4, settings.max_items_per_source * 2)
        candidates = deduplicate_and_rank(
            all_items,
            categories_cfg=categories_cfg,
            db=db,
            max_candidates=settings.max_candidates_for_llm,
            max_per_source=pool_cap_per_source,
        )

        now_local = datetime.now(ZoneInfo(settings.timezone))
        now = now_local.astimezone(timezone.utc)
        edition_label = "DAILY // WORLD, BIO, SCIENCE & AI"
        edition_focus = (
            "Daily global briefing (global & European perspective): balance major world events & macroeconomics, "
            "biology/botany/nature discoveries, space & fundamental science, and AI/robotics breakthroughs."
        )

        cover_image_bytes: bytes | None = None
        try:
            cover_image_bytes = await build_daily_cover(client, now_local)
        except Exception as exc:
            logger.warning("Daily cover generation failed: %s", exc)

        if not candidates:
            messages = render_digest_messages(
                entries=[],
                categories_cfg=categories_cfg,
                created_at=now_local,
                total_scanned=len(all_items),
                candidates_sent=0,
                model_filter=settings.gemini_filter_model,
                model_summary=settings.gemini_summary_model,
                edition_label=edition_label,
            )
            return DigestPayload(
                created_at=now,
                total_scanned=len(all_items),
                candidates_sent=0,
                model_filter=settings.gemini_filter_model,
                model_summary=settings.gemini_summary_model,
                cover_image_bytes=cover_image_bytes,
                cover_caption=render_cover_caption("", now_local, entries_count=0),
                rendered_messages=messages,
            )

        router = GeminiRouter(settings, db)
        recent_titles = db.get_recent_titles(hours=72, limit=25)
        selected_meta, used_filter_model = await router.select_top_items(
            candidates,
            categories_cfg=categories_cfg,
            top_n=settings.top_items_to_summarize,
            recent_titles=recent_titles,
            edition_focus=edition_focus,
        )
        by_uid = {item.uid: item for item in candidates}
        selected_items: list[NewsItem] = []
        source_counts: dict[str, int] = defaultdict(int)
        max_per_src = max(1, int(settings.max_items_per_source))
        for meta in selected_meta:
            item = by_uid.get(meta.uid)
            if item and source_counts[item.source_name] < max_per_src:
                item.category = meta.category
                selected_items.append(item)
                source_counts[item.source_name] += 1

        if not selected_items:
            selected_items = candidates[: settings.top_items_to_summarize]

        await enrich_selected_items(client, selected_items)
        entries, used_summary_model, tldr = await router.summarize_digest(selected_items)

        cover_caption = render_cover_caption(tldr, now_local, entries_count=len(entries))
        messages = render_digest_messages(
            entries=entries,
            categories_cfg=categories_cfg,
            created_at=now_local,
            total_scanned=len(all_items),
            candidates_sent=len(candidates),
            model_filter=used_filter_model,
            model_summary=used_summary_model,
            edition_label=edition_label,
            tldr=tldr,
        )

        if not dry_run:
            db.mark_seen([(normalize_url(item.url), item.title) for item in selected_items])
            db.save_digest(
                created_at=now,
                cover_image_url=None,
                messages=[cover_caption, *messages] if cover_caption else messages,
                total_scanned=len(all_items),
                selected_count=len(entries),
            )

        return DigestPayload(
            created_at=now,
            total_scanned=len(all_items),
            candidates_sent=len(candidates),
            model_filter=used_filter_model,
            model_summary=used_summary_model,
            cover_image_url=None,
            cover_image_bytes=cover_image_bytes,
            cover_caption=cover_caption,
            entries=entries,
            rendered_messages=messages,
            warnings=router.warnings,
        )


_HTML_TAG_RE = re.compile(r"<[^>]+>")


async def run_weekly_pipeline(
    settings: Settings,
    db: BotDatabase,
    days: int = 7,
) -> DigestPayload:
    """Build Sunday 'Weekly Trends' synthesis from the last N days of saved digests."""
    now_local = datetime.now(ZoneInfo(settings.timezone))
    now = now_local.astimezone(timezone.utc)
    start_local = now_local - timedelta(days=days)
    period_label = f"{start_local.strftime('%d.%m')} — {now_local.strftime('%d.%m.%Y')}"

    recent_digests = db.get_digests_since(days=days)
    if not recent_digests:
        messages = render_weekly_messages(
            weekly_data={},
            created_at=now_local,
            period_label=period_label,
            digests_count=0,
            model_summary=settings.gemini_summary_model,
        )
        return DigestPayload(
            created_at=now,
            total_scanned=0,
            candidates_sent=0,
            model_filter="weekly-db",
            model_summary=settings.gemini_summary_model,
            rendered_messages=messages,
        )

    chunks: list[str] = []
    total_scanned = 0
    for d in recent_digests:
        total_scanned += int(d.get("total_scanned") or 0)
        plain = _HTML_TAG_RE.sub("", "\n".join(d.get("messages") or []))
        chunks.append(f"--- DIGEST {d['created_at'][:16]} ---\n{plain}")
    digests_text = "\n\n".join(chunks)

    router = GeminiRouter(settings, db)
    weekly_data, used_model = await router.summarize_weekly(digests_text, period_label)
    messages = render_weekly_messages(
        weekly_data=weekly_data,
        created_at=now_local,
        period_label=period_label,
        digests_count=len(recent_digests),
        model_summary=used_model,
    )
    return DigestPayload(
        created_at=now,
        total_scanned=total_scanned,
        candidates_sent=len(recent_digests),
        model_filter="weekly-db",
        model_summary=used_model,
        rendered_messages=messages,
        warnings=router.warnings,
    )
