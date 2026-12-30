"""The daily error digest."""

import datetime as real_datetime
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from cogs.scheduled import (
    Scheduled,
    _group_error_entries,
)
from tests.cogs.scheduled.helpers import _make_poliswag

# --- _load_error_digest_at / _save_error_digest_at ----------------------------


class TestLoadErrorDigestAt:
    async def test_returns_none_when_db_empty(self):
        poliswag = _make_poliswag()
        poliswag.db.get_data_from_database = AsyncMock(return_value=[])
        c = Scheduled(poliswag)
        assert await c._load_error_digest_at() is None

    async def test_returns_datetime_when_row_has_datetime_object(self):
        poliswag = _make_poliswag()
        dt = real_datetime.datetime(2026, 4, 7, 9, 0, 0)
        poliswag.db.get_data_from_database = AsyncMock(
            return_value=[{"last_error_digest_at": dt}]
        )
        c = Scheduled(poliswag)
        assert await c._load_error_digest_at() == dt

    async def test_parses_isoformat_string(self):
        poliswag = _make_poliswag()
        poliswag.db.get_data_from_database = AsyncMock(
            return_value=[{"last_error_digest_at": "2026-04-07 09:00:00"}]
        )
        c = Scheduled(poliswag)
        assert await c._load_error_digest_at() == real_datetime.datetime(
            2026, 4, 7, 9, 0, 0
        )

    async def test_exception_returns_none(self):
        poliswag = _make_poliswag()
        poliswag.db.get_data_from_database = AsyncMock(
            side_effect=RuntimeError("db down")
        )
        c = Scheduled(poliswag)
        assert await c._load_error_digest_at() is None

    async def test_none_value_returns_none(self):
        poliswag = _make_poliswag()
        poliswag.db.get_data_from_database = AsyncMock(
            return_value=[{"last_error_digest_at": None}]
        )
        c = Scheduled(poliswag)
        assert await c._load_error_digest_at() is None


class TestSaveErrorDigestAt:
    async def test_calls_update_query(self, cog):
        dt = real_datetime.datetime(2026, 4, 6, 9, 30, 0)
        await cog._save_error_digest_at(dt)
        cog.poliswag.db.execute_query_to_database.assert_called_once()
        _, kwargs = cog.poliswag.db.execute_query_to_database.call_args
        assert kwargs["params"] == ("2026-04-06 09:30:00",)


# --- _check_daily_error_digest -------------------------------------------------


class TestCheckDailyErrorDigest:
    """The digest goes to the owner by DM (2026-09-26), not to moderação."""

    @pytest.fixture(autouse=True)
    def _owner(self, cog, monkeypatch):
        from modules.config import Config

        monkeypatch.setattr(Config, "MY_ID", 42)
        self.owner = MagicMock(send=AsyncMock())
        cog.poliswag.get_user = MagicMock(return_value=self.owner)

    async def test_skips_before_9am(self, cog):
        with patch("cogs.scheduled.datetime") as mock_dt:
            mock_dt.datetime.now.return_value = real_datetime.datetime(
                2026, 4, 7, 8, 59, 0
            )
            mock_dt.timedelta = real_datetime.timedelta
            await cog._check_daily_error_digest()
        cog.poliswag.utility.read_new_error_entries.assert_not_called()

    async def test_skips_when_already_run_today(self, cog):
        cog._last_error_digest_at = real_datetime.datetime(2026, 4, 7, 9, 5, 0)
        with patch("cogs.scheduled.datetime") as mock_dt:
            mock_dt.datetime.now.return_value = real_datetime.datetime(
                2026, 4, 7, 10, 0, 0
            )
            mock_dt.timedelta = real_datetime.timedelta
            await cog._check_daily_error_digest()
        cog.poliswag.utility.read_new_error_entries.assert_not_called()

    async def test_no_entries_is_silent_but_still_advances_pointer(self, cog):
        now = real_datetime.datetime(2026, 4, 7, 9, 30, 0)
        cog.poliswag.utility.read_new_error_entries = MagicMock(return_value=[])
        with patch("cogs.scheduled.datetime") as mock_dt:
            mock_dt.datetime.now.return_value = now
            mock_dt.timedelta = real_datetime.timedelta
            await cog._check_daily_error_digest()
        self.owner.send.assert_not_called()
        assert cog._last_error_digest_at == now
        cog.poliswag.db.execute_query_to_database.assert_called_once()

    async def test_entries_are_summarized_and_sent_to_the_owner(self, cog):
        now = real_datetime.datetime(2026, 4, 7, 9, 30, 0)
        cog.poliswag.utility.read_new_error_entries = MagicMock(
            return_value=["line1", "line2"]
        )
        with patch("cogs.scheduled.datetime") as mock_dt:
            mock_dt.datetime.now.return_value = now
            mock_dt.timedelta = real_datetime.timedelta
            await cog._check_daily_error_digest()
        cog.poliswag.MOD_CHANNEL.send.assert_not_called()
        cog.poliswag.get_user.assert_called_with(42)
        self.owner.send.assert_awaited_once()
        title = self.owner.send.call_args.kwargs["embed"].title
        assert "2 erro" in title

    async def _digest(self, cog, entries, now=None):
        """Run the digest on `entries`; the sent embed."""
        now = now or real_datetime.datetime(2026, 4, 7, 9, 30, 0)
        cog.poliswag.utility.read_new_error_entries = MagicMock(return_value=entries)
        with patch("cogs.scheduled.datetime") as mock_dt:
            mock_dt.datetime.now.return_value = now
            mock_dt.datetime.strptime = real_datetime.datetime.strptime
            mock_dt.timedelta = real_datetime.timedelta
            await cog._check_daily_error_digest()
        return self.owner.send.call_args.kwargs["embed"]

    async def test_more_than_ten_kinds_notes_the_kinds_left_out(self, cog):
        letters = "abcdefghijklmno"
        embed = await self._digest(
            cog, [f"2026-04-07 08:00:00,000 - ERROR - fail {c}" for c in letters]
        )
        bullets = [line for line in embed.description.split("\n") if line[0] == "•"]
        assert len(bullets) == 10
        assert embed.description.endswith("… e mais 5 tipos de erro.")
        assert "15 erros novos" in embed.title

    async def test_repeated_entries_are_one_bullet_with_count_and_times(self, cog):
        embed = await self._digest(
            cog,
            [
                "2026-04-07 03:26:12,144 - ERROR - Poracle down",
                "2026-04-07 05:00:00,000 - ERROR - Poracle down",
                "2026-04-07 09:00:39,032 - ERROR - Poracle down",
            ],
        )
        assert embed.description == "• 3× Poracle down · 03:26 – 09:00"
        assert "3 erros novos" in embed.title

    async def test_one_entry_shows_its_time_and_singular_title(self, cog):
        embed = await self._digest(
            cog, ["2026-04-07 09:00:39,032 - ERROR - Poracle down"]
        )
        assert embed.description == "• Poracle down · 09:00"
        assert embed.title == "1 erro novo desde o último resumo"

    async def test_times_on_another_day_include_the_day(self, cog):
        embed = await self._digest(
            cog,
            [
                "2026-04-06 18:45:12,729 - ERROR - Slow step took 128s",
                "2026-04-07 03:26:12,144 - ERROR - Slow step took 61s",
            ],
        )
        assert embed.description == (
            "• 2× Slow step took 128s · 06/04 18:45 – 07/04 03:26"
        )

    async def test_markdown_in_a_message_is_escaped(self, cog):
        embed = await self._digest(
            cog, ["2026-04-07 09:00:00,000 - ERROR - Scheduled._update_x failed"]
        )
        assert "Scheduled.\\_update\\_x failed" in embed.description

    async def test_a_long_message_is_trimmed(self, cog):
        embed = await self._digest(
            cog,
            [
                "2026-04-07 09:00:00,000 - ERROR - " + "x" * 1000,
                "2026-04-07 09:01:00,000 - ERROR - short one",
            ],
        )
        first, second = embed.description.split("\n")
        assert len(first) < 320
        assert "…" in first
        assert second == "• short one · 09:01"

    async def test_no_owner_configured_is_a_noop(self, cog, monkeypatch):
        from modules.config import Config

        monkeypatch.setattr(Config, "MY_ID", 0)
        now = real_datetime.datetime(2026, 4, 7, 9, 30, 0)
        cog.poliswag.utility.read_new_error_entries = MagicMock(return_value=["line1"])
        with patch("cogs.scheduled.datetime") as mock_dt:
            mock_dt.datetime.now.return_value = now
            mock_dt.timedelta = real_datetime.timedelta
            await cog._check_daily_error_digest()  # must not raise
        self.owner.send.assert_not_called()

    async def test_a_failed_dm_is_logged_not_raised(self, cog):
        now = real_datetime.datetime(2026, 4, 7, 9, 30, 0)
        self.owner.send = AsyncMock(
            side_effect=discord.HTTPException(MagicMock(status=403), "closed")
        )
        cog.poliswag.utility.read_new_error_entries = MagicMock(return_value=["line1"])
        with patch("cogs.scheduled.datetime") as mock_dt:
            mock_dt.datetime.now.return_value = now
            mock_dt.timedelta = real_datetime.timedelta
            await cog._check_daily_error_digest()
        cog.poliswag.utility.log_to_file.assert_called()

    async def test_uses_one_day_lookback_when_never_run_before(self, cog):
        now = real_datetime.datetime(2026, 4, 7, 9, 30, 0)
        cog._last_error_digest_at = None
        cog.poliswag.utility.read_new_error_entries = MagicMock(return_value=[])
        with patch("cogs.scheduled.datetime") as mock_dt:
            mock_dt.datetime.now.return_value = now
            mock_dt.timedelta = real_datetime.timedelta
            await cog._check_daily_error_digest()
        since_arg = cog.poliswag.utility.read_new_error_entries.call_args.args[0]
        assert since_arg == now - real_datetime.timedelta(days=1)


class TestGroupErrorEntries:
    def test_repeats_collapse_with_count_and_first_and_last_time(self):
        groups = _group_error_entries(
            [
                "2026-11-09 03:00:00,001 - ERROR - Poracle down",
                "2026-11-09 04:00:00,002 - ERROR - Poracle down",
                "2026-11-09 05:00:00,003 - ERROR - Poracle down",
            ]
        )
        assert groups == [
            (
                "Poracle down",
                3,
                real_datetime.datetime(2026, 11, 9, 3, 0, 0),
                real_datetime.datetime(2026, 11, 9, 5, 0, 0),
            )
        ]

    def test_messages_differing_only_in_numbers_group_together(self):
        groups = _group_error_entries(
            [
                "2026-11-08 18:45:12,729 - ERROR - Step took 128s (tick 60s)",
                "2026-11-09 03:26:12,144 - ERROR - Step took 61s (tick 60s)",
            ]
        )
        assert len(groups) == 1
        text, count, first, last = groups[0]
        assert text == "Step took 128s (tick 60s)"
        assert count == 2
        assert first.date() == real_datetime.date(2026, 11, 8)
        assert last.date() == real_datetime.date(2026, 11, 9)

    def test_order_of_first_occurrence_is_kept(self):
        groups = _group_error_entries(
            [
                "2026-11-09 01:00:00,000 - ERROR - b",
                "2026-11-09 02:00:00,000 - ERROR - a",
                "2026-11-09 03:00:00,000 - ERROR - b",
                "2026-11-09 04:00:00,000 - CRASH - c",
            ]
        )
        assert [(g[0], g[1]) for g in groups] == [("b", 2), ("a", 1), ("c", 1)]

    def test_a_line_not_in_log_format_is_its_own_group_without_times(self):
        groups = _group_error_entries(
            ["not a log line", "2026-11-09 01:00:00,000 - ERROR - not a log line"]
        )
        assert groups[0] == ("not a log line", 1, None, None)
        assert groups[1][:2] == ("not a log line", 1)
        assert groups[1][2] is not None

    def test_no_entries_is_no_groups(self):
        assert _group_error_entries([]) == []


def _daily_at_930():
    return real_datetime.datetime(2026, 4, 7, 9, 30, 0)


class TestDailyErrorDigestRetryability:
    @pytest.fixture(autouse=True)
    def _owner(self, cog, monkeypatch):
        from modules.config import Config

        monkeypatch.setattr(Config, "MY_ID", 42)
        self.owner = MagicMock(send=AsyncMock())
        cog.poliswag.get_user = MagicMock(return_value=self.owner)
        cog.poliswag.fetch_user = AsyncMock(return_value=self.owner)

    async def test_failed_fetch_then_retry(self, cog):
        now = _daily_at_930()
        cog._last_error_digest_at = None
        cog._save_error_digest_at = AsyncMock()
        cog.poliswag.utility.read_new_error_entries = MagicMock(return_value=["line1"])
        cog.poliswag.get_user = MagicMock(return_value=None)
        cog.poliswag.fetch_user = AsyncMock(
            side_effect=[
                discord.HTTPException(MagicMock(status=503), "fetch boom"),
                self.owner,
            ]
        )
        with patch("cogs.scheduled.datetime") as mock_dt:
            mock_dt.datetime.now.return_value = now
            mock_dt.timedelta = real_datetime.timedelta
            await cog._check_daily_error_digest()
            assert cog._last_error_digest_at is None
            cog._save_error_digest_at.assert_not_called()
            await cog._check_daily_error_digest()
        assert cog._last_error_digest_at == now
        cog._save_error_digest_at.assert_called_once_with(now)
        self.owner.send.assert_awaited_once()

    async def test_failed_send_does_not_advance_marker(self, cog):
        now = _daily_at_930()
        cog._last_error_digest_at = None
        cog._save_error_digest_at = AsyncMock()
        cog.poliswag.utility.read_new_error_entries = MagicMock(return_value=["line1"])
        self.owner.send = AsyncMock(
            side_effect=discord.HTTPException(MagicMock(status=500), "send boom")
        )
        with patch("cogs.scheduled.datetime") as mock_dt:
            mock_dt.datetime.now.return_value = now
            mock_dt.timedelta = real_datetime.timedelta
            await cog._check_daily_error_digest()
        assert cog._last_error_digest_at is None
        cog._save_error_digest_at.assert_not_called()
        cog.poliswag.utility.log_to_file.assert_called()

    async def test_successful_dedup_does_not_resend(self, cog):
        now = _daily_at_930()
        cog._last_error_digest_at = now
        cog.poliswag.utility.read_new_error_entries = MagicMock(return_value=["line1"])
        with patch("cogs.scheduled.datetime") as mock_dt:
            mock_dt.datetime.now.return_value = now
            mock_dt.timedelta = real_datetime.timedelta
            await cog._check_daily_error_digest()
        self.owner.send.assert_not_called()

    async def test_quiet_day_advances_marker_without_send(self, cog):
        now = _daily_at_930()
        cog._last_error_digest_at = None
        cog._save_error_digest_at = AsyncMock()
        cog.poliswag.utility.read_new_error_entries = MagicMock(return_value=[])
        with patch("cogs.scheduled.datetime") as mock_dt:
            mock_dt.datetime.now.return_value = now
            mock_dt.timedelta = real_datetime.timedelta
            await cog._check_daily_error_digest()
        self.owner.send.assert_not_called()
        assert cog._last_error_digest_at == now
        cog._save_error_digest_at.assert_called_once_with(now)


def test_error_digest_groups_by_cause_and_drops_restart_blips():
    # Owner, 2026-11-15: one line per cause, and a service that was down for
    # a moment while it restarted is not news.
    import datetime as dt

    from cogs.scheduled import _error_digest_description

    entries = [
        f"2026-11-14 01:{27 + i:02d}:00,000 - ERROR - Wi-Fi link check failed: "
        "Comando ADB expirou após 10s"
        for i in range(16)
    ]
    entries.append(
        "2026-11-14 01:50:00,000 - INFO - No workers in rotom-ng; phone "
        "unreachable: error: device '192.168.1.222:5555' not found"
    )
    entries.append(
        "2026-11-14 08:22:49,000 - ERROR - Poracle GET /health failed: Cannot "
        "connect to host poracle:3030 ssl:default [Connect call failed]"
    )
    entries += [
        f"2026-11-14 0{h}:00:00,000 - ERROR - Error fetching data from "
        "account_status: Cannot connect to host dragonite:7272 ssl:default"
        for h in (2, 4, 6)
    ]
    text = _error_digest_description(entries, dt.date(2026, 11, 15))
    assert "17× Telemóvel do scanner sem resposta (ADB)" in text
    assert "poracle" not in text  # restart blip
    assert "3× dragonite indisponível" in text  # hours apart: real
