"""The bot-free owner DM used by host scripts."""

import io
import json

import pytest

from scripts import dm_owner


def test_env_reader_ignores_comments_and_strips_quotes(tmp_path):
    env = tmp_path / ".env"
    env.write_text("# MY_ID=0\nMY_ID = '42'\nDISCORD_API_KEY=\"a=b\"\nnoise\n")
    assert dm_owner.read_env(env) == {"MY_ID": "42", "DISCORD_API_KEY": "a=b"}


def test_embed_respects_discord_limits():
    body = dm_owner.embed("m" * 5000, "t" * 300)
    assert len(body["description"]) == 4096 and len(body["title"]) == 256
    assert "title" not in dm_owner.embed("m")


def test_post_authenticates_as_the_bot(mocker):
    urlopen = mocker.patch.object(dm_owner.urllib.request, "urlopen")
    urlopen.return_value.__enter__.return_value = io.BytesIO(b'{"id": "9"}')
    assert dm_owner.post("/x", "token", {"a": 1}) == {"id": "9"}
    request = urlopen.call_args.args[0]
    assert request.full_url == dm_owner.API + "/x"
    assert request.get_method() == "POST"
    assert request.get_header("Authorization") == "Bot token"
    assert request.get_header("User-agent") == dm_owner.USER_AGENT
    assert json.loads(request.data) == {"a": 1}
    assert urlopen.call_args.kwargs["timeout"] == 15


def test_main_opens_the_owner_dm_and_sends_the_embed(mocker, tmp_path):
    env = tmp_path / ".env"
    env.write_text("DISCORD_API_KEY=token\nMY_ID=42\n")
    mocker.patch.object(dm_owner, "ENV_FILE", env)
    mocker.patch.object(dm_owner.sys, "argv", ["dm_owner", "down", "Title"])
    post = mocker.patch.object(dm_owner, "post", return_value={"id": "c1"})
    dm_owner.main()
    assert post.call_args_list[0].args == (
        "/users/@me/channels",
        "token",
        {"recipient_id": "42"},
    )
    assert post.call_args_list[1].args == (
        "/channels/c1/messages",
        "token",
        {"embeds": [dm_owner.embed("down", "Title")]},
    )


@pytest.mark.parametrize("argv", [["dm_owner"], ["dm_owner", "a", "b", "c"]])
def test_main_rejects_a_wrong_argument_count(mocker, argv):
    mocker.patch.object(dm_owner.sys, "argv", argv)
    post = mocker.patch.object(dm_owner, "post")
    with pytest.raises(SystemExit, match="usage"):
        dm_owner.main()
    post.assert_not_called()
