# Telegram MCP development record

- 2026-11-04: User approved starting implementation and giving progress updates while accepting corrections.
- Ruling: implement locally in a new project under outputs/telegram-mcp, on a new Git branch. There is no existing product repository to isolate.
- Ruling: use Python and official MCP SDK 2.3.0; implement TDLib through its JSON C ABI. TDLib reference revision: 4c6377aa7386c39217878a9a56d581922ad37ca4.
- Ruling: first delivery implements personal/bot core workflows; media/admin/remote transport remain tracked follow-ups. No live Telegram sending during development.
- Tasks 1–5: configuration, transport/auth, adapters, persistent operations and MCP/CLI implemented. Tests: 55 passed including modern/legacy stdio subprocesses; Ruff clean before packaging review.
- Ruling: terminal setup stores credentials in a private local JSON file and generates the TDLib database key. Environment variables still override the file. This keeps secrets out of Codex configuration; it is filesystem protection, not a system keyring.
- Ruling: personal mode is the primary profile. Permissions remain empty until the user chooses chats in local configuration. Terminal-only discover helps find IDs.
- TDLib official-source build completed successfully: 1.8.69, pinned revision 4c6377aa7386c39217878a9a56d581922ad37ca4. Native library is in native/lib/libtdjson.so. No account credentials have been requested or used.
- Final review: fresh independent reviewer completed; no critical findings. Four important issues (including SDK validation echo) reproduced and fixed with RED→GREEN regressions. Cancellation coverage includes asyncio, AnyIO, active native receive and state-lock lifetime.
- Ruling: an ambiguous empty TDLib history page returns incomplete=true with the same continuation, rather than claiming exhaustion. Cost: callers must stop automatic pagination and retry later; end-of-history can remain uncertain.
- Ruling: cancelled cleanup retains ownership until clients close; if a client cannot close, the state lock stays held for process lifetime. Cost: the process may need stopping before reuse; it prevents concurrent native database access.
- Ruling: historical event records retain their original contents after this server edits/deletes a bot message; current indexed history is reconciled. Cost: historical snapshots can differ from current chat state, as documented.
- Final minor (deferred): TDLib voice/video-note file metadata mapping; sanitized CLI handling of corrupt SQLite. Details: review-2026-11-04.md.

## Final verification, 2026-11-04

- Full suite: 64 passed, 0 failed; Ruff: all checks passed.
- Real MCP subprocess: modern and legacy protocol modes both passed; synthetic preview/commit wire workflow returned the same receipt with one adapter send.
- Wheel build succeeded; installation into a separate work/package-check directory and doctor entry point passed; pip check found no broken requirements.
- TDLib native build: target tdjson completed all 643 steps. Two independent native JSON clients returned version 1.8.69 and were destroyed successfully without account initialization.
- Native cancellation test: close task interrupted, subsequent close completed, native destruction confirmed.
- Doctor now detects the native library and reports personal credentials absent. Real login, chosen chat scopes and live Telegram acceptance remain unverified pending the user's terminal setup.
- Working repository is local on feat/telegram-mcp; no remote publication or Codex MCP configuration change was performed.
- Local MEMORY.md contains the project pointer and boundaries; no cloud memory write.

## Continuation: attachment downloads, 2026-11-04

- Starting HEAD: afa54de after 2189347; fresh baseline 68 tests passed. User's untracked `docs/remote-gateway-concept.md` was preserved.
- Live status checked without sending or reading chat history: personal TDLib session returned authorizationStateReady. read/send/manage allowlists remain empty. Local configuration and credentials were not changed.
- Added `telegram_profile_status` and terminal `status --profile personal`; report authorization and scopes without exposing account details or credentials.
- Added `telegram_attachment_info` for permitted messages in both modes, and explicit `telegram_attachment_download` for personal mode. File provenance is checked through profile/chat/message/index, never caller-provided file ID.
- Added separate `download_chats`, `download_roots` (both default empty) and `max_download_bytes` (20 MiB default). Download requires read plus download scope. Destination must be new and inside an existing configured directory; directory descriptors and O_NOFOLLOW prevent symlink traversal. Files are created with mode 0600.
- TDLib downloads use a byte limit; declared and actual size are checked. Incomplete downloads and cache paths outside the managed profile directory are rejected. Destination is removed on errors/cancellation. Source cache fragments may remain in TDLib.
- Ruling: serialize TDLib download requests per adapter so cancelling one transfer cannot cancel another request for the same file. Local copies run in worker threads; cancellation waits for their completion before closing/removing the destination.
- Fixed voiceNote/videoNote attachment IDs using the pinned TDLib schema. MIME/name are untrusted sender metadata; no automatic file execution/opening.
- Independent review found transfer cancellation, blocking disk I/O and relative root normalization issues; all reproduced RED then fixed GREEN. Additional AnyIO cancellation defect reproduced and fixed by shielding cleanup only.
- Verification in the project: 91 tests passed (68 existing + 23 new), Ruff clean, git diff --check clean. New installed CLI status returned authorized=true and all four chat scopes empty. Independent reviewer confirmed the final AnyIO correction. No Telegram MCP entry found in the user Codex config; registration was not changed. Baseline tests involving Python threads stalled in the restricted execution sandbox; the same original auth tests passed outside it. Full suite is run outside the sandbox with synthetic TDLib/Bot API responses.
- Scope of this increment: downloads and status. Media sending/albums, Bot API download, reactions/topics, unread/permalinks, subscriptions/drafts and administrator scopes remain tracked follow-ups. No real messages sent and no real attachments downloaded.

## Local completion 0.2, 2026-11-10

- User chose finishing the local MCP first; remote gateway excluded. Baseline 9287516, 104 tests. User's existing uncommitted notes, conversation guide, remote-gateway concept and private configuration backups preserved.
- Added immutable media snapshots and single-file/album preview→commit for personal and bot profiles, explicit upload roots/MIME signatures/size limits and original filenames. Public previews hide internal/source paths. Pending/uncertain operations keep permanent upload references; cancellation compensates snapshots created by workers. Bot attachment download now streams within the configured limit from indexed message provenance.
- Added chat ID/@username resolution, scoped unread pages, topics and reply threads, supported permalinks and bounded member search. Linked discussion groups require their own read permission before fetching thread history; all returned thread records are checked for profile/mode/chat scope.
- Added previewed ordinary reaction replacement/clear, single-message forwarding, pin/unpin and ordinary single-choice polls; optional forum topic IDs for text/media/forward/poll. Reactions need separate react_chats plus read. Forward source permission is rechecked before commit and on receipt retry. Paid reactions are never requested/removed.
- Added durable local text drafts and independent watches with explicit poll/ack. Draft commit only prepares preview; no automatic sending. Watches reopen allowed TDLib chats at startup and poll, never mark read, serialize creation/deletion, and retain unacknowledged delivered events across restart within seven-day retention. Bot API-inherent enumeration gaps are explicit UNSUPPORTED_BY_MODE, not placeholders.
- Fixed corrupt SQLite CLI traceback and state-lock leakage on sqlite initialization failure. Added private configuration-backup ignore pattern. No user settings, session migration, Codex registration or live Telegram messages/actions changed during this development.
- Independent task/final reviews reproduced and corrected pending snapshot retention, snapshot cancellation compensation, linked-discussion scope leak, additive TD reactions, missing openChat and startup-open retry. Defensive synthetic lifecycle interleaving test added; actual native effect reordering was not established.
- Verification in sanitized staging: 182 synthetic tests passed, Ruff clean; modern/legacy actual stdio subprocesses included. Wheel and original-project verification recorded in final verification document. Official pinned TDLib schema and Bot API sources used; no private corpus or external LLM provider used for Graphify.
- Scope ruling: this release completes local messaging workflows listed in docs/local-0.2.md. Group bans/invites/role changes, local speech transcription and remote hosting remain separate stages, not silently advertised as implemented.
