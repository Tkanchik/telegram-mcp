import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from telegram_mcp.adapters.bot import BotAdapter
from telegram_mcp.adapters.tdlib import TDAdapter
from telegram_mcp.config import Config, Profile
from telegram_mcp.daemon import run_daemon
from telegram_mcp.errors import TelegramError
from telegram_mcp.models import Chat, Message, Page
from telegram_mcp.server import build_server
from telegram_mcp.service import Service


class TDClientMock:
    def __init__(self, replies=None):
        self.replies = replies or {}
        self.calls = []
        self.on_update = None

    async def request(self, query):
        self.calls.append(query)
        kind = query["@type"]
        if kind == "getAuthorizationState":
            return {"@type": "authorizationStateReady"}
        reply = self.replies.get(kind, {"@type": "ok"})
        return reply(query) if callable(reply) else reply

    async def close(self):
        pass


def make_td(tmp_path, replies=None):
    client = TDClientMock(replies)
    adapter = TDAdapter(Config(state_dir=tmp_path), Profile(id="p", mode="user"), client=client)
    adapter._ready = True
    return adapter, client


async def test_sent_by_mcp_marks_messages_across_history_and_events(tmp_path):
    class Adapter:
        async def chat(self, chat_id):
            return Chat(profile_id="p", mode="user", chat_id=chat_id, title="Dialog", type="private")

        async def send_text(self, chat_id, text, reply_to):
            return Message(profile_id="p", mode="user", chat_id=chat_id, message_id="101",
                           text=text, outgoing=True, delivery="sent")

        async def messages(self, chat_id, limit, cursor):
            return Page(items=[
                Message(profile_id="p", mode="user", chat_id=chat_id, message_id="100",
                        text="manual user msg", outgoing=True).model_dump(),
                Message(profile_id="p", mode="user", chat_id=chat_id, message_id="101",
                        text="ai reply", outgoing=True).model_dump(),
                Message(profile_id="p", mode="user", chat_id=chat_id, message_id="102",
                        text="peer msg", outgoing=False).model_dump(),
            ])

        async def message(self, chat_id, message_id):
            return Message(profile_id="p", mode="user", chat_id=chat_id, message_id=message_id,
                           text="ai reply", outgoing=True)

        async def search(self, query, chat_id, limit, cursor):
            return await self.messages(chat_id, limit, cursor)

        async def close(self):
            pass

    svc = Service(
        Config(state_dir=tmp_path, profiles=[Profile(id="p", mode="user", read_chats=["1"], send_chats=["1"])]),
        adapters={"p": Adapter()},
    )
    try:
        preview = await svc.preview("p", "1", "send", "ai reply", None)
        await svc.commit(preview["preview_id"], "k1")

        hist = await svc.messages("p", "1", 10, None)
        by_id = {m["message_id"]: m for m in hist.items}
        assert by_id["100"]["sent_by_mcp"] is False
        assert by_id["101"]["sent_by_mcp"] is True
        assert by_id["102"]["sent_by_mcp"] is False

        single = await svc.message("p", "1", "101")
        assert single["sent_by_mcp"] is True

        svc.on_message(Message(profile_id="p", mode="user", chat_id="1", message_id="101", text="ai reply", outgoing=True))
        upd = await svc.updates("p", None, 10)
        assert upd["items"][0]["message"]["sent_by_mcp"] is True
    finally:
        await svc.close()


async def test_wait_settled_debounces_burst_and_handles_timeout(tmp_path):
    class Adapter:
        async def chat(self, chat_id):
            return Chat(profile_id="p", mode="user", chat_id=chat_id, title="Dialog", type="private")

        async def close(self):
            pass

    svc = Service(
        Config(state_dir=tmp_path, profiles=[Profile(id="p", mode="user", read_chats=["1"])]),
        adapters={"p": Adapter()},
    )
    try:
        waiter = asyncio.create_task(
            svc.wait_settled("p", "1", settle_seconds=0.15, timeout_seconds=2.0)
        )
        await asyncio.sleep(0.03)
        svc.on_message(Message(profile_id="p", mode="user", chat_id="1", message_id="10", text="первое"))
        await asyncio.sleep(0.05)
        svc.on_message(Message(profile_id="p", mode="user", chat_id="1", message_id="11", text="второе"))
        result = await waiter
        assert result["settled"] is True
        assert result["timed_out"] is False
        assert [m["message_id"] for m in result["messages"]] == ["10", "11"]

        timed_out = await svc.wait_settled("p", "1", settle_seconds=0.1, timeout_seconds=0.22)
        assert timed_out["settled"] is False
        assert timed_out["timed_out"] is True
        assert timed_out["messages"] == []
    finally:
        await svc.close()


async def test_tdlib_formatting_quote_schedule_typing_and_drafts(tmp_path):
    future_ts = int(time.time()) + 3600
    adapter, client = make_td(tmp_path, {
        "parseTextEntities": {"@type": "formattedText", "text": "bold", "entities": [{"offset": 0, "length": 4}]},
        "sendMessage": {"@type": "message", "id": 55, "chat_id": 1, "date": 1700000000,
                        "scheduling_state": {"@type": "messageSchedulingStateSendAtDate", "send_date": future_ts},
                        "content": {"@type": "messageText", "text": {"text": "bold"}}},
        "sendChatAction": {"@type": "ok"},
        "setChatDraftMessage": {"@type": "ok"},
    })
    msg = await adapter.send_text("1", "*bold*", "12", parse_mode="markdown",
                                  quote_text="snippet", schedule_date=future_ts)
    assert msg.delivery == "scheduled"
    send_q = next(q for q in client.calls if q["@type"] == "sendMessage")
    assert send_q["reply_to"]["quote"]["text"]["text"] == "snippet"
    assert send_q["options"]["scheduling_state"]["send_date"] == future_ts

    typing = await adapter.send_typing("1", duration_seconds=0.1)
    assert typing["typed_seconds"] == 0.1
    actions = [q["action"]["@type"] for q in client.calls if q["@type"] == "sendChatAction"]
    assert actions == ["chatActionTyping", "chatActionCancel"]

    draft = await adapter.set_draft("1", "черновик", reply_to="12", parse_mode="html")
    assert draft["cloud_draft"] is True
    draft_q = next(q for q in client.calls if q["@type"] == "setChatDraftMessage")
    assert draft_q["draft_message"]["content"]["@type"] == "draftMessageContentText"


async def test_tdlib_folders_stickers_and_poll_vote(tmp_path):
    adapter, client = make_td(tmp_path, {
        "getChats": {"chat_ids": [1, 3]},
        "getChat": lambda q: {"id": q["chat_id"], "title": f"Chat {q['chat_id']}",
                              "type": {"@type": "chatTypePrivate"}},
        "getRecentStickers": {"stickers": [{"set_id": 77, "emoji": "🔥", "width": 512, "height": 512,
                                            "format": {"@type": "stickerFormatWebp"},
                                            "sticker": {"id": 9, "remote": {"id": "rem_9"}}}]},
        "getInstalledStickerSets": {"sets": [{"id": 77, "title": "Pack", "name": "pack", "size": 10}]},
        "getStickerSet": {"id": 77, "title": "Pack", "name": "pack", "stickers": []},
        "sendMessage": {"@type": "message", "id": 88, "chat_id": 1, "date": 1700000000,
                        "content": {"@type": "messageSticker"}},
        "setPollAnswer": {"@type": "ok"},
    })
    adapter.handle_update({"@type": "updateChatFolders", "chat_folders": [
        {"id": 2, "name": {"@type": "chatFolderName", "text": {"text": "Work"}}, "color_id": 1, "is_shareable": False}
    ]})

    svc = Service(
        Config(state_dir=tmp_path, profiles=[Profile(id="p", mode="user", read_chats=["1", "2"], send_chats=["1"])]),
        adapters={"p": adapter},
    )
    try:
        folders = await svc.folders("p")
        assert folders["items"] == [{"folder_id": 2, "title": "Work", "color_id": 1, "is_shareable": False}]

        # Chat 3 is in folder 2 in TDLib, but NOT in read_chats -> filtered out without calling getChat(3)
        page = await svc.chats("p", 10, None, folder_id=2)
        assert [c["chat_id"] for c in page.items] == ["1"]
        assert not any(q["@type"] == "getChat" and q["chat_id"] == 3 for q in client.calls)

        recent = await svc.recent_stickers("p", 10)
        assert recent["items"][0]["remote_id"] == "rem_9"
        sets = await svc.sticker_sets("p")
        assert sets["items"][0]["set_id"] == "77"
        sset = await svc.sticker_set("p", "77")
        assert sset["title"] == "Pack"

        sp = await svc.action_preview("p", "1", "sticker", {"sticker_id": "rem_9", "emoji": "🔥"})
        sr = await svc.commit(sp["preview_id"], "sticker-k1")
        assert sr["message_id"] == "88"

        client.replies["getMessage"] = {"@type": "message", "id": 50, "chat_id": 1, "date": 1700000000,
                                        "content": {"@type": "messagePoll"}}
        vp = await svc.action_preview("p", "1", "poll_vote", {"message_id": "50", "option_ids": [0]})
        vr = await svc.commit(vp["preview_id"], "vote-k1")
        assert vr["poll_voted"] is True
    finally:
        await svc.close()


async def test_voice_transcribe_caches_and_enforces_download_scope(tmp_path, monkeypatch):
    class Adapter:
        async def download_bytes(self, file_id, max_bytes):
            return b"OggS-fake-op"

        async def close(self):
            pass

    calls = []

    def fake_transcribe(source, config, language=None):
        calls.append((source.read_bytes(), language))
        return {"engine": "faster_whisper", "model": "base", "language": "ru", "duration_seconds": 1.2,
                "text": "привет мир", "segments": [{"start": 0.0, "end": 1.2, "text": "привет мир"}]}

    import telegram_mcp.transcribe as tr
    monkeypatch.setattr(tr, "transcribe_local_file", fake_transcribe)

    svc = Service(
        Config(state_dir=tmp_path, profiles=[Profile(id="p", mode="bot", read_chats=["1"], download_chats=[])]),
        adapters={"p": Adapter()},
    )
    try:
        svc.on_message(Message(
            profile_id="p", mode="bot", chat_id="1", message_id="77",
            content_type="voice", attachments=[{"file_id": "f1", "file_size": 12, "mime_type": "audio/ogg"}],
        ))
        with pytest.raises(TelegramError, match="PERMISSION_DENIED"):
            await svc.voice_transcribe("p", "1", "77")

        svc.profiles["p"] = Profile(id="p", mode="bot", read_chats=["1"], download_chats=["1"])
        first = await svc.voice_transcribe("p", "1", "77")
        assert first["text"] == "привет мир"
        assert first["cached"] is False
        second = await svc.voice_transcribe("p", "1", "77")
        assert second["cached"] is True
        assert len(calls) == 1
    finally:
        await svc.close()


def test_transcribe_ffmpeg_and_whisper_cli_integration(tmp_path, monkeypatch):
    from telegram_mcp.transcribe import transcribe_local_file

    audio_in = tmp_path / "sample.wav"
    subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono", "-t", "0.2", str(audio_in)],
        check=True,
        capture_output=True,
    )
    fake_cli = tmp_path / "whisper-cli"
    fake_cli.write_text("#!/bin/sh\necho 'тест ок'\n")
    fake_cli.chmod(0o755)
    cfg = Config(state_dir=tmp_path / "state", transcribe_engine="whisper_cli",
                 transcribe_command=str(fake_cli), transcribe_model="ggml-base.bin")
    res = transcribe_local_file(audio_in, cfg, language="ru")
    assert res["engine"] == "whisper_cli"
    assert res["text"] == "тест ок"


async def test_bot_adapter_quote_parse_mode_and_unsupported_methods(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake")
    calls = []

    async def handler(request):
        calls.append((request.url.path.split("/")[-1], json.loads(request.content)))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 9, "chat": {"id": 1, "type": "private"}, "text": "ok"}})

    adapter = BotAdapter(Profile(id="b", mode="bot"), client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    try:
        await adapter.send_text("1", "*hi*", "5", parse_mode="markdown", quote_text="snip")
        assert calls[0][1]["parse_mode"] == "MarkdownV2"
        assert calls[0][1]["reply_parameters"]["quote"] == "snip"
        with pytest.raises(TelegramError, match="UNSUPPORTED_BY_MODE"):
            await adapter.send_text("1", "hi", None, schedule_date=int(time.time()) + 100)
        with pytest.raises(TelegramError, match="UNSUPPORTED_BY_MODE"):
            await adapter.vote_poll("1", "5", [0])
    finally:
        await adapter.close()


async def test_mcp_wire_registers_all_new_tools_and_draft_sync(tmp_path):
    adapter, client = make_td(tmp_path, {"setChatDraftMessage": {"@type": "ok"}})
    svc = Service(
        Config(state_dir=tmp_path, profiles=[Profile(id="p", mode="user", read_chats=["1"], send_chats=["1"])]),
        adapters={"p": adapter},
    )
    async with Client(build_server(svc)) as mcp_client:
        names = {t.name for t in (await mcp_client.list_tools()).tools}
        assert {
            "telegram_voice_transcribe",
            "telegram_send_typing",
            "telegram_wait_settled",
            "telegram_folders_list",
            "telegram_stickers_recent",
            "telegram_sticker_sets_list",
            "telegram_sticker_set_get",
            "telegram_sticker_send",
            "telegram_poll_vote",
            "telegram_draft_sync",
        } <= names

        created = await mcp_client.call_tool("telegram_draft_create", {"params": {
            "profile_id": "p", "chat_id": "1", "text": "hello", "sync_telegram": True,
        }})
        assert not created.is_error
        assert created.structured_content["synced_telegram"] is True
        draft_id = created.structured_content["draft_id"]

        cleared = await mcp_client.call_tool("telegram_draft_sync", {"params": {
            "profile_id": "p", "draft_id": draft_id, "clear": True,
        }})
        assert not cleared.is_error
        assert cleared.structured_content["synced_telegram"] is False
        assert [q["@type"] for q in client.calls if q["@type"] == "setChatDraftMessage"] == [
            "setChatDraftMessage", "setChatDraftMessage"
        ]


async def test_shared_daemon_proxies_multiple_concurrent_stdio_clients(tmp_path):
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text('state_dir="state"\n[[profiles]]\nid="personal"\nmode="user"\n')

    from telegram_mcp.config import load_config
    cfg = load_config(cfg_path)
    sock_path = cfg.effective_daemon_socket()
    daemon_task = asyncio.create_task(run_daemon(cfg))
    try:
        for _ in range(50):
            if sock_path.exists():
                break
            await asyncio.sleep(0.05)
        assert sock_path.exists()

        root = Path(__file__).resolve().parents[1]
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "telegram_mcp", "--config", str(cfg_path), "serve"],
            env={**os.environ, "PYTHONPATH": str(root / "src")},
        )
        async with Client(params) as c1, Client(params) as c2:
            r1, r2 = await asyncio.gather(
                c1.call_tool("telegram_profiles_list", {}),
                c2.call_tool("telegram_profiles_list", {}),
            )
            assert r1.structured_content["profiles"][0]["profile_id"] == "personal"
            assert r2.structured_content["profiles"][0]["profile_id"] == "personal"
    finally:
        daemon_task.cancel()
        try:
            await daemon_task
        except asyncio.CancelledError:
            pass
        sock_path.unlink(missing_ok=True)
