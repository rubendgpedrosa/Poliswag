from discord.ext import commands

from modules.embeds import build_tracked_list_embed, status_embed
from modules.tracker_store import TrackerStore


class _Replies:
    """The command's channel, remembering whether anything was sent to it."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.sent = False

    async def send(self, *args, **kwargs):
        self.sent = True
        return await self.ctx.send(*args, **kwargs)


class Tracker(commands.Cog):
    def __init__(self, poliswag):
        self.poliswag = poliswag
        self.tracker_store = TrackerStore(poliswag.db)

    async def cog_load(self):
        print(f"{self.__class__.__name__} loaded!")

    async def cog_unload(self):
        print(f"{self.__class__.__name__} unloaded!")

    def cog_check(self, ctx):
        return str(ctx.author.id) in self.poliswag.ADMIN_USERS_IDS

    @commands.command(
        name="track",
        brief="Adiciona uma quest à lista de seguimento",
        help="Adiciona uma quest à lista de quests a serem seguidas. Utilização: track <SUBSTRING_PESQUISA>",
    )
    async def track(self, ctx, *, search_string):
        search_string = search_string.lower()

        if await self.tracker_store.exists(search_string):
            already_embed = status_embed(
                "Já Seguida", f"A quest '{search_string}' já está a ser seguida."
            )
            await ctx.send(embed=already_embed)
            return

        await self.tracker_store.add(search_string, str(ctx.author.name))

        confirm_embed = status_embed(
            "Quest Adicionada", f"Agora a seguir a quest: **{search_string}**"
        )
        await ctx.send(embed=confirm_embed)

        tracked_list_embed = await build_tracked_list_embed(
            self.poliswag.db,
            title="Lista Atualizada de Quests",
            footer_text="Use !tracklist para ver esta lista novamente",
        )
        await ctx.send(embed=tracked_list_embed)

    @commands.command(
        name="untrack",
        brief="Remove uma quest da lista de seguimento",
        help="Remove uma quest da lista de quests a serem seguidas. Utilização: untrack <SUBSTRING_PESQUISA>",
    )
    async def untrack(self, ctx, *, search_string):
        search_string = search_string.lower()
        affected_rows = await self.tracker_store.remove(search_string)

        if affected_rows == 0:
            not_tracked_embed = status_embed(
                "Não Encontrada",
                f"A quest '{search_string}' não está a ser seguida atualmente.",
            )
            await ctx.send(embed=not_tracked_embed)
        else:
            remove_embed = status_embed(
                "Quest Removida", f"Deixou de seguir a quest: **{search_string}**"
            )
            await ctx.send(embed=remove_embed)

            tracked_list_embed = await build_tracked_list_embed(
                self.poliswag.db,
                title="Lista Atualizada de Quests",
                footer_text="Use !tracklist para ver esta lista novamente",
            )
            await ctx.send(embed=tracked_list_embed)

    @commands.command(
        name="untrackall",
        brief="Limpa toda a lista de seguimento",
        help="Remove todas as quests da lista.",
    )
    async def untrack_all(self, ctx):
        count = await self.tracker_store.clear()

        confirm_embed = status_embed(
            "Todas as Quests Removidas",
            f"{count} quests foram removidas da lista de seguimento.",
        )
        await ctx.send(embed=confirm_embed)

    @commands.command(
        name="tracklist",
        aliases=["list"],
        brief="Lista todas as quests seguidas",
        help="Mostra uma lista de todas as quests que estão a ser seguidas.",
    )
    async def track_list(self, ctx):
        tracked_list_embed = await build_tracked_list_embed(self.poliswag.db)
        await ctx.send(embed=tracked_list_embed)

    @commands.command(
        name="tracked",
        brief="Envia para este canal as quests seguidas que foram encontradas.",
        help="Verifica as quests que estão a ser seguidas e envia uma lista das encontradas para o canal onde usas o comando.",
    )
    async def check_tracked_by_cmd(self, ctx):
        replies = _Replies(ctx)
        await self.poliswag.quest_search.check_tracked(replies)
        # The daily scan stays quiet with nothing to show; a person who asked
        # gets an answer.
        if not replies.sent:
            await ctx.send(
                embed=status_embed(
                    "Nada para mostrar",
                    "Não encontrei nenhuma quest seguida. "
                    "Usa !tracklist para ver a lista.",
                )
            )


async def setup(poliswag):
    await poliswag.add_cog(Tracker(poliswag))
