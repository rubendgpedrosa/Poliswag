"""The other periodic check and update steps."""

import datetime as real_datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from cogs.scheduled import Scheduled
from tests.cogs.scheduled.helpers import _make_poliswag, _tick


class TestHundoAlertsStep:
    """The real HundoAlerts.tick inside the scheduler, its I/O faked."""

    @staticmethod
    def _quiet_other_steps(cog):
        for name in (
            "_refresh_masterfile_data",
            "_check_version_update",
            "_check_quest_scan_progress",
            "_check_quest_export",
            "_check_events",
            "_check_workers",
            "_update_lure_status",
            "_update_accounts_display",
            "_check_weekly_digest",
            "_check_daily_error_digest",
            "_check_tracking_health",
            "_check_trade_digest",
        ):
            setattr(cog, name, AsyncMock())
        cog.poliswag.trade_announcer.tick = AsyncMock()
        cog.poliswag.trade_dm.tick = AsyncMock()
        cog.poliswag.shiny_alerts.tick = AsyncMock()
        cog.poliswag.shiny_odds.tick = AsyncMock()
        cog.poliswag.shiny_availability.tick = AsyncMock()

    @staticmethod
    def _fake_io(cog, rows_before, rows_after):
        poliswag = cog.poliswag
        poliswag.quest_search.masterfile_data = {
            "pokemon": {"19": {"defaultFormId": 45}}
        }
        poliswag.poracle.reload = AsyncMock()
        poliswag.poracle.health = AsyncMock()
        poliswag.poracle.create_user = AsyncMock()
        poliswag.get_user.return_value.send = AsyncMock()
        alerts = cog.poliswag.hundo_alerts
        alerts._read_players = AsyncMock(side_effect=[rows_before, rows_after])
        alerts._cleanup = AsyncMock(return_value=False)
        alerts._human = AsyncMock(
            return_value={
                "id": "1",
                "type": "discord:user",
                "enabled": 1,
                "admin_disable": 0,
                "current_profile_no": 1,
            }
        )
        alerts._sync_player = AsyncMock(return_value=True)
        alerts._record = AsyncMock(return_value=True)
        alerts._missing_count = AsyncMock(return_value=1499)
        alerts._record_health = AsyncMock()

        async def deliver(row, embed):
            await poliswag.get_user.return_value.send(embed=embed)
            return True

        alerts._deliver_confirmation = deliver
        return alerts

    @staticmethod
    def _player(**patch):
        return {
            "discord_id": 1,
            "display_name": "Rui",
            "collecting": "hundo",
            "show_costumes": 1,
            "left_at": None,
            "hundo_dms": 1,
            "hundo_areas": "leiria,marinha",
            "hundo_settings_revision": 2,
            "hundo_confirmed_revision": 1,
            "hundo_dm_refused_revision": 0,
            **patch,
        }

    def _logged(self, cog):
        return [
            " ".join(map(str, c.args))
            for c in cog.poliswag.utility.log_to_file.call_args_list
        ]

    async def test_confirms_syncs_and_reloads_once_then_later_steps_run(self, cog):
        self._quiet_other_steps(cog)
        alerts = self._fake_io(
            cog, [self._player()], [self._player(hundo_confirmed_revision=2)]
        )
        await _tick(cog)
        alerts._record.assert_called_once_with(
            1, 2, delivered=True, settings=(1, "leiria,marinha")
        )
        alerts._sync_player.assert_called_once()
        cog.poliswag.poracle.reload.assert_awaited_once()
        cog._check_trade_digest.assert_awaited_once()
        logged = self._logged(cog)
        assert not any("CRASH" in line for line in logged)
        assert not any("[HUNDO]" in line and "failed" in line for line in logged)

    async def test_transient_confirmation_failure_still_cleans_and_continues(self, cog):
        self._quiet_other_steps(cog)
        alerts = self._fake_io(cog, [self._player()], [self._player()])
        cog.poliswag.get_user.return_value.send.side_effect = discord.HTTPException(
            MagicMock(status=503), "unavailable"
        )
        await _tick(cog)
        alerts._record.assert_not_called()
        alerts._sync_player.assert_not_called()
        assert alerts._cleanup.call_count == 2
        cog._check_trade_digest.assert_awaited_once()
        assert not any("CRASH" in line for line in self._logged(cog))


# --- _check_version_update ----------------------------------------------------


class TestCheckVersionUpdate:
    async def test_no_new_version_sends_nothing(self, cog):
        cog.poliswag.utility.get_new_pokemongo_version = AsyncMock(return_value=None)
        await cog._check_version_update()
        cog.poliswag.CONVIVIO_CHANNEL.send.assert_not_called()

    async def test_new_version_sends_announcement(self, cog, mocker):
        owner = mocker.patch(
            "cogs.scheduled.notify_owner", new=AsyncMock(return_value=True)
        )
        cog.poliswag.device_manager.working_game_version = MagicMock(
            return_value="0.433.1"
        )
        cog.poliswag.utility.get_new_pokemongo_version = AsyncMock(return_value="0.0.1")
        await cog._check_version_update()
        cog.poliswag.CONVIVIO_CHANNEL.send.assert_awaited_once()
        # The owner gets the lead time before the Play Store updates the phone.
        text = owner.await_args.args[1]
        assert "0.0.1" in text and "0.433.1" in text and "PoliSnatch" in text
        cog.poliswag.utility.save_pokemongo_version.assert_awaited_once_with("0.0.1")

    async def test_a_refused_announcement_is_sent_again(self, cog, mocker):
        owner = mocker.patch(
            "cogs.scheduled.notify_owner", new=AsyncMock(return_value=True)
        )
        cog.poliswag.utility.get_new_pokemongo_version = AsyncMock(return_value="0.0.1")
        send = cog.poliswag.CONVIVIO_CHANNEL.send = AsyncMock(
            side_effect=[RuntimeError("Discord 503"), None]
        )
        save = cog.poliswag.utility.save_pokemongo_version
        save.side_effect = [RuntimeError("database"), None]
        with pytest.raises(RuntimeError, match="Discord 503"):
            await cog._check_version_update()
        save.assert_not_awaited()
        with pytest.raises(RuntimeError, match="database"):
            await cog._check_version_update()
        await cog._check_version_update()
        assert send.await_count == save.await_count == 2
        owner.assert_awaited_once()


class TestCheckPolisnatchUpdate:
    @pytest.fixture(autouse=True)
    def submit_key(self, mocker):
        return mocker.patch(
            "cogs.scheduled.polisnatch_api.read_key", return_value="test-key"
        )

    async def test_no_key_sends_no_request(self, cog, mocker, submit_key):
        submit_key.return_value = ""
        owner = mocker.patch(
            "cogs.scheduled.notify_owner", new=AsyncMock(return_value=True)
        )
        session = mocker.patch("cogs.scheduled.get_session")

        await cog._check_polisnatch_update()
        session.return_value.get.assert_not_called()
        owner.assert_not_called()

    async def test_up_to_date_sends_nothing(self, cog, mocker):
        owner = mocker.patch(
            "cogs.scheduled.notify_owner", new=AsyncMock(return_value=True)
        )
        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.json = AsyncMock(
            return_value={
                "supported_version": "0.435.2",
                "lib_changed": False,
                "status": "up_to_date",
            }
        )
        mocker.patch(
            "cogs.scheduled.get_session"
        ).return_value.get.return_value.__aenter__.return_value = mock_resp

        await cog._check_polisnatch_update()
        owner.assert_not_called()

    async def test_lib_changed_sends_owner_alert(self, cog, mocker, tmp_path):
        mocker.patch(
            "modules.config.Config.POLISNATCH_UPDATE_STATE_FILE",
            str(tmp_path / "state.json"),
        )
        owner = mocker.patch(
            "cogs.scheduled.notify_owner", new=AsyncMock(return_value=True)
        )
        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.json = AsyncMock(
            return_value={
                "supported_version": "0.437.0",
                "lib_changed": True,
                "lib_sha256": "abcdef1234567890abcdef1234567890abcdef12",
                "status": "staged_on_lab",
                "lab_verified": True,
                "message": "Verified on .223",
            }
        )
        session = mocker.patch("cogs.scheduled.get_session")
        session.return_value.get.return_value.__aenter__.return_value = mock_resp

        await cog._check_polisnatch_update()
        owner.assert_called_once()
        _, sent = session.return_value.get.call_args
        assert sent["headers"] == {"Authorization": "Bearer test-key"}
        args, kwargs = owner.call_args
        assert "0.437.0" in args[1]
        assert "tag" in kwargs and kwargs["tag"] == "polisnatch-update"

        # Subsequent call does not repeat alert
        owner.reset_mock()
        await cog._check_polisnatch_update()
        owner.assert_not_called()

    async def test_same_library_new_version_still_alerts(self, cog, mocker, tmp_path):
        mocker.patch(
            "modules.config.Config.POLISNATCH_UPDATE_STATE_FILE",
            str(tmp_path / "state.json"),
        )
        owner = mocker.patch(
            "cogs.scheduled.notify_owner", new=AsyncMock(return_value=True)
        )
        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.json = AsyncMock(
            return_value={
                "supported_version": "0.435.2",
                "mirror_version": "0.435.3",
                "lib_changed": False,
                "action_needed": True,
                "same_lib_as": "0.435.2",
                "status": "profile_needed_same_lib",
                "lab_verified": False,
            }
        )
        mocker.patch(
            "cogs.scheduled.get_session"
        ).return_value.get.return_value.__aenter__.return_value = mock_resp

        await cog._check_polisnatch_update()
        owner.assert_called_once()
        args, kwargs = owner.call_args
        assert "0.435.3" in args[1] and "0.435.3" in kwargs["title"]
        assert "Igual à da `0.435.2`" in args[1]
        assert "Alterada" not in args[1]

    async def test_failed_check_sends_nothing(self, cog, mocker):
        owner = mocker.patch(
            "cogs.scheduled.notify_owner", new=AsyncMock(return_value=True)
        )
        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.json = AsyncMock(
            return_value={
                "supported_version": "0.435.2",
                "mirror_version": None,
                "lib_changed": False,
                "action_needed": False,
                "status": "check_failed",
            }
        )
        mocker.patch(
            "cogs.scheduled.get_session"
        ).return_value.get.return_value.__aenter__.return_value = mock_resp

        await cog._check_polisnatch_update()
        owner.assert_not_called()

    async def test_network_error_handled_gracefully(self, cog, mocker):
        owner = mocker.patch(
            "cogs.scheduled.notify_owner", new=AsyncMock(return_value=True)
        )
        mocker.patch("cogs.scheduled.get_session").return_value.get.side_effect = (
            OSError("connection refused")
        )

        await cog._check_polisnatch_update()
        owner.assert_not_called()


# --- _check_events ------------------------------------------------------------


class TestCheckEvents:
    async def test_no_convivio_channel_returns(self, cog):
        cog.poliswag.CONVIVIO_CHANNEL = None
        await cog._check_events()
        # Must not raise.

    async def test_no_changes_returns(self, cog):
        cog.poliswag.event_manager.check_current_events_changes = AsyncMock(
            return_value=None
        )
        cog.poliswag.event_notices.send_change_notifications = AsyncMock()
        await cog._check_events()
        cog.poliswag.event_notices.send_change_notifications.assert_not_called()

    async def test_with_changes_calls_notifications(self, cog):
        cog.poliswag.event_manager.check_current_events_changes = AsyncMock(
            return_value={"started": [], "ended": []}
        )
        cog.poliswag.event_notices.send_change_notifications = AsyncMock()
        await cog._check_events()
        cog.poliswag.event_notices.send_change_notifications.assert_awaited_once()


# --- _check_workers -----------------------------------------------------------


class TestCheckWorkers:
    async def test_passes_worker_status_to_rename(self, cog):
        workers_status = {
            "downDevicesLeiria": ["a"],
            "downDevicesMarinha": ["b"],
            "expectedWorkersLeiria": 7,
            "expectedWorkersMarinha": 1,
        }
        cog.poliswag.scanner_status.get_workers_with_issues = AsyncMock(
            return_value=workers_status
        )
        cog.poliswag.device_manager.alert_if_offline = AsyncMock()
        cog.poliswag.device_manager.ensure_wifi = AsyncMock()
        await cog._check_workers()
        cog.poliswag.account_monitor.start_pass.assert_called_once_with()
        cog.poliswag.device_manager.start_pass.assert_called_once_with()
        cog.poliswag.scanner_status.rename_voice_channels.assert_awaited_once_with(
            workers_status
        )
        cog.poliswag.device_manager.ensure_wifi.assert_awaited_once()


class TestUpdateLureStatus:
    async def test_sets_presence_on_first_run(self, cog):
        cog.poliswag.lure_watcher.count_active_lures = AsyncMock(return_value=3)
        await cog._update_lure_status()
        cog.poliswag.change_presence.assert_awaited_once()
        activity = cog.poliswag.change_presence.call_args.kwargs["activity"]
        assert activity.type == discord.ActivityType.watching
        assert activity.name == "3 lures active"
        assert cog._last_lure_status_count == 3

    async def test_unchanged_count_skips_presence_update(self, cog):
        cog._last_lure_status_count = 3
        cog.poliswag.lure_watcher.count_active_lures = AsyncMock(return_value=3)
        await cog._update_lure_status()
        cog.poliswag.change_presence.assert_not_called()

    async def test_changed_count_updates_presence(self, cog):
        cog._last_lure_status_count = 3
        cog.poliswag.lure_watcher.count_active_lures = AsyncMock(return_value=5)
        await cog._update_lure_status()
        cog.poliswag.change_presence.assert_awaited_once()
        activity = cog.poliswag.change_presence.call_args.kwargs["activity"]
        assert activity.name == "5 lures active"
        assert cog._last_lure_status_count == 5

    async def test_unknown_count_keeps_the_presence(self, cog):
        cog.poliswag.lure_watcher.count_active_lures = AsyncMock(return_value=None)
        await cog._update_lure_status()
        cog.poliswag.change_presence.assert_not_called()

    async def test_closed_gateway_is_retried_without_a_crash(self, cog):
        cog.poliswag.lure_watcher.count_active_lures = AsyncMock(return_value=5)
        cog.poliswag.change_presence = AsyncMock(
            side_effect=[ConnectionResetError("closing transport"), None]
        )
        await cog._update_lure_status()
        assert cog._last_lure_status_count is None
        await cog._update_lure_status()
        assert cog._last_lure_status_count == 5

    async def test_new_session_sends_the_presence_again(self, cog):
        cog._last_lure_status_count = 3
        cog.poliswag.lure_watcher.count_active_lures = AsyncMock(return_value=3)
        await cog.on_ready()
        await cog._update_lure_status()
        cog.poliswag.change_presence.assert_awaited_once()


# --- _update_accounts_display -------------------------------------------------


class TestUpdateAccountsDisplay:
    async def test_delegates_to_account_monitor(self, cog):
        await cog._update_accounts_display()
        cog.poliswag.account_monitor.update_channel_accounts_stats.assert_awaited_once()


class TestLurePresenceRetryability:
    async def test_failed_presence_then_retry(self, cog):
        cog._last_lure_status_count = 2
        cog.poliswag.lure_watcher.count_active_lures = AsyncMock(return_value=3)
        cog.poliswag.change_presence = AsyncMock(
            side_effect=[
                discord.HTTPException(MagicMock(status=500), "presence boom"),
                None,
            ]
        )
        with pytest.raises(discord.HTTPException):
            await cog._update_lure_status()
        assert cog._last_lure_status_count == 2
        await cog._update_lure_status()
        assert cog._last_lure_status_count == 3
        assert cog.poliswag.change_presence.await_count == 2


class TestTrackingActivityLogs:
    @pytest.mark.asyncio
    async def test_silence_and_resumption_log_once_without_any_notification(self):
        poliswag = _make_poliswag()
        cog = Scheduled(poliswag)
        old = real_datetime.datetime.now(real_datetime.timezone.utc).replace(
            tzinfo=None
        ) - real_datetime.timedelta(days=5)
        cog.poliswag.tracking_health.last_event_at = AsyncMock(return_value=old)
        with patch(
            "modules.owner_alert.notify_owner", new_callable=AsyncMock
        ) as notify:
            await cog._check_tracking_health()
            assert cog._last_tracking_alert_at is not None
            await cog._check_tracking_health()
            cog.poliswag.tracking_health.last_event_at.return_value = (
                real_datetime.datetime.now(real_datetime.timezone.utc).replace(
                    tzinfo=None
                )
            )
            await cog._check_tracking_health()
            await cog._check_tracking_health()
            notify.assert_not_awaited()
        assert cog._last_tracking_alert_at is None
        logs = poliswag.utility.log_to_file.call_args_list
        assert len(logs) == 2
        assert all(call.args[1] == "INFO" for call in logs)
        assert "Sem visualizações" in logs[0].args[0]
        assert "Atividade no site retomada" in logs[1].args[0]
        assert poliswag.db.execute_query_to_database.await_count == 2
        poliswag.get_user.assert_not_called()
        poliswag.fetch_user.assert_not_called()

    @pytest.mark.asyncio
    async def test_persisted_silence_does_not_repeat_or_send_recovery_dm(self):
        poliswag = _make_poliswag()
        cog = Scheduled(poliswag)
        cog._last_tracking_alert_at = real_datetime.datetime.now(
            real_datetime.timezone.utc
        ).replace(tzinfo=None) - real_datetime.timedelta(days=5)
        cog.poliswag.tracking_health.last_event_at = AsyncMock(return_value=None)
        with patch(
            "modules.owner_alert.notify_owner", new_callable=AsyncMock
        ) as notify:
            await cog._check_tracking_health()
            poliswag.utility.log_to_file.assert_not_called()
            poliswag.db.execute_query_to_database.assert_not_awaited()
            cog.poliswag.tracking_health.last_event_at.return_value = (
                real_datetime.datetime.now(real_datetime.timezone.utc).replace(
                    tzinfo=None
                )
            )
            await cog._check_tracking_health()
            notify.assert_not_awaited()
        assert cog._last_tracking_alert_at is None
        poliswag.utility.log_to_file.assert_called_once()
