"""Unit tests for the localhost Bingo HTTP bridge."""

from __future__ import annotations

import datetime as dt
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from modules.bingo_http import BingoHttpServer
from modules.bingo_models import (
    Card,
    Cell,
    Completion,
    JoinResult,
    Outcome,
    PokemonRef,
    RenderedCard,
    SpeciesStats,
    StatsData,
    Theme,
)


def _sample_theme() -> Theme:
    return Theme(
        kind="monthly",
        title="January 2027 Community Day Classic: Treecko",
        event_key="2027-01-treecko",
        pokemon=[
            PokemonRef(
                name="Treecko",
                key="TREECKO",
                dex=252,
                form_id=1349,
                bonus=False,
                day=None,
            )
        ],
        event_dates=["2027-01-02"],
        event_type="classic",
    )


def _sample_card() -> Card:
    cells = [
        Cell(lines=["CP: 200-260"], key="TREECKO"),
        Cell(lines=["CP: 300-360", "XL"], key="TREECKO"),
        Cell(lines=["CP: 400-460"], key="TREECKO"),
        Cell(lines=["CP: 500-560", "♂"], key="TREECKO"),
        Cell(free=True),
        Cell(lines=["CP: 600-660", "♀"], key="TREECKO"),
        Cell(lines=["CP: 700-760"], key="TREECKO"),
        Cell(lines=["CP: 800-860", "XS"], key="TREECKO"),
        Cell(lines=["CP: 900-960"], key="TREECKO"),
    ]
    return Card(
        layout="monthly",
        event_key="2027-01-treecko",
        columns=3,
        cells=cells,
        keys=["TREECKO"],
    )


def _make_png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (20, 20, 24)).save(buf, format="PNG")
    return buf.getvalue()


def _make_server(secret: str = "test-secret"):
    theme = _sample_theme()
    card = _sample_card()
    stats = StatsData(
        species={
            "TREECKO": SpeciesStats(
                key="TREECKO",
                species="Treecko",
                dex=252,
                attack=124,
                defense=94,
                stamina=120,
                male=0.875,
                female=0.125,
            )
        },
        cp_multipliers={1: 0.094},
    )
    store = SimpleNamespace(
        list_event_leaderboard=AsyncMock(
            return_value=[
                {
                    "user_id": 111,
                    "joined_at": dt.datetime(2027, 1, 2, 9, 0, 0),
                    "complete_at_ms": None,
                    "squares": {0: {"status": "verified"}},
                }
            ]
        ),
        get_entry=AsyncMock(
            return_value={
                "user_id": 111,
                "reroll_count": 0,
                "joined_at": dt.datetime(2027, 1, 2, 9, 0, 0),
                "complete_at_ms": None,
                "squares": {0: {"status": "verified"}},
            }
        ),
        list_archive_months=AsyncMock(return_value=[]),
        list_recent_archives=AsyncMock(return_value=[]),
        get_archived_winners=AsyncMock(return_value=[]),
    )
    service = SimpleNamespace(
        store=store,
        stats=SimpleNamespace(get=lambda: stats),
        theme_for=AsyncMock(return_value=theme),
        _generator=lambda: MagicMock(),
        _card_for=lambda *a, **kw: card,
        join=AsyncMock(return_value=JoinResult(theme=theme, newly_joined=True)),
        load_screenshot=lambda data: Image.open(io.BytesIO(data)),
        submit_screenshot=AsyncMock(
            return_value=Outcome(
                kind="verified",
                message="Quadrado #1 verificado!",
                completed=Completion(
                    user_id=111,
                    rank=1,
                    medal="🥇",
                    complete_at=1700000000000,
                    draw=False,
                ),
            )
        ),
        status_text=AsyncMock(return_value="Progresso: 8/8"),
        render_card=AsyncMock(
            return_value=RenderedCard(png=_make_png(), card=card, theme=theme)
        ),
        render_sample=AsyncMock(return_value=_make_png()),
    )
    poliswag = SimpleNamespace(
        guilds=[SimpleNamespace(id=329321552241754115)],
        bingo_service=service,
    )
    cog = SimpleNamespace(
        post_reviews_for_guild=AsyncMock(),
        post_completion_for_guild=AsyncMock(),
        post_ask_staff_for_guild=AsyncMock(return_value=True),
    )
    server = BingoHttpServer(poliswag, cog, port=8781, secret=secret)
    return server, service, cog


@pytest.mark.asyncio
async def test_health_and_auth():
    server, _, _ = _make_server("s3cr3t")
    async with TestClient(TestServer(server.build_app())) as client:
        resp = await client.get("/bingo/health")
        assert resp.status == 200
        assert await resp.json() == {"ok": True}

        unauth = await client.get("/bingo/state")
        assert unauth.status == 401

        wrong = await client.get(
            "/bingo/state", headers={"Authorization": "Bearer wrong"}
        )
        assert wrong.status == 401


@pytest.mark.asyncio
async def test_state_and_join():
    server, service, _ = _make_server("s3cr3t")
    headers = {"Authorization": "Bearer s3cr3t"}
    async with TestClient(TestServer(server.build_app())) as client:
        resp = await client.get("/bingo/state?user_id=111", headers=headers)
        assert resp.status == 200
        data = await resp.json()
        assert data["theme"]["event_key"] == "2027-01-treecko"
        assert data["entry"]["verified_count"] == 1
        assert data["entry"]["total_required"] == 8
        assert len(data["entry"]["cells"]) == 9
        assert data["entry"]["cells"][4]["free"] is True
        assert data["entry"]["cells"][0]["status"] == "verified"

        join_resp = await client.post(
            "/bingo/join", json={"user_id": "111"}, headers=headers
        )
        assert join_resp.status == 200
        jdata = await join_resp.json()
        assert jdata["newly_joined"] is True
        service.join.assert_awaited_once_with(329321552241754115, 111)


@pytest.mark.asyncio
async def test_submit_and_card_png():
    server, _, cog = _make_server("s3cr3t")
    headers = {"Authorization": "Bearer s3cr3t"}
    png = _make_png()
    async with TestClient(TestServer(server.build_app())) as client:
        from aiohttp import FormData

        form = FormData()
        form.add_field("user_id", "111")
        form.add_field("file", png, filename="shot.png", content_type="image/png")
        resp = await client.post("/bingo/submit", data=form, headers=headers)
        assert resp.status == 200
        body = await resp.json()
        assert body["notes"][0]["kind"] == "verified"
        assert body["completed"]["rank"] == 1
        cog.post_completion_for_guild.assert_awaited_once()

        ask = await client.post(
            "/bingo/ask-staff",
            json={"user_id": "111", "note": "Vejam pff"},
            headers=headers,
        )
        assert ask.status == 200
        cog.post_ask_staff_for_guild.assert_awaited_once()

        card = await client.get("/bingo/card.png?user_id=111", headers=headers)
        assert card.status == 200
        assert card.content_type == "image/png"
        assert (await card.read()).startswith(b"\x89PNG")
