import asyncio
from pathlib import Path

import anyio

from ..auth import td_parameters
from ..config import Config, Profile
from ..errors import TelegramError
from ..models import Chat, Message, Page
from ..tdjson import TDClient
from .common import decode_cursor, encode_cursor, timestamp


class TDAdapter:
    def __init__(self, config: Config, profile: Profile, client=None, on_message=None):
        self.config, self.profile = config, profile
        self.client = client
        self.on_message = on_message
        self._ready = False
        self._start_lock = asyncio.Lock()
        self._download_lock = asyncio.Lock()
        self._sends: dict[tuple, asyncio.Future] = {}
        self._outcomes: dict[tuple, dict] = {}
        if client is not None:
            client.on_update = self.handle_update

    async def ensure_ready(self) -> None:
        if self._ready:
            return
        async with self._start_lock:
            if self._ready:
                return
            if self.client is None:
                self.client = TDClient(self.config.tdlib_path, self.config.request_timeout,
                                       self.handle_update)
            state = await self.client.request({"@type": "getAuthorizationState"})
            if state["@type"] == "authorizationStateWaitTdlibParameters":
                await self.client.request(td_parameters(self.config, self.profile))
                state = await self.client.request({"@type": "getAuthorizationState"})
            if state["@type"] != "authorizationStateReady":
                raise TelegramError("AUTH_REQUIRED", "Run 'telegram-mcp login --profile PROFILE' in a terminal.")
            self._ready = True

    async def request(self, query: dict) -> dict:
        await self.ensure_ready()
        return await self.client.request(query)

    async def status(self) -> dict:
        try:
            await self.ensure_ready()
            state = await self.client.request({"@type": "getAuthorizationState"})
            self._ready = state["@type"] == "authorizationStateReady"
        except TelegramError as error:
            if error.code != "AUTH_REQUIRED":
                raise
            self._ready = False
        return {"authorized": self._ready}

    async def download(self, file_id: str, max_bytes: int) -> Path:
        # Serialize transfers so cancellation cannot stop another request for the same file.
        async with self._download_lock:
            try:
                raw = await self.request({"@type": "downloadFile", "file_id": int(file_id),
                                          "priority": 1, "offset": 0, "limit": max_bytes + 1,
                                          "synchronous": True})
            except (asyncio.CancelledError, TelegramError):
                if self.client is not None:
                    cleanup = asyncio.create_task(self.client.request({"@type": "cancelDownloadFile",
                                                   "file_id": int(file_id), "only_if_pending": False}))
                    with anyio.CancelScope(shield=True):
                        while not cleanup.done():
                            try:
                                await asyncio.shield(cleanup)
                            except asyncio.CancelledError:
                                continue
                            except TelegramError:
                                break
                        if not cleanup.cancelled():
                            cleanup.exception()
                raise
        if raw.get("size", 0) > max_bytes:
            raise TelegramError("MEDIA_TOO_LARGE", "Attachment exceeds the configured byte limit.")
        local = raw.get("local", {})
        if not local.get("is_downloading_completed") or not local.get("path"):
            raise TelegramError("DOWNLOAD_INCOMPLETE", "Download did not complete; retry explicitly later.")
        return Path(local["path"])

    def normalize(self, raw: dict, *, delivery: str = "received") -> Message:
        content = raw.get("content", {})
        kind = content.get("@type", "messageUnknown").removeprefix("message")
        text = content.get("text", content.get("caption", {}))
        sender = raw.get("sender_id", {})
        reply = raw.get("reply_to") or {}
        attachments = []
        outer, inner = {"VoiceNote": ("voice_note", "voice"),
                        "VideoNote": ("video_note", "video")}.get(
                            kind, (kind[:1].lower() + kind[1:], kind[:1].lower() + kind[1:]))
        metadata = content.get(outer, {})
        media = metadata
        if kind == "Photo":
            sizes = media.get("sizes", [])
            media = sizes[-1].get("photo", {}) if sizes else {}
        else:
            media = media.get(inner, {}) if isinstance(media, dict) else {}
        if isinstance(media, dict) and "id" in media:
            attachments = [{"file_id": str(media["id"]), "file_size": media.get("size", 0)}]
            attachments[0].update({key: metadata[key] for key in ("file_name", "mime_type")
                                   if key in metadata})
        return Message(
            profile_id=self.profile.id, mode="user", chat_id=str(raw["chat_id"]),
            message_id=str(raw["id"]), text=text.get("text", "") if isinstance(text, dict) else "",
            timestamp=timestamp(raw.get("date")), content_type=kind.lower(),
            sender_id=str(sender.get("user_id", sender.get("chat_id"))) if sender else None,
            reply_to_message_id=str(reply["message_id"]) if "message_id" in reply else None,
            outgoing=raw.get("is_outgoing", False), delivery=delivery, attachments=attachments,
        )

    def handle_update(self, event: dict) -> None:
        kind = event.get("@type")
        if kind in {"updateMessageSendSucceeded", "updateMessageSendFailed"}:
            raw = event["message"]
            key = (raw["chat_id"], event["old_message_id"])
            if key in self._sends and not self._sends[key].done():
                self._sends[key].set_result(event)
            else:
                self._outcomes[key] = event
                if len(self._outcomes) > 128:
                    self._outcomes.pop(next(iter(self._outcomes)))
        if kind == "updateNewMessage" and self.on_message:
            self.on_message(self.normalize(event["message"]))

    async def chat(self, chat_id: str) -> Chat:
        raw = await self.request({"@type": "getChat", "chat_id": int(chat_id)})
        kind = raw["type"]["@type"].removeprefix("chatType").lower()
        return Chat(profile_id=self.profile.id, mode="user", chat_id=str(raw["id"]),
                    title=raw["title"], type=kind, unread_count=raw.get("unread_count", 0))

    async def chats(self, limit: int, cursor: str | None) -> Page:
        scope = [self.profile.id, "chats"]
        offset = int(decode_cursor(cursor, scope, 0))
        if not 0 <= offset < 1000:
            raise TelegramError("INVALID_CURSOR", "Chat scan is limited to 1000 loaded chats.")
        count = min(offset + limit + 1, 1000)
        try:
            await self.request({"@type": "loadChats", "chat_list": {"@type": "chatListMain"}, "limit": count})
        except TelegramError as error:
            if error.code != "NOT_FOUND":
                raise
        raw = await self.request({"@type": "getChats", "chat_list": {"@type": "chatListMain"}, "limit": count})
        ids = raw.get("chat_ids", [])
        items = [(await self.chat(str(c))).model_dump() for c in ids[offset:offset + limit]]
        next_cursor = encode_cursor(scope, offset + limit) if len(ids) > offset + limit else None
        return Page(items=items, next_cursor=next_cursor,
                    warnings=["Live main-chat order may change between pages; archive is excluded."])

    async def messages(self, chat_id: str, limit: int, cursor: str | None) -> Page:
        scope = [self.profile.id, "history", chat_id]
        start = int(decode_cursor(cursor, scope, 0))
        messages = []
        for attempt in range(3):
            raw = await self.request({"@type": "getChatHistory", "chat_id": int(chat_id),
                "from_message_id": start, "offset": 0, "limit": limit + 1, "only_local": False})
            messages = [m for m in raw.get("messages", []) if m["id"] != start][:limit]
            if messages:
                break
            if attempt < 2:
                await asyncio.sleep(0.05 * (attempt + 1))
        if not messages:
            return Page(items=[], next_cursor=encode_cursor(scope, start), incomplete=True,
                warnings=["No older messages returned. History may be exhausted or still loading; stop automatic pagination and retry this cursor later."])
        return Page(items=[self.normalize(m).model_dump() for m in messages],
                    next_cursor=encode_cursor(scope, messages[-1]["id"]))

    async def search(self, query: str, chat_id: str | None, limit: int, cursor: str | None) -> Page:
        scope = [self.profile.id, "search", chat_id, query]
        if chat_id:
            start = int(decode_cursor(cursor, scope, 0))
            raw = await self.request({"@type": "searchChatMessages", "chat_id": int(chat_id),
                "topic_id": None, "query": query, "sender_id": None, "from_message_id": start,
                "offset": 0, "limit": limit, "filter": None})
            next_value = raw.get("next_from_message_id", 0)
        else:
            offset = str(decode_cursor(cursor, scope, ""))
            raw = await self.request({"@type": "searchMessages", "chat_list": None,
                "query": query, "offset": offset, "limit": limit, "filter": None,
                "chat_type_filter": None, "min_date": 0, "max_date": 0})
            next_value = raw.get("next_offset", "")
        return Page(items=[self.normalize(m).model_dump() for m in raw.get("messages", [])],
                    next_cursor=encode_cursor(scope, next_value) if next_value else None)

    async def message(self, chat_id: str, message_id: str) -> Message:
        raw = await self.request({"@type": "getMessage", "chat_id": int(chat_id), "message_id": int(message_id)})
        return self.normalize(raw)

    @staticmethod
    def text_content(text: str) -> dict:
        return {"@type": "inputMessageText", "text": {"@type": "formattedText", "text": text, "entities": []},
                "link_preview_options": {"@type": "linkPreviewOptions", "is_disabled": True}, "clear_draft": False}

    async def send_text(self, chat_id: str, text: str, reply_to: str | None) -> Message:
        raw = await self.request({"@type": "sendMessage", "chat_id": int(chat_id), "topic_id": None,
            "reply_to": {"@type": "inputMessageReplyToMessage", "message_id": int(reply_to)} if reply_to else None,
            "options": {"@type": "messageSendOptions", "paid_message_star_count": 0, "allow_paid_broadcast": False},
            "reply_markup": None, "input_message_content": self.text_content(text)})
        state = raw.get("sending_state")
        if state:
            key = (raw["chat_id"], raw["id"])
            future = asyncio.get_running_loop().create_future()
            self._sends[key] = future
            try:
                event = self._outcomes.pop(key, None)
                if event is None:
                    event = await asyncio.wait_for(future, self.config.request_timeout)
                if event["@type"] == "updateMessageSendFailed":
                    raise TelegramError("SEND_FAILED", "Telegram reported that the message was not sent.")
                raw = event["message"]
            except TimeoutError:
                raise TelegramError("OUTCOME_UNKNOWN", "Message delivery is unconfirmed; inspect history before retrying.") from None
            finally:
                self._sends.pop(key, None)
        return self.normalize(raw, delivery="sent")

    async def edit(self, chat_id: str, message_id: str, text: str) -> Message:
        raw = await self.request({"@type": "editMessageText", "chat_id": int(chat_id),
            "message_id": int(message_id), "reply_markup": None, "input_message_content": self.text_content(text)})
        return self.normalize(raw, delivery="sent")

    async def delete(self, chat_id: str, message_id: str) -> dict:
        await self.request({"@type": "deleteMessages", "chat_id": int(chat_id),
                            "message_ids": [int(message_id)], "revoke": True})
        return {"profile_id": self.profile.id, "mode": "user", "chat_id": chat_id,
                "message_id": message_id, "deleted": True}

    async def mark_read(self, chat_id: str, message_id: str) -> dict:
        await self.request({"@type": "viewMessages", "chat_id": int(chat_id),
                            "message_ids": [int(message_id)], "source": None, "force_read": True})
        return {"profile_id": self.profile.id, "mode": "user", "chat_id": chat_id,
                "message_id": message_id, "read": True}

    async def close(self) -> None:
        if self.client:
            await self.client.close()
