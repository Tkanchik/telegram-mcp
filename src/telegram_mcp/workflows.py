import asyncio
import json
import re
import time
from uuid import uuid4

from .adapters.common import decode_cursor, encode_cursor
from .adapters.tdlib import TDAdapter
from .errors import TelegramError
from .models import Page


class WorkflowService:
    def _init_workflows(self):
        self._watch_lock = asyncio.Lock()
        self.store.db.executescript("""
            CREATE TABLE IF NOT EXISTS drafts (
                id TEXT PRIMARY KEY, profile TEXT NOT NULL, payload TEXT NOT NULL,
                preview_id TEXT, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS watches (
                id TEXT PRIMARY KEY, profile TEXT NOT NULL, mode TEXT NOT NULL,
                chat TEXT NOT NULL, types TEXT NOT NULL, ack INTEGER NOT NULL,
                delivered INTEGER NOT NULL, created REAL NOT NULL);
        """)

    async def draft_create(self, profile_id, chat_id, text, message_id=None, topic_id=None):
        profile = self.profile(profile_id)
        profile.require(chat_id, "send")
        if not text or not text.strip() or len(text.encode("utf-16-le")) // 2 > 4096:
            raise TelegramError("INVALID_INPUT", "Draft text must contain 1–4096 UTF-16 units.")
        for value in (message_id, topic_id):
            if value is not None and not re.fullmatch(r"[1-9]\d{0,18}", value):
                raise TelegramError("INVALID_INPUT", "Draft IDs must be positive decimal strings.")
        payload = {"profile_id": profile_id, "mode": profile.mode, "chat_id": chat_id,
                   "text": text, "message_id": message_id, "topic_id": topic_id}
        identifier = uuid4().hex
        self.store.db.execute("INSERT INTO drafts VALUES (?,?,?,NULL,?)",
                              (identifier, profile_id, json.dumps(payload), time.time()))
        return {"draft_id": identifier, **payload, "status": "local"}

    def _draft(self, profile_id, draft_id):
        row = self.store.db.execute("SELECT * FROM drafts WHERE id=? AND profile=?",
                                    (draft_id, profile_id)).fetchone()
        if row is None:
            raise TelegramError("NOT_FOUND", "Local draft was not found in this profile.")
        payload = json.loads(row["payload"])
        profile = self.profile(profile_id)
        profile.require(payload["chat_id"], "send")
        if payload["mode"] != profile.mode:
            raise TelegramError("PROFILE_CHANGED", "Draft profile mode changed.")
        return row, payload

    async def draft_list(self, profile_id, limit=20, cursor=None):
        profile = self.profile(profile_id)
        scope = [profile_id, "drafts", profile.send_chats]
        offset = decode_cursor(cursor, scope, 0)
        items = []
        for row in self.store.db.execute("SELECT * FROM drafts WHERE profile=? ORDER BY created,id", (profile_id,)):
            payload = json.loads(row["payload"])
            if profile.mode == payload["mode"] and profile.permits(payload["chat_id"], "send"):
                items.append({"draft_id": row["id"], **payload, "status": "prepared" if row["preview_id"] else "local"})
        return Page(items=items[offset:offset+limit], next_cursor=encode_cursor(scope, offset+limit)
                    if len(items) > offset+limit else None)

    async def draft_delete(self, profile_id, draft_id):
        self._draft(profile_id, draft_id)
        self.store.db.execute("DELETE FROM drafts WHERE id=? AND profile=?", (draft_id, profile_id))
        return {"profile_id": profile_id, "draft_id": draft_id, "deleted": True}

    async def draft_commit(self, profile_id, draft_id):
        row, payload = self._draft(profile_id, draft_id)
        if row["preview_id"]:
            attempted = self.store.db.execute("SELECT 1 FROM operations WHERE preview_id=?", (row["preview_id"],)).fetchone()
            if attempted:
                raise TelegramError("PREVIEW_USED", "Draft was already attempted; use the original commit key to inspect its result.")
            try:
                existing = self.store.get_preview(row["preview_id"])
                saved = self.store.db.execute("SELECT expires FROM previews WHERE id=?", (row["preview_id"],)).fetchone()
                return {"preview_id": row["preview_id"], "expires_at": saved[0], **existing}
            except TelegramError as error:
                if error.code != "PREVIEW_EXPIRED":
                    raise
        preview = await self.preview(profile_id, payload["chat_id"], "send", payload["text"],
                                     payload["message_id"], topic_id=payload.get("topic_id"))
        # Another coroutine may have prepared while chat metadata was loading.
        latest = self.store.db.execute("SELECT preview_id FROM drafts WHERE id=?", (draft_id,)).fetchone()
        if latest is None:
            self.store.db.execute("DELETE FROM previews WHERE id=?", (preview["preview_id"],))
            raise TelegramError("NOT_FOUND", "Local draft was deleted.")
        if latest[0] and latest[0] != row["preview_id"]:
            self.store.db.execute("DELETE FROM previews WHERE id=?", (preview["preview_id"],))
            return await self.draft_commit(profile_id, draft_id)
        self.store.db.execute("UPDATE drafts SET preview_id=? WHERE id=?", (preview["preview_id"], draft_id))
        return preview

    async def watch_create(self, profile_id, chat_id, event_types):
        async with self._watch_lock:
            return await self._watch_create(profile_id, chat_id, event_types)

    async def _watch_create(self, profile_id, chat_id, event_types):
        profile = self.profile(profile_id)
        profile.require(chat_id, "read")
        allowed = {"message"} if profile.mode == "user" else {"message", "edited_message", "channel_post", "edited_channel_post"}
        if not event_types or not set(event_types) <= allowed:
            raise TelegramError("UNSUPPORTED_BY_MODE", "Choose event types supported by this profile.")
        identifier = uuid4().hex
        last = self.store.db.execute("SELECT COALESCE(MAX(id),0) FROM events WHERE profile_id=?", (profile_id,)).fetchone()[0]
        self.store.db.execute("INSERT INTO watches VALUES (?,?,?,?,?,?,?,?)", (identifier, profile_id, profile.mode,
                              chat_id, json.dumps(sorted(set(event_types))), last, last, time.time()))
        adapter = self.adapter(profile_id)
        if isinstance(adapter, TDAdapter):
            try:
                await adapter.request({"@type": "openChat", "chat_id": int(chat_id)})
            except BaseException:
                self.store.db.execute("DELETE FROM watches WHERE id=?", (identifier,))
                raise
        return {"profile_id": profile_id, "mode": profile.mode, "watch_id": identifier,
                "chat_id": chat_id, "event_types": sorted(set(event_types))}

    def _watch(self, profile_id, watch_id):
        row = self.store.db.execute("SELECT * FROM watches WHERE id=? AND profile=?", (watch_id, profile_id)).fetchone()
        if row is None:
            raise TelegramError("NOT_FOUND", "Watch was not found in this profile.")
        profile = self.profile(profile_id)
        profile.require(row["chat"], "read")
        if profile.mode != row["mode"]:
            raise TelegramError("PROFILE_CHANGED", "Watch profile mode changed.")
        return row

    async def watch_list(self, profile_id):
        profile = self.profile(profile_id)
        return {"profile_id": profile_id, "mode": profile.mode, "items": [
            {"watch_id": row["id"], "chat_id": row["chat"], "event_types": json.loads(row["types"]), "acknowledged_event_id": row["ack"]}
            for row in self.store.db.execute("SELECT * FROM watches WHERE profile=? ORDER BY created", (profile_id,))
            if row["mode"] == profile.mode and profile.permits(row["chat"], "read")]}

    async def watch_delete(self, profile_id, watch_id):
        async with self._watch_lock:
            return await self._watch_delete(profile_id, watch_id)

    async def _watch_delete(self, profile_id, watch_id):
        row = self._watch(profile_id, watch_id)
        self.store.db.execute("DELETE FROM watches WHERE id=?", (watch_id,))
        remaining = self.store.db.execute("SELECT 1 FROM watches WHERE profile=? AND chat=?",
                                          (profile_id, row["chat"])).fetchone()
        adapter = self.adapter(profile_id)
        if remaining is None and isinstance(adapter, TDAdapter):
            await adapter.request({"@type": "closeChat", "chat_id": int(row["chat"])})
        return {"profile_id": profile_id, "watch_id": watch_id, "deleted": True}

    async def watch_poll(self, profile_id, watch_id, limit=20):
        async with self._watch_lock:
            row = self._watch(profile_id, watch_id)
            adapter = self.adapter(profile_id)
            if isinstance(adapter, TDAdapter):
                await adapter.request({"@type": "openChat", "chat_id": int(row["chat"])})
        await self.updates(profile_id, None, 1)
        row = self._watch(profile_id, watch_id)
        types = json.loads(row["types"])
        rows = self.store.db.execute("SELECT * FROM events WHERE profile_id=? AND chat_id=? AND id>? AND kind IN ("
                    + ",".join("?" for _ in types) + ") ORDER BY id LIMIT ?",
                    [profile_id, row["chat"], row["ack"], *types, limit]).fetchall()
        last = rows[-1]["id"] if rows else row["ack"]
        self.store.db.execute("UPDATE watches SET delivered=MAX(delivered,?) WHERE id=?", (last, watch_id))
        return {"profile_id": profile_id, "mode": row["mode"], "watch_id": watch_id,
                "items": [{"event_id": r["id"], "kind": r["kind"], "message": json.loads(r["body"])} for r in rows],
                "last_event_id": last, "warnings": ["Events are repeated until explicit acknowledgement. Retention is seven days; offline events are not guaranteed."]}

    async def watch_ack(self, profile_id, watch_id, event_id):
        row = self._watch(profile_id, watch_id)
        if type(event_id) is not int or not row["ack"] <= event_id <= row["delivered"]:
            raise TelegramError("INVALID_CURSOR", "Acknowledge only a previously delivered event.")
        if event_id != row["ack"]:
            event = self.store.db.execute("SELECT * FROM events WHERE id=? AND profile_id=? AND chat_id=?",
                                          (event_id, profile_id, row["chat"])).fetchone()
            if event is None or event["kind"] not in json.loads(row["types"]):
                raise TelegramError("INVALID_CURSOR", "This event was not delivered by this watch.")
        self.store.db.execute("UPDATE watches SET ack=? WHERE id=?", (event_id, watch_id))
        return {"profile_id": profile_id, "watch_id": watch_id, "acknowledged_event_id": event_id}

    async def start_workflows(self):
        for row in self.store.db.execute("SELECT DISTINCT profile,chat,mode FROM watches").fetchall():
            profile = self.profiles.get(row["profile"])
            if profile and profile.mode == row["mode"] and profile.permits(row["chat"], "read"):
                adapter = self.adapter(profile.id)
                if isinstance(adapter, TDAdapter):
                    try:
                        await adapter.request({"@type": "openChat", "chat_id": int(row["chat"])})
                    except TelegramError:
                        pass  # Poll/status exposes reconnection errors; other tools remain usable.
