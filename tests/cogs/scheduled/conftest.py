"""Fixtures for the Scheduled cog's tests."""

from unittest.mock import AsyncMock

import pytest

from cogs.scheduled import Scheduled
from tests.cogs.scheduled.helpers import _make_poliswag


@pytest.fixture(autouse=True)
def _no_real_side_effects(monkeypatch, tmp_path, images_as_is):
    """Ticks here must not touch the live heartbeat or the CDN."""
    from modules.config import Config

    monkeypatch.setattr(Config, "HEARTBEAT_FILE", str(tmp_path / "heartbeat"))

    monkeypatch.setattr(
        "modules.shiny_availability.ShinyAvailability.tick", AsyncMock()
    )


@pytest.fixture
def cog():
    return Scheduled(_make_poliswag())
