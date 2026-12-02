# telegram-mcp

Удалённый MCP-сервер для **твоего** Telegram-аккаунта. Он держит MTProto-сессию онлайн 24/7 и даёт ChatGPT, Cursor, Claude, Grok, Dots, Muse, OpenBot и любому другому MCP-клиенту читать личку, группы и каналы и отвечать от твоего имени: текст, GIF, файлы, реакции.

Один деплой — один аккаунт. Друг поднимает свою копию и вставляет свою сессию.

[![Deploy on Railway](https://railway.com/button.svg)](https://railway.com/new/template?template=https://github.com/iarrom/telegram-mcp)

## Что умеет

| Инструмент | Действие |
| --- | --- |
| `list_dialogs` | Список личных чатов, групп и каналов, включая непрочитанные |
| `get_messages` | История одного чата |
| `search_messages` | Поиск по чату или по всему аккаунту |
| `send_message` | Текст или ответ на сообщение |
| `send_gif` | GIF по фразе или по прямой ссылке |
| `send_file` | Файл по http(s)-ссылке, до 20 МБ |
| `react_to_message` | Реакция на сообщение |
| `mark_as_read` | Отметить чат прочитанным |

Входящие сообщения можно пересылать дальше: если задан `WEBHOOK_URL`, сервер делает `POST` с JSON. Так внешний агент узнаёт о новых сообщениях и сам решает, когда писать.

## Запуск за три минуты

1. Открой [my.telegram.org](https://my.telegram.org), создай приложение и сохрани `api_id` и `api_hash`.
2. На своём компьютере, не на сервере, получи строку сессии. Код входа Telegram часто не приходит на датацентровые IP.

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   python scripts/generate_session.py
   ```

   Скрипт спросит телефон, код из Telegram и пароль 2FA, если он есть. Напечатанную строку никому не отправляй: это полный доступ к аккаунту.
3. Нажми **Deploy on Railway** (или в Railway: New Project → Deploy from GitHub → `iarrom/telegram-mcp`) и задай переменные:

   | Переменная | Обязательна | Смысл |
   | --- | --- | --- |
   | `TG_API_ID` | да | Число с my.telegram.org |
   | `TG_API_HASH` | да | Строка с my.telegram.org |
   | `TG_SESSION_STRING` | да | Результат `generate_session.py` |
   | `MCP_AUTH_TOKEN` | да | Свой секрет от 16 символов. Его же вставляешь в MCP-клиент |
   | `PUBLIC_BASE_URL` | нет | Публичный `https://…` адрес сервиса, без `/mcp` |
   | `WEBHOOK_URL` | нет | Куда слать входящие сообщения |
   | `WEBHOOK_SECRET` | нет | Уходит заголовком `X-Webhook-Secret` |
   | `RATE_LIMIT_PER_MINUTE` | нет | Лимит отправок, по умолчанию 12 |
   | `MIN_SEND_INTERVAL_SECONDS` | нет | Пауза между отправками, по умолчанию 2 |

Дождись деплоя и открой `https://<твой-домен>/health`. Ответ `telegram_connected: true` значит, что аккаунт онлайн. MCP-адрес: `https://<твой-домен>/mcp`.

Railway держит контейнер включённым постоянно. Ориентир по цене — около $5 в месяц. Vercel и Netlify не подходят: им нельзя держать постоянное соединение с Telegram.

## Подключение клиента

Заголовок один и тот же везде:

```text
Authorization: Bearer <MCP_AUTH_TOKEN>
```

Cursor, `.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "telegram": {
      "url": "https://<твой-домен>/mcp",
      "headers": {
        "Authorization": "Bearer <MCP_AUTH_TOKEN>"
      }
    }
  }
}
```

Claude Code:

```bash
claude mcp add --transport http telegram https://<твой-домен>/mcp \
  --header "Authorization: Bearer <MCP_AUTH_TOKEN>"
```

ChatGPT, Dots, Muse и OpenBot: добавь удалённый MCP-сервер и укажи URL `/mcp` плюс этот заголовок, если у клиента есть поле headers или token. Клиент, который умеет только OAuth и не даёт передать свой Bearer-токен, к этому серверу не подключится.

## Входящие сообщения

`WEBHOOK_URL` получает примерно такой JSON:

```json
{
  "chat_id": 123,
  "chat": {"id": 123, "title": "Ada", "username": "ada", "kind": "private"},
  "sender_id": 456,
  "sender_name": "Ada Lovelace",
  "message_id": 10,
  "text": "привет",
  "date": "2026-12-02T21:00:00+00:00",
  "has_media": false,
  "is_private": true,
  "is_group": false
}
```

Дальше уже агент на той стороне решает, отвечать или молчать, и вызывает инструменты этого сервера.

## Пауза

Напиши себе в **Избранное**:

- `/stop` — сервер перестаёт отправлять сообщения, читать по-прежнему можно;
- `/start` — отправка снова разрешена.

Состояние паузы лежит в `data/state.json` и сохраняется после перезапуска. Если Telegram ответит peer-flood, отправка тоже встанет на паузу.

Между отправками есть короткая пауза и лимит в минуту, чтобы не долбить аккаунт пачкой сообщений. Это не гарантия от ограничений Telegram: userbot — неофициальный клиент, и слишком активная рассылка может привести к временной блокировке.

## Свой сервер или компьютер

```bash
cp .env.example .env
# заполни .env
docker compose up -d --build
```

Проверка: `curl http://127.0.0.1:8080/health`.

Без Docker, из папки проекта:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m src.server
```
