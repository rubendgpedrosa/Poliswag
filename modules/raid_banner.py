"""The picture on top of a zone's raid board: its name and this week's bosses."""

import io
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont

WIDTH, HEIGHT = 1100, 560
_EMPTY_HEIGHT = 230  # without a boss: only the title
# The site's dark surfaces, as on the bot's other images (templates/stat-card.html).
_WALL, _FLOOR, _LINE = "#0c131d", "#161e2a", "#262e3b"
_INK, _MUTED = "#f1f5fc", "#a7b0be"
_FLOOR_Y = 420
_TEMPLATES = Path(__file__).resolve().parents[1] / "templates"
_FONTS = _TEMPLATES / "fonts"
_BRAND, _BRAND_SIZE = _TEMPLATES / "brand-header-400.png", 400
MAX_BOSSES = 5


def _font(name, size):
    return ImageFont.truetype(str(_FONTS / name), size)


def _sprite(data, height):
    """The drawing alone, without the empty margin of its file."""
    with Image.open(io.BytesIO(data)) as source:
        image = source.convert("RGBA")
    box = image.getchannel("A").point(lambda a: 255 if a > 16 else 0).getbbox()
    if box:
        image = image.crop(box)
    scale = min(height / image.height, height * 1.25 / image.width)
    return image.resize(
        (max(1, round(image.width * scale)), max(1, round(image.height * scale))),
        Image.LANCZOS,
    )


def _draw_brand(canvas):
    """The brand mark in the corner, as on the site: large, cut off, at 18%, and
    fading out to the left so that a long title stays clear."""
    with Image.open(_BRAND) as source:
        art = source.convert("RGBA").resize((_BRAND_SIZE, _BRAND_SIZE))
    faint = art.getchannel("A").point(lambda a: int(a * 0.18))
    fade = Image.linear_gradient("L").rotate(90).resize(art.size)
    corner = (WIDTH - _BRAND_SIZE + 60, -90)
    canvas.paste(art, corner, ImageChops.multiply(faint, fade))


def draw_banner(title, subtitle, sprites) -> bytes:
    """PNG bytes. `sprites` are image files, the most important first."""
    height = HEIGHT if sprites else _EMPTY_HEIGHT
    canvas = Image.new("RGB", (WIDTH, height), _WALL)
    _draw_brand(canvas)
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((0, _FLOOR_Y, WIDTH, HEIGHT), fill=_FLOOR)
    draw.line((0, _FLOOR_Y, WIDTH, _FLOOR_Y), fill=_LINE, width=2)
    draw.text((48, 36), title, font=_font("bricolage-800.ttf", 84), fill=_INK)
    draw.text((50, 142), subtitle, font=_font("figtree-600.ttf", 40), fill=_MUTED)
    sprites = sprites[:MAX_BOSSES]
    if sprites:
        # Equal columns, so no boss stands in front of another one.
        column = (WIDTH - 48) / len(sprites)
        height = min(300, round(column * 1.05))
        for index, data in enumerate(sprites):
            image = _sprite(data, height)
            if image.width > column:
                image = image.resize(
                    (round(column), round(image.height * column / image.width)),
                    Image.LANCZOS,
                )
            x = round(24 + column * (index + 0.5) - image.width / 2)
            canvas.paste(image, (x, HEIGHT - 36 - image.height), image)
    out = io.BytesIO()
    canvas.save(out, "PNG", optimize=True)
    return out.getvalue()
