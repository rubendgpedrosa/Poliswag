"""The cog's admin commands."""

from unittest.mock import AsyncMock

from cogs.scheduled import (
    Scheduled,
    _seconds,
    _step_line,
)
from modules.permissions import is_mod
from modules.scheduler import Step
from tests.cogs.scheduled.helpers import make_ctx

# --- weeklydigestcmd ----------------------------------------------------------


class TestWeeklyDigestCmd:
    def test_gated_to_mods(self):
        # The gate lives on the command (mods_only), not in the body.
        assert is_mod in Scheduled.weeklydigestcmd.checks

    async def test_guild_deletes_message_and_sends(self, cog):
        ctx = make_ctx()
        cog.poliswag.event_notices.send_weekly_digest = AsyncMock(return_value=True)
        await Scheduled.weeklydigestcmd.callback(cog, ctx)
        ctx.message.delete.assert_awaited_once()
        cog.poliswag.event_notices.send_weekly_digest.assert_awaited_once_with(
            channel=ctx.channel
        )

    async def test_dm_skips_delete(self, cog):
        ctx = make_ctx(dm=True)
        cog.poliswag.event_notices.send_weekly_digest = AsyncMock(return_value=True)
        await Scheduled.weeklydigestcmd.callback(cog, ctx)
        ctx.message.delete.assert_not_called()


# --- testeventcmd -------------------------------------------------------------


class TestTestEventCmd:
    def test_gated_to_mods(self):
        assert is_mod in Scheduled.testeventcmd.checks

    async def test_bad_time_format_sends_hint(self, cog):
        ctx = make_ctx(dm=True)
        ctx.channel.send = AsyncMock()
        await Scheduled.testeventcmd.callback(cog, ctx, time_arg="not-a-time")
        ctx.channel.send.assert_awaited_once()
        embed = ctx.channel.send.call_args.kwargs["embed"]
        assert "Formato inválido" in embed.title

    async def test_valid_time_no_changes(self, cog):
        ctx = make_ctx(dm=True)
        ctx.channel.send = AsyncMock()
        cog.poliswag.event_manager.check_current_events_changes = AsyncMock(
            return_value=None
        )
        await Scheduled.testeventcmd.callback(cog, ctx, time_arg="10:30")
        ctx.channel.send.assert_awaited_once()
        embed = ctx.channel.send.call_args.kwargs["embed"]
        assert "10:30" in embed.description

    async def test_no_time_arg_agora_with_changes_triggers_notifications(self, cog):
        ctx = make_ctx(dm=True)
        ctx.channel.send = AsyncMock()
        cog.poliswag.event_manager.check_current_events_changes = AsyncMock(
            return_value={
                "started": [{"name": "A"}],
                "ended": [{"name": "B"}],
            }
        )
        cog.poliswag.event_notices.send_change_notifications = AsyncMock()
        await Scheduled.testeventcmd.callback(cog, ctx)
        embed = ctx.channel.send.call_args_list[0].kwargs["embed"]
        assert "agora" in embed.description
        cog.poliswag.event_notices.send_change_notifications.assert_awaited_once()

    async def test_guild_channel_deletes_message(self, cog):
        ctx = make_ctx(dm=False)
        cog.poliswag.event_manager.check_current_events_changes = AsyncMock(
            return_value=None
        )
        await Scheduled.testeventcmd.callback(cog, ctx)
        ctx.message.delete.assert_awaited_once()


class TestTicksCommand:
    def test_gated_to_mods(self):
        assert is_mod in Scheduled.tickscmd.checks

    async def test_lists_every_loop_and_step(self, cog):
        ctx = make_ctx()
        ctx.send = AsyncMock()
        await cog._pass("health")
        await Scheduled.tickscmd.callback(cog, ctx)
        embed = ctx.send.await_args.kwargs["embed"]
        assert [field.name for field in embed.fields] == [
            "Saúde do mapa",
            "Alertas",
            "Painel de contas",
            "Tarefas",
        ]
        assert "`workers`" in embed.fields[0].value
        assert "ainda não correu" in embed.fields[1].value
        assert all(len(field.value) <= 1024 for field in embed.fields)

    def test_a_finished_step_shows_duration_and_age(self):
        step = Step("workers", AsyncMock(), last_started=1000.0, last_duration=1.24)
        assert _step_line(step, 1042.0) == "🟢 `workers` 1,2 s · há 42 s"

    def test_a_failed_step_is_orange_and_counts_its_failures(self):
        step = Step(
            "events",
            AsyncMock(),
            last_started=1000.0,
            last_duration=0.5,
            last_error="RuntimeError: boom",
            failures=3,
        )
        assert _step_line(step, 1010.0) == "🟠 `events` 0,5 s · há 10 s (3 falhas)"

    def test_an_overdue_step_is_red_with_its_interval_and_overruns(self):
        step = Step(
            "masterfile",
            AsyncMock(),
            every=300,
            last_started=1000.0,
            last_duration=200.0,
            overdue=True,
            overruns=1,
            longest=200.0,
        )
        assert _step_line(step, 1100.0) == (
            "🔴 `masterfile` 3 min · há 100 s "
            "(de 5 em 5 min, 1× além do tempo, máx. 3 min)"
        )

    def test_seconds_reads_naturally(self):
        assert [_seconds(v) for v in (0.42, 9.96, 75, 300, 7200)] == [
            "0,4 s",
            "10,0 s",
            "75 s",
            "5 min",
            "2 h",
        ]
