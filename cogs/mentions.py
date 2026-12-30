"""Mentions: private owner requests, bounded public community replies."""

import asyncio
import io
import re
from collections import defaultdict

import aiohttp
import discord
from discord.ext import commands, tasks

from modules import reply_images, scan_areas
from modules.ai_budget import LIMIT_REPLY, DailyRuns
from modules.config import Config
from modules.conversation_model import (
    AGENT_INSTRUCTIONS,
    ConversationModel,
    agent_instructions,
    clean_history,
    public_prompt,
)
from modules.hermiswag_client import HermiswagClient
from modules.hermiswag_followup import (
    FOLLOWUP_FORMAT,
    FOLLOWUP_RULES,
    STAFF_UNPROMPTED_RULES,
    STAFF_WINDOW,
    ActiveChannels,
    followup_reply,
    new_since_poliswag,
)
from modules.hermiswag_learning import (
    FIRST_RUN,
    LEARN_INSTRUCTIONS,
    MAX_PER_CHANNEL,
    LearningState,
    batches,
    learnable,
)
from modules.hermiswag_proactive import (
    FORMAT_REMINDER,
    PER_CHANNEL,
    PROACTIVE_RULES,
    ProactiveState,
    candidates,
    confirmed_reply,
    record_answer,
    utcnow,
)
from modules.http_client import get_session
from modules.mention_rules import (
    directed_mention,
    named_in_staff_channel,
    replied_bot_message,
    says_the_name,
)
from modules.permissions import is_owner
from modules.pokemon_sprites import LARGE_SPRITE_BASE, pokemon_sprite_url
from modules.public_conversation import (
    MentionLimiter,
    PublicConversation,
    normalized,
    safe_reply,
)
from modules.public_dumps import PublicDumps, dump_request
from modules.public_map_context import PublicMapContext
from modules.utility import FailureStreak, describe_error

_GREETING = "diz"
# The one-minute loops fail on every pass while Discord is unreachable: each
# failure is a WARNING, and the tenth in a row is the one ERROR of the outage.
LOOP_ERROR_AFTER = 10


def _reserved(name):
    """The owner's name and Poliswag's own: only their Discord IDs carry them."""
    letters = re.sub(r"[\W_]", "", normalized(name))
    return "faynn" in letters or "poliswag" in letters


def speaker_name(user):
    """Who said it, as the model should read it: the owner is always faynn,
    and nobody else is, whatever their nickname says."""
    if Config.MY_ID and getattr(user, "id", None) == Config.MY_ID:
        return "faynn"
    for name in (getattr(user, "display_name", None), getattr(user, "name", None)):
        if isinstance(name, str) and name and not _reserved(name):
            return name
    return "alguém"


def named_mentions(text, message):
    """Turn member tags into names so the public model knows who is meant.

    The owner is always called faynn (never his account or real name); other
    tagged members become their public display name.
    """
    names = {Config.MY_ID: "faynn"} if Config.MY_ID > 0 else {}
    for member in getattr(message, "mentions", None) or ():
        if member.id not in names and not member.bot:
            name = speaker_name(member)
            name = re.sub(r"[<>@`*_~|]", "", name).strip()[:32]
            if name:
                names[member.id] = name

    def name_for(match):
        return names.get(int(match.group(1)), match.group(0))

    return re.sub(r"<@!?(\d+)>", name_for, text)


class Mentions(commands.Cog):
    def __init__(self, poliswag):
        self.poliswag = poliswag
        quest_search = poliswag.quest_search
        # Pass only the query interface and a copy of public species names.
        pokemon_names = dict(getattr(quest_search, "pokemon_name_map", {}) or {})
        self.pokemon_names = pokemon_names
        self.hermiswag = HermiswagClient(
            Config.HERMISWAG_API_URL, Config.HERMISWAG_API_KEY
        )
        self.learning = LearningState(Config.HERMISWAG_LEARNING_STATE)
        self.proactive_state = ProactiveState(Config.HERMISWAG_PROACTIVE_STATE)
        self.active = ActiveChannels()
        self.followup_handled = set()
        self.streaks = defaultdict(lambda: FailureStreak(LOOP_ERROR_AFTER))
        self.public = PublicConversation(
            poliswag.db,
            poliswag.scanner_db,
            ConversationModel(Config.AGENT_JOBS_DIR, self.hermiswag),
            PublicMapContext(poliswag.scanner_db, pokemon_names),
        )
        self.dumps = PublicDumps(poliswag.scanner_db, self.public.map_context)
        self.limiter = MentionLimiter()
        self.runs = DailyRuns(poliswag.utility.log_to_file)

    async def handle(self, ctx):
        message = ctx.message
        user = self.poliswag.user
        if user is None or message.author.bot or message.webhook_id is not None:
            return False
        pattern = rf"<@!?{user.id}>"
        replied = None
        directed = directed_mention(message.content, user.id)
        if not directed:
            replied = replied_bot_message(message, user.id)
            if (
                replied is None
                and not named_in_staff_channel(message)
                and not self.staff_partner_turn(message)
            ):
                return False
        text = re.sub(pattern, "", message.content).strip()
        if ctx.guild is None and is_owner(ctx):
            # The owner's private conversation. The Claude/Codex job queue
            # that also answered here went on 2026-11-11.
            hermes = self.poliswag.get_cog("Hermes")
            if not text:
                await self.respond(ctx, _GREETING)
            elif hermes is None:
                await self.respond(
                    ctx, "Estou aqui, mas não consigo iniciar o pedido agora."
                )
            else:
                await hermes.handle(ctx, text)
            return True
        # Never permit conversational DMs, webhooks, or a forged author identity.
        if ctx.guild is None:
            return True
        if (
            not isinstance(ctx.author, discord.Member)
            or ctx.author.guild.id != ctx.guild.id
        ):
            return True
        # Named or replied to in moderação, not tagged. That path has its own
        # limits (staff_allowed), so it must not use up the tags' cooldown.
        untagged_staff = ctx.channel.id == Config.MOD_CHANNEL_ID and not directed
        if not untagged_staff and not self.limiter.allow(ctx.guild.id, ctx.author.id):
            return True
        text = named_mentions(text, message)
        try:
            await scan_areas.ensure()
        except Exception:
            pass
        # The team's own talk asks nobody for a list; a tag, a reply or the
        # name does.
        asked = directed or replied is not None or says_the_name(message.content)
        dump = dump_request(text) if asked else None
        if dump is not None:
            await self.send_dump(ctx, *dump)
            return True
        # Every channel keeps its conversation (owner, 2026-11-09): one
        # Hermiswag session per channel per day plus the channel's recent
        # messages, so a follow-up never needs the whole context again.
        session = HermiswagClient.conversation(ctx.channel.id)
        history = await self.channel_history(ctx) or []
        if replied is not None and not any(
            item["text"] == replied.content.strip() for item in history
        ):
            # A reply to an older Poliswag answer: that answer is the context.
            history.insert(0, {"author": "Poliswag", "text": replied.content[:300]})
        history = history or None
        other_channels = await self.referenced_channels(ctx)
        if untagged_staff:
            # Poliswag answers only what it judges a question for it (owner,
            # 2026-11-13).
            await self.staff_unprompted(ctx, text, history)
            return True
        if text and not self.runs.take(owner=is_owner(ctx)):
            await self.respond(ctx, LIMIT_REPLY)
            return True
        images = []
        try:
            # Map data (5 s) plus the model wait (PUBLIC_WAIT_SECONDS) and a margin.
            reply = await asyncio.wait_for(
                self.public.reply(
                    text,
                    session=session,
                    history=history,
                    learn=ctx.channel.id in Config.HERMISWAG_LEARN_CHANNELS,
                    staff=ctx.channel.id == Config.MOD_CHANNEL_ID,
                    author=speaker_name(ctx.author),
                    images=images,
                    other_channels=other_channels,
                ),
                timeout=65,
            )
        except Exception:
            # Neither prompt text nor exception details are logged or published.
            reply = self.public.unavailable()
            images = []
        await self.respond(ctx, reply, image=images[0] if images else None)
        self.active.spoke(ctx.channel.id, invited=True, partner=ctx.author.id)
        return True

    def staff_partner_turn(self, message):
        """In moderação, while Poliswag is in the conversation (it spoke in
        the last STAFF_WINDOW), anyone's message goes straight to its gate,
        without the follow-up pass's wait (owner, 2026-11-15: a reply from
        JMBoy to what it told Rekrad counts too)."""
        channel_id = getattr(message.channel, "id", None)
        return (
            channel_id == Config.MOD_CHANNEL_ID
            and not message.author.bot
            and not (message.content or "").lstrip().startswith("!")
            and self.active.in_conversation(channel_id, STAFF_WINDOW)
        )

    async def staff_unprompted(self, ctx, text, history):
        # The follow-up pass must not weigh this message a second time.
        self.followup_handled.add(ctx.message.id)
        if not self.active.staff_allowed(ctx.channel.id):
            return
        if not self.runs.take(owner=is_owner(ctx)):
            return
        payload = {
            "text": text[:2000],
            "author": speaker_name(ctx.author),
            "snapshot": None,
            "facts": None,
            "recent_channel_messages": clean_history(history or []),
        }
        try:
            raw = await asyncio.wait_for(
                self.hermiswag.ask(
                    HermiswagClient.conversation(ctx.channel.id),
                    agent_instructions(False, True) + "\n\n" + STAFF_UNPROMPTED_RULES,
                    public_prompt("greeting", payload) + "\n\n" + FOLLOWUP_FORMAT,
                ),
                timeout=65,
            )
        except Exception:
            return
        # Same @everyone neutralising as the tagged staff path.
        reply = re.sub(r"@(everyone|here)\b", r"@ \1", followup_reply(raw) or "")
        reply = safe_reply(reply, staff=True)
        if reply:
            await self.respond(ctx, reply)
            self.active.staff_replied(ctx.channel.id, partner=ctx.author.id)

    def _pass_failed(self, kind, channel_id, channel, error):
        """Log a loop's failure in one channel, without flooding error.log."""
        level = "ERROR" if self.streaks[kind, channel_id].fail() else "WARNING"
        self.poliswag.utility.log_to_file(
            f"Hermiswag {kind} #{getattr(channel, 'name', channel_id)} "
            f"failed: {describe_error(error)}",
            level,
        )

    async def cog_load(self):
        if self.hermiswag.enabled:
            self.learn.start()
            self.proactive.start()
            self.followup.start()

    async def cog_unload(self):
        self.learn.cancel()
        self.proactive.cancel()
        self.followup.cancel()

    @tasks.loop(minutes=1)
    async def proactive(self):
        """Answer the questions nobody answered (hermiswag_proactive)."""
        user = self.poliswag.user
        if user is None:
            return
        messages_state, people = self.proactive_state.load()
        now = utcnow()
        for channel_id in Config.HERMISWAG_PROACTIVE_CHANNELS:
            channel = self.poliswag.get_channel(channel_id)
            if channel is None:
                continue
            handled = messages_state.setdefault(str(channel_id), [])
            try:
                messages = [m async for m in channel.history(limit=60)]
                messages.reverse()
                for message, following in candidates(
                    messages, now, set(handled), user.id, people
                )[:PER_CHANNEL]:
                    handled.append(message.id)
                    answered = await self._answer_open_question(
                        channel, message, following
                    )
                    if answered:
                        record_answer(people, message.author.id, now)
                    self.proactive_state.save(messages_state, people)
                self.streaks["proactive", channel_id].reset()
            except Exception as error:
                self._pass_failed("proactive", channel_id, channel, error)

    @tasks.loop(minutes=1)
    async def followup(self):
        """Continue a conversation Poliswag is in (hermiswag_followup)."""
        user = self.poliswag.user
        if user is None:
            return
        now = utcnow()
        for channel_id in self.active.due():
            channel = self.poliswag.get_channel(channel_id)
            if channel is None:
                continue
            try:
                messages = [m async for m in channel.history(limit=30)]
                messages.reverse()
            except Exception as error:
                self._pass_failed("follow-up", channel_id, channel, error)
                continue
            self.streaks["follow-up", channel_id].reset()
            try:
                new = new_since_poliswag(
                    messages,
                    user.id,
                    self.followup_handled,
                    now,
                    partner=self.active.partner(channel_id),
                )
                if not new:
                    continue
                self.followup_handled.update(m.id for m in new)
                if len(self.followup_handled) > 2000:
                    self.followup_handled = set(list(self.followup_handled)[-1000:])
                await self._continue_conversation(channel, messages, new)
            except Exception as error:
                self.poliswag.utility.log_to_file(
                    f"Hermiswag follow-up #{getattr(channel, 'name', channel_id)} "
                    f"failed: {describe_error(error)}",
                    "ERROR",
                )

    @followup.before_loop
    async def before_followup(self):
        await self.poliswag.wait_until_ready()

    async def _continue_conversation(self, channel, messages, new):
        own = self.poliswag.user.id
        first_new = messages.index(new[0])
        last_new = messages.index(new[-1])
        history = []
        # Context: what came before, plus what others said in between.
        context = messages[max(0, first_new - 15) : last_new + 1]
        for item in [m for m in context if m not in new]:
            body = named_mentions(item.content or "", item).strip()
            if (
                body
                and item.webhook_id is None
                and (not item.author.bot or item.author.id == own)
            ):
                history.append(
                    {
                        "author": (
                            "Poliswag"
                            if item.author.id == own
                            else speaker_name(item.author)
                        ),
                        "text": body,
                    }
                )
        lines = [
            # One line for each message: a line break must not start another.
            f"{speaker_name(m.author)}: "
            + " ".join(named_mentions(m.content or "", m).split())
            for m in new
            if (m.content or "").strip()
        ]
        if not lines or not self.runs.take(
            owner=self.active.partner(channel.id) == Config.MY_ID
        ):
            return
        payload = {
            "text": "\n".join(lines)[:2000],
            "snapshot": None,
            "facts": None,
            "recent_channel_messages": clean_history(history),
        }
        raw = await self.hermiswag.ask(
            HermiswagClient.conversation(channel.id),
            agent_instructions(
                channel.id in Config.HERMISWAG_LEARN_CHANNELS,
                channel.id == Config.MOD_CHANNEL_ID,
            )
            + "\n\n"
            + FOLLOWUP_RULES,
            public_prompt("greeting", payload) + "\n\n" + FOLLOWUP_FORMAT,
        )
        reply = safe_reply(
            followup_reply(raw) or "", staff=channel.id == Config.MOD_CHANNEL_ID
        )
        if not reply:
            return
        try:
            await new[-1].reply(
                reply,
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            self.active.followed_up(channel.id)
        except discord.HTTPException:
            pass

    @proactive.before_loop
    async def before_proactive(self):
        await self.poliswag.wait_until_ready()

    async def _answer_open_question(self, channel, message, following):
        if not self.runs.take():
            return False
        text = named_mentions(message.content or "", message).strip()
        history = []
        for item in following:
            body = named_mentions(item.content or "", item).strip()
            if body and item.webhook_id is None:
                own = item.author.id == self.poliswag.user.id
                history.append(
                    {
                        "author": "Poliswag" if own else speaker_name(item.author),
                        "text": body,
                    }
                )
        payload = {
            "text": text[:2000],
            "author": speaker_name(message.author),
            "snapshot": None,
            "facts": None,
            "recent_channel_messages": clean_history(history),
        }
        raw = await self.hermiswag.ask(
            HermiswagClient.conversation(channel.id),
            AGENT_INSTRUCTIONS + "\n\n" + PROACTIVE_RULES,
            public_prompt("greeting", payload) + "\n\n" + FORMAT_REMINDER,
        )
        reply = safe_reply(confirmed_reply(raw) or "")
        if not reply:
            return False
        try:
            await message.reply(
                reply,
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            self.active.spoke(channel.id, invited=False, partner=message.author.id)
            return True
        except discord.HTTPException:
            return False

    @tasks.loop(hours=6)
    async def learn(self):
        """Hand Hermiswag the new messages of the learning channels."""
        state = self.learning.load()
        for channel_id in Config.HERMISWAG_LEARN_CHANNELS:
            channel = self.poliswag.get_channel(channel_id)
            if channel is None:
                continue
            try:
                after = state.get(str(channel_id))
                if after:
                    items = [
                        m
                        async for m in channel.history(
                            limit=MAX_PER_CHANNEL,
                            after=discord.Object(id=after),
                            oldest_first=True,
                        )
                    ]
                else:
                    items = [m async for m in channel.history(limit=FIRST_RUN)]
                    items.reverse()
                lines = []
                conversation = channel_id in Config.HERMISWAG_SESSION_CHANNELS
                for item in items:
                    if not learnable(item, self.poliswag.user, conversation):
                        continue
                    text = named_mentions(item.content or "", item).strip()
                    if text:
                        own = item.author.id == self.poliswag.user.id
                        author = "Poliswag" if own else speaker_name(item.author)
                        lines.append((author, text, item.id))
                for prompt, last_id in batches(channel.name, lines):
                    if not self.runs.take():
                        return  # the rest is still new in six hours
                    answer = await self.hermiswag.ask(
                        "hermiswag:learning", LEARN_INSTRUCTIONS, prompt, timeout=180
                    )
                    if answer is None:
                        raise RuntimeError("learning run failed")
                    # After each batch: a failure must not send these again.
                    state[str(channel_id)] = last_id
                    self.learning.save(state)
                if items:
                    state[str(channel_id)] = items[-1].id
                    self.learning.save(state)
            except Exception as error:
                self.poliswag.utility.log_to_file(
                    f"Hermiswag learning #{getattr(channel, 'name', channel_id)} "
                    f"failed: {describe_error(error)}",
                    "ERROR",
                )

    @learn.before_loop
    async def before_learn(self):
        await self.poliswag.wait_until_ready()

    @staticmethod
    def message_text(item):
        """A message as text: its content (tags as names) and, for the
        notifications other bots post as embeds, their title, description
        and fields."""
        parts = [named_mentions(item.content or "", item).strip()]
        for embed in getattr(item, "embeds", None) or []:
            for value in (
                getattr(embed, "title", None),
                getattr(embed, "description", None),
            ):
                if isinstance(value, str) and value.strip():
                    parts.append(value.strip())
            for field in getattr(embed, "fields", None) or []:
                name, value = getattr(field, "name", ""), getattr(field, "value", "")
                if isinstance(name, str) and isinstance(value, str):
                    parts.append(f"{name}: {value}".strip(": "))
        return " / ".join(part for part in parts if part)[:300]

    async def channel_history(self, ctx, limit=15, channel=None, before=True):
        """A channel's last messages (this one's, before the tag), oldest
        first, as {"author", "text"}. Everything is seen (owner,
        2026-11-24): members, Poliswag's own replies, and other bots' and
        webhooks' messages such as the Pokémon notifications, marked
        "(bot)". Seeing is not indexing: learning still reads only
        HERMISWAG_LEARN_CHANNELS."""
        channel = channel or ctx.channel
        out = []
        try:
            kwargs = {"limit": limit}
            if before and channel is ctx.channel:
                kwargs["before"] = ctx.message
            async for item in channel.history(**kwargs):
                own = (
                    self.poliswag.user is not None
                    and item.author.id == self.poliswag.user.id
                )
                text = self.message_text(item)
                if not text:
                    continue
                if own:
                    author = "Poliswag"
                elif item.author.bot or item.webhook_id is not None:
                    author = f"{getattr(item.author, 'display_name', None) or item.author.name} (bot)"
                else:
                    author = speaker_name(item.author)
                out.append({"author": author, "text": text})
        except Exception:
            return None
        return list(reversed(out)) or None

    async def referenced_channels(self, ctx, limit=10):
        """Recent messages of the public channels the member pointed at with
        #channel (at most two): [{"channel", "messages"}]. Only channels
        everyone can read, never moderação, so nothing private reaches a
        public answer."""
        out = []
        guild = ctx.guild
        for channel in (getattr(ctx.message, "channel_mentions", None) or [])[:2]:
            if (
                guild is None
                or channel.id in (ctx.channel.id, Config.MOD_CHANNEL_ID)
                or not hasattr(channel, "history")
            ):
                continue
            # A private thread shows its parent's permissions, not its own.
            if isinstance(channel, discord.Thread) and channel.is_private():
                continue
            try:
                everyone = channel.permissions_for(guild.default_role)
                if not (everyone.view_channel and everyone.read_message_history):
                    continue
            except Exception:
                continue
            messages = await self.channel_history(ctx, limit, channel=channel)
            if messages:
                out.append({"channel": channel.name[:40], "messages": messages})
        return out or None

    async def send_dump(self, ctx, kind, area):
        try:
            built = await asyncio.wait_for(self.dumps.build(kind, area), timeout=15)
        except Exception:
            built = None
        if built is None:
            await self.respond(
                ctx,
                "Não consegui fazer essa lista agora. Tenta daqui a pouco.",
            )
            return
        name, data, _, caption = built
        try:
            await ctx.reply(
                caption,
                file=discord.File(io.BytesIO(data), filename=name),
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            pass

    async def respond(self, ctx, text, image=None):
        extra = {}
        try:
            extra = await self.image_parts(image)
        except Exception:
            extra = {}  # the text still goes out
        try:
            await ctx.reply(
                text[:2000],
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
                **extra,
            )
        except discord.HTTPException:
            pass

    async def image_parts(self, image):
        """The reply's attachment for a validated image spec
        (modules.reply_images), drawn in the PoGoLeiria board design: a bar
        chart, or a Pokémon card from the sprite table's artwork. Unknown
        Pokémon or an unreachable sprite simply send no image."""
        if not image:
            return {}
        if image["type"] == "bar":
            data = await asyncio.to_thread(reply_images.render_bar, image)
            return {"file": discord.File(io.BytesIO(data), filename="grafico.png")}
        if image["type"] == "pokemon":
            pid = reply_images.pokemon_id(
                image["name"], getattr(self, "pokemon_names", {})
            )
            if pid is None:
                return {}
            # The 512px set for a sharp card; reviewed art keeps its own file.
            url = pokemon_sprite_url(pid, shiny=image["shiny"], base=LARGE_SPRITE_BASE)
            async with get_session().get(
                url, timeout=aiohttp.ClientTimeout(total=10)
            ) as response:
                response.raise_for_status()
                sprite = await response.read()
            name = getattr(self, "pokemon_names", {}).get(str(pid), image["name"])
            data = await asyncio.to_thread(
                reply_images.render_pokemon, sprite, name, image["shiny"]
            )
            return {"file": discord.File(io.BytesIO(data), filename="pokemon.png")}
        return {}


async def setup(poliswag):
    await poliswag.add_cog(Mentions(poliswag))
