import asyncio

import anyio
import pytest

from telegram_mcp.config import Config, Profile
from telegram_mcp.errors import TelegramError
from telegram_mcp.models import Chat, Message, Page
from telegram_mcp.service import Service
from telegram_mcp.store import Store


class Adapter:
    def __init__(self):
        self.sends = []
        self.reads = []
        self.fail_send = False

    async def chat(self, chat_id):
        self.reads.append(chat_id)
        return Chat(profile_id="p", mode="user", chat_id=chat_id, title="Test", type="private")

    async def messages(self, chat_id, limit, cursor):
        self.reads.append(chat_id)
        return Page(items=[])

    async def search(self, query, chat_id, limit, cursor):
        self.reads.append(chat_id)
        return Page(items=[{"chat_id": chat_id, "text": query}])

    async def send_text(self, chat_id, text, reply_to):
        self.sends.append((chat_id, text, reply_to))
        await asyncio.sleep(0.01)
        if self.fail_send:
            raise TelegramError("NETWORK_ERROR", "Unknown outcome")
        return Message(profile_id="p", mode="user", chat_id=chat_id, message_id="42",
                       text=text, delivery="sent")

    async def close(self):
        pass


@pytest.fixture
def service(tmp_path):
    adapter = Adapter()
    config = Config(state_dir=tmp_path, profiles=[Profile(id="p", mode="user",
                     read_chats=["1", "2"], send_chats=["1"], manage_chats=["1"])])
    svc = Service(config, adapters={"p": adapter})
    yield svc, adapter
    svc.store.close()


async def test_denied_read_never_reaches_adapter(service):
    svc, adapter = service
    with pytest.raises(TelegramError, match="PERMISSION_DENIED"):
        await svc.messages("p", "3", 10, None)
    assert adapter.reads == []


async def test_global_search_only_calls_allowed_chats(service):
    svc, adapter = service
    result = await svc.search("p", "hello", None, 10, None)
    assert adapter.reads == ["1", "2"]
    assert [m["chat_id"] for m in result.items] == ["1", "2"]


async def test_preview_is_immutable_and_commit_is_idempotent_after_expiry(service):
    svc, adapter = service
    preview = await svc.preview("p", "1", "send", "hello", None)
    first = await svc.commit(preview["preview_id"], "key1")
    svc.store.db.execute("UPDATE previews SET expires=0")
    second = await svc.commit(preview["preview_id"], "key1")
    assert first == second
    assert adapter.sends == [("1", "hello", None)]
    assert "hello" not in svc.store.db.execute("SELECT receipt FROM operations").fetchone()[0]


async def test_one_preview_cannot_be_sent_twice_with_different_keys(service):
    svc, adapter = service
    preview = await svc.preview("p", "1", "send", "hello", None)
    await svc.commit(preview["preview_id"], "key1")
    with pytest.raises(TelegramError, match="PREVIEW_USED"):
        await svc.commit(preview["preview_id"], "key2")
    assert len(adapter.sends) == 1


async def test_key_cannot_be_reused_for_different_preview(service):
    svc, _ = service
    a = await svc.preview("p", "1", "send", "hello", None)
    b = await svc.preview("p", "1", "send", "different", None)
    await svc.commit(a["preview_id"], "key")
    with pytest.raises(TelegramError, match="IDEMPOTENCY_CONFLICT"):
        await svc.commit(b["preview_id"], "key")


async def test_concurrent_commit_reserves_before_network_call(service):
    svc, adapter = service
    p = await svc.preview("p", "1", "send", "hello", None)
    results = await asyncio.gather(svc.commit(p["preview_id"], "same"),
                                   svc.commit(p["preview_id"], "same"), return_exceptions=True)
    assert len(adapter.sends) == 1
    assert any(isinstance(r, TelegramError) and r.code == "OUTCOME_UNKNOWN" for r in results)


async def test_uncertain_send_stays_reserved_after_restart(service):
    svc, adapter = service
    adapter.fail_send = True
    p = await svc.preview("p", "1", "send", "hello", None)
    with pytest.raises(TelegramError):
        await svc.commit(p["preview_id"], "key")
    svc.store.close()
    svc.store = Store(svc.config.state_dir)
    with pytest.raises(TelegramError, match="OUTCOME_UNKNOWN"):
        await svc.commit(p["preview_id"], "key")
    assert len(adapter.sends) == 1


async def test_expired_preview_is_not_sent(service):
    svc, adapter = service
    p = await svc.preview("p", "1", "send", "hello", None)
    svc.store.db.execute("UPDATE previews SET expires=0")
    with pytest.raises(TelegramError, match="PREVIEW_EXPIRED"):
        await svc.commit(p["preview_id"], "key")
    assert adapter.sends == []


async def test_policy_is_rechecked_at_commit(service):
    svc, adapter = service
    p = await svc.preview("p", "1", "send", "hello", None)
    svc.profiles["p"] = Profile(id="p", mode="user")
    with pytest.raises(TelegramError, match="PERMISSION_DENIED"):
        await svc.commit(p["preview_id"], "key")
    assert adapter.sends == []


async def test_disallowed_events_are_never_stored_or_returned(service):
    svc, _ = service
    for chat in ["1", "3"]:
        svc.on_message(Message(profile_id="p", mode="user", chat_id=chat, message_id="42", text="hello"))
    events = svc.store.events("p", 0, 100)
    assert [e["chat_id"] for e in events] == ["1"]
    svc.profiles["p"] = Profile(id="p", mode="user", read_chats=["2"])
    result = await svc.updates("p", None, 10)
    assert result["items"] == []


def test_store_prevents_two_process_owners(tmp_path):
    store = Store(tmp_path)
    with pytest.raises(TelegramError, match="STATE_BUSY"):
        Store(tmp_path)
    store.close()


async def test_cancelled_service_close_keeps_lock_until_adapter_finishes(tmp_path):
    released = asyncio.Event()
    class Closing(Adapter):
        async def close(self):
            await released.wait()
    svc = Service(Config(state_dir=tmp_path), adapters={"p": Closing()})
    closing = asyncio.create_task(svc.close())
    await asyncio.sleep(0)
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    with pytest.raises(TelegramError, match="STATE_BUSY"):
        Store(tmp_path)
    released.set()
    await svc.close()
    store = Store(tmp_path)
    store.close()


async def test_confirmed_bot_edits_and_deletes_reconcile_index(tmp_path):
    class Bot(Adapter):
        async def chat(self, chat_id):
            return Chat(profile_id="p", mode="bot", chat_id=chat_id, title="Test", type="private")
        async def edit(self, chat_id, message_id, text):
            return Message(profile_id="p", mode="bot", chat_id=chat_id, message_id=message_id, text=text)
        async def delete(self, chat_id, message_id):
            return {"profile_id": "p", "mode": "bot", "chat_id": chat_id, "message_id": message_id, "deleted": True}
    svc = Service(Config(state_dir=tmp_path, profiles=[Profile(id="p", mode="bot",
                  read_chats=["1"], manage_chats=["1"])]), adapters={"p": Bot()})
    try:
        svc.on_message(Message(profile_id="p", mode="bot", chat_id="1", message_id="42", text="original"))
        edit = await svc.preview("p", "1", "edit", "updated", "42")
        await svc.commit(edit["preview_id"], "edit-key")
        assert (await svc.message("p", "1", "42"))["text"] == "updated"
        delete = await svc.preview("p", "1", "delete", None, "42")
        await svc.commit(delete["preview_id"], "delete-key")
        with pytest.raises(TelegramError, match="NOT_FOUND"):
            await svc.message("p", "1", "42")
        assert (await svc.search("p", "updated", None, 10, None)).items == []
        assert svc.store.events("p", 0, 10)[0]["message"]["text"] == "original"
    finally:
        await svc.close()


async def test_service_cleanup_completes_inside_cancelled_anyio_scope(tmp_path):
    closed = []
    class Closing(Adapter):
        async def close(self):
            await asyncio.sleep(0.01)
            closed.append(True)
    svc = Service(Config(state_dir=tmp_path), adapters={"p": Closing()})
    with anyio.CancelScope() as scope:
        scope.cancel()
        await svc.close()
    assert closed == [True]
    replacement = Store(tmp_path)
    replacement.close()
