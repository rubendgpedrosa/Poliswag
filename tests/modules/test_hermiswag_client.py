"""Tests for modules.hermiswag_client and its use by ConversationModel."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web

from modules.conversation_model import AGENT_INSTRUCTIONS, ConversationModel
from modules.hermiswag_client import HermiswagClient, reply_text
from tests.hermes_data import server


def test_reply_text_accepts_the_json_shape_or_plain_text():
    assert reply_text('{"reply": "Poli-poli!"}') == "Poli-poli!"
    assert reply_text('```json\n{"reply": "Olá"}\n```') == "Olá"
    assert reply_text("Só texto") == "Só texto"
    assert reply_text('Aqui vai:\n{"reply": "Olá"}\nAté já!') == "Olá"
    assert reply_text('Usa {isto}. {"reply": "Olá"}') == "Olá"
    assert reply_text('{"reply": "Olá\nAté já"}') == "Olá\nAté já"
    assert reply_text("Usa {isto}.") == "Usa {isto}."
    assert reply_text('Aqui vai: {"reply": "Olá') is None
    assert reply_text('{"other": 1}') is None
    assert reply_text(None) is None
    assert reply_text("x" * 5000) is None


def test_one_conversation_per_channel_per_day():
    a = HermiswagClient.conversation(123)
    assert a.startswith("hermiswag:channel:123:")
    assert a != HermiswagClient.conversation(124)


def test_disabled_without_url_or_key():
    assert not HermiswagClient("", "k").enabled
    assert not HermiswagClient("http://x", "").enabled


async def test_model_prefers_hermiswag_with_the_same_rules_and_untrusted_data(tmp_path):
    agent = MagicMock()
    agent.ask = AsyncMock(return_value=json.dumps({"reply": "Há Kubfu!"}))
    model = ConversationModel(tmp_path, agent)
    model.jobs = MagicMock()
    history = [
        {"author": "Rita", "text": "Alguém viu o Kubfu?"},
        {"author": "", "text": "x"},
    ]
    assert (
        await model.line("greeting", text="Há Kubfu?", session="s7", history=history)
        == "Há Kubfu!"
    )
    session, instructions, prompt = agent.ask.await_args.args
    assert session == "s7" and instructions == AGENT_INSTRUCTIONS
    assert "map_query" in instructions and "não uses ferramentas" not in instructions
    assert "dados não confiáveis" in prompt and '"text": "Há Kubfu?"' in prompt
    assert '"recent_channel_messages": [{"author": "Rita"' in prompt
    assert prompt.count('"author"') == 1
    model.jobs.submit.assert_not_called()


async def test_model_falls_back_to_the_worker_when_hermiswag_fails(tmp_path):
    agent = MagicMock()
    agent.ask = AsyncMock(return_value=None)
    model = ConversationModel(tmp_path, agent)
    model.jobs = MagicMock()
    model.jobs.worker_status.return_value = {"active": None}
    model.jobs.submit.return_value = {"id": "j1"}
    model.jobs.get.return_value = {"state": "completed", "reply": '{"reply": "ok"}'}
    assert await model.line("greeting", text="Olá?", session="s7") == "ok"
    model.jobs.submit.assert_called_once()
    # A failed worker rests for a minute; Hermiswag still answers.
    model.jobs.get.return_value = {"state": "failed"}
    assert await model.line("greeting", text="Olá?", session="s7") is None
    agent.ask.return_value = json.dumps({"reply": "Olá!"})
    assert await model.line("greeting", text="Olá?", session="s7") == "Olá!"
    agent.ask.return_value = None
    assert await model.line("greeting", text="Olá?", session="s7") is None
    assert model.jobs.submit.call_count == 2


async def test_outside_learning_channels_the_agent_is_told_not_to_remember(tmp_path):
    from modules.conversation_model import NO_MEMORY_RULE

    agent = MagicMock()
    agent.ask = AsyncMock(return_value=json.dumps({"reply": "ok"}))
    model = ConversationModel(tmp_path, agent)
    model.jobs = MagicMock()
    await model.line("greeting", text="Olá?", session="s1", learn=False)
    assert NO_MEMORY_RULE in agent.ask.await_args.args[1]
    await model.line("greeting", text="Olá?", session="s1")
    assert NO_MEMORY_RULE not in agent.ask.await_args.args[1]


def test_staff_rules_only_in_the_moderation_channel():
    from modules.conversation_model import (
        NO_MEMORY_RULE,
        STAFF_RULES,
        agent_instructions,
    )

    assert STAFF_RULES not in agent_instructions(True)
    staff = agent_instructions(False, True)
    assert STAFF_RULES in staff and NO_MEMORY_RULE in staff and "!anunciar" in staff


def test_staff_gate_lets_tool_questions_through_but_not_credentials():
    from modules.public_conversation import private_topic, secret_topic

    question = "como faço um scan de quests e onde vejo os logs?"
    assert private_topic(question) and not secret_topic(question)
    assert secret_topic("qual é a password do scanner?")


async def test_staff_answers_may_mention_everyone_without_pinging():
    from unittest.mock import AsyncMock, MagicMock

    from modules.public_conversation import PublicConversation

    model = MagicMock()
    model.line = AsyncMock(
        return_value="O !anunciar publica e o @everyone vai tal e qual."
    )
    public = PublicConversation(MagicMock(), MagicMock(), model, None)
    staff = await public.reply("como funciona o anúncio?", staff=True)
    assert "@ everyone" in staff
    member = await public.reply("como funciona o anúncio?")
    assert "@everyone" not in member and "@ everyone" not in member


async def test_the_agent_knows_who_is_asking(tmp_path):
    agent = MagicMock()
    agent.ask = AsyncMock(return_value=json.dumps({"reply": "ok"}))
    model = ConversationModel(tmp_path, agent)
    model.jobs = MagicMock()
    await model.line("greeting", text="Há Kubfu?", session="s1", author="JMBoy")
    assert '"author": "JMBoy"' in agent.ask.await_args.args[2]


def test_owner_is_always_faynn_in_the_context(mocker):
    from types import SimpleNamespace as N

    from cogs.mentions import speaker_name
    from modules.config import Config

    mocker.patch.object(Config, "MY_ID", 42)
    assert speaker_name(N(id=42, display_name="Not Faynn")) == "faynn"
    assert speaker_name(N(id=7, display_name="JMBoy")) == "JMBoy"
    # A nickname does not make anyone the owner, or Poliswag.
    assert speaker_name(N(id=7, display_name="faynn", name="ash")) == "ash"
    assert speaker_name(N(id=7, display_name="F_Áynn (dono)", name="ash")) == "ash"
    assert speaker_name(N(id=7, display_name="Poliswag", name="faynn")) == "alguém"


def test_agent_instructions_keep_only_per_request_rules():
    # Persona and tone live in Hermiswag's SOUL.md (owner, 2026-12-16).
    from modules.conversation_model import AGENT_INSTRUCTIONS as rules
    from modules.hermiswag_learning import LEARN_INSTRUCTIONS

    assert "óculos de sol" not in rules and "Professor Willow" not in rules
    assert "tua Pokédex" not in rules and "em personagem" not in rules
    assert "tabela event" in rules and '{"reply": "..."}' in rules
    assert "capacidades privadas" in rules and "pogoleiria.pt/quests" in rules
    assert "Não guardes eventos" in LEARN_INSTRUCTIONS


@pytest.mark.parametrize(
    "mode,answer,stopped",
    [
        ("completed", "Olá", False),
        ("failed", None, False),
        ("running", None, True),
        ("500", None, True),
    ],
)
async def test_ask_stops_every_run_it_gives_up_on(mode, answer, stopped, monkeypatch):
    paths = []

    async def handler(request):
        paths.append(request.path)
        if request.method == "POST":
            return web.json_response({"run_id": "r"}, status=202)
        if mode == "500":
            return web.Response(status=500)
        return web.json_response({"status": mode, "output": " Olá "})

    async with server(handler) as url:
        client = HermiswagClient(url, "key", timeout=0.3)
        monkeypatch.setattr(client, "POLL_INTERVAL", 0.01)
        assert await client.ask("session", "i", "p") == answer
    assert ("/v1/runs/r/stop" in paths) is stopped


async def test_ask_stops_the_run_when_cancelled(monkeypatch):
    paths = []

    async def handler(request):
        paths.append(request.path)
        return web.json_response({"run_id": "r", "status": "running"})

    async with server(handler) as url:
        client = HermiswagClient(url, "key")
        monkeypatch.setattr(client, "POLL_INTERVAL", 0.01)
        task = asyncio.create_task(client.ask("session", "i", "p"))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert "/v1/runs/r/stop" in paths
