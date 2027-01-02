"""Polite HTTP client and Pokémon GO Community Day news scraper (stdlib html.parser)."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import re
import time
import unicodedata
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import requests

from modules.bingo_models import ScrapedAttack, ScrapedEvent, ScrapedPokemon

LOGGER = logging.getLogger(__name__)

MONTHS = [
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
]
MONTH_ABBR = [m[:3] for m in MONTHS]
WEEKDAYS = [
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
]
HEADING_LEVELS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4}
_NAME = re.compile(r"^[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ’'.\-: ♀♂]{0,30}\*?$")
_EVENT_LINK = re.compile(r"/news/(community-?day[a-z0-9-]*)(?=[/?#]|$)", re.I)
_SLUG_DATE = re.compile(
    rf"(?:^|-)({'|'.join(MONTHS)}|sept|{'|'.join(MONTH_ABBR)})-(\d{{4}})(?:-|$)",
    re.I,
)
_NAME_CHARS = r"[A-Za-zÀ-ÿ’'.\-: ♀♂]+?"
_EVOLVE = re.compile(
    rf"Evolve\s+(?P<from>{_NAME_CHARS})(?:\s*\((?P<note>[^)]*)\))?\s+"
    rf"(?:(?:during|from|until|before|by|up\s+to|within|between|after)\b.{{0,200}}?\s+)?"
    rf"to\s+(?:get|receive|obtain)\s+(?P<rest>.+)",
    re.I,
)
_RESULT = re.compile(
    rf"(?:\beither\s+|\bor\s+|\band\s+)?(?:an?|the)\s+(?P<to>{_NAME_CHARS})\s+that\s+knows\s+the\s+"
    rf"(?P<category>Fast|Charged)\s+Attack\s+(?P<move>[A-Za-zÀ-ÿ’'.\- ]+?)"
    rf"(?=\s+(?:or|and)\s+(?:an?|the)\b|[.!,;]|\s*$)",
    re.I,
)
_PARENT = re.compile(r"^(?P<parent>.+?)[’']s\s+Evolution$", re.I)
_PROSE = re.compile(r"^(?P<names>.+?)\s+will\s+appear\b", re.I)
_DATE_TEXT = re.compile(
    rf"\b({'|'.join(m.title() for m in MONTHS)})\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s*(\d{{4}}))?",
    re.I,
)


class HttpError(Exception):
    pass


class NotFoundError(HttpError):
    pass


class RobotsDisallowed(HttpError):
    pass


@dataclass
class HttpResponse:
    data: bytes
    status: int


class BingoHttpClient:
    """Rate-limited, robots.txt-respecting HTTP client with disk cache."""

    def __init__(
        self,
        cache_dir: Path,
        *,
        user_agent: str = "Poliswag-Bingo/1.0 (+https://pogoleiria.pt)",
        min_delay_s: float = 1.0,
        timeout_s: int = 20,
        session: requests.Session | None = None,
    ) -> None:
        self.cache_dir = cache_dir
        self.user_agent = user_agent
        self.min_delay_s = min_delay_s
        self.timeout_s = timeout_s
        self.session = session or requests.Session()
        self._last_host_hit: dict[str, float] = {}
        self._robots: dict[str, tuple[float, RobotFileParser | None]] = {}

    def _cache_paths(self, url: str) -> tuple[Path, Path]:
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
        return self.cache_dir / f"{digest}.bin", self.cache_dir / f"{digest}.meta.json"

    def _read_cache(self, url: str, ttl_s: int) -> HttpResponse | None:
        body_path, meta_path = self._cache_paths(url)
        if not meta_path.exists():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if time.time() - float(meta["at"]) > ttl_s:
                return None
            status = int(meta["status"])
            if status == 404:
                raise NotFoundError(url)
            if not body_path.exists():
                return None
            return HttpResponse(body_path.read_bytes(), status)
        except (OSError, ValueError, KeyError):
            return None

    def _write_cache(self, url: str, status: int, data: bytes) -> None:
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            body_path, meta_path = self._cache_paths(url)
            if status != 404:
                body_path.write_bytes(data)
            meta_path.write_text(
                json.dumps({"url": url, "status": status, "at": time.time()}),
                encoding="utf-8",
            )
        except OSError as exc:
            LOGGER.warning("Bingo HTTP cache write failed: %s", exc)

    def _pace(self, host: str) -> None:
        last = self._last_host_hit.get(host)
        if last is not None:
            wait = self.min_delay_s - (time.monotonic() - last)
            if wait > 0:
                time.sleep(wait)
        self._last_host_hit[host] = time.monotonic()

    def _robots_allows(self, url: str) -> bool:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        cached = self._robots.get(origin)
        if cached and time.time() - cached[0] < 6 * 3600:
            parser = cached[1]
            return parser is not None and parser.can_fetch(self.user_agent, url)
        robots_url = f"{origin}/robots.txt"
        parser = RobotFileParser()
        try:
            self._pace(parts.netloc)
            resp = self.session.get(
                robots_url,
                headers={"User-Agent": self.user_agent},
                timeout=self.timeout_s,
            )
            if resp.status_code == 404:
                parser.allow_all = True
            elif resp.status_code == 200:
                parser.parse(resp.text.splitlines())
            else:
                parser = None
        except requests.RequestException:
            parser = None
        self._robots[origin] = (time.time(), parser)
        return parser is not None and parser.can_fetch(self.user_agent, url)

    def get_bytes(
        self,
        url: str,
        *,
        cache: bool = True,
        respect_robots: bool = True,
        ttl_s: int = 6 * 3600,
        max_bytes: int = 10 * 1024 * 1024,
    ) -> HttpResponse:
        if cache:
            hit = self._read_cache(url, ttl_s)
            if hit is not None:
                return hit
        if respect_robots and not self._robots_allows(url):
            raise RobotsDisallowed(f"robots.txt bloqueou {url}")
        host = urlsplit(url).netloc
        last_exc: Exception | None = None
        for attempt in range(3):
            if attempt:
                time.sleep(1.5 * attempt)
            self._pace(host)
            try:
                resp = self.session.get(
                    url,
                    headers={"User-Agent": self.user_agent},
                    timeout=self.timeout_s,
                )
            except requests.RequestException as exc:
                last_exc = exc
                continue
            if resp.status_code == 404:
                if cache:
                    self._write_cache(url, 404, b"")
                raise NotFoundError(url)
            if resp.status_code in (429, 500, 502, 503, 504):
                last_exc = HttpError(f"HTTP {resp.status_code} em {url}")
                continue
            if resp.status_code >= 400:
                raise HttpError(f"HTTP {resp.status_code} em {url}")
            if len(resp.content) > max_bytes:
                raise HttpError(f"Resposta demasiado grande ({len(resp.content)} B)")
            if cache:
                self._write_cache(url, resp.status_code, resp.content)
            return HttpResponse(resp.content, resp.status_code)
        raise HttpError(f"Falha ao obter {url}: {last_exc}")

    def get_text(self, url: str, **kwargs) -> str:
        return self.get_bytes(url, **kwargs).data.decode("utf-8", errors="replace")


@dataclass
class _Block:
    tag: str
    text: str
    in_li: bool = False


@dataclass
class _ParsedDoc:
    meta: dict[str, str] = field(default_factory=dict)
    title_text: str = ""
    blocks: list[_Block] = field(default_factory=list)
    links: list[str] = field(default_factory=list)


class _SimpleHtmlExtractor(HTMLParser):
    _BLOCK_TAGS = frozenset({"h1", "h2", "h3", "h4", "p", "li", "title"})
    _SKIP_TAGS = frozenset({"script", "style", "noscript"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.doc = _ParsedDoc()
        self._stack: list[tuple[str, list[str], bool]] = []
        self._skip_depth = 0
        self._li_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag == "meta":
            key = (attr_map.get("property") or attr_map.get("name") or "").lower()
            content = attr_map.get("content", "").strip()
            if key and content and key not in self.doc.meta:
                self.doc.meta[key] = content
            return
        if tag == "a" and attr_map.get("href"):
            self.doc.links.append(attr_map["href"])
        if tag in self._BLOCK_TAGS:
            in_li = self._li_depth > 0 and tag == "p"
            if tag == "li":
                self._li_depth += 1
            self._stack.append((tag, [], in_li))

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self._SKIP_TAGS and self._skip_depth:
            self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if tag == "li" and self._li_depth:
            self._li_depth -= 1
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx][0] == tag:
                name, parts, in_li = self._stack.pop(idx)
                text = " ".join("".join(parts).split())
                if name == "title":
                    if not self.doc.title_text:
                        self.doc.title_text = text
                elif text:
                    self.doc.blocks.append(_Block(name, text, in_li=in_li))
                break

    def handle_data(self, data: str) -> None:
        if self._skip_depth or not self._stack:
            return
        for _, parts, _ in self._stack:
            parts.append(data)


def _extract_doc(html: str) -> _ParsedDoc:
    parser = _SimpleHtmlExtractor()
    parser.feed(html)
    parser.close()
    return parser.doc


def _fold(text: str) -> str:
    return (
        unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    )


def _clean_title(title: str) -> str:
    return re.sub(r"\s*[—–-]\s*Pok[ée]mon GO\s*$", "", title).strip()


def slug_month(slug: str) -> tuple[int, int] | None:
    match = _SLUG_DATE.search(slug)
    if not match:
        return None
    word = match.group(1).lower()[:3]
    return int(match.group(2)), MONTH_ABBR.index(word) + 1


def is_classic(slug_or_title: str) -> bool:
    return bool(re.search(r"community-?day-?classic", slug_or_title, re.I))


def find_dates(text: str, default_year: int | None) -> list[dt.date]:
    found: list[dt.date] = []
    for month, day, year in _DATE_TEXT.findall(text):
        yr = int(year) if year else default_year
        if yr is None:
            continue
        try:
            found.append(dt.date(yr, MONTHS.index(month.lower()) + 1, int(day)))
        except ValueError:
            continue
    return found


def _split_names(text: str) -> list[str]:
    return [p.strip() for p in re.split(r",|\band\b|&", text) if p.strip()]


def _parse_attacks(blocks: list[_Block]) -> list[ScrapedAttack]:
    start = next(
        (
            i
            for i, b in enumerate(blocks)
            if b.tag in HEADING_LEVELS and _fold(b.text).startswith("featured attack")
        ),
        None,
    )
    if start is None:
        return []
    level = HEADING_LEVELS[blocks[start].tag]
    attacks: list[ScrapedAttack] = []
    for block in blocks[start + 1 :]:
        if block.tag in HEADING_LEVELS:
            if HEADING_LEVELS[block.tag] <= level:
                break
            continue
        if block.in_li:
            continue
        for sentence in re.split(r"(?<=[.!])\s+(?=Evolve\b)", block.text):
            match = _EVOLVE.search(sentence)
            if not match:
                continue
            note = (match.group("note") or "").strip()
            parent = _PARENT.match(note)
            for result in _RESULT.finditer(match.group("rest")):
                attacks.append(
                    ScrapedAttack(
                        from_name=match.group("from").strip(),
                        to_name=result.group("to").strip(),
                        category=result.group("category").lower(),
                        move=result.group("move").strip(),
                        parent_name=parent.group("parent").strip() if parent else None,
                    )
                )
    return attacks


def parse_news_page(
    html: str,
    url: str,
    *,
    year_end_markers: list[str] | None = None,
    year_end_min_species: int = 8,
) -> ScrapedEvent | None:
    doc = _extract_doc(html)
    start = next(
        (
            i
            for i, b in enumerate(doc.blocks)
            if b.tag in HEADING_LEVELS and _fold(b.text).startswith("featured pokemon")
        ),
        None,
    )
    if start is None:
        return None
    level = HEADING_LEVELS[doc.blocks[start].tag]
    year_in_url = re.search(r"-(\d{4})(?:[-/?#]|$)", url)
    page_year = int(year_in_url.group(1)) if year_in_url else None

    found: list[ScrapedPokemon] = []
    prose: list[ScrapedPokemon] = []
    day: str | None = None
    bonus_list = False
    stop_idx = len(doc.blocks)
    for idx in range(start + 1, len(doc.blocks)):
        block = doc.blocks[idx]
        if block.tag in HEADING_LEVELS:
            if HEADING_LEVELS[block.tag] <= level:
                stop_idx = idx
                break
            continue
        if block.in_li:
            continue
        text = block.text
        folded = _fold(text)
        if block.tag == "p":
            if text.startswith("*"):
                continue
            days = {d for d in WEEKDAYS if d in folded}
            if len(days) == 1:
                day = days.pop().title()
                bonus_list = False
            elif len(days) > 1:
                day, bonus_list = None, False
            if "might even encounter" in folded:
                inline = re.search(
                    r"might even encounter\s+(.+?)\s*[!.]?\s*$", text, re.I
                )
                if inline and not inline.group(1).lower().startswith("the following"):
                    for raw in _split_names(inline.group(1)):
                        if _NAME.match(raw):
                            found.append(
                                ScrapedPokemon(
                                    raw.rstrip("*").strip(),
                                    day,
                                    True,
                                    raw.endswith("*"),
                                )
                            )
                    bonus_list = False
                else:
                    bonus_list = True
            elif not prose:
                match = _PROSE.match(text)
                if match and not re.match(
                    r"(the|all|any|these|those)\b", match.group("names"), re.I
                ):
                    for raw in _split_names(match.group("names")):
                        if _NAME.match(raw):
                            prose.append(
                                ScrapedPokemon(
                                    raw.rstrip("*").strip(),
                                    None,
                                    False,
                                    raw.endswith("*"),
                                )
                            )
            continue
        if block.tag == "li" and _NAME.match(text):
            found.append(
                ScrapedPokemon(
                    text.rstrip("*").strip(), day, bonus_list, text.endswith("*")
                )
            )

    unique: dict[str, ScrapedPokemon] = {}
    for item in found or prose:
        unique.setdefault(item.name.lower(), item)
    pokemon = list(unique.values())
    if not pokemon:
        return None

    dates: list[dt.date] = []
    for block in doc.blocks[:stop_idx]:
        if block.tag in ("p", "li"):
            dates.extend(find_dates(block.text, page_year))

    h1 = next((b.text for b in doc.blocks if b.tag == "h1"), "")
    title = _clean_title(doc.meta.get("og:title") or h1 or doc.title_text)
    hero_raw = doc.meta.get("og:image") or doc.meta.get("twitter:image")
    hero_url = urljoin(url, hero_raw) if hero_raw else None

    markers = [_fold(m) for m in (year_end_markers or ["december community day"])]
    is_year_end = (
        any(m in _fold(title) for m in markers) or len(pokemon) >= year_end_min_species
    )
    dated = slug_month(urlsplit(url).path.rsplit("/", 1)[-1])
    event_dates = sorted(set(dates))
    if dated is None and event_dates:
        dated = (event_dates[0].year, event_dates[0].month)
    classic = is_classic(url) or bool(
        re.search(r"community\s+day\s+classic", title, re.I)
    )
    return ScrapedEvent(
        title=title,
        url=url,
        kind="year_end" if is_year_end else "monthly",
        pokemon=pokemon,
        year=dated[0] if dated else None,
        month=dated[1] if dated else None,
        hero_url=hero_url,
        attacks=_parse_attacks(doc.blocks),
        dates=event_dates,
        variant="classic" if classic else "community_day",
    )


def discover_links(html: str, page_url: str) -> list[tuple[str, int, int]]:
    doc = _extract_doc(html)
    found: dict[str, tuple[str, int, int]] = {}
    for href in doc.links:
        match = _EVENT_LINK.search(href)
        if not match:
            continue
        slug = match.group(1).lower()
        when = slug_month(slug)
        if when is None:
            continue
        target = (
            "/news/" + slug if href.startswith("/") and "/en/" not in href else href
        )
        found.setdefault(slug, (urljoin(page_url, target), when[0], when[1]))
    return list(found.values())


def older_pages(html: str, page_url: str) -> list[str]:
    doc = _extract_doc(html)
    base = urlsplit(page_url)
    pages: dict[int, str] = {}
    for href in doc.links:
        link = urlsplit(urljoin(page_url, href))
        match = re.search(r"(?:^|&)no=(\d+)", link.query)
        if match and link.path == base.path and int(match.group(1)) > 0:
            pages.setdefault(int(match.group(1)), urljoin(page_url, href))
    return [pages[k] for k in sorted(pages)]


class PogoNewsScraper:
    def __init__(
        self,
        http: BingoHttpClient,
        *,
        index_urls: tuple[str, ...] = ("https://pokemongo.com/en/news",),
        base_urls: tuple[str, ...] = ("https://pokemongo.com",),
        index_pages: int = 3,
        months_ahead: int = 1,
        today=dt.date.today,
    ) -> None:
        self.http = http
        self.index_urls = index_urls
        self.base_urls = base_urls
        self.index_pages = index_pages
        self.months_ahead = months_ahead
        self._today = today

    def _window(self) -> list[tuple[int, int]]:
        today = self._today()
        out = []
        for offset in range(self.months_ahead + 1):
            month_index = today.month - 1 + offset
            out.append((today.year + month_index // 12, month_index % 12 + 1))
        return out

    def discover(self) -> list[str]:
        window = set(self._window())
        found: list[str] = []
        for index_url in self.index_urls:
            pages, seen = [index_url], set()
            while pages and len(seen) < self.index_pages:
                page = pages.pop(0)
                if page in seen:
                    continue
                seen.add(page)
                try:
                    html = self.http.get_text(page)
                except RobotsDisallowed:
                    LOGGER.error("robots.txt bloqueou %s", page)
                    raise
                except HttpError as exc:
                    LOGGER.warning(
                        "Índice de notícias indisponível (%s): %s", page, exc
                    )
                    break
                for url, yr, mo in discover_links(html, page):
                    if (yr, mo) in window and url not in found:
                        found.append(url)
                pages.extend(older_pages(html, page))
        return found

    def _try(self, urls: list[str]) -> ScrapedEvent | None:
        for url in urls:
            try:
                html = self.http.get_text(url)
            except NotFoundError:
                continue
            except RobotsDisallowed:
                raise
            except HttpError as exc:
                LOGGER.warning("Falha ao ler notícia %s: %s", url, exc)
                continue
            event = parse_news_page(html, url)
            if event:
                return event
        return None

    def fetch(self) -> list[ScrapedEvent]:
        events: list[ScrapedEvent] = []
        done: set[str] = set()
        for url in self.discover():
            if url in done:
                continue
            done.add(url)
            event = self._try([url])
            if event:
                events.append(event)
        if not events:
            for yr, mo in self._window():
                path = f"/news/community-day-{MONTHS[mo - 1]}-{yr}"
                event = self._try([f"{b.rstrip('/')}{path}" for b in self.base_urls])
                if event:
                    events.append(event)
        return events
