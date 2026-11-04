import pytest
from mcp import Client

from telegram_mcp.adapters.tdlib import TDAdapter
from telegram_mcp.config import Config, Profile
from telegram_mcp.errors import TelegramError
from telegram_mcp.server import build_server
from telegram_mcp.service import Service


class ReadClient:
    def __init__(self):
        self.queries = []
        self.fail_view = False

    async def request(self, query):
        self.queries.append(query)
        kind = query["@type"]
        if kind == "getAuthorizationState":
            return {"@type": "authorizationStateReady"}
        if kind == "getChat":
            return {"id": 1, "title": "Test", "type": {"@type": "chatTypePrivate"}}
        if kind == "getMessage":
            return {"id": query["message_id"], "chat_id": query["chat_id"],
                    "content": {"@type": "messageText", "text": {"text": "hello"}}}
        if kind == "viewMessages":
            if self.fail_view:
                raise TelegramError("NETWORK_ERROR", "Synthetic timeout")
            return {"@type": "ok"}
        raise AssertionError(kind)

    async def close(self):
        pass


def make_service(tmp_path, *, read=True, mark=True, mode="user"):
    p = Profile(id="p", mode=mode, read_chats=["1"] if read else [],
                mark_read_chats=["1"] if mark else [])
    config = Config(state_dir=tmp_path, profiles=[p])
    client = ReadClient()
    adapter = TDAdapter(config, p, client)
    return Service(config, adapters={"p": adapter}), client


@pytest.mark.parametrize("read,mark", [(True, False), (False, True)])
async def test_read_mark_requires_both_scopes_before_telegram(tmp_path, read, mark):
    service, td = make_service(tmp_path, read=read, mark=mark)
    try:
        with pytest.raises(TelegramError, match="PERMISSION_DENIED"):
            await service.preview("p", "1", "mark_read", None, "42")
        assert td.queries == []
    finally:
        await service.close()


async def test_preview_has_no_effect_and_commit_marks_only_explicit_boundary(tmp_path):
    service, td = make_service(tmp_path)
    try:
        preview = await service.preview("p", "1", "mark_read", None, "42")
        assert preview["message_id"] == "42"
        assert not any(q["@type"] == "viewMessages" for q in td.queries)
        first = await service.commit(preview["preview_id"], "read-once")
        again = await service.commit(preview["preview_id"], "read-once")
        assert first == again
        assert first["read"] is True
        assert first["message_id"] == "42"
        views = [q for q in td.queries if q["@type"] == "viewMessages"]
        assert views == [{"@type": "viewMessages", "chat_id": 1, "message_ids": [42],
                          "source": None, "force_read": True}]
        assert not any(q["@type"] in {"getChatHistory", "openMessageContent", "sendMessage"} for q in td.queries)
    finally:
        await service.close()


@pytest.mark.parametrize("scope", ["read", "mark_read"])
async def test_commit_and_receipt_recheck_read_mark_permissions(tmp_path, scope):
    service, td = make_service(tmp_path)
    try:
        preview = await service.preview("p", "1", "mark_read", None, "42")
        service.profiles["p"] = Profile(id="p", mode="user", read_chats=[] if scope == "read" else ["1"],
                                        mark_read_chats=[] if scope == "mark_read" else ["1"])
        with pytest.raises(TelegramError, match="PERMISSION_DENIED"):
            await service.commit(preview["preview_id"], "key")
        assert not any(q["@type"] == "viewMessages" for q in td.queries)
        service.profiles["p"] = Profile(id="p", mode="user", read_chats=["1"], mark_read_chats=["1"])
        await service.commit(preview["preview_id"], "key")
        service.profiles["p"] = Profile(id="p", mode="user", read_chats=[] if scope == "read" else ["1"],
                                        mark_read_chats=[] if scope == "mark_read" else ["1"])
        with pytest.raises(TelegramError, match="PERMISSION_DENIED"):
            await service.commit(preview["preview_id"], "key")
        assert len([q for q in td.queries if q["@type"] == "viewMessages"]) == 1
    finally:
        await service.close()


async def test_failed_mark_does_not_retry_with_same_or_new_key(tmp_path):
    service, td = make_service(tmp_path)
    try:
        preview = await service.preview("p", "1", "mark_read", None, "42")
        td.fail_view = True
        with pytest.raises(TelegramError, match="NETWORK_ERROR"):
            await service.commit(preview["preview_id"], "key")
        with pytest.raises(TelegramError, match="OUTCOME_UNKNOWN"):
            await service.commit(preview["preview_id"], "key")
        with pytest.raises(TelegramError, match="PREVIEW_USED"):
            await service.commit(preview["preview_id"], "different")
        assert len([q for q in td.queries if q["@type"] == "viewMessages"]) == 1
    finally:
        await service.close()


@pytest.mark.parametrize("message_id,text", [(None, None), ("0", None), ("-1", None), ("42", "ignored")])
async def test_read_mark_rejects_missing_or_invalid_boundary_and_text(tmp_path, message_id, text):
    service, td = make_service(tmp_path)
    try:
        with pytest.raises(TelegramError, match="INVALID_INPUT"):
            await service.preview("p", "1", "mark_read", text, message_id)
        assert td.queries == []
    finally:
        await service.close()


async def test_bot_read_mark_is_explicitly_unsupported(tmp_path):
    service, td = make_service(tmp_path, mode="bot")
    try:
        with pytest.raises(TelegramError, match="UNSUPPORTED_BY_MODE"):
            await service.preview("p", "1", "mark_read", None, "42")
        assert td.queries == []
    finally:
        await service.close()


async def test_mcp_read_mark_is_preview_then_commit(tmp_path):
    service, td = make_service(tmp_path)
    async with Client(build_server(service)) as client:
        preview = await client.call_tool("telegram_read_mark", {"params": {
            "profile_id": "p", "chat_id": "1", "message_id": "42"}})
        assert not preview.is_error
        assert not any(q["@type"] == "viewMessages" for q in td.queries)
        result = await client.call_tool("telegram_send_commit", {"params": {
            "preview_id": preview.structured_content["preview_id"], "idempotency_key": "mcp-read"}})
        assert not result.is_error
        assert result.structured_content["read"] is True


async def test_reading_message_does_not_implicitly_mark_it(tmp_path):
    service, td = make_service(tmp_path)
    try:
        await service.message("p", "1", "42")
        assert not any(q["@type"] == "viewMessages" for q in td.queries)
    finally:
        await service.close()
