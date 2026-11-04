import json
import os

import pytest

from telegram_mcp.config import load_config
from telegram_mcp.credentials import load_credentials, setup_credentials
from telegram_mcp.errors import TelegramError


def test_relative_tdlib_path_is_relative_to_config(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('state_dir="state"\ntdlib_path="native/libtdjson.so"\n')
    assert load_config(path).tdlib_path == str(tmp_path / "native/libtdjson.so")


def test_setup_stores_credentials_privately_and_preserves_database_key(tmp_path, monkeypatch):
    from telegram_mcp.config import Config, Profile
    profile = Profile(id="p", mode="user")
    config = Config(state_dir=tmp_path, profiles=[profile])
    answers = iter(["12345", "fake-api-hash"])
    setup_credentials(config, profile, lambda *args, **kw: next(answers))
    path = tmp_path / "credentials.json"
    saved = json.loads(path.read_text())
    assert path.stat().st_mode & 0o777 == 0o600
    assert len(saved[profile.database_key_env]) >= 40
    setup_credentials(config, profile, lambda *args, **kw: pytest.fail("must not prompt again"))
    assert json.loads(path.read_text())[profile.database_key_env] == saved[profile.database_key_env]
    load_credentials(config)
    assert os.environ[profile.api_hash_env] == "fake-api-hash"
    for key in saved:
        monkeypatch.delenv(key, raising=False)


def test_credentials_reject_open_permissions_and_symlink(tmp_path):
    from telegram_mcp.config import Config
    path = tmp_path / "credentials.json"
    path.write_text('{}')
    path.chmod(0o644)
    with pytest.raises(TelegramError, match="CREDENTIALS_UNSAFE"):
        load_credentials(Config(state_dir=tmp_path))
    path.unlink()
    target = tmp_path / "elsewhere"
    target.write_text('{}')
    target.chmod(0o600)
    path.symlink_to(target)
    with pytest.raises(TelegramError, match="CREDENTIALS_UNSAFE"):
        load_credentials(Config(state_dir=tmp_path))


def test_setup_strips_pasted_whitespace_and_only_hides_hash(tmp_path, monkeypatch):
    from telegram_mcp.config import Config, Profile
    for name in ["TELEGRAM_API_ID", "TELEGRAM_API_HASH"]:
        monkeypatch.delenv(name, raising=False)
    calls = []
    answers = iter(["  12345\n", "  fake-hash\n"])
    def ask(label, secret=False):
        calls.append((label, secret))
        return next(answers)
    setup_credentials(Config(state_dir=tmp_path), Profile(id="p", mode="user"), ask)
    saved = json.loads((tmp_path / "credentials.json").read_text())
    assert saved["TELEGRAM_API_ID"] == "12345"
    assert saved["TELEGRAM_API_HASH"] == "fake-hash"
    assert [secret for _, secret in calls] == [False, True]


def test_setup_retries_invalid_api_id_without_printing_it(tmp_path, monkeypatch, capsys):
    from telegram_mcp.config import Config, Profile
    for name in ["TELEGRAM_API_ID", "TELEGRAM_API_HASH"]:
        monkeypatch.delenv(name, raising=False)
    answers = iter(["mistaken-hash-value", "", "0", "12345", "fake-hash"])
    setup_credentials(Config(state_dir=tmp_path), Profile(id="p", mode="user"),
                      lambda *args, **kw: next(answers))
    assert json.loads((tmp_path / "credentials.json").read_text())["TELEGRAM_API_ID"] == "12345"
    output = capsys.readouterr()
    assert "mistaken-hash-value" not in output.out + output.err
    assert "api_id" in output.err


def test_invalid_environment_id_explains_how_to_correct_it(tmp_path, monkeypatch):
    from telegram_mcp.config import Config, Profile
    monkeypatch.setenv("TELEGRAM_API_ID", "mistaken-hash-value")
    with pytest.raises(TelegramError, match="unset") as error:
        setup_credentials(Config(state_dir=tmp_path), Profile(id="p", mode="user"),
                          lambda *args, **kw: pytest.fail("must not prompt with invalid environment"))
    assert "mistaken-hash-value" not in str(error.value)
