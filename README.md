# Telegram Local MCP

Локальный MCP-сервер для работы с личным аккаунтом Telegram (через TDLib) и с ботами (через Bot API).

## Как это работает

* **Два режима профилей:** `user` (личный аккаунт через TDLib) и `bot` (Bot API).
* **Права по умолчанию закрыты:** в `config.local.toml` для каждого профиля задаются белые списки чатов (`read_chats`, `send_chats`, `manage_chats`, `download_chats`, `mark_read_chats`, `react_chats`) или `["*"]`.
* **Безопасная запись (`preview → commit`):** отправка текста/медиа/стикеров, редактирование, удаление, отметка прочтения и реакции сначала готовят preview, а выполняются отдельно через `telegram_send_commit` с `idempotency_key`.
* **Возможности:** переписка, медиа и альбомы, отложенные сообщения, цитирование и Markdown/HTML, облачные черновики, локальная расшифровка голосовых (`faster-whisper` / `whisper-cli`), ожидание серии входящих сообщений, анализ манеры отправки в чате, папки чатов, стикеры и опросы.

## Установка

Требуется Python 3.11+ и `libtdjson` (для личного аккаунта):

```bash
python -m venv .venv
.venv/bin/pip install -e .
cp config.example.toml config.local.toml
bash scripts/build-tdlib.sh
```

Для оффлайн-расшифровки голосовых дополнительно: `.venv/bin/pip install -e '.[transcribe]'` (также нужен `ffmpeg` в `PATH`).

## Подключение аккаунта

Получите `api_id` и `api_hash` на [my.telegram.org](https://my.telegram.org) и выполните настройку в терминале:

```bash
.venv/bin/telegram-mcp --config config.local.toml setup --profile personal
.venv/bin/telegram-mcp --config config.local.toml login --profile personal
.venv/bin/telegram-mcp --config config.local.toml discover --profile personal
```

Ключи сохраняются в `.state/credentials.json` (`0600`), затем внесите нужные ID чатов из `discover` в `config.local.toml`.

## Запуск и подключение к MCP-клиенту

```bash
# Проверка конфигурации и сессии
.venv/bin/telegram-mcp --config config.local.toml doctor
.venv/bin/telegram-mcp --config config.local.toml status --profile personal

# Обычный запуск (stdio)
.venv/bin/telegram-mcp --config config.local.toml serve

# Общий демон для нескольких клиентов одновременно (Unix-сокет .state/daemon.sock)
.venv/bin/telegram-mcp --config config.local.toml serve --daemon
```

Пример конфигурации для любого MCP-клиента (`stdio`):

```json
{
  "mcpServers": {
    "telegram-local": {
      "command": "/absolute/path/telegram-mcp/.venv/bin/telegram-mcp",
      "args": ["--config", "/absolute/path/telegram-mcp/config.local.toml", "serve"]
    }
  }
}
```

Если запущен `serve --daemon`, все последующие вызовы `serve` автоматически подключаются к нему без конфликта блокировок TDLib.
