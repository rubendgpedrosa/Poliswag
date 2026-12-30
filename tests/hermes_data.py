"""Hermes stand-ins shared by the owner-chat tests."""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import discord
from aiohttp import web


def context(*, owner=True, dm=False):
    ctx = MagicMock()
    ctx.author = MagicMock(spec=discord.User if dm else discord.Member)
    ctx.author.id = 123 if owner else 999
    ctx.author.bot = False
    ctx.guild = None if dm else MagicMock(id=789)
    ctx.author.guild = ctx.guild
    ctx.message.author = ctx.author
    ctx.message.webhook_id = None
    ctx.message.content = "Hello"
    ctx.message.id = 555
    ctx.channel.id = 456
    ctx.message.add_reaction = AsyncMock()
    ctx.reply = AsyncMock()
    ctx.channel.send = AsyncMock()
    return ctx


def texto(chamada):
    """O texto enviado numa chamada: em embed (respostas) ou em content."""
    embed = chamada.kwargs.get("embed")
    if embed is not None:
        return embed.description or ""
    return chamada.args[0] if chamada.args else ""


@asynccontextmanager
async def server(handler):
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        await runner.cleanup()
