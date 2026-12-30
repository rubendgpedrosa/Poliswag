import asyncio
import json
import logging
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import discord
import requests

from modules import scan_areas
from modules.config import Config
from modules.embeds import status_embed

HTTP_TIMEOUT_SECONDS = 15
# Short: during the night scan each minute adds quests, and one search must not
# keep that part of the list for everyone.
QUEST_CACHE = timedelta(minutes=1)


def _cache_fresh(entry, max_age: timedelta) -> bool:
    if not entry:
        return False
    return datetime.now() - datetime.fromisoformat(entry["date"]) < max_age


_LISBON = ZoneInfo("Europe/Lisbon")


def _same_lisbon_day(iso_date: str) -> bool:
    """Whether a cached ``date`` ISO string falls on today's Europe/Lisbon day.

    Quest publications reset at Lisbon midnight, so a cache stamped yesterday
    is stale even when it is still within QUEST_CACHE.
    Naive stamps are Lisbon wall time (the container runs Europe/Lisbon).
    """
    try:
        cached = datetime.fromisoformat(iso_date)
    except (ValueError, TypeError):
        return False
    try:
        now_lisbon = datetime.now(_LISBON)
        if cached.tzinfo is None:
            cached_lisbon = cached.replace(tzinfo=_LISBON)
        else:
            cached_lisbon = cached.astimezone(_LISBON)
        return cached_lisbon.date() == now_lisbon.date()
    except Exception:
        return False


def _cache_usable(entry, max_age: timedelta) -> bool:
    """Fresh by age *and* stamped on today's Lisbon day."""
    if not entry or "date" not in entry:
        return False
    try:
        age_ok = datetime.now() - datetime.fromisoformat(entry["date"]) < max_age
    except (ValueError, TypeError):
        return False
    return age_ok and _same_lisbon_day(entry["date"])


def _row_is_live(row: dict, now_ts: float) -> bool:
    """Whether a scanner row has not expired yet.

    A row is live only when every expiry column it carries is a parseable
    future timestamp; a missing, null, malformed or past expiry means the
    quest is gone. Production SELECTs always return an expiry column, so a
    row without one can never be trusted as live (read-only: callers SELECT).
    """
    seen = False
    for key in ("quest_expiry", "alternative_quest_expiry"):
        if key in row:
            seen = True
            value = row[key]
            if value is None:
                return False
            try:
                expiry_ts = float(value)
            except (TypeError, ValueError):
                return False
            if not expiry_ts > now_ts:
                return False
    return seen


def _filter_live_rows(rows, now_ts=None):
    if not rows:
        return []
    if now_ts is None:
        now_ts = time.time()
    return [row for row in rows if _row_is_live(row, now_ts)]


_QUEST_FIELD_NAMES = (
    "title",
    "target",
    "reward_type",
    "reward_amount",
    "pokemon_id",
    "item_id",
)


def _quest_fields(quest: dict) -> dict:
    """Return normalized quest fields from either scanner field set.

    Each column is checked independently: a row may have ``alternative_quest_*``
    for some fields and ``quest_*`` for others, so we pick per-field whether the
    alternative key is present.
    """
    out = {}
    for name in _QUEST_FIELD_NAMES:
        alt_key = f"alternative_quest_{name}"
        key = alt_key if alt_key in quest else f"quest_{name}"
        out[name] = quest.get(key)
    if out["title"] is None:
        out["title"] = ""
    return out


class QuestSearch:
    def __init__(self, poliswag):
        self.poliswag = poliswag
        self.db = poliswag.scanner_db
        self.POKEMON_NAME_FILE = Config.POKEMON_NAME_FILE
        self.ITEM_NAME_FILE = Config.ITEM_NAME_FILE
        self.UI_ICONS_URL = Config.UI_ICONS_URL

        self.masterfile_data = None
        self.translationfile_data = None
        self.quest_data = None
        self.alternative_quest_data = None
        self.pokemon_name_map = {}
        self.item_name_map = {}

        self.load_translation_data()
        self.load_masterfile_data()
        self.generate_pokemon_item_name_map()

    def load_translation_data(self):
        if _cache_fresh(self.translationfile_data, timedelta(hours=24)):
            return self.translationfile_data

        try:
            response = requests.get(
                Config.TRANSLATIONFILE_ENDPOINT, timeout=HTTP_TIMEOUT_SECONDS
            )
            response.raise_for_status()

            translation_data = response.json().get("data", [])
            translated_dict = {
                translation_data[i].strip('"'): translation_data[i + 1].strip('"')
                for i in range(0, len(translation_data), 2)
            }
            self.translationfile_data = {
                "data": translated_dict,
                "date": datetime.now().isoformat(),
            }
            return self.translationfile_data
        except requests.exceptions.RequestException as e:
            logging.error(f"Error loading translation data: {e}")
            return None

    def load_masterfile_data(self):
        if _cache_fresh(self.masterfile_data, timedelta(hours=24)):
            return False

        try:
            response = requests.get(
                Config.MASTERFILE_ENDPOINT, timeout=HTTP_TIMEOUT_SECONDS
            )
            response.raise_for_status()

            masterfile_json = response.json()
            self.masterfile_data = {
                key: value
                for key, value in masterfile_json.items()
                if key in ["items", "questRewardTypes", "pokemon"]
            }
            self.masterfile_data["date"] = datetime.now().isoformat()
            return True
        except requests.exceptions.RequestException as e:
            logging.error(f"Error loading masterfile data: {e}")
            return False

    def generate_pokemon_item_name_map(self):
        if not self.masterfile_data or "pokemon" not in self.masterfile_data:
            logging.error("Error: Masterfile data or 'pokemon' key is missing.")
            return

        # Add debugging to check structure
        if "pokemon" in self.masterfile_data:
            sample_pokemon = next(iter(self.masterfile_data["pokemon"].items()), None)
            logging.info(f"Sample pokemon structure: {sample_pokemon}")

        if "items" in self.masterfile_data:
            sample_item = next(iter(self.masterfile_data["items"].items()), None)
            logging.info(f"Sample item structure: {sample_item}")

        # Built aside and assigned once: this runs in a worker thread while
        # searches iterate the current maps.
        pokemon_name_map = {}
        for pokemon_id, details in self.masterfile_data["pokemon"].items():
            if isinstance(details, dict) and "name" in details:
                pokemon_name_map[pokemon_id] = details["name"].lower()
            else:
                # Handle the case where details is a string or doesn't have a "name" key
                logging.warning(
                    f"Unexpected pokemon data format for ID {pokemon_id}: {details}"
                )

        item_name_map = {}
        for item_id, details in self.masterfile_data["items"].items():
            if isinstance(details, dict) and "name" in details:
                item_name_map[item_id] = details["name"].lower()
            elif isinstance(details, str):
                # If details is directly a string, use it as the name
                item_name_map[item_id] = details.lower()
            else:
                logging.warning(
                    f"Unexpected item data format for ID {item_id}: {details}"
                )

        self.pokemon_name_map = pokemon_name_map
        self.item_name_map = item_name_map

        try:
            with open(self.POKEMON_NAME_FILE, "w") as file:
                json.dump(pokemon_name_map, file, indent=4)
            with open(self.ITEM_NAME_FILE, "w") as file:
                json.dump(item_name_map, file, indent=4)
        except Exception as e:
            logging.error(f"Error generating pokemon/item name map: {e}")

    @staticmethod
    def _read_name_file(path):
        """A saved name map; empty when there is no readable file yet."""
        try:
            with open(path, "r") as file:
                return json.load(file)
        except (OSError, ValueError) as e:
            logging.warning(f"Name map unavailable ({path}): {e}")
            return {}

    def get_pokemon_id_by_pokemon_name_map(self, search_keyword):
        if not self.pokemon_name_map:
            self.pokemon_name_map = self._read_name_file(self.POKEMON_NAME_FILE)

        if not self.pokemon_name_map:
            return []

        matching_ids = []
        search_keyword_lower = search_keyword.lower()

        for pokemon_id, pokemon_name in self.pokemon_name_map.items():
            if search_keyword_lower in pokemon_name:
                matching_ids.append(pokemon_id)
        return matching_ids

    def get_item_id_by_item_name_map(self, search_keyword):
        if not self.item_name_map:
            self.item_name_map = self._read_name_file(self.ITEM_NAME_FILE)

        if not self.item_name_map:
            return []

        matching_ids = []
        search_keyword_lower = search_keyword.lower()

        for item_id, item_name in self.item_name_map.items():
            if search_keyword_lower in item_name:
                matching_ids.append(item_id)
        return matching_ids

    async def get_quest_data(self):
        if _cache_usable(self.quest_data, QUEST_CACHE):
            live = _filter_live_rows(self.quest_data.get("data", []))
            return {"data": live, "date": self.quest_data["date"]}

        quest_data = await self.db.get_data_from_database("""
            SELECT name, lat, lon, url, quest_title, quest_pokemon_id, quest_reward_type, quest_item_id, quest_reward_amount, quest_target, quest_expiry
            FROM pokestop WHERE quest_reward_type IS NOT NULL AND deleted = 0 AND quest_expiry > UNIX_TIMESTAMP();
        """)
        live = _filter_live_rows(quest_data)
        self.quest_data = {"data": live, "date": datetime.now().isoformat()}
        return self.quest_data

    async def get_alternative_quest_data(self):
        if _cache_usable(self.alternative_quest_data, QUEST_CACHE):
            live = _filter_live_rows(self.alternative_quest_data.get("data", []))
            return {"data": live, "date": self.alternative_quest_data["date"]}

        alternative_quest_data = await self.db.get_data_from_database("""
            SELECT name, lat, lon, url, alternative_quest_title, alternative_quest_pokemon_id, alternative_quest_reward_type, alternative_quest_item_id, alternative_quest_reward_amount, alternative_quest_target, alternative_quest_expiry
            FROM pokestop WHERE alternative_quest_reward_type IS NOT NULL AND deleted = 0 AND alternative_quest_expiry > UNIX_TIMESTAMP();
        """)
        live = _filter_live_rows(alternative_quest_data)
        self.alternative_quest_data = {
            "data": live,
            "date": datetime.now().isoformat(),
        }
        return self.alternative_quest_data

    async def find_quest_by_search_keyword(self, search, area):
        """Find quests by a search keyword inside one registry area."""
        search = search.lower()
        await scan_areas.ensure()
        quest_data = (await self.get_quest_data())["data"]
        alternative_quest_data = (await self.get_alternative_quest_data())["data"]

        found_quests = self.find_and_process_quest_by_search_keyword(
            search, area, quest_data + alternative_quest_data
        )

        return found_quests if found_quests else None

    def find_and_process_quest_by_search_keyword(self, search, area, quest_data):
        found_quests = []
        index = {}
        mapped_pokemon_ids = self.get_pokemon_id_by_pokemon_name_map(search)
        mapped_item_ids = self.get_item_id_by_item_name_map(search)

        for quest in quest_data:
            if self.is_quest_relevant(
                quest, search, mapped_pokemon_ids, mapped_item_ids, area
            ):
                quest["quest_slug"] = self.generate_quest_slug_for_image(quest)
                self.add_quest_to_found_quests(found_quests, quest, index)

        return found_quests

    def is_quest_relevant(
        self, quest, search, mapped_pokemon_ids, mapped_item_ids, area
    ):
        if not _row_is_live(quest, time.time()):
            return False
        fields = _quest_fields(quest)
        quest_title = (fields["title"] or "").lower()
        quest_pokemon_id = str(fields["pokemon_id"] or "")
        quest_item_id = str(fields["item_id"] or "")
        quest_target = str(fields["target"] or "")
        quest_reward_type = fields["reward_type"] or ""

        quest_title_translated = self._translate_quest_title(quest_title, quest_target)

        matches = (
            search in quest_title_translated.lower()
            or quest_pokemon_id in mapped_pokemon_ids
            or quest_item_id in mapped_item_ids
            or (search in "mega energy" and quest_reward_type == 12)
            or (search in "experience" and quest_reward_type == 1)
            or (search in "stardust" and quest_reward_type == 3)
        )
        # The fence test is the expensive one: only for quests that match.
        return matches and self.is_location_relevant(quest, area)

    def _translate_quest_title(self, quest_title, quest_target):
        """Look up the PT translation for a quest title.

        Falls back to the original (untranslated) title whenever there is no
        usable translation: data not loaded, malformed envelope, or a missing
        / empty entry for this key.
        """
        if self.translationfile_data is None:
            logging.warning("Translation data is not available.")
            return quest_title
        data = (
            self.translationfile_data.get("data")
            if isinstance(self.translationfile_data, dict)
            else None
        )
        if not isinstance(data, dict):
            return quest_title
        translated = data.get(quest_title)
        if not isinstance(translated, str) or not translated.strip():
            return quest_title
        return translated.replace("{0}", str(quest_target or ""))

    def is_location_relevant(self, quest, area):
        """Whether the stop is inside the given registry area's fence."""
        try:
            lat = float(quest["lat"])
            lon = float(quest["lon"])
        except (KeyError, TypeError, ValueError):
            return False
        return scan_areas.area_for(lat, lon) == area

    def add_quest_to_found_quests(self, found_quests, quest, index=None):
        """Add the quest under its title, once per stop, picture and amount.

        ``index`` (title -> (group, stop keys)) lets a caller that adds many
        quests avoid rebuilding the keys each time; it must be used for every
        add to ``found_quests``.
        """
        fields = _quest_fields(quest)
        quest_title = (fields["title"] or "").lower()
        quest_target = fields["target"]

        quest_target_str = str(quest_target) if quest_target is not None else ""

        quest_title_translated = self._translate_quest_title(
            quest_title, quest_target_str
        )

        def stop_key(stop):
            return (
                stop.get("name"),
                stop.get("lat"),
                stop.get("lon"),
                stop.get("quest_slug"),
                stop.get(
                    "alternative_quest_reward_amount", stop.get("quest_reward_amount")
                ),
            )

        if index is None:
            index = {
                group["quest_title"]: (group, {stop_key(s) for s in group["quests"]})
                for group in found_quests
            }
        if quest_title_translated not in index:
            group = {"quest_title": quest_title_translated, "quests": []}
            found_quests.append(group)
            index[quest_title_translated] = (group, set())
        group, existing = index[quest_title_translated]
        key = stop_key(quest)
        if key not in existing:
            existing.add(key)
            group["quests"].append(quest)

    def generate_quest_slug_for_image(self, quest):
        """Generate a quest slug for image URLs."""
        fields = _quest_fields(quest)
        quest_reward_type = fields["reward_type"]
        quest_reward_amount = fields["reward_amount"]
        quest_pokemon_id = fields["pokemon_id"]
        quest_item_id = fields["item_id"]

        if self.masterfile_data is None:
            logging.warning("Masterfile data is not available.")
            return "reward/unknown/0.png"

        if quest_reward_type == 1:  # Experience
            return "reward/experience/0.png"
        elif quest_reward_type == 2:  # Item
            return f"reward/item/{quest_item_id}.png"
        elif quest_reward_type == 3:  # Stardust
            return "reward/stardust/0.png"
        elif quest_reward_type == 4:  # Candies
            return f"reward/candy/{quest_pokemon_id}.png"
        elif quest_reward_type == 7:  # Pokemon
            return f"pokemon/{quest_pokemon_id}.png"
        elif quest_reward_type == 12:  # Mega Energy
            return f"reward/mega_energy/{quest_pokemon_id}.png"
        else:
            try:
                reward_type_name = self.masterfile_data["questRewardTypes"][
                    str(quest_reward_type)
                ]
                return f"reward/{reward_type_name.replace(' ', '_').lower()}/{quest_reward_amount}.png"
            except KeyError:
                logging.warning(
                    f"Unknown quest reward type: {quest_reward_type} - Using default icon"
                )
                return "reward/unknown/0.png"

    def _sort_nearest_neighbor(self, stops: list) -> list:
        """Return stops sorted into a greedy nearest-neighbor walk.

        Starts from the northernmost stop (highest lat) for a consistent
        anchor, then repeatedly picks the closest unvisited stop.
        """
        if len(stops) <= 1:
            return list(stops)
        remaining = [(float(s["lat"]), float(s["lon"]), s) for s in stops]
        start = max(range(len(remaining)), key=lambda i: remaining[i][0])
        lat, lon, stop = remaining.pop(start)
        result = [stop]
        while remaining:
            distances = [(a - lat) ** 2 + (o - lon) ** 2 for a, o, _ in remaining]
            lat, lon, stop = remaining.pop(distances.index(min(distances)))
            result.append(stop)
        return result

    def group_pokestops_geographically(self, pokestops, max_per_group=10):
        """Sort pokestops into a walkable nearest-neighbor route, then chunk.

        Splits at the largest geographic gap within a ±3-stop window of each
        target boundary, so page breaks fall at natural cluster edges rather
        than arbitrary stop counts.
        """
        sorted_stops = self._sort_nearest_neighbor(pokestops)
        n = len(sorted_stops)
        if n <= max_per_group:
            return [sorted_stops]

        def dist_sq(a, b):
            return (float(a["lat"]) - float(b["lat"])) ** 2 + (
                float(a["lon"]) - float(b["lon"])
            ) ** 2

        gaps = [dist_sq(sorted_stops[i], sorted_stops[i + 1]) for i in range(n - 1)]

        chunks = []
        start = 0
        while n - start > max_per_group:
            target = start + max_per_group
            window_lo = max(start + 1, target - 3)
            window_hi = min(n - 1, target)
            best_split = max(range(window_lo, window_hi + 1), key=lambda i: gaps[i - 1])
            chunks.append(sorted_stops[start:best_split])
            start = best_split
        chunks.append(sorted_stops[start:])
        return chunks

    def create_quest_embed(
        self, quest_title, pokestops, area, page=1, total_pages=1, total_stops=None
    ):
        location_name = scan_areas.label(area)
        color = discord.Color.from_str(scan_areas.color_for(area))
        stop_count = total_stops if total_stops is not None else len(pokestops)
        # One line per stop in the description (rather than a field per stop)
        # so the listing stays compact and doesn't reflow awkwardly on mobile,
        # which Discord's inline fields are prone to.
        lines = [f"Encontrados em {location_name} · {stop_count} pokestop", ""]
        for idx, stop in enumerate(pokestops):
            lat, lon = stop["lat"], stop["lon"]
            maps_url = f"https://www.google.com/maps/search/?api=1&query={lat},{lon}"
            label = chr(65 + idx)  # A, B, C … matches the static map markers
            name = stop["name"] or "Pokéstop"
            lines.append(f"**{label}** · {name} — [🗺️ Mapa]({maps_url})")

        embed = status_embed(quest_title, "\n".join(lines), color=color)

        if pokestops and "quest_slug" in pokestops[0]:
            embed.set_thumbnail(url=f"{self.UI_ICONS_URL}{pokestops[0]['quest_slug']}")

        footer = f"Página {page}/{total_pages}"
        if total_pages > 1:
            footer += f" · {len(pokestops)} pokestop nesta página"
        embed.set_footer(text=footer)
        return embed

    def _masterfile_name(self, category, entity_id):
        """Look up an entity's display name from the cached masterfile data.

        A masterfile entry is either a {"name": ...} dict or a bare string
        (already the name). Returns "" if the masterfile category is
        missing, the id isn't found, or the entry is neither shape.
        """
        if self.masterfile_data is None or category not in self.masterfile_data:
            return ""
        data = self.masterfile_data[category].get(str(entity_id))
        if isinstance(data, dict) and "name" in data:
            return data["name"]
        if isinstance(data, str):
            return data
        return ""

    def group_pokestops_by_reward(self, found_quests):
        """Stops that show the same message: keyed by (picture, title, amount)."""
        masterfile = self.masterfile_data or {}
        reward_groups = {}
        # Two tracked words can find the same quest: count each stop once.
        seen_stops = {}
        for quest_group in found_quests:
            quest_title = quest_group["quest_title"]
            for pokestop in quest_group["quests"]:
                if "quest_slug" not in pokestop:
                    continue
                amount = _quest_fields(pokestop)["reward_amount"] or ""
                key = (pokestop["quest_slug"], quest_title, amount)
                if key not in reward_groups:
                    reward_groups[key] = {"title": quest_title, "pokestops": []}
                    seen_stops[key] = set()
                stop = (
                    pokestop.get("name"),
                    pokestop.get("lat"),
                    pokestop.get("lon"),
                )
                if stop in seen_stops[key]:
                    continue
                seen_stops[key].add(stop)
                reward_groups[key]["pokestops"].append(pokestop)

        for group_data in reward_groups.values():
            pokestops = group_data["pokestops"]
            fields = _quest_fields(pokestops[0])
            reward_type = fields["reward_type"]
            amount = fields["reward_amount"] or ""
            pokemon_id = fields["pokemon_id"] or ""
            item_id = fields["item_id"] or ""

            if reward_type == 2:  # Item
                if amount and item_id and "items" in masterfile:
                    item_name = self._masterfile_name("items", item_id)
                    if item_name:
                        group_data["reward_text"] = f"{amount}x {item_name}"

            elif reward_type == 3:  # Stardust
                if amount:
                    group_data["reward_text"] = f"{amount} Stardust"

            elif reward_type == 4:  # Candies
                if amount and pokemon_id and "pokemon" in masterfile:
                    pokemon_data = masterfile["pokemon"].get(
                        str(pokemon_id), None
                    )
                    if isinstance(pokemon_data, dict) and "name" in pokemon_data:
                        group_data["reward_text"] = (
                            f"{amount} {pokemon_data['name']} Candy"
                        )
                    elif isinstance(pokemon_data, str):
                        group_data["reward_text"] = f"{amount} Candy"

            elif reward_type == 7:  # Pokemon
                if pokemon_id and "pokemon" in masterfile:
                    pokemon_data = masterfile["pokemon"].get(
                        str(pokemon_id), None
                    )
                    if isinstance(pokemon_data, dict) and "name" in pokemon_data:
                        group_data["reward_text"] = pokemon_data["name"]
                    elif isinstance(pokemon_data, str):
                        group_data["reward_text"] = pokemon_data

            elif reward_type == 12:  # Mega Energy
                if amount and pokemon_id and "pokemon" in masterfile:
                    pokemon_name = self._masterfile_name("pokemon", pokemon_id)
                    if pokemon_name:
                        group_data["reward_text"] = (
                            f"{amount} {pokemon_name} Mega Energy"
                        )

            elif reward_type == 1:  # Experience
                if amount:
                    group_data["reward_text"] = f"{amount} XP"

        return reward_groups

    async def check_tracked(self, channel):
        tracked_quests = await self.poliswag.db.get_data_from_database(
            "SELECT target FROM tracked_quest_reward"
        )

        if len(tracked_quests) == 0:
            self.poliswag.utility.log_to_file(
                "Não há quests a serem seguidas atualmente."
            )
            return

        await scan_areas.ensure()
        areas = scan_areas.active_areas()
        found_by_area = {row["area_key"]: [] for row in areas}

        for tracked_quest_data in tracked_quests:
            search_keyword = tracked_quest_data["target"]
            for row in areas:
                found_quests = (
                    await self.poliswag.quest_search.find_quest_by_search_keyword(
                        search_keyword, row["area_key"]
                    )
                )
                if found_quests:
                    found_by_area[row["area_key"]].extend(found_quests)
                # Cached data means the search never yields on its own.
                await asyncio.sleep(0)

        if not any(found_by_area.values()):
            self.poliswag.utility.log_to_file("Nenhuma quest seguida encontrada.")
            return

        from modules.embeds import build_tracked_summary_embeds

        await channel.send(embed=status_embed("Resultados do scan de quests de hoje"))
        for row in areas:
            found = found_by_area[row["area_key"]]
            if not found:
                continue
            reward_groups = self.poliswag.quest_search.group_pokestops_by_reward(found)
            await build_tracked_summary_embeds(
                channel, reward_groups, row["label"], Config.UI_ICONS_URL
            )
