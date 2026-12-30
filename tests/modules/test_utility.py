"""Tests for modules.utility.Utility pure-logic methods.

Utility.__init__ does heavy filesystem I/O (creates log directories, log files,
and attaches logging handlers). We bypass __init__ with Utility.__new__(Utility)
and manually attach only the attributes each test needs. This keeps the tests
fast and isolated from the filesystem.
"""

import asyncio
import logging
import logging.handlers
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import discord
import pytest

from modules.config import Config
from modules.utility import (
    _VERSION_BODY_RE,
    LOG_BACKUP_COUNT,
    LOG_MAX_BYTES,
    VERSION_CHECK_ERROR_AFTER,
    VERSION_CHECK_TIMEOUT,
    FailureStreak,
    Utility,
)


@pytest.fixture
def util():
    """A Utility instance with its I/O-heavy __init__ bypassed."""
    u = Utility.__new__(Utility)
    u.poliswag = MagicMock()
    u.poliswag.db = AsyncMock()
    u.logger = MagicMock(spec=logging.Logger)
    u.error_logger = MagicMock(spec=logging.Logger)
    u._version_check_streak = FailureStreak(VERSION_CHECK_ERROR_AFTER)
    return u


class TestInit:
    """Exercises the real __init__ (bypassed everywhere else in this file)
    against tmp_path, so the actual logging setup — including the
    RotatingFileHandler config — gets verified end-to-end at least once."""

    def _configure(self, tmp_path, mocker):
        log_file = tmp_path / "logs" / "actions.log"
        error_file = tmp_path / "logs" / "error.log"
        mocker.patch.object(Config, "LOG_FILE", str(log_file))
        mocker.patch.object(Config, "ERROR_LOG_FILE", str(error_file))
        return log_file, error_file

    def test_creates_directories_and_files(self, tmp_path, mocker):
        log_file, error_file = self._configure(tmp_path, mocker)
        u = Utility(poliswag=MagicMock())
        assert log_file.exists()
        assert error_file.exists()
        assert u.LOG_FILE == log_file
        assert u.ERROR_LOG_FILE == error_file

    def test_configures_rotating_handlers(self, tmp_path, mocker):
        self._configure(tmp_path, mocker)
        u = Utility(poliswag=MagicMock())

        info_handlers = [
            h
            for h in u.logger.handlers
            if isinstance(h, logging.handlers.RotatingFileHandler)
        ]
        assert len(info_handlers) == 1
        assert info_handlers[0].maxBytes == LOG_MAX_BYTES
        assert info_handlers[0].backupCount == LOG_BACKUP_COUNT
        assert u.logger.level == logging.INFO

        error_handlers = [
            h
            for h in u.error_logger.handlers
            if isinstance(h, logging.handlers.RotatingFileHandler)
        ]
        assert len(error_handlers) == 1
        assert u.error_logger.level == logging.ERROR
        assert u.error_logger.propagate is False

    def test_log_to_file_writes_through_to_disk(self, tmp_path, mocker):
        log_file, error_file = self._configure(tmp_path, mocker)
        u = Utility(poliswag=MagicMock())
        u.log_to_file("hello world", "INFO")
        u.log_to_file("boom", "ERROR")
        assert "hello world" in log_file.read_text()
        assert "boom" in error_file.read_text()

    def test_warning_is_written_as_warning_and_not_to_the_error_log(
        self, tmp_path, mocker
    ):
        log_file, error_file = self._configure(tmp_path, mocker)
        u = Utility(poliswag=MagicMock())
        u.log_to_file("slow minute", "WARNING")
        assert " - WARNING - slow minute" in log_file.read_text()
        assert "slow minute" not in error_file.read_text()

    def test_poliswag_logger_does_not_propagate(self, tmp_path, mocker):
        self._configure(tmp_path, mocker)
        u = Utility(poliswag=MagicMock())
        assert u.logger.propagate is False

    def test_lines_reach_own_handlers_but_not_the_root_logger(self, tmp_path, mocker):
        self._configure(tmp_path, mocker)
        u = Utility(poliswag=MagicMock())
        own = MagicMock(spec=logging.Handler, level=logging.NOTSET)
        root = MagicMock(spec=logging.Handler, level=logging.NOTSET)
        u.logger.addHandler(own)
        logging.getLogger().addHandler(root)
        try:
            u.log_to_file("only once", "INFO")
        finally:
            u.logger.removeHandler(own)
            logging.getLogger().removeHandler(root)
        assert [r.getMessage() for (r,), _ in own.handle.call_args_list] == [
            "only once"
        ]
        root.handle.assert_not_called()

    def test_reinitializing_does_not_duplicate_handlers(self, tmp_path, mocker):
        self._configure(tmp_path, mocker)
        Utility(poliswag=MagicMock())
        u2 = Utility(poliswag=MagicMock())
        assert len(u2.logger.handlers) == 2  # rotating file + console
        assert len(u2.error_logger.handlers) == 1


class TestFailureStreak:
    def test_below_threshold_is_false(self):
        streak = FailureStreak(3)
        assert [streak.fail(), streak.fail()] == [False, False]
        assert streak.count == 2

    def test_reaching_threshold_is_true_once(self):
        streak = FailureStreak(3)
        streak.fail()
        streak.fail()
        assert streak.fail() is True
        assert streak.count == 3

    def test_beyond_threshold_stays_false(self):
        streak = FailureStreak(2)
        results = [streak.fail() for _ in range(6)]
        assert results == [False, True, False, False, False, False]

    def test_reset_starts_over(self):
        streak = FailureStreak(2)
        streak.fail()
        streak.fail()
        streak.reset()
        assert streak.count == 0
        assert streak.fail() is False
        assert streak.fail() is True

    def test_count_is_read_only(self):
        streak = FailureStreak(2)
        with pytest.raises(AttributeError):
            streak.count = 5


class TestLogToFile:
    def test_info_goes_to_info_logger(self, util):
        util.log_to_file("hello", "INFO")
        util.logger.info.assert_called_once_with("hello")
        util.error_logger.error.assert_not_called()

    def test_default_log_type_is_info(self, util):
        util.log_to_file("hello")
        util.logger.info.assert_called_once_with("hello")

    def test_error_goes_to_error_logger(self, util):
        util.log_to_file("boom", "ERROR")
        util.error_logger.error.assert_called_once_with("boom")
        util.logger.info.assert_not_called()

    def test_crash_goes_to_error_logger(self, util):
        util.log_to_file("crashed", "CRASH")
        util.error_logger.error.assert_called_once_with("crashed")

    def test_unknown_log_type_falls_through_to_info(self, util):
        # Anything not ERROR/CRASH/WARNING is treated as INFO.
        util.log_to_file("debug message", "DEBUG")
        util.logger.info.assert_called_once_with("debug message")
        util.logger.warning.assert_not_called()

    def test_warning_goes_to_warning_not_the_error_logger(self, util):
        util.log_to_file("x", "WARNING")
        util.logger.warning.assert_called_once_with("x")
        util.logger.info.assert_not_called()
        util.error_logger.error.assert_not_called()


class TestTimeNow:
    def test_returns_iso_string_at_midnight(self, util):
        result = util.time_now()
        # Format: YYYY-MM-DDT00:00:00
        assert isinstance(result, str)
        assert "T00:00:00" in result
        # Date portion matches today.
        today = datetime.now().date().isoformat()
        assert result.startswith(today)


class TestFormatDatetimeString:
    @pytest.mark.parametrize(
        "source, expected",
        [
            ("2026-09-26T09:00:00.000Z", "2026-09-26 10:00:00"),
            ("2026-01-26T09:00:00Z", "2026-01-26 09:00:00"),
            ("2026-09-26T10:00:00.000", "2026-09-26 10:00:00"),
            ("2026-09-26T10:00:00+02:00", "2026-09-26 09:00:00"),
            ("2026-09-26T23:30:00Z", "2026-09-27 00:30:00"),
            ("2026-03-29T00:30:00Z", "2026-03-29 00:30:00"),
            ("2026-03-29T01:30:00Z", "2026-03-29 02:30:00"),
            ("2026-10-25T00:30:00Z", "2026-10-25 01:30:00"),
            ("2026-10-25T01:30:00Z", "2026-10-25 01:30:00"),
        ],
    )
    def test_converts_absolute_times_to_lisbon(self, util, source, expected):
        assert util.format_datetime_string(source) == expected

    def test_strips_Z_T_and_millis(self, util):
        assert (
            util.format_datetime_string("2024-01-02T15:04:05.123Z")
            == "2024-01-02 15:04:05"
        )

    def test_handles_no_fractional_seconds(self, util):
        assert (
            util.format_datetime_string("2024-01-02T15:04:05Z") == "2024-01-02 15:04:05"
        )

    def test_handles_no_trailing_Z(self, util):
        assert (
            util.format_datetime_string("2024-01-02T15:04:05") == "2024-01-02 15:04:05"
        )

    def test_handles_no_T_separator(self, util):
        # Nothing to split → pass-through minus the Z.
        assert (
            util.format_datetime_string("2024-01-02 15:04:05Z") == "2024-01-02 15:04:05"
        )


class TestReadNewErrorEntries:
    def test_returns_entries_strictly_after_since(self, util, tmp_path):
        log = tmp_path / "error.log"
        log.write_text(
            "2026-04-07 09:00:00,000 - ERROR - old one\n"
            "2026-04-07 10:00:00,000 - ERROR - new one\n"
            "2026-04-07 11:00:00,000 - CRASH - newer one\n"
        )
        util.ERROR_LOG_FILE = log
        since = datetime(2026, 4, 7, 9, 30, 0)
        entries = util.read_new_error_entries(since)
        assert entries == [
            "2026-04-07 10:00:00,000 - ERROR - new one",
            "2026-04-07 11:00:00,000 - CRASH - newer one",
        ]

    def test_multiline_traceback_collapses_to_first_line(self, util, tmp_path):
        log = tmp_path / "error.log"
        log.write_text(
            "2026-04-07 10:00:00,000 - CRASH - boom\n"
            "Traceback (most recent call last):\n"
            '  File "main.py", line 1, in <module>\n'
            "ValueError: boom\n"
        )
        util.ERROR_LOG_FILE = log
        entries = util.read_new_error_entries(datetime(2026, 4, 7, 9, 0, 0))
        assert entries == ["2026-04-07 10:00:00,000 - CRASH - boom"]

    def test_no_entries_after_since_returns_empty_list(self, util, tmp_path):
        log = tmp_path / "error.log"
        log.write_text("2026-04-07 09:00:00,000 - ERROR - old one\n")
        util.ERROR_LOG_FILE = log
        entries = util.read_new_error_entries(datetime(2026, 4, 7, 10, 0, 0))
        assert entries == []

    def test_missing_file_logs_and_returns_empty_list(self, util, tmp_path):
        util.ERROR_LOG_FILE = tmp_path / "nope.log"
        entries = util.read_new_error_entries(datetime(2026, 4, 7, 9, 0, 0))
        assert entries == []
        util.error_logger.error.assert_called_once()

    def test_syntactically_matching_but_invalid_timestamp_is_skipped(
        self, util, tmp_path
    ):
        # Matches the digit-shaped regex but is not a real calendar date/time
        # (month 13) — strptime raises, and the entry is dropped rather than
        # crashing the whole read.
        log = tmp_path / "error.log"
        log.write_text(
            "2026-13-45 25:99:99,000 - ERROR - corrupted line\n"
            "2026-04-07 10:00:00,000 - ERROR - real one\n"
        )
        util.ERROR_LOG_FILE = log
        entries = util.read_new_error_entries(datetime(2026, 4, 7, 9, 0, 0))
        assert entries == ["2026-04-07 10:00:00,000 - ERROR - real one"]

    def test_undecodable_bytes_do_not_lose_the_digest(self, util, tmp_path):
        log = tmp_path / "error.log"
        log.write_bytes(b"\x00\xff\n2026-04-07 10:00:00,000 - ERROR - real one\n")
        util.ERROR_LOG_FILE = log
        entries = util.read_new_error_entries(datetime(2026, 4, 7, 9, 0, 0))
        assert entries == ["2026-04-07 10:00:00,000 - ERROR - real one"]


class TestSendEmbedToChannel:
    async def test_sends_embed(self, util):
        channel = MagicMock()

        async def fake_send(*, embed):
            channel.sent_embed = embed

        channel.send = fake_send
        await util.send_embed_to_channel(channel, "EMBED")
        assert channel.sent_embed == "EMBED"

    async def test_logs_on_generic_exception(self, util):
        channel = MagicMock()
        channel.name = "general"

        async def raise_boom(*, embed):
            raise RuntimeError("boom")

        channel.send = raise_boom
        await util.send_embed_to_channel(channel, "EMBED")
        util.error_logger.error.assert_called_once()
        assert "Failed to send embed" in util.error_logger.error.call_args.args[0]

    async def test_logs_on_forbidden(self, util):
        channel = MagicMock()
        channel.name = "general"

        async def raise_forbidden(*, embed):
            raise discord.errors.Forbidden(MagicMock(status=403, reason=""), "nope")

        channel.send = raise_forbidden
        await util.send_embed_to_channel(channel, "EMBED")
        util.error_logger.error.assert_called_once()
        assert "No permission" in util.error_logger.error.call_args.args[0]


class _AsyncMessageIter:
    """Async-iterable stand-in for channel.history()."""

    def __init__(self, messages):
        self._messages = messages

    def __aiter__(self):
        async def gen():
            for m in self._messages:
                yield m

        return gen()


class TestFindQuestScanningMessage:
    async def test_returns_none_when_channel_is_none(self, util):
        assert await util.find_quest_scanning_message(None) is None

    async def test_finds_matching_message_from_today(self, util, mocker):
        from datetime import timezone

        embed = MagicMock()
        embed.title = "SCAN DE QUESTS — Leiria"
        match = MagicMock()
        match.author = util.poliswag.user
        match.embeds = [embed]
        # created_at must be timezone-aware (as Discord always provides)
        match.created_at = datetime.now(timezone.utc)
        channel = MagicMock()
        channel.history = MagicMock(return_value=_AsyncMessageIter([match]))
        result = await util.find_quest_scanning_message(channel)
        assert result is match

    async def test_the_results_of_yesterday_are_not_the_message_of_today(self, util):
        from zoneinfo import ZoneInfo

        lisbon = ZoneInfo("Europe/Lisbon")
        midnight = datetime.combine(datetime.now(lisbon), datetime.min.time(), lisbon)
        embed = MagicMock()
        embed.title = "✅ SCAN DE QUESTS CONCLUÍDO!"
        old = MagicMock(author=util.poliswag.user, embeds=[embed])
        old.created_at = midnight - timedelta(minutes=1)
        channel = MagicMock()
        channel.history = MagicMock(return_value=_AsyncMessageIter([old]))
        assert await util.find_quest_scanning_message(channel) is None

    async def test_an_embed_without_a_title_is_passed_over(self, util):
        from datetime import timezone

        now = datetime.now(timezone.utc)
        summary = MagicMock(
            author=util.poliswag.user, embeds=[MagicMock(title=None)], created_at=now
        )
        scan = MagicMock(
            author=util.poliswag.user,
            embeds=[MagicMock(title="SCAN DE QUESTS")],
            created_at=now,
        )
        channel = MagicMock()
        channel.history = MagicMock(return_value=_AsyncMessageIter([summary, scan]))
        assert await util.find_quest_scanning_message(channel) is scan

    async def test_returns_none_when_author_differs(self, util):
        today = datetime.now().date()
        embed = MagicMock()
        embed.title = "SCAN DE QUESTS"
        other = MagicMock()
        other.author = MagicMock(name="someone_else")
        other.embeds = [embed]
        other.created_at = datetime.combine(today, datetime.min.time())
        channel = MagicMock()
        channel.history = MagicMock(return_value=_AsyncMessageIter([other]))
        assert await util.find_quest_scanning_message(channel) is None

    async def test_returns_none_when_no_matching_embed(self, util):
        msg = MagicMock()
        msg.author = util.poliswag.user
        msg.embeds = []
        channel = MagicMock()
        channel.history = MagicMock(return_value=_AsyncMessageIter([msg]))
        assert await util.find_quest_scanning_message(channel) is None

    async def test_exception_is_logged_and_returns_none(self, util):
        channel = MagicMock()
        channel.history = MagicMock(side_effect=RuntimeError("boom"))
        assert await util.find_quest_scanning_message(channel) is None
        util.error_logger.error.assert_called_once()


class TestVersionBody:
    @pytest.mark.parametrize(
        "body, version",
        [("\n\x070.441.2", "0.441.2"), ("\n\x080.441.10", "0.441.10")],
    )
    def test_the_length_byte_is_dropped(self, body, version):
        assert _VERSION_BODY_RE.fullmatch(body).group(1) == version

    @pytest.mark.parametrize("body", ["", "\n", "<html>nginx 1.25.3</html>", "503"])
    async def test_anything_else_is_not_announced(self, util, mocker, body):
        response = MagicMock(status=200, text=AsyncMock(return_value=body))
        session = MagicMock()
        session.get.return_value.__aenter__ = AsyncMock(return_value=response)
        session.get.return_value.__aexit__ = AsyncMock(return_value=False)
        mocker.patch("modules.utility.get_session", return_value=session)
        assert await util.get_new_pokemongo_version() is None
        util.poliswag.db.execute_query_to_database.assert_not_called()


class TestGetNewPokemongoVersion:
    async def test_returns_none_when_version_unchanged(self, util, mocker):
        session_get_response = MagicMock()
        session_get_response.status = 200

        async def fake_text():
            return "1.2.3\x07"

        session_get_response.text = fake_text

        class _CM:
            async def __aenter__(self_inner):
                return session_get_response

            async def __aexit__(self_inner, *exc):
                return False

        class _Session:
            async def __aenter__(self_inner):
                return self_inner

            async def __aexit__(self_inner, *exc):
                return False

            def get(self_inner, url, **kwargs):
                return _CM()

        mocker.patch("modules.utility.get_session", return_value=_Session())
        util.poliswag.db.get_data_from_database.return_value = [{"version": "1.2.3"}]
        result = await util.get_new_pokemongo_version()
        assert result is None
        util.poliswag.db.execute_query_to_database.assert_not_called()

    async def test_returns_a_changed_version_and_saves_it_only_when_told(
        self, util, mocker
    ):
        response = MagicMock()
        response.status = 200

        async def fake_text():
            return "2.0.0"

        response.text = fake_text

        class _CM:
            async def __aenter__(self_inner):
                return response

            async def __aexit__(self_inner, *exc):
                return False

        class _Session:
            async def __aenter__(self_inner):
                return self_inner

            async def __aexit__(self_inner, *exc):
                return False

            def get(self_inner, url, **kwargs):
                return _CM()

        mocker.patch("modules.utility.get_session", return_value=_Session())
        util.poliswag.db.get_data_from_database.return_value = [{"version": "1.0.0"}]
        result = await util.get_new_pokemongo_version()
        assert result == "2.0.0"
        util.poliswag.db.execute_query_to_database.assert_not_called()
        await util.save_pokemongo_version(result)
        util.poliswag.db.execute_query_to_database.assert_called_once_with(
            "UPDATE poliswag SET version = %s", params=("2.0.0",)
        )

    async def test_non_200_returns_none(self, util, mocker):
        response = MagicMock()
        response.status = 500

        class _CM:
            async def __aenter__(self_inner):
                return response

            async def __aexit__(self_inner, *exc):
                return False

        class _Session:
            async def __aenter__(self_inner):
                return self_inner

            async def __aexit__(self_inner, *exc):
                return False

            def get(self_inner, url, **kwargs):
                return _CM()

        mocker.patch("modules.utility.get_session", return_value=_Session())
        assert await util.get_new_pokemongo_version() is None

    async def test_exception_logged_and_returns_none(self, util, mocker):
        mocker.patch("modules.utility.get_session", side_effect=RuntimeError("boom"))
        assert await util.get_new_pokemongo_version() is None
        util.error_logger.error.assert_called_once()

    async def test_empty_db_result_treats_current_as_none(self, util, mocker):
        response = MagicMock()
        response.status = 200

        async def fake_text():
            return "3.0.0"

        response.text = fake_text

        class _CM:
            async def __aenter__(self_inner):
                return response

            async def __aexit__(self_inner, *exc):
                return False

        class _Session:
            async def __aenter__(self_inner):
                return self_inner

            async def __aexit__(self_inner, *exc):
                return False

            def get(self_inner, url, **kwargs):
                return _CM()

        mocker.patch("modules.utility.get_session", return_value=_Session())
        util.poliswag.db.get_data_from_database.return_value = []
        result = await util.get_new_pokemongo_version()
        assert result == "3.0.0"

    async def test_request_uses_bounded_timeout(self, util, mocker):
        response = MagicMock()
        response.status = 200

        async def fake_text():
            return "9.9.9"

        response.text = fake_text
        seen = {}

        class _CM:
            async def __aenter__(self_inner):
                return response

            async def __aexit__(self_inner, *exc):
                return False

        class _Session:
            def get(self_inner, url, **kwargs):
                seen.update(kwargs)
                return _CM()

        mocker.patch("modules.utility.get_session", return_value=_Session())
        util.poliswag.db.get_data_from_database.return_value = [{"version": "1.0.0"}]
        result = await util.get_new_pokemongo_version()
        assert result == "9.9.9"
        assert "timeout" in seen
        timeout = seen["timeout"]
        assert isinstance(timeout, aiohttp.ClientTimeout)
        assert timeout == VERSION_CHECK_TIMEOUT
        assert timeout.total == 15

    async def test_timeout_returns_none_without_updating_version(self, util, mocker):
        seen = {}

        class _Session:
            def get(self_inner, url, **kwargs):
                seen.update(kwargs)

                class _Boom:
                    async def __aenter__(_self):
                        raise asyncio.TimeoutError("timed out")

                    async def __aexit__(_self, *exc):
                        return False

                return _Boom()

        mocker.patch("modules.utility.get_session", return_value=_Session())
        result = await util.get_new_pokemongo_version()
        assert result is None
        util.poliswag.db.execute_query_to_database.assert_not_called()
        # One timeout heals on the next tick: WARNING, not ERROR.
        util.error_logger.error.assert_not_called()
        util.logger.warning.assert_called_once_with(
            "Error fetching Pokemon version: TimeoutError: timed out"
        )
        assert "timeout" in seen
        assert seen["timeout"] == VERSION_CHECK_TIMEOUT


class _VersionEndpoint:
    """A session whose next requests fail or answer, in the order queued."""

    def __init__(self):
        self.outcomes = []

    def get(self, url, **kwargs):
        outcome = self.outcomes.pop(0)

        class _CM:
            async def __aenter__(_self):
                if isinstance(outcome, BaseException):
                    raise outcome
                response = MagicMock()
                response.status = outcome

                async def text():
                    return "1.0.0"

                response.text = text
                return response

            async def __aexit__(_self, *exc):
                return False

        return _CM()


class TestVersionCheckFailureLevels:
    @pytest.fixture
    def endpoint(self, util, mocker):
        endpoint = _VersionEndpoint()
        mocker.patch("modules.utility.get_session", return_value=endpoint)
        util.poliswag.db.get_data_from_database.return_value = [{"version": "1.0.0"}]
        return endpoint

    async def test_one_timeout_is_a_warning_naming_the_type(self, util, endpoint):
        # A real timeout has an empty message; the line still says what failed.
        endpoint.outcomes = [asyncio.TimeoutError()]
        assert await util.get_new_pokemongo_version() is None
        util.error_logger.error.assert_not_called()
        util.logger.warning.assert_called_once_with(
            "Error fetching Pokemon version: TimeoutError"
        )

    async def test_client_error_keeps_its_message(self, util, endpoint):
        endpoint.outcomes = [aiohttp.ClientPayloadError("connection reset")]
        await util.get_new_pokemongo_version()
        util.error_logger.error.assert_not_called()
        util.logger.warning.assert_called_once_with(
            "Error fetching Pokemon version: ClientPayloadError: connection reset"
        )

    async def test_persistent_failure_logs_exactly_one_error(self, util, endpoint):
        endpoint.outcomes = [asyncio.TimeoutError()] * (VERSION_CHECK_ERROR_AFTER + 5)
        for _ in range(VERSION_CHECK_ERROR_AFTER - 1):
            await util.get_new_pokemongo_version()
        util.error_logger.error.assert_not_called()

        await util.get_new_pokemongo_version()
        util.error_logger.error.assert_called_once()
        assert "TimeoutError" in util.error_logger.error.call_args.args[0]

        for _ in range(5):
            await util.get_new_pokemongo_version()
        util.error_logger.error.assert_called_once()
        assert util.logger.warning.call_count == VERSION_CHECK_ERROR_AFTER - 1 + 5

    async def test_any_answer_resets_the_count(self, util, endpoint):
        # 9 failures, an answer (even a 500), 9 more: never ten in a row.
        before = VERSION_CHECK_ERROR_AFTER - 1
        endpoint.outcomes = (
            [asyncio.TimeoutError()] * before
            + [500]
            + [asyncio.TimeoutError()] * before
        )
        for _ in range(len(endpoint.outcomes)):
            await util.get_new_pokemongo_version()
        util.error_logger.error.assert_not_called()

    async def test_new_outage_after_recovery_errors_again(self, util, endpoint):
        n = VERSION_CHECK_ERROR_AFTER
        endpoint.outcomes = (
            [asyncio.TimeoutError()] * n + [200] + [asyncio.TimeoutError()] * n
        )
        for _ in range(len(endpoint.outcomes)):
            await util.get_new_pokemongo_version()
        assert util.error_logger.error.call_count == 2

    async def test_database_failure_is_an_error_at_once(self, util, endpoint):
        endpoint.outcomes = [200]
        util.poliswag.db.get_data_from_database.side_effect = RuntimeError("db down")
        assert await util.get_new_pokemongo_version() is None
        util.error_logger.error.assert_called_once_with(
            "Error fetching Pokemon version: RuntimeError: db down"
        )
        util.logger.info.assert_not_called()
        util.logger.warning.assert_not_called()
