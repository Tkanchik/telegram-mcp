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
        self._chat_conditions: dict[tuple[str, str], asyncio.Condition] = {}
        self._wait_counts: dict[tuple[str, str], int] = {}
        self.store.db.executescript("""
            CREATE TABLE IF NOT EXISTS drafts (
                id TEXT PRIMARY KEY, profile TEXT NOT NULL, payload TEXT NOT NULL,
                preview_id TEXT, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS watches (
                id TEXT PRIMARY KEY, profile TEXT NOT NULL, mode TEXT NOT NULL,
                chat TEXT NOT NULL, types TEXT NOT NULL, ack INTEGER NOT NULL,
                delivered INTEGER NOT NULL, created REAL NOT NULL);
        """)

    def _chat_condition(self, profile_id: str, chat_id: str) -> asyncio.Condition:
        key = (profile_id, chat_id)
        cond = self._chat_conditions.get(key)
        if cond is None:
            cond = asyncio.Condition()
            self._chat_conditions[key] = cond
        return cond

    def _notify_chat_waiters(self, profile_id: str, chat_id: str) -> None:
        cond = self._chat_conditions.get((profile_id, chat_id))
        if cond is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        async def _wake() -> None:
            async with cond:
                cond.notify_all()
        loop.create_task(_wake())

    async def draft_create(self, profile_id, chat_id, text, message_id=None, topic_id=None,
                           parse_mode="plain", sync_telegram=False):
        profile = self.profile(profile_id)
        profile.require(chat_id, "send")
        if parse_mode not in {"plain", "markdown", "html"}:
            raise TelegramError("INVALID_INPUT", "parse_mode must be plain, markdown or html.")
        if not text or not text.strip() or len(text.encode("utf-16-le")) // 2 > 4096:
            raise TelegramError("INVALID_INPUT", "Draft text must contain 1–4096 UTF-16 units.")
        for value in (message_id, topic_id):
            if value is not None and not re.fullmatch(r"[1-9]\d{0,18}", value):
                raise TelegramError("INVALID_INPUT", "Draft IDs must be positive decimal strings.")
        if sync_telegram and profile.mode != "user":
            raise TelegramError("UNSUPPORTED_BY_MODE", "Cloud Telegram drafts require a personal TDLib profile.")
        payload = {"profile_id": profile_id, "mode": profile.mode, "chat_id": chat_id,
                   "text": text, "message_id": message_id, "topic_id": topic_id,
                   "parse_mode": parse_mode, "synced_telegram": False}
        if sync_telegram:
            await self.adapter(profile_id).set_draft(chat_id, text, message_id, topic_id, parse_mode=parse_mode)
            payload["synced_telegram"] = True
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

    async def draft_sync(self, profile_id, draft_id, clear=False):
        _row, payload = self._draft(profile_id, draft_id)
        profile = self.profile(profile_id)
        if profile.mode != "user":
            raise TelegramError("UNSUPPORTED_BY_MODE", "Cloud Telegram drafts require a personal TDLib profile.")
        await self.adapter(profile_id).set_draft(
            payload["chat_id"],
            None if clear else payload["text"],
            payload.get("message_id"),
            payload.get("topic_id"),
            parse_mode=payload.get("parse_mode", "plain"),
        )
        payload["synced_telegram"] = not clear
        self.store.db.execute("UPDATE drafts SET payload=? WHERE id=? AND profile=?",
                              (json.dumps(payload), draft_id, profile_id))
        return {"profile_id": profile_id, "mode": profile.mode, "draft_id": draft_id,
                "chat_id": payload["chat_id"], "synced_telegram": not clear}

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
        kwargs = {"parse_mode": payload["parse_mode"]} if payload.get("parse_mode", "plain") != "plain" else {}
        preview = await self.preview(profile_id, payload["chat_id"], "send", payload["text"],
                                     payload["message_id"], topic_id=payload.get("topic_id"), **kwargs)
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
        if remaining is None and self._wait_counts.get((profile_id, row["chat"]), 0) == 0 and isinstance(adapter, TDAdapter):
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
        items = [{"event_id": r["id"], "kind": r["kind"], "message": json.loads(r["body"])} for r in rows]
        if hasattr(self, "_annotate_messages"):
            self._annotate_messages(profile_id, [item["message"] for item in items])
        return {"profile_id": profile_id, "mode": row["mode"], "watch_id": watch_id,
                "items": items,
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

    async def wait_settled(self, profile_id: str, chat_id: str, after_message_id: str | None = None,
                           settle_seconds: float = 4.0, timeout_seconds: float = 30.0,
                           include_outgoing: bool = False, limit: int = 20) -> dict:
        profile = self.profile(profile_id)
        profile.require(chat_id, "read")
        if after_message_id is not None and not re.fullmatch(r"[1-9]\d{0,18}", after_message_id):
            raise TelegramError("INVALID_INPUT", "after_message_id must be a positive decimal message ID.")
        if not 0.1 <= settle_seconds <= 30.0:
            raise TelegramError("INVALID_INPUT", "settle_seconds must be between 0.1 and 30.")
        if not 0.2 <= timeout_seconds <= 120.0:
            raise TelegramError("INVALID_INPUT", "timeout_seconds must be between 0.2 and 120.")
        if type(limit) is not int or not 1 <= limit <= 50:
            raise TelegramError("INVALID_INPUT", "limit must be between 1 and 50.")

        adapter = self.adapter(profile_id)
        key = (profile_id, chat_id)
        async with self._watch_lock:
            self._wait_counts[key] = self._wait_counts.get(key, 0) + 1
            if isinstance(adapter, TDAdapter):
                await adapter.request({"@type": "openChat", "chat_id": int(chat_id)})

        try:
            cursor_event_id = self.store.db.execute(
                "SELECT COALESCE(MAX(id), 0) FROM events WHERE profile_id=?", (profile_id,)
            ).fetchone()[0]
            collected: dict[str, dict] = {}
            after_int = int(after_message_id) if after_message_id is not None else None

            def _accept(msg: dict) -> bool:
                if msg.get("chat_id") != chat_id:
                    return False
                if not include_outgoing and msg.get("outgoing"):
                    return False
                if after_int is not None:
                    try:
                        if int(msg["message_id"]) <= after_int:
                            return False
                    except (KeyError, ValueError):
                        return False
                return True

            if after_int is not None and profile.mode == "user" and hasattr(adapter, "messages"):
                page = await adapter.messages(chat_id, limit, None)
                for msg in reversed(page.items):
                    if _accept(msg):
                        collected[msg["message_id"]] = msg

            cond = self._chat_condition(profile_id, chat_id)
            loop = asyncio.get_running_loop()
            now = loop.time()
            total_deadline = now + timeout_seconds
            last_arrival = now if collected else None
            settled = False

            while True:
                if profile.mode == "bot":
                    await self.updates(profile_id, None, 20)
                rows = self.store.db.execute(
                    "SELECT id, body FROM events WHERE profile_id=? AND chat_id=? AND id>? AND kind='message' ORDER BY id",
                    (profile_id, chat_id, cursor_event_id),
                ).fetchall()
                for row in rows:
                    cursor_event_id = row["id"]
                    msg = json.loads(row["body"])
                    if _accept(msg):
                        collected[msg["message_id"]] = msg
                        last_arrival = loop.time()

                now = loop.time()
                if len(collected) >= limit:
                    settled = True
                    break
                if last_arrival is not None and now - last_arrival >= settle_seconds:
                    settled = True
                    break
                if now >= total_deadline:
                    break

                next_wake = total_deadline
                if last_arrival is not None:
                    next_wake = min(next_wake, last_arrival + settle_seconds)
                if profile.mode == "bot":
                    next_wake = min(next_wake, now + min(1.0, settle_seconds / 2))
                wait_for = max(0.01, next_wake - now)
                async with cond:
                    try:
                        await asyncio.wait_for(cond.wait(), timeout=wait_for)
                    except TimeoutError:
                        pass

            items = list(collected.values())[:limit]
            items.sort(key=lambda m: int(m["message_id"]) if str(m.get("message_id", "")).isdigit() else 0)
            if hasattr(self, "_annotate_messages"):
                self._annotate_messages(profile_id, items)
            return {
                "profile_id": profile_id,
                "mode": profile.mode,
                "chat_id": chat_id,
                "settled": settled,
                "timed_out": not settled,
                "messages": items,
            }
        finally:
            async with self._watch_lock:
                remaining_waits = self._wait_counts.get(key, 1) - 1
                if remaining_waits <= 0:
                    self._wait_counts.pop(key, None)
                else:
                    self._wait_counts[key] = remaining_waits
                has_watch = self.store.db.execute(
                    "SELECT 1 FROM watches WHERE profile=? AND chat=?", (profile_id, chat_id)
                ).fetchone()
                if remaining_waits <= 0 and has_watch is None and isinstance(adapter, TDAdapter):
                    try:
                        await asyncio.wait_for(
                            adapter.request({"@type": "closeChat", "chat_id": int(chat_id)}),
                            timeout=2.0,
                        )
                    except (TimeoutError, TelegramError):
                        pass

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
