"""Tests for Poliswag.get_channels independent resolution."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pymysql
import pytest

from main import Poliswag
from modules.config import Config


def _make_bot(monkeypatch, ids):
    bot = Poliswag.__new__(Poliswag)
    bot.utility = MagicMock()
    bot.utility.log_to_file = MagicMock()
    bot.fetch_channel = AsyncMock()
    for attr in (
        "QUEST_CHANNEL",
        "CONVIVIO_CHANNEL",
        "MOD_CHANNEL",
        "ACCOUNTS_CHANNEL",
        "TRAP_CHANNEL",
        "EVENT_PANEL_CHANNEL",
    ):
        setattr(bot, attr, None)
    bot._channels_to_retry = set()
    monkeypatch.setattr(Config, "QUEST_CHANNEL_ID", ids.get("QUEST_CHANNEL", 1))
    monkeypatch.setattr(Config, "CONVIVIO_CHANNEL_ID", ids.get("CONVIVIO_CHANNEL", 2))
    monkeypatch.setattr(Config, "MOD_CHANNEL_ID", ids.get("MOD_CHANNEL", 3))
    monkeypatch.setattr(Config, "ACCOUNTS_CHANNEL_ID", ids.get("ACCOUNTS_CHANNEL", 4))
    monkeypatch.setattr(Config, "TRAP_CHANNEL_ID", ids.get("TRAP_CHANNEL", 5))
    monkeypatch.setattr(
        Config, "EVENT_PANEL_CHANNEL_ID", ids.get("EVENT_PANEL_CHANNEL", 6)
    )
    return bot


def _discord_error(kind, message="boom"):
    response = MagicMock(status=403)
    if kind == "forbidden":
        return discord.Forbidden(response, message)
    if kind == "notfound":
        response.status = 404
        return discord.NotFound(response, message)
    return discord.HTTPException(response, message)


@pytest.mark.asyncio
async def test_first_fetch_failure_still_resolves_later_channels(monkeypatch):
    bot = _make_bot(monkeypatch, {})
    sentinel = object()
    bot.fetch_channel = AsyncMock(
        side_effect=[
            _discord_error("forbidden"),
            sentinel,
            sentinel,
            sentinel,
            sentinel,
            sentinel,
        ]
    )
    await bot.get_channels()
    assert bot.QUEST_CHANNEL is None
    assert bot.CONVIVIO_CHANNEL is sentinel
    assert bot.fetch_channel.await_count == 6
    logged = " ".join(str(c.args) for c in bot.utility.log_to_file.call_args_list)
    assert "QUEST_CHANNEL" in logged


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["forbidden", "notfound", "http"])
async def test_each_lookup_failure_clears_and_continues(monkeypatch, kind):
    bot = _make_bot(monkeypatch, {})
    channels = [object() for _ in range(6)]
    bot.fetch_channel = AsyncMock(
        side_effect=[
            channels[0],
            _discord_error(kind),
            channels[2],
            channels[3],
            channels[4],
            channels[5],
        ]
    )
    await bot.get_channels()
    assert bot.QUEST_CHANNEL is channels[0]
    assert bot.CONVIVIO_CHANNEL is None
    assert bot.MOD_CHANNEL is channels[2]
    assert bot.fetch_channel.await_count == 6


@pytest.mark.asyncio
async def test_unset_ids_clear_and_continue(monkeypatch):
    bot = _make_bot(
        monkeypatch,
        {"QUEST_CHANNEL": 0, "CONVIVIO_CHANNEL": 2, "MOD_CHANNEL": 0},
    )
    bot.QUEST_CHANNEL = MagicMock()
    bot.MOD_CHANNEL = MagicMock()
    resolved = object()
    bot.fetch_channel = AsyncMock(return_value=resolved)
    await bot.get_channels()
    assert bot.QUEST_CHANNEL is None
    assert bot.CONVIVIO_CHANNEL is resolved
    assert bot.MOD_CHANNEL is None


@pytest.mark.asyncio
async def test_reconnect_failure_clears_previously_resolved_channel(monkeypatch):
    bot = _make_bot(monkeypatch, {})
    first = object()
    bot.fetch_channel = AsyncMock(return_value=first)
    await bot.get_channels()
    assert bot.QUEST_CHANNEL is first
    bot.fetch_channel = AsyncMock(
        side_effect=[_discord_error("notfound")] + [object() for _ in range(5)]
    )
    await bot.get_channels()
    assert bot.QUEST_CHANNEL is None
    assert bot.CONVIVIO_CHANNEL is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        _discord_error("http"),
        aiohttp.ServerDisconnectedError(),
        ConnectionResetError("reset"),
        TimeoutError(),
    ],
)
async def test_a_passing_failure_keeps_the_channel_and_is_retried(monkeypatch, error):
    bot = _make_bot(monkeypatch, {})
    first = object()
    bot.fetch_channel = AsyncMock(return_value=first)
    await bot.get_channels()

    others = [object() for _ in range(5)]
    bot.fetch_channel = AsyncMock(side_effect=[error, *others])
    await bot.get_channels()
    assert bot.QUEST_CHANNEL is first
    assert bot.EVENT_PANEL_CHANNEL is others[-1]

    fresh = object()
    bot.fetch_channel = AsyncMock(return_value=fresh)
    await bot.retry_channels()
    await bot.retry_channels()  # nothing is missing any more
    bot.fetch_channel.assert_awaited_once_with(1)
    assert bot.QUEST_CHANNEL is fresh


@pytest.mark.asyncio
async def test_a_channel_that_is_gone_is_not_retried(monkeypatch):
    bot = _make_bot(monkeypatch, {})
    bot.fetch_channel = AsyncMock(side_effect=_discord_error("notfound"))
    await bot.get_channels()
    bot.fetch_channel.reset_mock()
    await bot.retry_channels()
    bot.fetch_channel.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancellation_propagates(monkeypatch):
    bot = _make_bot(monkeypatch, {})
    bot.fetch_channel = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await bot.get_channels()


@pytest.mark.asyncio
async def test_programmer_error_propagates(monkeypatch):
    bot = _make_bot(monkeypatch, {})
    bot.fetch_channel = AsyncMock(side_effect=RuntimeError("programmer bug"))
    with pytest.raises(RuntimeError):
        await bot.get_channels()


@pytest.mark.asyncio
async def test_log_mentions_channel_without_credentials(monkeypatch):
    bot = _make_bot(monkeypatch, {"QUEST_CHANNEL": 12345})
    bot.fetch_channel = AsyncMock(side_effect=_discord_error("forbidden", "no access"))
    await bot.get_channels()
    assert bot.utility.log_to_file.called
    logged_text = " ".join(
        str(a) for c in bot.utility.log_to_file.call_args_list for a in c.args
    )
    assert "QUEST_CHANNEL" in logged_text
    assert "DISCORD_API_KEY" not in logged_text
    assert "token" not in logged_text.lower()


async def test_bot_starts_when_poracle_is_unavailable_and_recovers(mocker):
    # Only the three established required schemas connect during construction.
    from modules.database_connector import DatabaseConnector

    connection = MagicMock()
    connect_shared = mocker.patch.object(
        DatabaseConnector, "connect_to_db", return_value=connection
    )
    for name in (
        "RoleManager Utility ScannerStatus ScannerManager ImageGenerator QuestSearch "
        "EventManager EventStats QuestExporter MegaExporter AccountMonitor PoracleClient "
        "DeviceManager PageViewStats TradePlayerStore TradeStats LureWatcher StackRecovery "
        "AccountGuard EventNotices TradeAnnouncer TradeDM TradeDigest HundoAlerts "
        "ShinyOdds ShinyAvailability ShinyAlerts TrackingHealth FortWatcher"
    ).split():
        mocker.patch(f"main.{name}")
    bot = Poliswag()
    assert connect_shared.call_count == 3
    assert bot.poracle_db.db is None

    poracle = MagicMock()
    connect_unit = mocker.patch(
        "modules.database_connector.connect",
        side_effect=[pymysql.MySQLError("poracle unavailable"), poracle],
    )
    with pytest.raises(pymysql.MySQLError, match="poracle unavailable"):
        await bot.poracle_db.unit(lambda conn: None)
    assert await bot.poracle_db.unit(lambda conn: "recovered") == "recovered"
    assert connect_unit.call_count == 2


async def _invoke(monkeypatch, command, text):
    """Run `!command text` through discord.py, up to the error handler."""
    from discord.ext import commands
    from discord.ext.commands.view import StringView

    monkeypatch.setattr(
        commands.Bot, "on_command_error", default := AsyncMock(name="default")
    )
    bot = Poliswag.__new__(Poliswag)
    bot._checks = []
    view = StringView(text)
    ctx = commands.Context(message=MagicMock(), bot=bot, view=view, command=command)
    ctx.send = AsyncMock()
    with pytest.raises(commands.CommandError) as raised:
        await command.prepare(ctx)
    await bot.on_command_error(ctx, raised.value)
    return ctx.send, default


@pytest.mark.parametrize("text", ["sete", '"sete'])
async def test_a_wrong_argument_gets_the_usage(monkeypatch, text):
    from cogs.pokedex import Pokedex

    command = Pokedex(MagicMock()).resumo
    send, default = await _invoke(monkeypatch, command, text)
    description = send.await_args.kwargs["embed"].description
    assert "`!resumo [dias=1]`" in description and "`!help resumo`" in description
    default.assert_not_awaited()


async def test_a_refused_command_stays_silent(monkeypatch):
    # The checks run before the arguments: no usage of a command that is not theirs.
    from discord.ext import commands

    async def track(ctx, *, search_string):
        pass

    command = commands.Command(track, checks=[lambda ctx: False])
    send, default = await _invoke(monkeypatch, command, "")
    send.assert_not_awaited()
    default.assert_awaited_once()


async def test_a_failed_tree_sync_does_not_stop_startup(mocker):
    mocker.patch("main.apply_migrations", new=AsyncMock())
    mocker.patch("main.scan_areas.use")
    mocker.patch("main.scan_areas.refresh", new=AsyncMock())
    mocker.patch("main.EventPanelView")
    mocker.patch("main.FortReviewView")
    bot = MagicMock()
    bot.load_extension = AsyncMock()
    bot.tree.sync = AsyncMock(side_effect=OSError("discord down"))
    await Poliswag.setup_hook(bot)
    bot.utility.log_to_file.assert_called_once()
