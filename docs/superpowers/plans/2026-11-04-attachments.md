# Attachment download implementation plan

> **For agentic workers:** Use executing-plans inline. The user requested sequential continuation of the approved concept with progress updates.

**Goal:** Add profile authorization status, attachment metadata and explicit bounded TDLib downloads.

**Architecture:** A message and attachment index establish provenance; arbitrary file IDs are never accepted. Service checks read/download scopes before contacting Telegram. A filesystem helper copies from the managed TDLib cache to an explicitly allowed directory using directory descriptors, no symlink traversal and exclusive creation.

**Tech Stack:** Existing Python, MCP SDK 2.3.0, TDLib 1.8.69.

**Spec:** `../telegram-mcp-concept.md`, reading and data protection sections.

## Global constraints

- No live sending or permission/configuration changes.
- Keep private state and credentials out of development fixtures and tool responses.
- Download allowlists and destination roots default empty; limit defaults to 20 MiB.
- Personal downloads first; bot metadata works from its local index, bot download returns UNSUPPORTED_BY_MODE.
- Treat reported MIME as sender metadata, never execute or automatically open downloaded data.
- Sending media, reactions and topics remain later increments of the approved concept.

## Review focus

- Reject unallowed chats before any message/file fetch.
- Reject destination traversal/symlinks and existing files before network download.
- Bound unknown-size downloads, inspect actual cache size, remove partial output on failure.
- Never expose native cache paths or auth-state details such as phone numbers.
- Fix voice/video note normalization according to the pinned TDLib schema.

## Task 1: Status and attachments

Files: `config.py`, `media.py`, `adapters/tdlib.py`, `adapters/bot.py`, `service.py`, `server.py`; `tests/test_attachments.py`.

Interfaces: `Service.profile_status(profile_id)`, `Service.attachment_info(profile_id, chat_id, message_id, attachment_index)`, `Service.attachment_download(profile_id, chat_id, message_id, attachment_index, destination)`; adapter `status()` and `download(file_id, max_bytes) -> Path`.

- [x] Write tests for default denial, precise metadata, bounded downloads, exclusive output, cache containment, incomplete download, sanitized status, MCP registration and strict inputs.
- [x] Run tests and observe missing behavior.
- [x] Implement configuration roots relative to TOML, separate `download_chats`, normalized media metadata, TDLib bounded request and safe local copying.
- [x] Run full pytest and Ruff; review changes; update README and progress with actual verification.

## Initial evidence and decisions

- Baseline: clean tracked files at afa54de; untracked user document `docs/remote-gateway-concept.md` preserved.
- Fresh baseline: 68 tests passed.
- Live read-only authorization check returned authorizationStateReady. Current read/send/manage allowlists empty. No chat history fetched, no message sent.
- Official schema: https://github.com/tdlib/td/blob/4c6377aa7386c39217878a9a56d581922ad37ca4/td/generate/scheme/td_api.tl . downloadFile supports offset, limit and synchronous; its response can be incomplete even with synchronous=true.
