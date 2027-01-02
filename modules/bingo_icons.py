"""UICONS icon provider for Community Day Bingo (Pokémon sprites, type icons, hero art)."""

from __future__ import annotations

import colorsys
import io
import itertools
import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from modules.bingo_models import PokemonRef, type_icon_id
from modules.bingo_scraper import BingoHttpClient, HttpError, NotFoundError

LOGGER = logging.getLogger(__name__)

_30_DAYS = 30 * 24 * 3600
INDEX_TTL_S = 6 * 3600
SUBSTITUTE = "0.png"
ASSETS_DIR = Path(__file__).resolve().parents[1] / "templates" / "bingo"
TYPE_ICON_DIR = ASSETS_DIR / "type_icons"

RGB = tuple[int, int, int]
DEFAULT_COLOURS: list[RGB] = [(255, 205, 40), (50, 130, 235)]


def dominant_colour(image: Image.Image) -> RGB:
    """Average saturated pixels of a sprite, or all opaque pixels for grey sprites."""
    small = image.convert("RGBA").resize((48, 48), Image.BOX)
    raw = small.tobytes()
    pixels = [
        (raw[i], raw[i + 1], raw[i + 2], raw[i + 3])
        for i in range(0, len(raw), 4)
        if raw[i + 3] > 200
    ]
    if not pixels:
        return DEFAULT_COLOURS[0]
    vivid = []
    for r, g, b, _ in pixels:
        _, sat, val = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
        if sat > 0.3 and val > 0.3:
            vivid.append((r, g, b))
    chosen = (
        vivid if len(vivid) >= max(3, len(pixels) * 0.05) else [p[:3] for p in pixels]
    )
    return (
        sum(c[0] for c in chosen) // len(chosen),
        sum(c[1] for c in chosen) // len(chosen),
        sum(c[2] for c in chosen) // len(chosen),
    )


def shade(colour: RGB, factor: float) -> RGB:
    return (
        max(0, min(255, int(colour[0] * factor))),
        max(0, min(255, int(colour[1] * factor))),
        max(0, min(255, int(colour[2] * factor))),
    )


def bundled_type_icon(type_ref: str | int | None) -> Image.Image | None:
    icon_id = type_icon_id(type_ref) if type_ref is not None else None
    if icon_id is None:
        return None
    path = TYPE_ICON_DIR / f"{icon_id}.png"
    if not path.exists():
        return None
    return Image.open(path).convert("RGBA")


def normalise_uicons_base(url: str) -> str:
    """Normalise a UICONS repo root, index.json, /pokemon or github.com link."""
    url = url.strip().rstrip("/")
    tree = re.match(
        r"^https://github\.com/([^/]+)/([^/]+)/(?:tree|blob)/([^/]+)/?(.*)$", url
    )
    if tree:
        owner, repo, branch, path = tree.groups()
        url = f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}" + (
            f"/{path}" if path else ""
        )
    else:
        repo_only = re.match(r"^https://github\.com/([^/]+)/([^/]+?)(?:\.git)?$", url)
        if repo_only:
            owner, repo = repo_only.groups()
            url = f"https://raw.githubusercontent.com/{owner}/{repo}/HEAD"
    if url.endswith("/index.json"):
        url = url[: -len("/index.json")]
    if url.endswith("/pokemon"):
        url = url[: -len("/pokemon")]
    if not url.startswith("https://"):
        raise ValueError("O link UICONS tem de começar por https://")
    return url


@dataclass(frozen=True)
class IconIndex:
    folders: dict[str, frozenset[str]]

    @classmethod
    def from_json(cls, raw) -> IconIndex:
        folders: dict[str, frozenset[str]] = {}

        def walk(prefix: str, node) -> None:
            if isinstance(node, list):
                folders[prefix] = frozenset(x for x in node if isinstance(x, str))
            elif isinstance(node, dict):
                for key, child in node.items():
                    walk(f"{prefix}/{key}" if prefix else str(key), child)

        walk("", raw)
        if "pokemon" not in folders:
            raise ValueError("index.json sem pasta 'pokemon'")
        return cls(folders)

    def has(self, folder: str, name: str) -> bool:
        return name in self.folders.get(folder, frozenset())


def pokemon_candidates(
    dex: int,
    *,
    form: int | None = None,
    shiny: bool = False,
) -> list[str]:
    def options(prefix: str, value: int | None) -> list[str]:
        return [f"_{prefix}{value}", ""] if value else [""]

    combos = itertools.product(
        options("f", form),
        ["_s", ""] if shiny else [""],
    )
    names = [f"{dex}{''.join(parts)}.png" for parts in combos]
    return list(dict.fromkeys(names))


@dataclass(frozen=True)
class RepoReport:
    index_found: bool
    pokemon_icons: int
    shiny_icons: int
    substitute: bool
    type_icons: int
    sample_ok: bool

    @property
    def usable(self) -> bool:
        return self.index_found or self.sample_ok

    def summary(self) -> str:
        if self.index_found:
            sub = "presente" if self.substitute else "EM FALTA"
            text = (
                f"index.json encontrado: {self.pokemon_icons:,} ícones de Pokémon "
                f"({self.shiny_icons:,} shiny), tipos {self.type_icons}/18, "
                f"substituto 0.png {sub}."
            )
            if self.type_icons < 18:
                text += " Os tipos em falta usam o conjunto incluído no bot."
            return text
        return "Sem index.json; os ícones serão procurados um a um (mais lento)."


class UiconsProvider:
    def __init__(self, http: BingoHttpClient, now=time.time) -> None:
        self.http = http
        self._now = now
        self._indexes: dict[str, tuple[float, IconIndex | None]] = {}
        self._type_cache: dict[tuple[str, int], Image.Image | None] = {}

    def index(self, base_url: str) -> IconIndex | None:
        base = normalise_uicons_base(base_url)
        cached = self._indexes.get(base)
        if cached and self._now() - cached[0] < INDEX_TTL_S:
            return cached[1]
        index = None
        try:
            body = self.http.get_bytes(
                f"{base}/index.json",
                cache=True,
                respect_robots=False,
                ttl_s=INDEX_TTL_S,
                max_bytes=8 * 1024 * 1024,
            )
            index = IconIndex.from_json(json.loads(body.data))
        except (HttpError, ValueError) as exc:
            LOGGER.info("Sem index.json utilizável em %s (%s)", base, exc)
        self._indexes[base] = (self._now(), index)
        return index

    def inspect(self, base_url: str) -> RepoReport:
        base = normalise_uicons_base(base_url)
        index = self.index(base)
        if index is not None:
            names = index.folders["pokemon"]
            types = index.folders.get("type", frozenset())
            return RepoReport(
                True,
                sum(1 for n in names if re.fullmatch(r"\d+(_.+)?\.png", n)),
                sum(1 for n in names if n.endswith("_s.png")),
                SUBSTITUTE in names,
                sum(1 for i in range(1, 19) if f"{i}.png" in types),
                False,
            )
        try:
            self.http.get_bytes(
                f"{base}/pokemon/25.png",
                cache=True,
                respect_robots=False,
                ttl_s=_30_DAYS,
                max_bytes=5 * 1024 * 1024,
            )
            return RepoReport(False, 0, 0, False, 0, True)
        except HttpError:
            return RepoReport(False, 0, 0, False, 0, False)

    def candidates(self, ref: PokemonRef, shiny: bool) -> list[str]:
        if ref.dex is None:
            return []
        return pokemon_candidates(ref.dex, form=ref.form_id, shiny=shiny) + [SUBSTITUTE]

    def _download(
        self, base: str, folder: str, name: str, ttl: int = _30_DAYS
    ) -> Image.Image | None:
        try:
            body = self.http.get_bytes(
                f"{base}/{folder}/{name}",
                cache=True,
                respect_robots=False,
                ttl_s=ttl,
                max_bytes=5 * 1024 * 1024,
            )
            return Image.open(io.BytesIO(body.data)).convert("RGBA")
        except NotFoundError:
            return None
        except (HttpError, OSError, ValueError) as exc:
            LOGGER.warning("Falha ao transferir ícone %s: %s", name, exc)
            return None

    def get(
        self, base_url: str, ref: PokemonRef, shiny: bool = False
    ) -> Image.Image | None:
        base = normalise_uicons_base(base_url)
        all_candidates = self.candidates(ref, shiny)
        if not all_candidates:
            return None
        names = list(all_candidates)
        index = self.index(base)
        if index is not None:
            names = [n for n in names if index.has("pokemon", n)]
        for name in names:
            image = self._download(base, "pokemon", name)
            if image is None:
                continue
            image.info.update(
                uicons_file=name,
                uicons_exact=(name == all_candidates[0]),
                uicons_substitute=(name == SUBSTITUTE),
            )
            return image
        return None

    def fetch_image(self, url: str) -> Image.Image | None:
        try:
            body = self.http.get_bytes(
                url,
                cache=True,
                respect_robots=False,
                ttl_s=_30_DAYS,
                max_bytes=15 * 1024 * 1024,
            )
            return Image.open(io.BytesIO(body.data)).convert("RGB")
        except (HttpError, OSError, ValueError) as exc:
            LOGGER.warning("Falha ao transferir imagem de capa %s: %s", url, exc)
            return None

    def type_icon(
        self, base_url: str | None, type_ref: str | int | None
    ) -> Image.Image | None:
        icon_id = type_icon_id(type_ref) if type_ref is not None else None
        if icon_id is None:
            return None
        if not base_url:
            return bundled_type_icon(icon_id)
        base = normalise_uicons_base(base_url)
        if (base, icon_id) in self._type_cache:
            cached = self._type_cache[(base, icon_id)]
            return cached.copy() if cached is not None else bundled_type_icon(icon_id)
        image = None
        index = self.index(base)
        if index is None or index.has("type", f"{icon_id}.png"):
            image = self._download(base, "type", f"{icon_id}.png")
        self._type_cache[(base, icon_id)] = image
        return image.copy() if image is not None else bundled_type_icon(icon_id)
