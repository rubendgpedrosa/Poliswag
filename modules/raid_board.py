"""The raid board of each zone and the groups people open from it.

Each zone in RAID_BOARD_CHANNELS has its own channel with one message, edited in
place and never sent again, so the channel makes no noise. A group is a Discord thread for one
raid at one Gym. It exists from the first person who opens it until half an
hour after the raid ends, and it can move to another Gym with the same people.

The state is one JSON file: groups live for an hour or two.
"""

import asyncio
import contextlib
import io
import json
import time
from dataclasses import asdict, dataclass, field

import aiohttp
import discord

from modules import raid_feed, raid_views, scan_areas
from modules.config import Config
from modules.http_client import get_session
from modules.logging_mixin import LoggingMixin
from modules.raid_banner import MAX_BOSSES as BANNER_BOSSES
from modules.raid_banner import draw_banner
from modules.raid_feed import Raid
from modules.state_store import StateFile

# The chat stays open this long after the raid, for the invites and goodbyes.
CLOSE_AFTER = 1800
# Discord takes two renames of a channel in ten minutes, and then makes the
# request wait for the rest of them. A third one stays for a later pass.
_RENAMES, _RENAME_WINDOW = 2, 600
_RENAME_TIMEOUT = 15
_SILENT = discord.AllowedMentions.none()
# A request to Discord fails with its own errors or with the network's.
_DISCORD_ERRORS = (discord.HTTPException, aiohttp.ClientError, OSError)
# Art that did not load is tried again after this: a short failure of the network
# must not leave a boss without its picture until the next start.
ART_RETRY = 1800


class RaidGone(Exception):
    """The raid a member chose ended, or is about to."""


class GroupClosed(Exception):
    """The group ended, or a moderator deleted its chat."""


class GroupTaken(Exception):
    """Another group is already at the Gym this one wants to move to."""

    def __init__(self, thread):
        super().__init__(thread)
        self.thread = thread


@dataclass
class Group:
    thread: int
    raid: Raid
    start: int
    card: int = 0
    name: str = ""  # the thread's name in Discord right now
    people: dict = field(default_factory=dict)  # user id: "go" or "remote"
    renames: list = field(default_factory=list)
    chat: list = field(default_factory=list)  # user ids in the thread

    @property
    def unconfirmed(self) -> list:
        """In the chat, but without a press on a button: they only wrote there."""
        return [who for who in self.chat if who not in self.people]

    @property
    def title(self) -> str:
        return f"{self.raid.name} · {self.raid.gym}"[:100]

    @property
    def closes(self) -> int:
        return self.raid.end + CLOSE_AFTER


class RaidBoard(LoggingMixin):
    def __init__(self, poliswag):
        self.poliswag = poliswag
        self._state = StateFile("raid-board", poliswag.utility.log_to_file)
        saved = self._state.load()
        self._messages = dict(saved.get("messages") or {})
        self.groups = {}
        for item in saved.get("groups") or []:
            # A group written by another version of this file is dropped.
            with contextlib.suppress(TypeError, KeyError):
                group = Group(**{**item, "raid": Raid(**item["raid"])})
                self.groups[group.thread] = group
        self.raids = []
        self._read_at = 0
        self._emojis = None  # application emojis by name, read once
        self._emoji_retry = {}  # emoji name: when to try again after a failure
        self._shown = {}  # area: what its message shows
        self._banners = {}  # area: which bosses its picture shows
        self._banner_retry = {}  # area: when to redraw a picture without a boss
        self._cards = {}  # thread: what its card shows
        self._disabled_logged = False
        # Two people who choose the same raid together must get one thread.
        self._groups_lock = asyncio.Lock()
        self._board_lock = asyncio.Lock()
        self._updates = set()  # board updates still running

    # --- The scheduler's step -------------------------------------------------

    async def tick(self):
        if not Config.RAID_BOARD_CHANNELS:
            if not self._disabled_logged:
                self._log("RAID_BOARD_CHANNELS is unset; raid board disabled", "INFO")
                self._disabled_logged = True
            return
        failure = None
        try:
            await self.refresh()
        except Exception as error:
            failure = error  # the groups do not need the scanner's database
        else:
            await self._load_emojis()
        async with self._groups_lock:
            for group in list(self.groups.values()):
                await self._keep(group)
        if failure:
            raise failure  # no redraw of the zones from stale raids
        for area in self.areas():
            try:
                await self.show(area)
            except _DISCORD_ERRORS as error:
                failure = error  # the other zones still get their update
        if failure:
            raise failure

    def areas(self):
        channels = Config.RAID_BOARD_CHANNELS
        return [area for area in scan_areas.active_keys() if area in channels]

    async def refresh(self):
        now = time.time()
        self.raids = await raid_feed.read_raids(self.poliswag.scanner_db, now)
        self._read_at = now

    async def current(self, area=None):
        """The raids to choose from. A minute old at most: a press just after
        a restart comes before the first pass."""
        if time.time() - self._read_at > 90:
            await self.refresh()
        return [
            raid
            for raid in raid_feed.joinable(self.raids, time.time())
            if (raid.area == area if area else raid.area in self.areas())
        ]

    def open_groups(self, area=None):
        """The groups to offer: with somebody in it, and the raid is not over."""
        now = time.time()
        return [
            group
            for group in self.groups.values()
            if (group.people or group.unconfirmed)
            and group.raid.end > now
            and area in (None, group.raid.area)
        ]

    # --- The board ------------------------------------------------------------

    async def _channel(self, area):
        channel_id = Config.RAID_BOARD_CHANNELS[area]
        channel = self.poliswag.get_channel(channel_id)
        return channel or await self.poliswag.fetch_channel(channel_id)

    async def show(self, area):
        """Bring one zone's message up to date; nothing to send is no request."""
        async with self._board_lock:
            now = time.time()
            raids = await self.current(area)
            banner = await self._banner(area, raids)
            view = raid_views.board_view(
                area,
                scan_areas.label(area),
                self.open_groups(area),
                raids,
                now,
                self._boss_emojis(raids),
                banner=bool(banner or self._banners.get(area)),
            )
            shown = json.dumps(view.to_components(), sort_keys=True)
            if not banner and self._shown.get(area) == shown:
                return
            if await self._send(area, view, banner):
                self._shown[area] = shown

    def show_later(self, area):
        """Update the board after a press, without making that person wait for
        it. If it fails, the next pass does it."""

        async def update():
            try:
                await self.show(area)
            except Exception as error:
                self._log(f"Raid board {area} not updated: {error!r}", "WARNING")

        task = asyncio.create_task(update())
        self._updates.add(task)
        task.add_done_callback(self._updates.discard)

    async def _send(self, area, view, banner) -> bool:
        channel = await self._channel(area)
        files = {}
        if banner:
            _bosses, png = banner
            files = {"attachments": [discord.File(io.BytesIO(png), raid_views.BANNER)]}
        message_id = self._messages.get(area)
        if message_id:
            try:
                await channel.get_partial_message(message_id).edit(
                    view=view, allowed_mentions=_SILENT, **files
                )
            except discord.NotFound:
                # Someone deleted it: the next pass sends it, with its picture.
                self._messages.pop(area)
                self._banners.pop(area, None)
                self._save()
                return False
        else:
            message = await channel.send(
                view=view,
                files=files.get("attachments", []),
                allowed_mentions=_SILENT,
                silent=True,
            )
            self._messages[area] = message.id
            self._save()
        if banner:
            self._banners[area] = banner[0]
        return True

    async def _banner(self, area, raids):
        """(bosses, PNG) when the picture has to change, else None."""
        bosses = [raid for raid, _count in raid_feed.by_boss(raids)]
        # Eggs only when nothing has hatched, as in the early morning.
        drawn = [raid for raid in bosses if not raid.egg] or bosses
        drawn = drawn[:BANNER_BOSSES]
        words = raid_feed.tier_words(raids)
        key = json.dumps([[raid.boss for raid in drawn], words])
        now = time.time()
        retry_at = self._banner_retry.get(area)
        if self._banners.get(area) == key and (retry_at is None or now < retry_at):
            return None
        art = await asyncio.gather(
            *(self._download(raid_feed.art_url(raid, large=True)) for raid in drawn)
        )
        self._banner_retry[area] = None if all(art) else now + ART_RETRY
        if len(words) > 1:
            subtitle = f"{', '.join(words[:-1])} e {words[-1]}"
        else:
            subtitle = words[0] if words else "Sem raids agora"
        png = await asyncio.to_thread(
            draw_banner,
            f"Raids · {scan_areas.label(area)}",
            subtitle,
            [data for data in art if data],
        )
        return key, png

    async def _download(self, url):
        try:
            async with get_session().get(
                url, timeout=aiohttp.ClientTimeout(total=10)
            ) as response:
                response.raise_for_status()
                return await response.read()
        except (aiohttp.ClientError, OSError) as error:
            self._log(f"Raid board art {url} unavailable: {error}", "WARNING")
            return None

    # --- Boss art on the buttons ----------------------------------------------

    @staticmethod
    def _emoji_name(raid):
        if raid.egg:
            return f"raid_egg_{raid.level}"
        return f"raid_{raid_feed.art_name(raid)}"

    def _boss_emojis(self, raids):
        known = self._emojis or {}
        return {
            raid.boss: known[self._emoji_name(raid)]
            for raid in raids
            if self._emoji_name(raid) in known
        }

    async def _load_emojis(self):
        """Give each new boss its emoji (the application's own, 2,000 at most).
        A board without one still works: the button has only the name."""
        if self._emojis is None:
            try:
                emojis = await self.poliswag.fetch_application_emojis()
            except discord.HTTPException as error:
                self._log(f"Raid board emojis not read: {error}", "WARNING")
                return
            self._emojis = {emoji.name: emoji for emoji in emojis}
        areas = self.areas()
        now = time.time()
        for raid in self.raids:
            name = self._emoji_name(raid)
            if raid.area not in areas or name in self._emojis:
                continue
            if now < self._emoji_retry.get(name, 0):
                continue
            data = await self._download(raid_feed.art_url(raid))
            try:
                if data is None:
                    raise ValueError("no picture")
                self._emojis[name] = await self.poliswag.create_application_emoji(
                    name=name, image=data
                )
            except (ValueError, discord.HTTPException) as error:
                self._emoji_retry[name] = now + ART_RETRY
                self._log(f"Raid board emoji {name} failed: {error}", "WARNING")

    # --- Groups ---------------------------------------------------------------

    def group_at(self, key):
        for group in self.groups.values():
            if group.raid.key == key:
                return group
        return None

    async def _find(self, key):
        for raid in await self.current():
            if raid.key == key:
                return raid
        raise RaidGone

    def group(self, thread_id):
        try:
            return self.groups[thread_id]
        except KeyError:
            raise GroupClosed from None

    async def open(self, key, user):
        """The group of a raid, with `user` in it: the existing one or a new
        thread."""
        async with self._groups_lock:
            raid = await self._find(key)
            group = self.group_at(key)
            if group is None:
                group = await self._create(raid, user)
            await self._add(group, user)
        self.show_later(raid.area)
        return group

    async def join(self, thread_id, user, how="go"):
        async with self._groups_lock:
            group = self.group(thread_id)
            await self._add(group, user, how)
        self.show_later(group.raid.area)
        return group

    async def leave(self, thread_id, user):
        async with self._groups_lock:
            group = self.group(thread_id)
            who = str(user.id)
            group.people.pop(who, None)
            group.chat = [other for other in group.chat if other != who]
            self._save()
            await self._draw_card(group)
            thread = await self._thread(group)
            if thread is not None:
                await thread.remove_user(user)
        self.show_later(group.raid.area)

    async def set_start(self, thread_id, start):
        async with self._groups_lock:
            group = self.group(thread_id)
            group.start = start
            self._save()
            await self._draw_card(group)
            await self._say(group, f"Nova hora: **{raid_feed.clock(start)}**.")
        self.show_later(group.raid.area)

    async def move(self, thread_id, key):
        """The same people and chat, at another Gym."""
        async with self._groups_lock:
            group = self.group(thread_id)
            raid = await self._find(key)
            other = self.group_at(key)
            if other is group:
                return group
            if other is not None:
                raise GroupTaken(other.thread)
            group.raid = raid
            group.start = raid_feed.suggest_start(raid, time.time())
            self._save()
            await self._draw_card(group)
            await self._say(
                group,
                f"Próxima raid: **{discord.utils.escape_markdown(raid.name)}** em "
                f"**{discord.utils.escape_markdown(raid.gym)}**, às "
                f"**{raid_feed.clock(group.start)}**.\n"
                f"<{raid_views.MAP_URL.format(raid.gym_id)}>",
            )
            await self._rename(group)
        self.show_later(raid.area)
        return group

    def forget(self, thread_id):
        """A moderator deleted the chat."""
        if self.groups.pop(thread_id, None) is not None:
            self._cards.pop(thread_id, None)
            self._save()

    async def _create(self, raid, user):
        channel = await self._channel(raid.area)
        group = Group(
            thread=0, raid=raid, start=raid_feed.suggest_start(raid, time.time())
        )
        thread = await channel.create_thread(
            name=group.title,
            type=discord.ChannelType.public_thread,
            # The bot closes it itself; Discord must not hide it before.
            auto_archive_duration=1440,
        )
        group.thread, group.name = thread.id, group.title
        group.people[str(user.id)] = "go"
        try:
            card = await thread.send(view=self._card(group), allowed_mentions=_SILENT)
        except discord.HTTPException:
            # A chat without its card has no buttons: do not leave it there.
            await thread.delete()
            raise
        group.card = card.id
        self.groups[group.thread] = group
        self._save()
        with contextlib.suppress(discord.HTTPException):
            await card.pin()
        return group

    async def _add(self, group, user, how=None):
        """`how` None keeps what the person chose before."""
        thread = await self._thread(group)
        if thread is None:
            raise GroupClosed
        await thread.add_user(user)
        who = str(user.id)
        group.people[who] = how or group.people.get(who) or "go"
        self._save()
        await self._draw_card(group)

    async def _thread(self, group):
        """The group's thread, or None (and no group) if it was deleted."""
        try:
            thread = self.poliswag.get_channel(
                group.thread
            ) or await self.poliswag.fetch_channel(group.thread)
            if thread.archived:
                await thread.edit(archived=False, locked=False)
            return thread
        except discord.NotFound:
            self.forget(group.thread)
            return None

    async def _say(self, group, text):
        thread = await self._thread(group)
        if thread is not None:
            await thread.send(text, allowed_mentions=_SILENT)

    def _card(self, group):
        return raid_views.group_view(group, time.time(), group.closes)

    async def _draw_card(self, group):
        view = self._card(group)
        shown = json.dumps(view.to_components(), sort_keys=True)
        if self._cards.get(group.thread) == shown:
            return
        thread = await self._thread(group)
        if thread is None:
            return
        try:
            await thread.get_partial_message(group.card).edit(
                view=view, allowed_mentions=_SILENT
            )
        except discord.NotFound:
            # Someone deleted the card, and the group's buttons with it.
            card = await thread.send(view=view, allowed_mentions=_SILENT)
            group.card = card.id
            self._save()
        self._cards[group.thread] = shown

    async def _rename(self, group):
        """Give the thread the name of its raid, now or in a later pass."""
        now = time.time()
        group.renames = [at for at in group.renames if now - at < _RENAME_WINDOW]
        if group.name == group.title or len(group.renames) >= _RENAMES:
            return
        thread = await self._thread(group)
        if thread is None:
            return
        group.renames.append(now)
        title = group.title
        try:
            await asyncio.wait_for(thread.edit(name=title), _RENAME_TIMEOUT)
            group.name = title
        except (TimeoutError, discord.HTTPException) as error:
            self._log(f"Raid group rename put off: {error!r}", "WARNING")
        self._save()

    async def _keep(self, group):
        """One pass over a group: the boss of an opened egg, the card, the
        name, and the end. One group's failure leaves the others."""
        try:
            for raid in self.raids:
                if raid.key == group.raid.key and raid != group.raid:
                    group.raid = raid
                    self._save()
            if time.time() >= group.closes:
                await self._close(group)
                return
            await self._draw_card(group)
            await self._rename(group)
            await self._read_chat(group)
        except _DISCORD_ERRORS as error:
            self._log(f"Raid group {group.thread} failed: {error}")

    async def _read_chat(self, group):
        # Not _thread(): that would open a chat again that a moderator archived.
        thread = self.poliswag.get_channel(group.thread)
        if thread is None or thread.archived:
            return
        members = await thread.fetch_members()
        chat = sorted(str(m.id) for m in members if m.id != self.poliswag.user.id)
        if chat != group.chat:
            group.chat = chat
            self._save()

    async def _close(self, group):
        thread = await self._thread(group)
        if thread is not None:
            await thread.edit(archived=True, locked=True)
        self.forget(group.thread)

    def _save(self):
        self._state.save(
            {
                "messages": self._messages,
                "groups": [asdict(group) for group in self.groups.values()],
            }
        )
