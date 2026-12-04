"""Netrunner-style Telegram HTML formatter with safe message splitting."""

import html
from collections import defaultdict
from datetime import datetime
from typing import Any

from ..models import DigestEntry

MAX_MESSAGE_LEN = 3900


def render_digest_messages(
    entries: list[DigestEntry],
    categories_cfg: dict[str, Any],
    created_at: datetime,
    total_scanned: int,
    candidates_sent: int,
    model_filter: str,
    model_summary: str,
    edition_label: str = "",
    tldr: str = "",
) -> list[str]:
    """Render digest entries into Telegram-safe HTML messages."""
    ts_str = created_at.strftime("%d.%m // %H:%M")
    edition_line = (
        f"<code>&gt; MODE: {html.escape(edition_label)}</code>\n"
        if edition_label
        else ""
    )
    tldr_block = (
        f"\n<b>⚡ Главное:</b> {html.escape(tldr.strip())}\n"
        if tldr and tldr.strip()
        else ""
    )
    header = (
        f"⚡ <b>[ NETRUNNER // FEED :: {html.escape(ts_str)} ]</b>\n"
        f"{edition_line}"
        f"<code>&gt; SCAN: {total_scanned} | POOL: {candidates_sent} | "
        f"TOP: {len(entries)}</code>\n"
        f"<code>&gt; CORE: {html.escape(model_filter)} -&gt; {html.escape(model_summary)}</code>\n"
        f"{tldr_block}"
    )

    if not entries:
        return [
            header
            + "\n<code>[!] Новых значимых сигналов за период не обнаружено.</code>"
        ]

    grouped: dict[str, list[DigestEntry]] = defaultdict(list)
    for entry in entries:
        grouped[entry.category].append(entry)

    blocks: list[str] = [header]
    for cat_id, cat_entries in grouped.items():
        cat_meta = categories_cfg.get(cat_id, {})
        emoji = cat_meta.get("emoji", "◈")
        label = cat_meta.get("label", cat_id.upper())
        blocks.append(f"\n<b>┌─[ {emoji} {html.escape(label)} ]──────────</b>")

        for entry in cat_entries:
            headline = html.escape(entry.headline)
            summary = html.escape(entry.summary)
            insight = html.escape(entry.insight.strip()) if entry.insight else ""
            src_label = html.escape(entry.source_label)
            url = html.escape(entry.url, quote=True)

            links = [f'<a href="{url}">источник</a>']
            if entry.discussion_url and entry.discussion_url != entry.url:
                disc_url = html.escape(entry.discussion_url, quote=True)
                links.append(f'<a href="{disc_url}">тред</a>')

            insight_line = f"\n<i>Инсайт: {insight}</i>" if insight else ""
            card = (
                f"▸ <b>{headline}</b>\n"
                f"<blockquote>{summary}</blockquote>{insight_line}\n"
                f"└─ <code>{{ {src_label} }}</code> • {' • '.join(links)}"
            )
            blocks.append(card)

    messages: list[str] = []
    current = ""
    for block in blocks:
        candidate = f"{current}\n{block}" if current else block
        if len(candidate) <= MAX_MESSAGE_LEN:
            current = candidate
        else:
            if current:
                messages.append(current)
            current = block[:MAX_MESSAGE_LEN]
    if current:
        messages.append(current)
    return messages


def render_weekly_messages(
    weekly_data: dict[str, Any],
    created_at: datetime,
    period_label: str,
    digests_count: int,
    model_summary: str,
) -> list[str]:
    """Render Sunday weekly trends synthesis into Telegram-safe HTML messages."""
    ts_str = created_at.strftime("%d.%m // %H:%M")
    tldr = str(weekly_data.get("tldr") or "").strip()
    trends = weekly_data.get("trends") or []
    watch_next = str(weekly_data.get("watch_next") or "").strip()

    tldr_block = f"\n<b>⚡ Главная тема недели:</b> {html.escape(tldr)}\n" if tldr else ""
    header = (
        f"📡 <b>[ NETRUNNER // WEEKLY :: {html.escape(ts_str)} ]</b>\n"
        f"<code>&gt; PERIOD: {html.escape(period_label)}</code>\n"
        f"<code>&gt; DIGESTS: {digests_count} | TRENDS: {len(trends)}</code>\n"
        f"<code>&gt; CORE: {html.escape(model_summary)}</code>\n"
        f"{tldr_block}"
    )

    if not trends:
        return [header + "\n<code>[!] Недостаточно данных за неделю для сводки трендов.</code>"]

    blocks: list[str] = [header, "\n<b>┌─[ 🧭 ГЛАВНЫЕ ТРЕНДЫ НЕДЕЛИ ]──────────</b>"]
    for idx, trend in enumerate(trends, start=1):
        if not isinstance(trend, dict):
            continue
        title = html.escape(str(trend.get("title") or f"Тренд #{idx}").strip())
        summary = html.escape(str(trend.get("summary") or "").strip())
        takeaway = html.escape(str(trend.get("takeaway") or "").strip())
        takeaway_line = f"\n<i>Вывод: {takeaway}</i>" if takeaway else ""
        blocks.append(f"▸ <b>{idx}. {title}</b>\n<blockquote>{summary}</blockquote>{takeaway_line}")

    if watch_next:
        blocks.append(f"\n<b>┌─[ 🔭 ЗА ЧЕМ СЛЕДИТЬ ДАЛЬШЕ ]──────────</b>\n{html.escape(watch_next)}")

    messages: list[str] = []
    current = ""
    for block in blocks:
        candidate = f"{current}\n{block}" if current else block
        if len(candidate) <= MAX_MESSAGE_LEN:
            current = candidate
        else:
            if current:
                messages.append(current)
            current = block[:MAX_MESSAGE_LEN]
    if current:
        messages.append(current)
    return messages
