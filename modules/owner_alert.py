"""Send Pokémon GO operational alerts directly to the owner's Discord DMs."""

import asyncio
import time

import aiohttp
import discord

from modules.config import Config
from modules.embeds import status_embed
from modules.state_store import StateFile
from modules.utility import FailureStreak, describe_error

RECOVERED_COLOR = 0x2ECC71
# How long a health check waits for a Discord send before it goes on without
# it. One request to an unreachable Discord takes about 155 s (2026-12-28).
SEND_WAIT = 10
# Network failures in a row, per kind of delivery, before one ERROR.
DELIVERY_ERROR_AFTER = 10
_NETWORK_ERRORS = (
    aiohttp.ClientError,
    TimeoutError,
    OSError,
    discord.DiscordServerError,
)


class Outbox:
    """Discord sends that never hold their caller for long.

    A send that outlasts SEND_WAIT is not cancelled (cancelling one half-way
    is how a notice goes out twice): it finishes in the background, and while
    it is pending the same `key` is not sent again. Sends of one `lane` go out
    one at a time, in order, so two notices never race for the scanner card.
    `send` returns True once delivered and records that itself, because its
    caller may be gone by then.
    """

    def __init__(self):
        self._lanes: dict[str, asyncio.Lock] = {}
        self._pending: dict[str, asyncio.Task] = {}
        self.streaks: dict[str, FailureStreak] = {}

    def pending(self, prefix: str) -> bool:
        return any(key.startswith(prefix) for key in self._pending)

    async def deliver(self, lane: str, key: str, send) -> bool | None:
        """True delivered, False failed, None still on its way."""
        if key in self._pending:
            return None
        lock = self._lanes.setdefault(lane, asyncio.Lock())

        async def run():
            try:
                async with lock:
                    return bool(await send())
            finally:
                self._pending.pop(key, None)

        task = self._pending[key] = asyncio.create_task(run(), name=f"send:{key}")
        done, _ = await asyncio.wait({task}, timeout=SEND_WAIT)
        return task.result() if done else None


def outbox_for(poliswag) -> Outbox:
    """The bot's one outbox."""
    return vars(poliswag).setdefault("_discord_outbox", Outbox())


def log_delivery_failure(poliswag, kind: str, what: str, error: Exception) -> None:
    """A network failure is a WARNING, and one ERROR once DELIVERY_ERROR_AFTER
    in a row failed; anything else (refused, a bug) is an ERROR at once."""
    message = f"{what}: {describe_error(error)}"
    level = "ERROR"
    if isinstance(error, _NETWORK_ERRORS):
        streak = outbox_for(poliswag).streaks.setdefault(
            kind, FailureStreak(DELIVERY_ERROR_AFTER)
        )
        level = "ERROR" if streak.fail() else "WARNING"
    poliswag.utility.log_to_file(message, level)


def log_delivery_ok(poliswag, kind: str) -> None:
    """End the failure streak, with one line if it had raised an ERROR."""
    streak = outbox_for(poliswag).streaks.get(kind)
    if streak is None:
        return
    if streak.count >= streak.threshold:
        poliswag.utility.log_to_file(
            f"{kind} delivery is back after {streak.count} failures", "INFO"
        )
    streak.reset()


def _duration(seconds):
    minutes = max(1, round(seconds / 60))
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60:02d} min"


async def notify_owner(
    poliswag, text, *, title, tag, incident=None, resolved=False, color=None
):
    """Return True once Discord accepts the alert.

    Keep `tag` for compatibility with callers that identify alert categories.
    With `incident`, the alert is one message per incident (owner,
    2026-11-15): the first call sends it and remembers it; the call with
    ``resolved=True`` edits that message into the recovery (green, with how
    long it lasted) instead of sending another. If the message is gone, the
    recovery is sent as a new one.
    """
    if not Config.MY_ID:
        poliswag.utility.log_to_file("Owner alert: MY_ID is not configured", "ERROR")
        return False
    store = StateFile("owner-incidents") if incident else None
    open_incidents = store.load() if store else {}
    try:
        user = poliswag.get_user(Config.MY_ID) or await poliswag.fetch_user(
            Config.MY_ID
        )
        if resolved:
            opened = open_incidents.pop(incident, None) if incident else None
            if isinstance(opened, dict) and isinstance(opened.get("at"), (int, float)):
                text = f"{text}\nDurou {_duration(time.time() - opened['at'])}."
            embed = status_embed(title, text, color=color or RECOVERED_COLOR)
            edited = False
            if isinstance(opened, dict) and opened.get("message"):
                try:
                    channel = user.dm_channel or await user.create_dm()
                    await channel.get_partial_message(int(opened["message"])).edit(
                        embed=embed
                    )
                    edited = True
                except (discord.HTTPException, ValueError, TypeError):
                    edited = False
            if not edited:
                await user.send(embed=embed)
            if store:
                # Read again: another alert may have been saved meanwhile.
                latest = store.load()
                latest.pop(incident, None)
                store.save(latest)
            log_delivery_ok(poliswag, "Owner alert")
            return True
        message = await user.send(embed=status_embed(title, text, color=color))
    except (discord.HTTPException, aiohttp.ClientError, TimeoutError, OSError) as error:
        log_delivery_failure(
            poliswag,
            "Owner alert",
            f'Owner alert "{title}": Discord delivery failed',
            error,
        )
        return False
    log_delivery_ok(poliswag, "Owner alert")
    if store:
        open_incidents = store.load()
        open_incidents[incident] = {
            "message": str(getattr(message, "id", "") or ""),
            "at": time.time(),
        }
        store.save(open_incidents)
    return True
