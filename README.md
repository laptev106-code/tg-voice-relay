# Telegram Voice Relay (Голос -> ИИ)

Многопользовательский **Telegram Bot + Mini App + Relay API**: любой человек открывает бота в своём Telegram, получает личный **ID канала** (например, `VB-4K9M-X2`) и секретный ключ, передаёт их **своей нейронке** (Antigravity, Claude Code, Cursor, Codex или любому скрипту) и общается с ней голосом прямо с телефона.

## Как это работает для любого пользователя

1. Открывает бота -> нажимает `/start` -> открывает кнопку **«Открыть Голос -> ИИ»** (Telegram Mini App).
2. Приложение проверяет подпись Telegram (`initData` по HMAC-SHA256) и выдаёт **изолированный личный канал**:
   - `ID канала` (`VB-XXXX-XXXX`)
   - `Секретный ключ` (можно показать, скопировать или мгновенно сменить)
   - Готовое задание для вставки в любую нейросеть
3. Пользователь говорит в Mini App (или отправляет обычное голосовое сообщение прямо в чат бота).
4. Его ИИ подключается к его каналу по API (long-poll) или через [clients/tg_relay_client.py](clients/tg_relay_client.py), забирает текст/аудио (при желании расшифровывает локально через `faster-whisper`) и может отвечать прямо обратно в Telegram-чат пользователя.

## Безопасность и изоляция

- Каждый аккаунт Telegram получает свой отдельный канал и 192-битный ключ.
- Чужой пользователь или чужая ИИ не могут прочитать, удалить или ответить в чужой канал.
- Кнопка «Сменить ключ» мгновенно отзывает доступ у старого подключения.
- Сообщения и аудиофайлы автоматически удаляются по истечении `MESSAGE_TTL_SEC` (по умолчанию 24 часа) или по команде `/clear`.
- Webhook защищён заголовком `X-Telegram-Bot-Api-Secret-Token`.

## Быстрый запуск (для владельца бота)

### Вариант 1: облако Render (бесплатно, 24/7 для всех пользователей)
1. Создай бота через `@BotFather` (`/newbot`) и скопируй `BOT_TOKEN`.
2. В Render нажми **New -> Blueprint**, выбери этот репозиторий (`render.yaml`).
3. Задай переменные:
   - `BOT_TOKEN` — токен от `@BotFather`
   - `MINIAPP_URL` — `https://<твой-username>.github.io/tg-voice-relay/` (или оставь пустым, чтобы Mini App отдавался самим сервером)
   - `GROQ_API_KEY` *(необязательно)* — если хочешь, чтобы сервер сам переводил голос в текст. Без ключа аудио безопасно передаётся в клиент пользователя.
4. После старта сервер сам зарегистрирует webhook и кнопку меню Mini App в Telegram.

### Вариант 2: локальный запуск у себя (режим polling, без домена)
```powershell
$env:BOT_TOKEN="твой_токен_от_BotFather"
$env:BOT_MODE="polling"
python -m server
```

## Подключение нейронки / клиента к каналу

```bash
# Слушать канал в реальном времени и расшифровывать голос локальным Whisper
python clients/tg_relay_client.py \
  --url https://your-relay.onrender.com \
  --channel VB-XXXX-XXXX \
  --key YOUR_SECRET_KEY \
  --transcribe \
  --out inbox.jsonl

# Отправить ответ прямо в Telegram пользователя
python clients/tg_relay_client.py \
  --url https://your-relay.onrender.com \
  --channel VB-XXXX-XXXX \
  --key YOUR_SECRET_KEY \
  --reply "Задача выполнена"
```

## API эндпоинты

Mini App (требует заголовок `X-Telegram-Init-Data`):
- `GET /api/v1/me`
- `POST /api/v1/me/text`
- `POST /api/v1/me/voice`
- `POST /api/v1/me/rotate-key`
- `POST /api/v1/me/clear`

Канал для ИИ (требует `Authorization: Bearer <key>` или `?key=<key>`):
- `GET /api/v1/channel/{channel_id}/messages?after=0&wait=20`
- `GET /api/v1/channel/{channel_id}/audio/{msg_id}`
- `POST /api/v1/channel/{channel_id}/reply`
- `DELETE /api/v1/channel/{channel_id}/messages/{msg_id}`
- `DELETE /api/v1/channel/{channel_id}/messages`
