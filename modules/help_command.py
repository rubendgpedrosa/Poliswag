import discord
from discord.ext import commands

from modules.embeds import status_embed
from modules.permissions import is_mod, is_owner

# Friendlier PT-PT category labels for !help, keyed by cog qualified_name.
# A cog not listed here falls back to its qualified_name as-is.
_COG_DISPLAY_NAMES = {
    "Quests": "🎯 Quests",
    "Accounts": "👤 Contas",
    "Tracker": "🔔 Tracking",
    "EventExclusion": "📅 Eventos",
    "Moderation": "🛡️ Moderação",
    "Scheduled": "⏰ Agendados (admin)",
    "WebStats": "📊 Estatísticas (admin)",
    "Announcements": "📢 Anúncios (admin)",
    "Giveaways": "🎟️ Sorteios (admin)",
    "SpawnHistory": "📈 Histórico de spawns (dono)",
    "Support": "💚 Apoio",
    "Bingo": "🎲 Bingo",
}

_NO_DESCRIPTION = "Sem descrição."
_GENERIC_DETAIL = "Não encontrei nenhum comando ou categoria pública com esse nome."

# !help overview: three audiences. Mods (ADMIN_USERS_IDS) and MY_ID get
# compact name-only lines grouped by topic; `!help <comando>` has the detail.
# Cogs whose cog_check is MY_ID only; single commands use permissions.owner_only.
_OWNER_COGS = frozenset(
    {
        "WebStats",
        "EventPanel",
        "Accounts",
        "SpawnHistory",
    }
)
# Aliases worth listing next to the command, for members who look for them.
_SHOWN_ALIASES = {"questleiria": ("questmarinha",)}
# Old names that still answer but are no longer advertised anywhere.
_RETIRED_ALIASES = {"pokedex": ("trades", "trocas")}
# Topic line for mod commands, keyed by cog qualified_name, in display order.
_MOD_TOPICS = {
    "Quests": "Quests",
    "Tracker": "Quests",
    "EventExclusion": "Eventos",
    "Scheduled": "Eventos",
    "Announcements": "Anúncios",
    "Giveaways": "Anúncios",
    "Bingo": "Eventos",
}


def audience(cog, command):
    """ "owner", "mods" or "all", from the same gates that refuse the
    command: an owner cog, a cog_check, or a permissions check on it.
    modules/dm_policy.py uses it too, so DMs open exactly what !help lists."""
    if (cog and cog.qualified_name in _OWNER_COGS) or is_owner in command.checks:
        return "owner"
    has_cog_check = cog is not None and (
        getattr(type(cog), "cog_check", commands.Cog.cog_check)
        is not commands.Cog.cog_check
    )
    if has_cog_check or is_mod in command.checks:
        return "mods"
    return "all"


class EmbedHelpCommand(commands.HelpCommand):
    def __init__(self):
        super().__init__(
            command_attrs={
                "name": "help",
                "brief": "Mostra esta mensagem de ajuda",
                "help": (
                    "Mostra todos os comandos disponíveis, ou detalhes de um "
                    "comando ou categoria específica."
                ),
            }
        )

    def _cog_label(self, cog):
        if cog is None:
            return "Outros"
        return _COG_DISPLAY_NAMES.get(cog.qualified_name, cog.qualified_name)

    async def _send_embed(self, embed, *, private=False):
        """Owner-only help goes to the owner's DM, except in the mod channel."""
        mod_channel = getattr(self.context.bot, "MOD_CHANNEL", None)
        in_mod_channel = (
            mod_channel is not None and self.context.channel.id == mod_channel.id
        )
        if private and self.context.guild is not None and not in_mod_channel:
            try:
                await self.context.author.send(embed=embed)
            except discord.HTTPException:
                pass
            return
        await self.get_destination().send(embed=embed)

    async def prepare_help_command(self, ctx, command=None):
        # Runs for !help, !help <comando> and a bare @Poliswag alike: the
        # command message goes, only the answer stays in the channel.
        await super().prepare_help_command(ctx, command)
        if ctx.guild is not None:
            try:
                await ctx.message.delete()
            except discord.HTTPException:
                pass

    def command_not_found(self, string):
        # Nonowners get the same neutral answer for unknown and restricted
        # names, without echoing the requested name.
        if not is_owner(self.context):
            return _GENERIC_DETAIL
        return f'Não encontrei nenhum comando chamado "{string}".'

    def subcommand_not_found(self, command, string):
        if not is_owner(self.context):
            return _GENERIC_DETAIL
        if isinstance(command, commands.Group) and len(command.all_commands) > 0:
            return (
                f'O comando "{command.qualified_name}" não tem nenhum '
                f'subcomando chamado "{string}".'
            )
        return f'O comando "{command.qualified_name}" não tem subcomandos.'

    async def _can_view(self, command):
        """Command and every parent group must pass checks and audience."""
        current = command
        while current is not None:
            if self._audience(
                getattr(current, "cog", None), current
            ) == "owner" and not is_owner(self.context):
                return False
            try:
                if not await current.can_run(self.context):
                    return False
            except Exception:
                return False
            current = current.parent
        return True

    async def _filter_visible(self, commands):
        """Filter twice so DM help cannot skip checks like discord.py does."""
        visible = []
        for command in await self.filter_commands(commands, sort=True):
            if await self._can_view(command):
                visible.append(command)
        return visible

    def _is_private(self, command):
        """Any owner-classified command or ancestor group makes help private."""
        current = command
        while current is not None:
            if self._audience(getattr(current, "cog", None), current) == "owner":
                return True
            current = getattr(current, "parent", None)
        return False

    def _audience(self, cog, command):
        return audience(cog, command)

    async def send_bot_help(self, mapping):
        prefix = self.context.clean_prefix
        viewer_is_mod = is_mod(self.context)
        viewer_is_owner = is_owner(self.context)
        public, mods, owner = [], {}, []
        for cog, cog_commands in mapping.items():
            for command in await self.filter_commands(cog_commands, sort=True):
                audience = self._audience(cog, command)
                name = " ".join(
                    f"`{prefix}{n}`"
                    for n in (command.qualified_name,)
                    + _SHOWN_ALIASES.get(command.qualified_name, ())
                )
                if audience == "all":
                    public.append(f"{name} — {command.brief or _NO_DESCRIPTION}")
                elif audience == "owner":
                    if viewer_is_owner:
                        owner.append(name)
                elif viewer_is_mod:
                    topic = _MOD_TOPICS.get(cog.qualified_name, "Outros")
                    mods.setdefault(topic, []).append(name)

        embed = status_embed(
            "📖 Comandos",
            f"`{prefix}help <comando>` mostra os detalhes de cada um.",
        )
        if public:
            embed.add_field(name="Para todos", value="\n".join(public), inline=False)
        if mods:
            order = list(dict.fromkeys(_MOD_TOPICS.values())) + ["Outros"]
            lines = [
                f"**{topic}:** {' '.join(mods[topic])}"
                for topic in order
                if topic in mods
            ]
            embed.add_field(name="🛡️ Mods", value="\n".join(lines), inline=False)
        if owner:
            embed.add_field(name="🔒 Só para ti", value=" ".join(owner), inline=False)
        await self._send_embed(embed, private=bool(owner))

    async def send_cog_help(self, cog):
        owner_category = cog.qualified_name in _OWNER_COGS
        if owner_category and not is_owner(self.context):
            await self.send_error_message(_GENERIC_DETAIL)
            return
        prefix = self.context.clean_prefix
        filtered = await self._filter_visible(cog.get_commands())
        if not filtered:
            await self.send_error_message(_GENERIC_DETAIL)
            return
        embed = status_embed(self._cog_label(cog))
        for command in filtered:
            embed.add_field(
                name=f"{prefix}{command.qualified_name}",
                value=command.help or command.brief or _NO_DESCRIPTION,
                inline=False,
            )
        private = owner_category or any(
            self._is_private(command) for command in filtered
        )
        await self._send_embed(embed, private=private)

    async def send_group_help(self, group):
        if not await self._can_view(group):
            await self.send_error_message(_GENERIC_DETAIL)
            return
        prefix = self.context.clean_prefix
        embed = status_embed(
            f"📖 {prefix}{group.qualified_name}",
            group.help or group.brief or _NO_DESCRIPTION,
        )
        filtered = await self._filter_visible(group.commands)
        for command in filtered:
            embed.add_field(
                name=f"{prefix}{command.qualified_name}",
                value=command.help or command.brief or _NO_DESCRIPTION,
                inline=False,
            )
        private = self._is_private(group) or any(
            self._is_private(command) for command in filtered
        )
        await self._send_embed(embed, private=private)

    async def send_command_help(self, command):
        if not await self._can_view(command):
            await self.send_error_message(_GENERIC_DETAIL)
            return
        prefix = self.context.clean_prefix
        embed = status_embed(
            f"📖 {prefix}{command.qualified_name}",
            command.help or command.brief or _NO_DESCRIPTION,
        )
        retired = _RETIRED_ALIASES.get(command.qualified_name, ())
        aliases = [alias for alias in command.aliases if alias not in retired]
        if aliases:
            embed.add_field(name="Aliases", value=", ".join(aliases), inline=False)
        usage = self.get_command_signature(command)
        if len(aliases) != len(command.aliases):
            # The stock signature spells every alias out: `![pokedex|trades]`.
            usage = f"{prefix}{command.qualified_name} {command.signature}".strip()
        embed.add_field(
            name="Utilização",
            value=f"`{usage}`",
            inline=False,
        )
        await self._send_embed(embed, private=self._is_private(command))

    async def send_error_message(self, error):
        embed = status_embed(f"❌ {error}", color=discord.Color.red())
        await self._send_embed(embed, private=is_owner(self.context))
