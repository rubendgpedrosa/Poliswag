"""Unit tests for Community Day Bingo (stats, cards, scraper, renderer, vision, judge, service, cog)."""

from __future__ import annotations

import datetime as dt
import io
from pathlib import Path
from unittest.mock import MagicMock

import discord
import pytest
from PIL import Image

from cogs.bingo import Bingo, BingoReviewView
from modules.bingo_cards import CardError, CardGenerator
from modules.bingo_icons import IconIndex, normalise_uicons_base, pokemon_candidates
from modules.bingo_judge import (
    PENDING_GROUP,
    VERIFIED,
    format_results,
    group_only_matches,
    judge_group,
    judge_pokemon,
    rank_placements,
    squares_from_card,
)
from modules.bingo_models import (
    FEMALE_SYMBOL,
    MALE_SYMBOL,
    Appraisal,
    CpReading,
    GroupCell,
    GroupScreen,
    PendingSquare,
    PokemonRef,
    ScrapedAttack,
    ScrapedEvent,
    ScrapedPokemon,
    Theme,
)
from modules.bingo_renderer import AttackAsset, BingoCardRenderer, RenderAssets
from modules.bingo_scraper import (
    discover_links,
    older_pages,
    parse_news_page,
    slug_month,
)
from modules.bingo_service import BingoService, NotJoinedError, ServiceError
from modules.bingo_stats import (
    BingoStatsProvider,
    NameResolver,
    cp_for_level,
    plan_extended,
)
from modules.bingo_vision import (
    BingoVisionClient,
    ParsedScreenshot,
    VisionError,
    parse_caught_dates,
    parse_vision_payload,
)


@pytest.fixture(scope="module")
def stats_data():
    provider = BingoStatsProvider("", Path("/tmp/nonexistent-bingo-stats-cache.json"))
    return provider.get()


def _sprite(color=(220, 80, 60, 255), size=(96, 96)) -> Image.Image:
    img = Image.new("RGBA", size, (0, 0, 0, 0))
    for y in range(16, size[1] - 16):
        for x in range(16, size[0] - 16):
            img.putpixel((x, y), color)
    return img


class FakeBingoStore:
    def __init__(self) -> None:
        self.scraped: Theme | None = None
        self.announced_key: str | None = None
        self.manual: dict[int, Theme | None] = {}
        self.uicons: dict[int, str] = {}
        self.type_uicons: dict[int, str | None] = {}
        self.staff: dict[int, tuple[list[int], list[int]]] = {}
        self.entries: dict[tuple[int, str, int], dict] = {}
        self.reviews: dict[str, dict] = {}
        self.tracked: list[dict] = []
        self.archives: dict[tuple[int, str], dict] = {}

    async def get_scraped_theme(self):
        return self.scraped

    async def set_scraped_theme(self, theme, *, announced_key=None):
        self.scraped = theme
        if announced_key is not None:
            self.announced_key = announced_key

    async def get_last_announced_key(self):
        return self.announced_key

    async def set_last_announced_key(self, event_key):
        self.announced_key = event_key

    async def get_manual_theme(self, guild_id):
        return self.manual.get(guild_id)

    async def set_manual_theme(self, guild_id, theme):
        self.manual[guild_id] = theme

    async def get_uicons_url(self, guild_id):
        return self.uicons.get(guild_id)

    async def set_uicons_url(self, guild_id, url):
        self.uicons[guild_id] = url

    async def get_type_uicons_url(self, guild_id):
        return self.type_uicons.get(guild_id)

    async def set_type_uicons_url(self, guild_id, url):
        self.type_uicons[guild_id] = url or None

    async def get_staff(self, guild_id):
        roles, users = self.staff.get(guild_id, ([], []))
        return list(roles), list(users)

    async def set_staff(self, guild_id, roles, users):
        self.staff[guild_id] = (list(roles), list(users))

    async def get_entry(self, guild_id, event_key, user_id):
        return self.entries.get((guild_id, event_key, user_id))

    async def join_entry(self, guild_id, event_key, user_id, meta):
        key = (guild_id, event_key, user_id)
        if key in self.entries:
            return False
        self.entries[key] = {
            "reroll_count": 0,
            "joined_at": "2027-01-16 14:00:00",
            "complete_at_ms": None,
            "squares": {},
            "meta": meta,
        }
        return True

    async def increment_reroll(self, guild_id, event_key, user_id):
        entry = self.entries[(guild_id, event_key, user_id)]
        entry["reroll_count"] += 1
        entry["squares"] = {}
        entry["complete_at_ms"] = None
        return entry["reroll_count"]

    async def save_squares(
        self, guild_id, event_key, user_id, squares, *, complete_at_ms=...
    ):
        entry = self.entries[(guild_id, event_key, user_id)]
        entry["squares"] = dict(squares)
        if complete_at_ms is not ...:
            entry["complete_at_ms"] = complete_at_ms

    async def finish_if_done(self, guild_id, event_key, user_id, total):
        entry = self.entries.get((guild_id, event_key, user_id))
        if not entry:
            return None
        done = [sq for sq in entry["squares"].values() if sq.get("status") == VERIFIED]
        if len(done) < total:
            return None
        at = max(
            int(sq.get("evidence_at") or sq.get("submitted_at") or 0) for sq in done
        )
        entry["complete_at_ms"] = at
        return at

    async def list_event_entries(self, guild_id, event_key):
        return [
            {
                "user_id": uid,
                "complete_at_ms": entry["complete_at_ms"],
                "meta": entry["meta"],
            }
            for (gid, ekey, uid), entry in self.entries.items()
            if gid == guild_id and ekey == event_key
        ]

    async def rankings(self, guild_id, event_key):
        times = {
            uid: entry["complete_at_ms"]
            for (gid, ekey, uid), entry in self.entries.items()
            if gid == guild_id
            and ekey == event_key
            and entry["complete_at_ms"] is not None
        }
        return rank_placements(times)

    async def active_event_guilds(self, event_key):
        return sorted({gid for gid, ekey, _ in self.entries if ekey == event_key})

    async def create_review(
        self,
        review_id,
        guild_id,
        event_key,
        user_id,
        stage,
        square_idx,
        reason,
        submitted_at_ms,
    ):
        self.reviews[review_id] = {
            "review_id": review_id,
            "guild_id": guild_id,
            "event_key": event_key,
            "user_id": user_id,
            "stage": stage,
            "square_idx": square_idx,
            "reason": reason,
            "status": "open",
            "submitted_at_ms": submitted_at_ms,
            "channel_id": None,
            "message_id": None,
        }

    async def attach_review_message(self, review_id, channel_id, message_id):
        self.reviews[review_id]["channel_id"] = channel_id
        self.reviews[review_id]["message_id"] = message_id

    async def find_open_review_by_message(self, guild_id, message_id):
        for rev in self.reviews.values():
            if (
                rev["guild_id"] == guild_id
                and rev["message_id"] == message_id
                and rev["status"] == "open"
            ):
                return rev
        return None

    async def get_review(self, review_id):
        return self.reviews.get(review_id)

    async def close_review(self, review_id, status, decided_by):
        self.reviews[review_id]["status"] = status
        self.reviews[review_id]["decided_by"] = decided_by

    async def track_message(
        self, guild_id, event_key, channel_id, message_id, purge_after
    ):
        self.tracked.append(
            {
                "id": len(self.tracked) + 1,
                "guild_id": guild_id,
                "event_key": event_key,
                "channel_id": channel_id,
                "message_id": message_id,
                "purge_after": purge_after,
            }
        )

    async def expired_messages(self, today):
        return [r for r in self.tracked if r["purge_after"] <= today]

    async def delete_tracked_message_row(self, row_id):
        self.tracked = [r for r in self.tracked if r["id"] != row_id]

    async def purge_expired_entries(self, today):
        return 0

    async def archive_event(self, guild_id, event_key, title, month_key):
        entries = await self.list_event_entries(guild_id, event_key)
        if not entries:
            return False
        self.archives[(guild_id, event_key)] = {
            "event_key": event_key,
            "title": title,
            "month": month_key,
            "entrants": len(entries),
            "placements": await self.rankings(guild_id, event_key),
        }
        return True

    async def get_archived_winners(self, guild_id, month_key=None):
        items = [v for (gid, _), v in self.archives.items() if gid == guild_id]
        if month_key:
            return [i for i in items if i["month"] == month_key]
        return items[-1:]


class FakeIcons:
    def get(self, base_url, ref, shiny=False):
        img = _sprite((60, 180, 220, 255) if shiny else (220, 100, 60, 255))
        img.info["uicons_exact"] = True
        return img

    def fetch_image(self, url):
        return Image.new("RGB", (600, 340), (35, 95, 55))

    def type_icon(self, base_url, type_ref):
        return _sprite((80, 80, 80, 255), size=(32, 32))

    def inspect(self, base_url):
        from modules.bingo_icons import RepoReport

        return RepoReport(True, 1000, 900, True, 18, True)


class FakeScraper:
    def __init__(self, events=None) -> None:
        self._events = events or []

    def fetch(self):
        return list(self._events)


class FakeVision:
    def __init__(self, results=None) -> None:
        self._results = list(results or [])
        self.available = True

    async def analyze(self, image):
        if not self._results:
            raise VisionError("Sem resultado configurado")
        nxt = self._results.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


# ---- stats & CP maths ----


def test_cp_formula_and_resolver_en_and_pt(stats_data):
    gible = stats_data.species["GIBLE"]
    assert cp_for_level(gible, stats_data.cp_multipliers, 15, 15, 15, 15) == 477
    assert cp_for_level(gible, stats_data.cp_multipliers, 20, 15, 15, 15) == 635
    assert cp_for_level(gible, stats_data.cp_multipliers, 35, 15, 15, 15) == 1033

    resolver = NameResolver(stats_data)
    alola_en = resolver.resolve("Alolan Vulpix")
    alola_pt = resolver.resolve("Vulpix de Alola")
    plain = resolver.resolve("Vulpix")
    assert alola_en.resolved and alola_en.key == "VULPIX_ALOLA"
    assert alola_pt.resolved and alola_pt.key == "VULPIX_ALOLA"
    assert plain.resolved and plain.key == "VULPIX"


def test_extended_plan_profiles(stats_data):
    # Vulpix & Alolan Vulpix share base stats -> single column, no marker
    vulpix_plan = plan_extended(stats_data, ["VULPIX", "VULPIX_ALOLA"])
    assert vulpix_plan.layout == "table"
    assert len(vulpix_plan.profiles) == 1
    assert vulpix_plan.marker == "none"

    # Diglett & Alolan Diglett differ in stats and typing -> type icons
    diglett_plan = plan_extended(stats_data, ["DIGLETT", "DIGLETT_ALOLA"])
    assert diglett_plan.layout == "table"
    assert len(diglett_plan.profiles) == 2
    assert diglett_plan.marker == "type"

    # Pumpkaboo has 4 stat profiles -> lineup
    pump_plan = plan_extended(stats_data, ["PUMPKABOO"])
    assert pump_plan.layout == "lineup"
    assert len(pump_plan.profiles) >= 4


# ---- card generation ----


def test_monthly_and_year_end_cards_are_seeded_and_respect_floor(stats_data):
    gen = CardGenerator(stats_data)
    resolver = NameResolver(stats_data)
    theme = Theme(
        kind="monthly",
        title="Gible Community Day",
        event_key="2027-01-gible",
        pokemon=[resolver.resolve("Gible")],
    )
    c1 = gen.generate(theme, 100, 42, "salt")
    c2 = gen.generate(theme, 100, 42, "salt")
    c3 = gen.generate(theme, 100, 42, "salt", reroll=1)
    assert c1 == c2
    assert c1 != c3
    assert len(c1.cells) == 9
    assert c1.cells[4].free is True
    floor = gen.floor("GIBLE")
    for spec in squares_from_card(c1, stats_data):
        assert spec.low >= floor
        assert spec.high >= spec.low

    # Year-end with fewer than 12 Pokémon produces shiny placeholders
    small_pool = [
        resolver.resolve(n)
        for n in ("Gible", "Vulpix", "Alolan Vulpix", "Pawniard", "Deino")
    ]
    ye_theme = Theme(
        kind="year_end",
        title="December Community Day",
        event_key="year-end-2026",
        pokemon=small_pool,
    )
    ye_card = gen.generate(ye_theme, 100, 42, "salt")
    assert len(ye_card.cells) == 12
    assert sum(1 for c in ye_card.cells if c.placeholder) == 7
    assert len({c.key for c in ye_card.cells if not c.placeholder}) == 5


def test_card_error_when_no_usable_pokemon(stats_data):
    gen = CardGenerator(stats_data)
    theme = Theme("monthly", "Broken", "broken", [PokemonRef("NotAPokemon")])
    with pytest.raises(CardError):
        gen.generate(theme, 1, 1, "salt")


# ---- scraper ----


def test_news_scraper_parses_monthly_and_attacks():
    html = """
    <html>
      <head>
        <meta property="og:title" content="November 2026 Community Day: Pawniard — Pokémon GO" />
        <meta property="og:image" content="https://lh3.googleusercontent.com/hero.jpg" />
      </head>
      <body>
        <p>Saturday, November 14, 2026, from 2:00 p.m. to 5:00 p.m. local time</p>
        <h2>Featured Pokémon</h2>
        <p>Pawniard will appear more frequently in the wild.</p>
        <h2>Featured Attack</h2>
        <p>Evolve Bisharp (Pawniard’s Evolution) during the event to get a Kingambit that knows the Charged Attack Kowtow Cleave.</p>
      </body>
    </html>
    """
    ev = parse_news_page(
        html, "https://pokemongo.com/en/news/communityday-november-2026-pawniard"
    )
    assert ev is not None
    assert ev.kind == "monthly"
    assert ev.title == "November 2026 Community Day: Pawniard"
    assert [p.name for p in ev.pokemon] == ["Pawniard"]
    assert ev.dates == [dt.date(2026, 11, 14)]
    assert len(ev.attacks) == 1
    assert ev.attacks[0].to_name == "Kingambit"
    assert ev.attacks[0].move == "Kowtow Cleave"
    assert slug_month("communitydayclassic-treecko-jan-2027") == (2027, 1)


def test_discover_links_and_pagination():
    index_html = """
    <html><body>
      <a href="/en/news/communityday-january-2027-charcadet">Jan CD</a>
      <a href="/en/news/communitydayclassic-treecko-jan-2027">Classic</a>
      <a href="/en/news?no=30&amp;nr=30">Next</a>
    </body></html>
    """
    links = discover_links(index_html, "https://pokemongo.com/en/news")
    assert len(links) == 2
    assert older_pages(index_html, "https://pokemongo.com/en/news") == [
        "https://pokemongo.com/en/news?no=30&nr=30"
    ]


# ---- icons ----


def test_uicons_normalise_and_candidates():
    assert (
        normalise_uicons_base(
            "https://github.com/nileplumb/PkmnHomeIcons/tree/master/UICONS_OS"
        )
        == "https://raw.githubusercontent.com/nileplumb/PkmnHomeIcons/master/UICONS_OS"
    )
    assert (
        normalise_uicons_base("https://example.com/uicons/index.json")
        == "https://example.com/uicons"
    )
    assert pokemon_candidates(37, form=55, shiny=True) == [
        "37_f55_s.png",
        "37_f55.png",
        "37_s.png",
        "37.png",
    ]
    idx = IconIndex.from_json({"pokemon": ["37.png", "37_s.png"], "type": ["1.png"]})
    assert idx.has("pokemon", "37_s.png")
    assert not idx.has("pokemon", "999.png")


# ---- renderer ----


def test_renderer_produces_valid_pngs(stats_data):
    gen = CardGenerator(stats_data)
    resolver = NameResolver(stats_data)
    renderer = BingoCardRenderer()
    theme = Theme(
        kind="monthly",
        title="Pawniard Community Day",
        event_key="2026-11-pawniard",
        pokemon=[resolver.resolve("Pawniard")],
    )
    card = gen.generate(theme, 1, 1, "salt")
    assets = RenderAssets(
        left=[_sprite((200, 70, 70, 255))],
        right=[_sprite((60, 140, 220, 255))],
        centre=[_sprite((200, 70, 70, 255))],
        colours=[(60, 140, 220), (200, 70, 70)],
        attacks=[
            AttackAsset(
                _sprite((90, 90, 120, 255)),
                "Kowtow Cleave",
                _sprite((40, 40, 40, 255), (32, 32)),
            )
        ],
        cp_tables=[gen.cp_table("PAWNIARD")],
        marker="none",
    )
    compact_png = renderer.generate(card, assets, extended=False)
    extended_png = renderer.generate(card, assets, extended=True)
    im_c = Image.open(io.BytesIO(compact_png))
    im_e = Image.open(io.BytesIO(extended_png))
    assert im_c.width == 1120
    assert im_e.width == 1120
    assert im_e.height > im_c.height


# ---- vision payload parsing & judging ----


def test_vision_date_and_payload_parsing():
    dates, order = parse_caught_dates("16/01/2027")
    assert dates == [dt.date(2027, 1, 16)]
    assert order == "dmy"

    ambig, order2 = parse_caught_dates("04/12/2026")
    assert set(ambig) == {dt.date(2026, 12, 4), dt.date(2026, 4, 12)}
    assert order2 is None

    parsed = parse_vision_payload(
        {
            "screen_type": "pokemon",
            "cp": 450,
            "cp_confident": True,
            "cp_candidates": [450],
            "species_candy": "PAWNIARD",
            "caught_date_raw": "16/01/2027",
            "size_tag": "XXL",
            "size_tag_checked": True,
            "gender": "female",
        }
    )
    assert parsed.kind == "pokemon"
    assert parsed.appraisal is not None
    assert parsed.appraisal.cp.best == 450
    assert parsed.appraisal.tag == "XXL"
    assert parsed.appraisal.gender == FEMALE_SYMBOL

    grp = parse_vision_payload(
        {
            "screen_type": "group",
            "cells": [
                {
                    "row": 0,
                    "col": 0,
                    "cp": 450,
                    "cp_confident": True,
                    "glow": True,
                    "shiny": False,
                    "name": "Pawniard",
                },
                {
                    "row": 0,
                    "col": 1,
                    "cp": 500,
                    "cp_confident": True,
                    "glow": True,
                    "shiny": True,
                    "name": "Pawniard",
                },
            ],
        }
    )
    assert grp.kind == "group"
    assert grp.group is not None
    assert grp.group.cells[0].glow is True
    assert grp.group.cells[1].glow is False  # shiny never counts as glowing


def test_judge_pokemon_and_group_flow(stats_data):
    gen = CardGenerator(stats_data)
    resolver = NameResolver(stats_data)
    theme = Theme(
        kind="monthly",
        title="Pawniard CD",
        event_key="2027-01-pawniard",
        pokemon=[resolver.resolve("Pawniard")],
        event_dates=["2027-01-16"],
    )
    card = gen.generate(theme, 1, 7, "salt")
    specs = squares_from_card(card, stats_data)
    plain = next(s for s in specs if s.clue is None)

    # Wrong species -> reject
    bad = Appraisal(
        cp=CpReading([plain.low], True),
        species_hints={"candy": "PIKACHU"},
        caught_on=[dt.date(2027, 1, 16)],
        caught_raw="16/01/2027",
    )
    assert judge_pokemon(bad, specs, [dt.date(2027, 1, 16)]).outcome == "reject"

    # Good Pokémon -> pending_group
    good = Appraisal(
        cp=CpReading([plain.low], True),
        species_hints={"candy": "PAWNIARD"},
        caught_on=[dt.date(2027, 1, 16)],
        caught_raw="16/01/2027",
        date_order="dmy",
    )
    v = judge_pokemon(good, [plain], [dt.date(2027, 1, 16)])
    assert v.outcome == PENDING_GROUP
    assert v.square == plain.index

    # Group confirms pending square
    group = GroupScreen(
        cells=[
            GroupCell(0, 0, plain.low, True, glow=True, shiny=False, name="Pawniard")
        ]
    )
    gres = judge_group(
        group, [PendingSquare(plain.index, [plain.low], plain.low, plain.high, True)]
    )
    assert gres.verified == [plain.index]

    # Group-only confirms plain open square on event day
    alone = group_only_matches(group, [plain], set(), today_is_event_day=True)
    assert len(alone) == 1 and alone[0][0] == plain.index


def test_rankings_and_pt_results_formatting():
    placements = rank_placements({1: 1000, 2: 1000, 3: 2000, 4: 3000})
    assert [(p.user_id, p.rank) for p in placements] == [(1, 1), (2, 1), (3, 3), (4, 4)]
    text = format_results("Gible CD", placements, lambda u: f"<@{u}>")
    assert "(empate)" in text
    assert "Completaram:" in text


# ---- service end-to-end ----


async def test_service_join_render_submit_review_and_complete(stats_data):
    store = FakeBingoStore()
    event = ScrapedEvent(
        title="Pawniard Community Day",
        url="https://pokemongo.com/en/news/communityday-january-2027-pawniard",
        kind="monthly",
        pokemon=[ScrapedPokemon("Pawniard")],
        year=2027,
        month=1,
        dates=[dt.date(2027, 1, 16)],
        attacks=[
            ScrapedAttack(
                "Bisharp", "Kingambit", "charged", "Kowtow Cleave", "Pawniard"
            )
        ],
    )
    stats_provider = MagicMock()
    stats_provider.get.return_value = stats_data
    stats_provider.refresh.return_value = True

    vision = FakeVision()
    service = BingoService(
        store=store,
        stats=stats_provider,
        scraper=FakeScraper([event]),
        icons=FakeIcons(),
        renderer=BingoCardRenderer(),
        vision=vision,
        default_uicons_url="https://example.com/uicons",
        seed_salt="test-salt",
        today=lambda: dt.date(2027, 1, 16),
    )

    refreshed = await service.refresh_theme()
    assert refreshed.changed is True
    assert refreshed.theme is not None
    assert refreshed.theme.attacks[0].move_type_id == 17  # Dark

    with pytest.raises(NotJoinedError):
        await service.render_card(10, 99)

    joined = await service.join(10, 99)
    assert joined.newly_joined is True
    rendered = await service.render_card(10, 99, extended=True)
    assert rendered.png[:8] == b"\x89PNG\r\n\x1a\n"

    specs = squares_from_card(rendered.card, stats_data)
    target = next(s for s in specs if s.clue is None)
    submitted_ms = int(
        dt.datetime(2027, 1, 16, 15, 0, tzinfo=dt.timezone.utc).timestamp() * 1000
    )

    # 1. Submit Pokémon page -> pending_group
    vision._results.append(
        ParsedScreenshot(
            kind="pokemon",
            appraisal=Appraisal(
                cp=CpReading([target.low], True),
                species_hints={"candy": "PAWNIARD"},
                caught_on=[dt.date(2027, 1, 16)],
                caught_raw="16/01/2027",
                date_order="dmy",
            ),
        )
    )
    out1 = await service.submit_screenshot(
        10, 99, Image.new("RGB", (200, 400)), submitted_ms
    )
    assert out1.kind == "pending"

    # 2. Submit group list -> verified
    vision._results.append(
        ParsedScreenshot(
            kind="group",
            group=GroupScreen(
                cells=[
                    GroupCell(
                        0, 0, target.low, True, glow=True, shiny=False, name="Pawniard"
                    )
                ]
            ),
        )
    )
    out2 = await service.submit_screenshot(
        10, 99, Image.new("RGB", (200, 400)), submitted_ms + 5000
    )
    assert out2.kind == "verified"

    # 3. Staff override remaining squares -> triggers completion
    for s in specs:
        if s.index != target.index:
            dec = await service.override_square(
                10, 1, [], True, 99, s.index + 1, "verify"
            )
    assert dec.completed is not None
    assert dec.completed.rank == 1

    res_text = await service.results(10)
    assert "<@99>" in res_text

    # Reopen drops completion
    reopened = await service.override_square(
        10, 1, [], True, 99, target.index + 1, "reopen"
    )
    assert reopened.approved is False
    assert "Ainda ninguém completou" in await service.results(10)


async def test_service_review_button_flow(stats_data):
    store = FakeBingoStore()
    stats_provider = MagicMock()
    stats_provider.get.return_value = stats_data
    vision = FakeVision()
    service = BingoService(
        store=store,
        stats=stats_provider,
        scraper=FakeScraper(),
        icons=FakeIcons(),
        renderer=BingoCardRenderer(),
        vision=vision,
        default_uicons_url="https://example.com/uicons",
        seed_salt="test-salt",
        today=lambda: dt.date(2027, 1, 16),
    )
    await service.set_manual_theme(10, ["Gible"], event_dates=["2027-01-16"])
    await service.join(10, 50)
    rendered = await service.render_card(10, 50)
    specs = squares_from_card(rendered.card, stats_data)
    gender_sq = next(s for s in specs if s.clue in (MALE_SYMBOL, FEMALE_SYMBOL))

    # Uncertain gender -> sent to staff review
    vision._results.append(
        ParsedScreenshot(
            kind="pokemon",
            appraisal=Appraisal(
                cp=CpReading([gender_sq.low], True),
                species_hints={"candy": "GIBLE"},
                caught_on=[dt.date(2027, 1, 16)],
                caught_raw="16/01/2027",
                gender=None,
            ),
        )
    )
    ts = int(dt.datetime(2027, 1, 16, 15, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
    out = await service.submit_screenshot(10, 50, Image.new("RGB", (200, 400)), ts)
    assert out.kind == "review"
    assert out.review is not None

    # Non-staff cannot decide
    with pytest.raises(ServiceError):
        await service.decide_review(10, out.review.review_id, True, 777, [], False)

    # Added staff role can approve
    assert await service.staff_add(10, "roles", 555) is True
    decision = await service.decide_review(
        10, out.review.review_id, True, 777, [555], False
    )
    assert decision.approved is True
    assert "aguarda captura da lista" in decision.message


async def test_vision_client_unconfigured_raises():
    client = BingoVisionClient(
        "https://api.mistral.ai/v1/chat/completions", "", "mistral-5-0-flash"
    )
    assert client.available is False
    with pytest.raises(VisionError):
        await client.analyze(Image.new("RGB", (100, 100)))


async def test_bingo_cog_wires_slash_groups_and_review_view():
    bot = MagicMock()
    bot.ADMIN_USERS_IDS = ["123"]
    bot.bingo_service = MagicMock()
    cog = Bingo(bot)
    assert cog.bingo.name == "bingo"
    assert cog.bingoadmin.name == "bingoadmin"
    cmd_names = {c.name for c in cog.bingo.commands}
    assert cmd_names == {
        "info",
        "entrar",
        "cartao",
        "submeter",
        "resultados",
        "presenca",
    }

    view = BingoReviewView(bot)
    assert len(view.children) == 2
    assert isinstance(view.children[0], discord.ui.Button)
