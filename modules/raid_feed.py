"""The raids people make groups for, read from the scanner's Gyms.

Only the tiers that need a group (the site marks the same ones as `open` in
its lib/game-labels.ts). No Discord here: modules/raid_views.py draws them and
modules/raid_board.py keeps the board and the groups.
"""

import math
import re
from dataclasses import dataclass
from datetime import datetime
from itertools import product
from zoneinfo import ZoneInfo

from modules import scan_areas
from modules.pokemon_sprites import CDN_SPRITE_BASE, LARGE_SPRITE_BASE, sprite_map

LISBON = ZoneInfo("Europe/Lisbon")

# Golbat's raid_level, in the order the board shows them: the name on a button
# or a card, and the word on the banner (its fonts have no star).
TIERS = {
    5: ("5★", "5 estrelas"),
    7: ("Mega lendária", "Mega"),
    10: ("Primal", "Primal"),
    8: ("Ultra Beast", "Ultra Beast"),
    9: ("Elite", "Elite"),
    17: ("Super Mega 5★", "Super Mega"),
    6: ("Mega", "Mega"),
    16: ("Super Mega 4★", "Super Mega"),
    15: ("Shadow 5★", "Shadow"),
}
_RANK = {level: rank for rank, level in enumerate(TIERS)}
_SHADOW = 1  # raid_pokemon_alignment
# raid_pokemon_evolution (the game's HoloTemporaryEvolutionId).
_EVOLUTIONS = {1: "Mega {}", 2: "Mega {} X", 3: "Mega {} Y", 4: "Primal {}"}

# A raid that ends sooner than this is too late to gather people for.
MIN_LEFT = 300

_SQL = f"""
    SELECT g.id, g.name, g.lat, g.lon, g.raid_level, g.raid_pokemon_id,
           g.raid_pokemon_form, g.raid_pokemon_evolution, g.raid_pokemon_alignment,
           g.raid_battle_timestamp, g.raid_end_timestamp,
           COALESCE(nf.name, ns.name) AS boss_name, nf.form_name
    FROM gym g
    LEFT JOIN poliswag.pokemon_name nf
           ON nf.pokemon_id = g.raid_pokemon_id AND nf.form_id = g.raid_pokemon_form
    LEFT JOIN poliswag.pokemon_name ns
           ON ns.pokemon_id = g.raid_pokemon_id AND ns.form_id = 0
    WHERE g.deleted = 0 AND g.raid_level IN ({", ".join(map(str, TIERS))})
      AND g.raid_end_timestamp > %s
    ORDER BY g.raid_end_timestamp, g.name
"""


@dataclass(frozen=True)
class Raid:
    gym_id: str
    gym: str
    lat: float
    lon: float
    area: str
    level: int
    pokemon_id: int  # 0 while it is an egg
    form: int
    evolution: int
    alignment: int
    name: str  # the boss, or "Ovo 5★"
    battle: int
    end: int

    @property
    def key(self) -> str:
        """This raid at this Gym; the same before and after the egg opens."""
        return f"{self.gym_id}:{self.battle}"

    @property
    def egg(self) -> bool:
        return self.pokemon_id == 0

    @property
    def boss(self) -> str:
        """What one button of the board stands for."""
        if self.egg:
            return f"{self.level}-0"
        return (
            f"{self.level}-{self.pokemon_id}-{self.form}"
            f"-{self.evolution}-{self.alignment}"
        )

    @property
    def tier(self) -> str:
        return TIERS[self.level][0]


def _boss_name(row, level, evolution, alignment) -> str:
    name = row["boss_name"] or f"#{row['raid_pokemon_id']}"
    if evolution in _EVOLUTIONS:
        return _EVOLUTIONS[evolution].format(name)
    if row["form_name"]:
        name = f"{name} ({row['form_name']})"
    return f"Shadow {name}" if alignment == _SHADOW or level == 15 else name


def shape(rows, now) -> list[Raid]:
    """Golbat's rows as raids, without the ones outside every scan area."""
    raids = []
    for row in rows:
        lat, lon = float(row["lat"]), float(row["lon"])
        area = scan_areas.area_for(lat, lon)
        if area is None:
            continue
        level = int(row["raid_level"])
        battle = int(row["raid_battle_timestamp"] or 0)
        hatched = battle <= now and (row["raid_pokemon_id"] or 0) > 0
        evolution = int(row["raid_pokemon_evolution"] or 0) if hatched else 0
        alignment = int(row["raid_pokemon_alignment"] or 0) if hatched else 0
        raids.append(
            Raid(
                gym_id=row["id"],
                gym=(row["name"] or "").strip() or "Gym sem nome",
                lat=lat,
                lon=lon,
                area=area,
                level=level,
                pokemon_id=int(row["raid_pokemon_id"]) if hatched else 0,
                form=int(row["raid_pokemon_form"] or 0) if hatched else 0,
                evolution=evolution,
                alignment=alignment,
                name=(
                    _boss_name(row, level, evolution, alignment)
                    if hatched
                    else f"Ovo {TIERS[level][0]}"
                ),
                battle=battle,
                end=int(row["raid_end_timestamp"]),
            )
        )
    return raids


async def read_raids(scanner_db, now) -> list[Raid]:
    rows = await scanner_db.get_data_from_database(_SQL, params=(int(now),))
    return shape(rows or [], now)


def joinable(raids, now) -> list[Raid]:
    return [raid for raid in raids if raid.end - now >= MIN_LEFT]


def by_boss(raids) -> list[tuple[Raid, int]]:
    """One raid for each boss with its count of Gyms: bosses first, by tier
    and count, then the eggs by tier."""
    counts, samples = {}, {}
    for raid in raids:
        counts[raid.boss] = counts.get(raid.boss, 0) + 1
        samples.setdefault(raid.boss, raid)
    return sorted(
        ((raid, counts[boss]) for boss, raid in samples.items()),
        key=lambda item: (
            item[0].egg,
            _RANK[item[0].level],
            -item[1],
            item[0].name,
        ),
    )


def tier_words(raids) -> list[str]:
    """The banner's words for the tiers present, in the board's order."""
    levels = sorted({raid.level for raid in raids}, key=_RANK.get)
    return list(dict.fromkeys(TIERS[level][1] for level in levels))


def art_name(raid) -> str:
    """The icon set's file name for a boss ("870_e1", "483_a1", "642_f143")."""
    known = sprite_map()
    for evolution, alignment, form in product(
        (f"_e{raid.evolution}", "") if raid.evolution else ("",),
        (f"_a{raid.alignment}", "") if raid.alignment else ("",),
        (f"_f{raid.form}", "") if raid.form else ("",),
    ):
        name = f"{raid.pokemon_id}{evolution}{form}{alignment}"
        if f"{CDN_SPRITE_BASE}/{name}.png" in known:
            return name
    return "0"


def art_url(raid, *, large=False) -> str:
    if raid.egg:
        # The set has no egg for the Super Mega tiers; they use the Mega one.
        level = 6 if raid.level in (16, 17) else raid.level
        return f"{CDN_SPRITE_BASE.removesuffix('/pokemon')}/raid/egg/{level}.png"
    base = LARGE_SPRITE_BASE if large else CDN_SPRITE_BASE
    return f"{base}/{art_name(raid)}.png"


def clock(timestamp) -> str:
    """HH:MM in Portugal, for text where Discord shows no timestamps."""
    return datetime.fromtimestamp(timestamp, LISBON).strftime("%H:%M")


def suggest_start(raid, now) -> int:
    """A quarter of an hour to get there, on a round five minutes; not before
    the egg opens, and ten minutes before the end at the latest."""
    start = math.ceil(max(now + 900, raid.battle) / 300) * 300
    return int(max(min(start, raid.end - 600), raid.battle, now))


_TIME = re.compile(r"\s*(\d{1,2})\s*[:h.]?\s*(\d{2})\s*", re.I)


def parse_start(text, raid, now) -> int | None:
    """The time a member wrote ("18:45", "18h45"), if the raid is on then."""
    match = _TIME.fullmatch(text or "")
    if not match or int(match[1]) > 23 or int(match[2]) > 59:
        return None
    start = datetime.fromtimestamp(now, LISBON).replace(
        hour=int(match[1]), minute=int(match[2]), second=0, microsecond=0
    )
    start = int(start.timestamp())
    return start if max(raid.battle, now - 60) <= start <= raid.end else None


def distance(raid, other) -> float:
    """Metres between two Gyms; flat earth is right to a metre in a town."""
    north = (raid.lat - other.lat) * 111_320
    east = (raid.lon - other.lon) * 111_320 * math.cos(math.radians(raid.lat))
    return math.hypot(north, east)
