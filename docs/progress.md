# Telegram MCP development record

- 2026-11-04: User approved starting implementation and giving progress updates while accepting corrections.
- Ruling: implement locally in a new project under outputs/telegram-mcp, on a new Git branch. There is no existing product repository to isolate.
- Ruling: use Python and official MCP SDK 2.3.0; implement TDLib through its JSON C ABI. TDLib reference revision: 4c6377aa7386c39217878a9a56d581922ad37ca4.
- Ruling: first delivery implements personal/bot core workflows; media/admin/remote transport remain tracked follow-ups. No live Telegram sending during development.
- Tasks 1–5: configuration, transport/auth, adapters, persistent operations and MCP/CLI implemented. Tests: 55 passed including modern/legacy stdio subprocesses; Ruff clean before packaging review.
- Ruling: terminal setup stores credentials in a private local JSON file and generates the TDLib database key. Environment variables still override the file. This keeps secrets out of Codex configuration; it is filesystem protection, not a system keyring.
- Ruling: personal mode is the primary profile. Permissions remain empty until the user chooses chats in local configuration. Terminal-only discover helps find IDs.
- TDLib official-source build is in progress; no account credentials have been requested or used.
