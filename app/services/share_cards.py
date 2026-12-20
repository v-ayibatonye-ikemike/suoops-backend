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
