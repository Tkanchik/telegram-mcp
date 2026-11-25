import fcntl
import hashlib
import json
import os
import secrets
import sqlite3
import time
from pathlib import Path

from .config import private_directory
from .errors import TelegramError
from .models import Chat, Message


class Store:
    def __init__(self, directory: Path):
        private_directory(directory)
        self._closed = False
        lock_path = directory / "server.lock"
        flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW
        self._lock = os.open(lock_path, flags, 0o600)
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self._lock)
            raise TelegramError("STATE_BUSY", "Another server or login is using this state directory.") from None
        path = directory / "state.sqlite"
        if path.is_symlink():
            self.close()
            raise TelegramError("CONFIG_ERROR", "State database must not be a symbolic link.")
        try:
            self._open_database(path)
        except sqlite3.Error:
            self.close()
            raise TelegramError("STATE_ERROR", "Cannot open the local state database; preserve it and check its integrity.") from None

    def _open_database(self, path: Path) -> None:
        self.db = sqlite3.connect(path, isolation_level=None)
        os.chmod(path, 0o600)
        self.db.row_factory = sqlite3.Row
        self.db.create_function("casefold", 1, lambda s: s.casefold())
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS previews (
                id TEXT PRIMARY KEY, payload TEXT NOT NULL, expires REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS operations (
                key TEXT PRIMARY KEY, preview_id TEXT UNIQUE NOT NULL,
                profile_id TEXT NOT NULL, chat_id TEXT NOT NULL, action TEXT NOT NULL,
                payload_hash TEXT NOT NULL, status TEXT NOT NULL, receipt TEXT);
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, profile_id TEXT NOT NULL,
                chat_id TEXT NOT NULL, kind TEXT NOT NULL, source TEXT UNIQUE,
                body TEXT NOT NULL, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS messages (
                profile_id TEXT NOT NULL, chat_id TEXT NOT NULL, message_id TEXT NOT NULL,
                text TEXT NOT NULL, body TEXT NOT NULL, created REAL NOT NULL,
                PRIMARY KEY (profile_id, chat_id, message_id));
            CREATE TABLE IF NOT EXISTS chats (
                profile_id TEXT NOT NULL, chat_id TEXT NOT NULL, body TEXT NOT NULL,
                PRIMARY KEY (profile_id, chat_id));
            CREATE TABLE IF NOT EXISTS mcp_messages (
                profile_id TEXT NOT NULL, chat_id TEXT NOT NULL, message_id TEXT NOT NULL,
                created REAL NOT NULL, PRIMARY KEY (profile_id, chat_id, message_id));
            CREATE TABLE IF NOT EXISTS transcripts (
                profile_id TEXT NOT NULL, chat_id TEXT NOT NULL, message_id TEXT NOT NULL,
                attachment_index INTEGER NOT NULL, language TEXT NOT NULL,
                body TEXT NOT NULL, created REAL NOT NULL,
                PRIMARY KEY (profile_id, chat_id, message_id, attachment_index, language));
            CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if hasattr(self, "db"):
            self.db.close()
        os.close(self._lock)

    def prune(self, retention_days: int = 7) -> None:
        now = time.time()
        self.db.execute("DELETE FROM previews WHERE expires < ?", (now,))
        cutoff = now - retention_days * 86400
        for table in ("events", "messages", "transcripts"):
            self.db.execute(f"DELETE FROM {table} WHERE created < ?", (cutoff,))

    def preview(self, payload: dict, ttl: int) -> dict:
        self.prune()
        preview_id = secrets.token_urlsafe(24)
        expires = time.time() + ttl
        self.db.execute("INSERT INTO previews VALUES (?,?,?)",
                        (preview_id, json.dumps(payload), expires))
        return {"preview_id": preview_id, "expires_at": expires, **payload}

    def get_preview(self, preview_id: str) -> dict:
        row = self.db.execute("SELECT * FROM previews WHERE id=?", (preview_id,)).fetchone()
        if row is None or row["expires"] < time.time():
            raise TelegramError("PREVIEW_EXPIRED", "Prepare a new preview before committing.")
        return json.loads(row["payload"])

    def operation(self, key: str, preview_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM operations WHERE key=?", (key,)).fetchone()
        if row is None:
            return None
        if row["preview_id"] != preview_id:
            raise TelegramError("IDEMPOTENCY_CONFLICT", "This key belongs to a different preview.")
        return dict(row)

    def reserve(self, key: str, preview_id: str, payload: dict) -> None:
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        try:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("INSERT INTO operations VALUES (?,?,?,?,?,?,?,NULL)",
                (key, preview_id, payload["profile_id"], payload["chat_id"],
                 payload["operation"], digest, "pending"))
            if payload.get("attachments"):
                self.db.execute("INSERT INTO kv VALUES (?,?)", (f"upload_refs:{preview_id}",
                    json.dumps([item["path"] for item in payload["attachments"]])))
            self.db.execute("COMMIT")
        except sqlite3.IntegrityError:
            self.db.execute("ROLLBACK")
            raise TelegramError("PREVIEW_USED", "This preview was already committed; use the original key to inspect its result.") from None
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def complete(self, key: str, receipt: dict) -> None:
        self.db.execute("UPDATE operations SET status='complete', receipt=? WHERE key=?",
                        (json.dumps(receipt), key))

    def reconcile(self, profile_id: str, chat_id: str, message_id: str,
                  replacement: dict | None) -> None:
        if replacement is None:
            self.db.execute("DELETE FROM messages WHERE profile_id=? AND chat_id=? AND message_id=?",
                            (profile_id, chat_id, message_id))
        else:
            self.db.execute("UPDATE messages SET text=?,body=? WHERE profile_id=? AND chat_id=? AND message_id=?",
                (replacement["text"], json.dumps(replacement), profile_id, chat_id, message_id))

    def put_chat(self, chat: Chat) -> None:
        self.db.execute("INSERT OR REPLACE INTO chats VALUES (?,?,?)",
                        (chat.profile_id, chat.chat_id, chat.model_dump_json()))

    def chats(self, profile_id: str) -> list[dict]:
        rows = self.db.execute("SELECT body FROM chats WHERE profile_id=? ORDER BY chat_id", (profile_id,))
        return [json.loads(row[0]) for row in rows]

    def add_message(self, message: Message, *, source: str | None = None, kind="message") -> None:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            if source and self.db.execute("SELECT 1 FROM events WHERE source=?", (source,)).fetchone():
                self.db.execute("COMMIT")
                return
            self.db.execute("INSERT OR REPLACE INTO messages VALUES (?,?,?,?,?,?)", (
                message.profile_id, message.chat_id, message.message_id, message.text,
                message.model_dump_json(), time.time()))
            self.db.execute("INSERT INTO events(profile_id,chat_id,kind,source,body,created) VALUES (?,?,?,?,?,?)", (
                message.profile_id, message.chat_id, kind, source, message.model_dump_json(), time.time()))
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def events(self, profile_id: str, after: int, limit: int) -> list[dict]:
        rows = self.db.execute("SELECT * FROM events WHERE profile_id=? AND id>? ORDER BY id LIMIT ?",
                               (profile_id, after, limit))
        return [{"event_id": row["id"], "chat_id": row["chat_id"], "kind": row["kind"],
                 "message": json.loads(row["body"])} for row in rows]

    def indexed_messages(self, profile_id: str, chat_ids: list[str], query: str,
                         before: int, limit: int) -> list[dict]:
        clauses = ["profile_id=?", "instr(casefold(text),casefold(?))>0", "rowid<?"]
        params: list = [profile_id, query, before]
        if "*" not in chat_ids:
            if not chat_ids:
                return []
            clauses.append("chat_id IN (" + ",".join("?" for _ in chat_ids) + ")")
            params.extend(chat_ids)
        rows = self.db.execute("SELECT rowid,body FROM messages WHERE " + " AND ".join(clauses)
                               + " ORDER BY rowid DESC LIMIT ?", [*params, limit])
        return [{"index_id": row[0], "message": json.loads(row[1])} for row in rows]

    def indexed_message(self, profile_id: str, chat_id: str, message_id: str) -> dict:
        row = self.db.execute("SELECT body FROM messages WHERE profile_id=? AND chat_id=? AND message_id=?",
                              (profile_id, chat_id, message_id)).fetchone()
        if not row:
            raise TelegramError("NOT_FOUND", "Message is not in the bot's local index.")
        return json.loads(row[0])

    def offset(self, profile_id: str) -> int:
        row = self.db.execute("SELECT value FROM kv WHERE key=?", (f"bot:{profile_id}",)).fetchone()
        return int(row[0]) if row else 0

    def set_offset(self, profile_id: str, value: int) -> None:
        self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (f"bot:{profile_id}", str(value)))

    def mark_sent_by_mcp(self, profile_id: str, chat_id: str, message_ids: list[str]) -> None:
        now = time.time()
        for message_id in message_ids:
            if message_id:
                self.db.execute(
                    "INSERT OR IGNORE INTO mcp_messages VALUES (?,?,?,?)",
                    (profile_id, chat_id, str(message_id), now),
                )

    def sent_by_mcp_ids(self, profile_id: str, chat_id: str, message_ids: list[str]) -> set[str]:
        unique = [str(m) for m in dict.fromkeys(message_ids) if m]
        if not unique:
            return set()
        placeholders = ",".join("?" for _ in unique)
        rows = self.db.execute(
            f"SELECT message_id FROM mcp_messages WHERE profile_id=? AND chat_id=? AND message_id IN ({placeholders})",
            [profile_id, chat_id, *unique],
        )
        return {row[0] for row in rows}

    def get_transcript(self, profile_id: str, chat_id: str, message_id: str,
                       attachment_index: int, language: str) -> dict | None:
        row = self.db.execute(
            "SELECT body FROM transcripts WHERE profile_id=? AND chat_id=? AND message_id=? AND attachment_index=? AND language=?",
            (profile_id, chat_id, message_id, attachment_index, language),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def put_transcript(self, profile_id: str, chat_id: str, message_id: str,
                       attachment_index: int, language: str, body: dict) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO transcripts VALUES (?,?,?,?,?,?,?)",
            (profile_id, chat_id, message_id, attachment_index, language, json.dumps(body), time.time()),
        )
