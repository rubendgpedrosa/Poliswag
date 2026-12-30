"""The game watcher (cogs/known_issues.py): what it posts, and that a source
that stops working is said once instead of going quiet."""

import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest

from cogs import known_issues as cog_module
from cogs.known_issues import KnownIssues
from modules import game_sources, known_issues
from modules.config import Config

ARTICLE = known_issues.BASE + "/hc/en/5-pokemon-go/faq/{}-issue/"


def _section(*ids):
    return " ".join(f'<a href="/hc/en/5-pokemon-go/faq/{i}-issue/">' for i in ids)


def _article(body, title="Raids freeze"):
    return (
        f"<title>{title} — Help</title>"
        f'<div class="faq-body"><p>{body}</p><p>Issue status: Investigating</p></div>'
    )


def _commits(*shas):
    return [{"sha": s, "commit": {"message": f"change {s}"}} for s in shas]


@pytest.fixture
def watcher(monkeypatch, tmp_path):
    monkeypatch.setattr(Config, "STATE_DIR", str(tmp_path))
    pages = {}

    @asynccontextmanager
    async def get(url, **_):
        page = pages.get(url, ConnectionError("no route"))
        if isinstance(page, Exception):
            raise page
        response = MagicMock()
        response.text = AsyncMock(return_value=page)
        response.json = AsyncMock(return_value=page)
        yield response

    monkeypatch.setattr(cog_module, "get_session", lambda: MagicMock(get=get))
    cog = KnownIssues(MagicMock())
    cog.send = AsyncMock()
    cog.pages = pages
    return cog


def _errors(cog):
    return [c.args[0] for c in cog.poliswag.utility.log_to_file.call_args_list]


async def test_first_look_is_quiet_then_a_new_and_an_edited_issue_are_posted_once(
    watcher,
):
    watcher.pages[known_issues.SECTION_URL] = _section(1)
    watcher.pages[ARTICLE.format(1)] = _article("Old issue")
    await watcher.watch.coro(watcher)
    watcher.send.assert_not_awaited()

    watcher.pages[known_issues.SECTION_URL] = _section(1, 2)
    watcher.pages[ARTICLE.format(2)] = _article("The game freezes")
    await watcher.watch.coro(watcher)
    await watcher.watch.coro(watcher)
    watcher.send.assert_awaited_once()
    kind, text = watcher.send.await_args.args
    assert kind == "Novo known issue"
    assert "**Raids freeze**" in text and "Estado: **Investigating**" in text

    watcher.send.reset_mock()
    watcher.pages[ARTICLE.format(2)] = _article("The game freezes less")
    await watcher.watch.coro(watcher)
    kind, text = watcher.send.await_args.args
    assert kind == "Known issue atualizado"
    assert "-The game freezes\n+The game freezes less" in text


async def test_an_article_page_with_another_format_is_said_once(watcher):
    watcher.pages[known_issues.SECTION_URL] = _section(1)
    watcher.pages[ARTICLE.format(1)] = "<html>a new design</html>"
    for _ in range(12):
        await watcher.watch.coro(watcher)
    assert _errors(watcher) == [
        "Game watcher: article text failing: ValueError: not readable"
    ]


def _all_sources(cog, news="old", sha="a", version="0.441.2"):
    cog.pages[game_sources.NEWS_URL] = f'<a href="/en/news/{news}">'
    for repo, _, _ in game_sources.REPOS:
        cog.pages[game_sources.commits_api(repo)] = _commits(sha)
    cog.pages[game_sources.PLAY_URL] = f'[[["{version}"]]'


async def test_news_commits_and_a_new_version_are_posted_once(watcher):
    _all_sources(watcher)
    await watcher.sources.coro(watcher)
    watcher.send.assert_not_awaited()

    _all_sources(watcher, news="big-event", sha="b", version="0.443.0")
    watcher.poliswag.device_manager.working_game_version = lambda: "0.441.2"
    await watcher.sources.coro(watcher)
    await watcher.sources.coro(watcher)
    texts = [c.args[1] for c in watcher.send.await_args_list]
    assert len(texts) == 4
    assert texts[0] == f"**big-event**\n{game_sources.NEWS_BASE}big-event"
    assert texts[1].startswith("**change b**\n")
    assert texts[3].startswith("**0.443.0** (era 0.441.2)")
    assert _errors(watcher) == []


async def test_a_changed_news_page_is_said_once_and_stops_no_other_source(watcher):
    _all_sources(watcher)
    await watcher.sources.coro(watcher)
    _all_sources(watcher, sha="b")
    watcher.pages[game_sources.NEWS_URL] = "<html>a new design</html>"
    for _ in range(7):
        await watcher.sources.coro(watcher)
    assert watcher.send.await_count == 2  # the commits of the two repositories
    assert _errors(watcher) == [
        "Game watcher: news failing: ValueError: no news on the page"
    ]

    # It works again, so the next failure is a new one.
    _all_sources(watcher, sha="b")
    await watcher.sources.coro(watcher)
    assert watcher.streaks["news"].count == 0
    state = json.loads(watcher.sources_state.path.read_text())
    assert state["news"] == ["old"]
