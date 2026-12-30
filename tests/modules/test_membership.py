from unittest.mock import MagicMock

from modules.membership import is_member
from tests.fakes import guild_with


def test_a_cached_member_is_a_member():
    assert is_member(MagicMock(guilds=[guild_with(1, 2)]), 2) is True


def test_someone_not_in_any_guild_is_not():
    assert is_member(MagicMock(guilds=[guild_with(1, 2)]), 3) is False


def test_an_empty_member_cache_fails_open():
    assert is_member(MagicMock(guilds=[guild_with()]), 3) is True


def test_no_guilds_at_all_fails_open():
    assert is_member(MagicMock(guilds=[]), 3) is True
