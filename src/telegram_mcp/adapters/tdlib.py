import asyncio
import re
import time
from pathlib import Path

import anyio

from ..auth import td_parameters
from ..config import Config, Profile
from ..errors import TelegramError
from ..media_upload import validate_items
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
        self._folders: list[dict] = []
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
            attachments[0].update({key: metadata[key] for key in ("file_name", "mime_type", "emoji")
                                   if key in metadata})
            if kind == "Sticker" and "set_id" in metadata:
                attachments[0]["set_id"] = str(metadata["set_id"])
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
        if kind == "updateChatFolders":
            self._folders = list(event.get("chat_folders", []))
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

    async def folders(self) -> list[dict]:
        await self.ensure_ready()
        items = []
        for folder in self._folders:
            name = (folder.get("name") or {}).get("text", {})
            title = name.get("text", "") if isinstance(name, dict) else str(name)
            items.append({
                "folder_id": folder["id"],
                "title": title,
                "color_id": folder.get("color_id"),
                "is_shareable": folder.get("is_shareable", False),
            })
        return items

    async def folder_chat_ids(self, folder_id: int, limit: int = 1000) -> list[str]:
        chat_list = {"@type": "chatListFolder", "chat_folder_id": folder_id}
        try:
            await self.request({"@type": "loadChats", "chat_list": chat_list, "limit": limit})
        except TelegramError as error:
            if error.code != "NOT_FOUND":
                raise
        raw = await self.request({"@type": "getChats", "chat_list": chat_list, "limit": limit})
        return [str(c) for c in raw.get("chat_ids", [])]

    async def chats(self, limit: int, cursor: str | None, folder_id: int | None = None) -> Page:
        scope = [self.profile.id, "chats"] if folder_id is None else [self.profile.id, "chats", folder_id]
        offset = int(decode_cursor(cursor, scope, 0))
        if not 0 <= offset < 1000:
            raise TelegramError("INVALID_CURSOR", "Chat scan is limited to 1000 loaded chats.")
        count = min(offset + limit + 1, 1000)
        chat_list = {"@type": "chatListMain"} if folder_id is None else {"@type": "chatListFolder", "chat_folder_id": folder_id}
        try:
            await self.request({"@type": "loadChats", "chat_list": chat_list, "limit": count})
        except TelegramError as error:
            if error.code != "NOT_FOUND":
                raise
        raw = await self.request({"@type": "getChats", "chat_list": chat_list, "limit": count})
        ids = raw.get("chat_ids", [])
        items = [(await self.chat(str(c))).model_dump() for c in ids[offset:offset + limit]]
        next_cursor = encode_cursor(scope, offset + limit) if len(ids) > offset + limit else None
        return Page(items=items, next_cursor=next_cursor,
                    warnings=["Live chat order may change between pages; archive is excluded." if folder_id is not None
                              else "Live main-chat order may change between pages; archive is excluded."])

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

    async def formatted_text(self, text: str, parse_mode: str = "plain") -> dict:
        if parse_mode == "plain" or not text:
            return {"@type": "formattedText", "text": text, "entities": []}
        mode = ({"@type": "textParseModeMarkdown", "version": 2} if parse_mode == "markdown"
                else {"@type": "textParseModeHTML"})
        return await self.request({"@type": "parseTextEntities", "text": text, "parse_mode": mode})

    @staticmethod
    def text_content(text: str, formatted: dict | None = None) -> dict:
        return {"@type": "inputMessageText",
                "text": formatted or {"@type": "formattedText", "text": text, "entities": []},
                "link_preview_options": {"@type": "linkPreviewOptions", "is_disabled": True}, "clear_draft": False}

    @staticmethod
    def _reply_to(reply_to: str | None, quote_text: str | None = None) -> dict | None:
        if not reply_to:
            return None
        payload: dict = {"@type": "inputMessageReplyToMessage", "message_id": int(reply_to)}
        if quote_text:
            payload["quote"] = {"@type": "inputTextQuote",
                                "text": {"@type": "formattedText", "text": quote_text, "entities": []},
                                "position": 0}
        return payload

    @staticmethod
    def _send_options(schedule_date: int | None = None) -> dict:
        options: dict = {"@type": "messageSendOptions", "paid_message_star_count": 0, "allow_paid_broadcast": False}
        if schedule_date is not None:
            options["scheduling_state"] = {"@type": "messageSchedulingStateSendAtDate",
                                           "send_date": schedule_date, "repeat_period": 0}
        return options

    async def send_text(self, chat_id: str, text: str, reply_to: str | None, topic_id: str | None = None,
                        *, parse_mode: str = "plain", quote_text: str | None = None,
                        schedule_date: int | None = None) -> Message:
        formatted = await self.formatted_text(text, parse_mode)
        raw = await self.request({"@type": "sendMessage", "chat_id": int(chat_id),
            "topic_id": {"@type": "messageTopicForum", "forum_topic_id": int(topic_id)} if topic_id else None,
            "reply_to": self._reply_to(reply_to, quote_text),
            "options": self._send_options(schedule_date),
            "reply_markup": None, "input_message_content": self.text_content(text, formatted)})
        return await self._finalize_send(raw)

    async def _finalize_send(self, raw: dict) -> Message:
        state = raw.get("sending_state")
        if state and state.get("@type") == "messageSendingStateFailed":
            raise TelegramError("SEND_FAILED", "Telegram reported that the message was not sent.")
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
        delivery = "scheduled" if raw.get("scheduling_state") else "sent"
        return self.normalize(raw, delivery=delivery)

    @staticmethod
    def media_content(item: dict, formatted_caption: dict | None = None) -> dict:
        kind = item["kind"]
        nested = {"@type": "inputFileLocal", "path": item["path"]}
        fields = {
            "document": ("Document", "document", {"document": nested, "thumbnail": None,
                                                  "disable_content_type_detection": True}),
            "photo": ("Photo", "photo", {"photo": nested, "thumbnail": None, "video": None,
                      "added_sticker_file_ids": [], "width": 0, "height": 0}),
            "video": ("Video", "video", {"video": nested, "thumbnail": None, "cover": None,
                      "start_timestamp": 0, "added_sticker_file_ids": [], "duration": 0,
                      "width": 0, "height": 0, "supports_streaming": False}),
            "audio": ("Audio", "audio", {"audio": nested, "album_cover_thumbnail": None,
                      "duration": 0, "title": "", "performer": ""}),
            "voice": ("VoiceNote", "voice_note", {"voice_note": nested, "duration": 0, "waveform": ""}),
        }
        name, field, values = fields[kind]
        content = {"@type": f"inputMessage{name}", field: {"@type": f"input{name}", **values},
                   "caption": formatted_caption or {"@type": "formattedText", "text": item.get("caption", ""), "entities": []}}
        if kind in {"photo", "video", "voice"}:
            content["self_destruct_type"] = None
        if kind in {"photo", "video"}:
            content.update(show_caption_above_media=False, has_spoiler=False)
        return content

    async def send_media(self, chat_id: str, items: list[dict], reply_to=None, topic_id=None,
                         *, parse_mode: str = "plain", quote_text: str | None = None,
                         schedule_date: int | None = None) -> list[Message]:
        validate_items(items)
        album = len(items) > 1
        query = {"@type": "sendMessageAlbum" if album else "sendMessage", "chat_id": int(chat_id),
                 "topic_id": {"@type": "messageTopicForum", "forum_topic_id": int(topic_id)} if topic_id else None,
                 "reply_to": self._reply_to(reply_to, quote_text),
                 "options": self._send_options(schedule_date)}
        contents = []
        for item in items:
            caption = item.get("caption", "")
            formatted = await self.formatted_text(caption, parse_mode) if caption and parse_mode != "plain" else None
            contents.append(self.media_content(item, formatted))
        if album:
            query["input_message_contents"] = contents
        else:
            query.update(input_message_content=contents[0], reply_markup=None)
        raw = await self.request(query)
        messages = raw.get("messages", []) if album else [raw]
        if len(messages) != len(items) or any(not message for message in messages):
            raise TelegramError("OUTCOME_UNKNOWN", "Telegram upload outcome is incomplete; inspect history before retrying.")
        outcomes = await asyncio.gather(*(self._finalize_send(message) for message in messages), return_exceptions=True)
        errors = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
        if errors:
            if len(errors) == len(outcomes) and all(isinstance(error, TelegramError) and error.code == "SEND_FAILED" for error in errors):
                raise TelegramError("SEND_FAILED", "Telegram reported that the attachments were not sent.")
            raise TelegramError("OUTCOME_UNKNOWN", "Attachment delivery is partly unconfirmed; inspect history before retrying.")
        return outcomes

    async def edit(self, chat_id: str, message_id: str, text: str, *, parse_mode: str = "plain") -> Message:
        formatted = await self.formatted_text(text, parse_mode)
        raw = await self.request({"@type": "editMessageText", "chat_id": int(chat_id),
            "message_id": int(message_id), "reply_markup": None,
            "input_message_content": self.text_content(text, formatted)})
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

    async def topics(self, chat_id: str, limit: int, cursor: str | None) -> Page:
        scope = [self.profile.id, "topics", chat_id, ""]
        date, message_id, topic_id = decode_cursor(cursor, scope, [0, 0, 0])
        raw = await self.request({"@type": "getForumTopics", "chat_id": int(chat_id), "query": "",
            "offset_date": date, "offset_message_id": message_id, "offset_forum_topic_id": topic_id, "limit": limit})
        next_value = [raw.get("next_offset_date", 0), raw.get("next_offset_message_id", 0),
                      raw.get("next_offset_forum_topic_id", 0)]
        items = [{"profile_id": self.profile.id, "mode": "user", "chat_id": chat_id,
                  "topic_id": str(t["info"]["forum_topic_id"]), "name": t["info"]["name"],
                  "is_closed": t["info"].get("is_closed", False), "unread_count": t.get("unread_count", 0),
                  "last_message_id": str(t["last_message"]["id"]) if t.get("last_message") else None}
                 for t in raw.get("topics", [])]
        return Page(items=items, next_cursor=encode_cursor(scope, next_value) if any(next_value) else None,
                    warnings=["Topic order can change between pages."])

    async def thread_target(self, chat_id: str) -> str:
        raw = await self.request({"@type": "getChat", "chat_id": int(chat_id)})
        kind = raw["type"]
        if kind["@type"] == "chatTypeSupergroup" and kind.get("is_channel"):
            info = await self.request({"@type": "getSupergroupFullInfo", "supergroup_id": kind["supergroup_id"]})
            if info.get("linked_chat_id"):
                return str(info["linked_chat_id"])
        return chat_id

    async def thread(self, chat_id: str, message_id: str, limit: int, cursor: str | None) -> Page:
        scope = [self.profile.id, "thread", chat_id, message_id]
        start = decode_cursor(cursor, scope, 0)
        raw = await self.request({"@type": "getMessageThreadHistory", "chat_id": int(chat_id),
            "message_id": int(message_id), "from_message_id": start, "offset": 0, "limit": min(limit + 1, 100)})
        messages = [m for m in raw.get("messages", []) if m["id"] != start][:limit]
        return Page(items=[self.normalize(m).model_dump() for m in messages],
            next_cursor=encode_cursor(scope, messages[-1]["id"]) if messages else None,
            incomplete=not bool(messages), warnings=["An empty thread page may mean history is exhausted or still loading."])

    async def message_link(self, chat_id: str, message_id: str) -> dict:
        raw = await self.request({"@type": "getMessageLink", "chat_id": int(chat_id),
            "message_id": int(message_id), "media_timestamp": 0, "checklist_task_id": 0,
            "poll_option_id": "", "for_album": False, "in_message_thread": False})
        return {"url": raw["link"], "is_public": raw.get("is_public", False)}

    async def resolve(self, reference: str) -> list[Chat]:
        raw = await self.request({"@type": "searchPublicChat", "username": reference.removeprefix("@")})
        return [Chat(profile_id=self.profile.id, mode="user", chat_id=str(raw["id"]),
                     title=raw["title"], type=raw["type"]["@type"].removeprefix("chatType").lower())]

    async def members(self, chat_id: str, query: str, limit: int) -> Page:
        raw = await self.request({"@type": "searchChatMembers", "chat_id": int(chat_id),
                                  "query": query, "limit": limit, "filter": None})
        items = []
        for member in raw.get("members", []):
            sender = member["member_id"]
            items.append({"member_id": str(sender.get("user_id", sender.get("chat_id"))),
                          "member_type": sender["@type"], "status": member["status"]["@type"]})
        return Page(items=items, incomplete=raw.get("total_count", len(items)) > len(items),
                    warnings=["Telegram member search may return only a subset; this is not a full member export."])

    async def reaction(self, chat_id: str, message_id: str, emoji: str | None):
        raw = await self.request({"@type": "getMessage", "chat_id": int(chat_id), "message_id": int(message_id)})
        reactions = (raw.get("interaction_info") or {}).get("reactions") or {}
        requested = {"@type": "reactionTypeEmoji", "emoji": emoji} if emoji is not None else None
        if requested is not None:
            await self.request({"@type": "addMessageReaction", "chat_id": int(chat_id),
                "message_id": int(message_id), "reaction_type": requested,
                "is_big": False, "update_recent_reactions": False})
        for reaction in reactions.get("reactions", []):
            kind = reaction.get("type", {})
            if (reaction.get("is_chosen") and kind != requested
                    and kind.get("@type") in {"reactionTypeEmoji", "reactionTypeCustomEmoji"}):
                await self.request({"@type": "removeMessageReaction", "chat_id": int(chat_id),
                                    "message_id": int(message_id), "reaction_type": kind})

    async def forward(self, chat_id: str, source_chat_id: str, message_id: str, topic_id=None,
                      *, schedule_date: int | None = None) -> Message:
        raw = await self.request({"@type": "forwardMessages", "chat_id": int(chat_id),
            "topic_id": {"@type": "messageTopicForum", "forum_topic_id": int(topic_id)} if topic_id else None,
            "from_chat_id": int(source_chat_id), "message_ids": [int(message_id)],
            "options": self._send_options(schedule_date),
            "send_copy": False, "remove_caption": False})
        messages = raw.get("messages", [])
        if len(messages) != 1 or not messages[0]:
            raise TelegramError("OUTCOME_UNKNOWN", "Forwarding outcome is incomplete; inspect Telegram before retrying.")
        return await self._finalize_send(messages[0])

    async def pin(self, chat_id: str, message_id: str, unpin=False):
        query = {"@type": "unpinChatMessage" if unpin else "pinChatMessage", "chat_id": int(chat_id),
                 "message_id": int(message_id)}
        if not unpin:
            query.update(disable_notification=True, only_for_self=False)
        await self.request(query)

    async def poll(self, chat_id: str, question: str, options: list[str], is_anonymous=True, topic_id=None) -> Message:
        def formatted(text):
            return {"@type": "formattedText", "text": text, "entities": []}
        content = {"@type": "inputMessagePoll", "question": formatted(question),
            "options": [{"@type": "inputPollOption", "text": formatted(text), "media": None} for text in options],
            "description": formatted(""), "media": None, "is_anonymous": is_anonymous,
            "allows_multiple_answers": False, "allows_revoting": True, "members_only": False,
            "country_codes": [], "shuffle_options": False, "hide_results_until_closes": False,
            "type": {"@type": "inputPollTypeRegular", "allow_adding_options": False},
            "open_period": 0, "close_date": 0, "is_closed": False}
        raw = await self.request({"@type": "sendMessage", "chat_id": int(chat_id),
            "topic_id": {"@type": "messageTopicForum", "forum_topic_id": int(topic_id)} if topic_id else None,
            "reply_to": None, "reply_markup": None, "input_message_content": content,
            "options": {"@type": "messageSendOptions", "paid_message_star_count": 0, "allow_paid_broadcast": False}})
        return await self._finalize_send(raw)

    async def vote_poll(self, chat_id: str, message_id: str, option_ids: list[int]) -> dict:
        await self.request({"@type": "setPollAnswer", "chat_id": int(chat_id),
                            "message_id": int(message_id), "option_ids": option_ids})
        return {"profile_id": self.profile.id, "mode": "user", "chat_id": chat_id,
                "message_id": message_id, "poll_voted": True, "option_ids": option_ids}

    async def send_typing(self, chat_id: str, duration_seconds: float = 3.0, topic_id: str | None = None) -> dict:
        topic = {"@type": "messageTopicForum", "forum_topic_id": int(topic_id)} if topic_id else None
        end = asyncio.get_running_loop().time() + duration_seconds
        try:
            while True:
                await self.request({"@type": "sendChatAction", "chat_id": int(chat_id),
                                    "topic_id": topic, "business_connection_id": "",
                                    "action": {"@type": "chatActionTyping"}})
                remaining = end - asyncio.get_running_loop().time()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(4.0, remaining))
                if end - asyncio.get_running_loop().time() <= 0.01:
                    break
        finally:
            if self.client is not None:
                with anyio.CancelScope(shield=True):
                    try:
                        await asyncio.wait_for(
                            self.client.request({"@type": "sendChatAction", "chat_id": int(chat_id),
                                                 "topic_id": topic, "business_connection_id": "",
                                                 "action": {"@type": "chatActionCancel"}}),
                            timeout=2.0,
                        )
                    except (TimeoutError, TelegramError):
                        pass
        return {"profile_id": self.profile.id, "mode": "user", "chat_id": chat_id,
                "typed_seconds": duration_seconds}

    async def set_draft(self, chat_id: str, text: str | None, reply_to: str | None = None,
                        topic_id: str | None = None, *, parse_mode: str = "plain") -> dict:
        topic = {"@type": "messageTopicForum", "forum_topic_id": int(topic_id)} if topic_id else None
        if text is None:
            draft = None
        else:
            formatted = await self.formatted_text(text, parse_mode)
            draft = {
                "@type": "draftMessage",
                "reply_to": self._reply_to(reply_to),
                "date": int(time.time()),
                "content": {
                    "@type": "draftMessageContentText",
                    "text": formatted,
                    "link_preview_options": {"@type": "linkPreviewOptions", "is_disabled": True},
                },
                "effect_id": 0,
                "suggested_post_info": None,
            }
        await self.request({"@type": "setChatDraftMessage", "chat_id": int(chat_id),
                            "topic_id": topic, "draft_message": draft})
        return {"profile_id": self.profile.id, "mode": "user", "chat_id": chat_id,
                "cloud_draft": text is not None}

    @staticmethod
    def _normalize_sticker(raw: dict) -> dict:
        file_obj = raw.get("sticker") or {}
        remote_obj = file_obj.get("remote") or {}
        fmt = (raw.get("format") or {}).get("@type", "").removeprefix("stickerFormat").lower()
        return {
            "file_id": str(file_obj["id"]) if "id" in file_obj else "",
            "remote_id": remote_obj.get("id"),
            "set_id": str(raw["set_id"]) if "set_id" in raw else None,
            "emoji": raw.get("emoji", ""),
            "width": raw.get("width", 0),
            "height": raw.get("height", 0),
            "format": fmt or None,
        }

    async def recent_stickers(self, limit: int = 50) -> list[dict]:
        raw = await self.request({"@type": "getRecentStickers", "is_attached": False})
        return [self._normalize_sticker(s) for s in raw.get("stickers", [])[:limit]]

    async def search_stickers(self, query: str, limit: int = 20, chat_id: str | None = None) -> list[dict]:
        raw = await self.request({
            "@type": "getStickers",
            "sticker_type": {"@type": "stickerTypeRegular"},
            "query": query,
            "limit": limit,
            "chat_id": int(chat_id) if chat_id else 0,
        })
        return [self._normalize_sticker(s) for s in raw.get("stickers", [])[:limit]]

    async def sticker_sets(self) -> list[dict]:
        raw = await self.request({"@type": "getInstalledStickerSets",
                                  "sticker_type": {"@type": "stickerTypeRegular"}})
        return [{
            "set_id": str(s["id"]),
            "title": s.get("title", ""),
            "name": s.get("name", ""),
            "size": s.get("size", 0),
            "is_official": s.get("is_official", False),
        } for s in raw.get("sets", [])]

    async def sticker_set(self, set_id: str) -> dict:
        raw = await self.request({"@type": "getStickerSet", "set_id": int(set_id)})
        return {
            "set_id": str(raw["id"]),
            "title": raw.get("title", ""),
            "name": raw.get("name", ""),
            "stickers": [self._normalize_sticker(s) for s in raw.get("stickers", [])],
        }

    async def send_sticker(self, chat_id: str, sticker_id: str, emoji: str = "",
                           reply_to: str | None = None, topic_id: str | None = None,
                           *, schedule_date: int | None = None) -> Message:
        input_file = ({"@type": "inputFileId", "id": int(sticker_id)}
                      if re.fullmatch(r"\d+", sticker_id)
                      else {"@type": "inputFileRemote", "id": sticker_id})
        content = {
            "@type": "inputMessageSticker",
            "sticker": {"@type": "inputSticker", "sticker": input_file, "thumbnail": None,
                        "width": 0, "height": 0},
            "emoji": emoji,
        }
        raw = await self.request({
            "@type": "sendMessage",
            "chat_id": int(chat_id),
            "topic_id": {"@type": "messageTopicForum", "forum_topic_id": int(topic_id)} if topic_id else None,
            "reply_to": self._reply_to(reply_to),
            "options": self._send_options(schedule_date),
            "reply_markup": None,
            "input_message_content": content,
        })
        return await self._finalize_send(raw)

    async def close(self) -> None:
        if self.client:
            await self.client.close()
