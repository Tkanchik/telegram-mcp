import pytest

from telegram_mcp.config import Config, Profile
from telegram_mcp.errors import TelegramError
from telegram_mcp.models import Chat, Message
from telegram_mcp.service import Service


class MediaAdapter:
    def __init__(self):
        self.sent = []

    async def chat(self, chat_id):
        return Chat(profile_id="p", mode="user", chat_id=chat_id, title="Test", type="private")

    async def send_media(self, chat_id, items, reply_to=None, topic_id=None):
        self.sent.append((chat_id, items, reply_to, topic_id))
        return [Message(profile_id="p", mode="user", chat_id=chat_id,
                        message_id=str(42+i), delivery="sent") for i in range(len(items))]

    async def close(self):
        pass


def make_service(tmp_path, *, allowed=True):
    root = tmp_path / "sources"
    root.mkdir()
    config = Config(state_dir=tmp_path / "state", upload_roots=[root], max_upload_bytes=100,
                    profiles=[Profile(id="p", mode="user", send_chats=["1"] if allowed else [])])
    adapter = MediaAdapter()
    return Service(config, adapters={"p": adapter}), adapter, root


async def test_media_preview_snapshots_bytes_and_commit_is_durable(tmp_path):
    svc, adapter, root = make_service(tmp_path)
    path = root / "note.txt"
    path.write_text("original")
    try:
        p = await svc.media_preview("p", "1", [{"path": str(path), "kind": "document"}], "caption", "7", "9")
        assert adapter.sent == []
        assert "path" not in p["attachments"][0]
        assert p["attachments"][0]["name"] == "note.txt"
        path.write_text("changed source")
        receipt = await svc.commit(p["preview_id"], "file-key")
        assert receipt["message_id"] == "42"
        assert receipt == await svc.commit(p["preview_id"], "file-key")
        assert len(adapter.sent) == 1
        args = adapter.sent[0]
        from pathlib import Path
        assert Path(args[1][0]["path"]).read_bytes() == b"original"
        assert args[1][0]["caption"] == "caption"
        assert args[2:] == ("7", "9")
    finally:
        await svc.close()


async def test_upload_denied_before_opening_source(tmp_path):
    svc, adapter, root = make_service(tmp_path, allowed=False)
    try:
        with pytest.raises(TelegramError, match="PERMISSION_DENIED"):
            await svc.media_preview("p", "1", [{"path": str(root / "missing"), "kind": "document"}])
        assert adapter.sent == []
    finally:
        await svc.close()


async def test_snapshot_tamper_prevents_network_and_does_not_reserve(tmp_path):
    from pathlib import Path
    svc, adapter, root = make_service(tmp_path)
    path = root / "note.txt"
    path.write_text("original")
    try:
        p = await svc.media_preview("p", "1", [{"path": str(path), "kind": "document"}])
        payload = svc.store.get_preview(p["preview_id"])
        Path(payload["attachments"][0]["path"]).write_text("tampered")
        with pytest.raises(TelegramError, match="UPLOAD_CHANGED"):
            await svc.commit(p["preview_id"], "key")
        assert svc.store.operation("key", p["preview_id"]) is None
        assert adapter.sent == []
    finally:
        await svc.close()


async def test_album_receipt_covers_all_final_ids(tmp_path):
    svc, adapter, root = make_service(tmp_path)
    path = root / "file"
    path.write_bytes(b"doc")
    try:
        p = await svc.media_preview("p", "1", [{"path": str(path), "kind": "document"}]*2)
        receipt = await svc.commit(p["preview_id"], "album")
        assert [m["message_id"] for m in receipt["messages"]] == ["42", "43"]
        assert len(adapter.sent) == 1
    finally:
        await svc.close()


async def test_cleanup_retains_pending_snapshot_after_preview_expires(tmp_path):
    import os
    from pathlib import Path

    svc, _, root = make_service(tmp_path)
    source = root / "file"
    source.write_bytes(b"doc")
    try:
        preview = await svc.media_preview("p", "1", [{"path": str(source), "kind": "document"}])
        payload = svc.store.get_preview(preview["preview_id"])
        snapshot = Path(payload["attachments"][0]["path"])
        svc.store.reserve("uncertain", preview["preview_id"], payload)
        svc.store.db.execute("UPDATE previews SET expires=0")
        os.utime(snapshot, (0, 0))
        await svc.media_preview("p", "1", [{"path": str(source), "kind": "document"}])
        assert snapshot.exists()
        assert svc.store.operation("uncertain", preview["preview_id"])["status"] == "pending"
    finally:
        await svc.close()


async def test_cancelled_snapshot_creation_does_not_leave_a_private_copy(tmp_path, monkeypatch):
    import asyncio
    import threading

    from telegram_mcp import media_upload

    svc, adapter, root = make_service(tmp_path)
    source = root / "file"
    source.write_bytes(b"doc")
    entered, release = threading.Event(), threading.Event()
    original = media_upload.snapshot_upload

    def slow(*args):
        result = original(*args)
        entered.set()
        assert release.wait(2)
        return result

    monkeypatch.setattr(media_upload, "snapshot_upload", slow)
    try:
        task = asyncio.create_task(svc.media_preview("p", "1", [{"path": str(source), "kind": "document"}]))
        async with asyncio.timeout(1):
            while not entered.is_set():
                await asyncio.sleep(.001)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not list((svc.config.state_dir / "uploads").glob("*/*"))
        assert adapter.sent == []
    finally:
        release.set()
        await svc.close()


async def test_revoked_upload_root_blocks_existing_preview(tmp_path):
    svc, adapter, root = make_service(tmp_path)
    source = root / "file"
    source.write_bytes(b"doc")
    try:
        preview = await svc.media_preview("p", "1", [{"path": str(source), "kind": "document"}])
        assert "source_path" not in str(preview)
        svc.config.upload_roots = []
        with pytest.raises(TelegramError, match="PATH_DENIED"):
            await svc.commit(preview["preview_id"], "revoked")
        assert adapter.sent == []
    finally:
        await svc.close()
