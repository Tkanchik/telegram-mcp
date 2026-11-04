import asyncio
import json

import httpx
import pytest

from telegram_mcp.adapters.bot import BotAdapter
from telegram_mcp.adapters.tdlib import TDAdapter
from telegram_mcp.config import Config, Profile
from telegram_mcp.errors import TelegramError


class TD:
    def __init__(self, replies):
        self.replies = replies
        self.queries = []
        self.on_update = None

    async def request(self, query):
        self.queries.append(query)
        if query["@type"] == "getAuthorizationState":
            return {"@type": "authorizationStateReady"}
        return self.replies[query["@type"]]

    async def close(self):
        pass


def message(message_id=42, text="hello"):
    return {"@type": "message", "id": message_id, "chat_id": -1001, "date": 1700000000,
            "sender_id": {"@type": "messageSenderUser", "user_id": 7},
            "content": {"@type": "messageText", "text": {"text": text}}}


async def test_tdlib_history_and_search_use_current_schema(tmp_path):
    td = TD({"getChatHistory": {"messages": [message()]},
             "searchChatMessages": {"messages": [message()], "next_from_message_id": 42}})
    adapter = TDAdapter(Config(state_dir=tmp_path), Profile(id="p", mode="user"), td)
    page = await adapter.messages("-1001", 10, None)
    assert page.items[0]["chat_id"] == "-1001"
    assert page.items[0]["message_id"] == "42"
    assert page.items[0]["timestamp"] == "2023-11-14T22:13:20Z"
    await adapter.search("hello", "-1001", 10, None)
    assert td.queries[-1]["topic_id"] is None
    assert td.queries[-1]["from_message_id"] == 0


async def test_tdlib_pending_send_waits_for_final_message(tmp_path):
    pending = {**message(-5), "sending_state": {"@type": "messageSendingStatePending"}}
    td = TD({"sendMessage": pending})
    adapter = TDAdapter(Config(state_dir=tmp_path), Profile(id="p", mode="user"), td)
    sending = asyncio.create_task(adapter.send_text("-1001", "hello", "41"))
    async with asyncio.timeout(1):
        while not any(q["@type"] == "sendMessage" for q in td.queries):
            await asyncio.sleep(0)
    adapter.handle_update({"@type": "updateMessageSendSucceeded", "old_message_id": -5,
                           "message": message(99)})
    result = await sending
    assert result.message_id == "99"
    assert result.delivery == "sent"
    query = next(q for q in td.queries if q["@type"] == "sendMessage")
    assert query["reply_to"]["message_id"] == 41
    assert query["options"]["paid_message_star_count"] == 0


async def test_tdlib_unauthed_never_prompts_in_mcp(tmp_path):
    class Unauthorized(TD):
        async def request(self, query):
            return {"@type": "authorizationStateWaitPhoneNumber"}
    adapter = TDAdapter(Config(state_dir=tmp_path), Profile(id="p", mode="user"), Unauthorized({}))
    with pytest.raises(TelegramError, match="AUTH_REQUIRED"):
        await adapter.chat("1")


async def test_history_refills_anchor_only_page_before_continuing(tmp_path):
    class Loading(TD):
        def __init__(self):
            super().__init__({})
            self.pages = iter([[message(42)], [message(42)], [message(42), message(41)]])
        async def request(self, query):
            if query["@type"] == "getAuthorizationState":
                return {"@type": "authorizationStateReady"}
            return {"messages": next(self.pages)}
    from telegram_mcp.adapters.common import encode_cursor
    adapter = TDAdapter(Config(state_dir=tmp_path), Profile(id="p", mode="user"), Loading())
    page = await adapter.messages("-1001", 10, encode_cursor(["p", "history", "-1001"], 42))
    assert [m["message_id"] for m in page.items] == ["41"]


async def test_history_does_not_claim_exhaustion_on_ambiguous_empty_page(tmp_path):
    from telegram_mcp.adapters.common import encode_cursor
    td = TD({"getChatHistory": {"messages": [message(42)]}})
    adapter = TDAdapter(Config(state_dir=tmp_path), Profile(id="p", mode="user"), td)
    cursor = encode_cursor(["p", "history", "-1001"], 42)
    page = await adapter.messages("-1001", 10, cursor)
    assert page.incomplete is True
    assert page.next_cursor == cursor
    assert page.warnings


async def test_bot_reply_uses_reply_parameters_and_normalizes(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-token")
    requests = []
    async def handler(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": {
            "message_id": 8, "chat": {"id": -1001, "type": "supergroup"},
            "text": "hello", "date": 1700000000}})
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    adapter = BotAdapter(Profile(id="b", mode="bot"), client=client)
    result = await adapter.send_text("-1001", "hello", "7")
    assert result.message_id == "8"
    assert requests[0]["reply_parameters"] == {"message_id": 7, "allow_sending_without_reply": False}
    await adapter.close()


async def test_bot_network_errors_do_not_leak_token(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake-secret-token")
    async def handler(request):
        raise httpx.ConnectError(str(request.url), request=request)
    adapter = BotAdapter(Profile(id="b", mode="bot"),
                         client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with pytest.raises(TelegramError) as error:
        await adapter.chat("1")
    assert error.value.code == "NETWORK_ERROR"
    assert "fake-secret" not in str(error.value)
    await adapter.close()


async def test_bot_rate_limit_returns_retry_after(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake")
    adapter = BotAdapter(Profile(id="b", mode="bot"), client=httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(429, json={
            "ok": False, "error_code": 429, "description": "secret",
            "parameters": {"retry_after": 15}}))))
    with pytest.raises(TelegramError) as error:
        await adapter.chat("1")
    assert error.value.retry_after == 15
    await adapter.close()
