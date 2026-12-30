"""Tests for cogs.moderation.Moderation.

Exercises the on_interaction routing (role-selection custom_ids) and
on_message_delete audit logging. The cog has no commands, only listeners,
which we call directly as bound methods.
"""

from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs.moderation import Moderation, setup
from modules.config import Config


@pytest.fixture
def cog():
    poliswag = MagicMock()
    poliswag.ADMIN_USERS_IDS = ["999"]
    poliswag.MOD_CHANNEL = MagicMock()
    poliswag.MOD_CHANNEL.id = 1
    poliswag.MOD_CHANNEL.send = AsyncMock()
    poliswag.utility.send_embed_to_channel = AsyncMock()
    poliswag.QUEST_CHANNEL = MagicMock()
    poliswag.QUEST_CHANNEL.id = 2
    poliswag.user = MagicMock(name="bot_user")
    poliswag.get_context = AsyncMock(return_value=MagicMock(valid=False))
    poliswag._is_bare_mention = MagicMock(return_value=False)
    poliswag.role_manager.response_user_role_selection = AsyncMock()
    poliswag.db = AsyncMock()
    poliswag.db.get_data_from_database = AsyncMock(return_value=[])
    poliswag.db.execute_query_to_database = AsyncMock()
    poliswag.TRAP_CHANNEL = MagicMock()
    poliswag.TRAP_CHANNEL.id = 3
    poliswag.TRAP_CHANNEL.send = AsyncMock()
    return Moderation(poliswag)


def _member(author_id, is_bot=False):
    member = MagicMock()
    member.id = author_id
    member.bot = is_bot
    member.ban = AsyncMock()
    member.send = AsyncMock()
    return member


def _trap_msg(author_id=555, content="spam", is_bot=False):
    message = MagicMock()
    message.channel = MagicMock()
    message.channel.id = 3
    message.author = _member(author_id, is_bot=is_bot)
    message.content = content
    message.delete = AsyncMock()
    message.guild.unban = AsyncMock()
    return message


class TestOnInteraction:
    async def test_no_data_returns_early(self, cog):
        interaction = MagicMock()
        interaction.data = None
        await cog.on_interaction(interaction)
        cog.poliswag.role_manager.response_user_role_selection.assert_not_called()

    async def test_missing_custom_id_returns_early(self, cog):
        interaction = MagicMock()
        interaction.data = {"other": "x"}
        await cog.on_interaction(interaction)
        cog.poliswag.role_manager.response_user_role_selection.assert_not_called()

    async def test_alertas_prefix_triggers_role_manager(self, cog):
        interaction = MagicMock()
        interaction.data = {"custom_id": "AlertasLeiria"}
        await cog.on_interaction(interaction)
        cog.poliswag.role_manager.response_user_role_selection.assert_awaited_once_with(
            interaction
        )

    @pytest.mark.parametrize(
        "custom_id",
        [
            "AlertasLeiria",
            "AlertasMarinha",
            "Leiria",
            "Marinha",
            "Porto de Mós",
            "Maceira",
            "Remote",
            "Mystic",
            "Valor",
            "Instinct",
        ],
    )
    async def test_known_custom_ids_trigger_role_manager(self, cog, custom_id):
        interaction = MagicMock()
        interaction.data = {"custom_id": custom_id}
        await cog.on_interaction(interaction)
        cog.poliswag.role_manager.response_user_role_selection.assert_awaited_once()

    async def test_unrelated_custom_id_ignored(self, cog):
        interaction = MagicMock()
        interaction.data = {"custom_id": "UnrelatedButton"}
        await cog.on_interaction(interaction)
        cog.poliswag.role_manager.response_user_role_selection.assert_not_called()


class TestOnMessageDelete:
    def _msg(self, channel_id, author_id, author_is_bot=False):
        message = MagicMock()
        message.channel = MagicMock()
        message.channel.id = channel_id
        message.author = MagicMock()
        message.author.id = author_id
        message.content = ""
        message.attachments = []
        if author_is_bot:
            message.author = MagicMock()  # distinct from poliswag.user
        return message

    def _attachment(self, filename, url, content_type=None, size=1000):
        a = MagicMock()
        a.filename = filename
        a.url = url
        a.content_type = content_type
        a.size = size
        a.read = AsyncMock(return_value=b"bytes")
        return a

    @staticmethod
    def _sent(cog):
        call = cog.poliswag.utility.send_embed_to_channel.call_args
        return call.args[1], call.kwargs.get("files", [])

    async def test_none_mod_channel_skips(self, cog):
        cog.poliswag.MOD_CHANNEL = None
        await cog.on_message_delete(self._msg(5, 123))
        # No exception, no send.

    async def test_none_quest_channel_skips(self, cog):
        cog.poliswag.QUEST_CHANNEL = None
        await cog.on_message_delete(self._msg(5, 123))

    async def test_message_in_mod_channel_skipped(self, cog):
        await cog.on_message_delete(self._msg(1, 123))
        cog.poliswag.utility.send_embed_to_channel.assert_not_called()

    async def test_message_in_quest_channel_skipped(self, cog):
        await cog.on_message_delete(self._msg(2, 123))
        cog.poliswag.utility.send_embed_to_channel.assert_not_called()

    async def test_a_deleted_dm_is_not_copied_to_moderation(self, cog):
        msg = self._msg(5, 123)
        msg.guild = None
        msg.content = "1234 5678 9012"
        await cog.on_message_delete(msg)
        cog.poliswag.utility.send_embed_to_channel.assert_not_called()

    async def test_admin_deletion_skipped(self, cog):
        await cog.on_message_delete(self._msg(5, 999))
        cog.poliswag.utility.send_embed_to_channel.assert_not_called()

    async def test_bot_own_deletion_skipped(self, cog):
        msg = self._msg(5, 123)
        msg.author = cog.poliswag.user
        await cog.on_message_delete(msg)
        cog.poliswag.utility.send_embed_to_channel.assert_not_called()

    async def test_command_invocation_deletion_skipped(self, cog):
        """!trades and friends delete their own command message; that is the
        bot tidying up, not someone removing a message."""
        cog.poliswag.get_context.return_value = MagicMock(valid=True)
        msg = self._msg(5, 123)
        msg.content = "!trades"
        await cog.on_message_delete(msg)
        cog.poliswag.utility.send_embed_to_channel.assert_not_called()

    async def test_bare_mention_deletion_skipped(self, cog):
        """A lone @Poliswag is answered like !help and deleted by the bot."""
        cog.poliswag._is_bare_mention.return_value = True
        msg = self._msg(5, 123)
        msg.content = "<@42>"
        await cog.on_message_delete(msg)
        cog.poliswag.utility.send_embed_to_channel.assert_not_called()

    async def test_trap_channel_deletion_skipped(self, cog):
        """The trap handler deletes and reports on its own."""
        await cog.on_message_delete(self._msg(3, 123))
        cog.poliswag.utility.send_embed_to_channel.assert_not_called()

    async def test_regular_deletion_sends_audit_embed(self, cog):
        msg = self._msg(5, 123)
        msg.content = "hey"
        msg.author.__str__.return_value = "spam_bot"
        await cog.on_message_delete(msg)
        cog.poliswag.utility.send_embed_to_channel.assert_awaited_once()
        channel, embed = cog.poliswag.utility.send_embed_to_channel.call_args.args
        assert channel is cog.poliswag.MOD_CHANNEL
        assert embed.description == "**spam\\_bot**\nhey"

    async def test_a_long_message_is_reported_in_full(self, cog):
        msg = self._msg(5, 123)
        msg.content = "a" * 4000
        await cog.on_message_delete(msg)
        _, embed = cog.poliswag.utility.send_embed_to_channel.call_args.args
        assert msg.content in embed.description
        assert all(len(field.value) <= 1024 for field in embed.fields)

    async def test_empty_content_uses_placeholder_text(self, cog):
        msg = self._msg(5, 123)
        msg.content = ""
        await cog.on_message_delete(msg)
        _, embed = cog.poliswag.utility.send_embed_to_channel.call_args.args
        assert embed.description.endswith("*(sem texto)*")

    async def test_image_attachment_is_set_as_embed_image(self, cog):
        msg = self._msg(5, 123)
        msg.attachments = [
            self._attachment("photo.png", "https://cdn/photo.png", "image/png")
        ]
        await cog.on_message_delete(msg)
        embed, files = self._sent(cog)
        # Our own upload: the original URL dies with the message.
        assert embed.image.url == "attachment://photo.png"
        assert [f.filename for f in files] == ["photo.png"]
        msg.attachments[0].read.assert_awaited_once_with(use_cached=True)

    async def test_image_detected_by_extension_when_content_type_missing(self, cog):
        msg = self._msg(5, 123)
        msg.attachments = [self._attachment("photo.jpeg", "https://cdn/photo.jpeg")]
        await cog.on_message_delete(msg)
        embed, _ = self._sent(cog)
        assert embed.image.url == "attachment://photo.jpeg"

    async def test_non_image_attachment_listed_as_field_not_embedded(self, cog):
        msg = self._msg(5, 123)
        msg.attachments = [
            self._attachment("report.pdf", "https://cdn/report.pdf", "application/pdf")
        ]
        await cog.on_message_delete(msg)
        embed, files = self._sent(cog)
        assert embed.image.url is None
        assert "📎 report.pdf" in embed.fields[0].value
        assert [f.filename for f in files] == ["report.pdf"]

    async def test_mixed_attachments_embeds_image_and_lists_the_rest(self, cog):
        msg = self._msg(5, 123)
        msg.attachments = [
            self._attachment("report.pdf", "https://cdn/report.pdf", "application/pdf"),
            self._attachment("photo.png", "https://cdn/photo.png", "image/png"),
        ]
        await cog.on_message_delete(msg)
        embed, files = self._sent(cog)
        assert embed.image.url == "attachment://photo.png"
        assert "report.pdf" in embed.fields[0].value
        assert "photo.png" not in embed.fields[0].value
        assert sorted(f.filename for f in files) == ["photo.png", "report.pdf"]

    async def test_an_attachment_already_gone_is_marked_not_linked(self, cog):
        msg = self._msg(5, 123)
        gone = self._attachment("photo.png", "https://cdn/photo.png", "image/png")
        gone.read.side_effect = discord.NotFound(MagicMock(status=404), "gone")
        msg.attachments = [gone]
        await cog.on_message_delete(msg)
        embed, files = self._sent(cog)
        assert embed.image.url is None
        assert files == []
        assert "❌ photo.png (não recuperado)" in embed.fields[0].value

    async def test_too_big_to_reupload_is_not_downloaded(self, cog):
        msg = self._msg(5, 123)
        big = self._attachment(
            "video.mp4", "https://cdn/video.mp4", "video/mp4", size=50 * 1024 * 1024
        )
        msg.attachments = [big]
        await cog.on_message_delete(msg)
        big.read.assert_not_awaited()
        embed, _ = self._sent(cog)
        assert "❌ video.mp4 (não recuperado)" in embed.fields[0].value


class TestLoadTrapBanCount:
    async def test_returns_zero_when_db_empty(self, cog):
        cog.poliswag.db.get_data_from_database = AsyncMock(return_value=[])
        assert await cog._load_trap_ban_count() == 0

    async def test_returns_stored_count(self, cog):
        cog.poliswag.db.get_data_from_database = AsyncMock(
            return_value=[{"trap_ban_count": 7}]
        )
        assert await cog._load_trap_ban_count() == 7

    async def test_none_value_returns_zero(self, cog):
        cog.poliswag.db.get_data_from_database = AsyncMock(
            return_value=[{"trap_ban_count": None}]
        )
        assert await cog._load_trap_ban_count() == 0

    async def test_exception_returns_zero_and_logs(self, cog):
        cog.poliswag.db.get_data_from_database = AsyncMock(
            side_effect=RuntimeError("db down")
        )
        assert await cog._load_trap_ban_count() == 0
        cog.poliswag.utility.log_to_file.assert_called_once()


class TestSaveTrapBanCount:
    async def test_calls_update_query(self, cog):
        await cog._save_trap_ban_count(5)
        cog.poliswag.db.execute_query_to_database.assert_called_once()
        _, kwargs = cog.poliswag.db.execute_query_to_database.call_args
        assert kwargs["params"] == (5,)


class TestGetOrCreateTrapMessage:
    async def test_returns_cached_message_without_touching_history(self, cog):
        cog._trap_message = MagicMock(name="cached")
        result = await cog._get_or_create_trap_message(cog.poliswag.TRAP_CHANNEL)
        assert result is cog._trap_message
        cog.poliswag.TRAP_CHANNEL.history.assert_not_called()

    async def test_finds_existing_bot_message_in_history(self, cog):
        own_message = MagicMock()
        own_message.author = cog.poliswag.user
        other_message = MagicMock()
        other_message.author = _member(111)

        async def _history(**_kwargs):
            for m in [other_message, own_message]:
                yield m

        cog.poliswag.TRAP_CHANNEL.history = _history
        result = await cog._get_or_create_trap_message(cog.poliswag.TRAP_CHANNEL)
        assert result is own_message
        cog.poliswag.TRAP_CHANNEL.send.assert_not_called()

    async def test_creates_new_message_when_none_found(self, cog):
        async def _history(**_kwargs):
            for message in []:  # an async generator that yields nothing
                yield message  # pragma: no cover

        cog.poliswag.TRAP_CHANNEL.history = _history
        posted = MagicMock()
        cog.poliswag.TRAP_CHANNEL.send = AsyncMock(return_value=posted)
        result = await cog._get_or_create_trap_message(cog.poliswag.TRAP_CHANNEL)
        assert result is posted
        cog.poliswag.TRAP_CHANNEL.send.assert_awaited_once()


class TestOnMessageTrap:
    async def test_no_trap_channel_configured_is_a_noop(self, cog):
        cog.poliswag.TRAP_CHANNEL = None
        msg = _trap_msg()
        await cog.on_message(msg)
        msg.delete.assert_not_called()

    async def test_message_outside_trap_channel_ignored(self, cog):
        msg = _trap_msg()
        msg.channel.id = 999
        await cog.on_message(msg)
        msg.delete.assert_not_called()

    async def test_bot_author_ignored(self, cog):
        msg = _trap_msg(is_bot=True)
        await cog.on_message(msg)
        msg.delete.assert_not_called()

    async def test_admin_author_ignored(self, cog):
        msg = _trap_msg(author_id=999)  # matches fixture's ADMIN_USERS_IDS
        await cog.on_message(msg)
        msg.delete.assert_not_called()

    async def test_regular_user_deleted_and_banned(self, cog):
        cog._get_or_create_trap_message = AsyncMock(
            return_value=MagicMock(edit=AsyncMock())
        )
        msg = _trap_msg(author_id=123)
        await cog.on_message(msg)
        msg.delete.assert_awaited_once()
        msg.author.ban.assert_awaited_once()
        assert msg.author.ban.await_args.kwargs["delete_message_seconds"] == 86400
        msg.guild.unban.assert_awaited_once_with(
            msg.author,
            reason="Trap channel cleanup complete: allow rejoining by invite",
        )
        assert cog._trap_ban_count == 1
        cog.poliswag.db.execute_query_to_database.assert_called_once()

    async def test_counter_message_updated_with_new_count(self, cog):
        trap_message = MagicMock(edit=AsyncMock())
        cog._get_or_create_trap_message = AsyncMock(return_value=trap_message)
        cog._trap_ban_count = 4
        await cog.on_message(_trap_msg(author_id=123))
        trap_message.edit.assert_awaited_once()
        assert "5" in trap_message.edit.call_args.kwargs["embed"].description

    async def test_delete_failure_still_attempts_ban(self, cog):
        import discord

        cog._get_or_create_trap_message = AsyncMock(
            return_value=MagicMock(edit=AsyncMock())
        )
        msg = _trap_msg(author_id=123)
        msg.delete = AsyncMock(side_effect=discord.HTTPException(MagicMock(), "nope"))
        await cog.on_message(msg)
        msg.author.ban.assert_awaited_once()
        cog.poliswag.utility.log_to_file.assert_called()

    async def test_ban_failure_does_not_increment_counter(self, cog):
        import discord

        cog._get_or_create_trap_message = AsyncMock(
            return_value=MagicMock(edit=AsyncMock())
        )
        msg = _trap_msg(author_id=123)
        msg.author.ban = AsyncMock(
            side_effect=discord.HTTPException(MagicMock(), "missing perms")
        )
        await cog.on_message(msg)
        assert cog._trap_ban_count == 0
        msg.guild.unban.assert_not_awaited()
        cog.poliswag.db.execute_query_to_database.assert_not_called()

    async def test_mod_channel_notified_with_result(self, cog):
        cog._get_or_create_trap_message = AsyncMock(
            return_value=MagicMock(edit=AsyncMock())
        )
        msg = _trap_msg(author_id=123, content="buy crypto now")
        await cog.on_message(msg)
        cog.poliswag.utility.send_embed_to_channel.assert_awaited_once()
        channel, embed = cog.poliswag.utility.send_embed_to_channel.call_args.args
        assert channel is cog.poliswag.MOD_CHANNEL
        assert "das últimas 24h" in embed.fields[0].value
        assert "buy crypto now" in embed.fields[0].value

    async def test_no_mod_channel_is_a_noop(self, cog):
        cog.poliswag.MOD_CHANNEL = None
        cog._get_or_create_trap_message = AsyncMock(
            return_value=MagicMock(edit=AsyncMock())
        )
        await cog.on_message(_trap_msg(author_id=123))  # must not raise
        cog.poliswag.utility.send_embed_to_channel.assert_not_called()

    async def test_counter_message_edit_failure_is_logged_not_raised(self, cog):
        import discord

        trap_message = MagicMock()
        trap_message.edit = AsyncMock(
            side_effect=discord.HTTPException(MagicMock(), "nope")
        )
        cog._get_or_create_trap_message = AsyncMock(return_value=trap_message)
        await cog.on_message(_trap_msg(author_id=123))  # must not raise
        cog.poliswag.utility.log_to_file.assert_called()


class TestRefreshTrapMessage:
    async def test_edit_success(self, cog):
        trap_message = MagicMock(edit=AsyncMock())
        cog._get_or_create_trap_message = AsyncMock(return_value=trap_message)
        await cog._refresh_trap_message(MagicMock())
        trap_message.edit.assert_awaited_once()

    async def test_not_found_clears_cache_and_reposts(self, cog):
        import discord

        stale_message = MagicMock()
        stale_message.edit = AsyncMock(
            side_effect=discord.NotFound(MagicMock(status=404), "Unknown Message")
        )
        cog._trap_message = stale_message

        async def _empty_history(**_kwargs):
            for message in []:  # an async generator that yields nothing
                yield message  # pragma: no cover

        new_message = MagicMock()
        channel = MagicMock()
        channel.history = _empty_history
        channel.send = AsyncMock(return_value=new_message)

        await cog._refresh_trap_message(channel)

        assert cog._trap_message is new_message
        channel.send.assert_awaited_once()

    async def test_not_found_recreate_failure_is_logged(self, cog):
        import discord

        stale_message = MagicMock()
        stale_message.edit = AsyncMock(
            side_effect=discord.NotFound(MagicMock(status=404), "Unknown Message")
        )
        cog._trap_message = stale_message

        async def _empty_history(**_kwargs):
            for message in []:  # an async generator that yields nothing
                yield message  # pragma: no cover

        channel = MagicMock()
        channel.history = _empty_history
        channel.send = AsyncMock(
            side_effect=discord.HTTPException(MagicMock(), "missing perms")
        )

        await cog._refresh_trap_message(channel)  # must not raise
        cog.poliswag.utility.log_to_file.assert_called_once()

    async def test_other_http_exception_is_logged_without_clearing_cache(self, cog):
        import discord

        trap_message = MagicMock()
        trap_message.edit = AsyncMock(
            side_effect=discord.HTTPException(MagicMock(), "rate limited")
        )
        cog._get_or_create_trap_message = AsyncMock(return_value=trap_message)

        await cog._refresh_trap_message(MagicMock())  # must not raise

        cog.poliswag.utility.log_to_file.assert_called_once()


class TestEnsureTrapWarningPosted:
    async def test_no_trap_channel_id_configured_is_a_noop(self, cog, mocker):
        mocker.patch.object(Config, "TRAP_CHANNEL_ID", 0)
        await cog._ensure_trap_warning_posted()
        cog.poliswag.fetch_channel.assert_not_called()

    async def test_fetches_channel_and_ensures_message(self, cog, mocker):
        mocker.patch.object(Config, "TRAP_CHANNEL_ID", 3)
        fetched_channel = MagicMock()
        cog.poliswag.fetch_channel = AsyncMock(return_value=fetched_channel)
        trap_message = MagicMock(edit=AsyncMock())
        cog._get_or_create_trap_message = AsyncMock(return_value=trap_message)
        await cog._ensure_trap_warning_posted()
        cog.poliswag.fetch_channel.assert_awaited_once_with(3)
        cog._get_or_create_trap_message.assert_awaited_once_with(fetched_channel)
        trap_message.edit.assert_awaited_once()

    async def test_fetch_failure_is_logged_not_raised(self, cog, mocker):
        import discord

        mocker.patch.object(Config, "TRAP_CHANNEL_ID", 3)
        cog.poliswag.fetch_channel = AsyncMock(
            side_effect=discord.HTTPException(MagicMock(), "not found")
        )
        await cog._ensure_trap_warning_posted()  # must not raise
        cog.poliswag.utility.log_to_file.assert_called_once()


class TestLifecycle:
    async def test_cog_load_prints(self, cog, capsys, mocker):
        mocker.patch.object(Config, "TRAP_CHANNEL_ID", 0)
        await cog.cog_load()
        assert "Moderation loaded" in capsys.readouterr().out

    async def test_cog_unload_prints(self, cog, capsys):
        await cog.cog_unload()
        assert "Moderation unloaded" in capsys.readouterr().out


class TestSetup:
    async def test_registers_cog_on_poliswag(self):
        poliswag = MagicMock()
        poliswag.add_cog = AsyncMock()
        await setup(poliswag)
        poliswag.add_cog.assert_awaited_once()
        assert isinstance(poliswag.add_cog.call_args.args[0], Moderation)


class TestTrapUnban:
    async def test_unban_precedes_counter_and_survives_database_failure(self, cog):
        steps = []
        msg = _trap_msg()

        async def ban(**kwargs):
            steps.append("ban")

        async def unban(*args, **kwargs):
            steps.append("unban")

        async def save(*args, **kwargs):
            steps.append("save")
            raise RuntimeError("DB offline")

        msg.author.ban.side_effect = ban
        msg.guild.unban.side_effect = unban
        cog._save_trap_ban_count = AsyncMock(side_effect=save)
        cog._refresh_trap_message = AsyncMock()
        await cog.on_message(msg)
        assert steps == ["ban", "unban", "save"]
        cog.poliswag.utility.send_embed_to_channel.assert_awaited_once()
        embed = cog.poliswag.utility.send_embed_to_channel.await_args.args[1]
        assert "pode voltar" in embed.fields[0].value

    async def test_unban_failure_reports_member_still_banned(self, cog):
        import discord

        msg = _trap_msg(content="x" * 2000)
        msg.guild.unban.side_effect = discord.Forbidden(
            MagicMock(status=403, reason="Forbidden"), "missing permissions"
        )
        cog._refresh_trap_message = AsyncMock()
        await cog.on_message(msg)
        embed = cog.poliswag.utility.send_embed_to_channel.await_args.args[1]
        assert "continua banido" in embed.fields[0].value
        assert len(embed.fields[0].value) <= 1024
        assert any(
            "unban failed" in c.args[0]
            for c in cog.poliswag.utility.log_to_file.call_args_list
        )
        assert cog._trap_ban_count == 1

    @pytest.mark.parametrize(
        "code, expected", [(10026, "pode voltar"), (10004, "continua banido")]
    )
    async def test_only_unknown_ban_404_counts_as_already_unbanned(
        self, cog, code, expected
    ):
        import discord

        msg = _trap_msg()
        msg.guild.unban.side_effect = discord.NotFound(
            MagicMock(status=404, reason="Not Found"),
            {"code": code, "message": "not found"},
        )
        cog._refresh_trap_message = AsyncMock()
        await cog.on_message(msg)
        embed = cog.poliswag.utility.send_embed_to_channel.await_args.args[1]
        assert expected in embed.fields[0].value

    def test_warning_describes_removal_cleanup_and_rejoining(self):
        from cogs.moderation import _build_trap_warning_embed

        warning = _build_trap_warning_embed(5)
        assert "24 horas" in warning.description
        assert "convite" in warning.description
        assert "ban automático" not in warning.description


class TestTrapInvite:
    async def test_invite_is_sent_before_removal(self, cog):
        steps = []
        msg = _trap_msg()

        async def dm(*args, **kwargs):
            steps.append("dm")

        async def ban(**kwargs):
            steps.append("ban")

        async def unban(*args, **kwargs):
            steps.append("unban")

        msg.author.send.side_effect = dm
        msg.author.ban.side_effect = ban
        msg.guild.unban.side_effect = unban
        cog._refresh_trap_message = AsyncMock()
        await cog.on_message(msg)
        assert steps == ["dm", "ban", "unban"]
        assert "https://discord.gg/pASCYbp" in msg.author.send.await_args.args[0]
        assert msg.author.send.await_args.kwargs["allowed_mentions"].everyone is False
        embed = cog.poliswag.utility.send_embed_to_channel.await_args.args[1]
        assert "**Convite por DM:** ✅ enviado" in embed.fields[0].value

    async def test_closed_dms_do_not_block_ban_or_unban(self, cog):
        import discord

        msg = _trap_msg()
        msg.author.send.side_effect = discord.Forbidden(
            MagicMock(status=403, reason="Forbidden"),
            "Cannot send messages to this user",
        )
        cog._refresh_trap_message = AsyncMock()
        await cog.on_message(msg)
        msg.author.ban.assert_awaited_once()
        msg.guild.unban.assert_awaited_once()
        embed = cog.poliswag.utility.send_embed_to_channel.await_args.args[1]
        assert "**Convite por DM:** ❌ não enviado" in embed.fields[0].value
        assert "pode voltar" in embed.fields[0].value

    @pytest.mark.parametrize("author_id,is_bot", [(999, False), (555, True)])
    async def test_exempt_authors_are_not_sent_invites(self, cog, author_id, is_bot):
        msg = _trap_msg(author_id=author_id, is_bot=is_bot)
        await cog.on_message(msg)
        msg.author.send.assert_not_awaited()
        msg.author.ban.assert_not_awaited()
        msg.guild.unban.assert_not_awaited()
