"""Clean rubric-grouped Telegram HTML formatter (one message per rubric)."""

import html
from collections import defaultdict
from datetime import datetime
from typing import Any

from ..models import DigestEntry
from .cover import format_russian_date

MAX_MESSAGE_LEN = 3900
MAX_CAPTION_LEN = 950


def _clean_source_label(label: str) -> str:
    """Strip legacy ': RSS' suffix for cleaner inline source links."""
    cleaned = label.strip()
    if cleaned.endswith(": RSS"):
        cleaned = cleaned[:-5].strip()
    return cleaned or "источник"


def render_cover_caption(
    tldr: str,
    created_at: datetime,
    entries_count: int = 0,
) -> str:
    """Render concise Telegram caption for the standalone cover card photo."""
    clean_tldr = tldr.strip()
    if clean_tldr:
        caption = f"<b>Главное за день</b>\n{html.escape(clean_tldr)}"
    elif entries_count == 0:
        weekday, date_str = format_russian_date(created_at)
        caption = f"<b>{html.escape(weekday)}, {html.escape(date_str)}</b>\nНовых значимых событий за период нет."
    else:
        weekday, date_str = format_russian_date(created_at)
        caption = f"<b>{html.escape(weekday)}, {html.escape(date_str)}</b>"

    if len(caption) > MAX_CAPTION_LEN:
        caption = caption[: MAX_CAPTION_LEN - 1].rstrip() + "…"
    return caption


def _format_entry_card(entry: DigestEntry) -> str:
    headline = html.escape(entry.headline.strip())
    summary = html.escape(entry.summary.strip())
    src_label = html.escape(_clean_source_label(entry.source_label))
    url = html.escape(entry.url, quote=True)

    links = [f'<a href="{url}">{src_label}</a>']
    if entry.discussion_url and entry.discussion_url != entry.url:
        disc_url = html.escape(entry.discussion_url, quote=True)
        links.append(f'<a href="{disc_url}">тред</a>')
    links_str = " · ".join(links)

    if summary:
        return f"<b>• {headline}</b>\n{summary} — {links_str}"
    return f"<b>• {headline}</b> — {links_str}"


def _pack_rubric_messages(header_title: str, cards: list[str]) -> list[str]:
    """Pack cards for a single rubric into 1 message (or numbered continuations if > MAX_MESSAGE_LEN)."""
    chunks: list[list[str]] = []
    current_cards: list[str] = []
    base_header = f"<b>{header_title}</b>"
    # Reserve space for potential " (2/2)" suffix
    header_overhead = len(base_header) + 12

    current_len = header_overhead
    for card in cards:
        sep = 2 if current_cards else 2  # "\n\n" between header/cards
        if current_cards and current_len + sep + len(card) > MAX_MESSAGE_LEN:
            chunks.append(current_cards)
            current_cards = [card]
            current_len = header_overhead + len(card)
        else:
            current_cards.append(card)
            current_len += sep + len(card)
    if current_cards:
        chunks.append(current_cards)

    total = len(chunks)
    rendered: list[str] = []
    for idx, part_cards in enumerate(chunks, start=1):
        suffix = f" ({idx}/{total})" if total > 1 else ""
        header = f"<b>{header_title}{suffix}</b>"
        body = "\n\n".join(part_cards)
        msg = f"{header}\n\n{body}"
        rendered.append(msg[:MAX_MESSAGE_LEN])
    return rendered


def render_digest_messages(
    entries: list[DigestEntry],
    categories_cfg: dict[str, Any],
    created_at: datetime,
    total_scanned: int = 0,
    candidates_sent: int = 0,
    model_filter: str = "",
    model_summary: str = "",
    edition_label: str = "",
    tldr: str = "",
) -> list[str]:
    """Render digest entries as separate Telegram HTML messages grouped strictly by rubric."""
    del total_scanned, candidates_sent, model_filter, model_summary, edition_label, tldr

    if not entries:
        weekday, date_str = format_russian_date(created_at)
        return [
            f"<b>{html.escape(weekday)}, {html.escape(date_str)}</b>\n\n"
            "За период новых значимых событий не нашлось."
        ]

    grouped: dict[str, list[DigestEntry]] = defaultdict(list)
    for entry in entries:
        grouped[entry.category].append(entry)

    # Preserve configured category order, then append any extra categories deterministically
    ordered_cat_ids = [cid for cid in categories_cfg if cid in grouped]
    for cid in grouped:
        if cid not in ordered_cat_ids:
            ordered_cat_ids.append(cid)

    messages: list[str] = []
    for cat_id in ordered_cat_ids:
        cat_entries = grouped[cat_id]
        cat_meta = categories_cfg.get(cat_id, {})
        emoji = str(cat_meta.get("emoji") or "▪").strip()
        label = html.escape(str(cat_meta.get("label") or cat_id.upper()).strip())
        header_title = f"{emoji} {label}" if emoji else label
        cards = [_format_entry_card(entry) for entry in cat_entries]
        messages.extend(_pack_rubric_messages(header_title, cards))

    return messages


def render_weekly_messages(
    weekly_data: dict[str, Any],
    created_at: datetime,
    period_label: str,
    digests_count: int,
    model_summary: str = "",
) -> list[str]:
    """Render Sunday weekly trends synthesis into clean Telegram HTML messages."""
    del created_at, model_summary
    tldr = str(weekly_data.get("tldr") or "").strip()
    trends = weekly_data.get("trends") or []
    watch_next = str(weekly_data.get("watch_next") or "").strip()

    header = (
        f"<b>🧭 Итоги недели · {html.escape(period_label)}</b>\n"
        f"<i>Выпусков за неделю: {digests_count}</i>"
    )
    if tldr:
        header += f"\n\n{html.escape(tldr)}"

    if not trends:
        return [header + "\n\nНедостаточно данных за неделю для сводки трендов."]

    blocks: list[str] = [header]
    for idx, trend in enumerate(trends, start=1):
        if not isinstance(trend, dict):
            continue
        title = html.escape(str(trend.get("title") or f"Тренд #{idx}").strip())
        summary = html.escape(str(trend.get("summary") or "").strip())
        takeaway = html.escape(str(trend.get("takeaway") or "").strip())
        part = f"<b>{idx}. {title}</b>\n{summary}"
        if takeaway:
            part += f"\n<i>→ {takeaway}</i>"
        blocks.append(part)

    if watch_next:
        blocks.append(f"<b>🔭 За чем следить дальше</b>\n{html.escape(watch_next)}")

    messages: list[str] = []
    current = ""
    for block in blocks:
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= MAX_MESSAGE_LEN:
            current = candidate
        else:
            if current:
                messages.append(current)
            current = block[:MAX_MESSAGE_LEN]
    if current:
        messages.append(current)
    return messages
