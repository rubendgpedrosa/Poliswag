"""Tests for cogs.scheduled.Scheduled.

This is the heaviest cog — a periodic task loop plus admin commands plus
many private helpers. The strategy:

* Construct a Scheduled with a stub poliswag whose ``db.get_data_from_database``
  returns an empty list so ``_load_digest_date`` short-circuits.
* Avoid starting the real loops by never calling ``cog_load``; ``_tick(cog)``
  runs one pass of each of them, in order, when a test needs a whole minute.
* Invoke command callbacks via ``.callback`` and helpers as bound methods.
* Patch ``datetime`` at the module level with a MagicMock when we need
  deterministic dates (e.g. ``_check_weekly_digest`` must behave as Monday)."""

import datetime as real_datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from cogs.scheduled import (
    _LOOP_OFFSETS,
    Scheduled,
    setup,
)
from modules.scheduler import Step
from tests.cogs.scheduled.helpers import _tick

# --- the loops (one pass of each) ---------------------------------------------


class TestScheduledTasksLoop:
    async def test_happy_path_calls_all_helpers(self, cog):
        cog._check_version_update = AsyncMock()
        cog._check_quest_scan_progress = AsyncMock()
        cog._check_quest_export = AsyncMock()
        cog._check_events = AsyncMock()
        cog._check_workers = AsyncMock()
        cog._update_lure_status = AsyncMock()
        cog._update_accounts_display = AsyncMock()
        cog._check_weekly_digest = AsyncMock()
        cog._check_daily_error_digest = AsyncMock()
        await _tick(cog)
        cog._check_version_update.assert_awaited_once()
        cog._check_quest_scan_progress.assert_awaited_once()
        cog._check_quest_export.assert_awaited_once()
        cog._check_events.assert_awaited_once()
        cog._check_workers.assert_awaited_once()
        cog._update_lure_status.assert_awaited_once()
        cog._update_accounts_display.assert_awaited_once()
        cog._check_weekly_digest.assert_awaited_once()
        cog._check_daily_error_digest.assert_awaited_once()

    async def test_masterfile_refreshed_generates_name_map(self, cog):
        cog.poliswag.quest_search.load_masterfile_data.return_value = True
        cog._check_version_update = AsyncMock()
        cog._check_quest_scan_progress = AsyncMock()
        cog._check_events = AsyncMock()
        cog._check_workers = AsyncMock()
        cog._update_lure_status = AsyncMock()
        cog._update_accounts_display = AsyncMock()
        cog._check_weekly_digest = AsyncMock()
        cog._check_daily_error_digest = AsyncMock()
        await _tick(cog)
        cog.poliswag.quest_search.generate_pokemon_item_name_map.assert_called_once()

    async def test_each_pass_writes_the_heartbeat(self, cog):
        from modules.config import Config

        await cog._pass("health")
        with open(Config.HEARTBEAT_FILE) as f:
            written = real_datetime.datetime.fromisoformat(f.read())
        # Naive UTC with no "+00:00" suffix, as utcnow() wrote it.
        assert written.tzinfo is None

    async def test_heartbeat_is_as_old_as_the_loop_that_stopped_passing(self, cog):
        import os

        from modules.config import Config

        # The watchdog reads the file's time. Three loops still passing must
        # not hide a fourth that stopped twenty minutes ago.
        stalled = real_datetime.datetime.now().timestamp() - 1200
        cog._runner._passed["alerts"] = stalled
        await cog._pass("health")
        assert os.path.getmtime(Config.HEARTBEAT_FILE) == pytest.approx(stalled)

    async def test_exception_logged_and_swallowed(self, cog, capsys):
        cog._check_version_update = AsyncMock(side_effect=RuntimeError("boom"))
        await _tick(cog)
        cog.poliswag.utility.log_to_file.assert_called()
        out = capsys.readouterr().out
        assert "CRASH" in out

    async def test_a_step_past_its_budget_does_not_hold_up_the_next(self, cog):
        import asyncio

        release = asyncio.Event()

        async def stuck():
            await release.wait()

        after = AsyncMock()
        cog._runner.add_loop(
            "health", [Step("stuck", stuck, budget=0.01), Step("after", after)]
        )
        await cog._pass("health")
        after.assert_awaited_once()
        message, level = cog.poliswag.utility.log_to_file.call_args.args
        assert level == "ERROR" and "stuck" in message
        release.set()
        await asyncio.sleep(0)

    async def test_one_failing_step_does_not_block_the_rest(self, cog):
        # A failure in an earlier step (e.g. the version check) must not
        # starve later steps -- especially _check_workers, which feeds
        # StackRecovery's self-healing.
        cog._refresh_masterfile_data = AsyncMock(side_effect=RuntimeError("boom"))
        cog._check_version_update = AsyncMock()
        cog._check_quest_scan_progress = AsyncMock()
        cog._check_quest_export = AsyncMock()
        cog._check_events = AsyncMock()
        cog._check_workers = AsyncMock()
        cog._update_lure_status = AsyncMock()
        cog._update_accounts_display = AsyncMock()
        cog._check_weekly_digest = AsyncMock()
        cog._check_daily_error_digest = AsyncMock()

        await _tick(cog)

        cog._check_version_update.assert_awaited_once()
        cog._check_workers.assert_awaited_once()
        cog._check_daily_error_digest.assert_awaited_once()


async def test_events_are_posted_while_the_event_feed_is_down(cog):
    cog.poliswag.event_manager.fetch_events = AsyncMock(
        side_effect=RuntimeError("Failed to fetch events from API")
    )
    cog._check_events = AsyncMock()
    await cog._runner.run_pass("chores")
    cog._check_events.assert_awaited_once()


class TestLoopStart:
    async def test_each_loop_waits_for_ready_then_its_own_offset(self, cog, mocker):
        cog.poliswag.wait_until_ready = AsyncMock()
        sleep = mocker.patch("cogs.scheduled.asyncio.sleep", new=AsyncMock())
        await cog.before_health_loop()
        await cog.before_alerts_loop()
        await cog.before_display_loop()
        await cog.before_chores_loop()
        assert cog.poliswag.wait_until_ready.await_count == 4
        assert [call.args[0] for call in sleep.await_args_list] == [
            _LOOP_OFFSETS[name] for name in ("health", "alerts", "display", "chores")
        ]

    def test_offsets_spread_the_loops_over_the_minute(self):
        assert sorted(_LOOP_OFFSETS.values()) == [0, 15, 30, 45]


class TestStepGroups:
    def test_health_is_only_the_map_and_the_account_guard(self, cog):
        # Nothing slow or third-party may sit in front of the self-healing.
        assert [step.name for step in cog._runner.loops["health"]] == [
            "scan_areas",
            "workers",
            "account_guard",
        ]

    def test_the_account_card_has_a_loop_to_itself(self, cog):
        assert [step.name for step in cog._runner.loops["display"]] == ["account_card"]

    def test_every_step_is_in_exactly_one_loop(self, cog):
        names = [step.name for steps in cog._runner.loops.values() for step in steps]
        assert len(names) == len(set(names)) == 26

    def test_alerts_keep_the_order_the_shiny_steps_rely_on(self, cog):
        names = [step.name for step in cog._runner.loops["alerts"]]
        assert names.index("quest_scan") < names.index("quest_export")
        assert names[-3:] == ["shiny_odds", "shiny_availability", "shiny_alerts"]

    def test_events_are_fetched_right_before_they_are_checked(self, cog):
        names = [step.name for step in cog._runner.loops["chores"]]
        assert names.index("events") == names.index("events_fetch") + 1

    def test_third_party_checks_run_every_five_minutes(self, cog):
        every = {step.name: step.every for step in cog._runner.loops["chores"]}
        assert every["game_version"] == every["polisnatch_update"] == 300
        assert every["masterfile"] == every["new_forts"] == 300
        assert every["tracking_health"] == 900
        # Paces itself: a 15 min cache, and a retry each pass while it fails.
        assert every["events_fetch"] == 0
        # Due once a day, and retried each minute until Discord takes them.
        assert every["weekly_digest"] == every["error_digest"] == 0
        assert every["trade_digest"] == 0

    def test_only_the_workers_step_may_take_five_minutes(self, cog):
        budgets = {
            step.name: step.budget
            for steps in cog._runner.loops.values()
            for step in steps
        }
        assert budgets["workers"] == 300
        assert max(v for k, v in budgets.items() if k != "workers") == 180

    async def test_a_step_replaced_on_the_cog_is_the_one_that_runs(self, cog):
        cog._check_workers = AsyncMock()
        await cog._pass("health")
        cog._check_workers.assert_awaited_once()

    async def test_the_version_check_no_longer_runs_the_polisnatch_poll(self, cog):
        cog._check_polisnatch_update = AsyncMock()
        await cog._check_version_update()
        cog._check_polisnatch_update.assert_not_awaited()


# --- lifecycle ---------------------------------------------------------------


class TestLifecycle:
    async def test_cog_load_starts_every_loop_and_prints(self, cog, capsys, mocker):
        # Prevent the tasks from actually running in the background.
        loops = [MagicMock() for _ in range(4)]
        mocker.patch.object(cog, "_task_loops", return_value=loops)
        await cog.cog_load()
        for loop in loops:
            loop.start.assert_called_once()
        assert "Scheduled loaded" in capsys.readouterr().out

    async def test_cog_unload_cancels_loops_and_background_runs(
        self, cog, capsys, mocker
    ):
        loops = [MagicMock() for _ in range(4)]
        mocker.patch.object(cog, "_task_loops", return_value=loops)
        finish_running = mocker.patch.object(
            cog._runner, "finish_running", new=AsyncMock()
        )
        await cog.cog_unload()
        for loop in loops:
            loop.cancel.assert_called_once()
        finish_running.assert_awaited_once()
        assert "Scheduled unloaded" in capsys.readouterr().out

    def test_the_four_loops_are_the_ones_started(self, cog):
        assert cog._task_loops() == (
            cog.health_loop,
            cog.alerts_loop,
            cog.display_loop,
            cog.chores_loop,
        )


class TestSetup:
    async def test_registers_cog_on_poliswag(self):
        poliswag = MagicMock()
        poliswag.add_cog = AsyncMock()
        await setup(poliswag)
        poliswag.add_cog.assert_awaited_once()
        assert isinstance(poliswag.add_cog.call_args.args[0], Scheduled)
