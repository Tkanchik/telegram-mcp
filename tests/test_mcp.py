import json
import os
from pathlib import Path

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from telegram_mcp.config import Config, Profile
from telegram_mcp.server import build_server
from telegram_mcp.service import Service


async def test_mcp_lists_tools_resources_and_handles_denied_read(tmp_path):
    service = Service(Config(state_dir=tmp_path, profiles=[Profile(id="p", mode="user")]))
    async with Client(build_server(service)) as client:
        tools = await client.list_tools()
        names = {t.name for t in tools.tools}
        assert {"telegram_profiles_list", "telegram_messages_search", "telegram_send_preview",
                "telegram_send_commit", "telegram_updates_poll"} <= names
        assert all(t.input_schema for t in tools.tools)
        result = await client.call_tool("telegram_profiles_list", {})
        assert result.structured_content["profiles"][0]["profile_id"] == "p"
        denied = await client.call_tool("telegram_messages_list", {"params": {"profile_id": "p", "chat_id": "1"}})
        assert denied.is_error
        assert "PERMISSION_DENIED" in denied.content[0].text
        resource = await client.read_resource("telegram://profiles")
        assert "p" in resource.contents[0].text
        prompts = await client.list_prompts()
        assert "telegram_prepare_reply" in {p.name for p in prompts.prompts}


@pytest.mark.parametrize("params", [
    {"profile_id": "p", "chat_id": "1", "limit": 0},
    {"profile_id": "p", "chat_id": "@someone"},
    {"profile_id": "p", "chat_id": "1", "unknown": "secret"},
])
async def test_mcp_validates_inputs_without_adapter_start(tmp_path, params):
    service = Service(Config(state_dir=tmp_path, profiles=[Profile(id="p", mode="user")]))
    async with Client(build_server(service)) as client:
        result = await client.call_tool("telegram_messages_list", {"params": params})
        assert result.is_error
        assert not service.adapters


async def test_mcp_validation_error_does_not_echo_invalid_arguments(tmp_path):
    service = Service(Config(state_dir=tmp_path, profiles=[Profile(id="p", mode="user")]))
    async with Client(build_server(service)) as client:
        result = await client.call_tool("telegram_messages_list", {"params": {
            "profile_id": "p", "chat_id": "1", "unknown": "synthetic-secret-to-hide"}})
        assert result.is_error
        assert "synthetic-secret-to-hide" not in str(result)


async def test_mcp_preview_commit_round_trip_does_not_duplicate(tmp_path):
    from telegram_mcp.models import Chat, Message
    class Adapter:
        def __init__(self):
            self.sends = 0
        async def chat(self, chat_id):
            return Chat(profile_id="p", mode="user", chat_id=chat_id, title="Synthetic", type="private")
        async def send_text(self, chat_id, text, reply_to):
            self.sends += 1
            return Message(profile_id="p", mode="user", chat_id=chat_id, message_id="42", text=text, delivery="sent")
        async def close(self):
            pass
    adapter = Adapter()
    service = Service(Config(state_dir=tmp_path, profiles=[Profile(id="p", mode="user", send_chats=["1"])]),
                      adapters={"p": adapter})
    async with Client(build_server(service)) as client:
        preview = await client.call_tool("telegram_send_preview", {"params": {
            "profile_id": "p", "chat_id": "1", "text": "synthetic message"}})
        assert not preview.is_error
        params = {"params": {"preview_id": preview.structured_content["preview_id"], "idempotency_key": "wire-key"}}
        first = await client.call_tool("telegram_send_commit", params)
        second = await client.call_tool("telegram_send_commit", params)
        assert first.structured_content == second.structured_content
        assert first.structured_content["message_id"] == "42"
        assert adapter.sends == 1


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_actual_stdio_subprocess_supports_modern_and_legacy_clients(tmp_path, mode):
    config = tmp_path / "config.toml"
    config.write_text('state_dir="state"\n[[profiles]]\nid="personal"\nmode="user"\n')
    root = Path(__file__).resolve().parents[1]
    import sys
    parameters = StdioServerParameters(command=sys.executable,
        args=["-m", "telegram_mcp", "--config", str(config), "serve"],
        env={**os.environ, "PYTHONPATH": str(root / "src")})
    async with Client(parameters, mode=mode) as client:
        result = await client.call_tool("telegram_profiles_list", {})
        assert not result.is_error
        assert result.structured_content["profiles"][0]["profile_id"] == "personal"


def test_doctor_does_not_print_secrets(tmp_path, monkeypatch, capsys):
    from telegram_mcp.cli import main
    path = tmp_path / "config.toml"
    path.write_text('state_dir="state"\n[[profiles]]\nid="b"\nmode="bot"\n')
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "not-to-be-printed")
    assert main(["--config", str(path), "doctor"]) == 0
    output = capsys.readouterr()
    assert "not-to-be-printed" not in output.out + output.err
    assert json.loads(output.out)["profiles"][0]["credentials_present"] is True


def test_doctor_does_not_report_nonexistent_library_as_detected(tmp_path, capsys):
    from telegram_mcp.cli import main
    path = tmp_path / "config.toml"
    path.write_text('state_dir="state"\ntdlib_path="missing.so"\n')
    assert main(["--config", str(path), "doctor"]) == 0
    assert json.loads(capsys.readouterr().out)["tdlib_detected"] is False
