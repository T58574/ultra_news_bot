"""One-shot digest runner intended for systemd timer / cron or manual CLI runs."""

import argparse
import asyncio
import html
import logging
import sys

from ..config import Settings
from ..db import BotDatabase
from ..pipeline import run_digest_pipeline, run_weekly_pipeline
from ..pipeline.llm import GeminiAllModelsFailedError, is_rate_limit_error
from .telegram import TelegramClient, send_digest_to_chat

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
# Prevent httpx from logging full Telegram Bot API URLs containing TELEGRAM_BOT_TOKEN
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


def _resolve_admin_chat_id(settings: Settings, db: BotDatabase) -> int | None:
    chat_id_raw = db.get_state("owner_chat_id")
    if chat_id_raw:
        return int(chat_id_raw)
    allowed = sorted(settings.allowed_user_ids)
    return allowed[0] if allowed else None


async def _notify_admin(
    telegram: TelegramClient,
    admin_chat_id: int | None,
    text: str,
) -> None:
    if admin_chat_id is None:
        return
    try:
        await telegram.send_message(chat_id=admin_chat_id, text=text, parse_mode="HTML")
    except Exception:
        logger.exception("Failed to send admin alert to chat_id=%s", admin_chat_id)


async def run_once(
    telegram: TelegramClient,
    settings: Settings,
    db: BotDatabase,
    *,
    weekly: bool = False,
    dry_run: bool = False,
) -> bool:
    """Run a single digest (or weekly synthesis) and deliver results. Returns True on success."""
    admin_chat_id = _resolve_admin_chat_id(settings, db)
    target_chat_id: int | str | None = settings.digest_target_chat_id or admin_chat_id
    if not dry_run and target_chat_id is None:
        logger.error("No TELEGRAM_CHANNEL_ID or ALLOWED_USER_IDS configured")
        return False

    mode_label = "weekly" if weekly else "daily"
    logger.info("Running one-shot %s digest for target=%s (dry_run=%s)", mode_label, target_chat_id, dry_run)
    try:
        payload = (
            await run_weekly_pipeline(settings, db)
            if weekly
            else await run_digest_pipeline(settings, db, dry_run=dry_run)
        )
        if dry_run:
            if payload.cover_caption:
                print(
                    f"\n=== DRY RUN COVER ({len(payload.cover_image_bytes or b'')} bytes, "
                    f"caption {len(payload.cover_caption)} chars) ==="
                )
                print(payload.cover_caption)
            for idx, msg in enumerate(payload.rendered_messages, start=1):
                print(f"\n=== DRY RUN MESSAGE {idx}/{len(payload.rendered_messages)} ({len(msg)} chars) ===")
                print(msg)
            logger.info(
                "Dry-run %s completed (scanned=%d, selected=%d, models=%s/%s, cover_bytes=%d)",
                mode_label,
                payload.total_scanned,
                len(payload.entries),
                payload.model_filter,
                payload.model_summary,
                len(payload.cover_image_bytes or b""),
            )
            return True

        assert target_chat_id is not None
        await send_digest_to_chat(
            telegram,
            target_chat_id,
            payload.rendered_messages,
            cover_image_url=payload.cover_image_url,
            cover_image_bytes=payload.cover_image_bytes,
            cover_caption=payload.cover_caption or None,
        )
        if payload.warnings:
            warn_text = "\n".join(f"• {w}" for w in payload.warnings)
            await _notify_admin(
                telegram,
                admin_chat_id,
                f"⚠️ <b>[ALERT // GEMINI FALLBACK WARNING]</b>\n"
                f"<code>Дайджест отправлен в {html.escape(str(target_chat_id))}, "
                f"но были срабатывания фолбека/лимитов:\n{html.escape(warn_text)}</code>",
            )
        logger.info(
            "Digest delivered to %s (mode=%s, scanned=%d, selected=%d, models=%s/%s)",
            target_chat_id,
            mode_label,
            payload.total_scanned,
            len(payload.entries),
            payload.model_filter,
            payload.model_summary,
        )
        return True
    except Exception as exc:
        logger.exception("Digest pipeline failed")
        if dry_run:
            return False
        is_limit = (
            isinstance(exc, GeminiAllModelsFailedError) and exc.is_rate_limit
        ) or is_rate_limit_error(exc)
        header = (
            "⚠️ <b>[ALERT // GEMINI RATE LIMIT]</b>\n"
            if is_limit
            else "⚠️ <b>[ALERT // DIGEST FAILED]</b>\n"
        )
        reason = (
            "Дайджест не отправлен: упор в лимиты Gemini API."
            if is_limit
            else "Дайджест не отправлен из-за сбоя пайплайна."
        )
        await _notify_admin(
            telegram,
            admin_chat_id,
            f"{header}<code>{reason}\n{html.escape(str(exc)[:600])}</code>",
        )
        return False


async def _run(weekly: bool = False, dry_run: bool = False) -> int:
    settings = Settings()
    if not dry_run and not settings.telegram_bot_token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is missing in .env")

    db = BotDatabase(settings.db_path)
    async with TelegramClient(
        token=settings.telegram_bot_token or "dry-run-token",
        timeout_seconds=settings.http_timeout_seconds,
    ) as telegram:
        ok = await run_once(telegram, settings, db, weekly=weekly, dry_run=dry_run)
    return 0 if ok else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="Ultra News Bot one-shot runner")
    parser.add_argument("--weekly", action="store_true", help="Generate Sunday weekly trends digest")
    parser.add_argument("--dry-run", action="store_true", help="Run pipeline and print without posting to Telegram")
    args = parser.parse_args()
    sys.exit(asyncio.run(_run(weekly=args.weekly, dry_run=args.dry_run)))


if __name__ == "__main__":
    main()
