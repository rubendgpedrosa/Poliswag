"""The buttons of the raid board and of its groups (modules/raid_board.py)."""

import re
import time
import unicodedata

import discord
from discord.ext import commands

from modules import raid_feed, raid_views
from modules.config import Config
from modules.raid_board import GroupClosed, GroupTaken, RaidGone

_GONE = "Essa raid já acabou, ou está mesmo a acabar. Escolhe outra em <#{}>."
_CLOSED = "Este grupo já fechou."
_FAILED = "Não consegui fazer isso. Tenta outra vez daqui a um minuto."
_NOT_IN = "Carrega primeiro em **Vou** ou em **Remoto**."

# "Onde andam?", "Por onde andam agora?", "Alguém a fazer raids?": what people
# wrote in convívio from October to December 2026. On text without accents.
_ASKED = re.compile(
    r"\bonde\s+(e\s+que\s+)?(andam|estao|vao)\b"
    r"(\s+(voces|todos|a malta|o pessoal|agora|hoje|as raids|nas raids"
    r"|a fazer raids?|e em que \w+))*\s*(\?|$)"
    r"|\b(alguem|malta|pessoal|andam|estao|vao)\b[^.!?\n]{0,60}"
    r"\bfazer\s+(as\s+)?raids?\b"
)
_ASKED_EVERY = 1800  # one answer in half an hour is enough


def asks_for_groups(text) -> bool:
    plain = unicodedata.normalize("NFKD", text.casefold())
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    return len(plain) <= 200 and _ASKED.search(plain) is not None


class StartModal(discord.ui.Modal, title="A que horas começam?"):
    hour = discord.ui.TextInput(
        label="Hora", placeholder="18:45", min_length=3, max_length=5
    )

    def __init__(self, board, group):
        super().__init__()
        self.board = board
        self.group = group
        self.hour.default = raid_feed.clock(group.start)

    async def on_submit(self, interaction):
        raid = self.group.raid
        start = raid_feed.parse_start(self.hour.value, raid, time.time())
        if start is None:
            first = raid_feed.clock(max(raid.battle, time.time()))
            await interaction.response.send_message(
                f"Escreve uma hora entre as {first} e as "
                f"{raid_feed.clock(raid.end)}, por exemplo `{first}`.",
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        try:
            await self.board.set_start(self.group.thread, start)
        except GroupClosed:
            await interaction.followup.send(_CLOSED, ephemeral=True)


class Raids(commands.Cog):
    def __init__(self, poliswag):
        self.poliswag = poliswag
        self._told_at = 0

    @property
    def board(self):
        return self.poliswag.raid_board

    async def cog_load(self):
        print(f"{self.__class__.__name__} loaded!")

    async def cog_unload(self):
        print(f"{self.__class__.__name__} unloaded!")

    @commands.Cog.listener()
    async def on_message(self, message):
        if message.author.id == self.poliswag.user.id:
            await self._tidy(message)
        elif not message.author.bot:
            await self._tell_groups(message)

    async def _tell_groups(self, message):
        """Answer "onde andam?" in convívio, only while a group is open."""
        if (
            not Config.RAID_BOARD_CHANNELS
            or message.channel.id != Config.CONVIVIO_CHANNEL_ID
            # A tag gets its own answer (cogs/mentions.py).
            or self.poliswag.user in message.mentions
            or time.time() - self._told_at < _ASKED_EVERY
            or not asks_for_groups(message.content)
        ):
            return
        groups = self.board.open_groups()
        if not groups:
            return
        self._told_at = time.time()
        try:
            await message.reply(
                raid_views.groups_text(groups),
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException as error:
            self.poliswag.utility.log_to_file(
                f"[RAIDS] groups not told: {error}", "WARNING"
            )

    async def _tidy(self, message):
        """Discord writes a line for each new thread and each pin. The board
        shows the groups already, so the bot's own lines go."""
        started = (
            message.type is discord.MessageType.thread_created
            and message.channel.id in Config.RAID_BOARD_CHANNELS.values()
        )
        pinned = (
            message.type is discord.MessageType.pins_add
            and getattr(message.channel, "parent_id", None)
            in Config.RAID_BOARD_CHANNELS.values()
        )
        if started or pinned:
            try:
                await message.delete()
            except discord.HTTPException as error:
                self.poliswag.utility.log_to_file(
                    f"[RAIDS] system message not deleted: {error}", "WARNING"
                )

    @commands.Cog.listener()
    async def on_raw_thread_delete(self, payload):
        self.board.forget(payload.thread_id)

    @commands.Cog.listener()
    async def on_interaction(self, interaction):
        custom_id = (interaction.data or {}).get("custom_id", "")
        if not custom_id.startswith("raid:"):
            return
        _prefix, action, *args = custom_id.split(":")
        handler = getattr(self, f"_on_{action}", None)
        if handler is None:
            return
        try:
            await handler(interaction, *args)
        except RaidGone:
            # From a group's chat, the board is in the channel above it.
            board = getattr(interaction.channel, "parent_id", None)
            await self._answer(
                interaction, _GONE.format(board or interaction.channel_id)
            )
        except GroupClosed:
            await self._answer(interaction, _CLOSED)
        except GroupTaken as taken:
            await self._answer(
                interaction, f"Já há um grupo nesse Gym: <#{taken.thread}>."
            )
        except Exception as error:
            self.poliswag.utility.log_to_file(
                f"[RAIDS] {action} failed: {type(error).__name__}: {error}", "ERROR"
            )
            await self._answer(interaction, _FAILED)

    async def _answer(self, interaction, text):
        """A line only this person sees, whatever was answered before."""
        view = raid_views.note(text)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(view=view, ephemeral=True)
            else:
                await interaction.response.send_message(view=view, ephemeral=True)
        except discord.HTTPException as error:
            self.poliswag.utility.log_to_file(
                f"[RAIDS] no answer sent: {error}", "WARNING"
            )

    # Each `_on_<action>` answers the custom_id `raid:<action>:…`.

    async def _on_boss(self, interaction, area, boss):
        await interaction.response.defer(ephemeral=True, thinking=True)
        raids = [raid for raid in await self.board.current(area) if raid.boss == boss]
        if not raids:
            raise RaidGone
        for view in raid_views.picker_views(area, raids, self.board.open_groups(area)):
            await interaction.followup.send(view=view, ephemeral=True)

    async def _on_gym(self, interaction, _area, _index):
        await interaction.response.defer()
        group = await self.board.open(interaction.data["values"][0], interaction.user)
        await interaction.edit_original_response(view=self._inside(group))

    async def _on_join(self, interaction, thread):
        await interaction.response.defer(ephemeral=True, thinking=True)
        group = await self.board.join(int(thread), interaction.user, how=None)
        await interaction.followup.send(view=self._inside(group), ephemeral=True)

    @staticmethod
    def _inside(group):
        return raid_views.note(
            f"Estás no grupo. O chat é este: <#{group.thread}>\n"
            f"Começam às {raid_feed.clock(group.start)}."
        )

    async def _on_go(self, interaction, thread):
        await interaction.response.defer()
        await self.board.join(int(thread), interaction.user, how="go")

    async def _on_remote(self, interaction, thread):
        await interaction.response.defer()
        await self.board.join(int(thread), interaction.user, how="remote")

    async def _on_leave(self, interaction, thread):
        await interaction.response.defer()
        await self.board.leave(int(thread), interaction.user)

    def _member_group(self, interaction, thread):
        """The group, or None if this person is not in it."""
        group = self.board.group(int(thread))
        return group if str(interaction.user.id) in group.people else None

    async def _on_time(self, interaction, thread):
        group = self._member_group(interaction, thread)
        if group is None:
            await self._answer(interaction, _NOT_IN)
            return
        await interaction.response.send_modal(StartModal(self.board, group))

    async def _on_next(self, interaction, thread):
        group = self._member_group(interaction, thread)
        if group is None:
            await self._answer(interaction, _NOT_IN)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        raids = [
            raid
            # Only this zone: not everybody here can see another one's chats.
            for raid in await self.board.current(group.raid.area)
            if self.board.group_at(raid.key) is None
        ]
        if not raids:
            await self._answer(interaction, "Agora não há outra raid para onde ir.")
            return
        await interaction.followup.send(
            view=raid_views.next_view(group, raids), ephemeral=True
        )

    async def _on_move(self, interaction, thread, _index):
        await interaction.response.defer()
        if self._member_group(interaction, thread) is None:
            await self._answer(interaction, _NOT_IN)
            return
        group = await self.board.move(int(thread), interaction.data["values"][0])
        await interaction.edit_original_response(
            view=raid_views.note(
                f"O grupo vai para **{discord.utils.escape_markdown(group.raid.gym)}**, "
                f"às {raid_feed.clock(group.start)}."
            )
        )


async def setup(poliswag):
    await poliswag.add_cog(Raids(poliswag))
