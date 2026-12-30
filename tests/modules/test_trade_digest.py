import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from modules.config import Config
from modules.trade_digest import TradeDigest, build_digest, describe, is_due, rows_since
from tests.fakes import FakeHandle


def row(**patch):
    out = {
        "discord_id": 1,
        "display_name": "Rui",
        "list": "have",
        "category": "shiny",
        "pokemon_id": 60,
        "form_id": 0,
        "pokemon_name": "Poliwag",
        "form_name": None,
    }
    out.update(patch)
    return out


RUI = f"[Rui]({Config.POKEDEX_URL.rstrip('/')}/jogador/1?o=pokedex-resumo)"


def field(embed, name):
    return next((f.value for f in embed.fields if f.name == name), None)


class TestIsDue:
    """Fires once a morning, and never before nine."""

    def test_waits_for_nine(self):
        assert not is_due(datetime(2026, 9, 21, 8, 59), datetime(2026, 9, 20, 9, 0))

    def test_fires_at_nine(self):
        assert is_due(datetime(2026, 9, 21, 9, 0), datetime(2026, 9, 20, 9, 0))

    def test_does_not_fire_twice_in_one_day(self):
        assert not is_due(datetime(2026, 9, 21, 18, 0), datetime(2026, 9, 21, 9, 0))

    # A bot restart at 10:00 must not re-post the 09:00 digest.
    def test_a_later_start_the_same_day_stays_quiet(self):
        assert not is_due(datetime(2026, 9, 21, 23, 59), datetime(2026, 9, 21, 9, 2))

    def test_first_ever_run_has_no_watermark(self):
        assert is_due(datetime(2026, 9, 21, 9, 0), None)


class TestDescribe:
    def test_names_the_pokemon_and_its_quality(self):
        assert describe(row()) == "Poliwag · Shiny"

    def test_leaves_a_plain_pokemon_plain(self):
        assert describe(row(category="normal")) == "Poliwag"

    def test_keeps_the_form(self):
        assert describe(row(form_name="Costume 2020")) == "Poliwag Costume 2020 · Shiny"

    # A want with no species: the category is the whole request.
    def test_says_qualquer_for_a_category_only_want(self):
        assert (
            describe(row(list="want", pokemon_id=0, pokemon_name=None))
            == "Qualquer Shiny"
        )

    def test_says_qualquer_pokemon_when_even_the_category_is_open(self):
        assert (
            describe(
                row(list="want", pokemon_id=0, category="normal", pokemon_name=None)
            )
            == "Qualquer Pokémon"
        )

    def test_falls_back_to_the_dex_number(self):
        assert describe(row(pokemon_name=None)) == "#60 · Shiny"


class TestBuildDigest:
    """Two fields, because people scan for the Pokémon, not for each other."""

    def test_splits_what_is_offered_from_what_is_wanted(self):
        embed = build_digest(
            [
                row(),
                row(
                    list="want",
                    pokemon_id=246,
                    pokemon_name="Larvitar",
                    category="normal",
                ),
            ]
        )
        assert field(embed, "✨ Para trocar") == f"Poliwag · Shiny — {RUI}"
        assert field(embed, "🔍 Procurados") == f"Larvitar — {RUI}"

    def test_gives_each_pokemon_its_own_line(self):
        embed = build_digest(
            [
                row(),
                row(pokemon_id=133, pokemon_name="Eevee", category="hundo"),
            ]
        )
        assert (
            field(embed, "✨ Para trocar")
            == f"Poliwag · Shiny — {RUI}\nEevee · 100IV — {RUI}"
        )

    # A morning with only wants should not carry an empty heading.
    def test_leaves_out_a_side_nobody_added_to(self):
        embed = build_digest(
            [row(list="want", pokemon_id=246, pokemon_name="Larvitar")]
        )
        assert field(embed, "✨ Para trocar") is None
        assert field(embed, "🔍 Procurados") is not None

    def test_shows_a_sprite_of_something_real(self):
        embed = build_digest(
            [
                row(list="want", pokemon_id=0, pokemon_name=None),
                row(pokemon_id=133, pokemon_name="Eevee"),
                row(pokemon_id=1, pokemon_name="Bulbasaur"),
            ]
        )
        assert embed.thumbnail.url.endswith("/UICONS_OS_128/pokemon/133_s.png")
        assert embed.image.url is None

    # A post of one or two lines is easy to scroll past; the Pokémon is its
    # picture, at 512px, instead of a corner thumbnail.
    def test_a_small_post_shows_the_pokemon_big(self):
        embed = build_digest([row(), row(pokemon_id=133, pokemon_name="Eevee")])
        assert embed.image.url.endswith("/UICONS_OS/pokemon/60_s.png")
        assert embed.thumbnail.url is None

    def test_asks_for_the_form_sprite_when_there_is_one(self):
        embed = build_digest([row(pokemon_id=25, form_id=2332)])
        assert embed.image.url.endswith("/25_f2332_s.png")

    # "Qualquer Shiny" has no sprite, and a broken image is worse than none.
    def test_shows_no_sprite_when_nothing_has_a_species(self):
        embed = build_digest([row(list="want", pokemon_id=0, pokemon_name=None)])
        assert embed.thumbnail.url is None
        assert embed.image.url is None

    def test_marks_what_already_has_a_partner(self):
        embed = build_digest(
            [row(matched=1), row(pokemon_id=133, pokemon_name="Eevee", matched=0)]
        )
        assert (
            field(embed, "✨ Para trocar")
            == f"Poliwag · Shiny 🤝 — {RUI}\nEevee · Shiny — {RUI}"
        )
        assert "🤝 já tem par" in embed.footer.text

    def test_no_legend_without_a_match(self):
        embed = build_digest([row(matched=0)])
        assert "🤝" not in embed.footer.text

    def test_a_name_cannot_break_its_link(self):
        embed = build_digest([row(display_name="[x]_y")])
        assert "— [(x)\\_y](" in field(embed, "✨ Para trocar")

    # One player adding forty Pokémon used to fill the whole post.
    def test_collapses_one_players_flood_into_a_line(self):
        flood = [row(pokemon_id=n, pokemon_name=f"P{n}") for n in range(1, 11)]
        other = row(
            discord_id=2, display_name="Ana", pokemon_id=200, pokemon_name="Misdreavus"
        )
        value = field(build_digest(flood + [other]), "✨ Para trocar")
        assert value.count(f"— {RUI}") == 3
        assert "Misdreavus · Shiny — [Ana]" in value
        assert value.endswith(f"*+7 de {RUI}*")

    def test_carries_the_count_and_the_way_in(self):
        embed = build_digest([row(), row(pokemon_id=133, pokemon_name="Eevee")])
        assert "2" in embed.footer.text
        assert "!pokedex" in embed.footer.text
        assert "!trades" not in embed.footer.text  # the tool's old name

    # An embed title is a link, but it does not look like one. The address is
    # the whole point of the post, so it is also in the body, where it reads
    # as something to tap.
    def test_shows_the_address_in_the_body(self):
        embed = build_digest([row()])
        assert Config.POKEDEX_URL in embed.description
        # Comunidade, where everyone's lists are; the bare address opens the
        # reader's own Pokédex.
        assert embed.url.endswith("/procurar?o=pokedex-resumo")
        assert "pogoleiria.pt/pokedex" in embed.description

    # The tag is for the site's stats; the address people read stays clean.
    def test_tags_the_link_but_not_the_written_address(self):
        embed = build_digest([row()])
        assert "?o=pokedex-resumo)" in embed.description
        assert "**[pogoleiria.pt/pokedex/procurar](" in embed.description

    def test_writes_the_address_without_the_scheme(self):
        embed = build_digest([row()])
        assert "https://pogoleiria.pt" not in embed.description.split("](")[0]

    # Same colour as every other Poliswag embed; only the layout changes.
    def test_keeps_the_bot_colour_and_links_the_page(self):
        embed = build_digest([row()])
        assert embed.color.value == Config.EMBED_COLOR
        assert embed.url

    def test_collapses_a_long_field_rather_than_losing_it_to_the_api(self):
        embed = build_digest(
            [
                row(
                    discord_id=n,
                    display_name=f"J{n}",
                    pokemon_id=100 + n,
                    pokemon_name=f"P{n}",
                )
                for n in range(1, 21)
            ]
        )
        value = field(embed, "✨ Para trocar")
        assert "e mais 8" in value
        assert len(value) <= 1024


def digest_sender():
    bot = MagicMock()
    channel = MagicMock()
    channel.send = AsyncMock()
    bot.get_channel.return_value = channel
    bot.site_db = FakeHandle()
    sender = TradeDigest(bot)
    sender._read_batch = MagicMock()
    sender._record = MagicMock()
    return sender, channel


class TestTick:
    """The morning post: silent when disabled or not due, one embed per news."""

    def test_disabled_logs_once_and_reads_nothing(self):
        sender, channel = digest_sender()
        with patch.object(Config, "TRADES_CHANNEL_ID", 0):
            asyncio.run(sender.tick(datetime(2026, 10, 16, 10, 0)))
            asyncio.run(sender.tick(datetime(2026, 10, 16, 10, 0)))
        sender.poliswag.utility.log_to_file.assert_called_once()
        sender._read_batch.assert_not_called()
        channel.send.assert_not_awaited()

    def test_rows_are_posted_and_the_watermark_moves(self):
        sender, channel = digest_sender()
        rows = [row(), row(pokemon_id=25, pokemon_name="Pikachu", list="want")]
        sender._read_batch.return_value = {"cutoff": "c", "rows": rows}
        with patch.object(Config, "TRADES_CHANNEL_ID", 1):
            asyncio.run(sender.tick(datetime(2026, 10, 16, 10, 0)))
        kwargs = channel.send.await_args.kwargs
        assert "embed" in kwargs
        assert kwargs["allowed_mentions"].everyone is False
        assert kwargs["allowed_mentions"].users is False
        sender._record.assert_called_once_with(sender.poliswag.site_db.connection, "c")

    def test_a_missing_cached_channel_is_fetched(self):
        sender, channel = digest_sender()
        sender.poliswag.get_channel.return_value = None
        sender.poliswag.fetch_channel = AsyncMock(return_value=channel)
        sender._read_batch.return_value = {"cutoff": "c", "rows": [row()]}
        with patch.object(Config, "TRADES_CHANNEL_ID", 1):
            asyncio.run(sender.tick(datetime(2026, 10, 16, 10, 0)))
        sender.poliswag.fetch_channel.assert_awaited_once_with(1)
        channel.send.assert_awaited_once()

    def test_an_empty_morning_records_but_posts_nothing(self):
        sender, channel = digest_sender()
        sender._read_batch.return_value = {"cutoff": "c", "rows": []}
        with patch.object(Config, "TRADES_CHANNEL_ID", 1):
            asyncio.run(sender.tick(datetime(2026, 10, 16, 10, 0)))
        channel.send.assert_not_awaited()
        sender._record.assert_called_once_with(sender.poliswag.site_db.connection, "c")

    def test_not_due_returns_before_touching_the_channel(self):
        sender, channel = digest_sender()
        sender._read_batch.return_value = None
        with patch.object(Config, "TRADES_CHANNEL_ID", 1):
            asyncio.run(sender.tick(datetime(2026, 10, 16, 8, 0)))
        channel.send.assert_not_awaited()
        sender._record.assert_not_called()

    def test_before_nine_the_database_is_not_asked(self):
        sender, _channel = digest_sender()
        with patch.object(Config, "TRADES_CHANNEL_ID", 1):
            for minute in range(0, 60, 10):
                asyncio.run(sender.tick(datetime(2026, 10, 16, 8, minute)))
        sender._read_batch.assert_not_called()

    def test_after_the_post_the_database_is_left_alone_for_the_day(self):
        sender, channel = digest_sender()
        sender._read_batch.return_value = {"cutoff": "c", "rows": [row()]}
        with patch.object(Config, "TRADES_CHANNEL_ID", 1):
            asyncio.run(sender.tick(datetime(2026, 10, 16, 9, 0)))
            asyncio.run(sender.tick(datetime(2026, 10, 16, 9, 1)))
            asyncio.run(sender.tick(datetime(2026, 10, 16, 23, 59)))
        sender._read_batch.assert_called_once()
        channel.send.assert_awaited_once()

    def test_a_restart_after_the_post_asks_once_and_then_stays_quiet(self):
        # The watermark is today's, so _read_batch says "not due".
        sender, channel = digest_sender()
        sender._read_batch.return_value = None
        with patch.object(Config, "TRADES_CHANNEL_ID", 1):
            asyncio.run(sender.tick(datetime(2026, 10, 16, 10, 0)))
            asyncio.run(sender.tick(datetime(2026, 10, 16, 10, 1)))
        sender._read_batch.assert_called_once()
        channel.send.assert_not_awaited()

    def test_the_next_morning_it_asks_again(self):
        sender, channel = digest_sender()
        sender._read_batch.return_value = {"cutoff": "c", "rows": [row()]}
        with patch.object(Config, "TRADES_CHANNEL_ID", 1):
            asyncio.run(sender.tick(datetime(2026, 10, 16, 9, 0)))
            asyncio.run(sender.tick(datetime(2026, 10, 17, 8, 59)))
            asyncio.run(sender.tick(datetime(2026, 10, 17, 9, 0)))
        assert sender._read_batch.call_count == 2
        assert channel.send.await_count == 2

    def test_a_failed_send_is_tried_again_next_minute(self):
        sender, channel = digest_sender()
        sender._read_batch.return_value = {"cutoff": "c", "rows": [row()]}
        channel.send.side_effect = [RuntimeError("discord"), None]
        with patch.object(Config, "TRADES_CHANNEL_ID", 1):
            try:
                asyncio.run(sender.tick(datetime(2026, 10, 16, 9, 0)))
            except RuntimeError:
                pass
            asyncio.run(sender.tick(datetime(2026, 10, 16, 9, 1)))
        assert sender._read_batch.call_count == 2
        sender._record.assert_called_once_with(sender.poliswag.site_db.connection, "c")


def batch_db(cutoff="2026-10-16 10:00:00", watermark=None, rows=None):
    db = MagicMock()
    cursor = db.cursor.return_value.__enter__.return_value
    cursor.fetchone.side_effect = [
        {"cutoff": cutoff},
        {"last_trade_digest_at": watermark},
    ]
    cursor.fetchall.return_value = rows or []
    return db, cursor


class TestReadBatch:
    def test_before_nine_returns_none(self):
        sender = TradeDigest(MagicMock())
        db, _ = batch_db(watermark=datetime(2026, 10, 16, 8, 0))
        assert sender._read_batch(db, datetime(2026, 10, 16, 8, 0)) is None

    def test_first_run_sets_a_watermark_and_posts_nothing(self):
        sender = TradeDigest(MagicMock())
        db, cursor = batch_db()
        batch = sender._read_batch(db, datetime(2026, 10, 16, 10, 0))
        assert batch == {"cutoff": "2026-10-16 10:00:00", "rows": []}
        assert cursor.execute.call_count == 2

    def test_rows_since_the_watermark(self):
        sender = TradeDigest(MagicMock())
        watermark = datetime(2026, 10, 15, 9, 0)
        db, cursor = batch_db(watermark=watermark, rows=[row()])
        batch = sender._read_batch(db, datetime(2026, 10, 16, 10, 0))
        assert batch["rows"] == [row()]
        assert cursor.execute.call_args.args[1] == (
            watermark,
            "2026-10-16 10:00:00",
        )


class TestRecord:
    def test_record_advances_the_watermark(self):
        sender = TradeDigest(MagicMock())
        db = MagicMock()
        cursor = db.cursor.return_value.__enter__.return_value
        sender._record(db, "2026-10-16 10:00:00")
        assert cursor.execute.call_args.args == (
            "UPDATE poliswag.poliswag SET last_trade_digest_at = %s",
            ("2026-10-16 10:00:00",),
        )


class TestRowsSince:
    """The !resumo preview reads without consuming the morning's news."""

    def test_preview_reads_without_recording(self):
        handle = FakeHandle()
        cursor = handle.cursor
        cursor.fetchone.return_value = {"since": "s", "cutoff": "c"}
        cursor.fetchall.return_value = [row()]
        assert asyncio.run(rows_since(handle, 3)) == [row()]
        first, second = cursor.execute.call_args_list
        assert first.args[1] == (3,)
        assert "UPDATE" not in first.args[0]
        assert "UPDATE" not in second.args[0]
        assert second.args[1] == ("s", "c")
        # One unit on the handle it was given, bounded like the other reads.
        ((_work, args, options),) = handle.units
        assert args == (3,)
        assert options == {"read_timeout": 15, "max_statement_time": 10}


class TestUnitsOfWork:
    """The read and the watermark write are separate units on site_db.

    The old connect(dict_rows=True, autocommit=False) is the unit's default,
    so neither asks for other options.
    """

    def test_a_due_morning_reads_posts_then_records(self):
        bot = MagicMock()
        bot.site_db = handle = FakeHandle()
        channel = MagicMock()
        channel.send = AsyncMock()
        bot.get_channel.return_value = channel
        handle.cursor.fetchone.side_effect = [
            {"cutoff": "c"},
            {"last_trade_digest_at": datetime(2026, 10, 15, 9, 0)},
        ]
        handle.cursor.fetchall.return_value = [row()]
        with patch.object(Config, "TRADES_CHANNEL_ID", 1):
            asyncio.run(TradeDigest(bot).tick(datetime(2026, 10, 16, 10, 0)))
        assert [work.__name__ for work, _args, _options in handle.units] == [
            "_read_batch",
            "_record",
        ]
        # Only the reads are bounded on the server; the writes keep the defaults.
        assert [options for _work, _args, options in handle.units] == [
            (
                {"read_timeout": 15, "max_statement_time": 10}
                if work.__name__ in ("_read_batch", "_holders")
                else {}
            )
            for work, _args, _options in handle.units
        ]
        assert handle.units[1][1] == ("c",)
        channel.send.assert_awaited_once()


class TestLongField:
    def test_a_long_field_is_trimmed_but_counted(self):
        rows = [row(discord_id=i, display_name="T" * 70) for i in range(12)]
        value = field(build_digest(rows), "\u2728 Para trocar")
        assert "\u2026 e mais" in value


def test_a_failed_watermark_write_does_not_repeat_the_post():
    sender, channel = digest_sender()
    sender._read_batch.return_value = {"cutoff": "c", "rows": [row()]}
    sender._record.side_effect = [RuntimeError("read only"), RuntimeError("x"), None]
    now = datetime(2026, 10, 16, 10, 0)
    with patch.object(Config, "TRADES_CHANNEL_ID", 1):
        for _ in range(2):
            with pytest.raises(RuntimeError):
                asyncio.run(sender.tick(now))
        asyncio.run(sender.tick(now))
        asyncio.run(sender.tick(now))
    channel.send.assert_awaited_once()
    assert sender._record.call_count == 3


def test_trade_reads_are_bounded_on_both_sides():
    sender, _channel = digest_sender()
    sender._read_batch.return_value = None
    with patch.object(Config, "TRADES_CHANNEL_ID", 1):
        asyncio.run(sender.tick(datetime(2026, 10, 16, 10, 0)))
    assert sender.poliswag.site_db.units[0][2] == {
        "read_timeout": 15,
        "max_statement_time": 10,
    }
