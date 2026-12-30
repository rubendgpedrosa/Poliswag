"""!sorteio: sorteios por reação num anúncio, revistos pelos mods.

Um mod regista a mensagem (`!sorteio <link>` ou resposta a ela); o bot lê do
próprio texto a hora (`<t:…>`) e o emoji personalizado, e reage com ele para
que entrar seja um clique. Quem esteve no Campfire entra com
`!sorteio campfire` + capturas. À hora marcada (ou com `!sorteio sortear`) o
bot tira um nome entre quem tem a reação nesse momento e os do Campfire (sem
bots, sem quem escreveu o anúncio, que entrega o prémio, e sem quem o
registou), e não anuncia nada: põe uma mensagem de revisão no canal de
moderação, sem prazo, com quatro botões:

- Publicar: responde ao anúncio com o vencedor. Só quem escreveu o anúncio o
  pode fazer (os mods, se foi o Poliswag a escrevê-lo). Há sempre uma só
  resposta pública: ao publicar um reroll, a anterior é apagada.
- Repetir: tira outro nome; quem saiu pode voltar a sair numa próxima vez.
- Repetir sem este: tira outro e exclui quem saiu (já tem o prémio). Com
  vários nomes é uma lista: sai só quem o mod escolhe, e os outros ficam.
- Cancelar: para tudo.

`!sorteio reroll` abre uma nova revisão depois de publicado, para substituir
um vencedor que já tinha o prémio ou não apareceu; o público só vê o anúncio
novo.
"""

import asyncio
import io
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import discord
from discord.ext import commands, tasks

from modules import campfire, giveaways
from modules.config import Config
from modules.embeds import status_embed
from modules.permissions import is_mod

_USAGE = (
    "**Registar:** responde ao anúncio com `!sorteio`, ou "
    "`!sorteio <link da mensagem>`. A hora (`<t:…>`) e o emoji personalizado "
    "vêm do próprio anúncio; podes indicar outros: "
    "`!sorteio <link> <t:1794348000:f> 2` (2 vencedores).\n"
    "**Campfire:** `!sorteio campfire` com as capturas anexadas (ou em resposta "
    "a elas, ou com o link da mensagem que as tem): os nomes entram no sorteio, "
    "sem contar duas vezes quem também reagiu. `!sorteio campfire limpar` tira-os.\n"
    "**Sortear:** à hora marcada, ou já com `!sorteio sortear`. O resultado vai "
    "para a moderação com os botões Publicar · Repetir · Repetir sem este · "
    "Cancelar; só quem escreveu o anúncio publica.\n"
    "**Ver:** `!sorteio lista` (todos os nomes) · `!sorteio estado`\n"
    "**Depois:** `!sorteio reroll` (novo vencedor) · "
    "`!sorteio cancelar`\n"
    "Com um só sorteio ativo não precisas do link."
)
_MAX_WINNERS = 20
_PREFIX = "sorteio"
_ACTIONS = ("publish", "reroll", "exclude", "stop")
_NO_PINGS = discord.AllowedMentions.none()


def _plural(count, one, many):
    return f"{count} {one if count == 1 else many}"


class Giveaways(commands.Cog):
    def __init__(self, poliswag):
        self.poliswag = poliswag
        # Um lock por sorteio: ler, decidir e escrever não se cruzam.
        self._locks = {}
        self._forbidden = set()

    def _lock(self, message_id):
        return self._locks.setdefault(int(message_id), asyncio.Lock())

    async def _row(self, message_id):
        rows = await self.poliswag.db.get_data_from_database(
            giveaways.SELECT_SQL, params=(int(message_id),)
        )
        return rows[0] if rows else None

    def cog_check(self, ctx):
        return is_mod(ctx)

    async def cog_load(self):
        self.draw_due.start()

    async def cog_unload(self):
        self.draw_due.cancel()

    # --- scheduler -------------------------------------------------------

    @tasks.loop(seconds=60)
    async def draw_due(self):
        db = self.poliswag.db
        try:
            due = await db.get_data_from_database(giveaways.DUE_SQL)
            unsent = await db.get_data_from_database(giveaways.UNSENT_REVIEWS_SQL)
            unannounced = await db.get_data_from_database(giveaways.UNANNOUNCED_SQL)
        except Exception as error:
            self._log(f"due query failed: {type(error).__name__}", "ERROR")
            return
        for row in [*(due or []), *(unsent or []), *(unannounced or [])]:
            try:
                try:
                    message = await self._message(row)
                except discord.NotFound:
                    await self._announcement_gone(row)
                    continue
                if row["status"] == "open":
                    await self.start_review(row, message=message)
                elif giveaways.announce_pending(row):
                    await self._finish_announcement(row, message)
                else:
                    await self._resend_review(row, message)
                self._forbidden.discard(row.get("message_id"))
            except discord.Forbidden as error:
                await self._no_access(row, error)
            except Exception as error:
                self._log(
                    f"draw {row.get('message_id')} failed: "
                    f"{type(error).__name__}: {error}",
                    "ERROR",
                )

    async def _no_access(self, row, error):
        """Falta de permissões não passa sozinha: log e aviso uma só vez. O
        tick continua a tentar, em silêncio."""
        if row.get("message_id") in self._forbidden:
            return
        self._forbidden.add(row.get("message_id"))
        self._log(f"draw {row.get('message_id')} forbidden: {error}", "ERROR")
        try:
            channel = await self._mod_channel()
            if channel is not None:
                await channel.send(
                    embed=status_embed(
                        "⚠️ Sorteio parado",
                        f"Não tenho permissões para tratar [este sorteio]"
                        f"({giveaways.message_link(row)}). Corrige as permissões "
                        "do canal; volto a tentar sozinho.",
                    ),
                    allowed_mentions=_NO_PINGS,
                )
        except discord.HTTPException as failure:
            self._log(f"moderation not told: {failure}", "ERROR")

    async def _resend_review(self, row, message):
        async with self._lock(row["message_id"]):
            row = await self._row(row["message_id"]) or row
            if giveaways.in_review(row) and not row.get("review_message_id"):
                await self._post_review(row, *await self.entries(row, message))

    async def _finish_announcement(self, row, message):
        """Um reinício cortou a publicação: guarda a resposta que já saiu ou,
        se não saiu nenhuma, envia-a."""
        async with self._lock(row["message_id"]):
            row = await self._row(row["message_id"]) or row
            if not giveaways.announce_pending(row):
                return
            current = giveaways.winner_ids(row)
            total = int(row.get("participants") or 0)
            reply = await self._find_reply(message, row, current, total)
            if reply is None:
                new = giveaways.entries(row["pending_ids"])
                reply = await self._announce(message, row, current, new, total)
            await self._replace_reply(message, row, reply)
        self._log(f"{giveaways.message_link(row)}: announcement recovered")
        channel = await self._mod_channel()
        if channel is not None and row.get("review_message_id"):
            await self._retire(channel, row["review_message_id"], "✅ Publicado.")

    async def _find_reply(self, message, row, current, total):
        """A resposta pública que já saiu nesta publicação, ou None. Se o
        histórico não se deixar ler, falha: antes tarde do que em duplicado."""
        expected = self._announcement_embed(message, row, current, total).description
        old = int(row.get("announcement_reply_id") or 0)
        since = discord.Object(id=int(row["review_message_id"]))
        async for sent in message.channel.history(after=since, limit=None):
            if (
                sent.id != old
                and sent.author.id == self.poliswag.user.id
                and sent.reference is not None
                and sent.reference.message_id == message.id
                and any(e.description == expected for e in sent.embeds)
            ):
                return sent
        return None

    async def _announcement_gone(self, row):
        """O anúncio foi apagado: cancela o sorteio e diz à moderação, uma vez."""
        title = "🚫 Sorteio cancelado"
        text = (
            f"O anúncio do sorteio {row['emoji']}, registado por "
            f"<@{row['created_by']}>, foi apagado."
        )
        if giveaways.announce_pending(row):
            sql, params = giveaways.DROP_ANNOUNCEMENT_SQL, (int(row["message_id"]),)
            title = "⚠️ Vencedor por anunciar"
            text += " O vencedor não chegou a ser anunciado: " + ", ".join(
                map(giveaways.show, giveaways.winner_ids(row))
            )
        elif row["status"] == "open":
            sql, params = giveaways.CANCEL_SQL, (int(row["message_id"]),)
        else:
            sql, params = giveaways.STOP_SQL, (int(row["message_id"]), None)
        if not await self.poliswag.db.execute_query_to_database(sql, params=params):
            return
        self._log(f"{giveaways.message_link(row)} was deleted: cancelled")
        channel = await self._mod_channel()
        if channel is not None:
            await channel.send(
                embed=status_embed(title, text),
                allowed_mentions=_NO_PINGS,
            )

    @draw_due.before_loop
    async def before_draw_due(self):
        await self.poliswag.wait_until_ready()

    # --- participants ----------------------------------------------------

    def _log(self, text, level="INFO"):
        self.poliswag.utility.log_to_file(f"[SORTEIO] {text}", level)

    async def _channel(self, channel_id):
        channel = self.poliswag.get_channel(int(channel_id))
        if channel is None:
            channel = await self.poliswag.fetch_channel(int(channel_id))
        return channel

    async def _message(self, row):
        channel = await self._channel(row["channel_id"])
        return await channel.fetch_message(int(row["message_id"]))

    async def _mod_channel(self):
        channel = getattr(self.poliswag, "MOD_CHANNEL", None)
        if channel is None and Config.MOD_CHANNEL_ID:
            channel = await self._channel(Config.MOD_CHANNEL_ID)
        return channel

    async def _trainers(self):
        """{discord_id: [trainer_name]} de quem associou a conta."""
        # Uma falha passa para quem chama: sem os nomes, a mesma pessoa entrava
        # duas vezes. O tick volta a tentar.
        rows = await self.poliswag.db.get_data_from_database(giveaways.TRAINERS_SQL)
        trainers = {}
        for row in rows or []:
            trainers.setdefault(int(row["discord_id"]), []).append(row["trainer_name"])
        return trainers

    async def participants(self, row, message=None):
        """(mensagem, ids, nomes) de quem tem a reação agora: sem bots, sem o
        autor do anúncio nem quem registou o sorteio, e só membros do
        servidor quando a lista de membros está completa. `nomes` é
        {discord_id: [nomes no Discord]}, para comparar com o Campfire."""
        message = message or await self._message(row)
        reaction = next(
            (
                r
                for r in message.reactions
                if giveaways.same_emoji(r.emoji, row["emoji"])
            ),
            None,
        )
        if reaction is None:
            return message, [], {}
        guild = message.guild
        excluded = {int(row["created_by"]), message.author.id}
        ids, names = [], {}
        # Sem `type`, o Discord só devolve as reações normais, não as super.
        for kind in (discord.ReactionType.normal, discord.ReactionType.burst):
            async for user in reaction.users(limit=None, type=kind):
                if user.bot or user.id in excluded or user.id in names:
                    continue
                if (
                    guild is not None
                    and guild.chunked
                    and guild.get_member(user.id) is None
                ):
                    continue
                ids.append(user.id)
                names[user.id] = _names_of(user)
        return message, ids, names

    async def entries(self, row, message=None):
        """(mensagem, entradas, ids do Discord, nomes do Campfire repetidos):
        todos os que podem ganhar, cada pessoa uma vez."""
        message, pool, ids, _, duplicates = await self.listing(row, message)
        return message, pool, ids, duplicates

    async def listing(self, row, message=None):
        """Como `entries`, mais {discord_id: [nomes]} para mostrar a lista."""
        message, ids, names = await self.participants(row, message)
        trainers = await self._trainers()
        aliases = {}
        for user_id in ids:
            for name in names.get(user_id, []) + trainers.get(user_id, []):
                aliases.setdefault(giveaways.name_key(name), user_id)
        blocked = set()
        for user_id in {int(row["created_by"]), message.author.id}:
            for name in trainers.get(user_id, []):
                blocked.add(giveaways.name_key(name))
        guild = message.guild
        registrar = guild and guild.get_member(int(row["created_by"]))
        for name in _names_of(message.author) + _names_of(registrar):
            blocked.add(giveaways.name_key(name))
        pool, duplicates = giveaways.pool(
            ids,
            giveaways.entries(row.get("campfire_names")),
            aliases,
            blocked,
        )
        return message, pool, ids, names, duplicates

    async def _twins(self, message, pool, names, taken):
        """Entradas de `pool` que são alguém de `taken` (já ganhou ou foi
        excluído) pela outra identidade, mesmo que tenha tirado a reação."""
        trainers = await self._trainers()
        guild = message.guild

        def keys_of(user_id):
            member = guild and guild.get_member(user_id)
            known = _names_of(member) + names.get(user_id, [])
            return {giveaways.name_key(n) for n in known + trainers.get(user_id, [])}

        return giveaways.other_identities(pool, taken, keys_of)

    # --- review ----------------------------------------------------------

    async def start_review(self, row, reroll=False, replacing=None, message=None):
        """Tira o(s) nome(s) e põe a revisão na moderação. De `open` (o
        sorteio), de publicado (`replacing`: os vencedores a substituir) ou de
        uma revisão (`reroll`, que mantém quem estava a ser substituído).
        Devolve quem saiu, [] sem ninguém, ou None se outro pedido já mudou a
        linha."""
        async with self._lock(row["message_id"]):
            fresh = await self._row(row["message_id"]) or row
            state = (
                "status",
                "awaiting_review",
                "review_message_id",
                "pending_ids",
                "winner_ids",
            )
            if any(fresh.get(k) != row.get(k) for k in state):
                return None
            return await self._start_review(fresh, reroll, replacing, message)

    async def _start_review(self, row, reroll, replacing, message):
        message, pool, ids, names, duplicates = await self.listing(row, message)
        winners = giveaways.winner_ids(row)
        if replacing is None:
            replacing = giveaways.entries(row.get("replacing_ids"))
        exclude = winners + giveaways.entries(row.get("excluded_ids"))
        count = len(replacing) or (1 if winners else int(row.get("winners") or 1))
        avoid = giveaways.entries(row.get("pending_ids")) if reroll else ()
        exclude += await self._twins(message, pool, names, exclude)
        pending = giveaways.pick(pool, count, exclude=exclude, avoid=avoid)
        from_status, from_review = (
            ("drawn", 1 if giveaways.in_review(row) else 0)
            if row["status"] == "drawn"
            else ("open", 0)
        )
        changed = await self.poliswag.db.execute_query_to_database(
            giveaways.REVIEW_SQL,
            params=(
                giveaways.dump(pending),
                giveaways.dump(replacing),
                len(pool),
                int(row["message_id"]),
                from_status,
                from_review,
            ),
        )
        if not changed:
            return None
        old_review = row.get("review_message_id") if from_review else None
        row = {
            **row,
            "status": "drawn",
            "awaiting_review": 1,
            "pending_ids": giveaways.dump(pending),
            "replacing_ids": giveaways.dump(replacing),
            "participants": len(pool),
            "review_message_id": None,
        }
        self._log(
            f"{giveaways.message_link(row)}: {len(pool)} entries "
            f"({len(ids)} discord), drew {pending} for review"
        )
        channel = await self._post_review(row, message, pool, ids, duplicates)
        if channel is not None and old_review:
            await self._retire(channel, old_review, "Substituída por uma nova revisão.")
        return pending

    async def _post_review(self, row, message, pool, ids, duplicates):
        """Põe a revisão na moderação e guarda o id da mensagem. Se o envio
        falhar, o próximo tick volta a tentar (UNSENT_REVIEWS_SQL)."""
        channel = await self._mod_channel()
        if channel is None:
            self._log("no moderation channel for the review", "ERROR")
            return None
        embed = self._review_embed(row, message, pool, ids, duplicates)
        review = await channel.send(
            embed=embed,
            view=self._review_view(row, message.guild),
            allowed_mentions=_NO_PINGS,
        )
        await self.poliswag.db.execute_query_to_database(
            giveaways.REVIEW_MESSAGE_SQL,
            params=(review.id, int(row["message_id"])),
        )
        return channel

    def _review_embed(self, row, message, pool, ids, duplicates, footer=None):
        winners = giveaways.winner_ids(row)
        pending = giveaways.entries(row.get("pending_ids"))
        excluded = giveaways.entries(row.get("excluded_ids"))
        from_campfire = len(pool) - len(ids)
        lines = [
            f"[Anúncio]({giveaways.message_link(row)}) · "
            f"{_plural(len(pool), 'participante', 'participantes')} "
            f"({len(ids)} pela reação {row['emoji']}"
            + (f", {from_campfire} do Campfire" if from_campfire else "")
            + ")"
            + (
                f" · {_plural(len(duplicates), 'nome', 'nomes')} do Campfire "
                "já contava(m) pela reação"
                if duplicates
                else ""
            ),
        ]
        if pending:
            label = "Saiu" if len(pending) == 1 else "Saíram"
            lines.append(f"\n**{label}:** " + ", ".join(map(_describe, pending)))
        else:
            lines.append("\n**Ninguém para sortear** (sem participantes novos).")
        replacing = giveaways.entries(row.get("replacing_ids"))
        if replacing:
            lines.append(
                "A substituir: "
                + ", ".join(map(giveaways.show, replacing))
                + " (sai dos vencedores e fica excluído ao publicar)"
            )
        staying = [w for w in winners if w not in replacing]
        if staying:
            lines.append("Já publicado: " + ", ".join(map(giveaways.show, staying)))
        if excluded:
            lines.append("Excluídos: " + ", ".join(map(giveaways.show, excluded)))
        publisher = (
            "os mods"
            if message.author.bot
            else f"<@{message.author.id}> (quem escreveu o anúncio)"
        )
        lines.append(
            f"\n**Publicar** responde ao anúncio com o vencedor; só {publisher} "
            "pode publicar"
            + (
                ", e a resposta anterior no anúncio é apagada, por isso o canal "
                "não mostra o reroll"
                if winners
                else ""
            )
            + (
                ". **Repetir** tira outros nomes para todos; **Repetir sem…** troca "
                "só quem escolheres e exclui-o (já tem o prémio)"
                if len(pending) > 1
                else ". **Repetir** tira outro nome; **Repetir sem este** também o "
                "exclui (já tem o prémio)"
            )
            + ". Nada é publicado sem um clique."
        )
        title = "🔁 Novo vencedor: confirmar" if winners else "🎟️ Sorteio: confirmar"
        embed = status_embed(title, "\n".join(lines))
        if footer:
            embed.set_footer(text=footer)
        return embed

    @staticmethod
    def _review_view(row, guild):
        message_id = int(row["message_id"])
        pending = giveaways.entries(row.get("pending_ids"))
        shown = giveaways.fingerprint(row.get("pending_ids"))
        view = discord.ui.View(timeout=None)
        for action, label, style in (
            ("publish", "Publicar", discord.ButtonStyle.success),
            ("reroll", "Repetir", discord.ButtonStyle.primary),
            ("exclude", "Repetir sem este", discord.ButtonStyle.secondary),
            ("stop", "Cancelar", discord.ButtonStyle.danger),
        ):
            if action == "exclude" and len(pending) > 1:
                continue
            view.add_item(
                discord.ui.Button(
                    label=label,
                    style=style,
                    custom_id=f"{_PREFIX}:{action}:{message_id}:{shown}",
                    disabled=action == "publish" and not pending,
                )
            )
        if len(pending) > 1:
            view.add_item(
                discord.ui.Select(
                    placeholder="Repetir sem…",
                    custom_id=f"{_PREFIX}:exclude:{message_id}:{shown}",
                    options=[
                        discord.SelectOption(
                            label=_plain_name(entry, guild)[:100],
                            value=str(entry)[:100],
                        )
                        for entry in pending
                    ],
                )
            )
        return view

    async def _retire(self, channel, review_id, footer):
        """Tira os botões de uma revisão que deixou de valer."""
        try:
            old = await channel.fetch_message(int(review_id))
            embed = old.embeds[0] if old.embeds else None
            if embed is not None:
                embed.set_footer(text=footer)
            await old.edit(embed=embed, view=None)
        except discord.HTTPException:
            pass

    @commands.Cog.listener()
    async def on_interaction(self, interaction):
        parts = ((interaction.data or {}).get("custom_id") or "").split(":")
        # Três partes: revisões enviadas antes da marca dos nomes.
        if len(parts) not in (3, 4) or parts[0] != _PREFIX or parts[1] not in _ACTIONS:
            return
        action, message_id = parts[1], int(parts[2])
        await interaction.response.defer()
        shown = parts[3] if len(parts) == 4 else None
        try:
            async with self._lock(message_id):
                await self._handle(interaction, action, message_id, shown)
        except Exception as error:
            self._log(
                f"button {action} on {message_id} failed: "
                f"{type(error).__name__}: {error}",
                "ERROR",
            )
            await self._whisper(interaction, "Algo correu mal; vê o log do Poliswag.")

    async def _whisper(self, interaction, text):
        await interaction.followup.send(text, ephemeral=True)

    def _is_mod(self, user):
        return is_mod(SimpleNamespace(author=user, bot=self.poliswag))

    async def _handle(self, interaction, action, message_id, shown=None):
        db = self.poliswag.db
        row = await self._row(message_id)
        review_id = interaction.message.id
        if (
            row is None
            or not giveaways.in_review(row)
            or int(row.get("review_message_id") or 0) != review_id
        ):
            await interaction.message.edit(view=None)
            await self._whisper(interaction, "Esta revisão já não está ativa.")
            return
        user = interaction.user
        if action == "stop" and self._is_mod(user):
            # Antes de ler o anúncio: também se cancela depois de apagado.
            await self._stop(interaction, row)
            return
        message = await self._message(row)
        author_id = message.author.id
        if action == "publish":
            allowed = self._is_mod(user) if message.author.bot else user.id == author_id
            if not allowed:
                await self._whisper(
                    interaction,
                    f"Só <@{author_id}>, que escreveu o anúncio, pode publicar.",
                )
                return
        elif not (self._is_mod(user) or user.id == author_id):
            await self._whisper(interaction, "Só os mods mexem neste sorteio.")
            return

        if action == "stop":
            await self._stop(interaction, row)
            return
        pending = giveaways.entries(row.get("pending_ids"))
        winners = giveaways.winner_ids(row)

        if shown and shown != giveaways.fingerprint(row.get("pending_ids")):
            # A mensagem ficou para trás (a edição falhou): nada se faz sobre
            # nomes que o mod não viu.
            message, pool, ids, duplicates = await self.entries(row, message)
            await interaction.message.edit(
                embed=self._review_embed(row, message, pool, ids, duplicates),
                view=self._review_view(row, message.guild),
            )
            await self._whisper(
                interaction,
                "Esta mensagem estava desatualizada. Já a atualizei: confirma os "
                "nomes e carrega outra vez.",
            )
            return

        if action == "publish":
            if not pending:
                await self._whisper(interaction, "Não há ninguém para publicar.")
                return
            replacing = giveaways.entries(row.get("replacing_ids"))
            current = [w for w in winners if w not in replacing] + pending
            excluded = giveaways.entries(row.get("excluded_ids"))
            excluded += [r for r in replacing if r not in excluded]
            done = await db.execute_query_to_database(
                giveaways.PUBLISH_SQL,
                params=(
                    giveaways.dump(current),
                    giveaways.dump(excluded),
                    message_id,
                    review_id,
                    row["pending_ids"],
                ),
            )
            if not done:
                await self._whisper(interaction, "Esta revisão acabou de mudar.")
                return
            try:
                reply = await self._announce(
                    message, row, current, pending, int(row.get("participants") or 0)
                )
            except Exception:
                # Nada saiu: volta à revisão, e Publicar pode ser usado outra vez.
                await db.execute_query_to_database(
                    giveaways.UNPUBLISH_SQL,
                    params=(
                        row["winner_ids"],
                        row["excluded_ids"],
                        row["pending_ids"],
                        row.get("replacing_ids"),
                        message_id,
                        review_id,
                    ),
                )
                raise
            self._log(
                f"{user} published {pending} on {giveaways.message_link(row)}"
                + (f" replacing {replacing}" if replacing else "")
            )
            await self._replace_reply(message, row, reply)
            await self._close(interaction, f"✅ Publicado por {user.display_name}.")
            return

        # reroll / exclude
        leaving = pending
        if action == "exclude" and len(pending) > 1:
            chosen = (interaction.data or {}).get("values") or []
            leaving = [p for p in pending if str(p)[:100] in chosen]
            if not leaving:
                # Uma revisão de antes da lista: o botão antigo tirava todos.
                await interaction.message.edit(
                    view=self._review_view(row, message.guild)
                )
                await self._whisper(interaction, "Escolhe na lista quem sai.")
                return
        staying = [p for p in pending if p not in leaving]
        message, pool, ids, names, duplicates = await self.listing(row, message)
        excluded = giveaways.entries(row.get("excluded_ids"))
        if action == "exclude":
            excluded = excluded + [p for p in leaving if p not in excluded]
        replacing = giveaways.entries(row.get("replacing_ids"))
        wanted = (len(replacing) or 1) if winners else int(row.get("winners") or 1)
        taken = winners + excluded + staying
        taken += await self._twins(message, pool, names, taken)
        new = staying + giveaways.pick(
            pool, max(wanted - len(staying), 0), exclude=taken, avoid=leaving
        )
        if action == "reroll" and set(new) == set(pending):
            await self._whisper(interaction, "Não há mais ninguém para tirar.")
            return
        done = await db.execute_query_to_database(
            giveaways.REROLL_SQL,
            params=(
                giveaways.dump(new),
                giveaways.dump(excluded),
                len(pool),
                message_id,
                review_id,
                row["pending_ids"],
            ),
        )
        if not done:
            await self._whisper(interaction, "Esta revisão acabou de mudar.")
            return
        self._log(
            f"{user} {action} on {giveaways.message_link(row)}: {pending} -> {new}"
        )
        row = {
            **row,
            "pending_ids": giveaways.dump(new),
            "excluded_ids": giveaways.dump(excluded),
        }
        gone = ", ".join(_plain_name(p, message.guild) for p in leaving)
        footer = (
            f"🚫 {user.display_name} excluiu {gone} e repetiu."
            if action == "exclude"
            else f"🔁 Repetido por {user.display_name}."
        )
        await interaction.message.edit(
            embed=self._review_embed(row, message, pool, ids, duplicates, footer),
            view=self._review_view(row, message.guild),
        )

    async def _stop(self, interaction, row):
        user = interaction.user
        if not await self.poliswag.db.execute_query_to_database(
            giveaways.STOP_SQL,
            params=(int(row["message_id"]), interaction.message.id),
        ):
            await self._whisper(interaction, "Esta revisão acabou de mudar.")
            return
        self._log(f"{user} stopped {giveaways.message_link(row)}")
        note = (
            "volta ao vencedor já publicado"
            if giveaways.winner_ids(row)
            else "ninguém foi sorteado"
        )
        await self._close(interaction, f"🚫 Cancelado por {user.display_name}: {note}.")

    async def _close(self, interaction, footer):
        embeds = interaction.message.embeds
        embed = embeds[0] if embeds else None
        if embed is not None:
            embed.set_footer(text=footer)
        await interaction.message.edit(embed=embed, view=None)

    async def _announce(self, message, row, current, new, total):
        """Responde ao anúncio com os vencedores atuais, pingando só os novos."""
        pings = " ".join(f"<@{w}>" for w in new if isinstance(w, int))
        return await message.reply(
            content=f"🎉 {pings}" if pings else None,
            embed=self._announcement_embed(message, row, current, total),
            allowed_mentions=discord.AllowedMentions(
                users=True, everyone=False, roles=False, replied_user=False
            ),
        )

    @staticmethod
    def _announcement_embed(message, row, current, total):
        mentions = ", ".join(giveaways.show(w) for w in current)
        giver = int(row["created_by"]) if message.author.bot else message.author.id
        return status_embed(
            "🎉 Sorteio terminado!",
            f"Parabéns {mentions}! "
            f"{'Ganhaste' if len(current) == 1 else 'Ganharam'} o sorteio "
            f"({_plural(total, 'participante', 'participantes')}).\n"
            f"{'Vais' if len(current) == 1 else 'Vão'} receber o prémio de "
            f"<@{giver}>.",
        )

    async def _replace_reply(self, message, row, reply):
        """Só há uma resposta pública: apaga a anterior (se houver) quando a
        nova já saiu. Um reroll fica assim igual a um primeiro sorteio para
        quem está no canal."""
        old_reply = row.get("announcement_reply_id")
        if old_reply:
            try:
                old = await message.channel.fetch_message(int(old_reply))
                await old.delete()
            except discord.HTTPException as error:
                self._log(f"old winner reply {old_reply} not deleted: {error}", "ERROR")
        await self.poliswag.db.execute_query_to_database(
            giveaways.REPLY_SQL, params=(reply.id, int(row["message_id"]))
        )

    # --- commands --------------------------------------------------------

    async def _target(
        self, ctx, text, wanted, latest=False, quiet=False, any_link=False
    ):
        """A linha visada: link no texto, a mensagem a que se responde, ou o
        único sorteio ativo. `wanted(row)` diz que linhas servem; com
        `latest`, entre várias fica a mais recente. Um link que não é de um
        sorteio não passa ao "único", salvo com `any_link` (o link das
        capturas do Campfire)."""
        links = giveaways.parse_links(text)
        reference = getattr(ctx.message, "reference", None)
        candidates = [m for _, m in links]
        if reference and reference.message_id:
            candidates.append(reference.message_id)
        db = self.poliswag.db
        for message_id in candidates:
            rows = await db.get_data_from_database(
                giveaways.SELECT_SQL, params=(int(message_id),)
            )
            if rows:
                if wanted(rows[0]):
                    return rows[0]
                if not quiet:
                    await ctx.send(
                        embed=status_embed("❌ Este sorteio não serve aqui", _USAGE)
                    )
                return None
        rows = [
            r
            for r in await db.get_data_from_database(giveaways.RECENT_SQL) or []
            if wanted(r) and (any_link or not links)
        ]
        if len(rows) == 1 or (rows and latest):
            return rows[0]
        if not quiet:
            await ctx.send(
                embed=status_embed(
                    "❓ Qual sorteio?" if rows else "❌ Sorteio não encontrado",
                    "Indica o link da mensagem ou responde ao anúncio.\n\n" + _USAGE,
                )
            )
        return None

    @commands.group(
        name="sorteio",
        invoke_without_command=True,
        brief="Sorteio por reação num anúncio",
        help=_USAGE,
    )
    async def sorteio(self, ctx, *, texto: str = ""):
        parsed = giveaways.parse_link(texto)
        reference = getattr(ctx.message, "reference", None)
        if not parsed and not (reference and reference.message_id):
            await self._list(ctx)
            return
        if parsed:
            channel_id, message_id = parsed
        else:
            channel_id, message_id = reference.channel_id, reference.message_id
        try:
            channel = await self._channel(channel_id)
            message = await channel.fetch_message(message_id)
        except discord.HTTPException:
            await ctx.send(
                embed=status_embed(
                    "❌ Não encontrei a mensagem",
                    "Confirma o link e se o Poliswag consegue ver esse canal.",
                )
            )
            return
        async with self._lock(message.id):
            await self._register(ctx, message, texto)

    async def _register(self, ctx, message, texto):
        known = await self._row(message.id)
        if known and giveaways.winner_ids(known):
            # Registar outra vez apagaria o vencedor publicado.
            await ctx.send(
                embed=status_embed(
                    "❌ Este sorteio já tem vencedor",
                    "Para tirar outro nome usa `!sorteio reroll`.",
                )
            )
            return
        if known and giveaways.in_review(known):
            # Registar outra vez apagaria as exclusões e sorteava de novo.
            await ctx.send(
                embed=status_embed(
                    "❌ Este sorteio já está em revisão",
                    "Decide na mensagem da moderação (Publicar, Repetir, Repetir "
                    "sem este) ou usa `!sorteio cancelar`.",
                )
            )
            return
        rest = giveaways._LINK.sub("", texto)
        draw_at = giveaways.parse_draw_at(rest) or giveaways.parse_draw_at(
            message.content
        )
        emoji = giveaways.find_emoji(rest) or giveaways.find_emoji(message.content)
        numbers = [w for w in rest.split() if w.isdigit() and len(w) <= 2]
        winners = max(1, min(_MAX_WINNERS, int(numbers[0]) if numbers else 1))
        if draw_at is None or emoji is None:
            missing = " e ".join(
                x
                for x, ok in (("a hora (`<t:…>`)", draw_at), ("o emoji", emoji))
                if ok is None
            )
            await ctx.send(
                embed=status_embed(
                    "❌ Falta informação",
                    f"Não encontrei {missing} no anúncio. Indica-os no comando.\n\n"
                    + _USAGE,
                )
            )
            return
        await self.poliswag.db.execute_query_to_database(
            giveaways.INSERT_SQL,
            params=(
                message.id,
                message.channel.id,
                message.guild.id if message.guild else 0,
                emoji,
                draw_at,
                winners,
                ctx.author.id,
            ),
        )
        reacted = True
        try:
            await message.add_reaction(emoji)
        except discord.HTTPException:
            reacted = False
        self._log(
            f"{ctx.author} registered {message.jump_url} emoji {emoji} at {draw_at}"
        )
        when = giveaways.unix(draw_at)
        publisher = "os mods" if message.author.bot else f"<@{message.author.id}>"
        await ctx.send(
            embed=status_embed(
                "🎟️ Sorteio registado",
                f"[Anúncio]({message.jump_url}) · entra quem reagir com {emoji}.\n"
                f"Sorteio: <t:{when}:F> (<t:{when}:R>) · "
                f"{_plural(winners, 'vencedor', 'vencedores')}.\n"
                + (
                    "⚠️ Essa hora já passou: o sorteio é feito no próximo minuto. "
                    "Se não for o que queres, usa `!sorteio cancelar`.\n"
                    if draw_at <= datetime.now(timezone.utc).replace(tzinfo=None)
                    else ""
                )
                + (
                    "Já reagi com o emoji, por isso entrar é um clique."
                    if reacted
                    else "Não consegui reagir com o emoji (o bot não o tem?)."
                )
                + "\nNão entram bots, nem tu, nem quem escreveu o anúncio.\n"
                "Quem esteve no Campfire: `!sorteio campfire` com as capturas.\n"
                "O resultado vem para a moderação; nada é anunciado sem "
                f"{publisher} carregar em Publicar.",
            ),
            allowed_mentions=_NO_PINGS,
        )

    async def _list(self, ctx):
        rows = await self.poliswag.db.get_data_from_database(giveaways.RECENT_SQL)
        if not rows:
            await ctx.send(embed=status_embed("🎟️ Sem sorteios ativos", _USAGE))
            return
        lines = [
            f"[Anúncio]({giveaways.message_link(r)}) · {r['emoji']} · {_state(r)}"
            for r in rows
        ]
        await ctx.send(
            embed=status_embed("🎟️ Sorteios", "\n".join(lines) + "\n\n" + _USAGE),
            allowed_mentions=_NO_PINGS,
        )

    @sorteio.command(name="estado", brief="Quantos participantes tem o sorteio")
    async def estado(self, ctx, *, texto: str = ""):
        row = await self._target(
            ctx, texto, lambda r: r["status"] in ("open", "drawn"), latest=True
        )
        if row is None:
            return
        _, pool, ids, duplicates = await self.entries(row)
        lines = [
            f"[Anúncio]({giveaways.message_link(row)}) · {row['emoji']}",
            f"**{len(pool)}** {'participante' if len(pool) == 1 else 'participantes'}"
            f" neste momento: {len(ids)} pela reação, {len(pool) - len(ids)} do "
            "Campfire"
            + (
                f" ({len(duplicates)} do Campfire também reagiram)"
                if duplicates
                else ""
            )
            + ".",
            _state(row),
        ]
        await ctx.send(
            embed=status_embed("🎟️ Estado do sorteio", "\n".join(lines)),
            allowed_mentions=_NO_PINGS,
        )

    @sorteio.command(name="lista", brief="Todos os nomes que entram no sorteio")
    async def lista(self, ctx, *, texto: str = ""):
        row = await self._target(
            ctx, texto, lambda r: r["status"] in ("open", "drawn"), latest=True
        )
        if row is None:
            return
        message, pool, ids, names, duplicates = await self.listing(row)
        excluded = giveaways.winner_ids(row) + giveaways.entries(
            row.get("excluded_ids")
        )
        excluded += await self._twins(message, pool, names, excluded)
        lines = []
        for number, entry in enumerate(pool, 1):
            label = (
                f"{(names.get(entry) or [str(entry)])[0]} (Discord)"
                if isinstance(entry, int)
                else f"{entry} (Campfire)"
            )
            if entry in excluded:
                label += " · já ganhou ou foi excluído"
            lines.append(f"{number}. {label}")
        head = (
            f"[Anúncio]({giveaways.message_link(row)}) · **{len(pool)}** "
            f"{'participante' if len(pool) == 1 else 'participantes'}: {len(ids)} "
            f"pela reação {row['emoji']}, {len(pool) - len(ids)} só do Campfire"
            + (
                f" ({len(duplicates)} do Campfire também reagiram e contam uma vez)"
                if duplicates
                else ""
            )
            + "."
        )
        listing = "\n".join(lines) or "Ninguém, por agora."
        shown = discord.utils.escape_markdown(listing)
        if len(head) + len(shown) + 2 <= 4000:
            await ctx.send(
                embed=status_embed("📋 Participantes", head + "\n\n" + shown),
                allowed_mentions=_NO_PINGS,
            )
        else:
            await ctx.send(
                embed=status_embed("📋 Participantes", head + "\n\nLista em anexo."),
                file=discord.File(io.BytesIO(listing.encode()), "participantes.txt"),
                allowed_mentions=_NO_PINGS,
            )

    @sorteio.command(name="sortear", brief="Sorteia já, sem esperar pela hora")
    async def sortear(self, ctx, *, texto: str = ""):
        row = await self._target(ctx, texto, lambda r: r["status"] == "open")
        if row is None:
            return
        drawn = await self.start_review(row)
        if drawn is None:
            await ctx.send(embed=status_embed("ℹ️ Este sorteio já foi feito"))
        else:
            await ctx.send(
                embed=status_embed(
                    "✅ Sorteio feito", "O resultado está na moderação, por publicar."
                )
            )

    @sorteio.command(
        name="reroll",
        aliases=["repetir"],
        brief="Tira um novo vencedor e manda-o para revisão",
    )
    async def reroll(self, ctx, *, texto: str = ""):
        """Depois de publicado: substitui um vencedor (o único, ou o indicado
        com @menção ou nome do Campfire) por outro nome, em nova revisão."""
        row = await self._target(
            ctx, texto, lambda r: r["status"] == "drawn", latest=True
        )
        if row is None:
            return
        if giveaways.announce_pending(row):
            await ctx.send(
                embed=status_embed(
                    "⏳ O vencedor ainda está por anunciar",
                    "Tenta outra vez daqui a um minuto.",
                )
            )
            return
        replacing = None
        if not giveaways.in_review(row):
            replacing = _who_to_replace(ctx, texto, giveaways.winner_ids(row))
            if replacing is None:
                won = ", ".join(map(giveaways.show, giveaways.winner_ids(row)))
                await ctx.send(
                    embed=status_embed(
                        "❓ Quem substituir?",
                        f"Este sorteio tem vários vencedores ({won}). Indica qual: "
                        "`!sorteio reroll <link> @pessoa` (ou o nome do Campfire).",
                    ),
                    allowed_mentions=_NO_PINGS,
                )
                return
        drawn = await self.start_review(
            row, reroll=giveaways.in_review(row), replacing=replacing
        )
        if drawn is None:
            await ctx.send(embed=status_embed("ℹ️ O sorteio mudou entretanto"))
        elif not drawn:
            await ctx.send(
                embed=status_embed(
                    "ℹ️ Sem novo vencedor",
                    "Já não há participantes que não tenham ganho ou sido "
                    "excluídos. A revisão está na moderação.",
                )
            )
        else:
            await ctx.send(
                embed=status_embed(
                    "✅ Novo vencedor tirado",
                    "Está na moderação, por publicar. Ao publicar, a resposta "
                    "antiga no anúncio é apagada e fica só a nova.",
                )
            )

    @sorteio.command(name="cancelar", brief="Cancela um sorteio aberto ou em revisão")
    async def cancelar(self, ctx, *, texto: str = ""):
        row = await self._target(
            ctx,
            texto,
            lambda r: r["status"] == "open" or giveaways.in_review(r),
        )
        if row is None:
            return
        async with self._lock(row["message_id"]):
            row = await self._row(row["message_id"]) or row
            done = 0
            if row["status"] == "open":
                done = await self.poliswag.db.execute_query_to_database(
                    giveaways.CANCEL_SQL, params=(int(row["message_id"]),)
                )
            elif giveaways.in_review(row):
                done = await self.poliswag.db.execute_query_to_database(
                    giveaways.STOP_SQL,
                    params=(int(row["message_id"]), row.get("review_message_id")),
                )
        if not done:
            await ctx.send(
                embed=status_embed(
                    "ℹ️ O sorteio mudou entretanto",
                    "Não cancelei nada. Vê o estado com `!sorteio`.",
                )
            )
            return
        if row["status"] != "open":
            channel = await self._mod_channel()
            if channel is not None and row.get("review_message_id"):
                await self._retire(
                    channel,
                    row["review_message_id"],
                    f"🚫 Cancelado por {ctx.author.display_name}.",
                )
        self._log(f"{ctx.author} cancelled {giveaways.message_link(row)}")
        await ctx.send(
            embed=status_embed(
                "🚫 Sorteio cancelado",
                (
                    "Volta ao vencedor já publicado."
                    if giveaways.winner_ids(row)
                    else "Ninguém vai ser sorteado."
                ),
            )
        )

    @sorteio.command(name="campfire", brief="Junta os nomes do Campfire ao sorteio")
    async def campfire_names(self, ctx, *, texto: str = ""):
        db = self.poliswag.db
        row = await self._target(
            ctx,
            texto,
            lambda r: r["status"] == "open" or giveaways.in_review(r),
            quiet=True,
            any_link=True,
        )
        if texto.strip().lower().startswith("limpar"):
            if row is None:
                await ctx.send(embed=status_embed("❌ Sorteio não encontrado", _USAGE))
                return
            async with self._lock(row["message_id"]):
                await db.execute_query_to_database(
                    giveaways.CAMPFIRE_SQL, params=(None, int(row["message_id"]))
                )
            await ctx.send(embed=status_embed("🧹 Nomes do Campfire retirados"))
            return
        images, problems = await self._images(ctx, texto, row)
        if not images:
            await ctx.send(
                embed=status_embed(
                    "❌ Sem capturas",
                    "\n".join(problems)
                    or "Anexa as capturas do Campfire ao comando, responde à "
                    "mensagem que as tem, ou junta o link dela.",
                )
            )
            return
        try:
            async with ctx.typing():
                read = await campfire.read_names(images)
        except campfire.CampfireError as error:
            self._log(f"campfire read failed: {error}", "ERROR")
            await ctx.send(
                embed=status_embed("❌ Não consegui ler as capturas", str(error))
            )
            return
        new = giveaways.merge_names(read)
        lines = [
            f"Li **{len(new)}** {'conta' if len(new) == 1 else 'contas'} em "
            f"{_plural(len(images), 'captura', 'capturas')}"
            + (f" ({len(read) - len(new)} repetidas)" if len(read) > len(new) else "")
            + "."
        ]
        lines += problems
        names = new
        closed = False
        if row is not None:
            # A leitura demora: outra leva, o sorteio ou um cancelamento podem
            # ter mudado a linha entretanto.
            async with self._lock(row["message_id"]):
                row = await self._row(row["message_id"]) or row
                if row["status"] == "open" or giveaways.in_review(row):
                    before = giveaways.entries(row.get("campfire_names"))
                    names = giveaways.merge_names(before, new)
                    await db.execute_query_to_database(
                        giveaways.CAMPFIRE_SQL,
                        params=(giveaways.dump(names), int(row["message_id"])),
                    )
                    row = {**row, "campfire_names": giveaways.dump(names)}
                else:
                    row, closed = None, True
        if row is not None:
            _, pool, ids, duplicates = await self.entries(row)
            lines.append(
                f"[Sorteio]({giveaways.message_link(row)}): "
                f"{len(names)} do Campfire"
                + (f" ({len(names) - len(before)} novos)" if before else "")
                + f", {len(ids)} pela reação"
                + (f", {len(duplicates)} nos dois" if duplicates else "")
                + f" → **{_plural(len(pool), 'participante', 'participantes')}**."
            )
            if giveaways.in_review(row):
                lines.append(
                    "Já está em revisão: usa Repetir (ou `!sorteio reroll`) para "
                    "sortear com estes nomes."
                )
            self._log(
                f"{ctx.author} added {len(new)} campfire names to "
                f"{giveaways.message_link(row)} ({len(names)} in all)"
            )
        elif closed:
            lines.append(
                "O sorteio foi publicado ou cancelado entretanto: estes nomes não "
                "entraram."
            )
        else:
            lines.append(
                "Não encontrei um sorteio ativo para os juntar (indica o link do "
                "anúncio): esta lista não ficou guardada."
            )
        listing = "\n".join(f"{i}. {n}" for i, n in enumerate(names, 1))
        shown = discord.utils.escape_markdown(listing)
        body = "\n".join(lines)
        if len(body) + len(shown) + 2 <= 4000:
            await ctx.send(
                embed=status_embed("🔥 Campfire", body + "\n\n" + shown),
                allowed_mentions=_NO_PINGS,
            )
        else:
            await ctx.send(
                embed=status_embed(
                    "🔥 Campfire", body + "\n\nLista completa em anexo."
                ),
                file=discord.File(io.BytesIO(listing.encode()), "campfire.txt"),
                allowed_mentions=_NO_PINGS,
            )

    async def _images(self, ctx, texto, row):
        """As capturas: anexos do comando, da mensagem a que responde e das
        mensagens nos links (menos a do próprio sorteio)."""
        sources = [ctx.message]
        reference = getattr(ctx.message, "reference", None)
        skip = {int(row["message_id"])} if row else set()
        wanted = []
        if reference and reference.message_id and reference.message_id not in skip:
            wanted.append((reference.channel_id, reference.message_id))
        wanted += [(c, m) for c, m in giveaways.parse_links(texto) if m not in skip]
        problems = []
        for channel_id, message_id in wanted:
            try:
                channel = await self._channel(channel_id)
                sources.append(await channel.fetch_message(message_id))
            except discord.HTTPException:
                problems.append(f"Não consegui abrir a mensagem {message_id}.")
        images = []
        for source in sources:
            for attachment in getattr(source, "attachments", []) or []:
                media_type = _media_type(attachment)
                if media_type is None:
                    continue
                if attachment.size > campfire.MAX_IMAGE_BYTES:
                    problems.append(f"{attachment.filename} passa dos 5 MB.")
                    continue
                if len(images) >= campfire.MAX_IMAGES:
                    problems.append(
                        f"Só leio {campfire.MAX_IMAGES} capturas de cada vez."
                    )
                    break
                images.append((await attachment.read(), media_type))
        return images, problems


def _names_of(user):
    """Os nomes por que alguém aparece no Discord (alcunha, nome global e de
    utilizador), sem repetições."""
    names = [
        getattr(user, "nick", None),
        getattr(user, "global_name", None),
        getattr(user, "display_name", None),
        getattr(user, "name", None),
    ]
    return list(dict.fromkeys(n for n in names if isinstance(n, str) and n))


def _who_to_replace(ctx, texto, winners):
    """Os vencedores publicados que um reroll substitui: o único que há, ou os
    indicados por @menção ou nome do Campfire. None quando não se sabe."""
    if not winners:
        return []
    mentioned = [u.id for u in getattr(ctx.message, "mentions", []) or []]
    words = giveaways._LINK.sub("", texto or "").casefold()
    named = []
    # O nome mais comprido primeiro, e sai do texto: "Mariana" não é também "Ana".
    for name in sorted((w for w in winners if isinstance(w, str)), key=len)[::-1]:
        # O nome inteiro (com ou sem espaços), não um pedaço de outra palavra.
        letters = r"\s*".join(map(re.escape, giveaways.name_key(name)))
        words, found = re.subn(rf"(?<!\w){letters}(?!\w)", " ", words, count=1)
        if found:
            named.append(name)
    chosen = [w for w in winners if w in mentioned or w in named]
    if chosen:
        return chosen
    return list(winners) if len(winners) == 1 else None


def _media_type(attachment):
    media_type = (attachment.content_type or "").split(";")[0].strip().lower()
    if media_type in campfire.MEDIA_TYPES:
        return media_type
    guessed = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".webp": "image/webp",
    }.get(Path(attachment.filename or "").suffix.lower())
    return guessed


def _plain_name(entry, guild):
    """Um participante sem menção nem markdown: opções de lista e rodapés."""
    member = guild and isinstance(entry, int) and guild.get_member(entry)
    return member.display_name if member else str(entry)


def _describe(entry):
    if isinstance(entry, int):
        return f"<@{entry}> (`{entry}`)"
    return giveaways.show(entry) + " · não está no Discord, contacta-o no jogo"


def _state(row):
    if row["status"] == "open":
        when = giveaways.unix(row["draw_at"])
        return f"sorteio <t:{when}:R>"
    if giveaways.in_review(row):
        pending = giveaways.entries(row.get("pending_ids"))
        return "em revisão na moderação: " + (
            ", ".join(map(giveaways.show, pending)) or "ninguém"
        )
    won = giveaways.winner_ids(row)
    return "publicado: " + (", ".join(map(giveaways.show, won)) or "ninguém")


async def setup(poliswag):
    await poliswag.add_cog(Giveaways(poliswag))
