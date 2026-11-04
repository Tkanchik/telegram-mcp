# Telegram MCP development record

- 2026-11-04: User approved starting implementation and giving progress updates while accepting corrections.
- Ruling: implement locally in a new project under outputs/telegram-mcp, on a new Git branch. There is no existing product repository to isolate.
- Ruling: use Python and official MCP SDK 2.3.0; implement TDLib through its JSON C ABI. TDLib reference revision: 4c6377aa7386c39217878a9a56d581922ad37ca4.
- Ruling: first delivery implements personal/bot core workflows; media/admin/remote transport remain tracked follow-ups. No live Telegram sending during development.
