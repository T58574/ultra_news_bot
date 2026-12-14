"""Lightweight Telegram Bot API sender using httpx (no aiogram)."""

import logging
from typing import Any, Optional

import httpx

logger = logging.getLogger(__name__)


class TelegramAPIError(RuntimeError):
    """Raised when Telegram Bot API returns an error response."""


class TelegramClient:
    """Minimal async Telegram Bot API client for one-shot digest delivery."""

    def __init__(self, token: str, timeout_seconds: float = 20.0) -> None:
        self._base_url = f"https://api.telegram.org/bot{token}"
        self._client = httpx.AsyncClient(timeout=timeout_seconds)

    async def __aenter__(self) -> "TelegramClient":
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()

    async def close(self) -> None:
        await self._client.aclose()

    async def _post(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        resp = await self._client.post(f"{self._base_url}/{method}", json=payload)
        try:
            data = resp.json()
        except Exception as exc:
            resp.raise_for_status()
            raise TelegramAPIError(f"Telegram {method}: invalid JSON response") from exc

        if resp.status_code >= 400 or not data.get("ok"):
            desc = data.get("description") or resp.text[:300]
            raise TelegramAPIError(f"Telegram {method} failed ({resp.status_code}): {desc}")
        return data

    async def send_message(
        self,
        chat_id: int | str,
        text: str,
        parse_mode: str = "HTML",
        disable_web_page_preview: bool = True,
    ) -> dict[str, Any]:
        return await self._post(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": text,
                "parse_mode": parse_mode,
                "disable_web_page_preview": disable_web_page_preview,
            },
        )

    async def send_photo(
        self,
        chat_id: int | str,
        photo: str | bytes,
        caption: Optional[str] = None,
        parse_mode: str = "HTML",
        filename: str = "cover.jpg",
    ) -> dict[str, Any]:
        if isinstance(photo, (bytes, bytearray)):
            data: dict[str, Any] = {
                "chat_id": str(chat_id),
                "parse_mode": parse_mode,
            }
            if caption:
                data["caption"] = caption
            resp = await self._client.post(
                f"{self._base_url}/sendPhoto",
                data=data,
                files={"photo": (filename, bytes(photo), "image/jpeg")},
            )
            try:
                body = resp.json()
            except Exception as exc:
                resp.raise_for_status()
                raise TelegramAPIError("Telegram sendPhoto: invalid JSON response") from exc
            if resp.status_code >= 400 or not body.get("ok"):
                desc = body.get("description") or resp.text[:300]
                raise TelegramAPIError(f"Telegram sendPhoto failed ({resp.status_code}): {desc}")
            return body

        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "photo": photo,
            "parse_mode": parse_mode,
        }
        if caption is not None:
            payload["caption"] = caption
        return await self._post("sendPhoto", payload)


async def send_digest_to_chat(
    telegram: TelegramClient,
    chat_id: int | str,
    messages: list[str],
    cover_image_url: Optional[str] = None,
    cover_image_bytes: Optional[bytes] = None,
    cover_caption: Optional[str] = None,
) -> None:
    """Deliver standalone cover card (bytes or URL) and per-rubric HTML messages."""
    photo_source: Optional[str | bytes] = cover_image_bytes or cover_image_url
    if photo_source:
        try:
            await telegram.send_photo(
                chat_id=chat_id,
                photo=photo_source,
                caption=cover_caption or None,
                parse_mode="HTML",
            )
        except Exception as exc:
            logger.warning("Cover photo skipped: %s", exc)
            if cover_caption:
                await telegram.send_message(
                    chat_id=chat_id,
                    text=cover_caption,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
    elif cover_caption:
        await telegram.send_message(
            chat_id=chat_id,
            text=cover_caption,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )

    for chunk in messages:
        await telegram.send_message(
            chat_id=chat_id,
            text=chunk,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
