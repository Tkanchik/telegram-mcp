from mcp import Client

from telegram_mcp.config import Config, Profile
from telegram_mcp.models import Chat, Message
from telegram_mcp.server import build_server
from telegram_mcp.service import Service


class Adapter:
    def __init__(self):
        self.sent = []

    async def chat(self, chat_id):
        return Chat(profile_id="p", mode="user", chat_id=chat_id, title="Fixture", type="private")

    async def send_media(self, chat_id, items, reply_to=None, topic_id=None):
        self.sent.append(items)
        return [Message(profile_id="p", mode="user", chat_id=chat_id, message_id="42", delivery="sent")]

    async def close(self):
        pass

    async def thread(self, chat_id, message_id, limit, cursor):
        from telegram_mcp.models import Page
        assert message_id == "7"
        return Page(items=[])

    async def thread_target(self, chat_id):
        return chat_id


async def test_mcp_media_preview_commit_and_strict_validation(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    (src / "file.txt").write_text("fixture")
    adapter = Adapter()
    service = Service(Config(state_dir=tmp_path / "state", upload_roots=[src],
                             profiles=[Profile(id="p", mode="user", send_chats=["1"])]), adapters={"p": adapter})
    async with Client(build_server(service)) as client:
        names = {t.name for t in (await client.list_tools()).tools}
        assert "telegram_media_send" in names
        bad = await client.call_tool("telegram_media_send", {"params": {"profile_id": "p", "chat_id": "1",
                                      "attachments": [{"path": str(src/"file.txt"), "kind": "url"}]}})
        assert bad.is_error
        preview = await client.call_tool("telegram_media_send", {"params": {"profile_id": "p", "chat_id": "1",
                                          "attachments": [{"path": str(src/"file.txt"), "kind": "document"}]}})
        assert not preview.is_error
        assert adapter.sent == []
        assert "path" not in preview.structured_content["attachments"][0]
        receipt = await client.call_tool("telegram_send_commit", {"params": {
            "preview_id": preview.structured_content["preview_id"], "idempotency_key": "file"}})
        assert not receipt.is_error
        assert receipt.structured_content["message_id"] == "42"
        assert len(adapter.sent) == 1


async def test_mcp_workflows_and_navigation_registration(tmp_path):
    service = Service(Config(state_dir=tmp_path, profiles=[Profile(id="p", mode="user", read_chats=["1"], send_chats=["1"])]),
                      adapters={"p": Adapter()})
    async with Client(build_server(service)) as client:
        names = {tool.name for tool in (await client.list_tools()).tools}
        assert {"telegram_draft_create", "telegram_draft_list", "telegram_draft_commit", "telegram_watch_create",
                "telegram_watch_poll", "telegram_watch_ack", "telegram_reaction_set", "telegram_topics_list",
                "telegram_message_forward", "telegram_unread_list", "telegram_chat_resolve"} <= names
        result = await client.call_tool("telegram_draft_create", {"params": {
            "profile_id": "p", "chat_id": "1", "text": "draft"}})
        assert not result.is_error
        assert result.structured_content["status"] == "local"
        watch = await client.call_tool("telegram_watch_create", {"params": {"profile_id": "p", "chat_id": "1"}})
        assert not watch.is_error
        denied = await client.call_tool("telegram_reaction_set", {"params": {
            "profile_id": "p", "chat_id": "1", "message_id": "42", "emoji": "👍"}})
        assert denied.is_error and "PERMISSION_DENIED" in str(denied)
        thread = await client.call_tool("telegram_thread_get", {"params": {
            "profile_id": "p", "chat_id": "1", "message_id": "7"}})
        assert not thread.is_error
