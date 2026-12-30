"""Tests for modules.quest_search.QuestSearch pure-logic methods.

QuestSearch.__init__ loads masterfile JSON files from disk. We bypass __init__
with QuestSearch.__new__(QuestSearch) and set only the attributes each test
needs, then exercise the pure-logic methods directly.
"""

import asyncio
import random
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
import requests

from modules.quest_search import QuestSearch


class TestInit:
    def test_sets_attributes_and_calls_loaders(self, mocker):
        mocker.patch.object(QuestSearch, "load_translation_data")
        mocker.patch.object(QuestSearch, "load_masterfile_data")
        mocker.patch.object(QuestSearch, "generate_pokemon_item_name_map")

        qs_instance = QuestSearch(poliswag=MagicMock())

        assert qs_instance.masterfile_data is None
        assert qs_instance.translationfile_data is None
        assert qs_instance.quest_data is None
        assert qs_instance.alternative_quest_data is None
        assert qs_instance.pokemon_name_map == {}
        assert qs_instance.item_name_map == {}
        QuestSearch.load_translation_data.assert_called_once()
        QuestSearch.load_masterfile_data.assert_called_once()
        QuestSearch.generate_pokemon_item_name_map.assert_called_once()


@pytest.fixture
def qs():
    """A QuestSearch instance with its disk-heavy __init__ bypassed."""
    q = QuestSearch.__new__(QuestSearch)
    q.poliswag = MagicMock()
    q.db = AsyncMock()
    q.pokemon_name_map = {}
    q.item_name_map = {}
    q.quest_data = None
    q.alternative_quest_data = None
    q.translationfile_data = {
        "data": {
            "quest_catch_pokemon": "Catch {0} Pokémon",
            "quest_throw_great": "Make {0} Great Throws",
        }
    }
    q.masterfile_data = {
        "questRewardTypes": {
            "5": "avatar clothing",
            "6": "quest",
        },
        "items": {
            "1": {"name": "Poké Ball"},
            "2": "Great Ball",
        },
        "pokemon": {
            "25": {"name": "Pikachu"},
            "150": "Mewtwo",
        },
    }
    q.POKEMON_NAME_FILE = "/nonexistent/pokemon.json"
    q.ITEM_NAME_FILE = "/nonexistent/item.json"
    q.UI_ICONS_URL = "https://icons.example/"
    return q


class TestGetPokemonIdByPokemonNameMap:
    def test_returns_ids_containing_substring(self, qs):
        qs.pokemon_name_map = {"1": "bulbasaur", "25": "pikachu", "26": "raichu"}
        assert sorted(qs.get_pokemon_id_by_pokemon_name_map("chu")) == ["25", "26"]

    def test_case_insensitive(self, qs):
        qs.pokemon_name_map = {"25": "pikachu"}
        assert qs.get_pokemon_id_by_pokemon_name_map("PIKA") == ["25"]

    def test_no_matches_returns_empty_list(self, qs):
        qs.pokemon_name_map = {"1": "bulbasaur"}
        assert qs.get_pokemon_id_by_pokemon_name_map("mew") == []

    def test_empty_map_returns_empty_list(self, qs, mocker):
        # Force load-from-file path; patch open to return "{}" so the map stays empty.
        qs.pokemon_name_map = {}
        mocker.patch(
            "builtins.open",
            mocker.mock_open(read_data="{}"),
        )
        assert qs.get_pokemon_id_by_pokemon_name_map("pika") == []


class TestGetItemIdByItemNameMap:
    def test_returns_ids_containing_substring(self, qs):
        qs.item_name_map = {"1": "poké ball", "2": "great ball", "701": "razz berry"}
        assert sorted(qs.get_item_id_by_item_name_map("ball")) == ["1", "2"]

    def test_case_insensitive(self, qs):
        qs.item_name_map = {"701": "razz berry"}
        assert qs.get_item_id_by_item_name_map("RAZZ") == ["701"]

    def test_no_matches_returns_empty_list(self, qs):
        qs.item_name_map = {"1": "poké ball"}
        assert qs.get_item_id_by_item_name_map("mega") == []

    def test_empty_map_returns_empty_list(self, qs, mocker):
        # Force load-from-file path; patch open to return "{}" so the map stays empty.
        qs.item_name_map = {}
        mocker.patch(
            "builtins.open",
            mocker.mock_open(read_data="{}"),
        )
        assert qs.get_item_id_by_item_name_map("ball") == []


class TestIsLocationRelevant:
    def test_leiria_excludes_marinha_lon(self, qs):
        quest = {"lat": 39.74, "lon": "-8.9123"}
        assert qs.is_location_relevant(quest, area="leiria") is False

    def test_leiria_includes_non_marinha_lon(self, qs):
        quest = {"lat": 39.74, "lon": "-8.8"}
        assert qs.is_location_relevant(quest, area="leiria") is True

    def test_marinha_includes_marinha_lon(self, qs):
        quest = {"lat": 39.74, "lon": "-8.9456"}
        assert qs.is_location_relevant(quest, area="marinha") is True

    def test_marinha_excludes_non_marinha_lon(self, qs):
        quest = {"lat": 39.74, "lon": "-8.8"}
        assert qs.is_location_relevant(quest, area="marinha") is False

    def test_float_lon_is_stringified(self, qs):
        quest = {"lat": 39.74, "lon": -8.9123}
        assert qs.is_location_relevant(quest, area="marinha") is True

    def test_non_numeric_lon_returns_false(self, qs):
        quest = {"lat": 39.74, "lon": "not-a-number"}
        assert qs.is_location_relevant(quest, area="leiria") is False

    def test_none_lon_returns_false(self, qs):
        quest = {"lat": 39.74, "lon": None}
        assert qs.is_location_relevant(quest, area="leiria") is False


class TestGenerateQuestSlugForImage:
    def test_experience_reward(self, qs):
        assert (
            qs.generate_quest_slug_for_image({"quest_reward_type": 1})
            == "reward/experience/0.png"
        )

    def test_item_reward(self, qs):
        quest = {"quest_reward_type": 2, "quest_item_id": 1}
        assert qs.generate_quest_slug_for_image(quest) == "reward/item/1.png"

    def test_stardust_reward(self, qs):
        assert (
            qs.generate_quest_slug_for_image({"quest_reward_type": 3})
            == "reward/stardust/0.png"
        )

    def test_candy_reward(self, qs):
        quest = {"quest_reward_type": 4, "quest_pokemon_id": 25}
        assert qs.generate_quest_slug_for_image(quest) == "reward/candy/25.png"

    def test_pokemon_encounter(self, qs):
        quest = {"quest_reward_type": 7, "quest_pokemon_id": 150}
        assert qs.generate_quest_slug_for_image(quest) == "pokemon/150.png"

    def test_mega_energy(self, qs):
        quest = {"quest_reward_type": 12, "quest_pokemon_id": 150}
        assert qs.generate_quest_slug_for_image(quest) == "reward/mega_energy/150.png"

    def test_fallback_uses_masterfile_reward_type_names(self, qs):
        quest = {"quest_reward_type": 5, "quest_reward_amount": 3}
        # "avatar clothing" → "avatar_clothing" and amount 3.
        assert qs.generate_quest_slug_for_image(quest) == "reward/avatar_clothing/3.png"

    def test_unknown_reward_type_returns_default(self, qs):
        quest = {"quest_reward_type": 999}
        assert qs.generate_quest_slug_for_image(quest) == "reward/unknown/0.png"

    def test_no_masterfile_returns_default(self, qs):
        qs.masterfile_data = None
        assert (
            qs.generate_quest_slug_for_image({"quest_reward_type": 1})
            == "reward/unknown/0.png"
        )

    def test_alternative_fields_are_preferred(self, qs):
        quest = {
            "alternative_quest_reward_type": 7,
            "alternative_quest_pokemon_id": 25,
            # These should be ignored.
            "quest_reward_type": 1,
            "quest_pokemon_id": 150,
        }
        assert qs.generate_quest_slug_for_image(quest) == "pokemon/25.png"


class TestIsQuestRelevant:
    def _leiria_quest(self, **overrides):
        base = {
            "lat": 39.74,
            "lon": "-8.8",
            "quest_title": "quest_catch_pokemon",
            "quest_pokemon_id": 25,
            "quest_item_id": 1,
            "quest_target": "5",
            "quest_reward_type": 7,
            "quest_expiry": 4102444800,
        }
        base.update(overrides)
        return base

    def test_matches_by_translated_title_keyword(self, qs):
        quest = self._leiria_quest()
        assert qs.is_quest_relevant(quest, "catch", [], [], area="leiria") is True

    def test_matches_by_pokemon_id(self, qs):
        quest = self._leiria_quest()
        assert qs.is_quest_relevant(quest, "xxx", ["25"], [], area="leiria") is True

    def test_matches_by_item_id(self, qs):
        quest = self._leiria_quest()
        assert qs.is_quest_relevant(quest, "xxx", [], ["1"], area="leiria") is True

    def test_mega_energy_special_case(self, qs):
        quest = self._leiria_quest(quest_reward_type=12)
        assert qs.is_quest_relevant(quest, "mega energy", [], [], area="leiria") is True

    def test_experience_special_case(self, qs):
        quest = self._leiria_quest(quest_reward_type=1)
        assert qs.is_quest_relevant(quest, "experience", [], [], area="leiria") is True

    def test_stardust_special_case(self, qs):
        quest = self._leiria_quest(quest_reward_type=3)
        assert qs.is_quest_relevant(quest, "stardust", [], [], area="leiria") is True

    def test_location_irrelevant_returns_false(self, qs):
        quest = self._leiria_quest(lon="-8.9")  # marinha
        assert qs.is_quest_relevant(quest, "catch", [], [], area="leiria") is False

    def test_no_match_returns_false(self, qs):
        quest = self._leiria_quest()
        assert qs.is_quest_relevant(quest, "zzz", [], [], area="leiria") is False

    def test_missing_translation_data_falls_back_to_raw_title(self, qs):
        qs.translationfile_data = None
        quest = self._leiria_quest(quest_title="quest_catch_pokemon")
        # Raw title contains "catch".
        assert qs.is_quest_relevant(quest, "catch", [], [], area="leiria") is True


class TestAddQuestToFoundQuests:
    def test_appends_new_quest_group(self, qs):
        found = []
        quest = {"quest_title": "quest_catch_pokemon", "quest_target": "5"}
        qs.add_quest_to_found_quests(found, quest)
        assert len(found) == 1
        assert found[0]["quest_title"] == "Catch 5 Pokémon"
        assert found[0]["quests"] == [quest]

    def test_merges_into_existing_group_by_title(self, qs):
        found = []
        q1 = {
            "quest_title": "quest_catch_pokemon",
            "quest_target": "5",
            "name": "Stop A",
            "lat": 39.7,
            "lon": -8.8,
        }
        q2 = {
            "quest_title": "quest_catch_pokemon",
            "quest_target": "5",
            "name": "Stop B",
            "lat": 39.8,
            "lon": -8.9,
        }
        qs.add_quest_to_found_quests(found, q1)
        qs.add_quest_to_found_quests(found, q2)
        assert len(found) == 1
        assert found[0]["quests"] == [q1, q2]

    def test_different_targets_produce_different_groups(self, qs):
        found = []
        q1 = {"quest_title": "quest_catch_pokemon", "quest_target": "5"}
        q2 = {"quest_title": "quest_catch_pokemon", "quest_target": "10"}
        qs.add_quest_to_found_quests(found, q1)
        qs.add_quest_to_found_quests(found, q2)
        assert len(found) == 2
        assert {f["quest_title"] for f in found} == {
            "Catch 5 Pokémon",
            "Catch 10 Pokémon",
        }

    def test_same_stop_with_different_amounts_is_preserved(self, qs):
        found = []
        stop = {"name": "Stop A", "lat": 39.7, "lon": -8.8, "quest_slug": "r.png"}
        title = "quest_catch_pokemon"
        qs.add_quest_to_found_quests(
            found, stop | {"quest_title": title, "quest_reward_amount": 3}
        )
        qs.add_quest_to_found_quests(
            found,
            stop
            | {
                "alternative_quest_title": title,
                "alternative_quest_reward_amount": 10,
            },
        )
        assert len(found[0]["quests"]) == 2

    def test_same_stop_with_different_rewards_is_preserved(self, qs):
        found = []
        quest = {
            "quest_title": "quest_catch_pokemon",
            "quest_target": "5",
            "name": "Fonte",
            "lat": 39.7,
            "lon": -8.8,
            "quest_slug": "pokemon/25.png",
        }
        qs.add_quest_to_found_quests(found, quest)
        qs.add_quest_to_found_quests(found, dict(quest, quest_slug="pokemon/150.png"))
        assert len(found) == 1
        assert len(found[0]["quests"]) == 2

    def test_none_target_is_stringified_empty(self, qs):
        found = []
        quest = {"quest_title": "quest_catch_pokemon", "quest_target": None}
        qs.add_quest_to_found_quests(found, quest)
        # "{0}" becomes "" → "Catch  Pokémon"
        assert found[0]["quest_title"] == "Catch  Pokémon"

    def test_missing_translation_data_uses_raw_title(self, qs):
        qs.translationfile_data = None
        found = []
        quest = {"quest_title": "quest_catch_pokemon", "quest_target": "5"}
        qs.add_quest_to_found_quests(found, quest)
        assert found[0]["quest_title"] == "quest_catch_pokemon"


class TestGroupPokestopsGeographically:
    def test_small_group_returns_single_cluster(self, qs):
        pokestops = [
            {"lat": "39.7", "lon": "-8.8", "name": "A"},
            {"lat": "39.8", "lon": "-8.8", "name": "B"},
        ]
        result = qs.group_pokestops_geographically(pokestops, max_per_group=10)
        assert len(result) == 1
        assert {s["name"] for s in result[0]} == {"A", "B"}

    def test_small_group_sorted_northernmost_first(self, qs):
        # NN starts from the highest-latitude stop.
        pokestops = [
            {"lat": "39.7", "lon": "-8.8", "name": "South"},
            {"lat": "39.8", "lon": "-8.8", "name": "North"},
        ]
        result = qs.group_pokestops_geographically(pokestops, max_per_group=10)
        assert result[0][0]["name"] == "North"

    def test_exact_threshold_returns_single_cluster(self, qs):
        pokestops = [{"lat": "39.7", "lon": "-8.8", "name": f"S{i}"} for i in range(10)]
        result = qs.group_pokestops_geographically(pokestops, max_per_group=10)
        assert len(result) == 1
        assert len(result[0]) == 10

    def test_splits_when_exceeding_threshold(self, qs):
        # 20 points spread across two distant clusters.
        pokestops = []
        for i in range(10):
            pokestops.append({"lat": "39.7", "lon": "-8.8", "name": f"N{i}"})
        for i in range(10):
            pokestops.append({"lat": "40.5", "lon": "-7.5", "name": f"S{i}"})
        result = qs.group_pokestops_geographically(pokestops, max_per_group=10)
        assert len(result) >= 2
        # Every stop must land in exactly one group.
        total = sum(len(g) for g in result)
        assert total == 20

    def test_nn_keeps_nearby_stops_together(self, qs):
        # A tight cluster and one distant outlier: NN should group cluster first.
        cluster = [
            {"lat": "39.700", "lon": "-8.800", "name": f"C{i}"} for i in range(3)
        ]
        outlier = [{"lat": "40.500", "lon": "-7.500", "name": "Far"}]
        result = qs.group_pokestops_geographically(cluster + outlier, max_per_group=10)
        assert len(result) == 1
        names = [s["name"] for s in result[0]]
        # Outlier should be last since NN starts from northernmost (Far, lat=40.5)
        # then jumps to the cluster; either way all in one group.
        assert set(names) == {"C0", "C1", "C2", "Far"}

    def test_single_stop_returned_as_is(self, qs):
        pokestops = [{"lat": "39.7", "lon": "-8.8", "name": "Solo"}]
        result = qs.group_pokestops_geographically(pokestops, max_per_group=10)
        assert result == [pokestops]

    def test_empty_list_returned_as_is(self, qs):
        assert qs.group_pokestops_geographically([], max_per_group=10) == [[]]


class TestMasterfileName:
    def test_dict_entry_returns_name(self, qs):
        assert qs._masterfile_name("items", "1") == "Poké Ball"

    def test_bare_string_entry_returned_as_is(self, qs):
        assert qs._masterfile_name("items", "2") == "Great Ball"

    def test_unknown_id_returns_empty_string(self, qs):
        assert qs._masterfile_name("items", "999") == ""

    def test_missing_category_returns_empty_string(self, qs):
        assert qs._masterfile_name("nope", "1") == ""

    def test_masterfile_data_none_returns_empty_string(self, qs):
        qs.masterfile_data = None
        assert qs._masterfile_name("items", "1") == ""


def only_group(groups, slug):
    """The one group in ``groups``, which must show ``slug`` as its picture."""
    (((picture, _title, _amount), group),) = groups.items()
    assert picture == slug
    return group


class TestGroupPokestopsByReward:
    def test_other_task_or_amount_is_another_group(self, qs):
        def stop(name, amount):
            return {
                "name": name,
                "quest_slug": "reward/item/1.png",
                "quest_reward_type": 2,
                "quest_reward_amount": amount,
                "quest_item_id": 1,
            }

        found = [
            {"quest_title": "Catch 5", "quests": [stop("A", 3), stop("B", 10)]},
            {"quest_title": "Win 3 raids", "quests": [stop("C", 10)]},
            {"quest_title": "Catch 5", "quests": [stop("D", 3)]},
        ]
        shown = [
            (g["title"], g["reward_text"], [p["name"] for p in g["pokestops"]])
            for g in qs.group_pokestops_by_reward(found).values()
        ]
        assert shown == [
            ("Catch 5", "3x Poké Ball", ["A", "D"]),
            ("Catch 5", "10x Poké Ball", ["B"]),
            ("Win 3 raids", "10x Poké Ball", ["C"]),
        ]

    def test_item_reward_sets_reward_text(self, qs):
        found = [
            {
                "quest_title": "Catch Balls",
                "quests": [
                    {
                        "quest_slug": "reward/item/1.png",
                        "quest_reward_type": 2,
                        "quest_reward_amount": 3,
                        "quest_item_id": 1,
                    }
                ],
            }
        ]
        groups = qs.group_pokestops_by_reward(found)
        assert only_group(groups, "reward/item/1.png")["reward_text"] == "3x Poké Ball"

    def test_item_reward_with_string_masterfile_entry(self, qs):
        # item id 2 ("Great Ball") is a plain string in the fixture masterfile,
        # unlike item 1 which is a {"name": ...} dict.
        found = [
            {
                "quest_title": "Catch Balls",
                "quests": [
                    {
                        "quest_slug": "reward/item/2.png",
                        "quest_reward_type": 2,
                        "quest_reward_amount": 5,
                        "quest_item_id": 2,
                    }
                ],
            }
        ]
        groups = qs.group_pokestops_by_reward(found)
        assert only_group(groups, "reward/item/2.png")["reward_text"] == "5x Great Ball"

    def test_item_reward_with_unknown_item_id_sets_no_text(self, qs):
        # item id 999 is not present in the fixture masterfile at all, so
        # item_data is None and the reward_text stays unset.
        found = [
            {
                "quest_title": "Mystery Item",
                "quests": [
                    {
                        "quest_slug": "reward/item/999.png",
                        "quest_reward_type": 2,
                        "quest_reward_amount": 5,
                        "quest_item_id": 999,
                    }
                ],
            }
        ]
        groups = qs.group_pokestops_by_reward(found)
        assert "reward_text" not in only_group(groups, "reward/item/999.png")

    def test_stardust_reward(self, qs):
        found = [
            {
                "quest_title": "Stardust",
                "quests": [
                    {
                        "quest_slug": "reward/stardust/0.png",
                        "quest_reward_type": 3,
                        "quest_reward_amount": 500,
                    }
                ],
            }
        ]
        groups = qs.group_pokestops_by_reward(found)
        assert (
            only_group(groups, "reward/stardust/0.png")["reward_text"] == "500 Stardust"
        )

    def test_candy_reward_with_dict_pokemon(self, qs):
        found = [
            {
                "quest_title": "Candy",
                "quests": [
                    {
                        "quest_slug": "reward/candy/25.png",
                        "quest_reward_type": 4,
                        "quest_reward_amount": 3,
                        "quest_pokemon_id": 25,
                    }
                ],
            }
        ]
        groups = qs.group_pokestops_by_reward(found)
        assert (
            only_group(groups, "reward/candy/25.png")["reward_text"]
            == "3 Pikachu Candy"
        )

    def test_candy_reward_with_string_masterfile_entry(self, qs):
        # pokemon id 150 ("Mewtwo") is a plain string in the fixture
        # masterfile, unlike id 25 which is a {"name": ...} dict.
        found = [
            {
                "quest_title": "Candy",
                "quests": [
                    {
                        "quest_slug": "reward/candy/150.png",
                        "quest_reward_type": 4,
                        "quest_reward_amount": 3,
                        "quest_pokemon_id": 150,
                    }
                ],
            }
        ]
        groups = qs.group_pokestops_by_reward(found)
        assert only_group(groups, "reward/candy/150.png")["reward_text"] == "3 Candy"

    def test_pokemon_encounter_reward(self, qs):
        found = [
            {
                "quest_title": "Pika",
                "quests": [
                    {
                        "quest_slug": "pokemon/25.png",
                        "quest_reward_type": 7,
                        "quest_pokemon_id": 25,
                    }
                ],
            }
        ]
        groups = qs.group_pokestops_by_reward(found)
        assert only_group(groups, "pokemon/25.png")["reward_text"] == "Pikachu"

    def test_pokemon_encounter_with_string_entry(self, qs):
        found = [
            {
                "quest_title": "Mewtwo",
                "quests": [
                    {
                        "quest_slug": "pokemon/150.png",
                        "quest_reward_type": 7,
                        "quest_pokemon_id": 150,
                    }
                ],
            }
        ]
        groups = qs.group_pokestops_by_reward(found)
        assert only_group(groups, "pokemon/150.png")["reward_text"] == "Mewtwo"

    def test_mega_energy_reward(self, qs):
        found = [
            {
                "quest_title": "Mega",
                "quests": [
                    {
                        "quest_slug": "reward/mega_energy/25.png",
                        "quest_reward_type": 12,
                        "quest_reward_amount": 50,
                        "quest_pokemon_id": 25,
                    }
                ],
            }
        ]
        groups = qs.group_pokestops_by_reward(found)
        assert (
            only_group(groups, "reward/mega_energy/25.png")["reward_text"]
            == "50 Pikachu Mega Energy"
        )

    def test_mega_energy_reward_with_string_masterfile_entry(self, qs):
        # pokemon id 150 ("Mewtwo") is a plain string in the fixture
        # masterfile, unlike id 25 which is a {"name": ...} dict.
        found = [
            {
                "quest_title": "Mega",
                "quests": [
                    {
                        "quest_slug": "reward/mega_energy/150.png",
                        "quest_reward_type": 12,
                        "quest_reward_amount": 50,
                        "quest_pokemon_id": 150,
                    }
                ],
            }
        ]
        groups = qs.group_pokestops_by_reward(found)
        assert (
            only_group(groups, "reward/mega_energy/150.png")["reward_text"]
            == "50 Mewtwo Mega Energy"
        )

    def test_mega_energy_reward_with_unknown_pokemon_id_sets_no_text(self, qs):
        # pokemon id 999 is not present in the fixture masterfile at all, so
        # pokemon_data is None and the reward_text stays unset.
        found = [
            {
                "quest_title": "Mystery Mega",
                "quests": [
                    {
                        "quest_slug": "reward/mega_energy/999.png",
                        "quest_reward_type": 12,
                        "quest_reward_amount": 50,
                        "quest_pokemon_id": 999,
                    }
                ],
            }
        ]
        groups = qs.group_pokestops_by_reward(found)
        assert "reward_text" not in only_group(groups, "reward/mega_energy/999.png")

    def test_experience_reward(self, qs):
        found = [
            {
                "quest_title": "XP",
                "quests": [
                    {
                        "quest_slug": "reward/experience/0.png",
                        "quest_reward_type": 1,
                        "quest_reward_amount": 1000,
                    }
                ],
            }
        ]
        groups = qs.group_pokestops_by_reward(found)
        assert only_group(groups, "reward/experience/0.png")["reward_text"] == "1000 XP"

    def test_quest_without_slug_is_skipped(self, qs):
        found = [
            {
                "quest_title": "No slug",
                "quests": [{"quest_reward_type": 1, "quest_reward_amount": 100}],
            }
        ]
        assert qs.group_pokestops_by_reward(found) == {}

    def test_multiple_quests_sharing_slug_are_grouped(self, qs):
        found = [
            {
                "quest_title": "Candy",
                "quests": [
                    {
                        "quest_slug": "reward/candy/25.png",
                        "quest_reward_type": 4,
                        "quest_reward_amount": 3,
                        "quest_pokemon_id": 25,
                        "name": "Stop A",
                    },
                    {
                        "quest_slug": "reward/candy/25.png",
                        "quest_reward_type": 4,
                        "quest_reward_amount": 3,
                        "quest_pokemon_id": 25,
                        "name": "Stop B",
                    },
                ],
            }
        ]
        groups = qs.group_pokestops_by_reward(found)
        assert len(only_group(groups, "reward/candy/25.png")["pokestops"]) == 2


# --- load_translation_data / load_masterfile_data / name_map helpers ----------


class TestLoadTranslationData:
    def test_returns_cached_when_fresh(self, qs):
        qs.translationfile_data = {
            "data": {"x": "y"},
            "date": datetime.now().isoformat(),
        }
        result = qs.load_translation_data()
        assert result == qs.translationfile_data

    def test_refreshes_when_stale(self, qs, mocker):
        qs.translationfile_data = {
            "data": {"old": "value"},
            "date": (datetime.now() - timedelta(hours=48)).isoformat(),
        }
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "data": ['"key1"', '"value1"', "key2", "value2"]
        }
        mocker.patch("modules.quest_search.requests.get", return_value=mock_response)
        result = qs.load_translation_data()
        assert result["data"]["key1"] == "value1"
        assert result["data"]["key2"] == "value2"

    def test_request_exception_logs_and_returns_none(self, qs, mocker):
        qs.translationfile_data = None
        mocker.patch(
            "modules.quest_search.requests.get",
            side_effect=requests.exceptions.ConnectionError("down"),
        )
        assert qs.load_translation_data() is None


class TestLoadMasterfileData:
    def test_returns_false_when_fresh(self, qs):
        qs.masterfile_data = {
            "pokemon": {},
            "items": {},
            "date": datetime.now().isoformat(),
        }
        assert qs.load_masterfile_data() is False

    def test_refreshes_when_stale_and_filters_keys(self, qs, mocker):
        qs.masterfile_data = {
            "pokemon": {},
            "date": (datetime.now() - timedelta(days=2)).isoformat(),
        }
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "pokemon": {"25": {"name": "Pikachu"}},
            "items": {"1": {"name": "Ball"}},
            "questRewardTypes": {"1": "xp"},
            "junk_key": "discard",
        }
        mocker.patch("modules.quest_search.requests.get", return_value=mock_response)
        assert qs.load_masterfile_data() is True
        assert "junk_key" not in qs.masterfile_data
        assert "pokemon" in qs.masterfile_data
        assert "date" in qs.masterfile_data

    def test_request_exception_returns_false(self, qs, mocker):
        qs.masterfile_data = None
        mocker.patch(
            "modules.quest_search.requests.get",
            side_effect=requests.exceptions.ConnectionError("down"),
        )
        assert qs.load_masterfile_data() is False


class TestGeneratePokemonItemNameMap:
    def test_returns_early_when_masterfile_missing(self, qs):
        qs.masterfile_data = None
        qs.generate_pokemon_item_name_map()
        assert qs.pokemon_name_map == {}

    def test_returns_early_when_pokemon_key_missing(self, qs):
        qs.masterfile_data = {"items": {}}
        qs.generate_pokemon_item_name_map()
        assert qs.pokemon_name_map == {}

    def test_populates_name_maps_from_masterfile(self, qs, tmp_path):
        qs.masterfile_data = {
            "pokemon": {
                "25": {"name": "Pikachu"},
                "150": "invalid",  # triggers warning branch
            },
            "items": {
                "1": {"name": "Poké Ball"},
                "2": "Great Ball",  # string form
                "3": 999,  # unexpected — warning branch
            },
        }
        qs.POKEMON_NAME_FILE = str(tmp_path / "pokemon.json")
        qs.ITEM_NAME_FILE = str(tmp_path / "item.json")
        qs.generate_pokemon_item_name_map()
        assert qs.pokemon_name_map == {"25": "pikachu"}
        assert qs.item_name_map == {"1": "poké ball", "2": "great ball"}
        # Files should be written.
        import json as _json

        assert _json.loads((tmp_path / "pokemon.json").read_text()) == {"25": "pikachu"}

    def test_file_write_error_is_logged(self, qs, mocker):
        qs.masterfile_data = {
            "pokemon": {"25": {"name": "Pikachu"}},
            "items": {"1": {"name": "Ball"}},
        }
        qs.POKEMON_NAME_FILE = "/nonexistent/dir/pokemon.json"
        qs.ITEM_NAME_FILE = "/nonexistent/dir/item.json"
        # Should not raise — exception is caught and logged.
        qs.generate_pokemon_item_name_map()
        assert qs.pokemon_name_map == {"25": "pikachu"}


# --- get_quest_data / get_alternative_quest_data (cached DB queries) ----------


class TestGetQuestData:
    async def test_returns_cached_when_fresh(self, qs):
        qs.quest_data = {
            "data": [{"name": "stop", "quest_expiry": 4102444800}],
            "date": datetime.now().isoformat(),
        }
        result = await qs.get_quest_data()
        assert result == qs.quest_data
        qs.db.get_data_from_database.assert_not_called()

    async def test_queries_when_stale(self, qs):
        qs.quest_data = {
            "data": [],
            "date": (datetime.now() - timedelta(hours=2)).isoformat(),
        }
        qs.db.get_data_from_database.return_value = [
            {"name": "fresh", "quest_expiry": 4102444800}
        ]
        result = await qs.get_quest_data()
        assert result["data"] == [{"name": "fresh", "quest_expiry": 4102444800}]
        qs.db.get_data_from_database.assert_called_once()

    async def test_a_search_during_the_scan_does_not_keep_a_part_of_the_list(self, qs):
        qs.quest_data = {
            "data": [{"name": "first", "quest_expiry": 4102444800}],
            "date": (datetime.now() - timedelta(minutes=2)).isoformat(),
        }
        full = [{"name": str(n), "quest_expiry": 4102444800} for n in range(3)]
        qs.db.get_data_from_database.return_value = full
        assert (await qs.get_quest_data())["data"] == full

    async def test_queries_when_no_cache(self, qs):
        qs.quest_data = None
        qs.db.get_data_from_database.return_value = [
            {"name": "first", "quest_expiry": 4102444800}
        ]
        result = await qs.get_quest_data()
        assert result["data"] == [{"name": "first", "quest_expiry": 4102444800}]


class TestGetAlternativeQuestData:
    async def test_returns_cached_when_fresh(self, qs):
        qs.alternative_quest_data = {
            "data": [{"name": "ar", "alternative_quest_expiry": 4102444800}],
            "date": datetime.now().isoformat(),
        }
        result = await qs.get_alternative_quest_data()
        assert result == qs.alternative_quest_data
        qs.db.get_data_from_database.assert_not_called()

    async def test_queries_when_stale(self, qs):
        qs.alternative_quest_data = None
        qs.db.get_data_from_database.return_value = [
            {"name": "ar", "alternative_quest_expiry": 4102444800}
        ]
        result = await qs.get_alternative_quest_data()
        assert result["data"] == [
            {"name": "ar", "alternative_quest_expiry": 4102444800}
        ]


# --- find_quest_by_search_keyword / find_and_process_quest_by_search_keyword --


class TestFindQuestBySearchKeyword:
    async def test_merges_standard_and_alternative_results(self, qs, mocker):
        qs.poliswag = MagicMock()
        qs.poliswag.quest_search = qs
        # Pre-seed name maps so find_and_process_... doesn't try to read files.
        qs.pokemon_name_map = {"25": "pikachu"}
        qs.item_name_map = {"1": "poké ball"}
        qs.quest_data = {
            "data": [
                {
                    "lon": "-8.8",
                    "quest_title": "quest_catch_pokemon",
                    "quest_pokemon_id": 25,
                    "quest_item_id": 1,
                    "quest_target": "5",
                    "quest_reward_type": 7,
                    "quest_expiry": 4102444800,
                    "name": "Leiria Stop",
                    "lat": 39.7,
                    "url": "",
                }
            ],
            "date": datetime.now().isoformat(),
        }
        qs.alternative_quest_data = {"data": [], "date": datetime.now().isoformat()}
        mocker.patch.object(
            qs, "generate_quest_slug_for_image", return_value="slug.png"
        )
        result = await qs.find_quest_by_search_keyword("catch", area="leiria")
        assert result is not None
        assert result[0]["quest_title"] == "Catch 5 Pokémon"

    async def test_returns_none_when_nothing_found(self, qs):
        qs.pokemon_name_map = {"25": "pikachu"}
        qs.item_name_map = {"1": "poké ball"}
        qs.quest_data = {"data": [], "date": datetime.now().isoformat()}
        qs.alternative_quest_data = {"data": [], "date": datetime.now().isoformat()}
        assert await qs.find_quest_by_search_keyword("nothing", area="leiria") is None

    async def test_identical_quest_from_both_field_sets_has_one_stop(self, qs):
        qs.pokemon_name_map = {"25": "pikachu"}
        qs.item_name_map = {"1": "poké ball"}
        quest = {
            "name": "Fonte",
            "lat": 39.7,
            "lon": -8.8,
            "quest_title": "quest_catch_pokemon",
            "quest_target": "5",
            "quest_reward_type": 7,
            "quest_pokemon_id": 25,
            "quest_expiry": 4102444800,
        }
        alternative = {
            f"alternative_{key}" if key.startswith("quest_") else key: value
            for key, value in quest.items()
        }
        qs.get_quest_data = AsyncMock(return_value={"data": [quest]})
        qs.get_alternative_quest_data = AsyncMock(return_value={"data": [alternative]})

        result = await qs.find_quest_by_search_keyword("catch", "leiria")
        assert len(result) == 1
        assert result[0]["quest_title"] == "Catch 5 Pokémon"
        assert len(result[0]["quests"]) == 1


# --- create_quest_embed --------------------------------------------------------


class TestCreateQuestEmbed:
    def test_leiria_embed_is_blue_with_thumbnail(self, qs):
        stops = [
            {
                "lat": 39.7,
                "lon": -8.8,
                "name": "Stop A",
                "quest_slug": "reward/item/1.png",
            }
        ]
        embed = qs.create_quest_embed("Catch 5 Pokémon", stops, area="leiria")
        assert embed.title == "Catch 5 Pokémon"
        assert "Leiria" in embed.description
        assert embed.color == discord.Color.blue()
        assert embed.thumbnail.url == "https://icons.example/reward/item/1.png"
        # The stop listing lives in the description, one line per stop.
        assert "**A** · Stop A" in embed.description
        assert "Mapa" in embed.description

    def test_marinha_embed_is_green(self, qs):
        embed = qs.create_quest_embed(
            "T", [{"lat": 39.7, "lon": -8.9, "name": "S"}], area="marinha"
        )
        assert "Marinha" in embed.description
        assert embed.color == discord.Color.green()

    def test_embed_labels_are_sequential_letters(self, qs):
        stops = [
            {"lat": 39.7, "lon": -8.8, "name": f"Stop {c}", "quest_slug": "x.png"}
            for c in "XYZ"
        ]
        embed = qs.create_quest_embed("T", stops, area="leiria")
        idx_a = embed.description.index("**A**")
        idx_b = embed.description.index("**B**")
        idx_c = embed.description.index("**C**")
        assert idx_a < idx_b < idx_c

    def test_pagination_footer(self, qs):
        embed = qs.create_quest_embed("T", [], area="leiria", page=2, total_pages=5)
        assert "Página 2/5" in embed.footer.text

    def test_description_shows_stop_count(self, qs):
        stops = [{"lat": 39.7, "lon": -8.8, "name": f"S{i}"} for i in range(3)]
        embed = qs.create_quest_embed("T", stops, area="leiria")
        assert "3 pokestop" in embed.description

    def test_no_thumbnail_when_stops_lack_slug(self, qs):
        embed = qs.create_quest_embed(
            "T", [{"lat": 0, "lon": 0, "name": "X"}], area="leiria"
        )
        assert embed.thumbnail.url is None


# --- check_tracked -------------------------------------------------------------


class TestCheckTracked:
    async def test_empty_tracked_list_logs_and_exits(self, qs):
        qs.poliswag = MagicMock()
        qs.poliswag.db = AsyncMock()
        qs.poliswag.db.get_data_from_database.return_value = []
        channel = MagicMock()
        channel.send = AsyncMock()
        await qs.check_tracked(channel)
        channel.send.assert_not_called()
        qs.poliswag.utility.log_to_file.assert_called_once()

    async def test_no_matches_logs_and_exits_without_embeds(self, qs, mocker):
        qs.poliswag = MagicMock()
        qs.poliswag.db = AsyncMock()
        qs.poliswag.db.get_data_from_database.return_value = [{"target": "ditto"}]
        qs.poliswag.quest_search = qs
        mocker.patch.object(qs, "find_quest_by_search_keyword", return_value=None)
        channel = MagicMock()
        channel.send = AsyncMock()
        await qs.check_tracked(channel)
        channel.send.assert_not_awaited()
        log_msgs = [c.args[0] for c in qs.poliswag.utility.log_to_file.call_args_list]
        assert any("Nenhuma quest" in m for m in log_msgs)

    async def test_sends_summary_embeds_when_matches_found(self, qs, mocker):
        qs.poliswag = MagicMock()
        qs.poliswag.db = AsyncMock()
        qs.poliswag.db.get_data_from_database.return_value = [{"target": "pikachu"}]
        qs.poliswag.quest_search = qs
        mocker.patch.object(
            qs,
            "find_quest_by_search_keyword",
            side_effect=[
                # leiria hit
                [
                    {
                        "quest_title": "Pikachu",
                        "quests": [
                            {
                                "quest_slug": "pokemon/25.png",
                                "quest_reward_type": 7,
                                "quest_pokemon_id": 25,
                                "name": "A",
                            }
                        ],
                    }
                ],
                # marinha hit
                [
                    {
                        "quest_title": "Pikachu",
                        "quests": [
                            {
                                "quest_slug": "pokemon/25.png",
                                "quest_reward_type": 7,
                                "quest_pokemon_id": 25,
                                "name": "B",
                            }
                        ],
                    }
                ],
            ],
        )
        build_summary = mocker.patch(
            "modules.embeds.build_tracked_summary_embeds", new=AsyncMock()
        )
        channel = MagicMock()
        channel.send = AsyncMock()
        await qs.check_tracked(channel)
        # Header send plus two summary invocations (leiria + marinha).
        channel.send.assert_awaited_once()
        assert build_summary.await_count == 2


# --- quest expiry and cache correctness (item 4) -----------------------------


class TestQuestExpiryFiltering:
    def _row(self, expiry, **overrides):
        base = {
            "name": "Stop",
            "lat": 39.7,
            "lon": "-8.8",
            "url": None,
            "quest_title": "quest_catch_pokemon",
            "quest_target": "5",
            "quest_reward_type": 7,
            "quest_pokemon_id": 25,
            "quest_item_id": None,
            "quest_reward_amount": 1,
            "quest_expiry": expiry,
        }
        base.update(overrides)
        return base

    def _alt_row(self, expiry, **overrides):
        base = {
            "name": "Stop AR",
            "lat": 39.7,
            "lon": "-8.8",
            "url": None,
            "alternative_quest_title": "quest_catch_pokemon",
            "alternative_quest_target": "5",
            "alternative_quest_reward_type": 7,
            "alternative_quest_pokemon_id": 25,
            "alternative_quest_item_id": None,
            "alternative_quest_reward_amount": 1,
            "alternative_quest_expiry": expiry,
        }
        base.update(overrides)
        return base

    async def test_standard_future_kept_expired_dropped(self, qs):
        import time

        now = time.time()
        qs.quest_data = None
        qs.db.get_data_from_database.return_value = [
            self._row(now + 3600, name="Future"),
            self._row(now - 3600, name="Expired"),
        ]
        result = await qs.get_quest_data()
        names = {r["name"] for r in result["data"]}
        assert names == {"Future"}
        query = qs.db.get_data_from_database.call_args.args[0]
        assert "quest_expiry" in query
        assert "UNIX_TIMESTAMP()" in query

    async def test_alternative_future_kept_expired_dropped(self, qs):
        import time

        now = time.time()
        qs.alternative_quest_data = None
        qs.db.get_data_from_database.return_value = [
            self._alt_row(now + 3600, name="Future AR"),
            self._alt_row(now - 3600, name="Expired AR"),
        ]
        result = await qs.get_alternative_quest_data()
        names = {r["name"] for r in result["data"]}
        assert names == {"Future AR"}
        query = qs.db.get_data_from_database.call_args.args[0]
        assert "alternative_quest_expiry" in query
        assert "UNIX_TIMESTAMP()" in query

    async def test_cached_row_crossing_expiry_without_reload(self, qs):
        import time

        past = time.time() - 10
        qs.quest_data = {
            "data": [self._row(past, name="Crossed")],
            "date": datetime.now().isoformat(),
        }
        result = await qs.get_quest_data()
        assert result["data"] == []
        qs.db.get_data_from_database.assert_not_called()

    async def test_cached_alternative_row_crossing_expiry_without_reload(self, qs):
        import time

        past = time.time() - 10
        qs.alternative_quest_data = {
            "data": [self._alt_row(past, name="Crossed AR")],
            "date": datetime.now().isoformat(),
        }
        result = await qs.get_alternative_quest_data()
        assert result["data"] == []
        qs.db.get_data_from_database.assert_not_called()

    async def test_missing_expiry_is_never_live(self, qs):
        qs.quest_data = {
            "data": [{"name": "legacy"}],
            "date": datetime.now().isoformat(),
        }
        result = await qs.get_quest_data()
        assert result["data"] == []
        qs.db.get_data_from_database.assert_not_called()

    def test_is_quest_relevant_excludes_expired(self, qs):
        import time

        now = time.time()
        qs.pokemon_name_map = {}
        qs.item_name_map = {}
        future = self._row(now + 3600)
        expired = self._row(now - 3600)
        assert qs.is_quest_relevant(future, "catch", [], [], area="leiria") is True
        assert qs.is_quest_relevant(expired, "catch", [], [], area="leiria") is False

    def test_is_quest_relevant_missing_expiry_never_matches(self, qs):
        quest = {
            "lon": "-8.8",
            "quest_title": "quest_catch_pokemon",
            "quest_target": "5",
            "quest_reward_type": 7,
        }
        assert qs.is_quest_relevant(quest, "catch", [], [], area="leiria") is False


class TestLisbonDayRollover:
    def test_same_lisbon_day_today_is_true(self, qs):
        from modules.quest_search import _same_lisbon_day

        assert _same_lisbon_day(datetime.now().isoformat()) is True

    def test_same_lisbon_day_yesterday_is_false(self, qs):
        from modules.quest_search import _same_lisbon_day

        yesterday = (datetime.now() - timedelta(days=1)).isoformat()
        assert _same_lisbon_day(yesterday) is False

    def test_same_lisbon_day_malformed_is_false(self, qs):
        from modules.quest_search import _same_lisbon_day

        assert _same_lisbon_day("not-a-date") is False
        assert _same_lisbon_day(None) is False

    async def test_stale_lisbon_day_forces_refetch(self, qs):
        qs.quest_data = {
            "data": [{"name": "yesterday"}],
            "date": (datetime.now() - timedelta(days=1)).isoformat(),
        }
        qs.db.get_data_from_database.return_value = [
            {"name": "today", "quest_expiry": 4102444800}
        ]
        result = await qs.get_quest_data()
        assert result["data"] == [{"name": "today", "quest_expiry": 4102444800}]
        qs.db.get_data_from_database.assert_called_once()

    async def test_fresh_day_does_not_refetch(self, qs):
        qs.quest_data = {
            "data": [{"name": "cached", "quest_expiry": 4102444800}],
            "date": datetime.now().isoformat(),
        }
        result = await qs.get_quest_data()
        assert result["data"] == [{"name": "cached", "quest_expiry": 4102444800}]
        qs.db.get_data_from_database.assert_not_called()


class TestTranslateFallback:
    def test_unknown_key_with_data_returns_original(self, qs):
        assert (
            qs._translate_quest_title("quest_unknown_key", "5") == "quest_unknown_key"
        )

    def test_empty_translation_value_returns_original(self, qs):
        qs.translationfile_data = {"data": {"quest_catch_pokemon": ""}}
        assert (
            qs._translate_quest_title("quest_catch_pokemon", "5")
            == "quest_catch_pokemon"
        )

    def test_whitespace_translation_value_returns_original(self, qs):
        qs.translationfile_data = {"data": {"quest_catch_pokemon": "   "}}
        assert (
            qs._translate_quest_title("quest_catch_pokemon", "5")
            == "quest_catch_pokemon"
        )

    def test_malformed_envelope_returns_original(self, qs):
        qs.translationfile_data = {"data": None}
        assert (
            qs._translate_quest_title("quest_catch_pokemon", "5")
            == "quest_catch_pokemon"
        )
        qs.translationfile_data = {}
        assert (
            qs._translate_quest_title("quest_catch_pokemon", "5")
            == "quest_catch_pokemon"
        )
        qs.translationfile_data = {"data": "not-a-dict"}
        assert (
            qs._translate_quest_title("quest_catch_pokemon", "5")
            == "quest_catch_pokemon"
        )

    def test_known_translation_still_substitutes(self, qs):
        assert (
            qs._translate_quest_title("quest_catch_pokemon", "5") == "Catch 5 Pokémon"
        )

    def test_missing_data_uses_raw_title_in_search(self, qs):
        qs.translationfile_data = {"data": {}}
        found = []
        quest = {"quest_title": "quest_unknown_key", "quest_target": "5"}
        qs.add_quest_to_found_quests(found, quest)
        assert found[0]["quest_title"] == "quest_unknown_key"


# --- review fixes: duplicates, event loop, missing data ------------------------


def _stardust_stop(name="Stop", lat=39.75, lon=-8.80, title="quest_catch_pokemon"):
    return {
        "name": name,
        "lat": lat,
        "lon": lon,
        "quest_title": title,
        "quest_target": 3,
        "quest_reward_type": 3,
        "quest_reward_amount": 500,
        "quest_pokemon_id": None,
        "quest_item_id": None,
        "quest_expiry": 4102444800,
    }


class TestOverlappingTrackedWords:
    async def test_a_stop_matched_by_two_words_counts_once(self, qs, mocker):
        qs.poliswag.db = AsyncMock()
        qs.poliswag.db.get_data_from_database.return_value = [
            {"target": "stardust"},
            {"target": "catch"},
        ]
        qs.poliswag.quest_search = qs
        stop = _stardust_stop()
        qs.get_quest_data = AsyncMock(return_value={"data": [stop]})
        qs.get_alternative_quest_data = AsyncMock(return_value={"data": []})
        mocker.patch("modules.quest_search.scan_areas.ensure", AsyncMock())
        mocker.patch("modules.quest_search.scan_areas.area_for", return_value="leiria")
        build = mocker.patch(
            "modules.embeds.build_tracked_summary_embeds", new=AsyncMock()
        )
        channel = MagicMock()
        channel.send = AsyncMock()

        await qs.check_tracked(channel)

        groups = [g for call in build.await_args_list for g in call.args[1].values()]
        assert groups and all(len(g["pokestops"]) == 1 for g in groups)


class TestTrackedRunYields:
    async def test_other_tasks_run_between_searches(self, qs, mocker):
        qs.poliswag.db = AsyncMock()
        qs.poliswag.db.get_data_from_database.return_value = [
            {"target": f"word{i}"} for i in range(5)
        ]
        qs.poliswag.quest_search = qs
        ticks = []
        seen = []

        async def find(search, area):
            seen.append(len(ticks))

        async def ticker():
            while True:
                ticks.append(1)
                await asyncio.sleep(0)

        mocker.patch.object(qs, "find_quest_by_search_keyword", side_effect=find)
        mocker.patch("modules.quest_search.scan_areas.ensure", AsyncMock())
        task = asyncio.create_task(ticker())
        await qs.check_tracked(MagicMock())
        task.cancel()

        assert seen == sorted(set(seen))


class TestFenceTestOnlyForMatches:
    def test_a_quest_that_does_not_match_is_not_located(self, qs, mocker):
        area_for = mocker.patch(
            "modules.quest_search.scan_areas.area_for", return_value="leiria"
        )
        stop = _stardust_stop()
        assert not qs.is_quest_relevant(stop, "ditto", [], [], "leiria")
        area_for.assert_not_called()
        assert qs.is_quest_relevant(stop, "catch", [], [], "leiria")
        assert not qs.is_quest_relevant(stop, "catch", [], [], "marinha")


class TestAddWithIndex:
    def test_same_groups_as_without_an_index(self, qs):
        stops = [
            _stardust_stop(f"S{i % 7}", title=f"quest_{i % 3}") for i in range(60)
        ]
        plain, indexed, index = [], [], {}
        for stop in stops:
            qs.add_quest_to_found_quests(plain, stop)
            qs.add_quest_to_found_quests(indexed, stop, index)
        assert indexed == plain
        assert [len(g["quests"]) for g in plain] == [7, 7, 7]


class TestNearestNeighborOrder:
    def test_same_walk_as_the_plain_greedy(self, qs):
        rng = random.Random(7)
        # A coarse grid gives equal distances and repeated stops.
        stops = [
            {"name": "s", "lat": rng.randrange(6) / 10, "lon": str(rng.randrange(6))}
            for _ in range(120)
        ]

        remaining = list(stops)
        current = max(remaining, key=lambda s: float(s["lat"]))
        remaining.remove(current)
        expected = [current]
        while remaining:
            current = min(
                remaining,
                key=lambda s: (float(s["lat"]) - float(expected[-1]["lat"])) ** 2
                + (float(s["lon"]) - float(expected[-1]["lon"])) ** 2,
            )
            remaining.remove(current)
            expected.append(current)

        assert qs._sort_nearest_neighbor(stops) == expected


class TestWithoutMasterfile:
    def test_grouping_an_item_reward_does_not_fail(self, qs):
        qs.masterfile_data = None
        stop = {
            **_stardust_stop(),
            "quest_reward_type": 2,
            "quest_item_id": 1,
            "quest_slug": "reward/unknown/0.png",
        }
        groups = qs.group_pokestops_by_reward([{"quest_title": "T", "quests": [stop]}])
        assert [len(g["pokestops"]) for g in groups.values()] == [1]

    def test_missing_name_files_give_no_ids(self, qs):
        assert qs.get_pokemon_id_by_pokemon_name_map("pika") == []
        assert qs.get_item_id_by_item_name_map("ball") == []


class TestNameMapRebuild:
    def test_maps_in_use_are_replaced_not_mutated(self, qs, tmp_path):
        qs.POKEMON_NAME_FILE = str(tmp_path / "pokemon.json")
        qs.ITEM_NAME_FILE = str(tmp_path / "item.json")
        qs.pokemon_name_map = old_pokemon = {"1": "bulbasaur"}
        qs.item_name_map = old_item = {"9": "old"}
        qs.generate_pokemon_item_name_map()
        assert old_pokemon == {"1": "bulbasaur"}
        assert old_item == {"9": "old"}
        assert qs.pokemon_name_map["25"] == "pikachu"
        assert qs.item_name_map["2"] == "great ball"


class TestStopWithoutName:
    def test_embed_says_pokestop(self, qs):
        embed = qs.create_quest_embed(
            "T", [{"lat": 39.7, "lon": -8.8, "name": None}], area="leiria"
        )
        assert "**A** · Pokéstop" in embed.description
        assert "None" not in embed.description
