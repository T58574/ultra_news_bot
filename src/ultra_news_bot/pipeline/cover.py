"""Daily editorial cover card generator (date, weekday, and market tickers)."""

from __future__ import annotations

import asyncio
import io
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

import httpx
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

logger = logging.getLogger(__name__)

COVER_WIDTH = 1280
COVER_HEIGHT = 720

_PICSUM_URL = f"https://picsum.photos/{COVER_WIDTH}/{COVER_HEIGHT}"
_YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
_COINGECKO_PRICE_URL = "https://api.coingecko.com/api/v3/simple/price"
_CBR_DAILY_URL = "https://www.cbr-xml-daily.ru/daily_json.js"
_KRAKEN_TICKER_URL = "https://api.kraken.com/0/public/Ticker"

_USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) UltraNewsBot/0.2"

_WEEKDAYS_RU = (
    "Понедельник",
    "Вторник",
    "Среда",
    "Четверг",
    "Пятница",
    "Суббота",
    "Воскресенье",
)

_MONTHS_GENITIVE_RU = (
    "",
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)

_FONT_CANDIDATES_DISPLAY = (
    "/usr/share/fonts/truetype/lato/Lato-Heavy.ttf",
    "/usr/share/fonts/truetype/lato/Lato-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
)
_FONT_CANDIDATES_REGULAR = (
    "/usr/share/fonts/truetype/lato/Lato-Semibold.ttf",
    "/usr/share/fonts/truetype/lato/Lato-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)
_FONT_CANDIDATES_NUMBERS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/lato/Lato-Bold.ttf",
)


@dataclass(frozen=True)
class MarketQuote:
    """Single market ticker displayed on the daily cover card."""

    label: str
    price_text: str
    change_pct: Optional[float] = None


def _load_font(candidates: tuple[str, ...], size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for candidate in candidates:
        if Path(candidate).is_file():
            try:
                return ImageFont.truetype(candidate, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def format_russian_date(dt: datetime) -> tuple[str, str]:
    """Return (weekday, 'DD месяца YYYY') in Russian."""
    weekday = _WEEKDAYS_RU[dt.weekday()]
    month = _MONTHS_GENITIVE_RU[dt.month]
    return weekday, f"{dt.day} {month} {dt.year}"


def _format_thousands(value: float, decimals: int = 0) -> str:
    if decimals <= 0:
        return f"{round(value):,}".replace(",", " ")
    return f"{value:,.{decimals}f}".replace(",", " ")


async def _fetch_yahoo_quote(
    client: httpx.AsyncClient,
    symbol: str,
) -> tuple[float, Optional[float]] | None:
    try:
        resp = await client.get(
            _YAHOO_CHART_URL.format(symbol=symbol),
            params={"range": "5d", "interval": "1d"},
            headers={"User-Agent": _USER_AGENT},
        )
        resp.raise_for_status()
        result = resp.json()["chart"]["result"][0]
        meta = result.get("meta") or {}
        closes = [
            float(val)
            for val in (result.get("indicators", {}).get("quote", [{}])[0].get("close") or [])
            if val is not None
        ]
        price_raw = meta.get("regularMarketPrice")
        price = float(price_raw) if price_raw is not None else (closes[-1] if closes else None)
        if price is None or price <= 0:
            return None

        prev_close: Optional[float] = None
        if len(closes) >= 2:
            prev_close = closes[-2]
        elif meta.get("chartPreviousClose"):
            prev_close = float(meta["chartPreviousClose"])

        pct: Optional[float] = None
        if prev_close and prev_close > 0:
            pct = ((price - prev_close) / prev_close) * 100.0
        return price, pct
    except Exception as exc:
        logger.debug("Yahoo quote failed for %s: %s", symbol, exc)
        return None


async def _fetch_coingecko_quotes(
    client: httpx.AsyncClient,
) -> dict[str, tuple[float, Optional[float]]]:
    try:
        resp = await client.get(
            _COINGECKO_PRICE_URL,
            params={
                "ids": "bitcoin,pax-gold",
                "vs_currencies": "usd",
                "include_24hr_change": "true",
            },
            headers={"User-Agent": _USER_AGENT},
        )
        resp.raise_for_status()
        data = resp.json()
        out: dict[str, tuple[float, Optional[float]]] = {}
        for coin_id in ("bitcoin", "pax-gold"):
            entry = data.get(coin_id)
            if isinstance(entry, dict) and entry.get("usd") is not None:
                price = float(entry["usd"])
                change_raw = entry.get("usd_24h_change")
                change = float(change_raw) if change_raw is not None else None
                out[coin_id] = (price, change)
        return out
    except Exception as exc:
        logger.debug("CoinGecko quote fetch failed: %s", exc)
        return {}


async def _fetch_cbr_usdrub(client: httpx.AsyncClient) -> tuple[float, Optional[float]] | None:
    try:
        resp = await client.get(_CBR_DAILY_URL, headers={"User-Agent": _USER_AGENT})
        resp.raise_for_status()
        usd = resp.json()["Valute"]["USD"]
        val = float(usd["Value"])
        prev = float(usd["Previous"])
        pct = ((val - prev) / prev) * 100.0 if prev > 0 else None
        return val, pct
    except Exception as exc:
        logger.debug("CBR USD/RUB fetch failed: %s", exc)
        return None


async def _fetch_kraken_btc(client: httpx.AsyncClient) -> tuple[float, Optional[float]] | None:
    try:
        resp = await client.get(
            _KRAKEN_TICKER_URL,
            params={"pair": "XBTUSDT"},
            headers={"User-Agent": _USER_AGENT},
        )
        resp.raise_for_status()
        result = resp.json().get("result") or {}
        if not result:
            return None
        ticker = next(iter(result.values()))
        price = float(ticker["c"][0])
        open_price = float(ticker["o"])
        pct = ((price - open_price) / open_price) * 100.0 if open_price > 0 else None
        return price, pct
    except Exception as exc:
        logger.debug("Kraken BTC fetch failed: %s", exc)
        return None


async def fetch_market_quotes(client: httpx.AsyncClient) -> list[MarketQuote]:
    """Fetch USD/RUB, BTC/USDT, and GOLD (XAU/USD) with resilient free-API fallbacks."""
    yahoo_rub, yahoo_btc, yahoo_gold, cg_data = await asyncio.gather(
        _fetch_yahoo_quote(client, "RUB=X"),
        _fetch_yahoo_quote(client, "BTC-USD"),
        _fetch_yahoo_quote(client, "GC=F"),
        _fetch_coingecko_quotes(client),
    )

    # 1. USD / RUB
    usdrub = yahoo_rub or await _fetch_cbr_usdrub(client)
    if usdrub:
        rub_quote = MarketQuote(
            label="USD / RUB",
            price_text=f"{usdrub[0]:.2f} ₽",
            change_pct=usdrub[1],
        )
    else:
        rub_quote = MarketQuote(label="USD / RUB", price_text="—", change_pct=None)

    # 2. BTC / USDT (prefer CoinGecko 24h rolling change, then Yahoo, then Kraken)
    btc = cg_data.get("bitcoin") or yahoo_btc or await _fetch_kraken_btc(client)
    if btc:
        btc_quote = MarketQuote(
            label="BTC / USDT",
            price_text=f"${_format_thousands(btc[0], decimals=0)}",
            change_pct=btc[1],
        )
    else:
        btc_quote = MarketQuote(label="BTC / USDT", price_text="—", change_pct=None)

    # 3. GOLD (Yahoo GC=F futures, fallback CoinGecko PAX Gold spot proxy)
    gold = yahoo_gold or cg_data.get("pax-gold")
    if gold:
        gold_quote = MarketQuote(
            label="GOLD",
            price_text=f"${_format_thousands(gold[0], decimals=0)}",
            change_pct=gold[1],
        )
    else:
        gold_quote = MarketQuote(label="GOLD", price_text="—", change_pct=None)

    return [rub_quote, btc_quote, gold_quote]


async def fetch_random_background(client: httpx.AsyncClient) -> Optional[bytes]:
    """Download a random atmospheric landscape background image."""
    try:
        resp = await client.get(
            _PICSUM_URL,
            follow_redirects=True,
            headers={"User-Agent": _USER_AGENT},
            timeout=12.0,
        )
        resp.raise_for_status()
        if "image/" in resp.headers.get("content-type", "").lower() and len(resp.content) > 5000:
            return resp.content
    except Exception as exc:
        logger.debug("Random background fetch failed: %s", exc)
    return None


def _make_procedural_background(width: int, height: int) -> Image.Image:
    """Fallback dark editorial gradient when remote background is unavailable."""
    base = Image.new("RGB", (width, height), (14, 19, 28))
    pixels = base.load()
    for y in range(height):
        ty = y / max(1, height - 1)
        for x in range(width):
            tx = x / max(1, width - 1)
            r = int(14 + 26 * (1 - ty) * (0.4 + 0.6 * tx))
            g = int(20 + 38 * (1 - ty) * (0.3 + 0.7 * tx))
            b = int(32 + 54 * (1 - ty) * (0.5 + 0.5 * tx))
            pixels[x, y] = (r, g, b)
    return base


def _prepare_background(raw_bytes: Optional[bytes], width: int, height: int) -> Image.Image:
    if raw_bytes:
        try:
            img = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
            src_w, src_h = img.size
            scale = max(width / src_w, height / src_h)
            new_w, new_h = int(round(src_w * scale)), int(round(src_h * scale))
            img = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
            left = (new_w - width) // 2
            top = (new_h - height) // 2
            img = img.crop((left, top, left + width, top + height))
            img = ImageEnhance.Color(img).enhance(0.88)
            img = ImageEnhance.Brightness(img).enhance(0.86)
            img = img.filter(ImageFilter.GaussianBlur(radius=2.0))
            return img
        except Exception as exc:
            logger.debug("Failed to decode background image: %s", exc)
    return _make_procedural_background(width, height)


def _apply_editorial_scrim(base: Image.Image) -> Image.Image:
    """Overlay a smooth vertical dark gradient so text pops while the photo breathes."""
    width, height = base.size
    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    for y in range(height):
        t = y / max(1, height - 1)
        alpha = int(85 + 125 * (t**1.35))
        draw.line([(0, y), (width, y)], fill=(10, 14, 22, min(215, alpha)))
    return Image.alpha_composite(base.convert("RGBA"), overlay)


def _draw_delta_arrow(
    draw: ImageDraw.ImageDraw,
    x: int,
    y_center: int,
    is_up: bool,
    color: tuple[int, int, int, int],
    size: int = 15,
) -> None:
    """Draw a crisp vector up/down triangle arrow."""
    half_w = size // 2 + 1
    half_h = size // 2
    if is_up:
        pts = [
            (x + half_w, y_center - half_h),
            (x, y_center + half_h),
            (x + half_w * 2, y_center + half_h),
        ]
    else:
        pts = [
            (x, y_center - half_h),
            (x + half_w * 2, y_center - half_h),
            (x + half_w, y_center + half_h),
        ]
    draw.polygon(pts, fill=color)


def _fit_font(
    draw: ImageDraw.ImageDraw,
    text: str,
    candidates: tuple[str, ...],
    max_size: int,
    max_width: int,
    min_size: int = 28,
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Pick the largest font size up to max_size that fits cleanly inside max_width."""
    for size in range(max_size, min_size - 1, -2):
        font = _load_font(candidates, size)
        bbox = draw.textbbox((0, 0), text, font=font)
        if (bbox[2] - bbox[0]) <= max_width:
            return font
    return _load_font(candidates, min_size)


def render_cover_card(
    created_at: datetime,
    quotes: list[MarketQuote],
    background_bytes: Optional[bytes] = None,
) -> bytes:
    """Render a 1280x720 daily briefing cover JPEG with Russian date and market cards."""
    base = _prepare_background(background_bytes, COVER_WIDTH, COVER_HEIGHT)
    canvas = _apply_editorial_scrim(base).convert("RGB")
    # Drawing in RGBA mode onto an RGB canvas enables true alpha blending for glass cards & borders
    draw = ImageDraw.Draw(canvas, "RGBA")

    font_eyebrow = _load_font(_FONT_CANDIDATES_REGULAR, 26)
    font_weekday = _load_font(_FONT_CANDIDATES_DISPLAY, 88)
    font_date = _load_font(_FONT_CANDIDATES_REGULAR, 52)
    font_ticker_label = _load_font(_FONT_CANDIDATES_DISPLAY, 30)
    font_delta = _load_font(_FONT_CANDIDATES_NUMBERS, 36)

    pad_x = 48
    top_y = 38

    # Subtle top eyebrow bar
    draw.text(
        (pad_x, top_y),
        "ULTRA NEWS  ·  DAILY BRIEF",
        font=font_eyebrow,
        fill=(226, 232, 240, 205),
    )
    time_text = created_at.strftime("%H:%M")
    time_bbox = draw.textbbox((0, 0), time_text, font=font_eyebrow)
    time_w = time_bbox[2] - time_bbox[0]
    draw.text(
        (COVER_WIDTH - pad_x - time_w, top_y),
        time_text,
        font=font_eyebrow,
        fill=(226, 232, 240, 180),
    )

    # Hero Russian weekday & date
    weekday_str, date_str = format_russian_date(created_at)
    draw.text(
        (pad_x, 94),
        weekday_str,
        font=font_weekday,
        fill=(255, 255, 255, 255),
    )
    draw.text(
        (pad_x, 200),
        date_str,
        font=font_date,
        fill=(222, 230, 242, 235),
    )

    # Clean hairline separator
    draw.line(
        [(pad_x, 294), (COVER_WIDTH - pad_x, 294)],
        fill=(255, 255, 255, 56),
        width=2,
    )

    # Large, thumbnail-legible market quote cards row
    card_count = max(1, len(quotes))
    gap = 20
    total_w = COVER_WIDTH - 2 * pad_x
    card_w = (total_w - gap * (card_count - 1)) // card_count
    card_h = 336
    card_y = 334
    card_pad_x = 26
    inner_w = card_w - 2 * card_pad_x

    for idx, quote in enumerate(quotes):
        cx = pad_x + idx * (card_w + gap)
        rect = (cx, card_y, cx + card_w, card_y + card_h)
        draw.rounded_rectangle(
            rect,
            radius=24,
            fill=(14, 19, 29, 200),
            outline=(255, 255, 255, 52),
            width=2,
        )

        # Label
        draw.text(
            (cx + card_pad_x, card_y + 28),
            quote.label,
            font=font_ticker_label,
            fill=(196, 210, 228, 235),
        )

        # Price (large bold, auto-fit to card inner width so big numbers never clip)
        price_font = _fit_font(
            draw,
            quote.price_text,
            _FONT_CANDIDATES_NUMBERS,
            max_size=62,
            max_width=inner_w,
            min_size=36,
        )
        price_bbox = draw.textbbox((0, 0), quote.price_text, font=price_font)
        price_h = price_bbox[3] - price_bbox[1]
        price_band_top = card_y + 94
        price_band_h = 92
        draw.text(
            (cx + card_pad_x, price_band_top + (price_band_h - price_h) // 2 - price_bbox[1]),
            quote.price_text,
            font=price_font,
            fill=(255, 255, 255, 255),
        )

        # Change % with crisp green/red arrow
        delta_y = card_y + 224
        if quote.change_pct is not None:
            is_up = quote.change_pct >= 0
            delta_color = (74, 222, 128, 255) if is_up else (248, 113, 113, 255)
            badge_bg = (22, 101, 52, 118) if is_up else (127, 29, 29, 128)
            pct_text = f"{quote.change_pct:+.2f}%"
            delta_font = _fit_font(
                draw,
                pct_text,
                _FONT_CANDIDATES_NUMBERS,
                max_size=38,
                max_width=inner_w - 64,
                min_size=24,
            )
            pct_bbox = draw.textbbox((0, 0), pct_text, font=delta_font)
            pct_w = pct_bbox[2] - pct_bbox[0]
            pct_h = pct_bbox[3] - pct_bbox[1]

            pill_x0 = cx + card_pad_x
            pill_y0 = delta_y
            arrow_size = 20
            pill_w = min(inner_w, 20 + arrow_size + 16 + pct_w + 22)
            pill_h = max(68, pct_h + 26)
            draw.rounded_rectangle(
                (pill_x0, pill_y0, pill_x0 + pill_w, pill_y0 + pill_h),
                radius=16,
                fill=badge_bg,
            )
            center_y = pill_y0 + pill_h // 2
            _draw_delta_arrow(
                draw,
                pill_x0 + 20,
                center_y,
                is_up=is_up,
                color=delta_color,
                size=arrow_size,
            )
            draw.text(
                (pill_x0 + 20 + arrow_size + 16, pill_y0 + (pill_h - pct_h) // 2 - pct_bbox[1]),
                pct_text,
                font=delta_font,
                fill=delta_color,
            )
        else:
            draw.text(
                (cx + card_pad_x, delta_y + 12),
                "н/д",
                font=font_delta,
                fill=(148, 163, 184, 190),
            )

    buf = io.BytesIO()
    canvas.convert("RGB").save(buf, format="JPEG", quality=90, optimize=True)
    return buf.getvalue()


async def build_daily_cover(
    client: httpx.AsyncClient,
    created_at: datetime,
) -> bytes:
    """Fetch live market quotes + random background and render the daily cover JPEG."""
    quotes, bg_bytes = await asyncio.gather(
        fetch_market_quotes(client),
        fetch_random_background(client),
    )
    return await asyncio.to_thread(render_cover_card, created_at, quotes, bg_bytes)
