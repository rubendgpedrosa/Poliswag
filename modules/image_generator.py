import asyncio
import base64
import contextlib
import dataclasses
import io
import os
import pathlib
import subprocess
import tempfile

import aiohttp
import imgkit
from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup
from PIL import Image

from modules import scan_areas, stat_card, week_board
from modules.account_card import build_card_view
from modules.config import Config
from modules.http_client import get_session
from modules.quest_map import draw_quest_map, fit_quest_map

STAT_CARD_TEMPLATE = "stat-card.html"
WEEK_BOARD_TEMPLATE = "week-board.html"
# The site's brand artwork (apps/landing/public/brand-header-400.webp), as PNG.
BRAND_ART = "brand-header-400.png"
# Banner images are scaled to twice the panel width (the 2x render).
_BANNER_WIDTH = stat_card.PANEL_W * stat_card.RENDER_SCALE
# The sprite area inside a tile (50px in the template), at the 2x render.
_ICON_SIZE = 50 * stat_card.RENDER_SCALE
# The week board's pictures are row thumbnails; 2x for the render.
_WEEK_IMAGE_WIDTH = week_board.THUMB_W * stat_card.RENDER_SCALE

# Static instances of the site's two typefaces, cut from the variable fonts in
# templates/shiny-leaderboard/ (rebuild command in docs/context/modules.md).
# Served from disk because a Google Fonts @import made every render depend on
# the network: a stall there failed the card and held up the 60s tick.
# wkhtmltoimage's Qt can't pick a variable font's axes, hence one file each.
FONTS_DIR = "fonts"
_FONT_FILES = (
    ("Figtree", 600, "figtree-600.ttf"),
    ("Figtree", 700, "figtree-700.ttf"),
    ("Figtree", 800, "figtree-800.ttf"),
    ("Figtree", 900, "figtree-900.ttf"),
    ("Bricolage Grotesque", 800, "bricolage-800.ttf"),
)

# What imgkit.from_string prepends to every source it pipes; kept so rendering
# from a file cannot change how a template without its own charset tag renders.
_CHARSET_META = '<meta charset="UTF-8">'

# A render takes about a second. One that hangs would keep its scheduler step
# open until the watchdog restarts the whole bot.
RENDER_TIMEOUT = 30


def _wkhtmltoimage(path, options):
    """imgkit.from_file to PNG bytes, with a time limit: imgkit has none."""
    result = subprocess.run(
        imgkit.IMGKit(path, "file", options=options).command(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=RENDER_TIMEOUT,  # kills the process
    )
    stderr = result.stderr.decode("utf-8", "replace")
    if result.returncode != 0 or "Error" in stderr:
        raise OSError(f"wkhtmltoimage failed ({result.returncode}): {stderr}")
    return result.stdout


def _recompress_png(data):
    """Losslessly re-encode a wkhtmltoimage PNG; the original bytes on failure.

    wkhtmltoimage writes barely compressed PNGs: the 2x account card comes out
    at ~5.8 MB and is re-uploaded every minute. Pillow's optimizer brings the
    same pixels to ~90 KB.
    """
    try:
        with Image.open(io.BytesIO(data)) as image:
            out = io.BytesIO()
            image.save(out, "PNG", optimize=True)
        return out.getvalue()
    except Exception:
        return data


def _data_uri(data, width=None, square=None):
    """Banners become JPEG; icons keep their transparency as PNG. `square`:
    fit the sprite, up or down, into a transparent square of that size, so
    a small source icon fills its tile like a large one."""
    with Image.open(io.BytesIO(data)) as image:
        alpha = image.mode in ("RGBA", "LA", "P")
        image = image.convert("RGBA" if alpha else "RGB")
        if alpha:
            # ScrapedDuck's icons sit small in a wide transparent margin:
            # crop to the sprite so it fills its tile.
            # On alpha alone (faint pixels ignored): transparent pixels
            # often still carry colour, which getbbox() would count.
            box = image.getchannel("A").point(lambda a: 255 if a > 16 else 0).getbbox()
            if box:
                image = image.crop(box)
        if square:
            scale = square / max(image.width, image.height)
            size = (
                max(1, round(image.width * scale)),
                max(1, round(image.height * scale)),
            )
            sprite = image.resize(size, Image.LANCZOS)
            image = Image.new("RGBA", (square, square), (0, 0, 0, 0))
            image.paste(sprite, ((square - size[0]) // 2, (square - size[1]) // 2))
            alpha = True
        if width and image.width > width:
            height = round(image.height * width / image.width)
            image = image.resize((width, height), Image.LANCZOS)
        out = io.BytesIO()
        if alpha:
            image.save(out, "PNG", optimize=True)
            kind = "png"
        else:
            image.save(out, "JPEG", quality=85)
            kind = "jpeg"
    return f"data:image/{kind};base64," + base64.b64encode(out.getvalue()).decode()


class ImageGenerator:
    def __init__(self, poliswag):
        self.poliswag = poliswag
        self.QUEST_MAP_URL = Config.QUEST_MAP_URL.rstrip("/")
        self.QUEST_MAP_STYLE = Config.QUEST_MAP_STYLE
        self.TEMPLATE_HTML_DIR = Config.TEMPLATE_HTML_DIR
        self.ACCOUNTS_TEMPLATE_HTML_FILE = Config.ACCOUNTS_TEMPLATE_HTML_FILE
        # Lazily-cached Jinja environment/templates — loaded and parsed from
        # disk once instead of on every render call (generate_image_from_
        # account_stats runs every 60s tick).
        self._env = None
        self._accounts_template = None
        self._stat_card_template = None
        self._brand_uri = None
        self._font_css = None

    def _get_env(self):
        if self._env is None:
            # Event names and bonuses come from ScrapedDuck, so values are
            # escaped; only markup we build ourselves is passed as Markup.
            self._env = Environment(
                loader=FileSystemLoader(self.TEMPLATE_HTML_DIR),
                autoescape=select_autoescape(["html"]),
            )
        return self._env

    def _fonts_dir(self):
        return os.path.abspath(os.path.join(self.TEMPLATE_HTML_DIR or "", FONTS_DIR))

    def _font_faces(self):
        """The @font-face rules for the local fonts, as Markup for the templates.

        file:// URLs: the page is rendered from a temp file, and wkhtmltoimage
        lets it read the fonts because _png_options allows their folder.
        """
        if self._font_css is None:
            fonts = pathlib.Path(self._fonts_dir())
            self._font_css = Markup(
                "\n".join(
                    f"@font-face {{ font-family: '{family}'; font-style: normal; "
                    f"font-weight: {weight}; "
                    f"src: url('{(fonts / name).as_uri()}') format('truetype'); }}"
                    for family, weight, name in _FONT_FILES
                )
            )
        return self._font_css

    def _png_options(self, view):
        """wkhtmltoimage options for a card or board laid out by `view`.

        CSS is laid out at view["width"] x view["height"] and scaled by the
        template's CSS `zoom` (this wkhtmltoimage build ignores its --zoom
        flag), so the PNG is scale x larger and text stays sharp when Discord
        scales it down on phones. The height follows the layout: each view
        builder sums the same pixel constants the template's CSS uses.
        """
        return {
            "format": "png",
            "encoding": "UTF-8",
            "width": str(view["width"] * view["scale"]),
            "height": str(view["height"] * view["scale"]),
            "quality": "100",
            # Tested: works despite the unpatched-qt warning; else white margins.
            "transparent": "",
            # No javascript-delay: the templates run no JavaScript, and the
            # second it added only gave web fonts time to arrive.
            # 0.12.6 blocks local file access by default; the fonts' folder is
            # the only one the page may read.
            "allow": self._fonts_dir(),
            "quiet": "",
        }

    async def _render_png(self, html_content, options, error_label):
        # Renders from a file we own rather than imgkit.from_string, which
        # pipes through stdin -- and wkhtmltoimage 0.12.6 spools stdin into
        # /tmp/wktemp-<uuid>.html and never deletes it, even on a clean exit.
        # That leaked one file per render, ~1440 a day on the 60s account tick.
        # The charset tag is the one imgkit prepends to every string source, so
        # wkhtmltoimage still receives byte-identical input.
        handle, path = tempfile.mkstemp(suffix=".html", prefix="poliswag-render-")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as page:
                page.write(_CHARSET_META + html_content)
            return await asyncio.to_thread(_wkhtmltoimage, path, options)
        except Exception as e:
            self.poliswag.utility.log_to_file(
                f"Error generating {error_label}: {e}", "ERROR"
            )
            return None
        finally:
            with contextlib.suppress(OSError):
                os.unlink(path)

    async def generate_image_from_account_stats(self, pools, area_performance=None):
        """Render the account card for `pools` (AccountMonitor.get_pool_stats)."""
        if self._accounts_template is None:
            self._accounts_template = self._get_env().get_template(
                self.ACCOUNTS_TEMPLATE_HTML_FILE
            )
        view = build_card_view(pools, area_performance, self._brand())
        html_content = self._accounts_template.render(
            **view, font_faces=self._font_faces()
        )
        png = await self._render_png(
            html_content, self._png_options(view), "account image"
        )
        if not png:
            return png
        return await asyncio.to_thread(_recompress_png, png)

    async def _inline(self, url, width=None, square=None):
        """An image as a data: URI (scaled down to `width` if given), or "".

        Inlined rather than left for wkhtmltoimage to fetch: a slow CDN then
        can't leave a blank banner, and the PNG doesn't depend on its timing.
        """
        if not url or not url.startswith("http"):
            return ""
        try:
            async with get_session().get(
                url, timeout=aiohttp.ClientTimeout(total=10)
            ) as response:
                response.raise_for_status()
                data = await response.read()
            return await asyncio.to_thread(_data_uri, data, width, square)
        except Exception as error:
            self.poliswag.utility.log_to_file(
                f"Stat board image {url} unavailable: {error}", "WARNING"
            )
            return ""

    async def _inline_card(self, card):
        """The card with its banner and Pokémon icons inlined."""
        icons = [image for _name, image, _shiny in card.pokemon]
        banner, *inlined = await asyncio.gather(
            self._inline(card.image, _BANNER_WIDTH),
            *(self._inline(icon, square=_ICON_SIZE) for icon in icons),
        )
        pokemon = tuple(
            (name, icon, shiny)
            for (name, _image, shiny), icon in zip(card.pokemon, inlined)
        )
        return dataclasses.replace(card, image=banner, pokemon=pokemon)

    def _brand(self):
        if self._brand_uri is None:
            path = os.path.join(self.TEMPLATE_HTML_DIR or "", BRAND_ART)
            try:
                with open(path, "rb") as art:
                    self._brand_uri = (
                        "data:image/png;base64," + base64.b64encode(art.read()).decode()
                    )
            except OSError:
                self._brand_uri = ""
        return self._brand_uri

    async def generate_stat_board(self, cards, heading, date=""):
        """PNG bytes of one stat board (modules.stat_card), or None."""
        if self._stat_card_template is None:
            self._stat_card_template = self._get_env().get_template(STAT_CARD_TEMPLATE)
        cards = await asyncio.gather(*(self._inline_card(card) for card in cards))
        view = stat_card.build_board_view(cards, heading, date, self._brand())
        html_content = self._stat_card_template.render(
            **view, font_faces=self._font_faces()
        )
        png = await self._render_png(
            html_content, self._png_options(view), "stat board"
        )
        if not png:
            return png
        return await asyncio.to_thread(_recompress_png, png)

    async def generate_week_board(self, events, now):
        """PNG bytes of the weekly calendar (modules.week_board), or None,
        also when the week has nothing to show."""
        images = await asyncio.gather(
            *(self._inline(e.image, _WEEK_IMAGE_WIDTH) for e in events)
        )
        events = [
            dataclasses.replace(event, image=image)
            for event, image in zip(events, images)
        ]
        view = week_board.build_week_view(events, now, self._brand())
        if view is None:
            return None
        html_content = (
            self._get_env()
            .get_template(WEEK_BOARD_TEMPLATE)
            .render(**view, font_faces=self._font_faces())
        )
        png = await self._render_png(
            html_content, self._png_options(view), "week board"
        )
        if not png:
            return png
        return await asyncio.to_thread(_recompress_png, png)

    async def generate_static_map_for_group_of_quests(self, pokestops, area=None):
        quest_map = fit_quest_map(pokestops, self.QUEST_MAP_STYLE)
        if quest_map is None:
            return None
        try:
            async with get_session().post(
                f"{self.QUEST_MAP_URL}/staticmap",
                json=quest_map.payload,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as response:
                response.raise_for_status()
                image_bytes = await response.read()
            return await asyncio.to_thread(
                draw_quest_map,
                image_bytes,
                quest_map,
                scan_areas.color_for(area),
            )
        except Exception as error:
            self.poliswag.utility.log_to_file(
                f"Error generating quest map: {error}", "ERROR"
            )
            # A map outage must still let the user receive the quest list.
            return None
