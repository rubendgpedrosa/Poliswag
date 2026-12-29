"""Tests for modules.raid_feed."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from modules import raid_feed
from tests.raid_data import NOW, egg, raid, row


class TestShape:
    def test_a_live_raid(self):
        (found,) = raid_feed.shape([row()], NOW)
        assert found == raid()
        assert not found.egg
        assert found.boss == "5-642-143-0-0"

    def test_an_egg_does_not_show_the_boss_before_it_opens(self):
        (found,) = raid_feed.shape([row(raid_battle_timestamp=NOW + 60)], NOW)
        assert found.egg
        assert (found.name, found.boss) == ("Ovo 5★", "5-0")

    def test_opened_but_not_seen_again_by_the_scanner_is_still_an_egg(self):
        (found,) = raid_feed.shape([row(raid_pokemon_id=0, boss_name=None)], NOW)
        assert found.egg

    def test_the_key_survives_the_opening(self):
        before = raid_feed.shape([row(raid_battle_timestamp=NOW)], NOW - 1)[0]
        after = raid_feed.shape([row(raid_battle_timestamp=NOW)], NOW)[0]
        assert before.egg and not after.egg
        assert before.key == after.key

    def test_outside_every_zone_is_left_out(self):
        assert raid_feed.shape([row(lat=41.15, lon=-8.61)], NOW) == []

    @pytest.mark.parametrize(
        "changes, name",
        [
            ({"form_name": None}, "Thundurus"),
            ({"raid_level": 6, "raid_pokemon_evolution": 1}, "Mega Thundurus"),
            ({"raid_level": 7, "raid_pokemon_evolution": 2}, "Mega Thundurus X"),
            ({"raid_level": 10, "raid_pokemon_evolution": 4}, "Primal Thundurus"),
            (
                {"raid_level": 15, "raid_pokemon_alignment": 1, "form_name": None},
                "Shadow Thundurus",
            ),
            ({"boss_name": None, "form_name": None}, "#642"),
        ],
    )
    def test_boss_names(self, changes, name):
        assert raid_feed.shape([row(**changes)], NOW)[0].name == name

    def test_a_gym_without_a_name(self):
        assert raid_feed.shape([row(name=None)], NOW)[0].gym == "Gym sem nome"


async def test_read_raids_asks_for_raids_that_have_not_ended():
    db = MagicMock(get_data_from_database=AsyncMock(return_value=[row()]))
    assert await raid_feed.read_raids(db, NOW + 0.5) == [raid()]
    assert db.get_data_from_database.call_args.kwargs == {"params": (NOW,)}


async def test_read_raids_with_no_rows():
    db = MagicMock(get_data_from_database=AsyncMock(return_value=None))
    assert await raid_feed.read_raids(db, NOW) == []


def test_joinable_needs_five_minutes():
    late, just = raid(end=NOW + 299), raid(end=NOW + 300)
    assert raid_feed.joinable([late, just], NOW) == [just]


def test_by_boss_puts_bosses_before_eggs_and_counts_gyms():
    mega = raid("m", level=6, evolution=1, name="Mega Falinks")
    raids = [egg("e"), mega, raid("a"), raid("b"), raid("c", pokemon_id=645, name="L")]
    assert [(r.name, n) for r, n in raid_feed.by_boss(raids)] == [
        ("Thundurus (Therian)", 2),
        ("L", 1),
        ("Mega Falinks", 1),
        ("Ovo 5★", 1),
    ]


def test_tier_words_say_each_word_once():
    raids = [raid(level=15), raid(level=6), raid(level=7), raid(level=5)]
    assert raid_feed.tier_words(raids) == ["5 estrelas", "Mega", "Shadow"]


class TestArt:
    @pytest.mark.parametrize(
        "changes, name",
        [
            ({}, "642_f143"),
            ({"pokemon_id": 870, "form": 2819, "evolution": 1}, "870_e1"),
            ({"pokemon_id": 483, "form": 1856, "alignment": 1}, "483_a1"),
            ({"pokemon_id": 249, "form": 1340}, "249"),
            ({"pokemon_id": 99999, "form": 0}, "0"),
        ],
    )
    def test_the_closest_drawing(self, changes, name):
        assert raid_feed.art_name(raid(**changes)) == name

    def test_urls(self):
        assert raid_feed.art_url(raid()).endswith("/UICONS_OS_128/pokemon/642_f143.png")
        assert raid_feed.art_url(raid(), large=True).endswith(
            "/UICONS_OS/pokemon/642_f143.png"
        )
        assert raid_feed.art_url(egg()).endswith("/UICONS_OS_128/raid/egg/5.png")
        assert raid_feed.art_url(egg(level=17)).endswith("/raid/egg/6.png")


class TestStart:
    def test_a_quarter_of_an_hour_on_a_round_time(self):
        start = raid_feed.suggest_start(raid(), NOW)
        assert start % 300 == 0
        assert 900 <= start - NOW < 1200

    def test_never_before_the_egg_opens(self):
        found = egg(battle=NOW + 3000, end=NOW + 5700)
        assert raid_feed.suggest_start(found, NOW) >= found.battle

    def test_ten_minutes_before_the_end_at_the_latest(self):
        found = raid(end=NOW + 1200)
        assert raid_feed.suggest_start(found, NOW) == NOW + 600

    def test_now_when_the_raid_is_almost_over(self):
        assert raid_feed.suggest_start(raid(end=NOW + 400), NOW) == NOW

    @pytest.mark.parametrize("text", ["14:30", "14h30", " 1430 ", "14.30", "14 30"])
    def test_a_written_time(self, text):
        assert raid_feed.clock(raid_feed.parse_start(text, raid(), NOW)) == "14:30"

    @pytest.mark.parametrize(
        "text", ["", "já", "25:00", "14:60", "14:10", "14:50", "23:59", None]
    )
    def test_a_time_when_the_raid_is_not_on(self, text):
        # On from 14:03 to 14:48, and it is 14:13.
        assert raid_feed.parse_start(text, raid(), NOW) is None

    def test_not_before_the_egg_opens(self):
        assert raid_feed.parse_start("14:20", egg(), NOW) is None


def test_distance_in_metres():
    away = raid(lat=39.753, lon=-8.807)
    assert raid_feed.distance(raid(), away) == pytest.approx(1002, abs=2)
