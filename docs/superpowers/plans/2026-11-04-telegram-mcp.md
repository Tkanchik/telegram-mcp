# Telegram MCP Implementation Plan

> **For agentic workers:** Use executing-plans to implement this plan task by task. The user explicitly requested implementation now with progress updates and corrections during work.

**Goal:** Build a usable local MCP server for Telegram personal accounts and bots, with interactive login outside MCP, scoped reading, and previewed text sending.

**Architecture:** Python MCP SDK 2.3.0 handles stdio. TDLib JSON C interface and Bot API adapters implement a shared async interface. Configuration enforces per-profile chat allowlists; SQLite persists previews, send reservations, bot updates and event cursors.

**Tech Stack:** Python >=3.11, mcp==2.3.0, httpx, SQLite, TDLib shared library.

**Spec:** ../telegram-mcp-concept.md in the parent outputs directory.

## Global Constraints

- Local stdio; no HTTP listener or deployment in this iteration.
- Credentials and login codes never appear in MCP tools or logs.
- Stable profile/chat/message IDs; no implicit selection by display name.
- Chat allowlist applies before reads, search, events and writes.
- Sending requires an immutable expiring preview and persistent idempotency reservation.
- No live messages are sent during development.

## Review Focus

- Crash or timeout between Telegram accepting a message and storing its result must not cause automatic resend.
- Reusing an idempotency key for different payloads must fail.
- Global search and incoming events must not leak disallowed chats.
- TDLib callbacks may race, fail or arrive after timeout; pending requests must be released.
- Secrets, private paths and raw Telegram errors must not leak through protocol or CLI errors.

## Tasks

### Task 1: Configuration and policy

Files: `config.py`, `errors.py`, `models.py`, tests.
Interface: `load_config(Path) -> Config`; `Profile.require(chat_id, action)`; structured `TelegramError`.
- [ ] RED: reject duplicate profiles, unknown keys, unsafe state directory and unallowed writes; preserve large IDs as strings.
- [ ] GREEN: implement strict configuration, environment variable references and normalized result models.
- [ ] Verify targeted tests and commit.

### Task 2: TDLib transport and interactive authorization

Files: `tdjson.py`, `auth.py`, transport tests.
Interface: async `request(dict) -> dict`, `start()`, `close()`, update callback; terminal-only `login`.
- [ ] RED: correlate @extra replies, handle timeout/error, route updates in order and close pending requests.
- [ ] GREEN: ctypes receiver loop, independent client per profile, error translation, TDLib login state machine.
- [ ] Verify tests and a real stdio/native-library diagnostic where dependencies permit; commit.

### Task 3: Telegram adapters

Files: `adapters/tdlib.py`, `adapters/bot.py`, adapter tests.
Interface: `status`, `chats`, `chat`, `messages`, `search`, `message`, `send_text`, `edit`, `delete`, `poll_updates`, `close`.
- [ ] RED: Telegram request schema fixtures, normalization, pagination and Bot API errors; no bot historical-search claims.
- [ ] GREEN: implement requests using checked official schemas, include final-send update handling for TDLib.
- [ ] Verify controlled HTTP and TDLib responses; commit.

### Task 4: Persistent previews and service

Files: `store.py`, `service.py`, service tests.
Interface: `Service` exposes profile-scoped read/write workflows; store reserves sends atomically.
- [ ] RED: denied global search, expired previews, changed policies, concurrent commit, changed payload/key, uncertain outcome and restart recovery.
- [ ] GREEN: SQLite transactions, allowlist filtering, short-lived previews, read/write wrappers and event pagination.
- [ ] Verify tests with real temporary SQLite and fake external adapters; commit.

### Task 5: MCP and CLI

Files: `server.py`, `cli.py`, MCP integration tests.
Interface: `build_server(Service) -> MCPServer`; `telegram-mcp serve/login/doctor`.
- [ ] RED: real MCP client lists/calls tools, resources and prompts; invalid inputs cause protocol errors, secrets stay absent.
- [ ] GREEN: register typed tools, resources, prompts and terminal CLI; configure lazy adapter startup.
- [ ] Verify in-memory MCP and actual stdio subprocess initialization/call/shutdown; commit.

### Task 6: Packaging and review

Files: README, example config, build/install helpers, progress record.
- [ ] Document implemented capability matrix, login, TDLib setup, Codex config and unimplemented design features.
- [ ] Run full tests, lint, package build and installed entry point; capture exact results.
- [ ] Dispatch one fresh final reviewer per executing-plans; fix important findings with regression tests.

## Scope ruling

The approved concept describes the full target. This first implementation prioritizes working profiles, read/search, text preview/send/reply, edit/delete, and incoming events. Media, topics, administration and remote hosting remain explicit follow-up tasks rather than placeholder tools. Personal login needs the user's Telegram API credentials and terminal interaction; development uses synthetic fixtures and performs no live sending.
