# Local MCP completion

> Execute sequential tasks with subagent-driven-development and review, preserving existing public APIs. User chose local MCP first; remote gateway excluded.

Goal: finish local files/albums, reactions, topics, unread, links, local drafts and persistent watches. Retain explicit unsupported responses for API-inherent gaps.
Spec: docs/reference-concept.md; current baseline 9287516.
Stack: Python, official MCP SDK 2.3.0, pinned TDLib 1.8.69 and Bot API.

Constraints: no live sending, no private config/state copies, no remote deployment, no cloud extraction. Preserve user docs and local-config backups. Use synthetic HTTP/TDLib fixtures, temporary databases, RED→GREEN and full tests. New write effects use immutable previews, existing reservation journal, stable idempotency keys, permission rechecks; no paid messages. New API requests must match work/td_api.tl or official Bot API docs.

## Task 1: Files and albums

Files: media_upload.py, adapters/tdlib.py, adapters/bot.py, tests/test_media_operations.py; config/service/server integration by coordinator.
Interfaces: snapshot_upload(config,path,kind)->dict, verify_upload(config,item)->Path; safe metadata kind/name/size/mime_type/sha256 plus internal snapshot path. send_media(chat_id,items,reply_to=None,topic_id=None)->list[Message] for both adapters. Bot download_bytes(file_id,max_bytes)->bytes. Upload roots empty by default, max_upload_bytes 20MiB. Albums 2–10, only photo/video together or all documents or all audio, no voice albums. Snapshot source no symlinks/nonregular/outside roots; private state denied as user source. Validate signature for explicit media modes; document accepts opaque bytes. Commit verifies snapshot hash before reservation; public preview must not expose cache/snapshot paths. Expired unreferenced upload snapshots cleaned.
- [x] Write failing tests for paths/size/MIME/snapshot change, multipart payload, final TDLib IDs, album outcomes and bot bounded download.
- [x] Implement, targeted and full tests; review.

## Task 2: Navigation and actions

Files: navigation.py (Service mixin), adapters/tdlib.py, adapters/bot.py, server_extensions.py, tests/test_navigation_actions.py.
Read interfaces: topics, thread history, message_link, unread, resolve exact IDs/username, members. All reads enforce allowlists before information exposure; global candidates filtered. Bot topics/thread/unread inherently unsupported; permalink derived only from getChat username or supported supergroup IDs. TD topics use tuple cursors bound to query/profile/chat.
Write preview interfaces: reaction_set (emoji or clear), forward (single explicit source), pin/unpin, poll creation. send/send_media accept optional topic ID. Separate react_chats; pins manage scope; source read scope rechecked on forward. Return receipts without message bodies. Enforce defaults, limits, errors; no change in read-mark semantics.
- [x] RED→GREEN service and transport tests covering denial, cursor scopes, newest-message/topic boundaries, repeat commit.
- [x] Review task.

## Task 3: Local workflows

Files: workflows.py, store.py, server_extensions.py, tests/test_workflows.py.
Drafts: stable UUID, store payload locally; create/list/delete; draft_commit prepares immutable existing preview, does not send; explicit send_commit. Mark committed draft as prepared; repeated prepare returns same live preview, expiry may prepare a new one only if old preview was never attempted. Never auto-send after restart. Check current permissions.
Watches: persistent exact profile/chat IDs and event types, create/list/delete/poll/ack. At-least-once events per watch until explicit ack. Independent cursor per watch; constrain ack to last delivered event. Restart/policy changes, empty/filtered pages and retention warnings tested. Watch create requires read scope; no implicit remote Telegram hooks or background process.
- [x] RED→GREEN tests with actual temporary SQLite and restart.
- [x] Review task.

## Task 4: Integration and acceptance

Files: service.py, server.py, config.py, cli.py, README, capability matrix, docs/progress.md. Register strict MCP schemas and annotations, typed structured responses. Sanitize corrupt SQLite CLI errors; test. Run full suite, Ruff, wheel/build and actual stdio; independent final review. Build graph artifacts from sanitized corpus and record honest token availability/provenance.
- [x] Finish integrations; update capability matrix and operational limitations.
- [x] Full verification and review, transfer guarded against concurrent edits, local commit.

Review focus: wrong-profile file IDs; change between preview/commit; partial multi-message outcome and cancellation; revoked cross-chat permissions; cursor/ack replay and expiry; sensitive upstream errors; bot capability claims; leaked local paths. Admin bans/invites/role changes and remote hosting require separate completed design and are not enabled in this local messaging release.

Implementation transferred and verified in the original project. See docs/review-local-2026-11-10.md and progress.md for evidence and scope rulings.
