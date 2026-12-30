"""Tests for modules.raid_board: the messages it keeps and the groups."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest

from modules import raid_board, raid_feed
from modules.config import Config
from modules.raid_board import GroupClosed, GroupTaken, RaidBoard, RaidGone
from tests.raid_data import NOW, egg, raid


def _http(kind, status):
    return kind(MagicMock(status=status, reason=""), "refused")


class FakeDiscord:
    """The board's channel and its threads, as the bot sees them."""

    def __init__(self):
        self.threads = {}
        self.sent = []  # messages of the board
        self.edits = []  # (message id, keywords)
        self.channel = MagicMock(id=99)
        self.channel.send = AsyncMock(side_effect=self._send)
        self.channel.create_thread = AsyncMock(side_effect=self._create)
        self.channel.get_partial_message = self._partial

    async def _send(self, **options):
        self.sent.append(options)
        return MagicMock(id=500 + len(self.sent))

    def _partial(self, message_id):
        async def edit(**options):
            self.edits.append((message_id, options))

        return MagicMock(edit=AsyncMock(side_effect=edit))

    async def _create(self, **options):
        await asyncio.sleep(0)  # as a request does: others run meanwhile
        thread = MagicMock(id=1000 + len(self.threads), archived=False)
        thread.name = options["name"]
        thread.options = options
        thread.send = AsyncMock(return_value=MagicMock(id=1, pin=AsyncMock()))
        for method in ("add_user", "remove_user", "edit", "delete", "fetch_members"):
            setattr(thread, method, AsyncMock())
        thread.card = MagicMock(edit=AsyncMock())
        thread.get_partial_message = MagicMock(return_value=thread.card)
        self.threads[thread.id] = thread
        return thread

    def get_channel(self, channel_id):
        return self.channel if channel_id == 99 else self.threads.get(channel_id)


@pytest.fixture
def world(monkeypatch, tmp_path):
    monkeypatch.setattr(Config, "STATE_DIR", str(tmp_path))
    monkeypatch.setattr(Config, "RAID_BOARD_CHANNELS", {"leiria": 99})
    clock = MagicMock(time=MagicMock(return_value=NOW))
    monkeypatch.setattr(raid_board, "time", clock)
    server = FakeDiscord()
    server.clock = clock
    server.raids = [raid(), egg()]

    async def read(_db, _now):
        return list(server.raids)

    monkeypatch.setattr(raid_feed, "read_raids", AsyncMock(side_effect=read))
    monkeypatch.setattr(RaidBoard, "_download", AsyncMock(return_value=None))

    def board():
        poliswag = MagicMock()
        poliswag.get_channel = server.get_channel
        poliswag.fetch_channel = AsyncMock(
            side_effect=lambda _id: (_ for _ in ()).throw(_http(discord.NotFound, 404))
        )
        poliswag.fetch_application_emojis = AsyncMock(return_value=[])
        poliswag.create_application_emoji = AsyncMock(
            return_value=discord.PartialEmoji(name="raid", id=1)
        )
        return RaidBoard(poliswag)

    server.new_board = board
    return server


def _person(user_id=10):
    return MagicMock(id=user_id)


KEY = raid().key


class TestBoardMessage:
    async def test_off_without_a_channel(self, world, monkeypatch):
        monkeypatch.setattr(Config, "RAID_BOARD_CHANNELS", {})
        board = world.new_board()
        await board.tick()
        await board.tick()
        assert not world.sent
        board.poliswag.utility.log_to_file.assert_called_once()

    async def test_one_message_then_edits_only_for_a_change(self, world):
        board = world.new_board()
        await board.tick()
        await board.tick()
        assert len(world.sent) == 1 and not world.edits
        assert world.sent[0]["silent"] is True
        assert world.sent[0]["files"][0].filename == "raids.png"

        world.raids.append(raid("b"))  # the same boss: the picture stays
        await board.tick()
        ((message_id, options),) = world.edits
        assert message_id == 501
        assert "attachments" not in options

        world.raids.append(raid("c", pokemon_id=645, name="Landorus"))
        await board.tick()
        assert options is not world.edits[-1][1]
        assert len(world.edits[-1][1]["attachments"]) == 1

    async def test_the_same_message_after_a_restart(self, world):
        await world.new_board().tick()
        await world.new_board().tick()
        assert len(world.sent) == 1
        assert world.edits[0][0] == 501

    async def test_a_deleted_message_is_sent_again(self, world):
        board = world.new_board()
        await board.tick()
        world.channel.get_partial_message = MagicMock(
            return_value=MagicMock(
                edit=AsyncMock(side_effect=_http(discord.NotFound, 404))
            )
        )
        world.raids.append(raid("b"))
        await board.tick()
        await board.tick()
        assert len(world.sent) == 2
        assert world.sent[1]["files"]

    async def test_a_failed_edit_is_tried_again(self, world):
        board = world.new_board()
        await board.tick()
        good = world.channel.get_partial_message
        world.channel.get_partial_message = MagicMock(
            return_value=MagicMock(
                edit=AsyncMock(side_effect=_http(discord.HTTPException, 500))
            )
        )
        world.raids.append(raid("b"))
        with pytest.raises(discord.HTTPException):
            await board.tick()
        world.channel.get_partial_message = good
        await board.tick()
        assert len(world.edits) == 1

    async def test_a_network_error_in_one_zone_does_not_stop_the_others(
        self, world, monkeypatch
    ):
        channels = {"leiria": 98, "marinha": 99}
        monkeypatch.setattr(Config, "RAID_BOARD_CHANNELS", channels)
        broken = MagicMock(id=98)
        broken.send = AsyncMock(side_effect=aiohttp.ClientError("reset"))
        board = world.new_board()
        board.poliswag.get_channel = {98: broken, 99: world.channel}.get
        with pytest.raises(aiohttp.ClientError):
            await board.tick()
        assert board._messages == {"marinha": 501}

    async def test_only_the_configured_zones(self, world, monkeypatch):
        channels = {"marinha": 98, "leiria": 99, "nada": 97}
        monkeypatch.setattr(Config, "RAID_BOARD_CHANNELS", channels)
        marinha = MagicMock(id=98)
        marinha.send = AsyncMock(return_value=MagicMock(id=700))
        board = world.new_board()
        board.poliswag.get_channel = {98: marinha, 99: world.channel}.get
        await board.tick()
        # Each zone in its own channel.
        assert board._messages == {"leiria": 501, "marinha": 700}

    async def test_a_zone_that_fails_does_not_stop_the_others(self, world, monkeypatch):
        channels = {"leiria": 98, "marinha": 99}
        monkeypatch.setattr(Config, "RAID_BOARD_CHANNELS", channels)
        board = world.new_board()  # channel 98 does not exist
        with pytest.raises(discord.NotFound):
            await board.tick()
        assert board._messages == {"marinha": 501}

    async def test_an_emoji_discord_refuses_waits_for_the_retry(
        self, world, monkeypatch
    ):
        monkeypatch.setattr(RaidBoard, "_download", AsyncMock(return_value=b"png"))
        monkeypatch.setattr(raid_board, "draw_banner", MagicMock(return_value=b"png"))
        board = world.new_board()
        create = board.poliswag.create_application_emoji
        create.side_effect = _http(discord.HTTPException, 400)
        await board.tick()
        await board.tick()
        assert create.await_count == 2  # the boss and the egg, one time each
        assert len(world.sent) == 1
        world.clock.time.return_value = NOW + raid_board.ART_RETRY
        create.side_effect = None
        await board.tick()
        await board.tick()
        assert create.await_count == 4

    async def test_a_picture_without_a_boss_is_drawn_again(self, world, monkeypatch):
        # The DNS was away for a minute on 2026-12-29 and Lugia stayed missing.
        draw = MagicMock(return_value=b"png")
        monkeypatch.setattr(raid_board, "draw_banner", draw)
        world.raids = [raid(end=NOW + 9000)]
        board = world.new_board()
        await board.tick()
        await board.tick()
        assert [call.args[2] for call in draw.call_args_list] == [[]]
        monkeypatch.setattr(RaidBoard, "_download", AsyncMock(return_value=b"art"))
        world.clock.time.return_value = NOW + raid_board.ART_RETRY
        await board.tick()
        world.clock.time.return_value = NOW + 2 * raid_board.ART_RETRY
        await board.tick()
        assert [call.args[2] for call in draw.call_args_list] == [[], [b"art"]]


class TestGroups:
    async def test_the_first_person_opens_the_chat(self, world):
        board = world.new_board()
        group = await board.open(KEY, _person())
        thread = world.threads[group.thread]
        assert thread.options["name"] == "Thundurus (Therian) · Skatepark"
        assert thread.options["type"] is discord.ChannelType.public_thread
        thread.add_user.assert_awaited_once()
        thread.send.return_value.pin.assert_awaited_once()
        assert group.people == {"10": "go"}

    async def test_the_board_shows_the_new_group(self, world):
        board = world.new_board()
        await board.tick()
        await board.open(KEY, _person())
        await asyncio.gather(*board._updates)
        ((_message_id, options),) = world.edits
        assert "Entrar" in str(options["view"].to_components())

    async def test_a_board_that_cannot_be_edited_does_not_stop_a_group(self, world):
        board = world.new_board()
        world.channel.send.side_effect = _http(discord.HTTPException, 500)
        group = await board.open(KEY, _person())
        await asyncio.gather(*board._updates)
        assert board.groups == {group.thread: group}
        assert board.poliswag.utility.log_to_file.call_args.args[1] == "WARNING"

    async def test_two_people_at_the_same_moment_get_one_chat(self, world):
        board = world.new_board()
        first, second = await asyncio.gather(
            board.open(KEY, _person(10)), board.open(KEY, _person(11))
        )
        assert first is second
        assert len(world.threads) == 1
        assert first.people == {"10": "go", "11": "go"}

    async def test_a_raid_that_is_over_opens_nothing(self, world):
        board = world.new_board()
        world.clock.time.return_value = NOW + 2100 - 299
        with pytest.raises(RaidGone):
            await board.open(KEY, _person())
        assert not world.threads

    async def test_a_chat_without_its_card_is_not_left_behind(self, world):
        board = world.new_board()
        create = world.channel.create_thread.side_effect

        async def broken(**options):
            thread = await create(**options)
            thread.send.side_effect = _http(discord.HTTPException, 500)
            return thread

        world.channel.create_thread.side_effect = broken
        with pytest.raises(discord.HTTPException):
            await board.open(KEY, _person())
        world.threads[1000].delete.assert_awaited_once()
        assert not board.groups

    async def test_entering_again_keeps_remote(self, world):
        board = world.new_board()
        group = await board.open(KEY, _person())
        await board.join(group.thread, _person(), how="remote")
        await board.join(group.thread, _person(), how=None)
        assert group.people == {"10": "remote"}
        await board.join(group.thread, _person(), how="go")
        assert group.people == {"10": "go"}

    async def test_leaving(self, world):
        board = world.new_board()
        group = await board.open(KEY, _person())
        await board.leave(group.thread, _person())
        assert group.people == {}
        world.threads[group.thread].remove_user.assert_awaited_once()
        # The chat is still there for the next person who chooses this Gym.
        assert await board.open(KEY, _person(11)) is group

    async def test_only_groups_with_people_and_time_left_are_offered(self, world):
        board = world.new_board()
        group = await board.open(KEY, _person())
        assert board.open_groups() == board.open_groups("leiria") == [group]
        assert board.open_groups("marinha") == []
        world.clock.time.return_value = raid().end
        assert board.open_groups() == []
        world.clock.time.return_value = NOW
        await board.leave(group.thread, _person())
        assert board.open_groups() == []

    async def test_who_only_writes_in_the_chat_is_counted(self, world):
        board = world.new_board()
        board.poliswag.user.id = 1
        await board.tick()
        group = await board.open(KEY, _person())
        thread = world.threads[group.thread]
        thread.fetch_members.return_value = [_person(1), _person(10), _person(11)]
        await board.tick()
        assert group.unconfirmed == ["11"]

        await board.join(group.thread, _person(11))
        assert not group.unconfirmed
        await board.leave(group.thread, _person(11))
        assert not group.unconfirmed  # not one more minute "no chat"

        # Nobody confirmed, but somebody is there: still a group to offer.
        await board.leave(group.thread, _person(10))
        assert not board.open_groups()
        thread.fetch_members.return_value = [_person(1), _person(12)]
        await board.tick()
        assert board.open_groups() == [group]

    async def test_a_chat_a_moderator_archived_stays_archived(self, world):
        board = world.new_board()
        await board.tick()
        group = await board.open(KEY, _person())
        await board.tick()
        thread = world.threads[group.thread]
        thread.archived = True
        thread.edit.reset_mock()
        await board.tick()
        thread.edit.assert_not_awaited()

    async def test_a_new_time_is_said_in_the_chat(self, world):
        board = world.new_board()
        group = await board.open(KEY, _person())
        await board.set_start(group.thread, NOW + 1000)
        thread = world.threads[group.thread]
        assert "Nova hora: **14:30**" in thread.send.await_args.args[0]
        thread.card.edit.assert_awaited()

    async def test_unknown_group(self, world):
        board = world.new_board()
        for call in (
            board.join(5, _person()),
            board.leave(5, _person()),
            board.set_start(5, NOW),
            board.move(5, KEY),
        ):
            with pytest.raises(GroupClosed):
                await call

    async def test_groups_survive_a_restart(self, world):
        group = await world.new_board().open(KEY, _person())
        again = world.new_board()
        assert again.group(group.thread) == group
        assert again.group_at(KEY).raid == raid()

    async def test_a_damaged_group_in_the_file_is_dropped(self, world, tmp_path):
        (tmp_path / "raid-board.json").write_text(
            '{"groups": [{"thread": 1}, {"thread": 2, "raid": {}, "start": 1}]}'
        )
        assert world.new_board().groups == {}

    async def test_a_chat_a_moderator_deleted(self, world):
        board = world.new_board()
        group = await board.open(KEY, _person())
        world.threads.clear()
        with pytest.raises(GroupClosed):
            await board.join(group.thread, _person(11))
        assert not board.groups
        # The Gym is free: the next person opens a new chat.
        await board.open(KEY, _person(11))
        assert len(board.groups) == 1


class TestMove:
    async def test_the_same_chat_goes_to_the_next_gym(self, world):
        board = world.new_board()
        group = await board.open(KEY, _person())
        await board.move(group.thread, egg().key)
        thread = world.threads[group.thread]
        assert group.raid == egg()
        assert group.start >= egg().battle
        assert group.people == {"10": "go"}
        assert "Fonte Luminosa" in thread.send.await_args.args[0]
        thread.edit.assert_awaited_with(name="Ovo 5★ · Fonte Luminosa")
        assert board.group_at(KEY) is None
        assert len(world.threads) == 1

    async def test_not_to_a_gym_that_has_a_group(self, world):
        board = world.new_board()
        group = await board.open(KEY, _person())
        other = await board.open(egg().key, _person(11))
        with pytest.raises(GroupTaken) as taken:
            await board.move(group.thread, egg().key)
        assert taken.value.thread == other.thread
        assert group.raid == raid()

    async def test_the_third_name_in_ten_minutes_waits(self, world):
        stops = [raid(f"g{n}", gym=f"Gym {n}") for n in range(3)]
        world.raids += stops
        board = world.new_board()
        group = await board.open(KEY, _person())
        for stop in stops:
            await board.move(group.thread, stop.key)
        edit = world.threads[group.thread].edit
        assert edit.await_count == 2
        assert group.name.endswith("Gym 1")
        await board.tick()
        assert edit.await_count == 2
        world.clock.time.return_value = NOW + 601
        await board.tick()
        edit.assert_awaited_with(name="Thundurus (Therian) · Gym 2")
        assert group.name == group.title

    async def test_a_rename_that_hangs_does_not_stop_the_group(
        self, world, monkeypatch
    ):
        monkeypatch.setattr(raid_board, "_RENAME_TIMEOUT", 0.01)
        board = world.new_board()
        group = await board.open(KEY, _person())

        async def hang(**_options):
            await asyncio.sleep(5)

        world.threads[group.thread].edit.side_effect = hang
        await board.move(group.thread, egg().key)
        assert group.raid == egg()
        assert group.name != group.title  # still to do


class TestKeep:
    async def test_the_groups_are_kept_while_the_scanner_is_down(self, world):
        board = world.new_board()
        group = await board.open(KEY, _person())
        edit = world.threads[group.thread].edit
        raid_feed.read_raids.side_effect = RuntimeError("scanner down")
        world.clock.time.return_value = raid().end + 1800
        sent, edits = len(world.sent), len(world.edits)
        with pytest.raises(RuntimeError, match="scanner down"):
            await board.tick()
        edit.assert_awaited_once_with(archived=True, locked=True)
        assert not board.groups
        # The zone messages are not redrawn from stale raids.
        assert (len(world.sent), len(world.edits)) == (sent, edits)

    async def test_a_network_error_does_not_stop_the_other_groups(self, world):
        board = world.new_board()
        first = await board.open(KEY, _person())
        second = await board.open(egg().key, _person())
        world.clock.time.return_value = egg().end + 1800
        world.raids = []
        world.threads[first.thread].edit.side_effect = aiohttp.ClientError("reset")
        await board.tick()
        assert list(board.groups) == [first.thread]
        world.threads[second.thread].edit.assert_awaited_once()

    async def test_an_egg_that_opens_shows_its_boss(self, world):
        board = world.new_board()
        group = await board.open(egg().key, _person())
        opened = raid(
            "gym2.16", gym="Fonte Luminosa", battle=egg().battle, end=egg().end
        )
        world.raids = [opened]
        world.clock.time.return_value = opened.battle + 30
        await board.tick()
        assert group.raid == opened
        thread = world.threads[group.thread]
        thread.edit.assert_awaited_with(name="Thundurus (Therian) · Fonte Luminosa")
        thread.card.edit.assert_awaited()

    async def test_the_card_is_not_sent_again_without_a_change(self, world):
        board = world.new_board()
        group = await board.open(KEY, _person())
        edits = world.threads[group.thread].card.edit
        before = edits.await_count
        await board.tick()
        await board.tick()
        assert edits.await_count == before

    async def test_half_an_hour_after_the_raid_the_chat_closes(self, world):
        board = world.new_board()
        group = await board.open(KEY, _person())
        edit = world.threads[group.thread].edit
        world.raids = []
        world.clock.time.return_value = raid().end + 1799
        await board.tick()
        edit.assert_not_awaited()
        world.clock.time.return_value = raid().end + 1800
        await board.tick()
        edit.assert_awaited_once_with(archived=True, locked=True)
        assert not board.groups

    async def test_a_deleted_card_is_sent_again(self, world):
        board = world.new_board()
        group = await board.open(KEY, _person())
        thread = world.threads[group.thread]
        thread.card.edit.side_effect = _http(discord.NotFound, 404)
        thread.send.return_value = MagicMock(id=77)
        await board.join(group.thread, _person(11))
        assert group.card == 77

    async def test_one_group_that_fails_does_not_stop_the_others(self, world):
        board = world.new_board()
        first = await board.open(KEY, _person())
        second = await board.open(egg().key, _person())
        world.clock.time.return_value = egg().end + 1800
        world.raids = []
        world.threads[first.thread].edit.side_effect = _http(discord.HTTPException, 500)
        await board.tick()
        assert list(board.groups) == [first.thread]
        world.threads[second.thread].edit.assert_awaited_once()


class TestCurrent:
    async def test_reads_again_after_a_restart_only(self, world):
        board = world.new_board()
        await board.current("leiria")
        await board.current("leiria")
        assert raid_feed.read_raids.await_count == 1
        world.clock.time.return_value = NOW + 91
        await board.current("leiria")
        assert raid_feed.read_raids.await_count == 2

    async def test_without_a_zone_means_the_boards_zones(self, world):
        world.raids.append(raid("x", area="marinha"))
        board = world.new_board()
        assert {r.area for r in await board.current()} == {"leiria"}
