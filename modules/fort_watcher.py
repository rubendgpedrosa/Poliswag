"""Tells the community about a new Pokéstop or Gym in the scan zones.

Golbat stamps every place it meets for the first time. The watcher collects
the new ones, waits until a game sync has ended and posts them as one message.
A larger scan zone also "finds" places, hundreds in one day, so above
MAX_PUBLIC the moderators decide first. See docs/context/new-forts.md.
"""

import asyncio
import io
import time
from types import SimpleNamespace

import discord

from modules import scan_areas
from modules.config import Config
from modules.embeds import build_embed
from modules.locale_pt import join_pt
from modules.logging_mixin import LoggingMixin
from modules.permissions import is_mod
from modules.stat_card import PANEL_W, RENDER_SCALE, StatCard
from modules.state_store import StateFile

MAX_PUBLIC = 5
# A game sync shows its places over several minutes.
SETTLE_SECONDS = 15 * 60
# How long a place may wait for its name, and how far back the watermark stays
# for a row that Golbat stores late.
NAME_WAIT_SECONDS = 24 * 3600
# The scanner sees past the edge of a zone. Half of the places it found from
# 23 November to 28 December 2026 were 300 to 480 m outside one.
NEAR_METRES = 500

# A message holds 40 components: two for the box and its heading, and six for
# each place (separator, section, text, photo, button row, button).
_LIST_LIMIT = 6
_MAP_URL = "https://pogoleiria.pt/mapa"

# A Pokéstop that becomes a Gym keeps its id, so the old pokestop row tells
# the two apart. The other way round is not news: no new place.
_PLACES_SQL = """
SELECT 'stop' AS kind, p.id AS id, p.lat, p.lon, p.name, p.url,
       p.first_seen_timestamp AS seen
FROM pokestop p LEFT JOIN gym g ON g.id = p.id
WHERE p.first_seen_timestamp >= %s AND p.deleted = 0 AND p.enabled = 1
  AND g.id IS NULL
UNION ALL
SELECT CASE WHEN p.id IS NULL THEN 'gym' ELSE 'upgrade' END, g.id, g.lat, g.lon,
       g.name, g.url, g.first_seen_timestamp
FROM gym g LEFT JOIN pokestop p ON p.id = g.id
WHERE g.first_seen_timestamp >= %s AND g.deleted = 0 AND g.enabled = 1
ORDER BY seen, id
"""

# kind: (one, several, the line under a name when the message mixes kinds)
_KINDS = {
    "stop": ("uma Pokéstop nova", "{} Pokéstops novas", "Pokéstop nova"),
    "gym": ("um Gym novo", "{} Gyms novos", "Gym novo"),
    "upgrade": (
        "uma Pokéstop que passou a Gym",
        "{} Pokéstops que passaram a Gym",
        "Passou a Gym",
    ),
}


def _count_text(places) -> str:
    """'2 Pokéstops novas e um Gym novo'."""
    parts = []
    for kind, (one, several, _line) in _KINDS.items():
        count = sum(place["kind"] == kind for place in places)
        if count:
            parts.append(one if count == 1 else several.format(count))
    return join_pt(parts)


def _heading(places) -> str:
    if any(place["kind"] != "upgrade" for place in places):
        return f"Há {_count_text(places)}"
    if len(places) == 1:
        return "Uma Pokéstop passou a Gym"
    return f"{len(places)} Pokéstops passaram a Gym"


def _zone_lines(places) -> str:
    lines = []
    for key in scan_areas.active_keys():
        here = [place for place in places if place["area"] == key]
        if here:
            lines.append(f"**{scan_areas.label(key)}:** {_count_text(here)}")
    return "\n".join(lines)


def _map_button(path):
    return discord.ui.ActionRow(
        discord.ui.Button(label="Ver no mapa", url=f"{_MAP_URL}{path}")
    )


def _place_button(place):
    if place["kind"] == "stop":
        return _map_button(f"/pokestop/{place['id']}?o=nova-pokestop")
    return _map_button(f"/gym/{place['id']}?o=novo-gym")


def _zone_line(place) -> str:
    # "Zona: X" and not "em X": the article depends on the zone name.
    return f"Zona: {scan_areas.label(place['area'])}"


def _card(place) -> StatCard:
    """The place as a panel of the bot's image board, without numbers."""
    photo = place["url"] or ""
    if "googleusercontent.com/" in photo and "=" not in photo:
        # The plain link gives 512 px; this asks for the width of the panel.
        photo += f"=w{PANEL_W * RENDER_SCALE}"
    return StatCard(
        kicker=_KINDS[place["kind"]][2],
        hero=None,
        title=place["name"],
        image=photo,
        ended=_zone_line(place),
    )


def _image_name(index) -> str:
    return f"local-novo-{index + 1}.png"


def build_image_view(places) -> discord.ui.LayoutView:
    """The public message with one image per place, each with its map button.
    One tall image for all would be too small to read in Discord."""
    view = discord.ui.LayoutView(timeout=None)
    # Text, because a notification shows no image.
    view.add_item(discord.ui.TextDisplay(f"**{_heading(places)}**"))
    for index, place in enumerate(places):
        line = f"{_KINDS[place['kind']][2]}: {place['name']}. {_zone_line(place)}"
        view.add_item(
            discord.ui.MediaGallery(
                discord.MediaGalleryItem(
                    f"attachment://{_image_name(index)}", description=line
                )
            )
        )
        view.add_item(_place_button(place))
    return view


def build_view(places) -> discord.ui.LayoutView:
    """The public message without images, for more than _LIST_LIMIT places
    (counts per zone) and for when an image could not be drawn."""
    box = discord.ui.Container(
        discord.ui.TextDisplay(f"## {_heading(places)}"),
        accent_color=Config.EMBED_COLOR,
    )
    if len(places) > _LIST_LIMIT:
        box.add_item(discord.ui.TextDisplay(_zone_lines(places)))
        box.add_item(_map_button("?o=novos-locais"))
    else:
        mixed = len({place["kind"] for place in places}) > 1
        for place in places:
            name = discord.utils.escape_markdown(place["name"])
            detail = _zone_line(place)
            if mixed:
                detail = f"{_KINDS[place['kind']][2]} · {detail}"
            text = discord.ui.TextDisplay(f"### {name}\n{detail}")
            box.add_item(discord.ui.Separator())
            # Discord refuses the whole message for a photo that is not a link.
            if (place["url"] or "").startswith("http"):
                photo = discord.ui.Thumbnail(
                    place["url"], description=f"Foto: {place['name']}"
                )
                box.add_item(discord.ui.Section(text, accessory=photo))
            else:
                box.add_item(text)
            box.add_item(_place_button(place))
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(box)
    return view


class FortWatcher(LoggingMixin):
    """State: `watermark` (nothing first seen before it is read again),
    `handled` (id -> first seen, for what is done after the watermark) and
    `reviews` (moderator message id -> the places it asks about)."""

    def __init__(self, poliswag):
        self.poliswag = poliswag
        self._disabled_logged = False
        self._file = StateFile("new-forts", self._log)
        self._state = {"handled": {}, "reviews": {}, **self._file.load()}
        # A tick and a button press must not send the same places.
        self._lock = asyncio.Lock()

    async def tick(self):
        if not Config.NEW_FORTS_CHANNEL_ID:
            if not self._disabled_logged:
                self._log("NEW_FORTS_CHANNEL_ID is unset; new forts disabled", "INFO")
                self._disabled_logged = True
            return
        async with self._lock:
            await self._check(int(time.time()))

    async def _check(self, now):
        state = self._state
        if "watermark" not in state:
            state["watermark"] = now
            self._file.save(state)
            return

        waiting = []
        for place in await self._read(state["watermark"]):
            if self._is_handled(place):
                continue
            if not place["name"] and now - place["seen"] >= NAME_WAIT_SECONDS:
                self._log(f"[NEW FORTS] {place['id']} dropped: no name", "INFO")
                self._mark([place])
                continue
            waiting.append(place)

        # Places without a name count here: they are part of the same sync.
        if waiting and now - max(p["seen"] for p in waiting) >= SETTLE_SECONDS:
            if len(waiting) > MAX_PUBLIC:
                await self._ask_moderators(waiting)
            else:
                self._mark(await self._publish(waiting))
            waiting = [p for p in waiting if not self._is_handled(p)]

        oldest = min([now - NAME_WAIT_SECONDS, *(p["seen"] for p in waiting)])
        state["watermark"] = max(state["watermark"], oldest)
        state["handled"] = {
            fort_id: seen
            for fort_id, seen in state["handled"].items()
            if seen >= state["watermark"]
        }
        self._file.save(state)

    async def _read(self, since):
        """The places first seen from `since` on, in or near an active zone."""
        if not scan_areas.fences():
            # Every place would look like it is outside the zones.
            raise RuntimeError("no scan-area fence is loaded")
        rows = await self.poliswag.scanner_db.get_data_from_database(
            _PLACES_SQL, params=(since, since)
        )
        places = [
            {**row, "area": scan_areas.area_near(row["lat"], row["lon"], NEAR_METRES)}
            for row in rows
        ]
        return [place for place in places if place["area"]]

    def _is_handled(self, place) -> bool:
        # The time too: a new Pokéstop can become a Gym, same id, a day later.
        return self._state["handled"].get(place["id"]) == place["seen"]

    def _mark(self, places):
        """Written at once: a later failure must not post them again."""
        self._state["handled"].update({p["id"]: p["seen"] for p in places})
        self._file.save(self._state)

    async def _publish(self, places):
        """Post the places that have a name, as one message; return them."""
        named = [place for place in places if place["name"]]
        if named:
            channel = self.poliswag.get_channel(
                Config.NEW_FORTS_CHANNEL_ID
            ) or await self.poliswag.fetch_channel(Config.NEW_FORTS_CHANNEL_ID)
            images = await self._draw(named)
            await channel.send(
                view=build_image_view(named) if images else build_view(named),
                files=[
                    discord.File(io.BytesIO(png), filename=_image_name(index))
                    for index, png in enumerate(images)
                ],
                allowed_mentions=discord.AllowedMentions.none(),
            )
            self._log(f"[NEW FORTS] {len(named)} posted", "INFO")
        return named

    async def _draw(self, places) -> list:
        """One PNG per place, or [] when the message goes out without images."""
        if len(places) > _LIST_LIMIT:
            return []
        images = [
            await self.poliswag.image_generator.generate_stat_board([_card(place)], "")
            for place in places
        ]
        return images if all(images) else []

    async def _ask_moderators(self, places):
        channel = self.poliswag.MOD_CHANNEL
        if channel is None:
            raise RuntimeError("no moderator channel to ask about the new forts")
        embed = build_embed(
            f"{len(places)} locais novos no mapa",
            "Apareceram ao mesmo tempo. Pode ser apenas uma zona de scan maior.\n\n"
            f"{_zone_lines(places)}\n\n"
            f"**Publicar** envia a notícia para <#{Config.NEW_FORTS_CHANNEL_ID}>. "
            "**Ignorar** não publica nada.",
        )
        message = await channel.send(
            embed=embed,
            view=FortReviewView(self.poliswag),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self._state["reviews"][str(message.id)] = {p["id"]: p["seen"] for p in places}
        self._mark(places)

    async def decide(self, message_id, publish):
        """Close the review in this message; None when it is not open."""
        async with self._lock:
            review = self._state["reviews"].get(str(message_id))
            if review is None:
                return None
            outcome = "Ignorado"
            if publish:
                # Read again: names may have arrived, places may be gone.
                rows = await self._read(min(review.values()))
                places = [p for p in rows if review.get(p["id"]) == p["seen"]]
                posted = await self._publish(places)
                outcome = "Publicado" if posted else "Nada para publicar. Decidido"
            del self._state["reviews"][str(message_id)]
            self._file.save(self._state)
            return outcome


class FortReviewView(discord.ui.View):
    """Persistent, like EventPanelView: main.py registers it with add_view, so
    the buttons work after a restart. The message id says which review it is."""

    def __init__(self, poliswag):
        super().__init__(timeout=None)
        self.poliswag = poliswag

    @discord.ui.button(
        label="Publicar",
        style=discord.ButtonStyle.success,
        custom_id="new_forts:publish",
    )
    async def _publish_button(self, interaction, button):
        await self.handle_click(interaction, publish=True)

    @discord.ui.button(
        label="Ignorar",
        style=discord.ButtonStyle.secondary,
        custom_id="new_forts:ignore",
    )
    async def _ignore_button(self, interaction, button):
        await self.handle_click(interaction, publish=False)

    async def handle_click(self, interaction, publish):
        await interaction.response.defer()
        if not is_mod(SimpleNamespace(author=interaction.user, bot=self.poliswag)):
            await interaction.followup.send(
                "Só os moderadores podem decidir isto.", ephemeral=True
            )
            return
        log = self.poliswag.utility.log_to_file
        try:
            outcome = await self.poliswag.fort_watcher.decide(
                interaction.message.id, publish
            )
        except Exception as error:
            log(f"[NEW FORTS] Decision failed: {error}", "ERROR")
            await interaction.followup.send(
                "Não consegui publicar. Tenta outra vez.", ephemeral=True
            )
            return
        if outcome is None:
            await interaction.followup.send(
                "Este pedido já foi decidido.", ephemeral=True
            )
            return
        try:
            await interaction.edit_original_response(
                content=f"{outcome} por {interaction.user.mention}.",
                view=None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException as error:
            log(f"[NEW FORTS] Decided; message edit failed: {error}", "WARNING")
