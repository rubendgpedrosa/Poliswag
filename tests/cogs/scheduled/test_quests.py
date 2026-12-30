"""The quest export and scan progress steps."""

import datetime as real_datetime
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest


class TestCheckQuestExport:
    async def test_exports_on_first_run(self, cog):
        cog._last_quest_export = None
        await cog._check_quest_export()
        cog.poliswag.quest_exporter.export.assert_awaited_once()
        assert cog._last_quest_export is not None

    async def test_skips_when_within_interval(self, cog):
        cog._last_quest_export = real_datetime.datetime.now()
        await cog._check_quest_export()
        cog.poliswag.quest_exporter.export.assert_not_awaited()

    async def test_exports_after_interval_elapsed(self, cog):
        cog._last_quest_export = real_datetime.datetime.now() - real_datetime.timedelta(
            minutes=31
        )
        await cog._check_quest_export()
        cog.poliswag.quest_exporter.export.assert_awaited_once()


# --- _check_quest_scan_progress ----------------------------------------------


def quest_progress(leiria, marinha, completed=False):
    """The scanner_status payload shape: per-area stats plus an overall flag."""
    return {
        "areas": {
            "leiria": {
                "completed": completed,
                "scanned": leiria[0],
                "total": leiria[1],
                "percentage": leiria[2],
            },
            "marinha": {
                "completed": completed,
                "scanned": marinha[0],
                "total": marinha[1],
                "percentage": marinha[2],
            },
        },
        "completed": completed,
    }


class TestCheckQuestScanProgress:
    async def test_day_changed_sends_start_message(self, cog):
        cog.poliswag.scanner_manager.is_day_change.return_value = True
        await cog._check_quest_scan_progress()
        cog.poliswag.QUEST_CHANNEL.send.assert_awaited_once()
        assert cog.poliswag.quest_scanning_message is not None

    async def test_failed_start_message_lets_go_of_the_results_of_yesterday(self, cog):
        yesterday = MagicMock(edit=AsyncMock())
        cog.poliswag.quest_scanning_message = yesterday
        cog.poliswag.scanner_manager.is_day_change.return_value = True
        cog.poliswag.QUEST_CHANNEL.send.side_effect = OSError("Discord")
        with pytest.raises(OSError):
            await cog._check_quest_scan_progress()
        assert cog.poliswag.quest_scanning_message is None

    async def test_find_message_called_when_none(self, cog):
        cog.poliswag.scanner_manager.is_day_change.return_value = False
        cog.poliswag.quest_scanning_message = None
        cog.poliswag.scanner_status.is_quest_scanning_complete = AsyncMock(
            return_value=None
        )
        await cog._check_quest_scan_progress()
        cog.poliswag.utility.find_quest_scanning_message.assert_awaited_once()

    async def test_complete_runs_tracked_and_export(self, cog):
        cog.poliswag.scanner_manager.is_day_change.return_value = False
        cog.poliswag.quest_scanning_message = MagicMock()
        cog.poliswag.quest_scanning_message.edit = AsyncMock()
        cog.poliswag.scanner_status.is_quest_scanning_complete = AsyncMock(
            return_value=quest_progress((10, 10, 100.0), (8, 8, 100.0), completed=True)
        )
        await cog._check_quest_scan_progress()
        cog.poliswag.quest_search.check_tracked.assert_awaited_once()
        cog.poliswag.quest_exporter.export.assert_awaited_once()
        cog.poliswag.scanner_manager.update_quest_scanning_state.assert_called_once()

    async def test_failed_export_still_ends_the_scan(self, cog):
        cog.poliswag.quest_scanning_message = MagicMock(edit=AsyncMock())
        cog.poliswag.scanner_status.is_quest_scanning_complete.return_value = (
            quest_progress((10, 10, 100.0), (8, 8, 100.0), completed=True)
        )
        cog.poliswag.quest_exporter.export.side_effect = OSError("disk full")
        await cog._check_quest_scan_progress()
        cog.poliswag.scanner_manager.update_quest_scanning_state.assert_awaited_once()
        cog.poliswag.quest_search.check_tracked.assert_awaited_once()
        assert cog._last_quest_export is None  # the safety export retries

    async def test_failed_completion_post_is_sent_again(self, cog):
        message = MagicMock(edit=AsyncMock(side_effect=[OSError("Discord"), None]))
        cog.poliswag.quest_scanning_message = message
        check = cog.poliswag.scanner_status.is_quest_scanning_complete
        check.return_value = quest_progress(
            (10, 10, 100.0), (8, 8, 100.0), completed=True
        )
        with pytest.raises(OSError):
            await cog._check_quest_scan_progress()
        check.return_value = None  # the scan is saved as done
        await cog._check_quest_scan_progress()
        await cog._check_quest_scan_progress()
        assert message.edit.await_count == 2
        assert "CONCLUÍDO" in message.edit.call_args.kwargs["embed"].title

    async def test_failed_tracked_post_still_ends_the_scan(self, cog):
        cog.poliswag.quest_scanning_message = MagicMock(edit=AsyncMock())
        cog.poliswag.scanner_status.is_quest_scanning_complete.return_value = (
            quest_progress((10, 10, 100.0), (8, 8, 100.0), completed=True)
        )
        cog.poliswag.quest_search.check_tracked.side_effect = OSError("Discord")
        await cog._check_quest_scan_progress()
        cog.poliswag.scanner_manager.update_quest_scanning_state.assert_awaited_once()
        embed = cog.poliswag.quest_scanning_message.edit.call_args.kwargs["embed"]
        assert "CONCLUÍDO" in embed.title
        assert cog.poliswag.utility.log_to_file.call_args.args[1] == "ERROR"

    async def test_done_embed_has_one_line_per_active_registry_area(self, cog):
        from modules import scan_areas

        scan_areas.install(
            [
                {
                    "area_key": key,
                    "label": label,
                    "dragonite_area": dragonite,
                    "poracle_area": poracle,
                    "alert_role": "",
                    "sort_order": order,
                    "active": 1,
                }
                for order, (key, label, dragonite, poracle) in enumerate(
                    [
                        ("leiria", "Leiria", "Leiria", "leiria"),
                        ("marinha", "Marinha Grande", "MarinhaGrande", "marinhagrande"),
                        ("moita", "Moita", "Moita", "moita"),
                    ],
                    start=1,
                )
            ],
            {},
        )
        cog.poliswag.scanner_manager.is_day_change.return_value = False
        cog.poliswag.quest_scanning_message = MagicMock()
        cog.poliswag.quest_scanning_message.edit = AsyncMock()
        cog.poliswag.scanner_status.is_quest_scanning_complete = AsyncMock(
            return_value={
                "areas": {
                    "leiria": {
                        "completed": True,
                        "scanned": 10,
                        "total": 10,
                        "percentage": 100.0,
                    },
                    "marinha": {
                        "completed": True,
                        "scanned": 8,
                        "total": 8,
                        "percentage": 100.0,
                    },
                    "moita": {
                        "completed": True,
                        "scanned": 3,
                        "total": 3,
                        "percentage": 100.0,
                    },
                },
                "completed": True,
            }
        )
        await cog._check_quest_scan_progress()
        embed = cog.poliswag.quest_scanning_message.edit.call_args.kwargs["embed"]
        assert "**Leiria:** 10/10 Quests" in embed.description
        assert "**Marinha Grande:** 8/8 Quests" in embed.description
        assert "**Moita:** 3/3 Quests" in embed.description
        assert "`!questleiria <QUEST/ITEM>`" in embed.description
        assert "`!questmarinha <QUEST/ITEM>`" in embed.description
        assert "`!questmoita <QUEST/ITEM>`" in embed.description
        cog.poliswag.scanner_status.record_quest_scan_completion.assert_awaited_once_with(
            {"leiria": 10, "marinha": 8, "moita": 3}
        )

    async def test_in_progress_builds_progress_embed(self, cog):
        cog.poliswag.scanner_manager.is_day_change.return_value = False
        cog.poliswag.quest_scanning_message = MagicMock()
        cog.poliswag.quest_scanning_message.edit = AsyncMock()
        cog.poliswag.scanner_status.is_quest_scanning_complete = AsyncMock(
            return_value=quest_progress((5, 10, 50.0), (2, 8, 25.0))
        )
        await cog._check_quest_scan_progress()
        cog.poliswag.quest_scanning_message.edit.assert_awaited_once()

    async def test_quest_completed_none_short_circuits(self, cog):
        cog.poliswag.scanner_manager.is_day_change.return_value = False
        msg = MagicMock()
        msg.edit = AsyncMock()
        cog.poliswag.quest_scanning_message = msg
        cog.poliswag.scanner_status.is_quest_scanning_complete = AsyncMock(
            return_value=None
        )
        await cog._check_quest_scan_progress()
        msg.edit.assert_not_called()

    async def test_elif_sends_new_message_when_no_tracking_message(self, cog):
        cog.poliswag.scanner_manager.is_day_change.return_value = False
        # After find_quest_scanning_message we still have None, then build
        # progress embed path ends in the `elif QUEST_CHANNEL` branch.
        cog.poliswag.utility.find_quest_scanning_message = AsyncMock(return_value=None)
        cog.poliswag.scanner_status.is_quest_scanning_complete = AsyncMock(
            return_value=quest_progress((1, 10, 10.0), (1, 10, 10.0))
        )
        await cog._check_quest_scan_progress()
        cog.poliswag.QUEST_CHANNEL.send.assert_awaited_once()

    async def test_unchanged_state_with_existing_message_skips_edit(self, cog):
        # Same per-area scanned pair on consecutive ticks, with a tracking
        # message already posted, must not re-render the embed.
        cog.poliswag.scanner_manager.is_day_change.return_value = False
        cog.poliswag.quest_scanning_message = MagicMock()
        cog.poliswag.quest_scanning_message.edit = AsyncMock()
        cog.poliswag.scanner_status.is_quest_scanning_complete = AsyncMock(
            return_value=quest_progress((5, 10, 50.0), (2, 8, 25.0))
        )
        await cog._check_quest_scan_progress()
        cog.poliswag.quest_scanning_message.edit.assert_awaited_once()
        await cog._check_quest_scan_progress()
        # Still just the one edit from the first tick.
        cog.poliswag.quest_scanning_message.edit.assert_awaited_once()

    async def test_deleted_message_self_heals_by_resending(self, cog):

        cog.poliswag.scanner_manager.is_day_change.return_value = False
        stale_message = MagicMock()
        stale_message.edit = AsyncMock(
            side_effect=discord.NotFound(MagicMock(status=404), "Unknown Message")
        )
        cog.poliswag.quest_scanning_message = stale_message
        cog.poliswag.QUEST_CHANNEL.send = AsyncMock(return_value=MagicMock())
        cog.poliswag.scanner_status.is_quest_scanning_complete = AsyncMock(
            return_value=quest_progress((5, 10, 50.0), (2, 8, 25.0))
        )
        await cog._check_quest_scan_progress()
        stale_message.edit.assert_awaited_once()
        cog.poliswag.QUEST_CHANNEL.send.assert_awaited_once()
        assert (
            cog.poliswag.quest_scanning_message
            is cog.poliswag.QUEST_CHANNEL.send.return_value
        )


# --- _build_progress_embed ----------------------------------------------------


class TestBuildProgressEmbed:
    @pytest.mark.parametrize(
        "percentage,expected_emoji",
        [
            (0.0, "🔍"),
            (30.0, "⏳"),
            (60.0, "⌛"),
            (90.0, "🔜"),
        ],
    )
    def test_emoji_selection(self, cog, percentage, expected_emoji):
        embed = cog._build_progress_embed(
            quest_progress((1, 10, percentage), (1, 10, percentage))
        )
        assert expected_emoji in embed.title
