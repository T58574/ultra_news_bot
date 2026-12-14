"""Tests for rubric-grouped Telegram HTML formatting and message splitting."""

from datetime import datetime, timezone

from ultra_news_bot.models import DigestEntry
from ultra_news_bot.pipeline.formatter import (
    MAX_CAPTION_LEN,
    MAX_MESSAGE_LEN,
    render_cover_caption,
    render_digest_messages,
    render_weekly_messages,
)


def test_formatter_groups_strictly_one_message_per_rubric_in_config_order() -> None:
    cats = {
        "world_econ": {"label": "Мир и экономика", "emoji": "🌍", "enabled": True},
        "bio_nature": {"label": "Биология и ботаника", "emoji": "🌿", "enabled": True},
        "ai_tech": {"label": "ИИ, роботы и технологии", "emoji": "🤖", "enabled": True},
    }
    entries = [
        DigestEntry(
            uid="id:ai",
            category="ai_tech",
            headline="New humanoid <v2> & control",
            summary="Robot walks autonomously.",
            source_label="IEEE Spectrum Robotics",
            url="https://example.com/robot",
        ),
        DigestEntry(
            uid="id:world",
            category="world_econ",
            headline="ECB holds rates steady",
            summary="Inflation cooled to 2.1%.",
            source_label="BBC Business: RSS",
            url="https://example.com/ecb",
        ),
        DigestEntry(
            uid="id:bio",
            category="bio_nature",
            headline="Rare orchid rediscovered",
            summary="Botanists documented a thriving colony.",
            source_label="ScienceDaily Botany",
            url="https://example.com/orchid",
        ),
    ]

    messages = render_digest_messages(
        entries=entries,
        categories_cfg=cats,
        created_at=datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc),
    )

    assert len(messages) == 3
    assert messages[0].startswith("<b>🌍 Мир и экономика</b>")
    assert "BBC Business</a>" in messages[0]
    assert ": RSS" not in messages[0]

    assert messages[1].startswith("<b>🌿 Биология и ботаника</b>")
    assert "Rare orchid rediscovered" in messages[1]

    assert messages[2].startswith("<b>🤖 ИИ, роботы и технологии</b>")
    assert "New humanoid &lt;v2&gt; &amp; control" in messages[2]
    assert "<blockquote>" not in messages[2]
    assert "Инсайт:" not in messages[2]


def test_formatter_splits_oversized_single_rubric_without_orphaning_header() -> None:
    cats = {"ai_tech": {"label": "ИИ, роботы и технологии", "emoji": "🤖", "enabled": True}}
    entries = [
        DigestEntry(
            uid=f"id:{i}",
            category="ai_tech",
            headline=f"Release v{i}",
            summary="Details " + ("x" * 700),
            source_label="Hacker News (200↑)",
            url=f"https://example.com/{i}",
            discussion_url=f"https://news.ycombinator.com/item?id={i}",
        )
        for i in range(8)
    ]

    messages = render_digest_messages(
        entries=entries,
        categories_cfg=cats,
        created_at=datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc),
    )

    assert len(messages) == 2
    assert all(len(msg) <= MAX_MESSAGE_LEN for msg in messages)
    assert messages[0].startswith("<b>🤖 ИИ, роботы и технологии (1/2)</b>")
    assert messages[1].startswith("<b>🤖 ИИ, роботы и технологии (2/2)</b>")
    assert "тред</a>" in messages[0]


def test_cover_caption_and_weekly_synthesis() -> None:
    dt = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    cap = render_cover_caption("Главная картина дня.", dt, entries_count=8)
    assert "<b>Главное за день</b>" in cap
    assert "Главная картина дня." in cap
    assert len(cap) <= MAX_CAPTION_LEN

    long_cap = render_cover_caption("а" * 1500, dt, entries_count=8)
    assert len(long_cap) <= MAX_CAPTION_LEN

    weekly = render_weekly_messages(
        weekly_data={
            "tldr": "Главный фокус недели — энергетика и физический ИИ.",
            "trends": [
                {
                    "title": "Физический ИИ в робототехнике",
                    "summary": "Компании переходят к автономным манипуляторам.",
                    "takeaway": "Рынок смещается от чат-ботов к железу.",
                }
            ],
            "watch_next": "Заседание ЕЦБ и запуск Starship.",
        },
        created_at=dt,
        period_label="07.12 — 14.12.2026",
        digests_count=7,
    )
    assert len(weekly) == 1
    assert "Итоги недели" in weekly[0]
    assert "Физический ИИ в робототехнике" in weekly[0]
    assert "Заседание ЕЦБ и запуск Starship." in weekly[0]
