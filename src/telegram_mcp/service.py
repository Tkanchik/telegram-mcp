import asyncio
import json
import os
import re
import tempfile
from pathlib import Path

import anyio

from .adapters.bot import BotAdapter
from .adapters.common import decode_cursor, encode_cursor
from .adapters.tdlib import TDAdapter
from .async_io import run_io
from .config import Config, private_directory
from .errors import TelegramError
from .media import copy_cached_file, destination_file
from .models import Chat, Message, Page
from .navigation import NavigationService, parse_schedule_date
from .store import Store
from .style import analyze_sending_style
from .workflows import WorkflowService


class Service(WorkflowService, NavigationService):
    def __init__(self, config: Config, adapters: dict | None = None):
        self.config = config
        self.profiles = {p.id: p for p in config.profiles}
        self.adapters = adapters if adapters is not None else {}
        self.store = Store(config.state_dir)
        self.store.prune()
        self._init_workflows()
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

    def _annotate_messages(self, profile_id: str, items: list[dict]) -> list[dict]:
        by_chat: dict[str, list[dict]] = {}
        for item in items:
            chat_id = item.get("chat_id")
            msg_id = item.get("message_id")
            if chat_id and msg_id:
                by_chat.setdefault(chat_id, []).append(item)
        for chat_id, group in by_chat.items():
            sent = self.store.sent_by_mcp_ids(profile_id, chat_id, [m["message_id"] for m in group])
            for item in group:
                if item["message_id"] in sent:
                    item["sent_by_mcp"] = True
                else:
                    item.setdefault("sent_by_mcp", False)
        return items

    def _annotate_message(self, profile_id: str, item: dict) -> dict:
        self._annotate_messages(profile_id, [item])
        return item

    def profiles_list(self) -> dict:
        return {"profiles": [{"profile_id": p.id, "mode": p.mode,
            "read_chats": p.read_chats, "send_chats": p.send_chats, "manage_chats": p.manage_chats,
            "download_chats": p.download_chats,
            "mark_read_chats": p.mark_read_chats,
            "react_chats": p.react_chats,
            "auto_commit_chats": p.auto_commit_chats,
            "connection": "started" if p.id in self.adapters else "not_started"}
            for p in self.profiles.values()]}

    async def profile_status(self, profile_id: str) -> dict:
        profile = self.profile(profile_id)
        status = await self.adapter(profile_id).status()
        return {"profile_id": profile_id, "mode": profile.mode, "authorized": status["authorized"],
                "read_chats": profile.read_chats, "send_chats": profile.send_chats,
                "manage_chats": profile.manage_chats, "download_chats": profile.download_chats,
                "mark_read_chats": profile.mark_read_chats, "react_chats": profile.react_chats,
                "auto_commit_chats": profile.auto_commit_chats}

    async def attachment_info(self, profile_id: str, chat_id: str, message_id: str,
                              attachment_index: int = 0) -> dict:
        message = await self.message(profile_id, chat_id, message_id)
        attachments = message["attachments"]
        if not 0 <= attachment_index < len(attachments):
            raise TelegramError("NOT_FOUND", "No attachment at this index in the specified message.")
        return {"profile_id": profile_id, "mode": self.profile(profile_id).mode,
                "chat_id": chat_id, "message_id": message_id, "attachment_index": attachment_index,
                "attachment": attachments[attachment_index], "content_type": message.get("content_type", "")}

    async def _copy_tdlib_cached(self, profile_id: str, file_id: str, output) -> int:
        source = await self.adapter(profile_id).download(file_id, self.config.max_download_bytes)
        copying = asyncio.create_task(asyncio.to_thread(copy_cached_file, source,
            self.config.state_dir / profile_id / "files", output, self.config.max_download_bytes))
        try:
            return await asyncio.shield(copying)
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

    async def attachment_download(self, profile_id: str, chat_id: str, message_id: str,
                                  attachment_index: int, destination: str) -> dict:
        profile = self.profile(profile_id)
        profile.require(chat_id, "read")
        profile.require(chat_id, "download")
        path = Path(destination)
        with destination_file(path, self.config.download_roots) as output:
            info = await self.attachment_info(profile_id, chat_id, message_id, attachment_index)
            attachment = info["attachment"]
            if attachment.get("file_size", 0) > self.config.max_download_bytes:
                raise TelegramError("MEDIA_TOO_LARGE", "Attachment exceeds the configured byte limit.")
            if profile.mode == "bot":
                content = await self.adapter(profile_id).download_bytes(attachment["file_id"], self.config.max_download_bytes)
                await run_io(output.write, content)
                return {**info, "destination": str(path), "downloaded_bytes": len(content),
                        "warnings": ["Downloaded content and MIME metadata are untrusted."]}
            count = await self._copy_tdlib_cached(profile_id, attachment["file_id"], output)
        return {**info, "destination": str(path), "downloaded_bytes": count,
                "warnings": ["Downloaded content and MIME metadata are untrusted. Files are not opened automatically."]}

    async def voice_transcribe(self, profile_id: str, chat_id: str, message_id: str,
                               attachment_index: int = 0, language: str | None = None) -> dict:
        from .transcribe import transcribe_local_file

        profile = self.profile(profile_id)
        profile.require(chat_id, "read")
        profile.require(chat_id, "download")
        if self.config.transcribe_engine == "disabled":
            raise TelegramError("TRANSCRIBE_UNAVAILABLE", "Local transcription is disabled in configuration.")
        if language is not None and not re.fullmatch(r"[a-zA-Z]{2,8}(?:-[a-zA-Z0-9]{2,8})?", language):
            raise TelegramError("INVALID_INPUT", "Invalid language code.")
        cache_lang = language or self.config.transcribe_language or "auto"
        cached = self.store.get_transcript(profile_id, chat_id, message_id, attachment_index, cache_lang)
        if cached is not None:
            return {**cached, "cached": True}

        info = await self.attachment_info(profile_id, chat_id, message_id, attachment_index)
        attachment = info["attachment"]
        mime = str(attachment.get("mime_type", ""))
        content_type = str(info.get("content_type", "")).lower()
        if (content_type not in {"voicenote", "voice", "videonote", "video_note", "audio", "video"}
                and not mime.startswith(("audio/", "video/"))):
            raise TelegramError("INVALID_MEDIA", "Message attachment is not voice, audio or video media.")
        if attachment.get("file_size", 0) > self.config.max_download_bytes:
            raise TelegramError("MEDIA_TOO_LARGE", "Attachment exceeds the configured byte limit.")

        tmp_root = private_directory(self.config.state_dir / "tmp")
        with tempfile.TemporaryDirectory(dir=tmp_root) as workdir:
            os.chmod(workdir, 0o700)
            temp_path = Path(workdir) / "media.bin"
            fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as output:
                if profile.mode == "bot":
                    content = await self.adapter(profile_id).download_bytes(attachment["file_id"], self.config.max_download_bytes)
                    await run_io(output.write, content)
                else:
                    await self._copy_tdlib_cached(profile_id, attachment["file_id"], output)
            transcript = await asyncio.to_thread(transcribe_local_file, temp_path, self.config, language)
        result = {
            "profile_id": profile_id,
            "mode": profile.mode,
            "chat_id": chat_id,
            "message_id": message_id,
            "attachment_index": attachment_index,
            "cached": False,
            **transcript,
        }
        self.store.put_transcript(profile_id, chat_id, message_id, attachment_index, cache_lang, result)
        return result

    async def send_typing(self, profile_id: str, chat_id: str, duration_seconds: float = 3.0,
                          topic_id: str | None = None) -> dict:
        profile = self.profile(profile_id)
        profile.require(chat_id, "send")
        if not 0.1 <= duration_seconds <= 15.0:
            raise TelegramError("INVALID_INPUT", "duration_seconds must be between 0.1 and 15.")
        if topic_id is not None and (not re.fullmatch(r"[1-9]\d{0,9}", topic_id) or int(topic_id) > 2147483647):
            raise TelegramError("INVALID_INPUT", "Invalid forum topic ID.")
        return await self.adapter(profile_id).send_typing(chat_id, duration_seconds, topic_id)

    async def chat(self, profile_id: str, chat_id: str) -> dict:
        self.profile(profile_id).require(chat_id, "read")
        chat = await self.adapter(profile_id).chat(chat_id)
        self.store.put_chat(chat)
        return chat.model_dump()

    async def chats(self, profile_id: str, limit: int, cursor: str | None, folder_id: int | None = None) -> Page:
        profile = self.profile(profile_id)
        if folder_id is not None and profile.mode == "bot":
            raise TelegramError("UNSUPPORTED_BY_MODE", "Bot API does not have chat folders.")
        if profile.mode == "user" and "*" in profile.read_chats:
            kwargs = {"folder_id": folder_id} if folder_id is not None else {}
            return await self.adapter(profile_id).chats(limit, cursor, **kwargs)
        scope = [profile_id, "allowed_chats", profile.read_chats, folder_id] if folder_id is not None else [profile_id, "allowed_chats", profile.read_chats]
        offset = int(decode_cursor(cursor, scope, 0))
        if offset < 0:
            raise TelegramError("INVALID_CURSOR", "Invalid chat offset.")
        if profile.mode == "bot":
            items = [c for c in self.store.chats(profile_id) if profile.permits(c["chat_id"], "read")]
        else:
            allowed_ids = profile.read_chats
            if folder_id is not None:
                folder_ids = set(await self.adapter(profile_id).folder_chat_ids(folder_id))
                allowed_ids = [cid for cid in allowed_ids if cid in folder_ids]
            items = [await self.chat(profile_id, c) for c in allowed_ids]
        return Page(items=items[offset:offset + limit], next_cursor=encode_cursor(scope, offset + limit)
                    if len(items) > offset + limit else None)

    async def messages(self, profile_id: str, chat_id: str, limit: int, cursor: str | None) -> Page:
        profile = self.profile(profile_id)
        profile.require(chat_id, "read")
        if profile.mode == "bot":
            page = self._bot_search(profile_id, "", [chat_id], limit, cursor)
        else:
            page = await self.adapter(profile_id).messages(chat_id, limit, cursor)
        self._annotate_messages(profile_id, page.items)
        return page

    async def style_profile(self, profile_id: str, chat_id: str, limit: int = 100,
                            burst_gap_seconds: float = 45.0, include_mcp_messages: bool = False) -> dict:
        profile = self.profile(profile_id)
        profile.require(chat_id, "read")
        if type(limit) is not int or not 10 <= limit <= 300:
            raise TelegramError("INVALID_INPUT", "limit must be between 10 and 300.")
        if not 5.0 <= burst_gap_seconds <= 300.0:
            raise TelegramError("INVALID_INPUT", "burst_gap_seconds must be between 5 and 300.")

        collected: dict[str, dict] = {}
        ordered_fallback: list[dict] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        warnings: list[str] = []
        incomplete = False

        for _ in range(10):
            remaining = limit - (len(collected) + len(ordered_fallback))
            if remaining <= 0:
                break
            page = await self.messages(profile_id, chat_id, min(50, remaining), cursor)
            for warning in page.warnings:
                if warning not in warnings:
                    warnings.append(warning)
            if page.incomplete:
                incomplete = True
            added = 0
            for item in page.items:
                mid = item.get("message_id")
                if mid:
                    if mid not in collected:
                        collected[mid] = item
                        added += 1
                else:
                    ordered_fallback.append(item)
                    added += 1
            if not page.next_cursor or page.incomplete or added == 0 or page.next_cursor in seen_cursors:
                break
            seen_cursors.add(page.next_cursor)
            cursor = page.next_cursor

        all_messages = [*collected.values(), *ordered_fallback]
        analysis = analyze_sending_style(
            all_messages,
            burst_gap_seconds=burst_gap_seconds,
            include_mcp_messages=include_mcp_messages,
        )
        return {
            "profile_id": profile_id,
            "mode": profile.mode,
            "chat_id": chat_id,
            **analysis,
            "incomplete": incomplete,
            "warnings": warnings,
        }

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
            page = self._bot_search(profile_id, query, [chat_id] if chat_id else profile.read_chats, limit, cursor)
            self._annotate_messages(profile_id, page.items)
            return page
        if chat_id or "*" in profile.read_chats:
            page = await self.adapter(profile_id).search(query, chat_id, limit, cursor)
            self._annotate_messages(profile_id, page.items)
            return page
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
        self._annotate_messages(profile_id, items)
        return Page(items=items, next_cursor=encode_cursor(scope, [index, subcursor])
                    if index < len(profile.read_chats) else None,
                    warnings=["Results are grouped by configured chat order, not globally by date."])

    async def message(self, profile_id: str, chat_id: str, message_id: str) -> dict:
        profile = self.profile(profile_id)
        profile.require(chat_id, "read")
        if profile.mode == "bot":
            return self._annotate_message(profile_id, self.store.indexed_message(profile_id, chat_id, message_id))
        return self._annotate_message(profile_id, (await self.adapter(profile_id).message(chat_id, message_id)).model_dump())

    def _require_operation(self, profile, chat_id: str, operation: str) -> None:
        action = {"send": "send", "media": "send", "edit": "manage", "delete": "manage",
                  "mark_read": "mark_read", "reaction": "react", "forward": "send",
                  "pin": "manage", "unpin": "manage", "poll": "send",
                  "sticker": "send", "poll_vote": "send"}.get(operation)
        if action is None:
            raise TelegramError("INVALID_INPUT", "Operation must be send, edit, delete or mark_read.")
        profile.require(chat_id, action)
        if operation == "mark_read":
            profile.require(chat_id, "read")
            if profile.mode != "user":
                raise TelegramError("UNSUPPORTED_BY_MODE", "Marking messages read requires a personal TDLib profile.")
        if operation in {"reaction", "poll_vote"}:
            profile.require(chat_id, "read")

    async def media_preview(self, profile_id: str, chat_id: str, attachments: list[dict],
                            text: str | None = None, message_id: str | None = None,
                            topic_id: str | None = None, *, parse_mode: str = "plain",
                            quote_text: str | None = None, schedule_date: int | str | None = None) -> dict:
        import time

        from .media_upload import cleanup_uploads, discard_upload, snapshot_upload

        profile = self.profile(profile_id)
        profile.require(chat_id, "send")
        if parse_mode not in {"plain", "markdown", "html"}:
            raise TelegramError("INVALID_INPUT", "parse_mode must be plain, markdown or html.")
        if quote_text is not None:
            if not message_id:
                raise TelegramError("INVALID_INPUT", "quote_text requires message_id.")
            if not isinstance(quote_text, str) or not quote_text.strip() or len(quote_text.encode("utf-16-le")) // 2 > 1024:
                raise TelegramError("INVALID_INPUT", "quote_text must contain 1–1024 UTF-16 units.")
        parsed_schedule = parse_schedule_date(schedule_date)
        if parsed_schedule is not None and profile.mode == "bot":
            raise TelegramError("UNSUPPORTED_BY_MODE", "Scheduled messages require a personal TDLib profile.")
        if not 1 <= len(attachments) <= 10:
            raise TelegramError("INVALID_INPUT", "Media requires 1–10 attachments.")
        if text and len(text.encode("utf-16-le")) // 2 > 1024:
            raise TelegramError("INVALID_INPUT", "Caption exceeds 1024 UTF-16 units.")
        kinds = {item.get("kind") for item in attachments}
        if not kinds <= {"document", "photo", "video", "audio", "voice"}:
            raise TelegramError("INVALID_INPUT", "Unsupported media kind.")
        if len(attachments) > 1 and not (kinds <= {"photo", "video"} or kinds in ({"document"}, {"audio"})):
            raise TelegramError("INVALID_INPUT", "Album must contain photos/videos, documents, or audio of one group.")
        chat = await self.adapter(profile_id).chat(chat_id)
        self.store.prune()
        refs = {item["path"] for row in self.store.db.execute("SELECT payload FROM previews")
                for item in json.loads(row[0]).get("attachments", [])}
        refs.update(path for row in self.store.db.execute(
            "SELECT kv.value FROM kv JOIN operations o ON kv.key='upload_refs:'||o.preview_id WHERE o.status='pending'")
                    for path in json.loads(row[0]))
        await run_io(cleanup_uploads, self.config, refs, time.time() - self.config.preview_ttl)
        snapshots = []
        try:
            for item in attachments:
                snapshots.append(await run_io(snapshot_upload, self.config, item["path"], item["kind"], on_cancel=discard_upload))
            payload = {"profile_id": profile_id, "mode": profile.mode, "chat_id": chat_id,
                       "chat_title": chat.title, "operation": "media", "text": text or "",
                       "message_id": message_id, "topic_id": topic_id, "parse_mode": parse_mode,
                       "quote_text": quote_text, "schedule_date": parsed_schedule, "attachments": snapshots}
            result = self.store.preview(payload, self.config.preview_ttl)
            return {**result, "attachments": [{k: item[k] for k in ("name", "kind", "size", "mime_type", "sha256")} for item in snapshots]}
        except BaseException:
            for item in snapshots:
                discard_upload(item)
            raise

    async def preview(self, profile_id: str, chat_id: str, operation: str,
                      text: str | None, message_id: str | None, topic_id: str | None = None,
                      *, parse_mode: str = "plain", quote_text: str | None = None,
                      schedule_date: int | str | None = None, auto_commit: bool = False) -> dict:
        profile = self.profile(profile_id)
        self._require_operation(profile, chat_id, operation)
        if auto_commit:
            profile.require(chat_id, "auto_commit")
        if parse_mode not in {"plain", "markdown", "html"}:
            raise TelegramError("INVALID_INPUT", "parse_mode must be plain, markdown or html.")
        if parse_mode != "plain" and operation not in {"send", "edit"}:
            raise TelegramError("INVALID_INPUT", "parse_mode is supported only for send and edit.")
        if quote_text is not None:
            if operation != "send" or not message_id:
                raise TelegramError("INVALID_INPUT", "quote_text requires operation='send' and message_id.")
            if not isinstance(quote_text, str) or not quote_text.strip() or len(quote_text.encode("utf-16-le")) // 2 > 1024:
                raise TelegramError("INVALID_INPUT", "quote_text must contain 1–1024 UTF-16 units.")
        parsed_schedule = parse_schedule_date(schedule_date)
        if parsed_schedule is not None:
            if operation != "send":
                raise TelegramError("INVALID_INPUT", "schedule_date is supported only for send.")
            if profile.mode == "bot":
                raise TelegramError("UNSUPPORTED_BY_MODE", "Scheduled messages require a personal TDLib profile.")
        if topic_id is not None and (operation != "send" or not re.fullmatch(r"[1-9]\d{0,9}", topic_id)
                                     or int(topic_id) > 2147483647):
            raise TelegramError("INVALID_INPUT", "Only sending accepts a valid forum topic ID.")
        if operation in {"send", "edit"} and (not text or not text.strip() or len(text.encode("utf-16-le")) // 2 > 4096):
            raise TelegramError("INVALID_INPUT", "Text must contain 1–4096 UTF-16 units.")
        if operation in {"edit", "delete"} and not message_id:
            raise TelegramError("INVALID_INPUT", "This operation requires message_id.")
        if operation == "mark_read":
            if text is not None or not message_id or not re.fullmatch(r"[1-9]\d{0,18}", message_id):
                raise TelegramError("INVALID_INPUT", "mark_read requires a positive exact message_id and no text.")
            await self.message(profile_id, chat_id, message_id)
        chat = await self.adapter(profile_id).chat(chat_id)
        payload = {"profile_id": profile_id, "mode": profile.mode, "chat_id": chat_id,
                   "chat_title": chat.title, "operation": operation, "text": text,
                   "message_id": message_id, "topic_id": topic_id}
        if parse_mode != "plain":
            payload["parse_mode"] = parse_mode
        if quote_text is not None:
            payload["quote_text"] = quote_text
        if parsed_schedule is not None:
            payload["schedule_date"] = parsed_schedule
        result = self.store.preview(payload, self.config.preview_ttl)
        if auto_commit:
            return await self.commit(result["preview_id"], f"auto:{result['preview_id']}")
        return result

    async def commit(self, preview_id: str, idempotency_key: str) -> dict:
        saved = self.store.operation(idempotency_key, preview_id)
        if saved:
            self._require_operation(self.profile(saved["profile_id"]), saved["chat_id"], saved["action"])
            if saved["status"] == "complete":
                receipt = json.loads(saved["receipt"])
                if saved["action"] in {"reaction", "forward", "pin", "unpin", "poll", "sticker", "poll_vote"}:
                    self.require_action_permissions(self.profile(saved["profile_id"]), saved["chat_id"], saved["action"], receipt)
                return receipt
            raise TelegramError("OUTCOME_UNKNOWN", "This operation was already attempted; inspect Telegram before creating a new preview.")
        payload = self.store.get_preview(preview_id)
        profile = self.profile(payload["profile_id"])
        self._require_operation(profile, payload["chat_id"], payload["operation"])
        if payload["operation"] in {"reaction", "forward", "pin", "unpin", "poll", "sticker", "poll_vote"}:
            self.require_action_permissions(profile, payload["chat_id"], payload["operation"], payload)
        if profile.mode != payload["mode"]:
            raise TelegramError("PROFILE_CHANGED", "Profile changed; prepare a new preview.")
        adapter = self.adapter(profile.id)
        if payload["operation"] == "media":
            from .media_upload import verify_upload
            for item in payload["attachments"]:
                await run_io(verify_upload, self.config, item)
            if self.store.operation(idempotency_key, preview_id):
                return await self.commit(preview_id, idempotency_key)
            self._require_operation(self.profile(profile.id), payload["chat_id"], payload["operation"])
        self.store.reserve(idempotency_key, preview_id, payload)
        if payload["operation"] == "send":
            args = [payload["chat_id"], payload["text"], payload["message_id"]]
            if payload.get("topic_id") is not None:
                args.append(payload["topic_id"])
            kwargs = {}
            if payload.get("parse_mode", "plain") != "plain":
                kwargs["parse_mode"] = payload["parse_mode"]
            if payload.get("quote_text") is not None:
                kwargs["quote_text"] = payload["quote_text"]
            if payload.get("schedule_date") is not None:
                kwargs["schedule_date"] = payload["schedule_date"]
            result = (await adapter.send_text(*args, **kwargs)).model_dump()
        elif payload["operation"] == "edit":
            kwargs = {"parse_mode": payload["parse_mode"]} if payload.get("parse_mode", "plain") != "plain" else {}
            result = (await adapter.edit(payload["chat_id"], payload["message_id"], payload["text"], **kwargs)).model_dump()
        elif payload["operation"] == "mark_read":
            result = await adapter.mark_read(payload["chat_id"], payload["message_id"])
        elif payload["operation"] == "media":
            items = [{**item, "caption": payload["text"] if i == 0 else ""}
                     for i, item in enumerate(payload["attachments"])]
            kwargs = {}
            if payload.get("parse_mode", "plain") != "plain":
                kwargs["parse_mode"] = payload["parse_mode"]
            if payload.get("quote_text") is not None:
                kwargs["quote_text"] = payload["quote_text"]
            if payload.get("schedule_date") is not None:
                kwargs["schedule_date"] = payload["schedule_date"]
            messages = await adapter.send_media(payload["chat_id"], items, payload["message_id"], payload.get("topic_id"), **kwargs)
            result = {"profile_id": profile.id, "mode": profile.mode, "chat_id": payload["chat_id"],
                      "message_id": messages[0].message_id, "delivery": messages[0].delivery,
                      "messages": [{"message_id": m.message_id, "delivery": m.delivery} for m in messages]}
        elif payload["operation"] in {"reaction", "forward", "pin", "unpin", "poll", "sticker", "poll_vote"}:
            result = await self.execute_action(payload)
        else:
            result = await adapter.delete(payload["chat_id"], payload["message_id"])

        if payload["operation"] in {"send", "edit", "media", "forward", "poll", "sticker"}:
            sent_ids = ([m["message_id"] for m in result.get("messages", [])]
                        if "messages" in result else [result.get("message_id")])
            self.store.mark_sent_by_mcp(profile.id, payload["chat_id"], [mid for mid in sent_ids if mid])

        if profile.mode == "bot" and payload["operation"] in {"edit", "delete"}:
            self.store.reconcile(profile.id, payload["chat_id"], payload["message_id"],
                                 result if payload["operation"] == "edit" else None)
        receipt = {k: result[k] for k in ["profile_id", "mode", "chat_id", "message_id", "delivery", "deleted", "read", "messages", "source_chat_id", "reaction_updated", "pinned", "poll_voted"]
                   if k in result}
        receipt["operation"] = payload["operation"]
        self.store.complete(idempotency_key, receipt)
        return receipt

    def on_message(self, message: Message, source=None, kind="message") -> None:
        profile = self.profiles.get(message.profile_id)
        if profile and profile.permits(message.chat_id, "read"):
            if message.message_id and message.message_id in self.store.sent_by_mcp_ids(
                message.profile_id, message.chat_id, [message.message_id]
            ):
                message = message.model_copy(update={"sent_by_mcp": True})
            self.store.add_message(message, source=source, kind=kind)
            if kind == "message":
                self._notify_chat_waiters(message.profile_id, message.chat_id)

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
        items = [r for r in rows if profile.permits(r["chat_id"], "read")]
        self._annotate_messages(profile_id, [item["message"] for item in items])
        return {"profile_id": profile_id, "mode": profile.mode,
                "items": items,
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
