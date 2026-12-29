"""Golbat rows and raids shared by the raid board's tests."""

from modules.raid_feed import Raid

NOW = 1_798_640_000  # 2026-12-30 14:13:20 in Lisbon


def row(**changes):
    """A Thundurus raid at a Gym in Leiria, as Golbat stores it."""
    return {
        "id": "gym1.16",
        "name": "Skatepark",
        "lat": 39.744,
        "lon": -8.807,
        "raid_level": 5,
        "raid_pokemon_id": 642,
        "raid_pokemon_form": 143,
        "raid_pokemon_evolution": 0,
        "raid_pokemon_alignment": 0,
        "raid_battle_timestamp": NOW - 600,
        "raid_end_timestamp": NOW + 2100,
        "boss_name": "Thundurus",
        "form_name": "Therian",
        **changes,
    }


def raid(gym_id="gym1.16", **changes):
    return Raid(
        **{
            "gym_id": gym_id,
            "gym": "Skatepark",
            "lat": 39.744,
            "lon": -8.807,
            "area": "leiria",
            "level": 5,
            "pokemon_id": 642,
            "form": 143,
            "evolution": 0,
            "alignment": 0,
            "name": "Thundurus (Therian)",
            "battle": NOW - 600,
            "end": NOW + 2100,
            **changes,
        }
    )


def egg(gym_id="gym2.16", **changes):
    return raid(
        gym_id,
        **{
            "gym": "Fonte Luminosa",
            "pokemon_id": 0,
            "form": 0,
            "name": "Ovo 5★",
            "battle": NOW + 1800,
            "end": NOW + 4500,
            **changes,
        },
    )
