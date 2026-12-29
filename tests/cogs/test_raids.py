"""Tests for cogs.raids: what each button answers."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs import raids as raids_cog
from cogs.raids import Raids, StartModal, asks_for_groups
from modules import raid_feed
from modules.config import Config
from modules.raid_board import Group, GroupClosed, GroupTaken, RaidGone
from tests.raid_data import NOW, egg, raid


@pytest.fixture
def cog(monkeypatch):
    monkeypatch.setattr(Config, "RAID_BOARD_CHANNELS", {"leiria": 99})
    monkeypatch.setattr(raids_cog, "time", MagicMock(time=lambda: NOW))
    poliswag = MagicMock()
    poliswag.user.id = 1
    board = poliswag.raid_board
    group = Group(thread=5, raid=raid(), start=NOW + 720, people={"10": "go"})
    board.group.side_effect = lambda thread: {5: group}.get(thread) or _closed()
    board.group_at.return_value = None
    board.open_groups.return_value = [group]
    board.current = AsyncMock(return_value=[raid(), egg()])
    for method in ("open", "join", "move"):
        setattr(board, method, AsyncMock(return_value=group))
    board.leave = AsyncMock()
    board.set_start = AsyncMock()
    return Raids(poliswag)


def _closed():
    raise GroupClosed


def _press(custom_id, user_id=10, values=None):
    interaction = MagicMock()
    interaction.data = {"custom_id": custom_id, "values": values or []}
    interaction.user.id = user_id
    state = SimpleNamespace(done=False)

    async def respond(*_args, **_options):
        state.done = True

    for method in ("defer", "send_message", "send_modal"):
        setattr(interaction.response, method, AsyncMock(side_effect=respond))
    interaction.response.is_done = lambda: state.done
    interaction.followup.send = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    return interaction


def _said(interaction):
    for call in (
        interaction.followup.send,
        interaction.response.send_message,
        interaction.edit_original_response,
    ):
        if call.await_args:
            view = call.await_args.kwargs["view"]
            return "\n".join(
                item.content
                for item in view.walk_children()
                if isinstance(item, discord.ui.TextDisplay)
            )
    return None


async def test_other_buttons_are_not_ours(cog):
    for data in ({"custom_id": "AlertasLeiria"}, None, {"custom_id": "raid:nada:1"}):
        interaction = _press("x")
        interaction.data = data
        await cog.on_interaction(interaction)
        interaction.response.defer.assert_not_awaited()
        interaction.followup.send.assert_not_awaited()


async def test_a_boss_shows_its_gyms_to_that_person_only(cog):
    interaction = _press("raid:boss:leiria:5-642-143-0-0")
    await cog.on_interaction(interaction)
    interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
    assert "1 Gym agora" in _said(interaction)
    assert interaction.followup.send.await_args.kwargs["ephemeral"] is True


async def test_a_boss_that_left(cog):
    interaction = _press("raid:boss:leiria:5-1-0-0-0")
    await cog.on_interaction(interaction)
    assert "já acabou" in _said(interaction)


async def test_choosing_a_gym_opens_the_group(cog):
    interaction = _press("raid:gym:leiria:0", values=["gym1.16:1"])
    await cog.on_interaction(interaction)
    cog.board.open.assert_awaited_once_with("gym1.16:1", interaction.user)
    assert "<#5>" in _said(interaction)


async def test_the_buttons_of_the_group(cog):
    for custom_id, how in (
        ("raid:join:5", None),
        ("raid:go:5", "go"),
        ("raid:remote:5", "remote"),
    ):
        interaction = _press(custom_id)
        await cog.on_interaction(interaction)
        cog.board.join.assert_awaited_with(5, interaction.user, how=how)
    interaction = _press("raid:leave:5")
    await cog.on_interaction(interaction)
    cog.board.leave.assert_awaited_once_with(5, interaction.user)


@pytest.mark.parametrize("action", ["time:5", "next:5", "move:5:0"])
async def test_only_people_of_the_group_change_it(cog, action):
    interaction = _press(f"raid:{action}", user_id=77, values=["b:1"])
    await cog.on_interaction(interaction)
    assert "Carrega primeiro" in _said(interaction)
    cog.board.move.assert_not_awaited()
    interaction.response.send_modal.assert_not_awaited()


async def test_the_next_raid_leaves_out_gyms_with_a_group(cog):
    cog.board.group_at.side_effect = lambda key: key == raid().key or None
    interaction = _press("raid:next:5")
    await cog.on_interaction(interaction)
    view = interaction.followup.send.await_args.kwargs["view"]
    (select,) = [i for i in view.walk_children() if isinstance(i, discord.ui.Select)]
    assert [option.label for option in select.options] == ["Fonte Luminosa"]
    cog.board.current.assert_awaited_once_with("leiria")


async def test_no_next_raid(cog):
    cog.board.current.return_value = []
    interaction = _press("raid:next:5")
    await cog.on_interaction(interaction)
    assert "não há outra raid" in _said(interaction)


async def test_moving(cog):
    interaction = _press("raid:move:5:0", values=["b:1"])
    await cog.on_interaction(interaction)
    cog.board.move.assert_awaited_once_with(5, "b:1")
    assert "Skatepark" in _said(interaction)


@pytest.mark.parametrize(
    "error, text",
    [
        (RaidGone(), "já acabou"),
        (GroupClosed(), "já fechou"),
        (GroupTaken(8), "<#8>"),
        (KeyError("bug"), "Tenta outra vez"),
    ],
)
async def test_every_failure_gets_an_answer(cog, error, text):
    cog.board.move.side_effect = error
    interaction = _press("raid:move:5:0", values=["b:1"])
    await cog.on_interaction(interaction)
    assert text in _said(interaction)
    logged = cog.poliswag.utility.log_to_file.called
    assert logged is isinstance(error, KeyError)


class TestTime:
    async def _submit(self, cog, text):
        interaction = _press("x")
        modal = StartModal(cog.board, cog.board.group(5))
        assert modal.hour.default == raid_feed.clock(NOW + 720)
        modal.hour._value = text
        await modal.on_submit(interaction)
        return interaction

    async def test_a_good_time(self, cog):
        await self._submit(cog, "14:30")
        thread, start = cog.board.set_start.await_args.args
        assert (thread, raid_feed.clock(start)) == (5, "14:30")

    async def test_a_time_after_the_raid(self, cog):
        interaction = await self._submit(cog, "18:00")
        cog.board.set_start.assert_not_awaited()
        said = interaction.response.send_message.await_args.args[0]
        assert "entre as 14:13 e as 14:48" in said

    async def test_the_group_closed_meanwhile(self, cog):
        cog.board.set_start.side_effect = GroupClosed
        interaction = await self._submit(cog, "14:30")
        assert "já fechou" in interaction.followup.send.await_args.args[0]


class TestSystemLines:
    def _line(self, kind, channel_id=99, parent_id=None, author=1):
        message = MagicMock(type=kind, delete=AsyncMock())
        message.author.id = author
        message.channel = SimpleNamespace(id=channel_id, parent_id=parent_id)
        return message

    async def test_the_bots_own_lines_go(self, cog):
        kinds = discord.MessageType
        for message in (
            self._line(kinds.thread_created),
            self._line(kinds.pins_add, channel_id=5, parent_id=99),
        ):
            await cog.on_message(message)
            message.delete.assert_awaited_once()

    async def test_everything_else_stays(self, cog):
        kinds = discord.MessageType
        for message in (
            self._line(kinds.thread_created, author=2),
            self._line(kinds.thread_created, channel_id=3),
            self._line(kinds.pins_add, channel_id=3),
            self._line(kinds.default),
            self._line(kinds.default, channel_id=5, parent_id=99),
        ):
            await cog.on_message(message)
            message.delete.assert_not_awaited()


class TestWhereAreYou:
    @pytest.mark.parametrize(
        "text",
        [
            "Onde andam?",
            "Por onde andam agora?",
            "onde estão",
            "Onde estão e em que direção?",
            "alguém a fazer raids no centro ?",
            "malta alguém hoje estará  a fazer raids às 20:30 ?",
            "Andam a fazer raids?",
        ],
    )
    def test_questions(self, text):
        assert asks_for_groups(text)

    @pytest.mark.parametrize(
        "text",
        [
            "onde andam os Dratini?",
            "Alguém já teve sorte em encontrar raids da Espeon?",
            "O mega metagross não está em raids?",
            "Já fiz as raids todas",
            "onde está a loja?",
            "",
        ],
    )
    def test_other_talk(self, text):
        assert not asks_for_groups(text)

    def _asked(self, cog, channel_id=Config.CONVIVIO_CHANNEL_ID, mentions=()):
        message = MagicMock(content="Onde andam?", reply=AsyncMock())
        message.author.id, message.author.bot = 10, False
        message.channel.id = channel_id
        message.mentions = list(mentions)
        return message

    async def test_one_answer_in_half_an_hour(self, cog, monkeypatch):
        first, second, third = (self._asked(cog) for _ in range(3))
        await cog.on_message(first)
        await cog.on_message(second)
        assert "Skatepark" in first.reply.await_args.args[0]
        assert first.reply.await_args.kwargs["mention_author"] is False
        second.reply.assert_not_awaited()
        monkeypatch.setattr(raids_cog.time, "time", lambda: NOW + 1800)
        await cog.on_message(third)
        third.reply.assert_awaited_once()

    async def test_silent_without_groups_and_the_next_question_counts(self, cog):
        groups = cog.board.open_groups.return_value
        cog.board.open_groups.return_value = []
        quiet = self._asked(cog)
        await cog.on_message(quiet)
        quiet.reply.assert_not_awaited()
        cog.board.open_groups.return_value = groups
        answered = self._asked(cog)
        await cog.on_message(answered)
        answered.reply.assert_awaited_once()

    async def test_not_elsewhere_not_for_a_tag_not_when_off(self, cog, monkeypatch):
        messages = [
            self._asked(cog, channel_id=3),
            self._asked(cog, mentions=[cog.poliswag.user]),
        ]
        for message in messages:
            await cog.on_message(message)
        monkeypatch.setattr(Config, "RAID_BOARD_CHANNELS", {})
        messages.append(self._asked(cog))
        await cog.on_message(messages[-1])
        for message in messages:
            message.reply.assert_not_awaited()


async def test_a_deleted_chat_is_forgotten(cog):
    await cog.on_raw_thread_delete(MagicMock(thread_id=5))
    cog.board.forget.assert_called_once_with(5)


def test_the_clock_of_these_tests():
    assert time.strftime("%H", time.gmtime(NOW)) == "14"
    assert raid_feed.clock(NOW) == "14:13"
