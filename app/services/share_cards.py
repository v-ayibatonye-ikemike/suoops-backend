"""Shareable product cards for WhatsApp Status, Instagram and TikTok.

Rendered with Pillow's built-in scalable font so no font files are needed in
the container. That font lacks ``₦`` and accented letters, so the naira sign is
drawn as a struck-through N and accents are removed.
"""

from __future__ import annotations

import io
import unicodedata
from decimal import Decimal

from PIL import Image, ImageDraw, ImageFont, ImageOps

SIZES = {"story": (1080, 1920), "square": (1080, 1080)}
INK, MUTED, PAPER = (17, 17, 17), (90, 90, 90), (255, 255, 255)


def _plain(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch) and ch.isprintable())


def _font(size: int):
    return ImageFont.load_default(size=size)


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, width: int, max_lines: int) -> list[str]:
    lines: list[str] = []
    for word in _plain(text).split():
        candidate = f"{lines[-1]} {word}" if lines else word
        if lines and draw.textlength(candidate, font=font) <= width:
            lines[-1] = candidate
        else:
            lines.append(word)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip(".") + "…"
    return lines


def _naira(draw: ImageDraw.ImageDraw, xy: tuple[int, int], amount: Decimal, font, fill) -> int:
    """Draw ₦amount; return the width used."""
    x, y = xy
    draw.text((x, y), "N", font=font, fill=fill)
    left, top, right, bottom = draw.textbbox((x, y), "N", font=font)
    stroke = max(3, (bottom - top) // 12)
    for frac in (0.42, 0.62):
        line_y = top + (bottom - top) * frac
        draw.line((left - stroke, line_y, right + stroke, line_y), fill=fill, width=stroke)
    number = f"{amount:,.2f}".removesuffix(".00")
    draw.text((right + stroke * 2, y), number, font=font, fill=fill)
    return int(right + stroke * 2 + draw.textlength(number, font=font) - x)


def _fit(image_bytes: bytes | None, box: tuple[int, int]) -> Image.Image | None:
    if not image_bytes:
        return None
    try:
        with Image.open(io.BytesIO(image_bytes)) as source:
            image = ImageOps.exif_transpose(source).convert("RGB")
            return ImageOps.contain(image, box)
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def render_card(
    *, layout: str, product_name: str, price: Decimal, original_price: Decimal | None,
    business_name: str, link: str, product_image: bytes | None, logo: bytes | None,
) -> bytes:
    import qrcode

    width, height = SIZES[layout]
    card = Image.new("RGB", (width, height), PAPER)
    draw = ImageDraw.Draw(card)
    margin = 72
    story = layout == "story"

    y = margin
    brand = _fit(logo, (120, 120))
    name_x = margin
    if brand is not None:
        card.paste(brand, (margin, y))
        name_x = margin + brand.width + 28
    for line in _wrap(draw, business_name, _font(44), width - name_x - margin, 2):
        draw.text((name_x, y + 8), line, font=_font(44), fill=INK)
        y += 54
    y = max(y, margin + (brand.height if brand else 0)) + 40

    qr_size = 300 if story else 230
    text_block = 330 if story else 230
    photo_box = (width - 2 * margin, height - y - qr_size - text_block - margin - 40)
    photo = _fit(product_image, photo_box)
    if photo is not None:
        card.paste(photo, ((width - photo.width) // 2, y))
        y += photo.height + 40
    else:
        initial = _plain(product_name)[:1].upper() or "?"
        draw.rectangle((margin, y, width - margin, y + photo_box[1]), fill=(240, 240, 240))
        draw.text((width // 2, y + photo_box[1] // 2), initial, font=_font(220), fill=MUTED, anchor="mm")
        y += photo_box[1] + 40

    for line in _wrap(draw, product_name, _font(64 if story else 52), width - 2 * margin, 2):
        draw.text((margin, y), line, font=_font(64 if story else 52), fill=INK)
        y += 78 if story else 64
    used = _naira(draw, (margin, y + 8), price, _font(84 if story else 68), INK)
    if original_price is not None and original_price > price:
        before_x = margin + used + 36
        before = _naira(draw, (before_x, y + 28), original_price, _font(44), MUTED)
        draw.line((before_x - 4, y + 56, before_x + before + 4, y + 56), fill=MUTED, width=4)

    code = qrcode.QRCode(box_size=10, border=1)
    code.add_data(link)
    code.make(fit=True)
    qr = code.make_image(fill_color="black", back_color="white").get_image().convert("RGB")
    qr = qr.resize((qr_size, qr_size), Image.Resampling.NEAREST)
    card.paste(qr, (width - margin - qr_size, height - margin - qr_size))
    caption = _wrap(draw, "Scan to order", _font(40), width - 3 * margin - qr_size, 1)[0]
    draw.text((margin, height - margin - qr_size // 2 - 50), caption, font=_font(40), fill=INK)
    short = link.split("://", 1)[-1].split("?", 1)[0]
    for index, line in enumerate(_wrap(draw, short.replace("/", " /"), _font(30), width - 3 * margin - qr_size, 2)):
        draw.text((margin, height - margin - qr_size // 2 + 10 + index * 38), line.replace(" /", "/"),
                  font=_font(30), fill=MUTED)

    output = io.BytesIO()
    card.save(output, format="PNG", optimize=True)
    return output.getvalue()


EVERGREEN, JADE = (11, 51, 24), (20, 181, 106)
_DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def hours_summary(hours: dict | None) -> str | None:
    """{"0": {"open": "09:00", "close": "17:00"}, ...} -> "Mon-Fri 09:00-17:00, Sat 10:00-16:00"."""
    if not hours:
        return None
    groups: list[tuple[int, int, str]] = []
    for day in range(7):
        slot = hours.get(str(day))
        if not slot:
            continue
        span = f"{slot['open']}-{slot['close']}"
        if groups and groups[-1][1] == day - 1 and groups[-1][2] == span:
            groups[-1] = (groups[-1][0], day, span)
        else:
            groups.append((day, day, span))
    parts = [
        f"{_DAYS[start]}{'' if start == end else '-' + _DAYS[end]} {span}" for start, end, span in groups
    ]
    return ", ".join(parts) or None


def render_store_card(
    *, layout: str, business_name: str, description: str | None, city: str | None, hours: str | None,
    link: str, logo: bytes | None, product_images: list[bytes],
) -> bytes:
    """The whole store on one card: brand, what they sell, a few products and a big 'Scan to order' QR."""
    import qrcode

    width, height = SIZES[layout]
    story = layout == "story"
    card = Image.new("RGB", (width, height), PAPER)
    draw = ImageDraw.Draw(card)
    margin = 72

    # Lay the header out first so the green band always fits its text.
    brand = _fit(logo, (200, 200) if story else (130, 130))
    title = _font(76 if story else 60)
    blurb = _font(36 if story else 30)
    title_lines = _wrap(draw, business_name, title, width - 2 * margin, 2)
    blurb_lines = _wrap(draw, description, blurb, width - 2 * margin, 2) if description else []
    title_step, blurb_step = (88, 46) if story else (70, 40)
    band = (
        margin + (brand.height + 44 if brand is not None else 0)
        + len(title_lines) * title_step + len(blurb_lines) * blurb_step + 48
    )
    draw.rectangle((0, 0, width, band), fill=EVERGREEN)
    y = margin
    if brand is not None:
        draw.rounded_rectangle(
            ((width - brand.width) // 2 - 12, y - 12, (width + brand.width) // 2 + 12, y + brand.height + 12),
            radius=24, fill=PAPER,
        )
        card.paste(brand, ((width - brand.width) // 2, y))
        y += brand.height + 44
    for line in title_lines:
        draw.text((width // 2, y), line, font=title, fill=PAPER, anchor="ma")
        y += title_step
    for line in blurb_lines:
        draw.text((width // 2, y + 6), line, font=blurb, fill=(200, 230, 210), anchor="ma")
        y += blurb_step
    y = band + 48

    details = [d for d in (city, hours) if d]
    for line in details:
        for wrapped in _wrap(draw, line, _font(34), width - 2 * margin, 2):
            draw.text((width // 2, y), wrapped, font=_font(34), fill=MUTED, anchor="ma")
            y += 46
    if details:
        y += 24

    qr_size = 420 if story else 300
    footer = qr_size + 150
    photos = [p for p in (_fit(image, (300, 300)) for image in product_images[:3]) if p is not None]
    if photos and height - footer - margin - y >= 260:
        gap = 24
        tile = min(
            300, (width - 2 * margin - gap * (len(photos) - 1)) // len(photos), height - footer - margin - y - 20
        )
        x = (width - (tile * len(photos) + gap * (len(photos) - 1))) // 2
        for photo in photos:
            square = ImageOps.fit(photo, (tile, tile))
            card.paste(square, (x, y))
            x += tile + gap

    code = qrcode.QRCode(box_size=10, border=1)
    code.add_data(link)
    code.make(fit=True)
    qr = code.make_image(fill_color="black", back_color="white").get_image().convert("RGB")
    qr = qr.resize((qr_size, qr_size), Image.Resampling.NEAREST)
    qr_top = height - margin - 110 - qr_size
    card.paste(qr, ((width - qr_size) // 2, qr_top))
    draw.text((width // 2, qr_top + qr_size + 24), "Scan to order", font=_font(48), fill=EVERGREEN, anchor="ma")
    short = link.split("://", 1)[-1]
    draw.text((width // 2, qr_top + qr_size + 84), short, font=_font(30), fill=JADE, anchor="ma")

    output = io.BytesIO()
    card.save(output, format="PNG", optimize=True)
    return output.getvalue()
