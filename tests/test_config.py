import os

import pytest
from pydantic import ValidationError

from telegram_mcp.config import Config, Profile, load_config, private_directory
from telegram_mcp.errors import TelegramError
from telegram_mcp.models import Message


def test_policy_is_deny_by_default_and_actions_are_separate():
    profile = Profile(id="personal", mode="user", read_chats=["-1001"], send_chats=["2"])
    profile.require("-1001", "read")
    profile.require("2", "send")
    for chat, action in [("2", "read"), ("-1001", "send"), ("2", "manage")]:
        with pytest.raises(TelegramError, match="PERMISSION_DENIED"):
            profile.require(chat, action)


def test_read_all_does_not_enable_sending():
    profile = Profile(id="personal", mode="user", read_chats=["*"])
    profile.require("9007199254740993", "read")
    with pytest.raises(TelegramError):
        profile.require("9007199254740993", "send")


@pytest.mark.parametrize("value", ["name", "1.2", "", "1 OR 1", "@username"])
def test_policy_rejects_non_numeric_chat_ids(value):
    with pytest.raises(ValidationError):
        Profile(id="p", mode="user", read_chats=[value])


def test_config_rejects_duplicate_profiles_and_unknown_fields(tmp_path):
    p = {"id": "p", "mode": "user"}
    with pytest.raises(ValidationError):
        Config(state_dir=tmp_path, profiles=[p, p])
    with pytest.raises(ValidationError):
        Profile(id="p", mode="bot", token="secret")


def test_secrets_are_loaded_only_from_environment(monkeypatch):
    profile = Profile(id="p", mode="bot", bot_token_env="TEST_BOT_TOKEN")
    with pytest.raises(TelegramError, match="CONFIG_REQUIRED"):
        profile.secret("bot_token")
    monkeypatch.setenv("TEST_BOT_TOKEN", "sensitive")
    assert profile.secret("bot_token") == "sensitive"
    assert "sensitive" not in repr(profile)


def test_load_config_resolves_relative_state_to_config_directory(tmp_path):
    config_file = tmp_path / "config.toml"
    config_file.write_text('state_dir="state"\n[[profiles]]\nid="p"\nmode="user"\n')
    config = load_config(config_file)
    assert config.state_dir == tmp_path / "state"


def test_private_directory_rejects_symlink_and_open_permissions(tmp_path):
    target = tmp_path / "target"
    private_directory(target)
    assert target.stat().st_mode & 0o777 == 0o700
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(TelegramError):
        private_directory(link)
    os.chmod(target, 0o755)
    with pytest.raises(TelegramError):
        private_directory(target)


def test_message_keeps_large_ids_as_strings():
    message = Message(profile_id="p", mode="user", chat_id="9007199254740993",
                      message_id="9007199254740995", text="hello")
    assert message.model_dump()["message_id"] == "9007199254740995"
