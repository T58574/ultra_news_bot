"""Tests for article enrichment concurrency safety."""

import threading
import time
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ultra_news_bot.models import NewsItem
from ultra_news_bot.pipeline.extractor import enrich_selected_items


@pytest.mark.asyncio
async def test_enrich_selected_items_serializes_trafilatura_extract() -> None:
    items = [
        NewsItem(
            uid=f"u{i}",
            source_name="Example",
            source_kind="rss",
            category="ai_tech",
            title=f"Story {i}",
            url=f"https://example.com/story-{i}",
            published_at=datetime.now(timezone.utc),
        )
        for i in range(5)
    ]

    resp = MagicMock()
    resp.status_code = 200
    resp.headers = {"content-type": "text/html; charset=utf-8"}
    resp.text = "<html><body><article><p>Body text</p></article></body></html>"

    client = MagicMock()
    client.get = AsyncMock(return_value=resp)

    guard = threading.Lock()
    active = 0
    max_active = 0

    def fake_extract(html: str, **kwargs: object) -> str:
        nonlocal active, max_active
        with guard:
            active += 1
            if active > max_active:
                max_active = active
        try:
            time.sleep(0.02)
            return "Extracted body"
        finally:
            with guard:
                active -= 1

    with (
        patch("ultra_news_bot.pipeline.extractor.is_safe_public_url", return_value=True),
        patch("ultra_news_bot.pipeline.extractor.trafilatura.extract", side_effect=fake_extract),
    ):
        await enrich_selected_items(client, items)

    assert max_active == 1
    assert all(item.full_text == "Extracted body" for item in items)
