import asyncio
import subprocess
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from modules.config import Config
from modules.device_manager import DeviceManager


@pytest.fixture
def device_manager():
    """A DeviceManager with a mocked poliswag dependency (so _log is a no-op)."""
    return DeviceManager(poliswag=MagicMock())


class TestAutoRebootEnabledCache:
    """Cache is invalidate-on-write: a DB miss caches, a set updates the cache."""

    async def test_second_read_does_not_hit_db_again(self, device_manager):
        device_manager.poliswag.db = AsyncMock()
        device_manager.poliswag.db.get_data_from_database.return_value = [
            {"auto_reboot_enabled": 1}
        ]

        assert await device_manager.get_auto_reboot_enabled() is True
        assert await device_manager.get_auto_reboot_enabled() is True

        device_manager.poliswag.db.get_data_from_database.assert_called_once()

    async def test_failed_read_is_not_cached(self, device_manager):
        device_manager.poliswag.db = AsyncMock()
        device_manager.poliswag.db.get_data_from_database.side_effect = Exception(
            "db down"
        )

        assert await device_manager.get_auto_reboot_enabled() is True  # fails open
        assert await device_manager.get_auto_reboot_enabled() is True

        assert device_manager.poliswag.db.get_data_from_database.call_count == 2


class TestRun:
    async def test_missing_device_raises(self, device_manager, mocker):
        mocker.patch.object(Config, "ADB_DEVICE", None)
        with pytest.raises(RuntimeError):
            await device_manager.run("shell", "echo", "hi")

    async def test_healthy_device_skips_recovery(self, device_manager, mocker):
        mocker.patch.object(Config, "ADB_DEVICE", "1.2.3.4:5555")
        device_manager._adb = AsyncMock(return_value=("ok", "", 0))
        device_manager._device_state = AsyncMock(return_value="device")
        device_manager._recover_session = AsyncMock()

        out = await device_manager.run("shell", "echo", "hi")

        device_manager._recover_session.assert_not_called()
        assert out == ("ok", "", 0)
        # the actual command is run against the targeted device
        device_manager._adb.assert_any_call(
            "-s", "1.2.3.4:5555", "shell", "echo", "hi", timeout=15
        )

    @pytest.mark.parametrize("bad_state", ["unauthorized", "offline", ""])
    async def test_stale_session_triggers_recovery(
        self, device_manager, mocker, bad_state
    ):
        mocker.patch.object(Config, "ADB_DEVICE", "1.2.3.4:5555")
        device_manager._adb = AsyncMock(return_value=("ok", "", 0))
        device_manager._device_state = AsyncMock(return_value=bad_state)
        device_manager._recover_session = AsyncMock()

        await device_manager.run("reboot")

        device_manager._recover_session.assert_awaited_once_with("1.2.3.4:5555")
        # the command still runs after the re-handshake
        device_manager._adb.assert_any_call("-s", "1.2.3.4:5555", "reboot", timeout=15)

    async def test_a_silent_phone_costs_a_pass_one_timeout(
        self, device_manager, mocker
    ):
        mocker.patch.object(Config, "ADB_DEVICE", "1.2.3.4:5555")
        device_manager._adb = AsyncMock(side_effect=RuntimeError("timeout"))
        assert (await device_manager.phone_health())[0] == "unreachable"
        waited = device_manager._adb.await_count

        assert await device_manager.wifi_link_ok() is None
        assert await device_manager.restart_scanner_apps() is False
        assert device_manager._adb.await_count == waited

        device_manager.start_pass()
        assert await device_manager.wifi_link_ok() is None
        assert device_manager._adb.await_count > waited


class TestRecoverSession:
    async def test_issues_full_rehandshake(self, device_manager):
        device_manager._adb = AsyncMock(return_value=("", "", 0))

        await device_manager._recover_session("1.2.3.4:5555")

        calls = [c.args for c in device_manager._adb.await_args_list]
        assert ("disconnect", "1.2.3.4:5555") in calls
        assert ("kill-server",) in calls
        assert ("start-server",) in calls
        assert ("connect", "1.2.3.4:5555") in calls

    async def test_step_failure_is_swallowed(self, device_manager):
        # every step blows up — recovery must not propagate the error
        device_manager._adb = AsyncMock(side_effect=RuntimeError("boom"))
        await device_manager._recover_session("1.2.3.4:5555")


class TestDeviceState:
    async def test_returns_state_on_success(self, device_manager):
        device_manager._adb = AsyncMock(return_value=("device", "", 0))
        assert await device_manager._device_state("d") == "device"

    async def test_empty_on_nonzero_rc(self, device_manager):
        device_manager._adb = AsyncMock(
            return_value=("", "error: device unauthorized", 1)
        )
        assert await device_manager._device_state("d") == ""

    async def test_empty_on_timeout(self, device_manager):
        device_manager._adb = AsyncMock(side_effect=RuntimeError("timeout"))
        assert await device_manager._device_state("d") == ""


class TestRestartScannerApps:
    """Phone rung for PoliSnatch: game to the front, or the loader when the
    game is gone; never a force-stop (a Connect is the loader's job)."""

    @pytest.fixture(autouse=True)
    def _no_settle_delay(self, mocker):
        mocker.patch(
            "modules.device_manager.asyncio.sleep", new=AsyncMock(return_value=None)
        )

    async def test_running_game_is_brought_to_the_front(self, device_manager):
        device_manager.run = AsyncMock(side_effect=[("31441", "", 0), ("", "", 0)])
        assert await device_manager.restart_scanner_apps() is True
        last = device_manager.run.await_args_list[-1].args[-1]
        assert last == (
            f"monkey -p {DeviceManager.POGO_PACKAGE} "
            "-c android.intent.category.LAUNCHER 1"
        )

    async def test_no_game_starts_the_loader(self, device_manager):
        device_manager.run = AsyncMock(side_effect=[("", "", 1), ("", "", 0)])
        assert await device_manager.restart_scanner_apps() is True
        last = device_manager.run.await_args_list[-1].args[-1]
        assert DeviceManager.POLISNATCH_PACKAGE in last

    async def test_never_force_stops(self, device_manager):
        device_manager.run = AsyncMock(side_effect=[("31441", "", 0), ("", "", 0)])
        await device_manager.restart_scanner_apps()
        commands = [c.args[-1] for c in device_manager.run.await_args_list]
        assert not any("force-stop" in command for command in commands)

    async def test_monkey_abort_is_a_failure(self, device_manager):
        device_manager.run = AsyncMock(
            side_effect=[("31441", "", 0), ("** monkey aborted", "", 0)]
        )
        assert await device_manager.restart_scanner_apps() is False

    async def test_runtime_error_returns_false(self, device_manager):
        device_manager.run = AsyncMock(side_effect=RuntimeError("timeout"))
        assert await device_manager.restart_scanner_apps() is False


def _health_output(loader="5428", pogo="31441", version="0.435.1"):
    """What the phone_health shell one-liner prints on the device."""
    lines = [f"loader={loader}", f"pogo={pogo}"]
    if version:
        lines.append(f"    versionName={version}")
    return "\n".join(lines)


@pytest.fixture
def version_file(tmp_path, mocker):
    path = tmp_path / "version.json"
    mocker.patch.object(Config, "SCANNER_GAME_VERSION_FILE", str(path))
    return path


class TestPhoneHealth:
    """Whether the phone can scan, and why not, read from the phone."""

    async def test_healthy_when_loader_and_game_run(self, device_manager, version_file):
        version_file.write_text('{"version": "0.435.1"}')
        device_manager.run = AsyncMock(return_value=(_health_output(), "", 0))
        state, _ = await device_manager.phone_health()
        assert state == "healthy"

    async def test_one_adb_call_reads_processes_and_version(
        self, device_manager, version_file
    ):
        device_manager.run = AsyncMock(return_value=(_health_output(), "", 0))
        await device_manager.phone_health()
        device_manager.run.assert_awaited_once()
        command = device_manager.run.await_args.args[-1]
        assert f"pidof {DeviceManager.POLISNATCH_PACKAGE}" in command
        assert "versionName" in command

    async def test_game_updated_when_build_differs_from_the_working_one(
        self, device_manager, version_file
    ):
        """2026-11-09: the Play Store moved the phone from 0.433.1 to 0.435.1."""
        version_file.write_text('{"version": "0.433.1"}')
        device_manager.run = AsyncMock(
            return_value=(_health_output(pogo="", version="0.435.1"), "", 0)
        )
        state, reason = await device_manager.phone_health()
        assert state == "game_updated"
        assert "0.435.1" in reason and "0.433.1" in reason

    async def test_unknown_working_version_is_not_an_update(
        self, device_manager, version_file
    ):
        device_manager.run = AsyncMock(return_value=(_health_output(pogo=""), "", 0))
        state, reason = await device_manager.phone_health()
        assert state == "broken" and "Pokémon GO" in reason

    async def test_broken_when_loader_is_gone(self, device_manager, version_file):
        device_manager.run = AsyncMock(return_value=(_health_output(loader=""), "", 0))
        state, reason = await device_manager.phone_health()
        assert state == "broken" and "PoliSnatch" in reason

    async def test_unreachable_when_adb_fails(self, device_manager, version_file):
        device_manager.run = AsyncMock(side_effect=RuntimeError("expirou"))
        state, _ = await device_manager.phone_health()
        assert state == "unreachable"

    async def test_unreachable_when_the_shell_never_ran(
        self, device_manager, version_file
    ):
        device_manager.run = AsyncMock(return_value=("", "error: device offline", 1))
        state, _ = await device_manager.phone_health()
        assert state == "unreachable"


class TestRememberWorkingVersion:
    async def test_records_the_build_while_scanning(self, device_manager, version_file):
        device_manager.run = AsyncMock(return_value=("    versionName=0.435.1", "", 0))
        await device_manager.remember_working_version()
        assert device_manager.working_game_version() == "0.435.1"

    async def test_reads_the_phone_at_most_hourly(self, device_manager, version_file):
        device_manager.run = AsyncMock(return_value=("    versionName=0.435.1", "", 0))
        await device_manager.remember_working_version()
        await device_manager.remember_working_version()
        device_manager.run.assert_awaited_once()


class TestAlertIfOffline:
    """Offline watchdog: alert-only after 15 min offline — never reboots."""

    def _prime(self, device_manager, mocker, *, now, offline_since):
        mocker.patch.object(Config, "ADB_DEVICE", "1.2.3.4:5555")
        mocker.patch.object(
            device_manager,
            "get_auto_reboot_enabled",
            new=AsyncMock(return_value=True),
        )
        device_manager.poliswag.account_monitor.is_device_connected = AsyncMock(
            return_value=False
        )
        device_manager.poliswag.MOD_CHANNEL = None
        device_manager._offline_since = offline_since
        mocker.patch("modules.device_manager.time.time", return_value=now)

    async def test_alerts_after_threshold(self, device_manager, mocker):
        self._prime(device_manager, mocker, now=10_000, offline_since=10_000 - 960)
        device_manager.reboot = AsyncMock()

        assert await device_manager.alert_if_offline() is True

        device_manager.reboot.assert_not_called()

    async def test_below_threshold_does_nothing(self, device_manager, mocker):
        self._prime(device_manager, mocker, now=10_000, offline_since=10_000 - 300)
        device_manager.reboot = AsyncMock()

        assert await device_manager.alert_if_offline() is False

        device_manager.reboot.assert_not_called()

    async def test_repeat_alert_throttled(self, device_manager, mocker):
        self._prime(device_manager, mocker, now=10_000, offline_since=10_000 - 960)
        device_manager._last_notification_time = 10_000 - 600  # well under 1h cadence

        assert await device_manager.alert_if_offline() is False

    @pytest.mark.parametrize("offline_since", [None, 10_000 - 960])
    async def test_rotom_without_an_answer_says_nothing_about_the_phone(
        self, device_manager, mocker, offline_since
    ):
        self._prime(device_manager, mocker, now=10_000, offline_since=offline_since)
        device_manager.poliswag.account_monitor.is_device_connected = AsyncMock(
            return_value=None
        )
        device_manager._notify = AsyncMock(return_value=True)

        assert await device_manager.alert_if_offline() is False

        device_manager._notify.assert_not_awaited()
        assert device_manager._offline_since == offline_since

    async def test_an_alert_discord_refused_is_sent_again(self, device_manager, mocker):
        self._prime(device_manager, mocker, now=10_000, offline_since=10_000 - 960)
        device_manager._notify = AsyncMock(side_effect=[False, True])
        for _ in range(3):
            await device_manager.alert_if_offline()
        assert device_manager._notify.await_count == 2

        # The same for the notice that the phone is back.
        device_manager.poliswag.account_monitor.is_device_connected = AsyncMock(
            return_value=True
        )
        device_manager._notify = AsyncMock(side_effect=[False, True])
        for _ in range(3):
            await device_manager.alert_if_offline()
        assert device_manager._notify.await_count == 2

    async def test_device_back_online_resets_tracking(self, device_manager, mocker):
        self._prime(device_manager, mocker, now=10_000, offline_since=9_000)
        device_manager.poliswag.account_monitor.is_device_connected = AsyncMock(
            return_value=True
        )

        assert await device_manager.alert_if_offline() is False

        assert device_manager._offline_since is None

    async def test_back_online_after_an_alert_tells_the_mods(
        self, device_manager, mocker
    ):
        self._prime(device_manager, mocker, now=10_000, offline_since=10_000 - 1800)
        device_manager._last_notification_time = 10_000 - 900
        device_manager.poliswag.account_monitor.is_device_connected = AsyncMock(
            return_value=True
        )
        device_manager._notify = AsyncMock(return_value=True)

        await device_manager.alert_if_offline()

        device_manager._notify.assert_awaited_once()
        assert "30 min" in device_manager._notify.await_args.args[0]

    async def test_back_online_without_an_alert_stays_quiet(
        self, device_manager, mocker
    ):
        self._prime(device_manager, mocker, now=10_000, offline_since=10_000 - 300)
        device_manager.poliswag.account_monitor.is_device_connected = AsyncMock(
            return_value=True
        )
        device_manager._notify = AsyncMock(return_value=True)

        await device_manager.alert_if_offline()

        device_manager._notify.assert_not_awaited()

    async def test_no_configured_device_is_a_noop(self, device_manager, mocker):
        mocker.patch.object(Config, "ADB_DEVICE", "")
        assert await device_manager.alert_if_offline() is False

    async def test_auto_reboot_disabled_is_a_noop(self, device_manager, mocker):
        mocker.patch.object(Config, "ADB_DEVICE", "1.2.3.4:5555")
        mocker.patch.object(
            device_manager,
            "get_auto_reboot_enabled",
            new=AsyncMock(return_value=False),
        )
        assert await device_manager.alert_if_offline() is False

    async def test_first_offline_tick_only_records_timestamp(
        self, device_manager, mocker
    ):
        self._prime(device_manager, mocker, now=10_000, offline_since=None)
        assert await device_manager.alert_if_offline() is False
        assert device_manager._offline_since == 10_000


class TestNotify:
    async def test_sends_to_mod_channel_when_configured(self, device_manager):
        channel = MagicMock()
        channel.send = AsyncMock()
        device_manager.poliswag.MOD_CHANNEL = channel
        await device_manager._notify("hello")
        embed = channel.send.await_args.kwargs["embed"]
        assert embed.description == "hello"

    async def test_no_channel_is_a_noop(self, device_manager):
        device_manager.poliswag.MOD_CHANNEL = None
        await device_manager._notify("hello")  # must not raise

    async def test_send_failure_is_logged_not_raised(self, device_manager):
        channel = MagicMock()
        channel.send = AsyncMock(side_effect=RuntimeError("discord down"))
        device_manager.poliswag.MOD_CHANNEL = channel
        await device_manager._notify("hello")  # must not raise
        device_manager.poliswag.utility.log_to_file.assert_called_once()


class TestNextNotifyInterval:
    def test_hourly_while_under_six_hours(self, device_manager):
        assert device_manager._next_notify_interval(0) == 3600
        assert device_manager._next_notify_interval(6 * 3600 - 1) == 3600

    def test_every_six_hours_after(self, device_manager):
        assert device_manager._next_notify_interval(6 * 3600) == 6 * 3600
        assert device_manager._next_notify_interval(100 * 3600) == 6 * 3600


class TestAdb:
    async def test_returns_stripped_stdout_stderr_and_rc(self, device_manager, mocker):
        proc = MagicMock()
        proc.communicate = AsyncMock(return_value=(b"out\n", b"err\n"))
        proc.returncode = 0
        mocker.patch(
            "modules.device_manager.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=proc),
        )
        stdout, stderr, rc = await device_manager._adb("get-state")
        assert (stdout, stderr, rc) == ("out", "err", 0)

    async def test_timeout_kills_and_reaps_process_then_raises(
        self, device_manager, mocker
    ):
        proc = MagicMock()
        proc.communicate = AsyncMock(side_effect=asyncio.TimeoutError())
        proc.kill = MagicMock()
        proc.wait = AsyncMock()
        mocker.patch(
            "modules.device_manager.asyncio.create_subprocess_exec",
            new=AsyncMock(return_value=proc),
        )
        with pytest.raises(RuntimeError, match="expirou"):
            await device_manager._adb("get-state", timeout=1)
        proc.kill.assert_called_once()
        proc.wait.assert_awaited_once()


class TestWifiLinkOk:
    def _prime(self, device_manager, mocker):
        mocker.patch.object(Config, "ADB_DEVICE", "1.2.3.4:5555")

    async def test_up_when_connected_and_gateway_answers(self, device_manager, mocker):
        self._prime(device_manager, mocker)
        device_manager.run = AsyncMock(return_value=("UP", "", 0))
        assert await device_manager.wifi_link_ok() is True
        command = device_manager.run.await_args.args[1]
        assert "Wifi is connected" in command and "ping" in command

    async def test_down_when_associated_but_gateway_silent(
        self, device_manager, mocker
    ):
        self._prime(device_manager, mocker)
        device_manager.run = AsyncMock(return_value=("DOWN", "", 0))
        assert await device_manager.wifi_link_ok() is False

    async def test_none_when_adb_unreachable(self, device_manager, mocker):
        self._prime(device_manager, mocker)
        device_manager.run = AsyncMock(side_effect=RuntimeError("timeout"))
        assert await device_manager.wifi_link_ok() is None
        device_manager.run = AsyncMock(return_value=("", "err", 1))
        assert await device_manager.wifi_link_ok() is None


class TestEnsureWifi:
    """Wi-Fi watchdog: heals a wedged link with a radio toggle, never reboots."""

    def _prime(self, device_manager, mocker, link):
        mocker.patch.object(Config, "ADB_DEVICE", "1.2.3.4:5555")
        mocker.patch.object(
            device_manager, "wifi_link_ok", new=AsyncMock(return_value=link)
        )
        device_manager._notify = AsyncMock(return_value=True)
        device_manager._heal_wifi = AsyncMock(return_value=True)

    async def test_no_adb_device_does_nothing(self, device_manager, mocker):
        mocker.patch.object(Config, "ADB_DEVICE", "")
        device_manager.wifi_link_ok = AsyncMock()
        await device_manager.ensure_wifi()
        device_manager.wifi_link_ok.assert_not_called()

    async def test_unreachable_phone_is_left_to_alert_if_offline(
        self, device_manager, mocker
    ):
        self._prime(device_manager, mocker, None)
        await device_manager.ensure_wifi()
        device_manager._heal_wifi.assert_not_called()
        device_manager._notify.assert_not_called()

    async def test_healthy_link_resets_the_streak(self, device_manager, mocker):
        self._prime(device_manager, mocker, True)
        device_manager._wifi_dead_streak = 2
        device_manager._wifi_heal_announced = True
        await device_manager.ensure_wifi()
        assert device_manager._wifi_dead_streak == 0
        assert device_manager._wifi_heal_announced is False
        device_manager._heal_wifi.assert_not_called()

    async def test_heals_after_wifi_dead_after_consecutive_checks(
        self, device_manager, mocker
    ):
        self._prime(device_manager, mocker, False)
        for _ in range(device_manager.WIFI_DEAD_AFTER - 1):
            await device_manager.ensure_wifi()
        device_manager._heal_wifi.assert_not_called()
        await device_manager.ensure_wifi()
        device_manager._heal_wifi.assert_awaited_once()
        device_manager._notify.assert_awaited_once()
        assert "Wi-Fi" in device_manager._notify.await_args.args[0]

    async def test_notifies_once_per_episode(self, device_manager, mocker):
        self._prime(device_manager, mocker, False)
        for _ in range(device_manager.WIFI_DEAD_AFTER):
            await device_manager.ensure_wifi()
        for _ in range(device_manager.WIFI_DEAD_AFTER):
            await device_manager.ensure_wifi()
        assert device_manager._heal_wifi.await_count == 2
        device_manager._notify.assert_awaited_once()

    @pytest.mark.parametrize(
        ("healed", "card_open", "notices"),
        [(True, True, 1), (False, True, 2), (False, False, 1)],
    )
    async def test_the_scanner_card_closes_when_the_link_is_back(
        self, device_manager, mocker, healed, card_open, notices
    ):
        mocker.patch("modules.device_manager.incident_open", return_value=card_open)
        self._prime(device_manager, mocker, False)
        device_manager._heal_wifi = AsyncMock(return_value=healed)
        for _ in range(device_manager.WIFI_DEAD_AFTER):
            await device_manager.ensure_wifi()
        assert device_manager._notify.await_args.kwargs == {"up": healed}

        device_manager.wifi_link_ok = AsyncMock(return_value=True)
        await device_manager.ensure_wifi()
        await device_manager.ensure_wifi()
        assert device_manager._notify.await_count == notices
        if card_open:
            assert device_manager._notify.await_args.kwargs == {"up": True}
            assert "link recuperado" in device_manager._notify.await_args.args[0]

    async def test_never_reboots(self, device_manager, mocker):
        self._prime(device_manager, mocker, False)
        device_manager.reboot = AsyncMock()
        for _ in range(device_manager.WIFI_DEAD_AFTER + 2):
            await device_manager.ensure_wifi()
        device_manager.reboot.assert_not_called()


class TestHealWifi:
    def _prime(self, device_manager, mocker):
        mocker.patch.object(Config, "ADB_DEVICE", "1.2.3.4:5555")
        mocker.patch("modules.device_manager.asyncio.sleep", new=AsyncMock())

    async def test_toggles_the_radio_as_root(self, device_manager, mocker):
        self._prime(device_manager, mocker)
        device_manager.run = AsyncMock(return_value=("", "", 0))
        device_manager.wifi_link_ok = AsyncMock(return_value=True)
        assert await device_manager._heal_wifi() is True
        command = device_manager.run.await_args.args[1]
        assert command.startswith("su -c")
        assert command.index("svc wifi disable") < command.index("svc wifi enable")

    async def test_the_radio_comes_back_without_a_second_adb_call(
        self, device_manager, mocker, tmp_path
    ):
        """adb runs over the Wi-Fi it switches off: a phone whose radio is off
        gets no more commands, so the one command must do the whole toggle,
        and return before the radio goes off."""
        self._prime(device_manager, mocker)
        calls = tmp_path / "calls"
        for name, body in {
            "su": 'exec sh "$@"',
            "svc": f'echo "$*" >> {calls}',
            "sleep": f'echo "sleep $1" >> {calls}; exec /bin/sleep 0.5',
        }.items():
            (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
            (tmp_path / name).chmod(0o755)

        async def phone(_shell, command, timeout):
            assert not calls.exists(), "the radio is off: adb cannot arrive"
            subprocess.run(
                ["sh", "-c", command],
                env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
                check=True,
                timeout=5,
            )
            assert "disable" not in (calls.read_text() if calls.exists() else "")
            return "", "", 0

        device_manager.run = phone
        device_manager.wifi_link_ok = AsyncMock(return_value=True)
        assert await device_manager._heal_wifi() is True
        expected = ["sleep 1", "wifi disable", "sleep 3", "wifi enable"]
        for _ in range(100):
            if calls.exists() and calls.read_text().splitlines() == expected:
                break
            time.sleep(0.05)
        assert calls.read_text().splitlines() == expected

    async def test_reports_failure_when_link_stays_down(self, device_manager, mocker):
        self._prime(device_manager, mocker)
        device_manager.run = AsyncMock(return_value=("", "", 0))
        device_manager.wifi_link_ok = AsyncMock(return_value=False)
        assert await device_manager._heal_wifi() is False

    async def test_adb_failure_returns_false(self, device_manager, mocker):
        self._prime(device_manager, mocker)
        device_manager.run = AsyncMock(side_effect=RuntimeError("timeout"))
        assert await device_manager._heal_wifi() is False


class TestOfflineEpisodeSurvivesARestart:
    def _prime(self, device_manager, mocker, *, now, connected=False):
        mocker.patch.object(Config, "ADB_DEVICE", "1.2.3.4:5555")
        mocker.patch.object(
            device_manager,
            "get_auto_reboot_enabled",
            new=AsyncMock(return_value=True),
        )
        device_manager.poliswag.account_monitor.is_device_connected = AsyncMock(
            return_value=connected
        )
        device_manager.poliswag.MOD_CHANNEL = None
        device_manager._notify = AsyncMock(return_value=True)
        mocker.patch("modules.device_manager.time.time", return_value=now)
        return device_manager

    async def test_the_fifteen_minutes_are_not_counted_again(self, mocker):
        first = self._prime(DeviceManager(poliswag=MagicMock()), mocker, now=10_000)
        assert await first.alert_if_offline() is False  # offline since 10 000

        # A restart ten minutes in; five minutes later the alert is due.
        mocker.patch("modules.device_manager.time.time", return_value=10_600)
        second = DeviceManager(poliswag=MagicMock())
        assert second._offline_since == 10_000
        self._prime(second, mocker, now=10_900)
        assert await second.alert_if_offline() is True

    async def test_the_mods_still_hear_it_came_back(self, mocker):
        first = self._prime(DeviceManager(poliswag=MagicMock()), mocker, now=10_000)
        await first.alert_if_offline()
        self._prime(first, mocker, now=10_960)
        assert await first.alert_if_offline() is True  # the mods were told

        mocker.patch("modules.device_manager.time.time", return_value=11_000)
        second = DeviceManager(poliswag=MagicMock())
        self._prime(second, mocker, now=11_100, connected=True)
        await second.alert_if_offline()
        assert "de volta online" in second._notify.await_args.args[0]
        assert second._offline_since is None

    async def test_a_phone_that_is_fine_leaves_nothing_behind(self, mocker):
        first = self._prime(
            DeviceManager(poliswag=MagicMock()), mocker, now=10_000, connected=True
        )
        await first.alert_if_offline()
        second = DeviceManager(poliswag=MagicMock())
        assert second._offline_since is None
        assert second._last_notification_time == 0

    async def test_an_old_episode_is_not_picked_up(self, mocker):
        first = self._prime(DeviceManager(poliswag=MagicMock()), mocker, now=10_000)
        await first.alert_if_offline()
        mocker.patch("modules.device_manager.time.time", return_value=10_000 + 1801)
        second = DeviceManager(poliswag=MagicMock())
        assert second._offline_since is None

    async def test_the_wifi_heal_is_announced_once_across_a_restart(self, mocker):
        first = self._prime(DeviceManager(poliswag=MagicMock()), mocker, now=10_000)
        first.wifi_link_ok = AsyncMock(return_value=False)
        first._heal_wifi = AsyncMock(return_value=False)
        for _ in range(DeviceManager.WIFI_DEAD_AFTER):
            await first.ensure_wifi()
        first._notify.assert_awaited_once()

        mocker.patch("modules.device_manager.time.time", return_value=10_060)
        second = self._prime(DeviceManager(poliswag=MagicMock()), mocker, now=10_060)
        second.wifi_link_ok = AsyncMock(return_value=False)
        second._heal_wifi = AsyncMock(return_value=False)
        for _ in range(DeviceManager.WIFI_DEAD_AFTER):
            await second.ensure_wifi()
        second._heal_wifi.assert_awaited_once()
        second._notify.assert_not_awaited()
