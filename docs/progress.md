# Telegram MCP development record

- 2026-11-04: User approved starting implementation and giving progress updates while accepting corrections.
- Ruling: implement locally in a new project under outputs/telegram-mcp, on a new Git branch. There is no existing product repository to isolate.
- Ruling: use Python and official MCP SDK 2.3.0; implement TDLib through its JSON C ABI. TDLib reference revision: 4c6377aa7386c39217878a9a56d581922ad37ca4.
- Ruling: first delivery implements personal/bot core workflows; media/admin/remote transport remain tracked follow-ups. No live Telegram sending during development.
- Tasks 1–5: configuration, transport/auth, adapters, persistent operations and MCP/CLI implemented. Tests: 55 passed including modern/legacy stdio subprocesses; Ruff clean before packaging review.
- Ruling: terminal setup stores credentials in a private local JSON file and generates the TDLib database key. Environment variables still override the file. This keeps secrets out of Codex configuration; it is filesystem protection, not a system keyring.
- Ruling: personal mode is the primary profile. Permissions remain empty until the user chooses chats in local configuration. Terminal-only discover helps find IDs.
- TDLib official-source build is in progress; no account credentials have been requested or used.
- Final review: fresh independent reviewer completed; no critical findings. Four important issues (including SDK validation echo) reproduced and fixed with RED→GREEN regressions. Cancellation coverage includes asyncio, AnyIO, active native receive and state-lock lifetime.
- Ruling: an ambiguous empty TDLib history page returns incomplete=true with the same continuation, rather than claiming exhaustion. Cost: callers must stop automatic pagination and retry later; end-of-history can remain uncertain.
- Ruling: cancelled cleanup retains ownership until clients close; if a client cannot close, the state lock stays held for process lifetime. Cost: the process may need stopping before reuse; it prevents concurrent native database access.
- Ruling: historical event records retain their original contents after this server edits/deletes a bot message; current indexed history is reconciled. Cost: historical snapshots can differ from current chat state, as documented.
- Final minor (deferred): TDLib voice/video-note file metadata mapping; sanitized CLI handling of corrupt SQLite. Details: review-2026-11-04.md.
