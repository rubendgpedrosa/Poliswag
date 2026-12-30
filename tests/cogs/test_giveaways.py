"""Tests for modules.giveaways and cogs.giveaways."""

import asyncio
import json
import re
import sqlite3
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs import giveaways as cog_module
from cogs.giveaways import Giveaways
from modules import giveaways

EMOJI = "<:pikaswag:596741274178945036>"
ANNOUNCEMENT = (
    "@everyone Boas treinadores! 👋\n\nVamos sortear um código de acesso, basta "
    f"colocar o emoji {EMOJI} . O sorteio vai realizar-se em <t:1794348000:f>."
)
LINK = "https://discord.com/channels/329321552241754115/378108892816867329/1570000000000000000"
GIVEAWAY = 1570000000000000000
REVIEW = 1600000000000000000
AUTHOR = 50
MOD = 77


# --- module ----------------------------------------------------------------


def test_parse_link():
    assert giveaways.parse_link(f"olha {LINK} aqui") == (378108892816867329, GIVEAWAY)
    assert giveaways.parse_link("https://ptb.discord.com/channels/1/22/333") == (
        22,
        333,
    )
    assert giveaways.parse_link("sem link") is None
    assert giveaways.parse_links(f"{LINK} e https://discord.com/channels/1/2/3") == [
        (378108892816867329, GIVEAWAY),
        (2, 3),
    ]


def test_parse_draw_at_and_emoji_from_the_announcement():
    assert giveaways.parse_draw_at(ANNOUNCEMENT) == datetime(2026, 11, 10, 22, 0)
    assert giveaways.parse_draw_at("1794348000") == datetime(2026, 11, 10, 22, 0)
    assert giveaways.parse_draw_at("amanhã") is None
    assert giveaways.find_emoji(ANNOUNCEMENT) == EMOJI
    assert giveaways.find_emoji("só 🎉") is None
    assert giveaways.unix(datetime(2026, 11, 10, 22, 0)) == 1794348000


def test_entries_read_the_old_comma_lists_and_json():
    assert giveaways.entries("5,7") == [5, 7]
    assert giveaways.entries(None) == []
    assert giveaways.entries('[5, "Nuno"]') == [5, "Nuno"]
    assert giveaways.dump([5, "Capitão"]) == '[5, "Capitão"]'
    assert giveaways.dump([]) is None
    assert giveaways.winner_ids({"winner_ids": "5,7"}) == [5, 7]


def test_merge_names_ignores_case_and_spaces():
    assert giveaways.merge_names(
        ["Ana", "Scooby Jew"], ["ana", "ScoobyJew", "Nuno"]
    ) == [
        "Ana",
        "Scooby Jew",
        "Nuno",
    ]


def test_pool_counts_a_campfire_name_that_reacted_once():
    aliases = {"ricmat": 1, "redpt": 2}
    pool, duplicates = giveaways.pool(
        [1, 2, 3], ["Ricmat", "Nuno", "nuno", "Host"], aliases, {"host"}
    )
    assert pool == [1, 2, 3, "Nuno"]
    assert duplicates == ["Ricmat"]


def test_pick_never_repeats_a_winner_and_caps_at_the_pool():
    assert giveaways.pick([1, 2, 3], 1, exclude=[1, 2]) == [3]
    assert sorted(giveaways.pick([1, 2], 5)) == [1, 2]
    assert giveaways.pick([1], 1, exclude=[1]) == []
    # A normal reroll avoids who was showing, unless nobody else is left.
    assert giveaways.pick([1, 2], 1, avoid=[1]) == [2]
    assert giveaways.pick([1], 1, avoid=[1]) == [1]


def test_guarded_updates():
    for statement in (giveaways.REROLL_SQL, giveaways.PUBLISH_SQL):
        assert "review_message_id = %s" in statement
        assert statement.rstrip().endswith("pending_ids <=> %s")
    assert giveaways.REVIEW_SQL.rstrip().endswith("AND awaiting_review = %s")


# --- cog -------------------------------------------------------------------


class _Users:
    def __init__(self, users):
        self.users = users

    def __aiter__(self):
        self._it = iter(self.users)
        return self

    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration


def _user(uid, bot=False, name=None):
    user = MagicMock()
    user.id = uid
    user.bot = bot
    user.nick = None
    user.global_name = name
    user.display_name = name or f"user{uid}"
    user.name = name or f"user{uid}"
    return user


def _row(**extra):
    row = {
        "message_id": GIVEAWAY,
        "channel_id": 378108892816867329,
        "guild_id": 329321552241754115,
        "emoji": EMOJI,
        "draw_at": datetime(2026, 11, 10, 22, 0),
        "winners": 1,
        "status": "open",
        "winner_ids": None,
        "created_by": 99,
        "awaiting_review": 0,
        "pending_ids": None,
        "excluded_ids": None,
        "review_message_id": None,
        "campfire_names": None,
        "participants": None,
    }
    row.update(extra)
    return row


def _cog(
    users, row=None, author_bot=False, changed=1, trainers=(), burst=(), recent=()
):
    bot = MagicMock()
    bot.utility.log_to_file = MagicMock()
    bot.ADMIN_USERS_IDS = [str(MOD)]
    bot.db.execute_query_to_database = AsyncMock(return_value=changed)

    async def select(query, params=None, retries=3):
        if query == giveaways.TRAINERS_SQL:
            return [{"discord_id": d, "trainer_name": n} for d, n in trainers]
        if query == giveaways.SELECT_SQL:
            return [row] if row else []
        if query == giveaways.RECENT_SQL:
            return list(recent)
        return []

    bot.db.get_data_from_database = AsyncMock(side_effect=select)
    reaction = MagicMock()
    reaction.emoji = EMOJI
    # As Discord answers: one kind of reaction per request, normal by default.
    reaction.users = MagicMock(
        side_effect=lambda limit=None, type=None: _Users(
            burst if type is discord.ReactionType.burst else users
        )
    )
    other = MagicMock()
    other.emoji = "👍"
    message = MagicMock()
    message.author = _user(AUTHOR, bot=author_bot, name="Rekrad")
    message.reactions = [other, reaction]
    message.guild.chunked = True
    message.guild.get_member = MagicMock(
        side_effect=lambda uid: (
            None if uid == 404 else SimpleNamespace(display_name=f"Nome {uid}")
        )
    )
    message.reply = AsyncMock(return_value=SimpleNamespace(id=888))
    message.delete = AsyncMock()
    channel = MagicMock()
    channel.fetch_message = AsyncMock(return_value=message)
    message.channel = channel
    mod_channel = MagicMock()
    mod_channel.send = AsyncMock(return_value=SimpleNamespace(id=REVIEW))
    bot.MOD_CHANNEL = mod_channel
    bot.get_channel = MagicMock(return_value=channel)
    return Giveaways(bot), bot, message, mod_channel


def _calls(bot, sql):
    return [
        c.kwargs["params"]
        for c in bot.db.execute_query_to_database.call_args_list
        if c.args[0] == sql
    ]


async def test_participants_skip_bots_the_creator_and_leavers():
    cog, _, _, _ = _cog(
        [_user(1), _user(2, bot=True), _user(99), _user(AUTHOR), _user(404), _user(3)]
    )
    _, ids, names = await cog.participants(_row())
    assert ids == [1, 3]
    assert set(names) == {1, 3}


async def test_a_super_reaction_enters_once():
    cog, _, _, _ = _cog([_user(1), _user(2)], burst=[_user(2), _user(3)])
    _, ids, _ = await cog.participants(_row())
    assert ids == [1, 2, 3]


async def test_campfire_names_join_the_pool_once():
    row = _row(campfire_names=json.dumps(["Ricmat", "Nuno", "Rekrad", "Alfa"]))
    cog, _, _, _ = _cog([_user(1, name="Ricmat"), _user(2)], trainers=[(2, "Alfa")])
    _, pool, ids, duplicates = await cog.entries(row)
    # Ricmat reacted (Discord name), Alfa reacted (linked trainer name), and
    # Rekrad wrote the announcement.
    assert pool == [1, 2, "Nuno"]
    assert ids == [1, 2]
    assert duplicates == ["Ricmat", "Alfa"]


async def test_who_registered_cannot_win_through_campfire():
    row = _row(campfire_names=json.dumps(["Mod Zé", "Nuno"]))
    cog, _, message, _ = _cog([])
    message.guild.get_member.side_effect = lambda uid: (
        _user(99, name="modzé") if uid == 99 else None
    )
    _, pool, _, _ = await cog.entries(row)
    assert pool == ["Nuno"]


async def test_draw_only_posts_a_review_in_moderation():
    cog, bot, message, mod_channel = _cog([_user(7)])
    assert await cog.start_review(_row()) == [7]
    (params,) = _calls(bot, giveaways.REVIEW_SQL)
    assert params == ("[7]", None, 1, GIVEAWAY, "open", 0)
    message.reply.assert_not_awaited()
    sent = mod_channel.send.call_args.kwargs
    ids = [item.custom_id for item in sent["view"].children]
    shown = giveaways.fingerprint("[7]")
    assert ids == [f"sorteio:{a}:{GIVEAWAY}:{shown}" for a in cog_module._ACTIONS]
    assert sent["view"].timeout is None
    assert "<@7>" in sent["embed"].description
    assert _calls(bot, giveaways.REVIEW_MESSAGE_SQL) == [(REVIEW, GIVEAWAY)]


async def test_draw_that_lost_the_race_posts_nothing():
    cog, _, _, mod_channel = _cog([_user(7)], changed=0)
    assert await cog.start_review(_row()) is None
    mod_channel.send.assert_not_awaited()


async def _tick(cog, bot, sql, row):
    """One pass of the minute loop, with `row` as the answer to `sql`."""
    known = bot.db.get_data_from_database.side_effect

    async def select(query, params=None, retries=3):
        return [row] if query == sql else await known(query, params)

    bot.db.get_data_from_database.side_effect = select
    await cog.draw_due.coro(cog)


_GONE = discord.NotFound(MagicMock(status=404), "Unknown Message")


async def test_a_deleted_announcement_cancels_and_tells_moderation_once():
    cog, bot, message, mod_channel = _cog([_user(7)])
    message.channel.fetch_message.side_effect = _GONE
    await _tick(cog, bot, giveaways.DUE_SQL, _row())
    assert _calls(bot, giveaways.CANCEL_SQL) == [(GIVEAWAY,)]
    mod_channel.send.assert_awaited_once()
    assert "apagado" in mod_channel.send.call_args.kwargs["embed"].description
    assert "ERROR" not in str(bot.utility.log_to_file.call_args_list)


async def test_a_review_that_was_never_sent_goes_out_on_the_next_tick():
    row = _review_row(review_message_id=None)
    cog, bot, _, mod_channel = _cog([_user(7), _user(8)])
    await _tick(cog, bot, giveaways.UNSENT_REVIEWS_SQL, row)
    # The same name, not a new draw.
    assert _calls(bot, giveaways.REVIEW_SQL) == []
    assert "<@7>" in mod_channel.send.call_args.kwargs["embed"].description
    assert _calls(bot, giveaways.REVIEW_MESSAGE_SQL) == [(REVIEW, GIVEAWAY)]


def _interaction(user_id, action):
    interaction = MagicMock()
    interaction.data = {"custom_id": f"sorteio:{action}:{GIVEAWAY}"}
    interaction.user = _user(user_id)
    interaction.message.id = REVIEW
    interaction.message.embeds = [MagicMock()]
    interaction.message.edit = AsyncMock()
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()
    return interaction


def _review_row(**extra):
    values = {
        "status": "drawn",
        "awaiting_review": 1,
        "pending_ids": "[7]",
        "review_message_id": REVIEW,
        "participants": 2,
    }
    values.update(extra)
    return _row(**values)


async def test_only_the_announcer_can_publish():
    cog, bot, message, _ = _cog([_user(7), _user(8)], row=_review_row())
    interaction = _interaction(MOD, "publish")
    await cog.on_interaction(interaction)
    assert "Só <@50>" in interaction.followup.send.call_args.args[0]
    message.reply.assert_not_awaited()

    interaction = _interaction(AUTHOR, "publish")
    await cog.on_interaction(interaction)
    assert _calls(bot, giveaways.PUBLISH_SQL) == [
        ("[7]", None, GIVEAWAY, REVIEW, "[7]")
    ]
    assert _calls(bot, giveaways.REPLY_SQL) == [(888, GIVEAWAY)]
    message.delete.assert_not_awaited()
    reply = message.reply.call_args.kwargs
    assert reply["content"] == "🎉 <@7>"
    assert reply["allowed_mentions"].everyone is False
    assert interaction.message.edit.call_args.kwargs["view"] is None


async def test_mods_publish_when_poliswag_wrote_the_announcement():
    cog, bot, message, _ = _cog([_user(7)], row=_review_row(), author_bot=True)
    await cog.on_interaction(_interaction(MOD, "publish"))
    message.reply.assert_awaited_once()
    assert "<@99>" in message.reply.call_args.kwargs["embed"].description


async def test_reroll_without_exclusion_and_with_it():
    cog, bot, _, _ = _cog([_user(7), _user(8)], row=_review_row())
    await cog.on_interaction(_interaction(MOD, "reroll"))
    assert _calls(bot, giveaways.REROLL_SQL) == [
        ("[8]", None, 2, GIVEAWAY, REVIEW, "[7]")
    ]

    cog, bot, _, _ = _cog([_user(7), _user(8)], row=_review_row())
    await cog.on_interaction(_interaction(AUTHOR, "exclude"))
    assert _calls(bot, giveaways.REROLL_SQL) == [
        ("[8]", "[7]", 2, GIVEAWAY, REVIEW, "[7]")
    ]


async def test_with_several_names_only_the_chosen_one_leaves():
    row = _review_row(pending_ids='[7, "Nuno", 9]', winners=3)
    view = Giveaways._review_view(row, _cog([])[2].guild)
    (select,) = [c for c in view.children if isinstance(c, discord.ui.Select)]
    shown = giveaways.fingerprint(row["pending_ids"])
    assert select.custom_id == f"sorteio:exclude:{GIVEAWAY}:{shown}"
    assert [(o.label, o.value) for o in select.options] == [
        ("Nome 7", "7"),
        ("Nuno", "Nuno"),
        ("Nome 9", "9"),
    ]
    buttons = [c.label for c in view.children if isinstance(c, discord.ui.Button)]
    assert buttons == ["Publicar", "Repetir", "Cancelar"]

    row["campfire_names"] = json.dumps(["Nuno"])
    cog, bot, _, _ = _cog([_user(7), _user(8), _user(9)], row=row)
    interaction = _interaction(MOD, "exclude")
    interaction.data["values"] = ["7"]
    await cog.on_interaction(interaction)
    # Nuno and 9 stay; 8 is the only one left to take the place of 7.
    assert _calls(bot, giveaways.REROLL_SQL) == [
        ('["Nuno", 9, 8]', "[7]", 4, GIVEAWAY, REVIEW, row["pending_ids"])
    ]
    footer = interaction.message.edit.call_args.kwargs["embed"].footer.text
    assert "Nome 7" in footer and "Nome 9" not in footer


async def test_the_old_button_with_several_names_asks_who():
    row = _review_row(pending_ids="[7, 9]", winners=2)
    cog, bot, _, _ = _cog([_user(7), _user(8), _user(9)], row=row)
    interaction = _interaction(MOD, "exclude")
    await cog.on_interaction(interaction)
    assert _calls(bot, giveaways.REROLL_SQL) == []
    assert "Escolhe" in interaction.followup.send.call_args.args[0]
    view = interaction.message.edit.call_args.kwargs["view"]
    assert any(isinstance(c, discord.ui.Select) for c in view.children)


async def test_members_cannot_press_and_old_reviews_are_dead():
    cog, bot, _, _ = _cog([_user(7), _user(8)], row=_review_row())
    interaction = _interaction(12345, "stop")
    await cog.on_interaction(interaction)
    assert _calls(bot, giveaways.STOP_SQL) == []
    assert "mods" in interaction.followup.send.call_args.args[0]

    cog, bot, _, _ = _cog([_user(7)], row=_review_row(review_message_id=1))
    interaction = _interaction(AUTHOR, "publish")
    await cog.on_interaction(interaction)
    assert _calls(bot, giveaways.PUBLISH_SQL) == []
    assert "já não está ativa" in interaction.followup.send.call_args.args[0]


async def test_cancel_button_stops_the_review():
    cog, bot, message, _ = _cog([_user(7)], row=_review_row())
    interaction = _interaction(MOD, "stop")
    await cog.on_interaction(interaction)
    assert _calls(bot, giveaways.STOP_SQL) == [(GIVEAWAY, REVIEW)]
    message.reply.assert_not_awaited()


async def test_a_review_can_be_cancelled_after_the_announcement_is_gone():
    cog, bot, message, _ = _cog([_user(7)], row=_review_row())
    message.channel.fetch_message.side_effect = _GONE
    await cog.on_interaction(_interaction(MOD, "stop"))
    assert _calls(bot, giveaways.STOP_SQL) == [(GIVEAWAY, REVIEW)]


async def test_a_failed_publication_goes_back_to_the_review():
    row = _review_row(
        winner_ids="[6]",
        replacing_ids="[6]",
        excluded_ids="[5]",
        announcement_reply_id=555,
    )
    cog, bot, message, _ = _cog([_user(7)], row=row)
    message.reply.side_effect = discord.HTTPException(MagicMock(status=503), "down")
    interaction = _interaction(AUTHOR, "publish")
    await cog.on_interaction(interaction)
    assert _calls(bot, giveaways.UNPUBLISH_SQL) == [
        ("[6]", "[5]", "[7]", "[6]", GIVEAWAY, REVIEW)
    ]
    # The public answer and the buttons stay as they were.
    message.delete.assert_not_awaited()
    interaction.message.edit.assert_not_awaited()
    assert "Algo correu mal" in interaction.followup.send.call_args.args[0]


async def test_reroll_after_publishing_reopens_a_review_for_one_more():
    row = _row(status="drawn", winner_ids="7", winners=1)
    cog, bot, _, mod_channel = _cog([_user(7), _user(8)], row=row)
    assert await cog.start_review(row, replacing=[7]) == [8]
    assert _calls(bot, giveaways.REVIEW_SQL) == [
        ("[8]", "[7]", 2, GIVEAWAY, "drawn", 0)
    ]
    assert (
        "A substituir: <@7>" in mod_channel.send.call_args.kwargs["embed"].description
    )
    assert mod_channel.send.call_args.kwargs["embed"].title.startswith("🔁")


async def test_several_winners_are_told_in_the_plural():
    cog, _, message, _ = _cog([])
    await cog._announce(message, _row(), [7, 8], [7, 8], 3)
    text = message.reply.call_args.kwargs["embed"].description
    assert "Ganharam o sorteio" in text and "Vão receber o prémio" in text
    await cog._announce(message, _row(), [7], [7], 3)
    text = message.reply.call_args.kwargs["embed"].description
    assert "Ganhaste o sorteio" in text and "Vais receber o prémio" in text


def test_only_mods_use_the_commands():
    cog, bot, _, _ = _cog([])
    ctx = SimpleNamespace(bot=bot, author=_user(MOD))
    assert cog.cog_check(ctx)
    ctx.author = _user(12345)
    assert not cog.cog_check(ctx)


async def test_a_published_giveaway_is_not_registered_again():
    ctx = MagicMock()
    ctx.send = AsyncMock()
    ctx.message.reference = None
    row = _row(status="drawn", winner_ids="[7]")
    for current, inserts in ((row, 0), (_row(), 1), (None, 1)):
        cog, bot, message, _ = _cog([], row=current)
        message.content = ANNOUNCEMENT
        message.id = GIVEAWAY
        message.add_reaction = AsyncMock()
        await cog.sorteio.callback(cog, ctx, texto=LINK)
        assert len(_calls(bot, giveaways.INSERT_SQL)) == inserts
        if not inserts:
            assert "reroll" in ctx.send.call_args.kwargs["embed"].description


async def test_announcing_a_campfire_winner_pings_nobody():
    cog, _, message, _ = _cog([])
    await cog._announce(message, _row(), ["Nuno"], ["Nuno"], 3)
    reply = message.reply.call_args.kwargs
    assert reply["content"] is None
    assert "**Nuno** (Campfire)" in reply["embed"].description


@pytest.mark.parametrize(
    "content_type, filename, expected",
    [
        ("image/png", "a.png", "image/png"),
        (None, "captura.JPG", "image/jpeg"),
        ("application/pdf", "a.pdf", None),
    ],
)
def test_media_type(content_type, filename, expected):
    attachment = SimpleNamespace(content_type=content_type, filename=filename)
    assert cog_module._media_type(attachment) == expected


async def test_lista_shows_discord_and_campfire_names_without_pings():
    row = _row(campfire_names=json.dumps(["Nuno", "Ricmat"]))
    cog, _, _, _ = _cog([_user(1, name="Ricmat"), _user(2, name="Ana")], row=row)
    ctx = MagicMock()
    ctx.send = AsyncMock()
    ctx.message.reference = None
    await cog.lista.callback(cog, ctx, texto=LINK)
    sent = ctx.send.call_args.kwargs
    assert sent["allowed_mentions"].users is False
    text = sent["embed"].description
    assert "**3** participantes: 2 pela reação" in text
    assert "1. Ricmat (Discord)\n2. Ana (Discord)\n3. Nuno (Campfire)" in text


async def test_names_are_text_and_never_links():
    name = "[Ana](https://example.com)"
    assert giveaways.show(name).startswith("**\\[Ana](")
    cog, _, _, _ = _cog([_user(2, name=name)], row=_row())
    ctx = MagicMock()
    ctx.send = AsyncMock()
    ctx.message.reference = None
    await cog.lista.callback(cog, ctx, texto=LINK)
    assert "1. \\[Ana](" in ctx.send.call_args.kwargs["embed"].description


async def test_publishing_a_replacement_swaps_the_public_reply():
    row = _review_row(
        winner_ids="[7]",
        replacing_ids="[7]",
        pending_ids="[8]",
        announcement_reply_id=555,
    )
    cog, bot, message, _ = _cog([_user(7), _user(8)], row=row)
    await cog.on_interaction(_interaction(AUTHOR, "publish"))
    # 7 already had the prize: out of the winners, into the excluded.
    assert _calls(bot, giveaways.PUBLISH_SQL) == [
        ("[8]", "[7]", GIVEAWAY, REVIEW, "[8]")
    ]
    bot.get_channel.return_value.fetch_message.assert_awaited_with(555)
    message.delete.assert_awaited_once()
    reply = message.reply.call_args.kwargs
    assert reply["content"] == "🎉 <@8>"
    assert reply["embed"].title == "🎉 Sorteio terminado!"
    assert "<@7>" not in reply["embed"].description
    assert _calls(bot, giveaways.REPLY_SQL) == [(888, GIVEAWAY)]


def _ctx(mentions=()):
    ctx = MagicMock()
    ctx.message.mentions = [SimpleNamespace(id=m) for m in mentions]
    return ctx


def test_who_to_replace():
    assert cog_module._who_to_replace(_ctx(), "", [7]) == [7]
    assert cog_module._who_to_replace(_ctx(), "", [7, 8]) is None
    assert cog_module._who_to_replace(_ctx([8]), "<@8>", [7, 8]) == [8]
    assert cog_module._who_to_replace(_ctx(), f"{LINK} nuno", [7, "Nuno"]) == ["Nuno"]
    # "Ana" is inside "Mariana": only the name that was written is replaced.
    both = ["Ana", "Mariana"]
    assert cog_module._who_to_replace(_ctx(), "mariana", both) == ["Mariana"]
    assert cog_module._who_to_replace(_ctx(), "ana", both) == ["Ana"]
    assert cog_module._who_to_replace(_ctx(), "ana mariana", both) == both


async def test_reroll_with_several_winners_asks_who():
    row = _row(status="drawn", winner_ids="[7, 8]", winners=2)
    cog, bot, _, mod_channel = _cog([_user(7), _user(8), _user(9)], row=row)
    ctx = _ctx()
    ctx.send = AsyncMock()
    ctx.message.reference = None
    await cog.reroll.callback(cog, ctx, texto=LINK)
    assert ctx.send.call_args.kwargs["embed"].title == "❓ Quem substituir?"
    assert _calls(bot, giveaways.REVIEW_SQL) == []
    mod_channel.send.assert_not_awaited()


# --- commands ---------------------------------------------------------------


def _command(attachments=(), reference=None):
    ctx = _ctx()
    ctx.send = AsyncMock()
    ctx.author = _user(MOD, name="Mod")
    ctx.message.reference = reference
    ctx.message.attachments = list(attachments)
    return ctx


def _said(ctx):
    embed = ctx.send.call_args.kwargs["embed"]
    return f"{embed.title}\n{embed.description}"


async def test_sorteio_alone_lists_the_giveaways_and_their_state():
    ctx = _command()
    cog, *_ = _cog([])
    await cog.sorteio.callback(cog, ctx, texto="")
    assert "Sem sorteios ativos" in _said(ctx)

    published = _row(status="drawn", winner_ids='["Nuno"]')
    cog, *_ = _cog([], recent=[_row(), _review_row(), published])
    await cog.sorteio.callback(cog, ctx, texto="")
    said = _said(ctx)
    assert "sorteio <t:1794348000:R>" in said
    assert "em revisão na moderação: <@7>" in said
    assert "publicado: **Nuno** (Campfire)" in said
    assert ctx.send.call_args.kwargs["allowed_mentions"].users is False


async def test_a_giveaway_needs_a_message_a_time_and_an_emoji():
    ctx = _command()
    cog, bot, message, _ = _cog([])
    message.channel.fetch_message.side_effect = _GONE
    await cog.sorteio.callback(cog, ctx, texto=LINK)
    assert "Não encontrei a mensagem" in _said(ctx)

    cog, bot, message, _ = _cog([])
    message.content = "Sorteio amanhã!"
    await cog.sorteio.callback(cog, ctx, texto=LINK)
    assert "a hora (`<t:…>`) e o emoji" in _said(ctx)
    assert _calls(bot, giveaways.INSERT_SQL) == []


@pytest.mark.parametrize("asked, winners", [("", 1), ("2", 2), ("0", 1), ("99", 20)])
async def test_the_command_can_replace_the_time_and_the_winners(asked, winners):
    ctx = _command()
    cog, bot, message, _ = _cog([])
    message.id = GIVEAWAY
    message.content = ANNOUNCEMENT
    message.add_reaction = AsyncMock(side_effect=_GONE)
    await cog.sorteio.callback(cog, ctx, texto=f"{LINK} <t:1794434400:f> {asked}")
    ((*_, emoji, draw_at, count, creator),) = _calls(bot, giveaways.INSERT_SQL)
    assert (emoji, count, creator) == (EMOJI, winners, MOD)
    assert giveaways.unix(draw_at) == 1794434400
    assert "Não consegui reagir" in _said(ctx)


async def test_without_a_link_the_command_takes_the_only_giveaway_that_fits():
    ctx = _command()
    cog, bot, _, _ = _cog([], recent=[_row(status="drawn", winner_ids="[7]"), _row()])
    await cog.cancelar.callback(cog, ctx, texto="")
    assert _calls(bot, giveaways.CANCEL_SQL) == [(GIVEAWAY,)]

    cog, bot, _, _ = _cog([], recent=[_row(), _row(message_id=5)])
    await cog.cancelar.callback(cog, ctx, texto="")
    assert "Qual sorteio?" in _said(ctx)
    await cog.estado.callback(cog, ctx, texto="")  # reading takes the latest
    assert "Estado do sorteio" in _said(ctx)

    cog, bot, _, _ = _cog([])
    await cog.sortear.callback(cog, ctx, texto="")
    assert "Sorteio não encontrado" in _said(ctx)

    cog, bot, _, _ = _cog([], row=_row(status="cancelled"))
    reply = SimpleNamespace(message_id=GIVEAWAY, channel_id=1)
    ctx = _command(reference=reply)
    for command in (cog.sortear, cog.estado, cog.lista, cog.reroll, cog.cancelar):
        await command.callback(cog, ctx, texto="")
        assert "não serve aqui" in _said(ctx)
    bot.db.execute_query_to_database.assert_not_awaited()


async def test_estado_counts_each_person_once():
    row = _row(campfire_names=json.dumps(["Nuno", "Ricmat"]))
    cog, *_ = _cog([_user(1, name="Ricmat"), _user(2, name="Ana")], row=row)
    ctx = _command()
    await cog.estado.callback(cog, ctx, texto=LINK)
    assert "**3** participantes neste momento: 2 pela reação, 1 do" in _said(ctx)
    assert "(1 do Campfire também reagiram)" in _said(ctx)


async def test_sortear_draws_now_and_only_once():
    cog, bot, _, mod_channel = _cog([_user(7)], row=_row())
    ctx = _command()
    await cog.sortear.callback(cog, ctx, texto=LINK)
    assert _calls(bot, giveaways.REVIEW_SQL) == [("[7]", None, 1, GIVEAWAY, "open", 0)]
    mod_channel.send.assert_awaited_once()
    assert "por publicar" in _said(ctx)

    cog, _, _, mod_channel = _cog([_user(7)], row=_row(), changed=0)
    await cog.sortear.callback(cog, ctx, texto=LINK)
    mod_channel.send.assert_not_awaited()
    assert "já foi feito" in _said(ctx)


async def test_reroll_replaces_the_published_winner():
    published = _row(status="drawn", winner_ids="[7]")
    cog, bot, _, _ = _cog([_user(7), _user(8)], row=published)
    ctx = _command()
    await cog.reroll.callback(cog, ctx, texto=LINK)
    assert _calls(bot, giveaways.REVIEW_SQL) == [
        ("[8]", "[7]", 2, GIVEAWAY, "drawn", 0)
    ]
    assert "Novo vencedor tirado" in _said(ctx)

    cog, *_ = _cog([_user(7)], row=published)
    await cog.reroll.callback(cog, ctx, texto=LINK)
    assert "Sem novo vencedor" in _said(ctx)

    cog, *_ = _cog([_user(7), _user(8)], row=published, changed=0)
    await cog.reroll.callback(cog, ctx, texto=LINK)
    assert "mudou entretanto" in _said(ctx)


async def test_reroll_and_cancel_take_the_buttons_off_the_old_review():
    for command in ("reroll", "cancelar"):
        cog, bot, _, mod_channel = _cog([_user(7), _user(8)], row=_review_row())
        old = MagicMock(embeds=[MagicMock()], edit=AsyncMock())
        mod_channel.fetch_message = AsyncMock(return_value=old)
        await getattr(cog, command).callback(cog, _command(), texto=LINK)
        mod_channel.fetch_message.assert_awaited_once_with(REVIEW)
        assert old.edit.call_args.kwargs["view"] is None
        stopped = [(GIVEAWAY, REVIEW)] if command == "cancelar" else []
        assert _calls(bot, giveaways.STOP_SQL) == stopped


def _capture(name="a.png", size=10):
    return SimpleNamespace(
        content_type="image/png",
        filename=name,
        size=size,
        read=AsyncMock(return_value=b"png"),
    )


async def test_campfire_names_are_added_to_the_ones_already_read(monkeypatch):
    read = AsyncMock(return_value=["nuno", "Rita", "rita"])
    monkeypatch.setattr(cog_module.campfire, "read_names", read)
    cog, bot, _, _ = _cog([_user(1)], row=_row(campfire_names='["Nuno"]'))
    ctx = _command([_capture(), _capture("nota.txt")])
    await cog.campfire_names.callback(cog, ctx, texto=LINK)
    assert _calls(bot, giveaways.CAMPFIRE_SQL) == [('["Nuno", "Rita"]', GIVEAWAY)]
    assert "Li **2** contas" in _said(ctx) and "(1 repetidas)" in _said(ctx)
    assert "**3 participantes**" in _said(ctx)
    assert "1. Nuno\n2. Rita" in _said(ctx)

    cog, bot, _, _ = _cog([])  # no giveaway: shown, and said that it is not kept
    await cog.campfire_names.callback(cog, ctx, texto="")
    assert _calls(bot, giveaways.CAMPFIRE_SQL) == []
    assert "não ficou guardada" in _said(ctx)


async def test_a_failed_campfire_read_keeps_the_names(monkeypatch):
    error = cog_module.campfire.CampfireError("limite atingido")
    monkeypatch.setattr(cog_module.campfire, "read_names", AsyncMock(side_effect=error))
    cog, bot, _, _ = _cog([], row=_row(campfire_names='["Nuno"]'))
    ctx = _command([_capture()])
    await cog.campfire_names.callback(cog, ctx, texto=LINK)
    assert "limite atingido" in _said(ctx)
    ctx = _command()
    await cog.campfire_names.callback(cog, ctx, texto=LINK)
    assert "Sem capturas" in _said(ctx)
    bot.db.execute_query_to_database.assert_not_awaited()

    await cog.campfire_names.callback(cog, ctx, texto=f"limpar {LINK}")
    assert _calls(bot, giveaways.CAMPFIRE_SQL) == [(None, GIVEAWAY)]


async def test_captures_come_from_the_command_the_reply_and_the_links():
    cog, bot, message, _ = _cog([])
    limit = cog_module.campfire.MAX_IMAGES
    huge = _capture("enorme.png", cog_module.campfire.MAX_IMAGE_BYTES + 1)
    message.attachments = [_capture() for _ in range(limit)]
    reply = SimpleNamespace(message_id=5, channel_id=1)
    ctx = _command([_capture(), huge], reply)
    images, problems = await cog._images(ctx, "", None)
    assert len(images) == limit
    assert problems == [
        "enorme.png passa dos 5 MB.",
        f"Só leio {limit} capturas de cada vez.",
    ]

    message.channel.fetch_message.side_effect = _GONE
    images, problems = await cog._images(_command([_capture()]), LINK, None)
    assert len(images) == 1 and "Não consegui abrir" in problems[0]
    # The announcement itself is never read as a capture.
    assert await cog._images(_command(), LINK, _row()) == ([], [])


# --- the real SQL (on sqlite) -------------------------------------------------

_COLUMNS = list(_row()) + [
    "drawn_at",
    "announcement_reply_id",
    "replacing_ids",
    "created_at",
]


class _Db:
    """The cog's SQL on sqlite, counting changed rows as MariaDB does."""

    def __init__(self, *rows):
        self.c = sqlite3.connect(":memory:")
        self.c.row_factory = sqlite3.Row
        self.c.create_function("UTC_TIMESTAMP", 0, lambda: "2026-12-30 00:00:00")
        columns = ", ".join(
            c + (" PRIMARY KEY" if c == "message_id" else "") for c in _COLUMNS
        )
        self.c.execute(f"CREATE TABLE giveaway ({columns})")
        for row in rows:
            keys = [k for k in row if k in _COLUMNS]
            self.c.execute(
                f"INSERT INTO giveaway ({','.join(keys)}) "
                f"VALUES ({','.join('?' * len(keys))})",
                [self._value(row[k]) for k in keys],
            )

    @staticmethod
    def _value(value):
        return str(value) if isinstance(value, datetime) else value

    @staticmethod
    def _sql(query):
        query = query.replace("%s", "?").replace("<=>", "IS").replace("IF(", "iif(")
        query = query.replace("UTC_TIMESTAMP() - INTERVAL 1 MINUTE", "UTC_TIMESTAMP()")
        query = query.replace(
            "ON DUPLICATE KEY UPDATE", "ON CONFLICT(message_id) DO UPDATE SET"
        )
        return re.sub(r"= VALUES\((\w+)\)", r"= excluded.\1", query)

    def _rows(self, query="SELECT * FROM giveaway ORDER BY message_id", params=()):
        rows = [dict(r) for r in self.c.execute(query, params)]
        for row in rows:
            if isinstance(row.get("draw_at"), str):
                row["draw_at"] = datetime.fromisoformat(row["draw_at"])
        return rows

    def row(self):
        return self._rows()[0]

    async def get(self, query, params=None, retries=3):
        if query == giveaways.TRAINERS_SQL:
            return []
        return self._rows(self._sql(query), params or ())

    async def run(self, query, params=None, retries=3):
        before = self._rows()
        self.c.execute(self._sql(query), [self._value(p) for p in params or ()])
        return sum(1 for row in self._rows() if row not in before)


def _db_cog(users, *rows, **kwargs):
    cog, bot, message, mod_channel = _cog(users, **kwargs)
    db = _Db(*rows)
    bot.db.get_data_from_database = AsyncMock(side_effect=db.get)
    bot.db.execute_query_to_database = AsyncMock(side_effect=db.run)
    bot.user.id = 1000
    message.id = GIVEAWAY
    message.content = ANNOUNCEMENT
    message.add_reaction = AsyncMock()
    message.channel.history = MagicMock(side_effect=lambda **kw: _Users([]))
    mod_channel.fetch_message = AsyncMock(
        return_value=MagicMock(embeds=[], edit=AsyncMock())
    )
    return cog, bot, message, mod_channel, db


def _whispers(interaction):
    return [c.args[0] for c in interaction.followup.send.call_args_list]


async def test_registering_again_a_review_keeps_it_and_its_exclusions():
    row = _review_row(pending_ids="[8]", excluded_ids="[7]")
    cog, _, _, _, db = _db_cog([_user(7), _user(8)], row)
    ctx = _command()
    await cog.sorteio.callback(cog, ctx, texto=LINK)
    assert "já está em revisão" in _said(ctx)
    kept = db.row()
    assert (kept["status"], kept["pending_ids"], kept["excluded_ids"]) == (
        "drawn",
        "[8]",
        "[7]",
    )


async def test_nothing_is_published_from_a_message_that_is_behind():
    cog, _, message, _, db = _db_cog([_user(7), _user(8)], _review_row())
    old = _interaction(MOD, "reroll")
    old.data["custom_id"] += ":" + giveaways.fingerprint("[7]")
    old.message.edit.side_effect = discord.HTTPException(MagicMock(status=503), "x")
    await cog.on_interaction(old)
    assert db.row()["pending_ids"] == "[8]"  # written, but never shown
    click = _interaction(AUTHOR, "publish")
    click.data["custom_id"] += ":" + giveaways.fingerprint("[7]")
    await cog.on_interaction(click)
    message.reply.assert_not_awaited()
    assert "desatualizada" in _whispers(click)[0]
    view = click.message.edit.call_args.kwargs["view"]
    click.data["custom_id"] = view.children[0].custom_id
    await cog.on_interaction(click)
    assert message.reply.call_args.kwargs["content"] == "🎉 <@8>"


async def _interrupted_publication():
    cog, bot, message, _, db = _db_cog([_user(7)], _review_row())
    message.reply.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await cog.on_interaction(_interaction(AUTHOR, "publish"))
    message.reply.side_effect = None
    message.reply.reset_mock()
    return cog, bot, message, db


async def test_a_publication_cut_by_a_restart_is_announced_once():
    cog, _, message, db = await _interrupted_publication()
    await cog.draw_due.coro(cog)
    await cog.draw_due.coro(cog)
    message.reply.assert_awaited_once()
    assert message.reply.call_args.kwargs["content"] == "🎉 <@7>"
    assert db.row()["announcement_reply_id"] == 888
    assert db.row()["pending_ids"] is None


async def test_a_reply_that_already_went_out_is_not_posted_again():
    cog, bot, message, db = await _interrupted_publication()
    embed = cog._announcement_embed(message, db.row(), [7], 2)
    sent = MagicMock(id=999, embeds=[embed])
    sent.author.id = bot.user.id
    sent.reference.message_id = GIVEAWAY
    message.channel.history.side_effect = lambda **kw: _Users([sent])
    await cog.draw_due.coro(cog)
    message.reply.assert_not_awaited()
    assert db.row()["announcement_reply_id"] == 999


async def test_an_unreadable_history_posts_nothing():
    cog, _, message, db = await _interrupted_publication()
    message.channel.history.side_effect = discord.Forbidden(MagicMock(status=403), "x")
    await cog.draw_due.coro(cog)
    message.reply.assert_not_awaited()
    assert db.row()["pending_ids"] == "[7]"


async def test_a_second_publish_click_waits_for_the_first():
    cog, _, message, _, db = _db_cog([_user(7)], _review_row())
    gate = asyncio.Event()

    async def reply(**kwargs):
        await gate.wait()
        raise discord.HTTPException(MagicMock(status=503), "down")

    message.reply.side_effect = reply
    second = _interaction(AUTHOR, "publish")
    clicks = [
        asyncio.create_task(cog.on_interaction(c))
        for c in (_interaction(AUTHOR, "publish"), second)
    ]
    await asyncio.sleep(0.05)
    second.message.edit.assert_not_awaited()  # the buttons stay
    message.reply.side_effect = [SimpleNamespace(id=888)]
    gate.set()
    await asyncio.gather(*clicks)
    assert db.row()["announcement_reply_id"] == 888


async def test_two_campfire_batches_at_once_are_both_kept(monkeypatch):
    cog, _, _, _, db = _db_cog([], _row())
    gate, waiting = asyncio.Event(), []

    async def read(images):
        waiting.append(1)
        name = ["Ana", "Rui"][len(waiting) - 1]
        await gate.wait()
        return [name]

    monkeypatch.setattr(cog_module.campfire, "read_names", read)
    runs = [
        asyncio.create_task(
            cog.campfire_names.callback(cog, _command([_capture()]), texto=LINK)
        )
        for _ in range(2)
    ]
    while len(waiting) < 2:
        await asyncio.sleep(0.01)
    gate.set()
    await asyncio.gather(*runs)
    assert sorted(json.loads(db.row()["campfire_names"])) == ["Ana", "Rui"]


async def test_campfire_names_read_after_a_cancel_are_not_written(monkeypatch):
    cog, _, _, _, db = _db_cog([], _row())

    async def read(images):
        db.c.execute("UPDATE giveaway SET status = 'cancelled'")
        return ["Ana"]

    monkeypatch.setattr(cog_module.campfire, "read_names", read)
    ctx = _command([_capture()])
    await cog.campfire_names.callback(cog, ctx, texto=LINK)
    assert db.row()["campfire_names"] is None
    assert "não entraram" in _said(ctx)


@pytest.mark.parametrize("excluded_as", ["account", "name"])
async def test_an_excluded_person_cannot_return_as_the_other_identity(excluded_as):
    row = _review_row(
        pending_ids=None,
        excluded_ids="[7]" if excluded_as == "account" else '["Ana"]',
        campfire_names='["Ana"]',
    )
    users = [] if excluded_as == "account" else [_user(7, name="Ana")]
    cog, _, message, _, db = _db_cog(users, row)
    message.guild.get_member.side_effect = lambda uid: (
        _user(7, name="Ana") if uid == 7 else None
    )
    assert await cog.start_review(db.row(), reroll=True) == []


async def test_repetir_draws_the_registered_number_of_winners():
    cog, _, _, _, db = _db_cog([_user(i) for i in range(7, 11)], _review_row(winners=3))
    await cog.on_interaction(_interaction(MOD, "reroll"))
    assert len(json.loads(db.row()["pending_ids"])) == 3


def test_pick_takes_every_new_person_before_anyone_leaving():
    for _ in range(100):
        drawn = giveaways.pick([1, 2, 3, 4], 3, avoid=[1, 2, 3])
        assert 4 in drawn and len(set(drawn)) == 3


async def test_two_rerolls_at_once_leave_one_review_that_matches():
    cog, _, _, mod_channel, db = _db_cog(
        [_user(i) for i in range(7, 30)], _review_row()
    )
    seen = db.row()
    first, second = await asyncio.gather(
        cog.start_review(seen, reroll=True), cog.start_review(seen, reroll=True)
    )
    assert second is None
    mod_channel.send.assert_awaited_once()
    assert json.loads(db.row()["pending_ids"]) == first


async def test_a_cancel_that_lost_the_race_does_not_claim_it():
    cog, _, _, _, db = _db_cog([_user(7)], _review_row())
    stale = db.row()
    await cog.on_interaction(_interaction(AUTHOR, "publish"))
    late = _interaction(MOD, "stop")
    await cog._stop(late, stale)
    late.message.edit.assert_not_awaited()
    assert _whispers(late) == ["Esta revisão acabou de mudar."]

    cog, bot, _, _ = _cog([], row=_row(), changed=0)
    ctx = _command()
    await cog.cancelar.callback(cog, ctx, texto=LINK)
    assert "mudou entretanto" in _said(ctx)


async def test_repetir_with_nobody_says_so():
    cog, _, _, _, _ = _db_cog([], _review_row(pending_ids=None, participants=0))
    click = _interaction(MOD, "reroll")
    await cog.on_interaction(click)
    assert _whispers(click) == ["Não há mais ninguém para tirar."]


async def test_newer_draws_do_not_hide_an_open_one():
    rows = [_row(created_at="2026-12-01")]
    rows += [
        _row(message_id=i, status="drawn", winner_ids="[1]", drawn_at=f"2026-12-1{i}")
        for i in range(1, 8)
    ]
    listed = await _Db(*rows).get(giveaways.RECENT_SQL)
    assert [r["message_id"] for r in listed] == [7, 6, 5, 4, 3, GIVEAWAY]


async def test_a_wrong_link_does_not_fall_back_to_the_only_giveaway():
    cog, bot, _, _ = _cog([], recent=[_row()])
    ctx = _command()
    await cog.cancelar.callback(cog, ctx, texto="https://discord.com/channels/1/2/3")
    assert "Sorteio não encontrado" in _said(ctx)
    bot.db.execute_query_to_database.assert_not_awaited()


async def test_a_renamed_emoji_still_counts():
    cog, _, message, _ = _cog([_user(1)])
    message.reactions[1].emoji = "<:pikanovo:596741274178945036>"
    _, ids, _ = await cog.participants(_row())
    assert ids == [1]


async def test_no_draw_without_the_trainer_names():
    cog, bot, _, _ = _cog([_user(7)])
    bot.db.get_data_from_database.side_effect = RuntimeError("down")
    with pytest.raises(RuntimeError):
        await cog.entries(_row())


async def test_missing_permissions_are_reported_once():
    cog, bot, message, mod_channel = _cog([_user(7)])
    message.channel.fetch_message.side_effect = discord.Forbidden(
        MagicMock(status=403), "Missing Access"
    )
    await _tick(cog, bot, giveaways.DUE_SQL, _row())
    await cog.draw_due.coro(cog)
    mod_channel.send.assert_awaited_once()
    assert str(bot.utility.log_to_file.call_args_list).count("ERROR") == 1


def test_a_name_inside_another_word_is_not_replaced():
    assert cog_module._who_to_replace(_ctx(), "Mariana", ["Ana", "Rui"]) is None
    assert cog_module._who_to_replace(_ctx(), "scooby jew", ["ScoobyJew", "Rui"]) == [
        "ScoobyJew"
    ]


async def test_registering_a_past_time_warns():
    cog, _, message, _, _ = _db_cog([])
    message.guild.id, message.channel.id = 1, 2
    ctx = _command()
    await cog.sorteio.callback(cog, ctx, texto=f"{LINK} <t:1000000000:f>")
    assert "já passou" in _said(ctx)
