import pytest

from telegram_mcp.config import Config, Profile
from telegram_mcp.errors import TelegramError
from telegram_mcp.models import Chat, Message
from telegram_mcp.service import Service


class Adapter:
    def __init__(self):
        self.sends = 0

    async def chat(self, chat_id):
        return Chat(profile_id="p", mode="user", chat_id=chat_id, title="Fixture", type="private")

    async def send_text(self, chat_id, text, reply_to):
        self.sends += 1
        return Message(profile_id="p", mode="user", chat_id=chat_id, message_id="42", delivery="sent")

    async def close(self):
        pass


def create(tmp_path):
    adapter = Adapter()
    config = Config(state_dir=tmp_path, profiles=[Profile(id="p", mode="user", read_chats=["1"], send_chats=["1"])])
    return Service(config, adapters={"p": adapter}), adapter, config


async def test_draft_survives_restart_and_only_prepares_until_send_commit(tmp_path):
    svc, adapter, cfg = create(tmp_path)
    draft = await svc.draft_create("p", "1", "saved text", None, None)
    assert adapter.sends == 0
    await svc.close()
    svc = Service(cfg, adapters={"p": adapter})
    try:
        page = await svc.draft_list("p", 20, None)
        assert [d["draft_id"] for d in page.items] == [draft["draft_id"]]
        preview = await svc.draft_commit("p", draft["draft_id"])
        assert preview["text"] == "saved text"
        assert preview == await svc.draft_commit("p", draft["draft_id"])
        assert adapter.sends == 0
        await svc.commit(preview["preview_id"], "draft-send")
        with pytest.raises(TelegramError, match="PREVIEW_USED"):
            await svc.draft_commit("p", draft["draft_id"])
        assert adapter.sends == 1
        await svc.draft_delete("p", draft["draft_id"])
        assert (await svc.draft_list("p", 20, None)).items == []
    finally:
        await svc.close()


async def test_draft_permissions_rechecked_and_hidden_after_revocation(tmp_path):
    svc, _, _ = create(tmp_path)
    try:
        draft = await svc.draft_create("p", "1", "draft", None, None)
        svc.profiles["p"] = Profile(id="p", mode="user")
        assert (await svc.draft_list("p", 20, None)).items == []
        with pytest.raises(TelegramError, match="PERMISSION_DENIED"):
            await svc.draft_commit("p", draft["draft_id"])
        with pytest.raises(TelegramError, match="NOT_FOUND"):
            await svc.draft_commit("other", draft["draft_id"])
    finally:
        await svc.close()


async def test_watch_requires_ack_and_survives_restart(tmp_path):
    svc, adapter, cfg = create(tmp_path)
    watch = await svc.watch_create("p", "1", ["message"])
    svc.on_message(Message(profile_id="p", mode="user", chat_id="1", message_id="41", text="one"))
    first = await svc.watch_poll("p", watch["watch_id"], 20)
    assert len(first["items"]) == 1
    assert first == await svc.watch_poll("p", watch["watch_id"], 20)
    await svc.close()
    svc = Service(cfg, adapters={"p": adapter})
    try:
        assert (await svc.watch_poll("p", watch["watch_id"], 20))["items"] == first["items"]
        with pytest.raises(TelegramError, match="INVALID_CURSOR"):
            await svc.watch_ack("p", watch["watch_id"], first["last_event_id"] + 100)
        await svc.watch_ack("p", watch["watch_id"], first["last_event_id"])
        assert (await svc.watch_poll("p", watch["watch_id"], 20))["items"] == []
        svc.on_message(Message(profile_id="p", mode="user", chat_id="1", message_id="42", text="two"))
        second = await svc.watch_poll("p", watch["watch_id"], 20)
        assert second["items"][0]["message"]["text"] == "two"
        await svc.watch_delete("p", watch["watch_id"])
        assert (await svc.watch_list("p"))["items"] == []
    finally:
        await svc.close()


async def test_watch_filters_types_and_denies_revoked_profile(tmp_path):
    svc, _, _ = create(tmp_path)
    try:
        with pytest.raises(TelegramError, match="PERMISSION_DENIED"):
            await svc.watch_create("p", "2", ["message"])
        watch = await svc.watch_create("p", "1", ["message"])
        msg = Message(profile_id="p", mode="user", chat_id="1", message_id="1", text="edit")
        svc.on_message(msg, kind="edited_message")
        assert (await svc.watch_poll("p", watch["watch_id"], 20))["items"] == []
        svc.profiles["p"] = Profile(id="p", mode="user")
        assert (await svc.watch_list("p"))["items"] == []
        with pytest.raises(TelegramError, match="PERMISSION_DENIED"):
            await svc.watch_poll("p", watch["watch_id"], 20)
    finally:
        await svc.close()


async def test_personal_watch_opens_chat_on_create_and_restart_without_marking_read(tmp_path):
    from telegram_mcp.adapters.tdlib import TDAdapter

    class TD:
        def __init__(self):
            self.queries = []

        async def request(self, query):
            self.queries.append(query)
            return {"@type": "authorizationStateReady"} if query["@type"] == "getAuthorizationState" else {"@type": "ok"}

        async def close(self):
            pass

    svc, _, cfg = create(tmp_path)
    td = TD()
    svc.adapters["p"] = TDAdapter(cfg, cfg.profiles[0], td)
    watch = await svc.watch_create("p", "1", ["message"])
    assert {"@type": "openChat", "chat_id": 1} in td.queries
    await svc.close()
    td = TD()
    svc = Service(cfg, adapters={"p": TDAdapter(cfg, cfg.profiles[0], td)})
    try:
        await svc.start_workflows()
        assert {"@type": "openChat", "chat_id": 1} in td.queries
        await svc.watch_delete("p", watch["watch_id"])
        assert {"@type": "closeChat", "chat_id": 1} in td.queries
        assert not any(q["@type"] in {"viewMessages", "openMessageContent"} for q in td.queries)
    finally:
        await svc.close()


async def test_concurrent_last_watch_delete_and_new_watch_create_keep_chat_open(tmp_path):
    import asyncio

    from telegram_mcp.adapters.tdlib import TDAdapter

    closing, release = asyncio.Event(), asyncio.Event()

    class TD:
        opened = False

        async def request(self, query):
            if query["@type"] == "getAuthorizationState":
                return {"@type": "authorizationStateReady"}
            if query["@type"] == "openChat":
                self.opened = True
            if query["@type"] == "closeChat":
                closing.set()
                await release.wait()
                self.opened = False
            return {"@type": "ok"}

        async def close(self):
            pass

    svc, _, cfg = create(tmp_path)
    td = TD()
    svc.adapters["p"] = TDAdapter(cfg, cfg.profiles[0], td)
    try:
        watch = await svc.watch_create("p", "1", ["message"])
        deletion = asyncio.create_task(svc.watch_delete("p", watch["watch_id"]))
        await asyncio.wait_for(closing.wait(), 1)
        creation = asyncio.create_task(svc.watch_create("p", "1", ["message"]))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(deletion, creation)
        assert td.opened
        assert len((await svc.watch_list("p"))["items"]) == 1
    finally:
        release.set()
        await svc.close()


async def test_failed_startup_watch_open_is_retried_on_poll(tmp_path):
    from telegram_mcp.adapters.tdlib import TDAdapter

    svc, _adapter, cfg = create(tmp_path)
    watch = await svc.watch_create("p", "1", ["message"])
    await svc.close()

    class TD:
        opens = 0

        async def request(self, query):
            if query["@type"] == "getAuthorizationState":
                return {"@type": "authorizationStateReady"}
            if query["@type"] == "openChat":
                self.opens += 1
                if self.opens == 1:
                    raise TelegramError("NETWORK_ERROR", "Synthetic open failure")
            return {"@type": "ok"}

        async def close(self):
            pass

    td = TD()
    svc = Service(cfg, adapters={"p": TDAdapter(cfg, cfg.profiles[0], td)})
    try:
        await svc.start_workflows()
        await svc.watch_poll("p", watch["watch_id"], 20)
        assert td.opens == 2
    finally:
        await svc.close()
