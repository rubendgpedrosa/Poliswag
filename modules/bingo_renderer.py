"""Pillow renderer for Community Day Bingo cards in the PoGoLeiria design system.

Follows the exact tokens, typography and frame of `templates/_board-base.css`,
`templates/stat-card.html` and `modules/reply_images.py`:
  tone ramp  #01040A (bg) -> #0C131D (card) -> #161E2A (sunken), hairline #262E3B
  ink        #F1F5FC / #D3DAE4 / #A7B0BE / #778190
  accents    ember #B6322B / #E36654 (main), gold #F4CC64 (rewards, shinies, chase)
  type       Bricolage Grotesque 800 for figures/CPs, Figtree 600–900 for UI copy
Rendered at 2x (1120 px wide) for crisp text and hairlines on mobile and desktop.
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

from modules.bingo_icons import RGB
from modules.bingo_models import FEMALE_SYMBOL, MALE_SYMBOL, Card

TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"
ASSETS = TEMPLATES_DIR / "bingo"
FONTS_DIR = TEMPLATES_DIR / "fonts"
BRAND_ART_PATH = TEMPLATES_DIR / "brand-header-400.png"

SCALE = 2
WIDTH = 560  # logical px -> 1120 px PNG
PAD = 24
INNER_W = WIDTH - PAD * 2  # 512

# PoGoLeiria colour tokens
BG: RGB = (1, 4, 10)  # #01040A
CARD: RGB = (12, 19, 29)  # #0C131D
CARD_ALT: RGB = (17, 25, 38)  # #111926
SUNKEN: RGB = (22, 30, 42)  # #161E2A
HAIR: RGB = (38, 46, 59)  # #262E3B
INK: RGB = (241, 245, 252)  # #F1F5FC
INK2: RGB = (211, 218, 228)  # #D3DAE4
INK3: RGB = (167, 176, 190)  # #A7B0BE
INK4: RGB = (119, 129, 144)  # #778190
EMBER: RGB = (182, 50, 43)  # #B6322B
EMBER_LEAD: RGB = (227, 102, 84)  # #E36654
EMBER_DARK: RGB = (104, 18, 15)  # #68120F
GOLD: RGB = (244, 204, 100)  # #F4CC64
GOLD_BG: RGB = (28, 24, 14)
GOLD_BORDER: RGB = (122, 102, 48)
MALE_TINT: RGB = (110, 175, 255)
FEMALE_TINT: RGB = (244, 128, 176)

TAGS = ("XXS", "XS", "XL", "XXL")
CHASE_TAGS = ("XXL", "XXS")


@dataclass
class AttackAsset:
    evolution: Image.Image | None
    move_name: str
    move_icon: Image.Image | None
    owner: int = 0
    category: str = "charged"


@dataclass
class LineupRow:
    icon: Image.Image | None
    label: str
    cps: dict[int, int]


@dataclass
class RenderAssets:
    title: str = "Community Day Bingo"
    date_label: str = ""
    event_kicker: str = "Dia da Comunidade"
    left: list[Image.Image] = field(default_factory=list)
    right: list[Image.Image] = field(default_factory=list)
    day_labels: tuple[str, str] | None = None
    centre: list[Image.Image] = field(default_factory=list)
    cell_sprites: dict[int, Image.Image] = field(default_factory=dict)
    colours: list[RGB] = field(default_factory=list)
    hero: Image.Image | None = None
    attacks: list[AttackAsset] = field(default_factory=list)
    cp_tables: list[dict[int, int]] = field(default_factory=list)
    type_icons: list[list[Image.Image]] = field(default_factory=list)
    marker: str = "type"
    column_genders: list[str | None] = field(default_factory=list)
    lineup: list[LineupRow] = field(default_factory=list)
    lineup_more: int = 0


def _s(value: float) -> int:
    return int(round(value * SCALE))


@lru_cache(maxsize=64)
def _font(name: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONTS_DIR / name), _s(size))


def fig_font(size: int) -> ImageFont.FreeTypeFont:
    return _font("bricolage-800.ttf", size)


def ui_font(size: int, weight: int = 700) -> ImageFont.FreeTypeFont:
    file_map = {
        600: "figtree-600.ttf",
        700: "figtree-700.ttf",
        800: "figtree-800.ttf",
        900: "figtree-900.ttf",
    }
    return _font(file_map.get(weight, "figtree-700.ttf"), size)


@lru_cache(maxsize=32)
def _asset(path: str) -> Image.Image | None:
    full = ASSETS / path
    if not full.exists():
        return None
    return Image.open(full).convert("RGBA")


def _fit_sprite(image: Image.Image, width: int, height: int) -> Image.Image:
    bbox = image.getbbox()
    cropped = image.crop(bbox) if bbox else image
    ratio = min(_s(width) / max(1, cropped.width), _s(height) / max(1, cropped.height))
    return cropped.resize(
        (max(1, int(cropped.width * ratio)), max(1, int(cropped.height * ratio))),
        Image.LANCZOS,
    )


def _put_centered(
    canvas: Image.Image, layer: Image.Image, cx: float, cy: float
) -> None:
    canvas.alpha_composite(
        layer, (int(round(cx - layer.width / 2)), int(round(cy - layer.height / 2)))
    )


def _caps_width(
    draw: ImageDraw.ImageDraw, text: str, size: int, spacing: float = 1.1
) -> float:
    font = ui_font(size, 800)
    up = text.upper()
    if not up:
        return 0.0
    return sum(draw.textlength(ch, font=font) for ch in up) + _s(spacing) * (
        len(up) - 1
    )


def _caps(
    draw: ImageDraw.ImageDraw,
    xy: tuple[float, float],
    text: str,
    size: int,
    fill: RGB,
    spacing: float = 1.1,
    center: bool = False,
) -> float:
    font = ui_font(size, 800)
    x, y = xy
    if center:
        x -= _caps_width(draw, text, size, spacing) / 2
    for ch in text.upper():
        draw.text((x, y), ch, font=font, fill=fill, anchor="lm")
        x += draw.textlength(ch, font=font) + _s(spacing)
    return x


def _fit_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    max_px: float,
    start_size: int,
    min_size: int = 10,
    *,
    is_figure: bool = False,
    weight: int = 800,
) -> tuple[ImageFont.FreeTypeFont, str]:
    size = start_size
    while size >= min_size:
        font = fig_font(size) if is_figure else ui_font(size, weight)
        if draw.textlength(text, font=font) <= max_px:
            return font, text
        size -= 1
    font = fig_font(min_size) if is_figure else ui_font(min_size, weight)
    clipped = text
    while len(clipped) > 3 and draw.textlength(clipped + "…", font=font) > max_px:
        clipped = clipped[:-1]
    return font, clipped + "…"


def _lit_card(
    canvas: Image.Image,
    box: tuple[int, int, int, int],
    *,
    radius: int = 16,
    fill: RGB = CARD,
    outline: RGB = HAIR,
) -> None:
    """PoGoLeiria card: surface + 1px hairline + subtle top .lit highlight."""
    x0, y0, x1, y1 = box
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle(
        box, radius=_s(radius), fill=fill, outline=outline, width=_s(1)
    )
    # Subtle 1px inset top highlight (.lit = rgba(255, 255, 255, 0.07))
    lit = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    ld = ImageDraw.Draw(lit)
    inset = _s(max(radius - 4, 6))
    ld.line(
        [(x0 + inset, y0 + _s(1)), (x1 - inset, y0 + _s(1))],
        fill=(255, 255, 255, 20),
        width=_s(1),
    )
    canvas.alpha_composite(lit)


def _dot(draw: ImageDraw.ImageDraw, cx: float, cy: float, r: float, fill: RGB) -> None:
    rr = _s(r)
    draw.ellipse((cx - rr, cy - rr, cx + rr, cy + rr), fill=fill)


def _sparkle(
    draw: ImageDraw.ImageDraw, cx: float, cy: float, r: float, fill: RGB = GOLD
) -> None:
    rr = _s(r)
    k = rr * 0.28
    draw.polygon(
        [
            (cx, cy - rr),
            (cx + k, cy - k),
            (cx + rr, cy),
            (cx + k, cy + k),
            (cx, cy + rr),
            (cx - k, cy + k),
            (cx - rr, cy),
            (cx - k, cy - k),
        ],
        fill=fill,
    )


def _board(
    height: int, kicker: str = "Community Day Bingo"
) -> tuple[Image.Image, ImageDraw.ImageDraw]:
    """PoGoLeiria outer board frame: #01040A, 24px radius, brand art at 18%, wordmark | kicker."""
    w, h = _s(WIDTH), _s(height)
    image = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(
        (0, 0, w - 1, h - 1), radius=_s(24), fill=BG, outline=HAIR, width=_s(1)
    )
    if BRAND_ART_PATH.exists():
        try:
            art = (
                Image.open(BRAND_ART_PATH)
                .convert("RGBA")
                .resize((_s(220), _s(220)), Image.LANCZOS)
            )
            alpha = art.getchannel("A").point(lambda a: int(a * 0.18))
            art.putalpha(alpha)
            layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
            layer.paste(art, (w - _s(230), _s(-40)), art)
            fade = Image.new("RGBA", (_s(140), _s(180)), (0, 0, 0, 0))
            fd = ImageDraw.Draw(fade)
            for x in range(fade.width):
                a = int(255 * (1 - x / fade.width))
                fd.line((x, 0, x, fade.height), fill=BG + (a,))
            layer.alpha_composite(fade, (w - _s(230), 0))
            mask = Image.new("L", image.size, 0)
            ImageDraw.Draw(mask).rounded_rectangle(
                (0, 0, w - 1, h - 1), radius=_s(24), fill=255
            )
            clipped = Image.new("RGBA", image.size, (0, 0, 0, 0))
            clipped.paste(layer, (0, 0), mask)
            image.alpha_composite(clipped)
        except OSError:
            pass

    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(
        (0, 0, w - 1, h - 1), radius=_s(24), outline=HAIR, width=_s(1)
    )

    # Wordmark | kicker (matches templates/_board-base.css + reply_images.py)
    x = _s(PAD)
    cy = _s(PAD + 16)
    word = ui_font(20, 900)
    draw.text((x, cy), "POGOLEIRIA", font=word, fill=INK, anchor="lm")
    x += draw.textlength("POGOLEIRIA", font=word) + _s(14)
    draw.line((x, cy - _s(9), x, cy + _s(9)), fill=HAIR, width=_s(1))
    x += _s(14)
    _dot(draw, x + _s(3), cy, 3.2, EMBER_LEAD)
    _caps(draw, (x + _s(12), cy), kicker, 10, INK3, spacing=1.1)
    return image, draw


def _rounded_banner(
    image: Image.Image, width: int, height: int, radius: int, fade_to: RGB
) -> Image.Image:
    """Cover-fit banner image with rounded top corners and vertical fade to card surface."""
    pw, ph = _s(width), _s(height)
    fitted = ImageOps.fit(image.convert("RGB"), (pw, ph), Image.LANCZOS).convert("RGBA")
    # Smooth gradient fade into CARD across the lower 70%
    grad = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
    gd = ImageDraw.Draw(grad)
    fade_start = int(ph * 0.22)
    span = max(1, ph - fade_start)
    for y in range(fade_start, ph):
        t = (y - fade_start) / span
        a = int(255 * (t**1.35))
        gd.line((0, y, pw, y), fill=fade_to + (a,))
    # Slight top darken so pills stay ultra legible
    for y in range(int(ph * 0.35)):
        t = 1 - y / max(1, ph * 0.35)
        gd.line((0, y, pw, y), fill=(1, 4, 10, int(115 * t)))
    fitted.alpha_composite(grad)

    mask = Image.new("L", (pw, ph), 0)
    md = ImageDraw.Draw(mask)
    md.rounded_rectangle((0, 0, pw, ph + _s(radius)), radius=_s(radius), fill=255)
    out = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
    out.paste(fitted, (0, 0), mask)
    return out


def _ember_banner(width: int, height: int, radius: int) -> Image.Image:
    """Fallback signature PoGoLeiria ember gradient banner when no news artwork is set."""
    pw, ph = _s(width), _s(height)
    grad = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
    gd = ImageDraw.Draw(grad)
    for y in range(ph):
        t = y / max(1, ph - 1)
        r = int(EMBER_DARK[0] * (1 - t) + CARD[0] * t)
        g = int(EMBER_DARK[1] * (1 - t) + CARD[1] * t)
        b = int(EMBER_DARK[2] * (1 - t) + CARD[2] * t)
        gd.line((0, y, pw, y), fill=(r, g, b, 255))
    mask = Image.new("L", (pw, ph), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, pw, ph + _s(radius)), radius=_s(radius), fill=255
    )
    out = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
    out.paste(grad, (0, 0), mask)
    return out


def _pill(
    canvas: Image.Image,
    x: float,
    cy: float,
    text: str,
    *,
    fill: tuple[int, int, int, int] = (1, 4, 10, 200),
    outline: RGB = HAIR,
    text_fill: RGB = INK,
    dot_fill: RGB | None = None,
    font_size: int = 10,
    uppercase: bool = True,
    align_right: bool = False,
) -> float:
    font = ui_font(font_size, 800 if uppercase else 700)
    label = text.upper() if uppercase else text
    draw = ImageDraw.Draw(canvas)
    tw = draw.textlength(label, font=font)
    dot_space = _s(12) if dot_fill is not None else 0
    pad_x = _s(10)
    h = _s(22)
    w = pad_x * 2 + dot_space + tw
    x0 = (x - w) if align_right else x
    y0 = cy - h / 2
    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    od.rounded_rectangle(
        (x0, y0, x0 + w, y0 + h),
        radius=h / 2,
        fill=fill,
        outline=outline + (255,),
        width=_s(1),
    )
    canvas.alpha_composite(overlay)
    draw = ImageDraw.Draw(canvas)
    tx = x0 + pad_x
    if dot_fill is not None:
        _dot(draw, tx + _s(3), cy, 3.0, dot_fill)
        tx += dot_space
    draw.text((tx, cy), label, font=font, fill=text_fill, anchor="lm")
    return w


_EN_TO_PT_MONTHS = (
    ("January", "Janeiro"),
    ("February", "Fevereiro"),
    ("March", "Março"),
    ("April", "Abril"),
    ("May", "Maio"),
    ("June", "Junho"),
    ("July", "Julho"),
    ("August", "Agosto"),
    ("September", "Setembro"),
    ("October", "Outubro"),
    ("November", "Novembro"),
    ("December", "Dezembro"),
)


def _clean_title(title: str) -> str:
    """Localise official English Pokémon GO event titles cleanly to PT-PT."""
    out = title.replace("Community Day Classic:", "CD Clássico:").replace(
        "Community Day:", "Dia da Comunidade:"
    )
    for en, pt in _EN_TO_PT_MONTHS:
        out = out.replace(en, pt)
    return out


class BingoCardRenderer:
    """PoGoLeiria design-system renderer for monthly (compact/extended) and year-end cards."""

    def __init__(self, year_end_hero_max_height: int = 148) -> None:
        self.year_end_hero_max_height = year_end_hero_max_height

    def generate(
        self, card: Card, assets: RenderAssets, extended: bool = False
    ) -> bytes:
        if card.layout == "monthly":
            image = self._monthly(card, assets, extended)
        else:
            image = self._year_end(card, assets)
        out = io.BytesIO()
        image.convert("RGBA").save(out, "PNG", optimize=True)
        return out.getvalue()

    # ---- Hero panel (shared by monthly; year-end uses a roundup variant) ----

    def _draw_monthly_hero(
        self, canvas: Image.Image, top_y: int, assets: RenderAssets
    ) -> int:
        has_attacks = bool(assets.attacks)
        banner_h = 104 if assets.hero is not None else 58
        body_h = 98 if has_attacks else 78
        total_h = banner_h + body_h
        x0, y0, x1, y1 = _s(PAD), _s(top_y), _s(WIDTH - PAD), _s(top_y + total_h)

        _lit_card(canvas, (x0, y0, x1, y1), radius=20, fill=CARD, outline=HAIR)
        banner = (
            _rounded_banner(assets.hero, INNER_W - 2, banner_h, 19, CARD)
            if assets.hero is not None
            else _ember_banner(INNER_W - 2, banner_h, 19)
        )
        canvas.alpha_composite(banner, (x0 + _s(1), y0 + _s(1)))
        # Re-stroke hairline around the panel
        draw = ImageDraw.Draw(canvas)
        draw.rounded_rectangle(
            (x0, y0, x1, y1), radius=_s(20), outline=HAIR, width=_s(1)
        )

        # Top pills on banner
        _pill(
            canvas,
            x0 + _s(14),
            y0 + _s(22),
            assets.event_kicker or "Dia da Comunidade",
            dot_fill=EMBER_LEAD,
            font_size=10,
        )
        if assets.date_label:
            _pill(
                canvas,
                x1 - _s(14),
                y0 + _s(22),
                assets.date_label,
                text_fill=INK2,
                font_size=10,
                uppercase=False,
                align_right=True,
            )

        # Right side: Pokémon showcase tiles (normal + shiny or dual forms)
        showcase: list[tuple[Image.Image, bool]] = []
        if len(assets.left) == 1 and len(assets.right) == 1 and len(assets.centre) == 1:
            showcase = [(assets.left[0], False), (assets.right[0], True)]
        else:
            for sp in (assets.left + assets.right)[:3]:
                showcase.append((sp, False))

        tile_sz = 62
        tile_gap = 8
        tiles_w = (
            len(showcase) * tile_sz + max(0, len(showcase) - 1) * tile_gap
            if showcase
            else 0
        )
        tile_y0 = y0 + _s(banner_h + (body_h - tile_sz) / 2)
        tile_x = x1 - _s(16 + tiles_w)
        for idx, (sp, is_shiny) in enumerate(showcase):
            tx0 = tile_x + _s(idx * (tile_sz + tile_gap))
            ty0 = tile_y0
            tx1 = tx0 + _s(tile_sz)
            ty1 = ty0 + _s(tile_sz)
            _lit_card(
                canvas,
                (int(tx0), int(ty0), int(tx1), int(ty1)),
                radius=12,
                fill=SUNKEN,
                outline=GOLD_BORDER if is_shiny else HAIR,
            )
            _put_centered(
                canvas,
                _fit_sprite(sp, tile_sz - 10, tile_sz - 10),
                (tx0 + tx1) / 2,
                (ty0 + ty1) / 2,
            )
            if is_shiny:
                _dot(ImageDraw.Draw(canvas), tx1 - _s(8), ty0 + _s(8), 3.6, GOLD)

        # Left side: Event title + attack chips
        draw = ImageDraw.Draw(canvas)
        text_left = x0 + _s(16)
        max_text_w = (
            (tile_x - _s(12) - text_left) if showcase else (x1 - _s(16) - text_left)
        )
        title = _clean_title(assets.title)
        t_font, t_text = _fit_text(
            draw, title, max_text_w, start_size=18, min_size=13, weight=800
        )
        title_cy = y0 + _s(banner_h + (26 if has_attacks else body_h / 2))
        draw.text((text_left, title_cy), t_text, font=t_font, fill=INK, anchor="lm")

        if has_attacks:
            chip_y = y0 + _s(banner_h + 62)
            chip_x = text_left
            for attack in assets.attacks[:2]:
                chip_w = self._draw_attack_pill(
                    canvas,
                    chip_x,
                    chip_y,
                    attack,
                    max_w=(
                        max_text_w
                        if len(assets.attacks) == 1
                        else (max_text_w - _s(8)) / 2
                    ),
                )
                chip_x += chip_w + _s(8)

        return top_y + total_h

    def _draw_attack_pill(
        self,
        canvas: Image.Image,
        x0: float,
        cy: float,
        attack: AttackAsset,
        max_w: float,
    ) -> float:
        h = _s(28)
        y0 = cy - h / 2
        draw = ImageDraw.Draw(canvas)
        lead = _s(8)
        if attack.evolution is not None:
            lead += _s(24)
        if attack.move_icon is not None:
            lead += _s(20)
        text_budget = max(_s(40), max_w - lead - _s(10))
        font, label = _fit_text(
            draw, attack.move_name, text_budget, start_size=12, min_size=9, weight=700
        )
        w = min(max_w, lead + draw.textlength(label, font=font) + _s(10))
        _lit_card(
            canvas,
            (int(x0), int(y0), int(x0 + w), int(y0 + h)),
            radius=10,
            fill=SUNKEN,
            outline=HAIR,
        )
        cx = x0 + _s(8)
        if attack.evolution is not None:
            _put_centered(
                canvas, _fit_sprite(attack.evolution, 22, 22), cx + _s(10), cy
            )
            cx += _s(24)
        if attack.move_icon is not None:
            _put_centered(canvas, _fit_sprite(attack.move_icon, 16, 16), cx + _s(8), cy)
            cx += _s(20)
        draw = ImageDraw.Draw(canvas)
        draw.text((cx, cy), label, font=font, fill=INK2, anchor="lm")
        return w

    # ---- Monthly 3x3 cells ----

    def _draw_clue_pill(
        self, canvas: Image.Image, cx: float, cy: float, extra: str
    ) -> None:
        draw = ImageDraw.Draw(canvas)
        if extra in (MALE_SYMBOL, FEMALE_SYMBOL):
            is_male = extra == MALE_SYMBOL
            label = "Macho" if is_male else "Fêmea"
            tint = MALE_TINT if is_male else FEMALE_TINT
            icon = _asset(f"icons/{'male' if is_male else 'female'}.png")
            font = ui_font(11, 800)
            tw = draw.textlength(label, font=font)
            icon_w = _s(18) if icon is not None else 0
            w = _s(18) + icon_w + tw
            h = _s(24)
            x0, y0 = cx - w / 2, cy - h / 2
            _lit_card(
                canvas,
                (int(x0), int(y0), int(x0 + w), int(y0 + h)),
                radius=12,
                fill=SUNKEN,
                outline=HAIR,
            )
            tx = x0 + _s(8)
            if icon is not None:
                _put_centered(canvas, _fit_sprite(icon, 14, 14), tx + _s(7), cy)
                tx += _s(18)
            ImageDraw.Draw(canvas).text(
                (tx, cy), label, font=font, fill=tint, anchor="lm"
            )
            return

        is_chase = extra in CHASE_TAGS
        font = ui_font(12, 800)
        tw = draw.textlength(extra, font=font)
        dot_w = _s(10) if is_chase else 0
        w = _s(22) + dot_w + tw
        h = _s(24)
        x0, y0 = cx - w / 2, cy - h / 2
        _lit_card(
            canvas,
            (int(x0), int(y0), int(x0 + w), int(y0 + h)),
            radius=12,
            fill=GOLD_BG if is_chase else SUNKEN,
            outline=GOLD_BORDER if is_chase else HAIR,
        )
        draw = ImageDraw.Draw(canvas)
        tx = x0 + _s(11)
        if is_chase:
            _dot(draw, tx + _s(2), cy, 2.8, GOLD)
            tx += dot_w
        draw.text(
            (tx, cy), extra, font=font, fill=GOLD if is_chase else INK2, anchor="lm"
        )

    def _draw_monthly_grid(
        self, canvas: Image.Image, top_y: int, card: Card, assets: RenderAssets
    ) -> int:
        gap = 10
        cell_w = (INNER_W - gap * 2) / 3  # 164
        cell_h = 108
        for index, cell in enumerate(card.cells):
            col, row = index % 3, index // 3
            x0 = _s(PAD + col * (cell_w + gap))
            y0 = _s(top_y + row * (cell_h + gap))
            x1 = x0 + _s(cell_w)
            y1 = y0 + _s(cell_h)
            cx, cy = (x0 + x1) / 2, (y0 + y1) / 2

            if cell.free:
                _lit_card(
                    canvas,
                    (int(x0), int(y0), int(x1), int(y1)),
                    radius=16,
                    fill=GOLD_BG,
                    outline=GOLD_BORDER,
                )
                draw = ImageDraw.Draw(canvas)
                _sparkle(draw, x0 + _s(20), y0 + _s(20), 6.5, GOLD)
                _sparkle(draw, x1 - _s(20), y0 + _s(24), 4.5, GOLD)
                _sparkle(draw, x0 + _s(28), y0 + _s(36), 3.2, GOLD)
                sprites = (
                    assets.right[:2]
                    if len(assets.centre) == 1 and assets.right
                    else assets.centre[:2]
                )
                if sprites:
                    slot = (cell_w - 28) / len(sprites)
                    for n, sp in enumerate(sprites):
                        sx = x0 + _s(14 + slot * (n + 0.5))
                        _put_centered(
                            canvas, _fit_sprite(sp, int(slot), 58), sx, y0 + _s(46)
                        )
                draw = ImageDraw.Draw(canvas)
                _caps(
                    draw,
                    (cx, y1 - _s(17)),
                    "SHINY · LIVRE",
                    9,
                    GOLD,
                    spacing=1.0,
                    center=True,
                )
                continue

            _lit_card(
                canvas,
                (int(x0), int(y0), int(x1), int(y1)),
                radius=16,
                fill=CARD,
                outline=HAIR,
            )
            draw = ImageDraw.Draw(canvas)
            # Subtle square index top-left (#1..#9)
            draw.text(
                (x0 + _s(11), y0 + _s(13)),
                f"#{index + 1}",
                font=ui_font(10, 800),
                fill=INK4,
                anchor="lm",
            )
            raw_cp = cell.lines[0].replace("CP:", "").strip() if cell.lines else ""
            cp_display = raw_cp.replace("-", "–")
            extras = cell.lines[1:]
            cp_cy = cy - _s(10) if extras else cy + _s(5)
            draw.text(
                (cx, cp_cy - _s(19)),
                "CP",
                font=ui_font(9, 800),
                fill=INK4,
                anchor="mm",
            )
            cp_font, cp_txt = _fit_text(
                draw,
                cp_display,
                _s(cell_w - 18),
                start_size=22,
                min_size=15,
                is_figure=True,
            )
            draw.text((cx, cp_cy + _s(2)), cp_txt, font=cp_font, fill=INK, anchor="mm")
            if extras:
                self._draw_clue_pill(canvas, cx, y1 - _s(23), extras[0])

        return top_y + cell_h * 3 + gap * 2

    # ---- Extended section (100% IV headlines + CP-by-level table or lineup) ----

    def _extended_height(self, assets: RenderAssets) -> int:
        if assets.lineup:
            extra_note = 24 if assets.lineup_more else 0
            return 16 + 24 + 30 + len(assets.lineup) * 44 + extra_note + 12
        if not assets.cp_tables:
            return 0
        # divider(16) + kicker(22) + headlines(78) + gap(12) + table(244)
        return 16 + 22 + 78 + 12 + 244

    def _draw_extended(
        self, canvas: Image.Image, top_y: int, assets: RenderAssets
    ) -> int:
        if not assets.cp_tables and not assets.lineup:
            return top_y
        draw = ImageDraw.Draw(canvas)
        y = top_y + 16
        draw.line((_s(PAD), _s(y), _s(WIDTH - PAD), _s(y)), fill=HAIR, width=_s(1))
        y += 14
        _dot(draw, _s(PAD + 3), _s(y), 3.2, EMBER_LEAD)
        _caps(draw, (_s(PAD + 12), _s(y)), "100% IV · CP MÁXIMO POR NÍVEL", 10, INK3)
        y += 16

        if assets.lineup:
            return self._draw_lineup(canvas, y, assets)

        tables = assets.cp_tables
        dual = len(tables) >= 2

        # 3 headline stat cards: Pesquisa 15, Raid/Ovo 20, Meteo 25
        gap = 10
        card_w = (INNER_W - gap * 2) / 3
        card_h = 74
        headlines = [
            (15, "PESQUISA · NÍV 15", "binoculars", INK3),
            (20, "RAID / OVO · NÍV 20", "egg_raid", INK3),
            (25, "METEO · NÍV 25", "wb", EMBER_LEAD),
        ]
        for idx, (lvl, label, icon_name, accent) in enumerate(headlines):
            x0 = _s(PAD + idx * (card_w + gap))
            y0 = _s(y)
            x1 = x0 + _s(card_w)
            y1 = y0 + _s(card_h)
            _lit_card(
                canvas,
                (int(x0), int(y0), int(x1), int(y1)),
                radius=14,
                fill=CARD,
                outline=HAIR,
            )
            icon = _asset(f"icons/{icon_name}.png")
            if icon is not None:
                _put_centered(
                    canvas, _fit_sprite(icon, 16, 14), x0 + _s(18), y0 + _s(18)
                )
            draw = ImageDraw.Draw(canvas)
            draw.text(
                (x0 + _s(31), y0 + _s(18)),
                label,
                font=ui_font(9, 800),
                fill=accent,
                anchor="lm",
            )
            if not dual:
                draw.text(
                    (x0 + _s(14), y0 + _s(50)),
                    str(tables[0].get(lvl, "")),
                    font=fig_font(26),
                    fill=INK,
                    anchor="lm",
                )
            else:
                v0, v1 = str(tables[0].get(lvl, "")), str(tables[1].get(lvl, ""))
                f_val = fig_font(19)
                draw.text(
                    (x0 + _s(14), y0 + _s(50)), v0, font=f_val, fill=INK, anchor="lm"
                )
                sep_x = (x0 + x1) / 2
                draw.line(
                    (sep_x, y0 + _s(36), sep_x, y0 + _s(62)), fill=HAIR, width=_s(1)
                )
                draw.text(
                    (sep_x + _s(10), y0 + _s(50)),
                    v1,
                    font=f_val,
                    fill=INK2,
                    anchor="lm",
                )

        # Draw column markers above table if dual
        y += card_h + 12
        table_h = 242
        tx0, ty0, tx1, ty1 = _s(PAD), _s(y), _s(WIDTH - PAD), _s(y + table_h)
        _lit_card(canvas, (tx0, ty0, tx1, ty1), radius=16, fill=CARD, outline=HAIR)

        col_w = INNER_W / 4  # 128 px per column
        header_h = 22 if dual else 8
        row_h = (table_h - header_h - 8) / 10
        lbl_font = ui_font(10 if dual else 11, 700)
        val_font = fig_font(12 if dual else 14)

        if dual:
            # Show distinguishing marker icons at top of each column's two subcolumns
            for col in range(4):
                cx0 = tx0 + _s(col * col_w)
                val_left = cx0 + _s(40)
                sub_w = (_s(col_w) - _s(44)) / 2
                for n in range(2):
                    mcx = val_left + sub_w * (n + 0.5)
                    mcy = ty0 + _s(13)
                    self._draw_col_marker(canvas, assets, n, mcx, mcy)

        draw = ImageDraw.Draw(canvas)
        for level in range(1, 36):
            col = (level - 1) // 10
            row = (level - 1) % 10
            rx0 = tx0 + _s(col * col_w + 4)
            rx1 = tx0 + _s((col + 1) * col_w - 4)
            ry0 = ty0 + _s(header_h + row * row_h)
            ry1 = ry0 + _s(row_h)
            if row % 2 == 1:
                draw.rounded_rectangle(
                    (rx0, ry0 + _s(1), rx1, ry1 - _s(1)), radius=_s(5), fill=CARD_ALT
                )
            mid_y = (ry0 + ry1) / 2
            draw.text(
                (rx0 + _s(6), mid_y),
                f"Nív {level}",
                font=lbl_font,
                fill=INK4,
                anchor="lm",
            )
            if not dual:
                draw.text(
                    (rx1 - _s(8), mid_y),
                    str(tables[0][level]),
                    font=val_font,
                    fill=INK,
                    anchor="rm",
                )
            else:
                sub_w = (rx1 - (rx0 + _s(38))) / 2
                draw.text(
                    (rx0 + _s(38) + sub_w - _s(3), mid_y),
                    str(tables[0][level]),
                    font=val_font,
                    fill=INK,
                    anchor="rm",
                )
                draw.text(
                    (rx1 - _s(4), mid_y),
                    str(tables[1][level]),
                    font=val_font,
                    fill=INK2,
                    anchor="rm",
                )

        # Vertical dividers between the 4 columns
        for col in range(1, 4):
            vx = tx0 + _s(col * col_w)
            draw.line((vx, ty0 + _s(8), vx, ty1 - _s(8)), fill=HAIR, width=_s(1))

        # Mega Evolve bonus callout in bottom-right slot (rows 5..9 of col 3)
        bx0 = tx0 + _s(3 * col_w + 8)
        bx1 = tx1 - _s(8)
        by0 = ty0 + _s(header_h + 5.4 * row_h)
        by1 = ty1 - _s(10)
        _lit_card(
            canvas,
            (int(bx0), int(by0), int(bx1), int(by1)),
            radius=12,
            fill=SUNKEN,
            outline=GOLD_BORDER,
        )
        draw = ImageDraw.Draw(canvas)
        bcx = (bx0 + bx1) / 2
        _dot(draw, bx0 + _s(13), by0 + _s(16), 3.0, GOLD)
        draw.text(
            (bx0 + _s(22), by0 + _s(16)),
            "BÓNUS MEGA",
            font=ui_font(9, 800),
            fill=GOLD,
            anchor="lm",
        )
        draw.text(
            (bcx, by0 + _s(38)),
            "Mega Evolui",
            font=ui_font(12, 800),
            fill=INK,
            anchor="mm",
        )
        draw.text(
            (bcx, by0 + _s(55)),
            "Mesmo tipo",
            font=ui_font(11, 700),
            fill=INK2,
            anchor="mm",
        )
        draw.text(
            (bcx, by0 + _s(72)),
            "Doce extra",
            font=ui_font(11, 700),
            fill=GOLD,
            anchor="mm",
        )

        return y + table_h

    def _draw_col_marker(
        self,
        canvas: Image.Image,
        assets: RenderAssets,
        col_idx: int,
        cx: float,
        cy: float,
    ) -> None:
        if assets.marker == "gender":
            sym = (
                assets.column_genders[col_idx]
                if col_idx < len(assets.column_genders)
                else None
            )
            icon = (
                _asset(f"icons/{'male' if sym == MALE_SYMBOL else 'female'}.png")
                if sym
                else None
            )
            if icon is not None:
                _put_centered(canvas, _fit_sprite(icon, 14, 14), cx, cy)
            return
        icons = (
            assets.type_icons[col_idx]
            if assets.marker != "none" and col_idx < len(assets.type_icons)
            else []
        )
        if not icons:
            return
        if len(icons) == 1:
            _put_centered(canvas, _fit_sprite(icons[0], 16, 16), cx, cy)
        else:
            _put_centered(canvas, _fit_sprite(icons[0], 13, 13), cx - _s(7), cy)
            _put_centered(canvas, _fit_sprite(icons[1], 13, 13), cx + _s(7), cy)

    def _draw_lineup(
        self, canvas: Image.Image, top_y: int, assets: RenderAssets
    ) -> int:
        levels = tuple(assets.lineup[0].cps)
        row_h = 44
        header_h = 28
        extra_h = 22 if assets.lineup_more else 0
        total_h = header_h + len(assets.lineup) * row_h + extra_h + 10
        x0, y0, x1, y1 = _s(PAD), _s(top_y), _s(WIDTH - PAD), _s(top_y + total_h)
        _lit_card(canvas, (x0, y0, x1, y1), radius=16, fill=CARD, outline=HAIR)

        draw = ImageDraw.Draw(canvas)
        val_xs = [_s(PAD + 260 + 62 * i) for i in range(len(levels))]
        for lvl, vx in zip(levels, val_xs):
            draw.text(
                (vx, y0 + _s(15)),
                f"NÍV {lvl}",
                font=ui_font(9, 800),
                fill=INK4,
                anchor="mm",
            )
        for idx, row in enumerate(assets.lineup):
            ry0 = y0 + _s(header_h + idx * row_h)
            ry1 = ry0 + _s(row_h)
            if idx % 2 == 1:
                draw.rounded_rectangle(
                    (x0 + _s(6), ry0 + _s(2), x1 - _s(6), ry1 - _s(2)),
                    radius=_s(8),
                    fill=CARD_ALT,
                )
            mid_y = (ry0 + ry1) / 2
            if row.icon is not None:
                _put_centered(canvas, _fit_sprite(row.icon, 32, 32), x0 + _s(28), mid_y)
            draw = ImageDraw.Draw(canvas)
            lf, ltxt = _fit_text(
                draw, row.label, _s(165), start_size=13, min_size=10, weight=700
            )
            draw.text((x0 + _s(52), mid_y), ltxt, font=lf, fill=INK2, anchor="lm")
            for lvl, vx in zip(levels, val_xs):
                draw.text(
                    (vx, mid_y),
                    str(row.cps[lvl]),
                    font=fig_font(15),
                    fill=INK,
                    anchor="mm",
                )
        if assets.lineup_more:
            draw.text(
                ((x0 + x1) / 2, y1 - _s(14)),
                f"+{assets.lineup_more} com atributos diferentes",
                font=ui_font(11, 700),
                fill=INK3,
                anchor="mm",
            )
        return top_y + total_h

    # ---- Monthly board assembly ----

    def _monthly(self, card: Card, assets: RenderAssets, extended: bool) -> Image.Image:
        head_h = 24 + 32 + 16  # 72
        has_attacks = bool(assets.attacks)
        hero_h = (104 if assets.hero is not None else 58) + (98 if has_attacks else 78)
        grid_h = 108 * 3 + 10 * 2  # 344
        ext_h = self._extended_height(assets) if extended else 0
        total_h = head_h + hero_h + 14 + grid_h + ext_h + PAD

        canvas, _ = _board(total_h, "Community Day Bingo")
        y = self._draw_monthly_hero(canvas, head_h, assets)
        y = self._draw_monthly_grid(canvas, y + 14, card, assets)
        if extended:
            self._draw_extended(canvas, y, assets)
        return canvas

    # ---- Year-end (December 3x4) board ----

    def _year_end(self, card: Card, assets: RenderAssets) -> Image.Image:
        columns = card.columns
        rows = len(card.cells) // columns
        head_h = 24 + 32 + 16  # 72
        banner_h = 120 if assets.hero is not None else 58
        strip_h = 68 if (assets.left or assets.right) else 44
        hero_total_h = banner_h + strip_h
        gap = 10
        cell_w = (INNER_W - gap * (columns - 1)) / columns
        cell_h = 112
        grid_h = rows * cell_h + (rows - 1) * gap
        total_h = head_h + hero_total_h + 14 + grid_h + PAD

        canvas, _ = _board(total_h, "Bingo de Dezembro")
        x0, y0, x1 = _s(PAD), _s(head_h), _s(WIDTH - PAD)
        y1 = _s(head_h + hero_total_h)
        _lit_card(canvas, (x0, y0, x1, y1), radius=20, fill=CARD, outline=HAIR)
        banner = (
            _rounded_banner(assets.hero, INNER_W - 2, banner_h, 19, CARD)
            if assets.hero is not None
            else _ember_banner(INNER_W - 2, banner_h, 19)
        )
        canvas.alpha_composite(banner, (x0 + _s(1), y0 + _s(1)))
        draw = ImageDraw.Draw(canvas)
        draw.rounded_rectangle(
            (x0, y0, x1, y1), radius=_s(20), outline=HAIR, width=_s(1)
        )

        _pill(
            canvas,
            x0 + _s(14),
            y0 + _s(22),
            "Especial de Dezembro",
            dot_fill=GOLD,
            font_size=10,
        )
        if assets.date_label:
            _pill(
                canvas,
                x1 - _s(14),
                y0 + _s(22),
                assets.date_label,
                text_fill=INK2,
                font_size=10,
                uppercase=False,
                align_right=True,
            )

        # Title on bottom of banner
        draw = ImageDraw.Draw(canvas)
        tf, ttxt = _fit_text(
            draw,
            _clean_title(assets.title),
            _s(INNER_W - 32),
            start_size=18,
            min_size=13,
            weight=800,
        )
        draw.text(
            (x0 + _s(16), y0 + _s(banner_h - 14)), ttxt, font=tf, fill=INK, anchor="lm"
        )

        # Day 1 / Day 2 sprite strips
        strip_cy = y0 + _s(banner_h + strip_h / 2)
        labels = assets.day_labels or ("Dia 1", "Dia 2")
        groups = [
            (labels[0], EMBER_LEAD, assets.left, x0 + _s(14)),
            (labels[1], GOLD, assets.right, (x0 + x1) / 2 + _s(8)),
        ]
        half_w = _s(INNER_W / 2 - 22)
        for day_lbl, dot_col, sprites, gx in groups:
            if not sprites:
                continue
            _dot(
                ImageDraw.Draw(canvas), gx + _s(3), y0 + _s(banner_h + 14), 3.0, dot_col
            )
            _caps(
                ImageDraw.Draw(canvas),
                (gx + _s(11), y0 + _s(banner_h + 14)),
                day_lbl,
                9,
                INK3,
            )
            shown = sprites[:7]
            step = min(_s(34), half_w / max(1, len(shown)))
            for idx, sp in enumerate(shown):
                _put_centered(
                    canvas,
                    _fit_sprite(sp, 30, 30),
                    gx + _s(16) + idx * step,
                    strip_cy + _s(10),
                )

        # 3x4 Grid
        grid_top = head_h + hero_total_h + 14
        for index, cell in enumerate(card.cells):
            col, row = index % columns, index // columns
            cx0 = _s(PAD + col * (cell_w + gap))
            cy0 = _s(grid_top + row * (cell_h + gap))
            cx1 = cx0 + _s(cell_w)
            cy1 = cy0 + _s(cell_h)
            cx = (cx0 + cx1) / 2

            if cell.placeholder:
                _lit_card(
                    canvas,
                    (int(cx0), int(cy0), int(cx1), int(cy1)),
                    radius=16,
                    fill=GOLD_BG,
                    outline=GOLD_BORDER,
                )
                draw = ImageDraw.Draw(canvas)
                _sparkle(draw, cx, cy0 + _s(44), 16, GOLD)
                _sparkle(draw, cx - _s(28), cy0 + _s(28), 7, GOLD)
                _sparkle(draw, cx + _s(26), cy0 + _s(58), 6, GOLD)
                _caps(
                    draw,
                    (cx, cy1 - _s(20)),
                    "SHINY · LIVRE",
                    9,
                    GOLD,
                    spacing=1.0,
                    center=True,
                )
                continue

            _lit_card(
                canvas,
                (int(cx0), int(cy0), int(cx1), int(cy1)),
                radius=16,
                fill=CARD,
                outline=HAIR,
            )
            sprite = assets.cell_sprites.get(index)
            if sprite is not None:
                _put_centered(
                    canvas, _fit_sprite(sprite, 34, 34), cx1 - _s(23), cy0 + _s(22)
                )
            draw = ImageDraw.Draw(canvas)
            draw.text(
                (cx0 + _s(10), cy0 + _s(13)),
                f"#{index + 1}",
                font=ui_font(9, 800),
                fill=INK4,
                anchor="lm",
            )
            if cell.label:
                nf, ntxt = _fit_text(
                    draw,
                    cell.label,
                    _s(cell_w - 50),
                    start_size=12,
                    min_size=9,
                    weight=800,
                )
                draw.text(
                    (cx0 + _s(10), cy0 + _s(29)), ntxt, font=nf, fill=INK2, anchor="lm"
                )
            raw_cp = (
                cell.lines[0].replace("CP:", "").strip().replace("-", "–")
                if cell.lines
                else ""
            )
            extras = cell.lines[1:]
            cp_y = cy0 + _s(60 if extras else 70)
            cf, ctxt = _fit_text(
                draw,
                raw_cp,
                _s(cell_w - 18),
                start_size=20,
                min_size=14,
                is_figure=True,
            )
            draw.text((cx, cp_y), ctxt, font=cf, fill=INK, anchor="mm")
            if extras:
                self._draw_clue_pill(canvas, cx, cy1 - _s(21), extras[0])

        return canvas
