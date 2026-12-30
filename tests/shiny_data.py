"""Shiny alert stand-ins and rows, shared by the alert tests."""

from unittest.mock import AsyncMock, MagicMock

from modules.poracle_client import PoracleError
from modules.shiny_alerts import ShinyAlerts

OWNER = 111
PLAYER = "0123456789abcdef"
ZERO = "10000000000000000168"  # rolls 0 for PLAYER
OTHER = "1"  # rolls 113 for PLAYER
# draw 0.0031306 for PLAYER: shiny at 1/128, never at the base 1/512.
EVENT_ONLY = "18400000000000000035"


def make_alerts():
    """A ShinyAlerts over a stub bot and store."""
    bot = MagicMock()
    bot.db.get_data_from_database = AsyncMock(return_value=[])
    user = MagicMock()
    user.send = AsyncMock()
    bot.get_user.return_value = user
    # Poracle is "down" by default, so these tests exercise the bot's own
    # embed, the fallback. TestThroughPoracle covers the normal path.
    bot.poracle.test_pokemon = AsyncMock(side_effect=PoracleError("down"))
    a = ShinyAlerts(bot)
    a.channels.tick = AsyncMock()
    a.store = MagicMock(
        unannounced=AsyncMock(return_value=[]),
        mark_announced=AsyncMock(),
        recipients=AsyncMock(return_value=[]),
        watermark=AsyncMock(return_value=None),
        set_watermark=AsyncMock(),
        record_alert=AsyncMock(return_value=True),
        shiny_eligible=AsyncMock(return_value={(25, 0, 0), (570, 2108, 0)}),
        event_odds=AsyncMock(return_value={}),
        owns_shiny=AsyncMock(return_value=False),
        notifications_enabled=AsyncMock(return_value=True),
        notification_changes=AsyncMock(return_value=[]),
        claim_notification_change=AsyncMock(return_value=True),
        pending_settings=AsyncMock(return_value=[]),
        confirm_settings=AsyncMock(),
    )
    a.user = user
    return a


def spawn(encounter_id=ZERO, **over):
    row = {
        "id": encounter_id,
        "pokemon_id": 25,
        "form_id": 0,
        "lat": 39.7436,
        "lon": -8.8071,
        "expire_timestamp": 1791630000,
        "expire_timestamp_verified": 1,
        "seen_type": "encounter",
        "first_seen_timestamp": 1791629000,
        "iv": 97.8,
        "atk_iv": 15,
        "def_iv": 14,
        "sta_iv": 15,
        "cp": 812,
        "level": 27,
        "costume": 0,
        "gender": 2,
        "move_1": 202,
        "move_2": 88,
        "weight": 12.5,
        "height": 0.7,
        "size": 3,
        "weather": 0,
        "spawn_id": 0xD1F3A2B1C5,
        "pokestop_id": None,
        "is_event": 0,
        "updated": 1791629050,
        "pvp": None,
    }
    row.update(over)
    return row


def recipient(
    leiria=1, marinha=1, channel_id=None, discord_id=OWNER, notify_all=0, notify_hundo=1
):
    return {
        "discord_id": discord_id,
        "discord_name": "faynn",
        "channel_id": channel_id,
        "player_id": PLAYER,
        "alert_areas": ",".join(
            key for key, wanted in (("leiria", leiria), ("marinha", marinha)) if wanted
        ),
        "shiny_notify_all": notify_all,
        "shiny_notify_hundo": notify_hundo,
    }


def with_spawns(alerts, spawns, name="Pikachu", seen_shiny=True):
    """Route the three reads by what they select."""

    async def read(sql, params=None, **_):
        if "pokemon_shiny_stats" in sql:
            return [{"seen": 1}] if seen_shiny else []
        if "pokemon_name" in sql:
            return [{"name": name, "form_name": None, "form_id": 0}] if name else []
        return spawns

    alerts.poliswag.db.get_data_from_database = AsyncMock(side_effect=read)
    alerts.store.watermark.return_value = 1791628000
    alerts.store.recipients.return_value = [recipient()]
