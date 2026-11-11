import pytest

from telegram_mcp.cli import main
from telegram_mcp.errors import TelegramError
from telegram_mcp.store import Store


def test_corrupt_database_error_is_sanitized_and_releases_lock(tmp_path):
    (tmp_path / "state.sqlite").write_bytes(b"private-invalid-content")
    with pytest.raises(TelegramError, match="STATE_ERROR") as failure:
        Store(tmp_path)
    assert "private-invalid-content" not in str(failure.value)
    (tmp_path / "state.sqlite").unlink()
    replacement = Store(tmp_path)
    replacement.close()


def test_cli_corrupt_database_returns_short_error_without_traceback(tmp_path, capsys):
    cfg = tmp_path / "config.toml"
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    (state / "state.sqlite").write_bytes(b"private-invalid-content")
    cfg.write_text('state_dir="state"\n[[profiles]]\nid="p"\nmode="user"\n')
    assert main(["--config", str(cfg), "status", "--profile", "p"]) == 1
    out = capsys.readouterr()
    assert "STATE_ERROR" in out.err and "Traceback" not in out.err
