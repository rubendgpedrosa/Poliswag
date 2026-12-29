"""Tests for modules.fort_watcher.

The module's own SQL runs here, on an in-memory SQLite copy of the two Golbat
tables: which row is a Pokéstop, a Gym or an upgrade is decided in the query.
"""

import asyncio
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from modules import fort_watcher, scan_areas
from modules.config import Config
from modules.fort_watcher import (
    FortReviewView,
    FortWatcher,
    build_image_view,
    build_view,
)

T0 = 1_800_000_000
MINUTE = 60
HOUR = 3600
LEIRIA = (39.7, -8.8)
MARINHA = (39.7, -9.0)
OUTSIDE = (41.0, -8.8)


class Golbat:
    """The two tables the watcher reads; `down` makes the query fail."""

    def __init__(self):
        self.down = False
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        for table in ("pokestop", "gym"):
            self.db.execute(
                f"CREATE TABLE {table} (id TEXT PRIMARY KEY, lat REAL, lon REAL, "
                "name TEXT, url TEXT, first_seen_timestamp INTEGER, "
                "deleted INTEGER, enabled INTEGER)"
            )

    def add(self, table, fort_id, seen, name="Fonte", at=LEIRIA, deleted=0, enabled=1):
        self.db.execute(
            f"INSERT INTO {table} VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (fort_id, *at, name, f"https://p.test/{fort_id}", seen, deleted, enabled),
        )

    def update(self, table, fort_id, column, value):
        self.db.execute(
            f"UPDATE {table} SET {column} = ? WHERE id = ?", (value, fort_id)
        )

    async def get_data_from_database(self, query, retries=3, params=None):
        if self.down:
            raise RuntimeError("db down")
        return [
            dict(row) for row in self.db.execute(query.replace("%s", "?"), params or ())
        ]


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=T0)
    monkeypatch.setattr(fort_watcher, "time", SimpleNamespace(time=lambda: clock.now))
    return clock


@pytest.fixture
def bot(monkeypatch, clock):
    monkeypatch.setattr(Config, "NEW_FORTS_CHANNEL_ID", 77)
    bot = MagicMock()
    bot.ADMIN_USERS_IDS = ["222"]
    bot.scanner_db = Golbat()
    bot.public = bot.get_channel.return_value
    bot.public.send = AsyncMock()
    bot.MOD_CHANNEL.send = AsyncMock(
        side_effect=[SimpleNamespace(id=900), SimpleNamespace(id=901)]
    )
    bot.image_generator.generate_stat_board = AsyncMock(return_value=b"png")
    bot.fort_watcher = FortWatcher(bot)
    return bot


async def _tick(bot, clock, at):
    clock.now = at
    await bot.fort_watcher.tick()


@pytest.fixture
async def started(bot, clock):
    """A bot that made its first run at T0."""
    await _tick(bot, clock, T0)
    return bot


def _texts(view):
    """What a person can read: the texts, and the images by their description."""
    texts = []
    for item in view.walk_children():
        if isinstance(item, discord.ui.TextDisplay):
            texts.append(item.content)
        elif isinstance(item, discord.ui.MediaGallery):
            texts += [image.description for image in item.items]
    return texts


def _urls(view):
    return [
        item.url for item in view.walk_children() if isinstance(item, discord.ui.Button)
    ]


def _posts(bot):
    """The texts of every public message so far."""
    return ["\n".join(_texts(c.kwargs["view"])) for c in bot.public.send.call_args_list]


def _place(kind="stop", fort_id="a", name="Fonte", url="https://p.test/a", area=None):
    return {
        "kind": kind,
        "id": fort_id,
        "name": name,
        "url": url,
        "area": area or "leiria",
    }


def _interaction(user_id=222, message_id=900):
    interaction = MagicMock()
    interaction.user.id = user_id
    interaction.user.mention = f"<@{user_id}>"
    interaction.message.id = message_id
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    return interaction


async def _press(bot, publish, **who):
    interaction = _interaction(**who)
    await FortReviewView(bot).handle_click(interaction, publish=publish)
    return interaction


class TestCollecting:
    async def test_an_unset_channel_disables_it_and_logs_once(self, bot, monkeypatch):
        monkeypatch.setattr(Config, "NEW_FORTS_CHANNEL_ID", 0)
        bot.scanner_db.down = True
        await bot.fort_watcher.tick()
        await bot.fort_watcher.tick()
        bot.utility.log_to_file.assert_called_once()

    async def test_the_first_run_posts_nothing_that_is_already_there(self, bot, clock):
        bot.scanner_db.add("pokestop", "old", T0 - HOUR)
        await _tick(bot, clock, T0)
        await _tick(bot, clock, T0 + HOUR)
        bot.public.send.assert_not_called()

    async def test_waits_until_the_newest_place_has_settled(self, started, clock):
        started.scanner_db.add("pokestop", "a", T0 + MINUTE, name="Primeira")
        started.scanner_db.add("pokestop", "b", T0 + 10 * MINUTE, name="Segunda")
        await _tick(started, clock, T0 + 25 * MINUTE - 1)
        started.public.send.assert_not_called()
        await _tick(started, clock, T0 + 25 * MINUTE)
        started.public.send.assert_awaited_once()
        await _tick(started, clock, T0 + 30 * MINUTE)
        (post,) = _posts(started)
        assert "Há 2 Pokéstops novas" in post
        assert "Primeira" in post and "Segunda" in post
        mentions = started.public.send.call_args.kwargs["allowed_mentions"]
        assert not (mentions.everyone or mentions.users or mentions.roles)

    async def test_a_place_without_a_name_waits_and_its_pair_is_posted_once(
        self, started, clock
    ):
        # The same second: a watermark on the time alone would lose or repeat one.
        started.scanner_db.add("pokestop", "a", T0 + MINUTE, name="Primeira")
        started.scanner_db.add("pokestop", "b", T0 + MINUTE, name=None)
        await _tick(started, clock, T0 + HOUR)
        await _tick(started, clock, T0 + 2 * HOUR)
        (post,) = _posts(started)
        assert "Primeira" in post
        started.scanner_db.update("pokestop", "b", "name", "Segunda")
        await _tick(started, clock, T0 + 23 * HOUR)
        await _tick(started, clock, T0 + 30 * HOUR)
        _first, second = _posts(started)
        assert "Segunda" in second and "Primeira" not in second

    async def test_a_place_without_a_name_is_dropped_after_a_day(self, started, clock):
        started.scanner_db.add("pokestop", "a", T0 + MINUTE, name=None)
        await _tick(started, clock, T0 + MINUTE + 24 * HOUR - 1)
        assert "dropped" not in str(started.utility.log_to_file.call_args_list)
        await _tick(started, clock, T0 + MINUTE + 24 * HOUR)
        assert "dropped" in str(started.utility.log_to_file.call_args_list)
        started.scanner_db.update("pokestop", "a", "name", "Tarde")
        await _tick(started, clock, T0 + 25 * HOUR)
        started.public.send.assert_not_called()

    async def test_a_pokestop_that_becomes_a_gym(self, started, clock):
        started.scanner_db.add("pokestop", "a", T0 + MINUTE)
        await _tick(started, clock, T0 + HOUR)
        # The same id a few hours later: still news.
        started.scanner_db.update("pokestop", "a", "deleted", 1)
        started.scanner_db.add("gym", "a", T0 + 5 * HOUR)
        await _tick(started, clock, T0 + 6 * HOUR)
        await _tick(started, clock, T0 + 7 * HOUR)
        first, second = _posts(started)
        assert "Há uma Pokéstop nova" in first
        assert "Uma Pokéstop passou a Gym" in second

    async def test_a_gym_that_becomes_a_pokestop_is_not_a_new_place(
        self, started, clock
    ):
        started.scanner_db.add("gym", "a", T0 - 90 * HOUR, deleted=1)
        started.scanner_db.add("pokestop", "a", T0 + MINUTE)
        await _tick(started, clock, T0 + HOUR)
        started.public.send.assert_not_called()

    async def test_only_live_places_in_an_active_zone(self, started, clock):
        started.scanner_db.add("gym", "out", T0 + MINUTE, at=OUTSIDE)
        started.scanner_db.add("gym", "gone", T0 + MINUTE, deleted=1)
        started.scanner_db.add("gym", "off", T0 + MINUTE, enabled=0)
        await _tick(started, clock, T0 + HOUR)
        started.public.send.assert_not_called()

    async def test_a_place_just_outside_a_zone_gets_that_zone(self, started, clock):
        south, north = (scan_areas.area_bbox("leiria")[i] for i in (0, 2))
        lon = LEIRIA[1]
        assert south < LEIRIA[0] < north
        started.scanner_db.add("gym", "near", T0 + 1, "Perto", (north + 0.004, lon))
        started.scanner_db.add("gym", "far", T0 + 1, "Longe", (north + 0.005, lon))
        await _tick(started, clock, T0 + HOUR)
        (post,) = _posts(started)
        assert "Perto" in post and "Zona: Leiria" in post
        assert "Longe" not in post

    async def test_without_fences_nothing_is_lost(self, started, clock, monkeypatch):
        started.scanner_db.add("pokestop", "a", T0 + MINUTE)
        with monkeypatch.context() as patch:
            patch.setattr(scan_areas, "_fences", {})
            with pytest.raises(RuntimeError, match="fence"):
                await _tick(started, clock, T0 + 40 * HOUR)
        await _tick(started, clock, T0 + 41 * HOUR)
        started.public.send.assert_awaited_once()


class TestFailures:
    @pytest.mark.parametrize("broken", ["discord", "database"])
    async def test_a_failure_leaves_the_place_for_the_next_tick(
        self, started, clock, broken
    ):
        started.scanner_db.add("pokestop", "a", T0 + MINUTE)
        started.scanner_db.down = broken == "database"
        if broken == "discord":
            started.public.send.side_effect = [OSError("down"), None]
        with pytest.raises((OSError, RuntimeError)):
            await _tick(started, clock, T0 + HOUR)
        started.public.send.reset_mock()
        started.scanner_db.down = False
        await _tick(started, clock, T0 + 2 * HOUR)
        await _tick(started, clock, T0 + 3 * HOUR)
        started.public.send.assert_awaited_once()

    async def test_a_restart_repeats_and_loses_nothing(self, started, clock):
        started.scanner_db.add("pokestop", "a", T0 + MINUTE, name="Antes")
        await _tick(started, clock, T0 + HOUR)
        # Found while the bot is stopped, for longer than a day.
        started.scanner_db.add("gym", "b", T0 + 2 * HOUR, name="Durante")
        started.fort_watcher = FortWatcher(started)
        await _tick(started, clock, T0 + 40 * HOUR)
        first, second = _posts(started)
        assert "Antes" in first
        assert "Durante" in second and "Antes" not in second

    async def test_an_old_place_waits_for_a_newer_one(self, started, clock):
        # After a long stop: the watermark must not pass the place that waits.
        started.scanner_db.add("pokestop", "a", T0 + HOUR, name="Antiga")
        started.scanner_db.add("pokestop", "b", T0 + 40 * HOUR, name="Recente")
        await _tick(started, clock, T0 + 40 * HOUR + MINUTE)
        started.public.send.assert_not_called()
        await _tick(started, clock, T0 + 41 * HOUR)
        assert "Antiga" in _posts(started)[0] and "Recente" in _posts(started)[0]


class TestReview:
    @pytest.fixture
    async def waiting(self, started, clock):
        """Six places together: held, with the question in message 900."""
        for number in range(6):
            started.scanner_db.add(
                "pokestop", f"s{number}", T0 + MINUTE, at=(LEIRIA, MARINHA)[number % 2]
            )
        await _tick(started, clock, T0 + HOUR)
        return started

    async def test_five_places_are_posted(self, started, clock):
        for number in range(5):
            started.scanner_db.add("pokestop", f"s{number}", T0 + MINUTE)
        await _tick(started, clock, T0 + HOUR)
        started.public.send.assert_awaited_once()
        started.MOD_CHANNEL.send.assert_not_called()

    async def test_six_places_ask_the_moderators_once(self, waiting, clock):
        await _tick(waiting, clock, T0 + 2 * HOUR)
        waiting.public.send.assert_not_called()
        waiting.MOD_CHANNEL.send.assert_awaited_once()
        description = waiting.MOD_CHANNEL.send.call_args.kwargs["embed"].description
        assert "**Leiria:** 3 Pokéstops novas" in description
        assert "**Marinha Grande:** 3 Pokéstops novas" in description

    async def test_a_place_without_a_name_counts_for_the_limit(self, started, clock):
        for number in range(6):
            name = None if number else "Fonte"
            started.scanner_db.add("pokestop", f"s{number}", T0 + MINUTE, name=name)
        await _tick(started, clock, T0 + HOUR)
        started.public.send.assert_not_called()
        started.MOD_CHANNEL.send.assert_awaited_once()

    async def test_publish_works_after_a_restart_and_only_once(self, waiting):
        waiting.fort_watcher = FortWatcher(waiting)
        first = await _press(waiting, True)
        second = await _press(waiting, True)
        third = await _press(waiting, False)
        waiting.public.send.assert_awaited_once()
        assert "Há 6 Pokéstops novas" in _posts(waiting)[0]
        first.edit_original_response.assert_awaited_once()
        assert first.edit_original_response.call_args.kwargs["view"] is None
        for late in (second, third):
            late.edit_original_response.assert_not_called()
            assert "já foi decidido" in late.followup.send.call_args.args[0]

    async def test_two_presses_at_once_post_once(self, waiting):
        async def slow_send(**_):
            await asyncio.sleep(0)

        waiting.public.send.side_effect = slow_send
        await asyncio.gather(_press(waiting, True), _press(waiting, True))
        waiting.public.send.assert_awaited_once()

    async def test_ignore_posts_nothing_ever(self, waiting, clock):
        interaction = await _press(waiting, False)
        content = interaction.edit_original_response.call_args.kwargs["content"]
        assert content == "Ignorado por <@222>."
        waiting.fort_watcher = FortWatcher(waiting)
        await _tick(waiting, clock, T0 + 3 * HOUR)
        waiting.public.send.assert_not_called()

    async def test_only_a_moderator_decides(self, waiting):
        interaction = await _press(waiting, True, user_id=333)
        waiting.public.send.assert_not_called()
        assert interaction.followup.send.call_args.kwargs["ephemeral"] is True
        await _press(waiting, True)
        waiting.public.send.assert_awaited_once()

    async def test_a_failed_publish_can_be_pressed_again(self, waiting):
        waiting.public.send.side_effect = [OSError("down"), None]
        failed = await _press(waiting, True)
        failed.edit_original_response.assert_not_called()
        assert "Tenta outra vez" in failed.followup.send.call_args.args[0]
        worked = await _press(waiting, True)
        worked.edit_original_response.assert_awaited_once()

    async def test_publish_leaves_out_what_is_gone(self, waiting):
        for number in range(5):
            waiting.scanner_db.update("pokestop", f"s{number}", "deleted", 1)
        await _press(waiting, True)
        assert "Há uma Pokéstop nova" in _posts(waiting)[0]

    async def test_publish_with_nothing_left_closes_the_review(self, waiting):
        for number in range(6):
            waiting.scanner_db.update("pokestop", f"s{number}", "deleted", 1)
        interaction = await _press(waiting, True)
        waiting.public.send.assert_not_called()
        content = interaction.edit_original_response.call_args.kwargs["content"]
        assert content.startswith("Nada para publicar.")

    async def test_later_places_are_a_batch_of_their_own(self, waiting, clock):
        # One more: posted at once, and the review keeps its six places.
        waiting.scanner_db.add("gym", "g", T0 + 2 * HOUR, name="Castelo")
        await _tick(waiting, clock, T0 + 3 * HOUR)
        assert "Castelo" in _posts(waiting)[0]
        # Six more: a second question, decided apart from the first.
        for number in range(6):
            waiting.scanner_db.add("gym", f"g{number}", T0 + 4 * HOUR)
        await _tick(waiting, clock, T0 + 5 * HOUR)
        assert waiting.MOD_CHANNEL.send.await_count == 2
        await _press(waiting, False, message_id=900)
        await _press(waiting, True, message_id=901)
        assert "Há 6 Gyms novos" in _posts(waiting)[1]

    async def test_the_buttons_survive_a_restart(self, bot):
        view = FortReviewView(bot)
        assert view.is_persistent()
        assert [item.custom_id for item in view.children] == [
            "new_forts:publish",
            "new_forts:ignore",
        ]


class TestBuildView:
    @pytest.mark.parametrize(
        ("kinds", "heading"),
        [
            (["stop"], "Há uma Pokéstop nova"),
            (["gym"], "Há um Gym novo"),
            (["gym", "gym"], "Há 2 Gyms novos"),
            (["upgrade"], "Uma Pokéstop passou a Gym"),
            (["upgrade", "upgrade"], "2 Pokéstops passaram a Gym"),
            (
                ["stop", "stop", "gym", "upgrade"],
                "Há 2 Pokéstops novas, um Gym novo e uma Pokéstop que passou a Gym",
            ),
        ],
    )
    async def test_the_heading(self, kinds, heading):
        view = build_view([_place(kind) for kind in kinds])
        assert _texts(view)[0] == f"## {heading}"

    async def test_one_place(self):
        view = build_view([_place(name="Fonte *nova*", area="marinha")])
        assert _texts(view)[1] == "### Fonte \\*nova\\*\nZona: Marinha Grande"
        assert _urls(view) == ["https://pogoleiria.pt/mapa/pokestop/a?o=nova-pokestop"]
        (photo,) = [
            item
            for item in view.walk_children()
            if isinstance(item, discord.ui.Thumbnail)
        ]
        assert photo.media.url == "https://p.test/a"

    async def test_two_kinds_say_which_is_which(self):
        view = build_view([_place("stop"), _place("upgrade", "b")])
        assert _texts(view)[1].endswith("Pokéstop nova · Zona: Leiria")
        assert _texts(view)[2].endswith("Passou a Gym · Zona: Leiria")
        assert _urls(view)[1] == "https://pogoleiria.pt/mapa/gym/b?o=novo-gym"

    async def test_no_photo_is_a_plain_row(self):
        view = build_view([_place(url=None)])
        kinds = [type(item) for item in view.walk_children()]
        assert discord.ui.Section not in kinds
        assert "Fonte" in _texts(view)[1]

    async def test_the_longest_list_fits_in_a_message(self):
        places = [_place(name="*" * 128, fort_id=str(n)) for n in range(6)]
        view = build_view(places)
        assert len(_urls(view)) == 6
        # Discord's limits; discord.py counts nested components too.
        assert view.total_children_count <= 40
        assert view.content_length() <= 4000

    async def test_a_large_batch_is_a_summary_per_zone(self):
        places = [_place(fort_id=str(n)) for n in range(200)]
        places.append(_place("gym", "g", area="marinha"))
        view = build_view(places)
        assert _texts(view) == [
            "## Há 200 Pokéstops novas e um Gym novo",
            "**Leiria:** 200 Pokéstops novas\n**Marinha Grande:** um Gym novo",
        ]
        assert _urls(view) == ["https://pogoleiria.pt/mapa?o=novos-locais"]


class TestImages:
    async def test_each_place_has_its_image_and_its_map_button(self, started, clock):
        started.scanner_db.add("pokestop", "a", T0 + 1, "Fonte")
        started.scanner_db.add("gym", "b", T0 + 2, "Coreto", MARINHA)
        await _tick(started, clock, T0 + HOUR)
        sent = started.public.send.await_args.kwargs
        galleries = [
            item.items[0].media.url
            for item in sent["view"].walk_children()
            if isinstance(item, discord.ui.MediaGallery)
        ]
        assert galleries == [f"attachment://{file.filename}" for file in sent["files"]]
        assert len(galleries) == 2
        assert [url.split("?")[0] for url in _urls(sent["view"])] == [
            "https://pogoleiria.pt/mapa/pokestop/a",
            "https://pogoleiria.pt/mapa/gym/b",
        ]
        cards = [
            call.args[0][0]
            for call in started.image_generator.generate_stat_board.await_args_list
        ]
        assert [(c.kicker, c.title, c.ended) for c in cards] == [
            ("Pokéstop nova", "Fonte", "Zona: Leiria"),
            ("Gym novo", "Coreto", "Zona: Marinha Grande"),
        ]

    async def test_one_failed_image_posts_the_card_without_images(self, started, clock):
        started.image_generator.generate_stat_board.side_effect = [b"png", None]
        started.scanner_db.add("pokestop", "a", T0 + 1, "Fonte")
        started.scanner_db.add("pokestop", "b", T0 + 2, "Coreto")
        await _tick(started, clock, T0 + HOUR)
        sent = started.public.send.await_args.kwargs
        assert sent["files"] == []
        assert "attachment://" not in str(sent["view"].to_components())
        (post,) = _posts(started)
        assert "Fonte" in post and "Coreto" in post

    @pytest.mark.parametrize(
        "url, image",
        [
            (
                "http://lh3.googleusercontent.com/x",
                "http://lh3.googleusercontent.com/x=w1040",
            ),
            (
                "https://lh3.googleusercontent.com/x=s9",
                "https://lh3.googleusercontent.com/x=s9",
            ),
            ("https://p.test/a", "https://p.test/a"),
            (None, ""),
        ],
    )
    def test_the_photo_is_asked_for_in_the_size_of_the_panel(self, url, image):
        assert fort_watcher._card(_place(url=url)).image == image

    def test_the_longest_message_fits(self):
        places = [_place(fort_id=str(n), name="Ç" * 128) for n in range(6)]
        view = build_image_view(places)
        assert view.total_children_count <= 40
        assert view.to_components()
