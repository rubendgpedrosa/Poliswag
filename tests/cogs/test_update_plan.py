"""cogs.update_plan: who may press the plan's buttons, and what they do."""

from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs.update_plan import UpdatePlan, _view, setup
from modules import update_plan
from modules.config import Config

_OWNER = 123


@pytest.fixture(autouse=True)
def plan_file(tmp_path, monkeypatch):
    monkeypatch.setattr(Config, "UPDATE_PLAN_FILE", str(tmp_path / "plan.json"))
    monkeypatch.setattr(Config, "MY_ID", _OWNER)
    update_plan.save(
        {
            "plan_id": "p1",
            "when": "04:00",
            "status": "scheduled",
            "items": [
                {"key": "loki", "label": "Loki", "from": "1", "to": "2"},
                {"key": "caddy", "label": "Caddy", "from": "3", "to": "4"},
            ],
        }
    )


def _press(custom_id, user_id=_OWNER, values=None):
    interaction = MagicMock()
    interaction.data = {"custom_id": custom_id}
    if values is not None:
        interaction.data["values"] = values
    interaction.user.id = user_id
    interaction.response.send_message = AsyncMock()
    interaction.response.edit_message = AsyncMock()
    return interaction


async def test_only_the_owner_decides():
    interaction = _press("updplan:cancel:p1", user_id=999)
    await UpdatePlan(MagicMock()).on_interaction(interaction)
    assert interaction.response.send_message.await_args.kwargs["ephemeral"]
    interaction.response.edit_message.assert_not_awaited()
    assert update_plan.load()["status"] == "scheduled"


async def test_other_buttons_are_left_alone():
    interaction = _press("Alertas")
    await UpdatePlan(MagicMock()).on_interaction(interaction)
    interaction.response.send_message.assert_not_awaited()
    interaction.response.edit_message.assert_not_awaited()


async def test_a_button_of_an_old_plan_changes_nothing():
    interaction = _press("updplan:cancel:old")
    await UpdatePlan(MagicMock()).on_interaction(interaction)
    assert "já não está pendente" in (
        interaction.response.send_message.await_args.args[0]
    )
    assert update_plan.load()["status"] == "scheduled"


async def test_the_pick_list_saves_the_choice_and_redraws():
    interaction = _press("updplan:pick:p1", values=["loki"])
    await UpdatePlan(MagicMock()).on_interaction(interaction)
    assert [i["excluded"] for i in update_plan.load()["items"]] == [False, True]
    kwargs = interaction.response.edit_message.await_args.kwargs
    assert "~~Caddy~~" in kwargs["embed"].description
    select = [c for c in kwargs["view"].children if isinstance(c, discord.ui.Select)]
    assert [o.default for o in select[0].options] == [True, False]


async def test_the_view_has_the_buttons_and_the_select():
    view = _view(update_plan.load())
    assert [c.custom_id for c in view.children] == [
        "updplan:now:p1",
        "updplan:accept:p1",
        "updplan:cancel:p1",
        "updplan:pick:p1",
    ]
    assert view.timeout is None


async def test_setup_adds_the_cog():
    bot = MagicMock(add_cog=AsyncMock())
    await setup(bot)
    assert isinstance(bot.add_cog.await_args.args[0], UpdatePlan)
