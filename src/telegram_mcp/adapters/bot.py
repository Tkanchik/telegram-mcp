import json
import logging
import re
from contextlib import ExitStack

import httpx

from ..config import Profile
from ..errors import TelegramError, api_error
from ..media_upload import validate_items
from ..models import Chat, Message
from .common import timestamp


class BotAdapter:
    def __init__(self, profile: Profile, timeout: float = 30, client=None):
        self.profile = profile
        self.client = client or httpx.AsyncClient(timeout=timeout, follow_redirects=False)
        logging.getLogger("httpx").setLevel(logging.CRITICAL)
        logging.getLogger("httpcore").setLevel(logging.CRITICAL)

    async def call(self, method: str, data: dict) -> dict | list | bool:
        token = self.profile.secret("bot_token")
        try:
            response = await self.client.post(f"https://api.telegram.org/bot{token}/{method}", json=data)
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            raise TelegramError("NETWORK_ERROR", "Telegram Bot API request failed; outcome may be unknown.") from None
        if not isinstance(payload, dict) or not payload.get("ok"):
            payload = payload if isinstance(payload, dict) else {}
            raise api_error(payload.get("error_code", response.status_code),
                            payload.get("description", ""),
                            payload.get("parameters", {}).get("retry_after"))
        return payload["result"]

    def normalize(self, raw: dict, *, delivery: str = "received") -> Message:
        kind = next((k for k in ["document", "photo", "video", "audio", "voice", "sticker"]
                     if k in raw), "text")
        attachment = raw.get(kind)
        if isinstance(attachment, list):
            attachment = attachment[-1] if attachment else None
        attachments = []
        if isinstance(attachment, dict):
            attachments = [{k: attachment[k] for k in ["file_id", "file_size", "file_name", "mime_type"]
                            if k in attachment}]
        return Message(
            profile_id=self.profile.id, mode="bot", chat_id=str(raw["chat"]["id"]),
            message_id=str(raw["message_id"]), text=raw.get("text", raw.get("caption", "")),
            timestamp=timestamp(raw.get("date")),
            sender_id=str(raw["from"]["id"]) if raw.get("from") else None,
            content_type=kind, reply_to_message_id=str(raw["reply_to_message"]["message_id"])
            if raw.get("reply_to_message") else None,
            outgoing=delivery == "sent", delivery=delivery, attachments=attachments,
        )

    async def chat(self, chat_id: str) -> Chat:
        raw = await self.call("getChat", {"chat_id": chat_id})
        return Chat(profile_id=self.profile.id, mode="bot", chat_id=str(raw["id"]),
                    title=raw.get("title") or raw.get("first_name") or "Telegram chat",
                    type=raw["type"])

    async def status(self) -> dict:
        try:
            await self.call("getMe", {})
            return {"authorized": True}
        except TelegramError as error:
            if error.code != "AUTH_REQUIRED":
                raise
            return {"authorized": False}

    async def send_text(self, chat_id: str, text: str, reply_to: str | None, topic_id: str | None = None) -> Message:
        data = {"chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True}}
        if reply_to:
            data["reply_parameters"] = {"message_id": int(reply_to), "allow_sending_without_reply": False}
        if topic_id:
            data["message_thread_id"] = int(topic_id)
        return self.normalize(await self.call("sendMessage", data), delivery="sent")

    async def send_media(self, chat_id: str, items: list[dict], reply_to=None, topic_id=None) -> list[Message]:
        validate_items(items)
        data = {"chat_id": chat_id}
        if reply_to:
            data["reply_parameters"] = json.dumps({"message_id": int(reply_to),
                                                    "allow_sending_without_reply": False})
        if topic_id:
            data["message_thread_id"] = str(int(topic_id))
        album = len(items) > 1
        methods = {"photo": "sendPhoto", "video": "sendVideo", "audio": "sendAudio",
                   "voice": "sendVoice", "document": "sendDocument"}
        method = "sendMediaGroup" if album else methods[items[0]["kind"]]
        token = self.profile.secret("bot_token")
        try:
            with ExitStack() as stack:
                files, media = {}, []
                for index, item in enumerate(items):
                    key = f"media{index}" if album else item["kind"]
                    # httpx multipart requires synchronous handles to these bounded local snapshots.
                    stream = stack.enter_context(open(item["path"], "rb"))  # noqa: ASYNC230
                    files[key] = (item["name"], stream, item.get("mime_type", "application/octet-stream"))
                    if album:
                        entry = {"type": item["kind"], "media": f"attach://{key}",
                                 "caption": item.get("caption", "")}
                        if item["kind"] == "document":
                            entry["disable_content_type_detection"] = True
                        media.append(entry)
                if album:
                    data["media"] = json.dumps(media)
                else:
                    data["caption"] = items[0].get("caption", "")
                    if items[0]["kind"] == "document":
                        data["disable_content_type_detection"] = "true"
                response = await self.client.post(f"https://api.telegram.org/bot{token}/{method}",
                                                  data=data, files=files)
                payload = response.json()
        except OSError:
            raise TelegramError("PATH_DENIED", "Cannot access the prepared attachment.") from None
        except (httpx.HTTPError, ValueError):
            raise TelegramError("NETWORK_ERROR", "Telegram upload failed; outcome may be unknown.") from None
        if not isinstance(payload, dict) or not payload.get("ok"):
            payload = payload if isinstance(payload, dict) else {}
            raise api_error(payload.get("error_code", response.status_code), payload.get("description", ""),
                            payload.get("parameters", {}).get("retry_after"))
        raw = payload.get("result")
        if (album and (not isinstance(raw, list) or len(raw) != len(items))) or (not album and not isinstance(raw, dict)):
            raise TelegramError("OUTCOME_UNKNOWN", "Telegram upload outcome is incomplete; inspect history before retrying.")
        return [self.normalize(message, delivery="sent") for message in (raw if album else [raw])]

    async def download_bytes(self, file_id: str, max_bytes: int) -> bytes:
        if max_bytes < 1:
            raise TelegramError("INVALID_ARGUMENT", "The download limit must be positive.")
        raw = await self.call("getFile", {"file_id": file_id})
        path = raw.get("file_path") if isinstance(raw, dict) else None
        if not isinstance(path, str) or not re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_.-]+)+", path) or any(part in {".", ".."} for part in path.split("/")):
            raise TelegramError("PATH_DENIED", "Telegram returned an invalid file path.")
        if raw.get("file_size", 0) > max_bytes:
            raise TelegramError("MEDIA_TOO_LARGE", "Attachment exceeds the configured byte limit.")
        token = self.profile.secret("bot_token")
        try:
            async with self.client.stream("GET", f"https://api.telegram.org/file/bot{token}/{path}") as response:
                response.raise_for_status()
                result = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=min(65536, max_bytes + 1)):
                    if len(result) + len(chunk) > max_bytes:
                        raise TelegramError("MEDIA_TOO_LARGE", "Attachment exceeds the configured byte limit.")
                    result.extend(chunk)
                return bytes(result)
        except httpx.HTTPError:
            raise TelegramError("NETWORK_ERROR", "Telegram attachment download failed.") from None

    async def edit(self, chat_id: str, message_id: str, text: str) -> Message:
        raw = await self.call("editMessageText", {"chat_id": chat_id, "message_id": int(message_id),
                                                "text": text, "link_preview_options": {"is_disabled": True}})
        return self.normalize(raw, delivery="sent")

    async def delete(self, chat_id: str, message_id: str) -> dict:
        await self.call("deleteMessage", {"chat_id": chat_id, "message_id": int(message_id)})
        return {"profile_id": self.profile.id, "mode": "bot", "chat_id": chat_id,
                "message_id": message_id, "deleted": True}

    async def updates(self, offset: int) -> list[dict]:
        return await self.call("getUpdates", {"offset": offset, "limit": 100, "timeout": 0,
            "allowed_updates": ["message", "edited_message", "channel_post", "edited_channel_post"]})

    async def resolve(self, reference: str) -> list[Chat]:
        return [await self.chat(reference)]

    async def message_link(self, chat_id: str, message_id: str) -> dict:
        raw = await self.call("getChat", {"chat_id": chat_id})
        username = raw.get("username")
        if raw.get("type") in {"supergroup", "channel"} and username and re.fullmatch(r"[A-Za-z0-9_]+", username):
            return {"url": f"https://t.me/{username}/{int(message_id)}", "is_public": True}
        if raw.get("type") in {"supergroup", "channel"} and str(raw["id"]).startswith("-100"):
            return {"url": f"https://t.me/c/{str(raw['id'])[4:]}/{int(message_id)}", "is_public": False}
        raise TelegramError("UNSUPPORTED_BY_MODE", "This chat has no supported message permalink.")

    async def reaction(self, chat_id: str, message_id: str, emoji: str | None):
        await self.call("setMessageReaction", {"chat_id": chat_id, "message_id": int(message_id),
            "reaction": [{"type": "emoji", "emoji": emoji}] if emoji else [], "is_big": False})

    async def forward(self, chat_id: str, source_chat_id: str, message_id: str, topic_id=None) -> Message:
        data = {"chat_id": chat_id, "from_chat_id": source_chat_id, "message_id": int(message_id)}
        if topic_id:
            data["message_thread_id"] = int(topic_id)
        return self.normalize(await self.call("forwardMessage", data), delivery="sent")

    async def pin(self, chat_id: str, message_id: str, unpin=False):
        data = {"chat_id": chat_id, "message_id": int(message_id)}
        if not unpin:
            data["disable_notification"] = True
        await self.call("unpinChatMessage" if unpin else "pinChatMessage", data)

    async def poll(self, chat_id: str, question: str, options: list[str], is_anonymous=True, topic_id=None) -> Message:
        data = {"chat_id": chat_id, "question": question, "options": [{"text": option} for option in options],
                "is_anonymous": is_anonymous, "type": "regular", "allows_multiple_answers": False}
        if topic_id:
            data["message_thread_id"] = int(topic_id)
        return self.normalize(await self.call("sendPoll", data), delivery="sent")

    async def close(self) -> None:
        await self.client.aclose()
