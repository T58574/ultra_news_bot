"""Tests for daily cover card rendering and Russian date formatting."""

import io
from datetime import datetime, timezone

from PIL import Image

from ultra_news_bot.pipeline.cover import (
    COVER_HEIGHT,
    COVER_WIDTH,
    MarketQuote,
    format_russian_date,
    render_cover_card,
)


def test_format_russian_date() -> None:
    # 2026-12-14 is Monday
    dt = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    weekday, date_str = format_russian_date(dt)
    assert weekday == "Понедельник"
    assert date_str == "14 декабря 2026"


def test_render_cover_card_produces_valid_jpeg_with_procedural_fallback() -> None:
    dt = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    quotes = [
        MarketQuote(label="USD / RUB", price_text="83.06 ₽", change_pct=0.72),
        MarketQuote(label="BTC / USDT", price_text="$47 304", change_pct=-2.50),
        MarketQuote(label="GOLD", price_text="$3 732", change_pct=-0.31),
    ]
    jpg_bytes = render_cover_card(dt, quotes, background_bytes=None)
    assert len(jpg_bytes) > 10_000

    img = Image.open(io.BytesIO(jpg_bytes))
    assert img.format == "JPEG"
    assert img.size == (COVER_WIDTH, COVER_HEIGHT)
