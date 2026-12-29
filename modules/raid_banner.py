"""The picture on top of a zone's raid board: its name and this week's bosses."""

import io
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

WIDTH, HEIGHT = 1100, 560
_WALL, _FLOOR = "#6b1a13", "#4a100b"
_FLOOR_Y = 400
_FONTS = Path(__file__).resolve().parents[1] / "templates/fonts"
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


def draw_banner(title, subtitle, sprites) -> bytes:
    """PNG bytes. `sprites` are image files, the most important first."""
    canvas = Image.new("RGB", (WIDTH, HEIGHT), _WALL)
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((0, _FLOOR_Y, WIDTH, HEIGHT), fill=_FLOOR)
    draw.text((48, 36), title, font=_font("bricolage-800.ttf", 84), fill="#ffffff")
    draw.text((50, 142), subtitle, font=_font("figtree-600.ttf", 40), fill="#ffdcd5")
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
