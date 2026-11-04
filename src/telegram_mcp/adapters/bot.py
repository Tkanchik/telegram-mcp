import logging

import httpx

from ..config import Profile
from ..errors import TelegramError, api_error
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

    async def send_text(self, chat_id: str, text: str, reply_to: str | None) -> Message:
        data = {"chat_id": chat_id, "text": text, "link_preview_options": {"is_disabled": True}}
        if reply_to:
            data["reply_parameters"] = {"message_id": int(reply_to), "allow_sending_without_reply": False}
        return self.normalize(await self.call("sendMessage", data), delivery="sent")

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

    async def close(self) -> None:
        await self.client.aclose()
