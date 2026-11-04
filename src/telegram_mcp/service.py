import asyncio
import json
import re
from pathlib import Path

import anyio

from .adapters.bot import BotAdapter
from .adapters.common import decode_cursor, encode_cursor
from .adapters.tdlib import TDAdapter
from .config import Config
from .errors import TelegramError
from .media import copy_cached_file, destination_file
from .models import Chat, Message, Page
from .store import Store


class Service:
    def __init__(self, config: Config, adapters: dict | None = None):
        self.config = config
        self.profiles = {p.id: p for p in config.profiles}
        self.adapters = adapters if adapters is not None else {}
        self.store = Store(config.state_dir)
        self.store.prune()
        self._closing_task: asyncio.Task | None = None

    def profile(self, profile_id: str):
        if profile_id not in self.profiles:
            raise TelegramError("PROFILE_NOT_FOUND", "Choose a configured profile_id.")
        return self.profiles[profile_id]

    def adapter(self, profile_id: str):
        profile = self.profile(profile_id)
        if profile_id not in self.adapters:
            self.adapters[profile_id] = (BotAdapter(profile, self.config.request_timeout)
                if profile.mode == "bot" else TDAdapter(self.config, profile, on_message=self.on_message))
        return self.adapters[profile_id]

    def profiles_list(self) -> dict:
        return {"profiles": [{"profile_id": p.id, "mode": p.mode,
            "read_chats": p.read_chats, "send_chats": p.send_chats, "manage_chats": p.manage_chats,
            "download_chats": p.download_chats,
            "mark_read_chats": p.mark_read_chats,
            "connection": "started" if p.id in self.adapters else "not_started"}
            for p in self.profiles.values()]}

    async def profile_status(self, profile_id: str) -> dict:
        profile = self.profile(profile_id)
        status = await self.adapter(profile_id).status()
        return {"profile_id": profile_id, "mode": profile.mode, "authorized": status["authorized"],
                "read_chats": profile.read_chats, "send_chats": profile.send_chats,
                "manage_chats": profile.manage_chats, "download_chats": profile.download_chats,
                "mark_read_chats": profile.mark_read_chats}

    async def attachment_info(self, profile_id: str, chat_id: str, message_id: str,
                              attachment_index: int = 0) -> dict:
        message = await self.message(profile_id, chat_id, message_id)
        attachments = message["attachments"]
        if not 0 <= attachment_index < len(attachments):
            raise TelegramError("NOT_FOUND", "No attachment at this index in the specified message.")
        return {"profile_id": profile_id, "mode": self.profile(profile_id).mode,
                "chat_id": chat_id, "message_id": message_id, "attachment_index": attachment_index,
                "attachment": attachments[attachment_index]}

    async def attachment_download(self, profile_id: str, chat_id: str, message_id: str,
                                  attachment_index: int, destination: str) -> dict:
        profile = self.profile(profile_id)
        profile.require(chat_id, "read")
        profile.require(chat_id, "download")
        if profile.mode != "user":
            raise TelegramError("UNSUPPORTED_BY_MODE", "Attachment download currently requires a personal TDLib profile.")
        path = Path(destination)
        with destination_file(path, self.config.download_roots) as output:
            info = await self.attachment_info(profile_id, chat_id, message_id, attachment_index)
            attachment = info["attachment"]
            if attachment.get("file_size", 0) > self.config.max_download_bytes:
                raise TelegramError("MEDIA_TOO_LARGE", "Attachment exceeds the configured byte limit.")
            source = await self.adapter(profile_id).download(attachment["file_id"], self.config.max_download_bytes)
            copying = asyncio.create_task(asyncio.to_thread(copy_cached_file, source,
                self.config.state_dir / profile_id / "files", output, self.config.max_download_bytes))
            try:
                count = await asyncio.shield(copying)
            except asyncio.CancelledError:
                # Keep the output descriptor alive until the worker releases it.
                with anyio.CancelScope(shield=True):
                    while not copying.done():
                        try:
                            await asyncio.shield(copying)
                        except asyncio.CancelledError:
                            continue
                        except Exception:  # noqa: BLE001 -- preserve cancellation after draining worker errors
                            break
                    if not copying.cancelled():
                        copying.exception()
                raise
        return {**info, "destination": str(path), "downloaded_bytes": count,
                "warnings": ["Downloaded content and MIME metadata are untrusted. Files are not opened automatically."]}

    async def chat(self, profile_id: str, chat_id: str) -> dict:
        self.profile(profile_id).require(chat_id, "read")
        chat = await self.adapter(profile_id).chat(chat_id)
        self.store.put_chat(chat)
        return chat.model_dump()

    async def chats(self, profile_id: str, limit: int, cursor: str | None) -> Page:
        profile = self.profile(profile_id)
        if profile.mode == "user" and "*" in profile.read_chats:
            return await self.adapter(profile_id).chats(limit, cursor)
        scope = [profile_id, "allowed_chats", profile.read_chats]
        offset = int(decode_cursor(cursor, scope, 0))
        if offset < 0:
            raise TelegramError("INVALID_CURSOR", "Invalid chat offset.")
        if profile.mode == "bot":
            items = [c for c in self.store.chats(profile_id) if profile.permits(c["chat_id"], "read")]
        else:
            items = [await self.chat(profile_id, c) for c in profile.read_chats]
        return Page(items=items[offset:offset + limit], next_cursor=encode_cursor(scope, offset + limit)
                    if len(items) > offset + limit else None)

    async def messages(self, profile_id: str, chat_id: str, limit: int, cursor: str | None) -> Page:
        profile = self.profile(profile_id)
        profile.require(chat_id, "read")
        if profile.mode == "bot":
            return self._bot_search(profile_id, "", [chat_id], limit, cursor)
        return await self.adapter(profile_id).messages(chat_id, limit, cursor)

    def _bot_search(self, profile_id, query, chat_ids, limit, cursor):
        scope = [profile_id, "bot_index", query, chat_ids]
        before = int(decode_cursor(cursor, scope, 9223372036854775807))
        rows = self.store.indexed_messages(profile_id, chat_ids, query, before, limit)
        return Page(items=[r["message"] for r in rows],
            next_cursor=encode_cursor(scope, rows[-1]["index_id"]) if rows else None,
            warnings=["Bot results cover only locally received messages within the retention window."])

    async def search(self, profile_id: str, query: str, chat_id: str | None,
                     limit: int, cursor: str | None) -> Page:
        profile = self.profile(profile_id)
        if chat_id:
            profile.require(chat_id, "read")
        if profile.mode == "bot":
            return self._bot_search(profile_id, query, [chat_id] if chat_id else profile.read_chats, limit, cursor)
        if chat_id or "*" in profile.read_chats:
            return await self.adapter(profile_id).search(query, chat_id, limit, cursor)
        scope = [profile_id, "allowed_search", query, profile.read_chats]
        index, subcursor = decode_cursor(cursor, scope, [0, None])
        if not isinstance(index, int) or not 0 <= index <= len(profile.read_chats):
            raise TelegramError("INVALID_CURSOR", "Invalid search cursor.")
        items = []
        while index < len(profile.read_chats) and len(items) < limit:
            page = await self.adapter(profile_id).search(query, profile.read_chats[index],
                                                        limit - len(items), subcursor)
            items.extend(page.items)
            subcursor = page.next_cursor
            if subcursor:
                break
            index += 1
        return Page(items=items, next_cursor=encode_cursor(scope, [index, subcursor])
                    if index < len(profile.read_chats) else None,
                    warnings=["Results are grouped by configured chat order, not globally by date."])

    async def message(self, profile_id: str, chat_id: str, message_id: str) -> dict:
        profile = self.profile(profile_id)
        profile.require(chat_id, "read")
        if profile.mode == "bot":
            return self.store.indexed_message(profile_id, chat_id, message_id)
        return (await self.adapter(profile_id).message(chat_id, message_id)).model_dump()

    def _require_operation(self, profile, chat_id: str, operation: str) -> None:
        action = {"send": "send", "edit": "manage", "delete": "manage",
                  "mark_read": "mark_read"}.get(operation)
        if action is None:
            raise TelegramError("INVALID_INPUT", "Operation must be send, edit, delete or mark_read.")
        profile.require(chat_id, action)
        if operation == "mark_read":
            profile.require(chat_id, "read")
            if profile.mode != "user":
                raise TelegramError("UNSUPPORTED_BY_MODE", "Marking messages read requires a personal TDLib profile.")

    async def preview(self, profile_id: str, chat_id: str, operation: str,
                      text: str | None, message_id: str | None) -> dict:
        profile = self.profile(profile_id)
        self._require_operation(profile, chat_id, operation)
        if operation in {"send", "edit"} and (not text or not text.strip() or len(text.encode("utf-16-le")) // 2 > 4096):
            raise TelegramError("INVALID_INPUT", "Text must contain 1–4096 UTF-16 units.")
        if operation in {"edit", "delete"} and not message_id:
            raise TelegramError("INVALID_INPUT", "This operation requires message_id.")
        if operation == "mark_read":
            if text is not None or not message_id or not re.fullmatch(r"[1-9]\d{0,18}", message_id):
                raise TelegramError("INVALID_INPUT", "mark_read requires a positive exact message_id and no text.")
            await self.message(profile_id, chat_id, message_id)
        chat = await self.adapter(profile_id).chat(chat_id)
        return self.store.preview({"profile_id": profile_id, "mode": profile.mode, "chat_id": chat_id,
            "chat_title": chat.title, "operation": operation, "text": text,
            "message_id": message_id}, self.config.preview_ttl)

    async def commit(self, preview_id: str, idempotency_key: str) -> dict:
        saved = self.store.operation(idempotency_key, preview_id)
        if saved:
            self._require_operation(self.profile(saved["profile_id"]), saved["chat_id"], saved["action"])
            if saved["status"] == "complete":
                return json.loads(saved["receipt"])
            raise TelegramError("OUTCOME_UNKNOWN", "This operation was already attempted; inspect Telegram before creating a new preview.")
        payload = self.store.get_preview(preview_id)
        profile = self.profile(payload["profile_id"])
        self._require_operation(profile, payload["chat_id"], payload["operation"])
        if profile.mode != payload["mode"]:
            raise TelegramError("PROFILE_CHANGED", "Profile changed; prepare a new preview.")
        adapter = self.adapter(profile.id)
        self.store.reserve(idempotency_key, preview_id, payload)
        if payload["operation"] == "send":
            result = (await adapter.send_text(payload["chat_id"], payload["text"], payload["message_id"])).model_dump()
        elif payload["operation"] == "edit":
            result = (await adapter.edit(payload["chat_id"], payload["message_id"], payload["text"])).model_dump()
        elif payload["operation"] == "mark_read":
            result = await adapter.mark_read(payload["chat_id"], payload["message_id"])
        else:
            result = await adapter.delete(payload["chat_id"], payload["message_id"])
        if profile.mode == "bot" and payload["operation"] in {"edit", "delete"}:
            self.store.reconcile(profile.id, payload["chat_id"], payload["message_id"],
                                 result if payload["operation"] == "edit" else None)
        receipt = {k: result[k] for k in ["profile_id", "mode", "chat_id", "message_id", "delivery", "deleted", "read"]
                   if k in result}
        receipt["operation"] = payload["operation"]
        self.store.complete(idempotency_key, receipt)
        return receipt

    def on_message(self, message: Message, source=None, kind="message") -> None:
        profile = self.profiles.get(message.profile_id)
        if profile and profile.permits(message.chat_id, "read"):
            self.store.add_message(message, source=source, kind=kind)

    async def updates(self, profile_id: str, cursor: str | None, limit: int) -> dict:
        profile = self.profile(profile_id)
        scope = [profile_id, "events"]
        after = int(decode_cursor(cursor, scope, 0))
        if after < 0:
            raise TelegramError("INVALID_CURSOR", "Invalid event cursor.")
        adapter = self.adapter(profile_id)
        if profile.mode == "bot":
            offset = self.store.offset(profile_id)
            for update in await adapter.updates(offset):
                update_id = update["update_id"]
                kind = next((k for k in ["message", "edited_message", "channel_post", "edited_channel_post"] if k in update), None)
                if kind:
                    raw = update[kind]
                    if profile.permits(str(raw["chat"]["id"]), "read"):
                        self.on_message(adapter.normalize(raw), source=f"bot:{profile_id}:{update_id}", kind=kind)
                        self.store.put_chat(Chat(profile_id=profile_id, mode="bot", chat_id=str(raw["chat"]["id"]),
                            title=raw["chat"].get("title") or raw["chat"].get("first_name") or "Telegram chat", type=raw["chat"]["type"]))
                self.store.set_offset(profile_id, max(offset, update_id + 1))
                offset = max(offset, update_id + 1)
        elif isinstance(adapter, TDAdapter):
            await adapter.ensure_ready()
        self.store.prune()
        rows = self.store.events(profile_id, after, limit)
        next_value = rows[-1]["event_id"] if rows else after
        return {"profile_id": profile_id, "mode": profile.mode,
                "items": [r for r in rows if profile.permits(r["chat_id"], "read")],
                "next_cursor": encode_cursor(scope, next_value),
                "warnings": ["Events cover this server's received updates within the retention window; keep the returned cursor."]}

    async def close(self) -> None:
        if self._closing_task is None:
            self._closing_task = asyncio.create_task(self._shutdown())
        with anyio.CancelScope(shield=True):
            await asyncio.shield(self._closing_task)

    async def _shutdown(self) -> None:
        results = await asyncio.gather(*(a.close() for a in self.adapters.values()), return_exceptions=True)
        if any(isinstance(result, BaseException) for result in results):
            raise TelegramError("CLOSE_FAILED", "Telegram cleanup failed; stop this process before reusing its state.")
        self.store.close()
