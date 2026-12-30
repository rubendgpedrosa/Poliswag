"""Discord or network trouble never stops the map's self-healing, and the
ladder's timed exceptions, with the real session guard."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from modules import owner_alert
from modules.config import Config
from modules.device_manager import DeviceManager
from modules.scanner_status import ScannerStatus
from modules.scheduler import NETWORK_ERROR_AFTER, Step, StepRunner
from modules.stack_recovery import StackRecovery


def poliswag():
    bot = MagicMock()
    bot.MOD_CHANNEL = MagicMock()
    bot.device_manager.restart_scanner_apps = AsyncMock(return_value=True)
    bot.device_manager.remember_working_version = AsyncMock()
    bot.device_manager.phone_health = AsyncMock(return_value=("healthy", "ok"))
    return bot


def levels(bot):
    return [c.args[1] for c in bot.utility.log_to_file.call_args_list]


class Ladder:
    """The real ladder and guard over made-up Dragonite / rotom-ng answers."""

    def __init__(self, mocker):
        self.now = 1_000_000.0
        self.data_stale = True
        self.accounts = {"in_use": 0}
        self.devices = {"devices": [{"worker_in_use_count": 0}]}
        mocker.patch.object(Config, "IS_PRODUCTION", True)
        mocker.patch.object(Config, "RECREATE_SERVICES", "dragonite rotom-ng")
        mocker.patch("modules.stack_recovery.time.time", side_effect=lambda: self.now)
        mocker.patch("modules.stack_recovery.asyncio.sleep", new=AsyncMock())
        mocker.patch("modules.stack_recovery.fetch_data", side_effect=self.fetch)
        self.post = mocker.patch(
            "modules.stack_recovery.post_scanner_status", new=AsyncMock()
        )
        self.sr = StackRecovery(poliswag())
        mocker.patch.object(
            self.sr, "get_auto_recreate_enabled", new=AsyncMock(return_value=True)
        )
        self.recreate = mocker.patch.object(
            self.sr, "recreate_services", new=AsyncMock(return_value=True)
        )

    async def fetch(self, key, **_kwargs):
        return self.accounts if key == "account_status" else self.devices

    async def run(self, minutes, all_red, workers):
        for _ in range(minutes + 1):
            await self.sr.observe(all_red, workers, data_stale=self.data_stale)
            self.now += 60

    def deferred_notices(self):
        return [c for c in self.post.await_args_list if "adiado" in c.args[2].title]


@pytest.mark.parametrize(
    ("dead", "all_red", "workers"),
    [("dragonite", None, 1), ("rotom-ng", True, None)],
)
async def test_only_the_dead_service_is_recreated(mocker, dead, all_red, workers):
    ladder = Ladder(mocker)

    async def recreate(only):
        # It answers again once recreated.
        ladder.accounts = {"in_use": 0}
        ladder.devices = {"devices": []}
        return True

    ladder.recreate.side_effect = recreate
    if dead == "dragonite":
        ladder.accounts = None
    else:
        ladder.devices = None
    await ladder.run(14, all_red, workers)
    ladder.recreate.assert_not_awaited()
    await ladder.run(3, all_red, workers)
    ladder.recreate.assert_awaited_once_with([dead])
    ladder.sr.poliswag.device_manager.restart_scanner_apps.assert_awaited_once()
    assert len(ladder.deferred_notices()) == 1


@pytest.mark.parametrize(
    ("accounts", "devices", "workers"),
    [
        # Dragonite dead, rotom-ng still has a worker in use.
        (None, {"devices": [{"worker_in_use_count": 1}]}, 1),
        # Dragonite dead, rotom-ng answers without readable counts.
        (None, {"devices": [{}]}, 1),
        # rotom-ng dead, Dragonite still counts accounts in use.
        ({"in_use": 2}, None, None),
        # Dragonite answers, but not with a count: not dead.
        ({"error": "x"}, {"devices": []}, 1),
    ],
)
async def test_sessions_stay_protected(mocker, accounts, devices, workers):
    ladder = Ladder(mocker)
    ladder.accounts, ladder.devices = accounts, devices
    await ladder.run(120, None, workers)
    ladder.recreate.assert_not_awaited()
    ladder.sr.poliswag.device_manager.restart_scanner_apps.assert_not_awaited()
    assert len(ladder.deferred_notices()) == 1


@pytest.mark.parametrize(
    ("accounts", "devices", "all_red", "workers"),
    [
        # Both APIs unreadable to the bot.
        (None, None, None, None),
        (None, {"devices": []}, None, 0),
        # A count left over while Pokemon still arrive.
        ({"in_use": 2}, {"devices": []}, True, 0),
    ],
)
async def test_nothing_restarts_while_pokemon_still_arrive(
    mocker, accounts, devices, all_red, workers
):
    ladder = Ladder(mocker)
    ladder.accounts, ladder.devices = accounts, devices
    ladder.data_stale = False
    await ladder.run(120, all_red, workers)
    ladder.recreate.assert_not_awaited()


async def test_the_silence_clock_starts_again_after_a_restart(mocker):
    before = Ladder(mocker)
    before.accounts = None
    await before.run(10, None, 1)
    after = Ladder(mocker)
    after.accounts = None
    after.now = before.now + 20 * 60
    await after.run(1, None, 1)
    after.recreate.assert_not_awaited()


async def test_stale_in_use_stops_blocking_after_half_an_hour(mocker):
    ladder = Ladder(mocker)
    ladder.accounts = {"in_use": 2}
    await ladder.run(29, True, 0)
    ladder.recreate.assert_not_awaited()
    await ladder.run(2, True, 0)
    ladder.recreate.assert_awaited_once_with(None)
    assert len(ladder.deferred_notices()) == 1


async def test_a_worker_coming_back_restarts_the_stale_clock(mocker):
    ladder = Ladder(mocker)
    ladder.accounts = {"in_use": 2}
    await ladder.run(20, True, 0)
    await ladder.run(0, True, 1)
    await ladder.run(20, True, 0)
    ladder.recreate.assert_not_awaited()


async def test_slow_discord_neither_holds_the_ladder_nor_posts_twice(mocker):
    mocker.patch.object(owner_alert, "SEND_WAIT", 0.01)
    ladder = Ladder(mocker)
    landed = asyncio.Event()

    async def slow(*_args):
        await landed.wait()

    ladder.post.side_effect = slow
    ladder.accounts = {"in_use": 1}
    async with asyncio.timeout(5):
        await ladder.run(20, None, 1)
    assert ladder.post.await_count == 1
    landed.set()
    await asyncio.wait(
        [t for t in asyncio.all_tasks() if t.get_name().startswith("send:")]
    )
    for _ in range(5):
        await ladder.run(0, None, 1)
    assert ladder.post.await_count == 1
    assert ladder.sr._session_wait_announced


async def test_device_notice_in_flight_is_not_repeated_and_gets_closed(mocker):
    mocker.patch.object(owner_alert, "SEND_WAIT", 0.01)
    mocker.patch.object(Config, "ADB_DEVICE", "1.2.3.4:5555")
    clock = mocker.patch("modules.device_manager.time.time", return_value=1_000.0)
    landed = asyncio.Event()
    posted = []

    async def slow(_bot, _channel, embed, **_kwargs):
        await landed.wait()
        posted.append(embed.description)

    mocker.patch("modules.device_manager.post_scanner_status", side_effect=slow)
    bot = poliswag()
    bot.account_monitor.is_device_connected = AsyncMock(return_value=False)
    manager = DeviceManager(bot)
    mocker.patch.object(
        manager, "get_auto_reboot_enabled", new=AsyncMock(return_value=True)
    )
    for now in (1_000.0, 2_000.0, 2_060.0):
        clock.return_value = now
        await manager.alert_if_offline()
    bot.account_monitor.is_device_connected.return_value = True
    await manager.alert_if_offline()
    landed.set()
    for _ in range(10):
        await asyncio.sleep(0)
    assert len(posted) == 2
    assert "offline há" in posted[0] and "de volta online" in posted[1]
    assert manager._offline_since is None


async def test_network_error_in_the_status_step_keeps_the_phone_checks():
    from cogs.scheduled import Scheduled

    cog = Scheduled.__new__(Scheduled)
    cog.poliswag = bot = MagicMock()
    bot.scanner_status.get_workers_with_issues = AsyncMock(
        side_effect=aiohttp.ClientConnectionError("dns")
    )
    bot.device_manager.alert_if_offline = AsyncMock()
    bot.device_manager.ensure_wifi = AsyncMock()
    with pytest.raises(aiohttp.ClientConnectionError):
        await cog._check_workers()
    bot.device_manager.alert_if_offline.assert_awaited_once()
    bot.device_manager.ensure_wifi.assert_awaited_once()


async def test_rename_network_error_is_a_warning(mocker):
    bot = poliswag()
    bot.account_monitor.connected_worker_count = AsyncMock(return_value=1)
    bot.stack_recovery.observe = AsyncMock()
    status = ScannerStatus(bot)
    mocker.patch.object(
        status, "_get_seconds_since_last_pokemon", new=AsyncMock(return_value=1)
    )
    channel = MagicMock()
    channel.edit = AsyncMock(side_effect=aiohttp.ClientConnectionError("dns"))
    mocker.patch.object(
        status, "get_voice_channel", new=AsyncMock(return_value=channel)
    )
    await status.rename_voice_channels(
        {"downDevicesTotal": 0, "expectedWorkersTotal": 1}
    )
    assert levels(bot) == ["WARNING"]


async def test_slow_map_down_dm_is_followed_by_its_recovery(mocker):
    mocker.patch.object(owner_alert, "SEND_WAIT", 0.01)
    mocker.patch.object(Config, "IS_PRODUCTION", True)
    mocker.patch("modules.scanner_status.fetch_data", new=AsyncMock())
    landed = asyncio.Event()
    sent = []

    async def notify(_bot, _text, *, title, **_kwargs):
        await landed.wait()
        sent.append(title)
        return True

    mocker.patch("modules.scanner_status.notify_owner", side_effect=notify)
    bot = poliswag()
    bot.account_monitor.is_device_connected = AsyncMock(return_value=True)
    bot.account_monitor.get_account_stats = AsyncMock(return_value={})
    status = ScannerStatus(bot)
    mocker.patch.object(
        status, "_get_seconds_since_last_pokemon", new=AsyncMock(return_value=600)
    )
    async with asyncio.timeout(5):
        await status.trigger_all_down_action()
        await status.trigger_map_restored_action(1)
        await status.trigger_map_restored_action(1)
    landed.set()
    for _ in range(10):
        await asyncio.sleep(0)
    assert sent == ["Mapa sem dados", "Mapa recuperado"]
    assert not status.map_down_alerted


async def test_wifi_unknown_resets_the_streak_and_logs_once(mocker):
    mocker.patch.object(Config, "ADB_DEVICE", "1.2.3.4:5555")
    bot = poliswag()
    manager = DeviceManager(bot)
    heal = mocker.patch.object(manager, "_heal_wifi", new=AsyncMock())
    run = mocker.patch.object(
        manager, "run", new=AsyncMock(return_value=("DOWN", "", 0))
    )
    await manager.ensure_wifi()
    await manager.ensure_wifi()
    run.side_effect = RuntimeError("ADB timeout")
    await manager.ensure_wifi()
    await manager.ensure_wifi()
    run.side_effect = None
    await manager.ensure_wifi()
    heal.assert_not_awaited()
    assert levels(bot) == ["WARNING"]


async def test_step_network_failures_warn_then_error_then_recover():
    log = MagicMock()
    step = Step("events", AsyncMock(side_effect=TimeoutError()))
    runner = StepRunner(log)
    runner.add_loop("chores", [step])
    for _ in range(NETWORK_ERROR_AFTER + 2):
        await runner.run_pass("chores")
    step.run.side_effect = None
    await runner.run_pass("chores")
    got = [c.args[1] for c in log.call_args_list]
    assert got.count("ERROR") == 1
    assert got.count("WARNING") == NETWORK_ERROR_AFTER + 1
    assert got[-1] == "INFO"


async def test_a_failing_producer_does_not_freeze_the_other():
    odds, broken, alerts = AsyncMock(), AsyncMock(side_effect=ValueError), AsyncMock()
    runner = StepRunner(MagicMock())
    runner.add_loop(
        "alerts",
        [
            Step("odds", odds),
            Step("availability", broken),
            Step("alerts", alerts, depends_on=("odds", "availability")),
        ],
    )
    for _ in range(3):
        await runner.run_pass("alerts")
    assert odds.await_count == 3
