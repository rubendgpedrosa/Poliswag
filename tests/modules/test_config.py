import importlib.util

import pytest

import modules.config
from modules.config import Config


class TestValidate:
    def test_passes_when_all_required_vars_are_set(self, mocker):
        mocker.patch.object(Config, "DISCORD_API_KEY", "token")
        mocker.patch.object(Config, "DB_HOST", "host")
        mocker.patch.object(Config, "DB_USER", "user")
        mocker.patch.object(Config, "DB_PASSWORD", "pw")
        mocker.patch.object(Config, "DB_POLISWAG", "poliswag")
        mocker.patch.object(Config, "DB_SCANNER_NAME", "scanner")

        Config.validate()  # must not raise

    def test_raises_with_every_missing_var_named(self, mocker):
        mocker.patch.object(Config, "DISCORD_API_KEY", None)
        mocker.patch.object(Config, "DB_HOST", "host")
        mocker.patch.object(Config, "DB_USER", "")
        mocker.patch.object(Config, "DB_PASSWORD", "pw")
        mocker.patch.object(Config, "DB_POLISWAG", "poliswag")
        mocker.patch.object(Config, "DB_SCANNER_NAME", "scanner")

        with pytest.raises(RuntimeError) as exc_info:
            Config.validate()

        message = str(exc_info.value)
        assert "DISCORD_API_KEY" in message
        assert "DB_USER" in message
        assert "DB_HOST" not in message


class TestParsing:
    @staticmethod
    def _load(monkeypatch, **env):
        """A second copy of the module, so the one in use is left alone."""
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        spec = importlib.util.spec_from_file_location(
            "config_copy", modules.config.__file__
        )
        copy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(copy)
        return copy.Config

    def test_admin_ids_are_stripped_and_blanks_dropped(self, monkeypatch):
        config = self._load(monkeypatch, ADMIN_USERS_IDS="1, 2,")
        assert config.ADMIN_USERS_IDS == ["1", "2"]

    def test_an_empty_number_is_the_default(self, monkeypatch):
        config = self._load(monkeypatch, MY_ID="", DB_PORT="", MOD_CHANNEL_ID=" ")
        assert (config.MY_ID, config.DB_PORT, config.MOD_CHANNEL_ID) == (0, 3306, 0)
