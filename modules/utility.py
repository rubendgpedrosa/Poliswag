import asyncio
import logging
import logging.handlers
import re
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp
import discord

from modules.config import Config
from modules.http_client import get_session

_LOG_LINE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+ - \w+ - ")
# Niantic answers "\n", a length byte, then the version. Anything else (an error
# page, an empty body) must not be announced as a forced update.
_VERSION_BODY_RE = re.compile(r"[\x00-\x20]*(\d+(?:\.\d+)+)[\x00-\x20]*")

# Match the size/count already used for the Docker json-file log driver in
# docker-compose.prod.yaml, so both layers cap out around the same footprint.
LOG_MAX_BYTES = 10_000_000
LOG_BACKUP_COUNT = 5

# Bounded request for the Niantic forced-version endpoint, consistent with
# the other infra timeouts (quest_search HTTP_TIMEOUT_SECONDS=15, poracle
# default 15, shiny_availability 15). The shared session's default total
# timeout is minutes-long; without this a stalled version check would hold
# the scheduler tick open.
VERSION_CHECK_TIMEOUT = aiohttp.ClientTimeout(total=15)

# The version check runs every five minutes (cogs/scheduled.py) and a single
# timeout heals on the next one, so a network failure is a WARNING until it
# has lasted this many checks in a row (about fifteen minutes); then it is
# logged once as an ERROR, which reaches the owner's daily error digest.
VERSION_CHECK_ERROR_AFTER = 3

# What a failing request to the endpoint raises: aiohttp errors, the
# request timeout, and socket-level errors.
_VERSION_CHECK_NETWORK_ERRORS = (aiohttp.ClientError, asyncio.TimeoutError, OSError)


def describe_error(error: BaseException) -> str:
    """`Type: message`, or just `Type` when the message is empty (a timeout)."""
    name = type(error).__name__
    message = str(error)
    return f"{name}: {message}" if message else name


class FailureStreak:
    """Consecutive failures of a periodic operation that usually heals itself.

    The caller logs each failure as a WARNING and one ERROR per outage: when
    `fail()` returns True, the streak has just reached `threshold`. Any
    success calls `reset()` so the next outage is reported again.
    """

    def __init__(self, threshold: int):
        self.threshold = threshold
        self._count = 0

    @property
    def count(self) -> int:
        return self._count

    def fail(self) -> bool:
        """Count one failure; True exactly when the streak reaches the threshold."""
        self._count += 1
        return self._count == self.threshold

    def reset(self) -> None:
        self._count = 0


class Utility:
    def __init__(self, poliswag):
        self.poliswag = poliswag
        # Consecutive network failures of the version check; reset as soon
        # as the endpoint answers.
        self._version_check_streak = FailureStreak(VERSION_CHECK_ERROR_AFTER)

        # Setup logging directories
        log_dir = Path(Config.LOG_FILE).parent
        error_log_dir = Path(Config.ERROR_LOG_FILE).parent
        log_dir.mkdir(parents=True, exist_ok=True)
        error_log_dir.mkdir(parents=True, exist_ok=True)

        # Define log files
        self.LOG_FILE = Path(Config.LOG_FILE)
        self.ERROR_LOG_FILE = Path(Config.ERROR_LOG_FILE)

        # Create log files if they don't exist
        self.LOG_FILE.touch(exist_ok=True)
        self.ERROR_LOG_FILE.touch(exist_ok=True)

        # Configure logging
        self.logger = logging.getLogger("poliswag")
        self.logger.setLevel(logging.INFO)
        # Bare logging.x() calls elsewhere configure the root logger, which
        # then printed every line a second time on the console.
        self.logger.propagate = False

        if self.logger.handlers:
            self.logger.handlers.clear()

        info_file_handler = logging.handlers.RotatingFileHandler(
            self.LOG_FILE, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT
        )
        info_file_handler.setFormatter(
            logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
        )
        self.logger.addHandler(info_file_handler)

        console_handler = logging.StreamHandler()
        console_handler.setFormatter(
            logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
        )
        self.logger.addHandler(console_handler)

        self.error_logger = logging.getLogger("poliswag.error")
        self.error_logger.setLevel(logging.ERROR)
        self.error_logger.propagate = False

        if self.error_logger.handlers:
            self.error_logger.handlers.clear()

        error_file_handler = logging.handlers.RotatingFileHandler(
            self.ERROR_LOG_FILE, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT
        )
        error_file_handler.setFormatter(
            logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
        )
        self.error_logger.addHandler(error_file_handler)

    async def get_new_pokemongo_version(self):
        """The version Niantic forces now, when it is not the saved one.
        The caller saves it (save_pokemongo_version) once it is announced."""
        try:
            session = get_session()
            async with session.get(
                Config.NIANTIC_FORCED_VERSION_ENDPOINT,
                timeout=VERSION_CHECK_TIMEOUT,
            ) as response:
                self._version_check_streak.reset()
                if response.status != 200:
                    return None
                match = _VERSION_BODY_RE.fullmatch(await response.text())
                if match is None:
                    self.log_to_file(
                        "Pokemon version check: the answer is not a version", "WARNING"
                    )
                    return None
                retrieved_version = match.group(1)
        except _VERSION_CHECK_NETWORK_ERRORS as e:
            self._log_version_check_failure(e)
            return None
        except Exception as e:
            self.log_to_file(
                f"Error fetching Pokemon version: {describe_error(e)}", "ERROR"
            )
            return None

        # The database side is not a network blip: log it at once.
        try:
            result = await self.poliswag.db.get_data_from_database(
                "SELECT version FROM poliswag"
            )
            current_version = result[0]["version"] if result else None

            return retrieved_version if retrieved_version != current_version else None
        except Exception as e:
            self.log_to_file(
                f"Error fetching Pokemon version: {describe_error(e)}", "ERROR"
            )
            return None

    async def save_pokemongo_version(self, version: str) -> None:
        await self.poliswag.db.execute_query_to_database(
            "UPDATE poliswag SET version = %s", params=(version,)
        )

    def _log_version_check_failure(self, error: BaseException) -> None:
        """WARNING per failed check; one ERROR when the outage reaches
        VERSION_CHECK_ERROR_AFTER checks in a row."""
        message = f"Error fetching Pokemon version: {describe_error(error)}"
        if self._version_check_streak.fail():
            self.log_to_file(
                f"{message} ({VERSION_CHECK_ERROR_AFTER} checks in a row)", "ERROR"
            )
        else:
            self.log_to_file(message, "WARNING")

    def log_to_file(self, message, log_type="INFO"):
        if log_type == "ERROR" or log_type == "CRASH":
            self.error_logger.error(message)
        elif log_type == "WARNING":
            self.logger.warning(message)
        else:
            self.logger.info(message)

    def read_new_error_entries(self, since: datetime) -> list[str]:
        """Return the first line of every error-log entry logged after `since`.

        A multi-line entry (e.g. a CRASH with a traceback) is collapsed to
        just its first line — this feeds a short digest, not a log dump.
        Best-effort: does not look at rotated backups (error.log.1, ...), so
        an entry can be missed if enough errors rotate the file away between
        two checks — acceptable for a daily low-volume summary.
        """
        try:
            with open(self.ERROR_LOG_FILE, "r", errors="replace") as file:
                lines = file.readlines()
        except OSError as e:
            self.log_to_file(f"Error reading error log file: {e}", "ERROR")
            return []

        entries = []
        current_ts = None
        current_text = None
        for line in lines:
            match = _LOG_LINE_RE.match(line)
            if match:
                if current_ts is not None and current_ts > since:
                    entries.append(current_text)
                try:
                    current_ts = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    current_ts = None
                current_text = line.rstrip("\n")
        if current_ts is not None and current_ts > since:
            entries.append(current_text)
        return entries

    def time_now(self):
        return datetime.combine(datetime.now().date(), time.min).isoformat()

    async def send_embed_to_channel(self, channel, embed, files=None):
        try:
            if files:
                await channel.send(embed=embed, files=files)
            else:
                await channel.send(embed=embed)
        except discord.errors.Forbidden:
            self.log_to_file(f"No permission to send embed in {channel.name}", "ERROR")
        except Exception as e:
            self.log_to_file(f"Failed to send embed: {e}", "ERROR")

    async def find_quest_scanning_message(self, channel):
        if channel is None:
            return None
        try:
            # Today only: yesterday's message holds the results of that day.
            midnight = datetime.combine(
                datetime.now(ZoneInfo("Europe/Lisbon")),
                time(),
                ZoneInfo("Europe/Lisbon"),
            )
            async for message in channel.history(limit=100):
                if (
                    message.author == self.poliswag.user
                    and message.embeds
                    and "SCAN DE QUESTS" in (message.embeds[0].title or "").upper()
                    and message.created_at >= midnight
                ):
                    return message
            return None
        except Exception as e:
            self.log_to_file(f"Error finding quest scanning message: {e}", "ERROR")
            return None

    def format_datetime_string(self, dt_string):
        # ScrapedDuck mixes local wall times (no offset) and absolute times
        # (Z/explicit offset). Event DATETIME columns hold Lisbon wall time.
        dt = datetime.fromisoformat(dt_string.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(ZoneInfo("Europe/Lisbon"))
        return dt.strftime("%Y-%m-%d %H:%M:%S")
