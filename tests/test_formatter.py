"""Tests for netrunner HTML formatting and Telegram message splitting."""

from datetime import datetime, timezone

from ultra_news_bot.models import DigestEntry
from ultra_news_bot.pipeline.formatter import (
    MAX_MESSAGE_LEN,
    render_digest_messages,
    render_weekly_messages,
)


def test_formatter_escapes_html_and_splits_long_digests() -> None:
    cats = {
        "ai": {"label": "AI / NEURAL", "emoji": "🤖", "enabled": True},
    }
    entries = [
        DigestEntry(
            uid=f"id:{i}",
            category="ai",
            headline=f"Release <v{i}> & benchmarks",
            summary="Details " + ("x" * 600),
            source_label="HN: 200↑",
            url=f"https://example.com/{i}",
            discussion_url=f"https://news.ycombinator.com/item?id={i}",
        )
        for i in range(10)
    ]

    messages = render_digest_messages(
        entries=entries,
        categories_cfg=cats,
        created_at=datetime(2026, 11, 15, 9, 0, tzinfo=timezone.utc),
        total_scanned=100,
        candidates_sent=50,
        model_filter="gemini-3.1-flash-lite",
        model_summary="gemini-3.5-flash-lite",
    )

    assert len(messages) > 1
    assert all(len(msg) <= MAX_MESSAGE_LEN for msg in messages)
    assert "&lt;v0&gt; &amp; benchmarks" in messages[0]
    assert "NETRUNNER // FEED" in messages[0]


def test_formatter_renders_insight_and_edition_label() -> None:
    cats = {"ux_product": {"label": "UX / DESIGN / PRODUCT", "emoji": "🎨", "enabled": True}}
    entries = [
        DigestEntry(
            uid="id:1",
            category="ux_product",
            headline="New onboarding flow",
            summary="Company redesigned signup.",
            insight="Упрощение первого шага поднимает конверсию.",
            source_label="NN/g: RSS",
            url="https://example.com/1",
        )
    ]

    messages = render_digest_messages(
        entries=entries,
        categories_cfg=cats,
        created_at=datetime(2026, 11, 15, 9, 0, tzinfo=timezone.utc),
        total_scanned=20,
        candidates_sent=10,
        model_filter="gemini-3.1-flash-lite",
        model_summary="gemini-3.5-flash-lite",
        edition_label="MORNING // LAUNCHES & AI",
    )

    assert len(messages) == 1
    assert "MODE: MORNING // LAUNCHES &amp; AI" in messages[0]
    assert "<i>Инсайт: Упрощение первого шага поднимает конверсию.</i>" in messages[0]


def test_formatter_renders_tldr_and_weekly_synthesis() -> None:
    cats = {"ai": {"label": "AI / PRODUCTS", "emoji": "🤖", "enabled": True}}
    entries = [
        DigestEntry(
            uid="id:1",
            category="ai",
            headline="Hydrogen launch",
            summary="Model released.",
            insight="",
            source_label="Google Blog: RSS",
            url="https://example.com/1",
        )
    ]
    daily = render_digest_messages(
        entries=entries,
        categories_cfg=cats,
        created_at=datetime(2026, 12, 4, 20, 0, tzinfo=timezone.utc),
        total_scanned=40,
        candidates_sent=30,
        model_filter="gemini-3.8-flash",
        model_summary="gemini-4-hydrogen",
        tldr="Неделя открытых моделей и обновления агентов.",
    )
    assert "<b>⚡ Главное:</b> Неделя открытых моделей и обновления агентов." in daily[0]
    assert "Инсайт:" not in daily[0]

    weekly = render_weekly_messages(
        weekly_data={
            "tldr": "Главный фокус — агентный UX.",
            "trends": [
                {
                    "title": "Агенты в интерфейсах",
                    "summary": "Компании переходят к живым сценариям.",
                    "takeaway": "Проектируйте диалоговые точки входа.",
                }
            ],
            "watch_next": "Релизы новых моделей.",
        },
        created_at=datetime(2026, 12, 6, 21, 0, tzinfo=timezone.utc),
        period_label="29.11 — 06.12.2026",
        digests_count=14,
        model_summary="gemini-4-hydrogen",
    )
    assert len(weekly) == 1
    assert "NETRUNNER // WEEKLY" in weekly[0]
    assert "Агенты в интерфейсах" in weekly[0]
    assert "Релизы новых моделей." in weekly[0]
