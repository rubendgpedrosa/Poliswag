"""Discord prefix commands (!bingo / !bingoadmin) and persistent review views."""

from __future__ import annotations

import io
import logging
import shlex
from typing import Union

import discord
from discord.ext import commands

from modules.bingo_cards import CardError
from modules.bingo_http import BingoHttpServer
from modules.bingo_service import MAX_SCREENSHOT_BYTES, NotJoinedError, ServiceError
from modules.config import Config
from modules.permissions import mods_only

LOGGER = logging.getLogger(__name__)

USER_ERRORS = (ServiceError, CardError)
VALID_TYPES = frozenset(
    {
        "normal",
        "fighting",
        "flying",
        "poison",
        "ground",
        "rock",
        "bug",
        "ghost",
        "steel",
        "fire",
        "water",
        "grass",
        "electric",
        "psychic",
        "ice",
        "dragon",
        "dark",
        "fairy",
    }
)
Mentionable = Union[discord.Member, discord.Role]

_BINGO_HELP = (
    "Participa no Bingo do Dia da Comunidade.\n"
    "• `!bingo` — entra no evento e recebe o teu cartão (ou anexa até 5 capturas para submeter)\n"
    "• `!bingo submeter` — envia até 5 capturas em anexo (ou responde a uma mensagem com capturas)\n"
    "• `!bingo cartao [@membro]` — mostra o cartão de Bingo\n"
    "• `!bingo info` — tema atual, datas, regras e o teu progresso\n"
    "• `!bingo resultados [AAAA-MM]` — classificação atual ou vencedores de um mês anterior"
)

_ADMIN_HELP = (
    "Administração do Bingo do Dia da Comunidade:\n"
    "• `!bingoadmin anunciar` — publica o tema atual e um cartão de exemplo no canal de Bingo\n"
    "• `!bingoadmin quadrado @membro <1-12> <verificar|reabrir>` — marca ou reabre um quadrado\n"
    "• `!bingoadmin staff [adicionar|remover|listar] [@membro/@cargo]` — gere quem aprova capturas\n"
    "• `!bingoadmin tema atualizar` — procura os próximos Community Days nas notícias oficiais\n"
    "• `!bingoadmin tema definir <pokemon,...> [--tipo monthly|year_end] [--titulo ...] "
    "[--datas AAAA-MM-DD,...] [--evolucao ...] [--ataque ...] [--tipo-ataque ...] [--capa https://...]`\n"
    "• `!bingoadmin tema limpar` — remove o tema manual e volta ao automático\n"
    "• `!bingoadmin uicons <url>` / `!bingoadmin tipo-uicons [url]` / `!bingoadmin atualizar-stats`"
)


def _is_guild_admin(bot, user: discord.abc.User) -> bool:
    if user.id == Config.MY_ID:
        return True
    admin_ids = getattr(bot, "ADMIN_USERS_IDS", None) or []
    if str(user.id) in admin_ids:
        return True
    return isinstance(user, discord.Member) and user.guild_permissions.manage_guild


async def _resolve_channel(bot, channel_id: int):
    if not channel_id:
        return None
    channel = bot.get_channel(channel_id)
    if channel is not None:
        return channel
    try:
        return await bot.fetch_channel(channel_id)
    except discord.HTTPException:
        return None


async def resolve_bingo_announce_channel(bot, fallback=None):
    channel = await _resolve_channel(bot, Config.BINGO_CHANNEL_ID)
    if channel is not None:
        return channel
    return getattr(bot, "CONVIVIO_CHANNEL", None) or fallback


def resolve_review_channel(bot, fallback=None):
    return getattr(bot, "MOD_CHANNEL", None) or fallback


def _parse_theme_args(raw: str) -> dict[str, object]:
    """Parse `!bingoadmin tema definir` arguments supporting optional --flags."""
    try:
        tokens = shlex.split(raw)
    except ValueError as exc:
        raise ServiceError(f"Erro nas aspas do comando: {exc}") from exc
    if not tokens:
        raise ServiceError(
            "Indica pelo menos um Pokémon. Exemplo: `!bingoadmin tema definir Treecko`."
        )
    flag_map = {
        "--tipo": "kind",
        "--titulo": "title",
        "--datas": "dates",
        "--evolucao": "evolution",
        "--ataque": "move",
        "--tipo-ataque": "move_type",
        "--capa": "hero_url",
    }
    opts: dict[str, object] = {}
    positional: list[str] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in flag_map:
            if idx + 1 >= len(tokens):
                raise ServiceError(f"Falta o valor depois de `{tok}`.")
            opts[flag_map[tok]] = tokens[idx + 1]
            idx += 2
            continue
        positional.append(tok)
        idx += 1
    pokemon_raw = " ".join(positional).strip()
    if not pokemon_raw:
        raise ServiceError("Indica pelo menos um Pokémon.")
    kind = str(opts.get("kind", "monthly")).lower()
    if kind not in ("monthly", "year_end"):
        raise ServiceError("`--tipo` tem de ser `monthly` ou `year_end`.")
    move_type = opts.get("move_type")
    if move_type is not None:
        move_type_str = str(move_type).lower()
        if move_type_str not in VALID_TYPES:
            raise ServiceError(
                f"Tipo de ataque inválido: `{move_type}`. Usa o nome em inglês (ex.: `grass`, `fire`)."
            )
        opts["move_type"] = move_type_str
    dates_raw = opts.get("dates")
    opts["pokemon"] = [part.strip() for part in pokemon_raw.split(",") if part.strip()]
    opts["kind"] = kind
    opts["event_dates"] = (
        [d.strip() for d in str(dates_raw).split(",") if d.strip()]
        if dates_raw
        else None
    )
    return opts


class BingoReviewView(discord.ui.View):
    """Persistent Approve / Reject buttons posted in MOD_CHANNEL for unsure screenshots."""

    def __init__(self, poliswag) -> None:
        super().__init__(timeout=None)
        self.poliswag = poliswag

    @discord.ui.button(
        label="Aprovar",
        style=discord.ButtonStyle.success,
        custom_id="bingo:review:approve",
    )
    async def approve(
        self, interaction: discord.Interaction, _button: discord.ui.Button
    ) -> None:
        await self._decide(interaction, True)

    @discord.ui.button(
        label="Rejeitar",
        style=discord.ButtonStyle.danger,
        custom_id="bingo:review:reject",
    )
    async def reject(
        self, interaction: discord.Interaction, _button: discord.ui.Button
    ) -> None:
        await self._decide(interaction, False)

    async def _decide(self, interaction: discord.Interaction, approve: bool) -> None:
        if interaction.guild_id is None or interaction.message is None:
            return
        service = self.poliswag.bingo_service
        review = await service.store.find_open_review_by_message(
            interaction.guild_id, interaction.message.id
        )
        if review is None:
            await interaction.response.send_message(
                "Esta revisão já não está ativa.", ephemeral=True
            )
            return
        member = interaction.user
        role_ids = [r.id for r in getattr(member, "roles", [])]
        try:
            outcome = await service.decide_review(
                interaction.guild_id,
                review["review_id"],
                approve,
                member.id,
                role_ids,
                _is_guild_admin(self.poliswag, member),
            )
        except ServiceError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        verdict = "\u2705 Aprovado" if approve else "\u274c Rejeitado"
        # Remove the screenshot attachment immediately once a decision is made.
        await interaction.response.edit_message(
            content=(
                f"{verdict} por {member.mention}: "
                f"<@{outcome.user_id}> — {outcome.message}"
            ),
            attachments=[],
            view=None,
        )
        if outcome.completed is not None:
            target = await resolve_bingo_announce_channel(
                self.poliswag, fallback=interaction.channel
            )
            if target is not None:
                text = await service.congratulation(
                    interaction.guild_id, outcome.completed, f"<@{outcome.user_id}>"
                )
                await target.send(text)


class AskStaffView(discord.ui.View):
    """Shown under !bingo submission replies so a player can request manual review."""

    def __init__(self, poliswag, owner_id: int, files: list[bytes]) -> None:
        super().__init__(timeout=900)
        self.poliswag = poliswag
        self.owner_id = owner_id
        self.files = files
        self.used = False

    @discord.ui.button(
        label="Pedir à moderação para rever",
        style=discord.ButtonStyle.secondary,
    )
    async def ask(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        if interaction.guild_id is None:
            return
        if interaction.user.id != self.owner_id and not _is_guild_admin(
            self.poliswag, interaction.user
        ):
            await interaction.response.send_message(
                "Apenas quem enviou a submissão pode pedir revisão.", ephemeral=True
            )
            return
        if self.used:
            await interaction.response.send_message(
                "A moderação já foi avisada.", ephemeral=True
            )
            return
        self.used = True
        button.disabled = True
        service = self.poliswag.bingo_service
        target = resolve_review_channel(self.poliswag, fallback=interaction.channel)
        if target is None:
            await interaction.response.send_message(
                "Não encontrei canal de moderação configurado.", ephemeral=True
            )
            return
        pings = await service.staff_mentions(interaction.guild_id)
        prefix = f"{pings} " if pings else ""
        attachments = [
            discord.File(io.BytesIO(data), filename=f"captura{idx}.png")
            for idx, data in enumerate(self.files, 1)
        ]
        suffix = (
            " (capturas recentes em anexo)."
            if attachments
            else ". A moderação pode usar `!bingoadmin quadrado` para verificar ou reabrir."
        )
        message = await target.send(
            content=(
                f"{prefix}{interaction.user.mention} pediu revisão manual do cartão de Bingo"
                f"{suffix}"
            ),
            files=attachments,
            allowed_mentions=discord.AllowedMentions(roles=True, users=True),
        )
        await service.track_staff_message(
            interaction.guild_id, message.channel.id, message.id
        )
        await interaction.response.edit_message(view=self)
        await interaction.followup.send(
            "Pedido enviado para a moderação.", ephemeral=True
        )


class Bingo(commands.Cog):
    """Community Day Bingo: cartões únicos, submissão de capturas e classificação."""

    def __init__(self, poliswag) -> None:
        self.poliswag = poliswag
        self._http_server = BingoHttpServer(poliswag, self)

    async def cog_load(self) -> None:
        await self._http_server.start()

    async def cog_unload(self) -> None:
        await self._http_server.stop()

    async def post_reviews_for_guild(
        self, guild_id: int, outcome, data: bytes, fallback_channel=None
    ) -> None:
        service = self.poliswag.bingo_service
        target = resolve_review_channel(self.poliswag, fallback=fallback_channel)
        if target is None:
            return
        pings = await service.staff_mentions(guild_id)
        prefix = f"{pings} " if pings else ""
        reviews = outcome.reviews or ([outcome.review] if outcome.review else [])
        for review in reviews:
            service.save_review_image(review.review_id, data)
            message = await target.send(
                content=(
                    f"{prefix}Rever captura de <@{review.user_id}> "
                    f"(quadrado **{review.square_label}**): {review.reason}"
                ),
                file=discord.File(io.BytesIO(data), filename="captura.png"),
                view=BingoReviewView(self.poliswag),
                allowed_mentions=discord.AllowedMentions(roles=True, users=True),
            )
            await service.attach_review_message(
                guild_id, review.review_id, message.channel.id, message.id
            )

    async def fetch_review_attachment_for_guild(
        self, channel_id: int, message_id: int
    ) -> bytes | None:
        try:
            channel = await _resolve_channel(self.poliswag, channel_id)
            if channel is None:
                return None
            msg = await channel.fetch_message(message_id)
            if not msg.attachments:
                return None
            return await msg.attachments[0].read()
        except Exception as exc:
            LOGGER.warning("Could not fetch review attachment %s: %s", message_id, exc)
            return None

    async def close_review_message_for_guild(
        self, channel_id: int, message_id: int, summary: str
    ) -> None:
        try:
            channel = await _resolve_channel(self.poliswag, channel_id)
            if channel is None:
                return
            msg = await channel.fetch_message(message_id)
            await msg.edit(
                content=f"{msg.content}\n\n{summary}",
                attachments=[],
                view=None,
            )
        except Exception as exc:
            LOGGER.warning(
                "Could not sync Discord review message %s: %s", message_id, exc
            )

    async def post_completion_for_guild(
        self, guild_id: int, completed, user_id: int, fallback_channel=None
    ) -> None:
        target = await resolve_bingo_announce_channel(
            self.poliswag, fallback=fallback_channel
        )
        if target is None:
            return
        text = await self.poliswag.bingo_service.congratulation(
            guild_id, completed, f"<@{user_id}>"
        )
        await target.send(text)

    async def post_ask_staff_for_guild(
        self,
        guild_id: int,
        user_id: int,
        *,
        files: list[bytes] | None = None,
        note: str = "",
    ) -> bool:
        service = self.poliswag.bingo_service
        target = resolve_review_channel(self.poliswag)
        if target is None:
            return False
        pings = await service.staff_mentions(guild_id)
        prefix = f"{pings} " if pings else ""
        attachments = [
            discord.File(io.BytesIO(data), filename=f"captura{idx}.png")
            for idx, data in enumerate(files or [], 1)
        ]
        suffix = (
            " (capturas enviadas pelo site em anexo)."
            if attachments
            else " (pedido pelo site). A moderação pode usar `!bingoadmin quadrado` para verificar ou reabrir."
        )
        extra = f"\nNota: {note}" if note else ""
        message = await target.send(
            content=(
                f"{prefix}<@{user_id}> pediu revisão manual do cartão de Bingo"
                f"{suffix}{extra}"
            ),
            files=attachments,
            allowed_mentions=discord.AllowedMentions(roles=True, users=True),
        )
        await service.track_staff_message(guild_id, message.channel.id, message.id)
        return True

    async def cog_command_error(self, ctx: commands.Context, error: Exception) -> None:
        if isinstance(error, commands.CheckFailure):
            if isinstance(error, commands.NoPrivateMessage):
                await ctx.send(
                    "Este comando só funciona no servidor.",
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            return
        original = getattr(error, "original", error)
        if isinstance(original, USER_ERRORS):
            await ctx.send(
                str(original), allowed_mentions=discord.AllowedMentions.none()
            )
            return
        if isinstance(error, (commands.BadArgument, commands.MissingRequiredArgument)):
            await ctx.send(
                "Argumentos inválidos. Usa `!help bingo` ou `!bingoadmin` para ver a utilização.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        LOGGER.exception("Erro no comando de Bingo", exc_info=error)
        self.poliswag.utility.log_to_file(
            f"Bingo command failed: {type(original).__name__}: {original}", "ERROR"
        )
        await ctx.send(
            "Ocorreu um erro inesperado. Tenta novamente mais tarde.",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _send_card(
        self,
        ctx: commands.Context,
        member: discord.abc.User,
        *,
        intro: str = "",
    ) -> None:
        assert ctx.guild is not None
        service = self.poliswag.bingo_service
        async with ctx.typing():
            try:
                rendered = await service.render_card(
                    ctx.guild.id, member.id, extended=False
                )
            except NotJoinedError as exc:
                who = (
                    "Ainda não entraste"
                    if member.id == ctx.author.id
                    else f"{member.display_name} ainda não entrou"
                )
                raise NotJoinedError(
                    f"{who} neste evento. Usa `!bingo` para receber um cartão."
                ) from exc
        note = f"\n*{rendered.notice}*" if rendered.notice else ""
        content = (
            f"**{rendered.theme.title}**\n"
            f"{intro}Cartão de Bingo de {member.mention}{note}"
        )
        await ctx.send(
            content=content,
            file=discord.File(io.BytesIO(rendered.png), filename="bingo.png"),
        )

    async def _read_attachment(self, attachment: discord.Attachment):
        if attachment.size > MAX_SCREENSHOT_BYTES:
            raise ServiceError(
                "Esse ficheiro é demasiado grande. Envia capturas até 12 MB."
            )
        data = await attachment.read()
        return data, self.poliswag.bingo_service.load_screenshot(data)

    async def _post_reviews(self, ctx: commands.Context, outcome, data: bytes) -> None:
        assert ctx.guild is not None
        service = self.poliswag.bingo_service
        target = resolve_review_channel(self.poliswag, fallback=ctx.channel)
        if target is None:
            return
        pings = await service.staff_mentions(ctx.guild.id)
        prefix = f"{pings} " if pings else ""
        reviews = outcome.reviews or ([outcome.review] if outcome.review else [])
        for review in reviews:
            service.save_review_image(review.review_id, data)
            message = await target.send(
                content=(
                    f"{prefix}Rever captura de <@{review.user_id}> "
                    f"(quadrado **{review.square_label}**): {review.reason}"
                ),
                file=discord.File(io.BytesIO(data), filename="captura.png"),
                view=BingoReviewView(self.poliswag),
                allowed_mentions=discord.AllowedMentions(roles=True, users=True),
            )
            await service.attach_review_message(
                ctx.guild.id, review.review_id, message.channel.id, message.id
            )

    async def _collect_attachments(
        self, ctx: commands.Context
    ) -> list[discord.Attachment]:
        if ctx.message.attachments:
            return list(ctx.message.attachments[:5])
        ref = ctx.message.reference
        if ref and ref.message_id:
            try:
                replied = ref.resolved
                if not isinstance(replied, discord.Message):
                    replied = await ctx.channel.fetch_message(ref.message_id)
                if replied.attachments:
                    return list(replied.attachments[:5])
            except discord.HTTPException:
                return []
        return []

    async def _handle_submit(
        self, ctx: commands.Context, pictures: list[discord.Attachment]
    ) -> None:
        assert ctx.guild is not None
        service = self.poliswag.bingo_service
        if not pictures:
            status = await service.status_text(ctx.guild.id, ctx.author.id)
            await ctx.reply(
                status
                + "\n\nAnexa até 5 capturas com `!bingo` ou `!bingo submeter` para submeter.",
                view=AskStaffView(self.poliswag, ctx.author.id, []),
                mention_author=False,
            )
            return

        notes: list[str] = []
        completed = None
        sent: list[bytes] = []
        submitted_ms = int(ctx.message.created_at.timestamp() * 1000)
        async with ctx.typing():
            for idx, attachment in enumerate(pictures, 1):
                label = f"**Captura {idx}:** " if len(pictures) > 1 else ""
                try:
                    data, picture = await self._read_attachment(attachment)
                    outcome = await service.submit_screenshot(
                        ctx.guild.id, ctx.author.id, picture, submitted_ms
                    )
                except NotJoinedError:
                    raise
                except ServiceError as exc:
                    notes.append(f"{label}{exc}")
                    continue
                if outcome.review or outcome.reviews:
                    await self._post_reviews(ctx, outcome, data)
                notes.append(label + outcome.message)
                sent.append(data)
                completed = outcome.completed or completed

            status = await service.status_text(ctx.guild.id, ctx.author.id)

        await ctx.reply(
            "\n".join(notes) + "\n\n" + status,
            view=AskStaffView(self.poliswag, ctx.author.id, sent),
            mention_author=False,
        )
        if completed is not None:
            target = await resolve_bingo_announce_channel(
                self.poliswag, fallback=ctx.channel
            )
            if target is not None:
                text = await service.congratulation(
                    ctx.guild.id, completed, ctx.author.mention
                )
                await target.send(text)

    async def announce_theme(self, guild_id: int, theme, fallback_channel=None) -> None:
        target = await resolve_bingo_announce_channel(
            self.poliswag, fallback=fallback_channel
        )
        if target is None:
            return
        content = (
            f"**Novo Bingo — {theme.title}**\n"
            "Usa `!bingo` para receber o teu cartão único e submeter capturas."
        )
        try:
            png = await self.poliswag.bingo_service.render_sample(guild_id, theme)
        except Exception as exc:
            self.poliswag.utility.log_to_file(
                f"Bingo sample card render failed: {exc}", "WARNING"
            )
            await target.send(content=content)
            return
        await target.send(
            content=content,
            file=discord.File(io.BytesIO(png), filename="cartao-exemplo.png"),
        )

    async def delete_tracked_message(self, channel_id: int, message_id: int) -> bool:
        try:
            channel = await _resolve_channel(self.poliswag, channel_id)
            if channel is None:
                return True
            await channel.get_partial_message(message_id).delete()
            return True
        except discord.NotFound:
            return True
        except discord.Forbidden:
            self.poliswag.utility.log_to_file(
                f"Sem permissão para apagar mensagem de revisão {channel_id}/{message_id}",
                "WARNING",
            )
            return False

    # ---- member commands (!bingo) ----

    @commands.group(
        name="bingo",
        invoke_without_command=True,
        brief="Recebe o teu cartão de Bingo ou submete capturas",
        help=_BINGO_HELP,
    )
    @commands.guild_only()
    async def bingo(
        self, ctx: commands.Context, membro: discord.Member | None = None
    ) -> None:
        assert ctx.guild is not None
        if ctx.message.attachments:
            await self._handle_submit(ctx, list(ctx.message.attachments[:5]))
            return
        if membro is not None and membro.id != ctx.author.id:
            await self._send_card(ctx, membro)
            return
        joined = await self.poliswag.bingo_service.join(ctx.guild.id, ctx.author.id)
        intro = "Estás inscrito! " if joined.newly_joined else ""
        await self._send_card(ctx, ctx.author, intro=intro)

    @bingo.command(
        name="entrar",
        aliases=["join"],
        brief="Entra no Bingo deste evento e recebe o teu cartão único",
    )
    @commands.guild_only()
    async def entrar(self, ctx: commands.Context) -> None:
        assert ctx.guild is not None
        joined = await self.poliswag.bingo_service.join(ctx.guild.id, ctx.author.id)
        intro = "Estás inscrito! " if joined.newly_joined else "Já estavas inscrito. "
        await self._send_card(ctx, ctx.author, intro=intro)

    @bingo.command(
        name="cartao",
        aliases=["cartão", "card"],
        brief="Mostra o teu cartão de Bingo (ou o de outro membro)",
    )
    @commands.guild_only()
    async def cartao(
        self, ctx: commands.Context, membro: discord.Member | None = None
    ) -> None:
        assert ctx.guild is not None
        target = membro or ctx.author
        if target.id == ctx.author.id:
            joined = await self.poliswag.bingo_service.join(ctx.guild.id, ctx.author.id)
            intro = "Estás inscrito! " if joined.newly_joined else ""
            await self._send_card(ctx, target, intro=intro)
            return
        await self._send_card(ctx, target)

    @bingo.command(
        name="submeter",
        aliases=["enviar", "submit"],
        brief="Envia até 5 capturas em anexo para validar no Bingo",
    )
    @commands.guild_only()
    async def submeter(self, ctx: commands.Context) -> None:
        pictures = await self._collect_attachments(ctx)
        await self._handle_submit(ctx, pictures)

    @bingo.command(
        name="presenca",
        aliases=["presença", "checkin"],
        brief="Marca presença num encontro presencial com o código do evento",
    )
    @commands.guild_only()
    async def presenca(self, ctx: commands.Context, codigo: str) -> None:
        assert ctx.guild is not None
        badge = await self.poliswag.bingo_service.redeem_meetup_checkin(
            ctx.guild.id, ctx.author.id, codigo
        )
        await ctx.reply(
            f"Presença registada em **{badge['title']}**! "
            "A tua insígnia já aparece em pogoleiria.pt/pokedex/bingo.",
            mention_author=False,
        )

    @bingo.command(
        name="info",
        aliases=["regras"],
        brief="Tema atual, datas, regras e o teu progresso no Bingo",
    )
    @commands.guild_only()
    async def info(self, ctx: commands.Context) -> None:
        assert ctx.guild is not None
        text = await self.poliswag.bingo_service.info(ctx.guild.id, ctx.author.id)
        await ctx.send(text, allowed_mentions=discord.AllowedMentions.none())

    @bingo.command(
        name="resultados",
        aliases=["ranking", "classificacao", "classificação", "vencedores"],
        brief="Classificação atual do Bingo ou vencedores de um mês anterior",
    )
    @commands.guild_only()
    async def resultados(self, ctx: commands.Context, mes: str | None = None) -> None:
        assert ctx.guild is not None
        service = self.poliswag.bingo_service
        if mes:
            text = await service.winners(ctx.guild.id, mes)
        else:
            try:
                text = await service.results(ctx.guild.id)
            except ServiceError:
                text = await service.winners(ctx.guild.id, None)
        await ctx.send(text, allowed_mentions=discord.AllowedMentions.none())

    # ---- admin & staff commands (!bingoadmin) ----

    @commands.group(
        name="bingoadmin",
        invoke_without_command=True,
        brief="Administração do Bingo do Dia da Comunidade",
        help=_ADMIN_HELP,
    )
    @commands.guild_only()
    @mods_only()
    async def bingoadmin(self, ctx: commands.Context) -> None:
        await ctx.send(_ADMIN_HELP, allowed_mentions=discord.AllowedMentions.none())

    @bingoadmin.command(
        name="anunciar",
        brief="Publica o tema atual e um cartão de exemplo no canal de Bingo",
    )
    @commands.guild_only()
    @mods_only()
    async def anunciar(self, ctx: commands.Context) -> None:
        assert ctx.guild is not None
        theme = await self.poliswag.bingo_service.theme_for(ctx.guild.id)
        if theme is None:
            raise ServiceError("Ainda não há nenhum tema de Bingo ativo.")
        await self.announce_theme(ctx.guild.id, theme, fallback_channel=ctx.channel)
        await self.poliswag.bingo_service.store.set_last_announced_key(theme.event_key)
        await ctx.send(
            f"Anúncio publicado para **{theme.title}**.",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @bingoadmin.command(
        name="quadrado",
        brief="Verifica ou reabre manualmente um quadrado de um membro",
    )
    @commands.guild_only()
    @mods_only()
    async def quadrado(
        self,
        ctx: commands.Context,
        membro: discord.Member,
        numero: int,
        acao: str,
    ) -> None:
        assert ctx.guild is not None
        if not 1 <= numero <= 25:
            raise ServiceError("O número do quadrado tem de estar entre 1 e 25.")
        action_key = acao.lower().strip()
        if action_key in ("verificar", "verify", "aprovar", "ok"):
            verify = True
        elif action_key in ("reabrir", "reopen", "anular"):
            verify = False
        else:
            raise ServiceError("A ação tem de ser `verificar` ou `reabrir`.")
        actor = ctx.author
        role_ids = [r.id for r in getattr(actor, "roles", [])]
        outcome = await self.poliswag.bingo_service.override_square(
            ctx.guild.id,
            membro.id,
            numero - 1,
            verify,
            actor.id,
            role_ids,
            _is_guild_admin(self.poliswag, actor),
        )
        await ctx.send(
            f"{membro.mention} — {outcome.message}",
            allowed_mentions=discord.AllowedMentions.none(),
        )
        if outcome.completed is not None:
            target = await resolve_bingo_announce_channel(
                self.poliswag, fallback=ctx.channel
            )
            if target is not None:
                text = await self.poliswag.bingo_service.congratulation(
                    ctx.guild.id, outcome.completed, membro.mention
                )
                await target.send(text)

    @bingoadmin.group(
        name="staff",
        invoke_without_command=True,
        brief="Gere quem pode aprovar capturas do Bingo",
    )
    @commands.guild_only()
    @mods_only()
    async def admin_staff(self, ctx: commands.Context) -> None:
        await self.staff_listar(ctx)

    @admin_staff.command(
        name="adicionar", brief="Adiciona um membro ou cargo à revisão"
    )
    @commands.guild_only()
    @mods_only()
    async def staff_adicionar(self, ctx: commands.Context, alvo: Mentionable) -> None:
        assert ctx.guild is not None
        service = self.poliswag.bingo_service
        kind = "roles" if isinstance(alvo, discord.Role) else "users"
        await service.staff_add(ctx.guild.id, kind, alvo.id)
        await ctx.send(
            f"{alvo.mention} adicionado à equipa de revisão do Bingo.",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @admin_staff.command(name="remover", brief="Remove um membro ou cargo da revisão")
    @commands.guild_only()
    @mods_only()
    async def staff_remover(self, ctx: commands.Context, alvo: Mentionable) -> None:
        assert ctx.guild is not None
        service = self.poliswag.bingo_service
        kind = "roles" if isinstance(alvo, discord.Role) else "users"
        await service.staff_remove(ctx.guild.id, kind, alvo.id)
        await ctx.send(
            f"{alvo.mention} removido da equipa de revisão do Bingo.",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @admin_staff.command(name="listar", brief="Lista os membros e cargos de revisão")
    @commands.guild_only()
    @mods_only()
    async def staff_listar(self, ctx: commands.Context) -> None:
        assert ctx.guild is not None
        roles, users = await self.poliswag.bingo_service.staff_list(ctx.guild.id)
        items = [f"<@&{r}>" for r in roles] + [f"<@{u}>" for u in users]
        body = (
            "Equipa de revisão: " + ", ".join(items)
            if items
            else "Ainda não há cargos/membros adicionados. Usa `!bingoadmin staff adicionar`."
        )
        await ctx.send(body, allowed_mentions=discord.AllowedMentions.none())

    @bingoadmin.group(
        name="tema",
        invoke_without_command=True,
        brief="Gere o tema ativo do Bingo",
    )
    @commands.guild_only()
    @mods_only()
    async def admin_tema(self, ctx: commands.Context) -> None:
        assert ctx.guild is not None
        theme = await self.poliswag.bingo_service.theme_for(ctx.guild.id)
        if theme is None:
            await ctx.send("Ainda não há nenhum tema de Bingo ativo.")
            return
        await ctx.send(
            f"Tema ativo: **{theme.title}** (`{theme.kind}`, `{theme.event_key}`).",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @admin_tema.command(name="definir", brief="Define manualmente o tema do Bingo")
    @commands.guild_only()
    @mods_only()
    async def tema_definir(self, ctx: commands.Context, *, argumentos: str) -> None:
        assert ctx.guild is not None
        parsed = _parse_theme_args(argumentos)
        new_theme = await self.poliswag.bingo_service.set_manual_theme(
            ctx.guild.id,
            parsed["pokemon"],
            title=parsed.get("title"),
            kind=str(parsed["kind"]),
            evolution=parsed.get("evolution"),
            move=parsed.get("move"),
            move_type=parsed.get("move_type"),
            hero_url=parsed.get("hero_url"),
            event_dates=parsed.get("event_dates"),
        )
        await ctx.send(
            f"Tema definido: **{new_theme.title}** (`{new_theme.kind}`). "
            "Os membros podem entrar com `!bingo`.",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @admin_tema.command(
        name="limpar",
        brief="Remove o tema manual e volta ao tema detetado automaticamente",
    )
    @commands.guild_only()
    @mods_only()
    async def tema_limpar(self, ctx: commands.Context) -> None:
        assert ctx.guild is not None
        await self.poliswag.bingo_service.clear_manual_theme(ctx.guild.id)
        await ctx.send("Tema manual removido; a usar o tema automático.")

    @admin_tema.command(
        name="atualizar",
        brief="Pesquisa agora os próximos Community Days nas notícias oficiais",
    )
    @commands.guild_only()
    @mods_only()
    async def tema_atualizar(self, ctx: commands.Context) -> None:
        assert ctx.guild is not None
        async with ctx.typing():
            result = await self.poliswag.bingo_service.refresh_theme()
        await ctx.send(result.message, allowed_mentions=discord.AllowedMentions.none())
        if result.changed and result.theme is not None:
            await self.announce_theme(
                ctx.guild.id, result.theme, fallback_channel=ctx.channel
            )
            await self.poliswag.bingo_service.store.set_last_announced_key(
                result.theme.event_key
            )

    @bingoadmin.command(
        name="uicons",
        brief="Define o repositório UICONS usado para os ícones dos Pokémon",
    )
    @commands.guild_only()
    @mods_only()
    async def uicons(self, ctx: commands.Context, url: str) -> None:
        assert ctx.guild is not None
        async with ctx.typing():
            result = await self.poliswag.bingo_service.set_uicons(ctx.guild.id, url)
        await ctx.send(
            f"Ícones definidos para {result.base}\n{result.summary}",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @bingoadmin.command(
        name="tipo-uicons",
        brief="Define o repositório UICONS para ícones de tipo (vazio = incluídos)",
    )
    @commands.guild_only()
    @mods_only()
    async def tipo_uicons(self, ctx: commands.Context, url: str = "") -> None:
        assert ctx.guild is not None
        async with ctx.typing():
            result = await self.poliswag.bingo_service.set_type_uicons(
                ctx.guild.id, url
            )
        await ctx.send(
            f"Ícones de tipo definidos para {result.base}\n{result.summary}",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @bingoadmin.command(
        name="atualizar-stats",
        brief="Descarrega novamente as estatísticas base do masterfile",
    )
    @commands.guild_only()
    @mods_only()
    async def atualizar_stats(self, ctx: commands.Context) -> None:
        async with ctx.typing():
            changed = await self.poliswag.bingo_service.refresh_stats()
        await ctx.send(
            "Estatísticas atualizadas."
            if changed
            else "Não foi possível atualizar agora (a manter a cópia atual)."
        )

    @bingoadmin.command(
        name="presenca",
        aliases=["presença", "checkin"],
        brief="Cria um código de presença para um encontro presencial",
    )
    @commands.guild_only()
    @mods_only()
    async def admin_presenca(
        self, ctx: commands.Context, horas: int = 6, *, titulo: str = ""
    ) -> None:
        assert ctx.guild is not None
        role_ids = [r.id for r in getattr(ctx.author, "roles", [])]
        is_admin = _is_guild_admin(self.poliswag, ctx.author)
        created = await self.poliswag.bingo_service.create_meetup_checkin(
            ctx.guild.id,
            ctx.author.id,
            role_ids,
            is_admin,
            title=titulo or None,
            hours=horas,
        )
        code = created["code"]
        await ctx.send(
            f"Código de presença criado para **{created['title']}** ({horas}h): `{code}`\n"
            f"Link direto: https://pogoleiria.pt/pokedex/bingo?presenca={code}\n"
            f"No Discord: `!bingo presenca {code}`",
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def setup(poliswag) -> None:
    await poliswag.add_cog(Bingo(poliswag))
