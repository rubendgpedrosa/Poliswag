"""The weekly digest step and its saved date."""

import datetime as real_datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from cogs.scheduled import Scheduled
from tests.cogs.scheduled.helpers import _make_poliswag

# --- _load_digest_date / _save_digest_date -----------------------------------


class TestLoadDigestDate:
    """__init__ can't await, so the date is loaded lazily via cog_load ->
    _load_digest_date instead of at construction time — see cog_load."""

    async def test_returns_none_when_db_empty(self):
        poliswag = _make_poliswag()
        poliswag.db.get_data_from_database = AsyncMock(return_value=[])
        c = Scheduled(poliswag)
        assert c._last_weekly_digest_monday is None
        assert await c._load_digest_date() is None

    async def test_returns_date_when_row_has_date_object(self):
        poliswag = _make_poliswag()
        d = real_datetime.date(2026, 4, 7)
        poliswag.db.get_data_from_database = AsyncMock(
            return_value=[{"last_weekly_digest_date": d}]
        )
        c = Scheduled(poliswag)
        assert await c._load_digest_date() == d

    async def test_parses_isoformat_string(self):
        poliswag = _make_poliswag()
        poliswag.db.get_data_from_database = AsyncMock(
            return_value=[{"last_weekly_digest_date": "2026-04-07"}]
        )
        c = Scheduled(poliswag)
        assert await c._load_digest_date() == real_datetime.date(2026, 4, 7)

    async def test_exception_returns_none(self):
        poliswag = _make_poliswag()
        poliswag.db.get_data_from_database = AsyncMock(
            side_effect=RuntimeError("db down")
        )
        c = Scheduled(poliswag)
        assert await c._load_digest_date() is None

    async def test_none_value_returns_none(self):
        poliswag = _make_poliswag()
        poliswag.db.get_data_from_database = AsyncMock(
            return_value=[{"last_weekly_digest_date": None}]
        )
        c = Scheduled(poliswag)
        assert await c._load_digest_date() is None


class TestSaveDigestDate:
    async def test_calls_update_query(self, cog):
        d = real_datetime.date(2026, 4, 6)
        await cog._save_digest_date(d)
        cog.poliswag.db.execute_query_to_database.assert_called_once()
        _, kwargs = cog.poliswag.db.execute_query_to_database.call_args
        assert kwargs["params"] == ("2026-04-06",)


# --- _check_weekly_digest -----------------------------------------------------


class TestCheckWeeklyDigest:
    async def test_non_monday_skips(self, cog):
        tue = real_datetime.datetime(2026, 4, 7, 10, 0)  # Tuesday
        cog.poliswag.event_notices.send_weekly_digest = AsyncMock()
        with patch("cogs.scheduled.datetime") as mock_dt:
            mock_dt.datetime.now.return_value = tue
            await cog._check_weekly_digest()
        cog.poliswag.event_notices.send_weekly_digest.assert_not_called()

    async def test_monday_before_9am_skips(self, cog):
        early_mon = real_datetime.datetime(2026, 4, 6, 8, 59)
        cog._last_weekly_digest_monday = None
        cog.poliswag.event_notices.send_weekly_digest = AsyncMock()
        with patch("cogs.scheduled.datetime") as mock_dt:
            mock_dt.datetime.now.return_value = early_mon
            await cog._check_weekly_digest()
        cog.poliswag.event_notices.send_weekly_digest.assert_not_called()

    async def test_monday_same_day_skips(self, cog):
        mon = real_datetime.datetime(2026, 4, 6, 10, 0)
        cog._last_weekly_digest_monday = mon.date()
        cog.poliswag.event_notices.send_weekly_digest = AsyncMock()
        with patch("cogs.scheduled.datetime") as mock_dt:
            mock_dt.datetime.now.return_value = mon
            await cog._check_weekly_digest()
        cog.poliswag.event_notices.send_weekly_digest.assert_not_called()

    async def test_new_monday_after_9am_sends_and_persists(self, cog):
        mon = real_datetime.datetime(2026, 4, 6, 10, 0)
        cog._last_weekly_digest_monday = None
        cog.poliswag.event_notices.send_weekly_digest = AsyncMock()
        cog._save_digest_date = AsyncMock()
        with patch("cogs.scheduled.datetime") as mock_dt:
            mock_dt.datetime.now.return_value = mon
            await cog._check_weekly_digest()
        cog._save_digest_date.assert_called_once_with(mon.date())
        cog.poliswag.event_notices.send_weekly_digest.assert_awaited_once()
        assert cog._last_weekly_digest_monday == mon.date()


# --- digest delivery retryability + Discord limits (items 2) ------------------


def _monday_at_10():
    return real_datetime.datetime(2026, 4, 6, 10, 0)


class TestWeeklyDigestRetryability:
    async def test_first_send_failure_then_retry(self, cog):
        cog._last_weekly_digest_monday = None
        cog._save_digest_date = AsyncMock()
        cog.poliswag.event_notices.send_weekly_digest = AsyncMock(
            side_effect=[
                discord.HTTPException(MagicMock(status=500), "boom"),
                True,
            ]
        )
        with patch("cogs.scheduled.datetime") as mock_dt:
            mock_dt.datetime.now.return_value = _monday_at_10()
            await cog._check_weekly_digest()
            assert cog._last_weekly_digest_monday is None
            cog._save_digest_date.assert_not_called()
            await cog._check_weekly_digest()
        assert cog._last_weekly_digest_monday == _monday_at_10().date()
        cog._save_digest_date.assert_called_once_with(_monday_at_10().date())
        assert cog.poliswag.event_notices.send_weekly_digest.await_count == 2

    async def test_successful_dedup_does_not_resend(self, cog):
        mon = _monday_at_10()
        cog._last_weekly_digest_monday = mon.date()
        cog.poliswag.event_notices.send_weekly_digest = AsyncMock()
        with patch("cogs.scheduled.datetime") as mock_dt:
            mock_dt.datetime.now.return_value = mon
            await cog._check_weekly_digest()
        cog.poliswag.event_notices.send_weekly_digest.assert_not_called()

    async def test_quiet_day_still_marks_without_retry_spam(self, cog):
        cog._last_weekly_digest_monday = None
        cog._save_digest_date = AsyncMock()
        cog.poliswag.event_notices.send_weekly_digest = AsyncMock(return_value=False)
        with patch("cogs.scheduled.datetime") as mock_dt:
            mock_dt.datetime.now.return_value = _monday_at_10()
            await cog._check_weekly_digest()
            assert cog._last_weekly_digest_monday == _monday_at_10().date()
            cog._save_digest_date.assert_called_once()
            await cog._check_weekly_digest()
        assert cog.poliswag.event_notices.send_weekly_digest.await_count == 1

    async def test_missing_channel_still_marks_without_retry_spam(
        self, cog, monkeypatch
    ):
        from modules.config import Config

        monkeypatch.setattr(Config, "CONVIVIO_CHANNEL_ID", 0)
        cog.poliswag.CONVIVIO_CHANNEL = None
        cog.poliswag.event_manager.get_weekly_events = AsyncMock(
            return_value=[
                {
                    "event_type": "Community Day",
                    "name": "X",
                    "start": "2026-04-06 08:00:00",
                    "end": "2026-04-06 20:00:00",
                }
            ]
        )
        assert (await cog.poliswag.event_notices.send_weekly_digest()) is False
        cog.poliswag.utility.log_to_file.assert_called()
        cog._last_weekly_digest_monday = None
        cog._save_digest_date = AsyncMock()
        cog.poliswag.event_notices.send_weekly_digest = AsyncMock(return_value=False)
        with patch("cogs.scheduled.datetime") as mock_dt:
            mock_dt.datetime.now.return_value = _monday_at_10()
            await cog._check_weekly_digest()
        assert cog._last_weekly_digest_monday == _monday_at_10().date()

    async def test_configured_but_unresolved_retries_until_delivery(
        self, cog, monkeypatch
    ):
        from modules.config import Config

        monkeypatch.setattr(Config, "CONVIVIO_CHANNEL_ID", 5)
        cog.poliswag.CONVIVIO_CHANNEL = None
        recovered = MagicMock()
        recovered.send = AsyncMock()
        cog.poliswag.fetch_channel = AsyncMock(
            side_effect=[
                discord.HTTPException(MagicMock(status=503), "lookup boom"),
                recovered,
            ]
        )
        cog.poliswag.event_manager.get_weekly_events = AsyncMock(
            return_value=[
                {
                    "event_type": "Community Day",
                    "name": "Retryable",
                    "start": "2026-04-06 08:00:00",
                    "end": "2026-04-06 20:00:00",
                }
            ]
        )
        cog._last_weekly_digest_monday = None
        cog._save_digest_date = AsyncMock()
        with (
            patch("cogs.scheduled.datetime") as mock_dt,
            patch("modules.event_notices.datetime", mock_dt),
        ):
            mock_dt.datetime.now.return_value = _monday_at_10()
            mock_dt.datetime.strptime = real_datetime.datetime.strptime
            mock_dt.timedelta = real_datetime.timedelta
            await cog._check_weekly_digest()
            assert cog._last_weekly_digest_monday is None
            cog._save_digest_date.assert_not_called()
            assert cog.poliswag.CONVIVIO_CHANNEL is None
            await cog._check_weekly_digest()
        assert cog._last_weekly_digest_monday == _monday_at_10().date()
        cog._save_digest_date.assert_called_once_with(_monday_at_10().date())
        assert cog.poliswag.CONVIVIO_CHANNEL is recovered
        recovered.send.assert_awaited_once()
        assert recovered.send.call_args.kwargs["allowed_mentions"].everyone is False
