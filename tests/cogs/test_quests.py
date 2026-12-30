"""Tests for cogs.quests.Quests.

Covers the mod-gated exportquests/scan commands and the questleiria/
questmarinha search command's full branching. ``fetch_data`` in ``rescancmd``
is imported locally inside the function, so we patch it at the module where it
is *looked up* (``modules.http_client``).
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cogs.quests import Quests, setup
from modules.permissions import is_mod


@pytest.fixture
def cog():
    poliswag = MagicMock()
    poliswag.quest_exporter.export = AsyncMock()
    poliswag.scanner_manager.update_quest_scanning_state = AsyncMock()
    poliswag.quest_search.find_quest_by_search_keyword = AsyncMock()
    poliswag.image_generator.generate_static_map_for_group_of_quests = AsyncMock()
    return Quests(poliswag)


def make_ctx(author_id="42", invoked_with="questleiria"):
    ctx = MagicMock()
    ctx.author.id = author_id
    ctx.author.mention = f"<@{author_id}>"
    ctx.invoked_with = invoked_with
    ctx.send = AsyncMock()
    return ctx


# --- exportquestscmd ----------------------------------------------------------


class TestExportQuestsCmd:
    def test_gated_to_mods(self):
        # The gate lives on the command (mods_only), not in the body.
        assert is_mod in Quests.exportquestscmd.checks

    async def test_admin_success_edits_message(self, cog):
        ctx = make_ctx()
        msg = MagicMock()
        msg.edit = AsyncMock()
        ctx.send = AsyncMock(return_value=msg)
        await Quests.exportquestscmd.callback(cog, ctx)
        cog.poliswag.quest_exporter.export.assert_awaited_once()
        msg.edit.assert_awaited_once()
        title = msg.edit.call_args.kwargs["embed"].title
        assert "sucesso" in title

    async def test_admin_failure_edits_with_error(self, cog):
        ctx = make_ctx()
        msg = MagicMock()
        msg.edit = AsyncMock()
        ctx.send = AsyncMock(return_value=msg)
        cog.poliswag.quest_exporter.export = AsyncMock(side_effect=RuntimeError("x"))
        await Quests.exportquestscmd.callback(cog, ctx)
        msg.edit.assert_awaited_once()
        title = msg.edit.call_args.kwargs["embed"].title
        assert "Erro" in title


# --- rescancmd ----------------------------------------------------------------


class TestRescanCmd:
    def test_gated_to_mods(self):
        assert is_mod in Quests.rescancmd.checks

    async def test_success_updates_state(self, cog):
        ctx = make_ctx()
        with patch(
            "modules.http_client.fetch_data", new=AsyncMock(return_value={"ok": 1})
        ):
            await Quests.rescancmd.callback(cog, ctx)
        ctx.send.assert_awaited_once()
        title = ctx.send.call_args.kwargs["embed"].title
        assert "Scan de quests iniciado" in title
        cog.poliswag.scanner_manager.update_quest_scanning_state.assert_called_once_with(
            0
        )

    async def test_failure_sends_error(self, cog):
        ctx = make_ctx()
        with patch("modules.http_client.fetch_data", new=AsyncMock(return_value=None)):
            await Quests.rescancmd.callback(cog, ctx)
        ctx.send.assert_awaited_once()
        title = ctx.send.call_args.kwargs["embed"].title
        assert "Erro ao iniciar o scan de quests" in title
        cog.poliswag.scanner_manager.update_quest_scanning_state.assert_not_called()


# --- questcmd -----------------------------------------------------------------


class TestLegacyQuestCmd:
    async def test_empty_search_prompts_user(self, cog):
        ctx = make_ctx()
        await Quests.legacy_questcmd.callback(cog, ctx, search="   ")
        ctx.send.assert_awaited_once()
        text = ctx.send.call_args.kwargs["embed"].description
        assert "necessário" in text

    async def test_no_results_leiria(self, cog):
        ctx = make_ctx(invoked_with="questleiria")
        cog.poliswag.quest_search.find_quest_by_search_keyword.return_value = []
        await Quests.legacy_questcmd.callback(cog, ctx, search="pikachu")
        ctx.send.assert_awaited_once()
        text = ctx.send.call_args.kwargs["embed"].description
        assert "em Leiria" in text

    async def test_no_results_marinha(self, cog):
        ctx = make_ctx(invoked_with="questmarinha")
        cog.poliswag.quest_search.find_quest_by_search_keyword.return_value = []
        await Quests.legacy_questcmd.callback(cog, ctx, search="pikachu")
        text = ctx.send.call_args.kwargs["embed"].description
        assert "em Marinha Grande" in text

    async def test_happy_path_sends_embeds_and_deletes_processing(self, cog):
        ctx = make_ctx(invoked_with="questleiria")
        processing = MagicMock()
        processing.delete = AsyncMock()
        ctx.send = AsyncMock(return_value=processing)

        cog.poliswag.quest_search.find_quest_by_search_keyword.return_value = [
            {"stop": 1}
        ]
        cog.poliswag.quest_search.group_pokestops_by_reward.return_value = {
            "bulbasaur": {
                "title": "Catch Bulbasaur",
                "reward_text": "Bulbasaur",
                "pokestops": [{"id": "a"}, {"id": "b"}],
            }
        }
        # Two geographic groups → two embed sends.
        cog.poliswag.quest_search.group_pokestops_geographically.return_value = [
            [{"id": "a"}],
            [{"id": "b"}],
        ]
        cog.poliswag.quest_search.create_quest_embed.return_value = MagicMock(
            set_image=MagicMock()
        )
        cog.poliswag.image_generator.generate_static_map_for_group_of_quests.return_value = (
            b"PNG"
        )

        await Quests.legacy_questcmd.callback(cog, ctx, search="bulbasaur")

        # Initial processing send + two embed sends = 3 sends total.
        assert ctx.send.await_count == 3
        processing.delete.assert_awaited_once()
        assert cog.poliswag.quest_search.create_quest_embed.call_count == 2
        assert (
            cog.poliswag.image_generator.generate_static_map_for_group_of_quests.await_count
            == 2
        )
        for call in ctx.send.await_args_list[1:]:
            assert call.kwargs["file"].filename == "quest-map.png"
            call.kwargs["embed"].set_image.assert_called_with(
                url="attachment://quest-map.png"
            )

    async def test_a_broad_search_stops_and_points_to_the_site(self, cog):
        ctx = make_ctx(invoked_with="questleiria")
        ctx.send = AsyncMock(return_value=MagicMock(delete=AsyncMock()))
        search = cog.poliswag.quest_search
        search.find_quest_by_search_keyword.return_value = [{"stop": 1}]
        search.group_pokestops_by_reward.return_value = {
            n: {"title": f"Catch {n}", "pokestops": [{}]} for n in range(4)
        }
        # Four rewards of two pages each: eight messages.
        search.group_pokestops_geographically.return_value = [[{}], [{}]]
        maps = cog.poliswag.image_generator.generate_static_map_for_group_of_quests
        maps.return_value = None

        await Quests.legacy_questcmd.callback(cog, ctx, search="catch 5 & win")

        # The progress message, five results and the note.
        assert ctx.send.await_count == 7
        assert maps.await_count == 5
        note = ctx.send.await_args_list[-1].kwargs["embed"]
        assert "5 de 8" in note.title
        assert (
            "https://pogoleiria.pt/quests?q=catch+5+%26+win&zona=leiria"
            in note.description
        )

    async def test_render_failure_still_sends_quest_list(self, cog):
        ctx = make_ctx(invoked_with="questmarinha")
        processing = MagicMock()
        processing.delete = AsyncMock()
        ctx.send = AsyncMock(return_value=processing)
        cog.poliswag.quest_search.find_quest_by_search_keyword.return_value = [
            {"stop": 1}
        ]
        cog.poliswag.quest_search.group_pokestops_by_reward.return_value = {
            "x": {"title": "T", "reward_text": "R", "pokestops": [{}]}
        }
        cog.poliswag.quest_search.group_pokestops_geographically.return_value = [[{}]]
        embed = MagicMock()
        cog.poliswag.quest_search.create_quest_embed.return_value = embed
        cog.poliswag.image_generator.generate_static_map_for_group_of_quests.return_value = (
            None
        )

        await Quests.legacy_questcmd.callback(cog, ctx, search="thing")

        embed.set_image.assert_not_called()
        assert ctx.send.await_count == 2
        assert ctx.send.await_args_list[1].kwargs == {"embed": embed}
        cog.poliswag.image_generator.generate_static_map_for_group_of_quests.assert_awaited_once_with(
            [{}], area="marinha"
        )
        processing.delete.assert_awaited_once()


class TestGenericQuestCmd:
    async def test_missing_area_lists_the_active_ones(self, cog):
        ctx = make_ctx()
        await Quests.questcmd.callback(cog, ctx, area="", search="pikachu")
        text = ctx.send.call_args.kwargs["embed"].description
        assert "indica a área" in text
        assert "leiria" in text and "marinha" in text
        cog.poliswag.quest_search.find_quest_by_search_keyword.assert_not_called()

    async def test_unknown_area_is_rejected(self, cog):
        ctx = make_ctx()
        await Quests.questcmd.callback(cog, ctx, area="narnia", search="pikachu")
        text = ctx.send.call_args.kwargs["embed"].description
        assert "não conheço a área" in text
        cog.poliswag.quest_search.find_quest_by_search_keyword.assert_not_called()

    async def test_area_label_resolves_to_its_key(self, cog):
        ctx = make_ctx()
        cog.poliswag.quest_search.find_quest_by_search_keyword.return_value = []
        await Quests.questcmd.callback(
            cog, ctx, area="Marinha Grande", search="pikachu"
        )
        cog.poliswag.quest_search.find_quest_by_search_keyword.assert_awaited_once_with(
            "pikachu", "marinha"
        )

    async def test_inactive_area_is_rejected(self, cog):
        ctx = make_ctx()
        await Quests.questcmd.callback(cog, ctx, area="batalha", search="pikachu")
        # "batalha" is a known but inactive registry row: no quest search runs.
        cog.poliswag.quest_search.find_quest_by_search_keyword.assert_not_called()


    async def test_the_mention_goes_in_the_description_and_long_words_are_cut(
        self, cog
    ):
        ctx = make_ctx()
        word = "x" * 500
        await Quests.questcmd.callback(cog, ctx, area=word, search="piplup")
        embed = ctx.send.call_args.kwargs["embed"]
        assert "<@42>" in embed.description and "<@" not in embed.title
        assert "x" * 100 + "…" in embed.description
        assert "x" * 101 not in embed.description

        cog.poliswag.quest_search.find_quest_by_search_keyword.return_value = []
        await Quests.questcmd.callback(cog, ctx, area="leiria", search=word)
        embed = ctx.send.call_args.kwargs["embed"]
        assert "x" * 101 not in embed.description


class TestLifecycle:
    async def test_cog_load_prints(self, cog, capsys):
        await cog.cog_load()
        assert "Quests loaded" in capsys.readouterr().out

    async def test_cog_unload_prints(self, cog, capsys):
        await cog.cog_unload()
        assert "Quests unloaded" in capsys.readouterr().out


class TestSetup:
    async def test_registers_cog_on_poliswag(self):
        poliswag = MagicMock()
        poliswag.add_cog = AsyncMock()
        await setup(poliswag)
        poliswag.add_cog.assert_awaited_once()
        assert isinstance(poliswag.add_cog.call_args.args[0], Quests)


def test_every_area_has_its_one_word_command():
    # Owner, 2026-11-16: !questmoita, !questbatalha and !questportodemos work
    # like !questleiria, and the scan embed shows them that way.
    from cogs.quests import Quests

    aliases = set(Quests.legacy_questcmd.aliases)
    assert {"questmarinha", "questbatalha", "questportodemos", "questmoita"} <= aliases


def test_one_word_quest_command_for_any_active_area(monkeypatch):
    # Owner, 2026-11-26: !questmaceira, and any area added later, work
    # without a fixed alias list.
    import main
    from modules import scan_areas

    monkeypatch.setattr(scan_areas, "active_keys", lambda: ["leiria", "maceira"])
    bot = MagicMock()
    bot.get_command.return_value = "legacy"
    assert main.Poliswag.area_quest_command(bot, "questmaceira") == "legacy"
    assert main.Poliswag.area_quest_command(bot, "QuestMaceira") == "legacy"
    assert main.Poliswag.area_quest_command(bot, "questlisboa") is None
    assert main.Poliswag.area_quest_command(bot, "help") is None
    assert main.Poliswag.area_quest_command(bot, None) is None
