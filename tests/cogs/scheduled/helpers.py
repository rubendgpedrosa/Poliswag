"""Stand-ins for the Scheduled cog's tests."""

from unittest.mock import AsyncMock, MagicMock

import discord

from modules.event_notices import EventNotices
from modules.fort_watcher import FortWatcher
from modules.hundo_alerts import HundoAlerts
from modules.shiny_alerts import ShinyAlerts
from modules.shiny_availability import ShinyAvailability
from modules.shiny_odds import ShinyOdds
from modules.tracking_health import TrackingHealth
from modules.trade_announcer import TradeAnnouncer
from modules.trade_digest import TradeDigest
from modules.trade_dm import TradeDM
from tests.fakes import FakeHandle


def _make_poliswag():
    poliswag = MagicMock()
    poliswag.retry_channels = AsyncMock()
    poliswag.db.get_data_from_database = AsyncMock(return_value=[])
    poliswag.db.execute_query_to_database = AsyncMock()
    poliswag.CONVIVIO_CHANNEL = MagicMock()
    poliswag.CONVIVIO_CHANNEL.send = AsyncMock()
    poliswag.QUEST_CHANNEL = MagicMock()
    poliswag.QUEST_CHANNEL.send = AsyncMock()
    poliswag.quest_scanning_message = None
    poliswag.utility.log_to_file = MagicMock()
    poliswag.utility.get_new_pokemongo_version = AsyncMock(return_value=None)
    poliswag.utility.save_pokemongo_version = AsyncMock()
    poliswag.utility.find_quest_scanning_message = AsyncMock(return_value=None)
    poliswag.utility.read_new_error_entries = MagicMock(return_value=[])
    poliswag.MOD_CHANNEL = MagicMock()
    poliswag.MOD_CHANNEL.send = AsyncMock()
    poliswag.lure_watcher.check_new_lures = AsyncMock(return_value=[])
    poliswag.lure_watcher.count_active_lures = AsyncMock(return_value=0)
    poliswag.change_presence = AsyncMock()
    poliswag.event_manager.mark_event_notified = AsyncMock()
    poliswag.event_manager.fetch_events = AsyncMock()
    poliswag.event_manager.check_current_events_changes = AsyncMock(return_value=None)
    poliswag.event_manager.get_event_type_key = MagicMock(return_value="community-day")
    poliswag.event_manager.get_event_emoji = MagicMock(return_value="🌟")
    poliswag.event_manager.get_event_link = MagicMock(return_value="http://link")
    poliswag.event_manager.format_end_time = MagicMock(return_value="Termina em 1h")
    poliswag.event_manager.event_colors = {"community-day": 0xFFCC00}
    poliswag.event_manager.get_weekly_events = AsyncMock(return_value=[])
    poliswag.event_stats.get_summary = AsyncMock(return_value=None)
    # No renderer in tests unless one asks: ended events use the text cards.
    poliswag.image_generator.generate_stat_board = AsyncMock(return_value=None)
    poliswag.image_generator.generate_week_board = AsyncMock(return_value=None)
    poliswag.quest_search.load_translation_data = MagicMock()
    poliswag.quest_search.load_masterfile_data = MagicMock(return_value=False)
    poliswag.quest_search.generate_pokemon_item_name_map = MagicMock()
    poliswag.quest_search.check_tracked = AsyncMock()
    poliswag.quest_exporter.export = AsyncMock()
    poliswag.scanner_manager.is_day_change = AsyncMock(return_value=False)
    poliswag.scanner_manager.update_quest_scanning_state = AsyncMock()
    poliswag.scanner_status.is_quest_scanning_complete = AsyncMock(return_value=None)
    poliswag.scanner_status.record_quest_scan_completion = AsyncMock()
    poliswag.scanner_status.get_workers_with_issues = AsyncMock(
        return_value={"downDevicesLeiria": [], "downDevicesMarinha": []}
    )
    poliswag.scanner_status.rename_voice_channels = AsyncMock()
    poliswag.account_monitor.update_channel_accounts_stats = AsyncMock()
    poliswag.account_guard.tick = AsyncMock()
    poliswag.site_db = FakeHandle()
    poliswag.poracle_db = FakeHandle()
    # The services the scheduler runs are built by the bot (main.py). Real
    # ones here too, so a pass exercises them the way production does.
    poliswag.event_notices = EventNotices(poliswag)
    poliswag.raid_board.tick = AsyncMock()
    poliswag.trade_announcer = TradeAnnouncer(poliswag)
    poliswag.trade_dm = TradeDM(poliswag)
    poliswag.trade_digest = TradeDigest(poliswag)
    poliswag.hundo_alerts = HundoAlerts(poliswag)
    poliswag.shiny_odds = ShinyOdds(poliswag)
    poliswag.shiny_availability = ShinyAvailability(poliswag)
    poliswag.shiny_alerts = ShinyAlerts(poliswag)
    poliswag.tracking_health = TrackingHealth(poliswag.site_db)
    poliswag.fort_watcher = FortWatcher(poliswag)
    return poliswag


async def _tick(cog):
    """One pass of every loop, in order: a minute of the scheduler."""
    for name in cog._runner.loops:
        await cog._pass(name)


def make_ctx(author_id="42", dm=False):
    ctx = MagicMock()
    ctx.author.id = author_id
    if dm:
        ctx.channel = MagicMock(spec=discord.DMChannel)
    else:
        ctx.channel = MagicMock()
        ctx.channel.send = AsyncMock()
    ctx.message.delete = AsyncMock()
    return ctx
