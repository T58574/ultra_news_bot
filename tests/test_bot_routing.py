"""Tests for one-shot channel routing, Telegram httpx sender, and Gemini backoff/fallback."""

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ultra_news_bot.bot.app import run_once
from ultra_news_bot.bot.telegram import send_digest_to_chat
from ultra_news_bot.config import Settings
from ultra_news_bot.db import BotDatabase
from ultra_news_bot.models import DigestPayload, NewsItem
from ultra_news_bot.pipeline.llm import (
    GeminiAllModelsFailedError,
    GeminiRouter,
    is_decision_model,
    is_rate_limit_error,
    is_transient_error,
)
from ultra_news_bot.pipeline.runner import is_telegram_compatible_image


def test_digest_target_chat_id() -> None:
    s1 = Settings(TELEGRAM_CHANNEL_ID=" @ultranewschannel ", _env_file=None)
    assert s1.digest_target_chat_id == "@ultranewschannel"
    s2 = Settings(TELEGRAM_CHANNEL_ID="", _env_file=None)
    assert s2.digest_target_chat_id is None


@pytest.mark.asyncio
async def test_gemini_router_records_rate_limit_warning_on_fallback(tmp_path: Path) -> None:
    settings = Settings(
        GOOGLE_API_KEY="test-key",
        GEMINI_FILTER_MODEL="gemini-3.1-flash-lite",
        GEMINI_FALLBACK_MODELS="gemini-3.5-flash-lite,gemini-3.5-flash",
        GEMINI_REQUEST_DELAY_SECONDS=0.0,
        _env_file=None,
    )
    db = BotDatabase(tmp_path / "bot.db")
    router = GeminiRouter(settings, db)

    ok_resp = MagicMock()
    ok_resp.text = '{"selected": []}'

    calls: list[str] = []

    def fake_generate_content(*, model: str, **kwargs: object) -> MagicMock:
        calls.append(model)
        if model == "gemini-3.1-flash-lite":
            raise RuntimeError("429 RESOURCE_EXHAUSTED: quota exceeded")
        return ok_resp

    router._client = MagicMock()
    router._client.models.generate_content = fake_generate_content

    data, used = await router._call_json("gemini-3.1-flash-lite", "sys", "usr")
    assert data == {"selected": []}
    assert used == "gemini-3.5-flash-lite"
    assert calls == ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite"]
    assert len(router.warnings) == 1
    assert "429" in router.warnings[0]


@pytest.mark.asyncio
async def test_gemini_router_falls_back_across_tiers_on_503(tmp_path: Path) -> None:
    settings = Settings(
        GOOGLE_API_KEY="test-key",
        GEMINI_FILTER_MODEL="gemini-3.1-flash-lite",
        GEMINI_FALLBACK_MODELS="gemini-3.5-flash-lite,gemini-3.5-flash,gemini-2.5-flash",
        GEMINI_REQUEST_DELAY_SECONDS=0.0,
        _env_file=None,
    )
    db = BotDatabase(tmp_path / "bot.db")
    router = GeminiRouter(settings, db)

    ok_resp = MagicMock()
    ok_resp.text = '{"selected": []}'
    calls: list[str] = []

    def fake_generate_content(*, model: str, **kwargs: object) -> MagicMock:
        calls.append(model)
        if model.endswith("-lite"):
            raise RuntimeError("503 UNAVAILABLE: This model is currently experiencing high demand.")
        return ok_resp

    router._client = MagicMock()
    router._client.models.generate_content = fake_generate_content

    data, used = await router._call_json("gemini-3.1-flash-lite", "sys", "usr")
    assert data == {"selected": []}
    assert used == "gemini-3.5-flash"
    assert calls == ["gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-3.5-flash"]
    assert len(router.warnings) == 2
    assert all("503" in w for w in router.warnings)


@pytest.mark.asyncio
async def test_gemini_router_exponential_backoff_on_503_then_succeeds(tmp_path: Path) -> None:
    settings = Settings(
        GOOGLE_API_KEY="test-key",
        GEMINI_FILTER_MODEL="gemini-3.1-flash-lite",
        GEMINI_FALLBACK_MODELS="gemini-3.5-flash",
        GEMINI_REQUEST_DELAY_SECONDS=0.0,
        GEMINI_MAX_ATTEMPTS=4,
        GEMINI_BACKOFF_BASE_SECONDS=10.0,
        GEMINI_BACKOFF_MAX_SECONDS=90.0,
        _env_file=None,
    )
    db = BotDatabase(tmp_path / "bot.db")
    router = GeminiRouter(settings, db)

    ok_resp = MagicMock()
    ok_resp.text = '{"selected": []}'
    round_counter = {"count": 0}

    def fake_generate_content(*, model: str, **kwargs: object) -> MagicMock:
        round_counter["count"] += 1
        # Fail first 2 full rounds (4 calls), succeed on 3rd round
        if round_counter["count"] <= 4:
            raise RuntimeError("503 UNAVAILABLE: high demand")
        return ok_resp

    router._client = MagicMock()
    router._client.models.generate_content = fake_generate_content

    sleep_mock = AsyncMock()
    with patch("ultra_news_bot.pipeline.llm.asyncio.sleep", new=sleep_mock):
        with patch("ultra_news_bot.pipeline.llm.random.uniform", return_value=0.0):
            data, used = await router._call_json("gemini-3.1-flash-lite", "sys", "usr")

    assert data == {"selected": []}
    assert used == "gemini-3.1-flash-lite"
    assert [call.args[0] for call in sleep_mock.await_args_list] == [10.0, 20.0]


@pytest.mark.asyncio
async def test_gemini_router_raises_rate_limit_error_when_all_fail(tmp_path: Path) -> None:
    settings = Settings(
        GOOGLE_API_KEY="test-key",
        GEMINI_FILTER_MODEL="gemini-3.1-flash-lite",
        GEMINI_FALLBACK_MODELS="gemini-3.5-flash-lite",
        GEMINI_REQUEST_DELAY_SECONDS=0.0,
        GEMINI_MAX_ATTEMPTS=3,
        _env_file=None,
    )
    db = BotDatabase(tmp_path / "bot.db")
    router = GeminiRouter(settings, db)

    def fake_generate_content(*, model: str, **kwargs: object) -> MagicMock:
        raise RuntimeError("429 RESOURCE_EXHAUSTED: daily limit reached")

    router._client = MagicMock()
    router._client.models.generate_content = fake_generate_content

    sleep_mock = AsyncMock()
    with patch("ultra_news_bot.pipeline.llm.asyncio.sleep", new=sleep_mock):
        with pytest.raises(GeminiAllModelsFailedError) as exc_info:
            await router._call_json("gemini-3.1-flash-lite", "sys", "usr")

    assert exc_info.value.is_rate_limit is True
    assert is_rate_limit_error(exc_info.value) is True
    assert sleep_mock.await_count == 2


@pytest.mark.asyncio
async def test_send_digest_skips_broken_cover_photo_and_sends_chunks() -> None:
    telegram = MagicMock()
    telegram.send_photo = AsyncMock(side_effect=RuntimeError("bad image"))
    telegram.send_message = AsyncMock()

    await send_digest_to_chat(
        telegram,
        "@ultranewschannel",
        ["<b>Part 1</b>", "<b>Part 2</b>"],
        cover_image_url="https://example.com/broken.jpg",
    )

    assert telegram.send_photo.await_count == 1
    assert telegram.send_message.await_count == 2


@pytest.mark.asyncio
async def test_run_once_sends_to_channel_and_alerts_admin_on_warning_and_failure(
    tmp_path: Path,
) -> None:
    settings = Settings(
        TELEGRAM_CHANNEL_ID="@ultranewschannel",
        ALLOWED_USER_IDS="6330621657",
        _env_file=None,
    )
    db = BotDatabase(tmp_path / "bot.db")
    db.set_state("owner_chat_id", "6330621657")

    telegram = MagicMock()
    telegram.send_message = AsyncMock()
    telegram.send_photo = AsyncMock()

    payload = DigestPayload(
        created_at=datetime(2026, 11, 17, 9, 0, tzinfo=timezone.utc),
        total_scanned=10,
        candidates_sent=5,
        model_filter="gemini-3.1-flash-lite",
        model_summary="gemini-3.5-flash",
        rendered_messages=["<b>News</b>"],
        warnings=[
            "gemini-3.1-flash-lite: упор в лимит (429), использован fallback -> gemini-3.5-flash"
        ],
    )

    with patch("ultra_news_bot.bot.app.run_digest_pipeline", new=AsyncMock(return_value=payload)):
        ok = await run_once(telegram, settings, db)

    assert ok is True
    assert telegram.send_message.await_count == 2
    first_kwargs = telegram.send_message.await_args_list[0].kwargs
    second_kwargs = telegram.send_message.await_args_list[1].kwargs
    assert first_kwargs["chat_id"] == "@ultranewschannel"
    assert second_kwargs["chat_id"] == 6330621657
    assert "GEMINI FALLBACK WARNING" in second_kwargs["text"]

    # Now simulate total failure on rate limit -> admin gets alert, channel gets nothing
    telegram.send_message.reset_mock()
    err = GeminiAllModelsFailedError(
        [("gemini-3.1-flash-lite", RuntimeError("429 RESOURCE_EXHAUSTED"))]
    )
    with patch("ultra_news_bot.bot.app.run_digest_pipeline", new=AsyncMock(side_effect=err)):
        ok_fail = await run_once(telegram, settings, db)

    assert ok_fail is False
    assert telegram.send_message.await_count == 1
    alert_kwargs = telegram.send_message.await_args_list[0].kwargs
    assert alert_kwargs["chat_id"] == 6330621657
    assert "GEMINI RATE LIMIT" in alert_kwargs["text"]


def test_cover_image_filter_and_timeout_is_transient() -> None:
    assert is_telegram_compatible_image("https://example.com/photo.jpg") is True
    assert is_telegram_compatible_image("https://example.com/photo.png?w=1200") is True
    assert is_telegram_compatible_image("https://theverge.com/img.avif?quality=90") is False
    assert is_telegram_compatible_image("https://example.com/img?format=avif") is False
    assert is_telegram_compatible_image("https://example.com/icon.svg") is False
    assert is_telegram_compatible_image(None) is False
    assert is_transient_error(TimeoutError("request timed out")) is True
    assert is_decision_model("gemini-decision-1") is True
    assert is_decision_model("gemini-3.8-flash") is False


def _sample_items() -> list[NewsItem]:
    now = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
    return [
        NewsItem(
            uid="item:0",
            title="Figma launches AI prototyping",
            url="https://theverge.com/figma-ai",
            source_name="The Verge",
            source_kind="rss",
            category="tech_biz",
            published_at=now,
            snippet="Interactive AI layout prototyping for UX teams.",
        ),
        NewsItem(
            uid="item:1",
            title="LLVM RISC-V register allocator patch",
            url="https://news.ycombinator.com/llvm",
            source_name="Hacker News",
            source_kind="hn",
            category="code",
            published_at=now,
            snippet="Compiler backend fix.",
        ),
        NewsItem(
            uid="item:2",
            title="Figma unveils AI prototyping suite",
            url="https://techcrunch.com/figma-ai",
            source_name="TechCrunch",
            source_kind="rss",
            category="tech_biz",
            published_at=now,
            snippet="Duplicate coverage of Figma AI launch.",
        ),
    ]


@pytest.mark.asyncio
async def test_decision_model_selects_dedups_and_paces_requests(tmp_path: Path) -> None:
    settings = Settings(
        GOOGLE_API_KEY="test-key",
        GEMINI_FILTER_MODEL="gemini-decision-1",
        GEMINI_FALLBACK_MODELS="gemini-3.8-flash",
        GEMINI_REQUEST_DELAY_SECONDS=8.0,
        _env_file=None,
    )
    db = BotDatabase(tmp_path / "bot.db")
    router = GeminiRouter(settings, db)
    cats = {
        "ai": {"label": "AI / PRODUCTS", "enabled": True},
        "ux_product": {"label": "UX / DESIGN / PRODUCT", "enabled": True},
        "code": {"label": "WEB / PLATFORMS", "enabled": True},
    }

    calls: list[dict[str, object]] = []

    def fake_decisions_create(*, model: str, input: str, questions: dict, api_version: str) -> MagicMock:
        calls.append({"model": model, "api_version": api_version, "questions": questions})
        resp = MagicMock()
        resp.usage = {"total_input_tokens": 500}
        if len(calls) == 1:
            # Phase 1: score each candidate
            resp.answers = {
                "s_0": {"score": 3.7},
                "s_1": {"score": 0.2},
                "s_2": {"score": 3.5},
            }
        else:
            # Phase 2: shortlist order is [item:0 (pos 0), item:2 (pos 1), item:1 (pos 2)]
            resp.answers = {
                "c_0": {"choice": "ux_product"},
                "c_1": {"choice": "ux_product"},
                "d_1": {"noul": 0.96},  # duplicate of pos 0
                "c_2": {"choice": "code"},
                "d_2": {"noul": 0.03},
            }
        return resp

    router._client = MagicMock()
    router._client.decisions.create = fake_decisions_create

    sleep_mock = AsyncMock()
    with patch("ultra_news_bot.pipeline.llm.asyncio.sleep", new=sleep_mock):
        with patch("ultra_news_bot.pipeline.llm._monotonic", side_effect=[100.0, 101.0, 109.0]):
            selected, used_model = await router.select_top_items(
                _sample_items(),
                categories_cfg=cats,
                top_n=2,
            )

    assert used_model == "gemini-decision-1"
    assert len(calls) == 2
    assert all(c["api_version"] == "v1beta" for c in calls)
    # Duplicate item:2 filtered out; item:0 reclassified to ux_product
    assert [s.uid for s in selected] == ["item:0", "item:1"]
    assert selected[0].category == "ux_product"
    # Pacing waited remaining 7.0s between Phase 1 (ended at 100.0) and Phase 2 (started at 101.0)
    assert sleep_mock.await_count == 1
    assert sleep_mock.await_args_list[0].args[0] == pytest.approx(7.0)


@pytest.mark.asyncio
async def test_decision_model_falls_back_to_generative_on_rate_limit(tmp_path: Path) -> None:
    settings = Settings(
        GOOGLE_API_KEY="test-key",
        GEMINI_FILTER_MODEL="gemini-decision-1",
        GEMINI_FALLBACK_MODELS="gemini-3.8-flash,gemini-3.5-flash-lite",
        GEMINI_REQUEST_DELAY_SECONDS=0.0,
        GEMINI_MAX_ATTEMPTS=2,
        GEMINI_BACKOFF_BASE_SECONDS=1.0,
        _env_file=None,
    )
    db = BotDatabase(tmp_path / "bot.db")
    router = GeminiRouter(settings, db)
    cats = {"ux_product": {"label": "UX / DESIGN / PRODUCT", "enabled": True}}

    def failing_decisions(**kwargs: object) -> MagicMock:
        raise RuntimeError("429 RESOURCE_EXHAUSTED: free tier limit")

    gen_models: list[str] = []

    def fake_generate_content(*, model: str, **kwargs: object) -> MagicMock:
        gen_models.append(model)
        resp = MagicMock()
        resp.text = '{"selected": [{"uid": "item:0", "category": "ux_product", "reason": "top"}]}'
        return resp

    router._client = MagicMock()
    router._client.decisions.create = failing_decisions
    router._client.models.generate_content = fake_generate_content

    sleep_mock = AsyncMock()
    with patch("ultra_news_bot.pipeline.llm.asyncio.sleep", new=sleep_mock):
        selected, used_model = await router.select_top_items(
            _sample_items(),
            categories_cfg=cats,
            top_n=2,
        )

    assert used_model == "gemini-3.8-flash"
    assert gen_models == ["gemini-3.8-flash"]
    assert [s.uid for s in selected] == ["item:0"]
    assert any("gemini-decision-1" in w and "429" in w for w in router.warnings)


@pytest.mark.asyncio
async def test_decision_model_falls_back_to_secondary_decision_before_generative(
    tmp_path: Path,
) -> None:
    settings = Settings(
        GOOGLE_API_KEY="test-key",
        GEMINI_FILTER_MODEL="gemini-decision-2",
        GEMINI_FALLBACK_MODELS="gemini-decision-1,gemini-4-helium,gemini-4-hydrogen",
        GEMINI_REQUEST_DELAY_SECONDS=0.0,
        GEMINI_MAX_ATTEMPTS=1,
        _env_file=None,
    )
    db = BotDatabase(tmp_path / "bot.db")
    router = GeminiRouter(settings, db)
    cats = {"ux_product": {"label": "UX / DESIGN / PRODUCT", "enabled": True}}

    called_models: list[str] = []

    def fake_decisions_create(*, model: str, input: str, questions: dict, api_version: str) -> MagicMock:
        called_models.append(model)
        if model == "gemini-decision-2":
            raise RuntimeError("503 UNAVAILABLE")
        resp = MagicMock()
        resp.usage = {"total_input_tokens": 200}
        if "s_0" in questions:
            resp.answers = {"s_0": {"score": 3.5}, "s_1": {"score": 0.5}, "s_2": {"score": 1.0}}
        else:
            resp.answers = {
                "c_0": {"choice": "ux_product"},
                "c_1": {"choice": "ux_product"},
                "d_1": {"noul": 0.1},
                "c_2": {"choice": "ux_product"},
                "d_2": {"noul": 0.1},
            }
        return resp

    router._client = MagicMock()
    router._client.decisions.create = fake_decisions_create
    router._client.models.generate_content = MagicMock(side_effect=AssertionError("should not call gen"))

    selected, used_model = await router.select_top_items(
        _sample_items(),
        categories_cfg=cats,
        top_n=2,
    )

    assert used_model == "gemini-decision-1"
    assert called_models == ["gemini-decision-2", "gemini-decision-1", "gemini-decision-1"]
    assert [s.uid for s in selected] == ["item:0", "item:2"]
    assert router._model_candidates("gemini-helium") == [
        "gemini-helium",
        "gemini-4-helium",
        "gemini-4-hydrogen",
    ]
    assert any("gemini-decision-2" in w and "gemini-decision-1" in w for w in router.warnings)
