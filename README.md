# OmniUploader

Мультиканальный автоматизированный загрузчик контента для YouTube, VK, TikTok, X (Twitter) и Telegram.

## Возможности

- **Мультиплатформенность**: YouTube, VK (видео/стена/клпы), TikTok, X, Telegram
- **Изолированные профили**: каждый профиль имеет собственный прокси, браузерные сессии и настройки
- **Планировщик**: отложенная публикация по временным слотам с джиттером
- **Прокси-роутер**: жёсткая привязка профиль → прокси, поддержка HTTP/SOCKS5
- **Метаданные**: чтение из Excel, Google Таблиц, автоматическое обогащение через LM Studio
- **Транскрибация**: whisper + AI-резюме для описаний

## Архитектура

```
03_OmniUploader/
├── bootstrap/          # Инициализация приложения
├── configs/            # Конфигурация (profiles.example.json)
├── core/               # ЛЛМ-клиент, сезонная стратегия
├── profiles_core/      # Профили, прокси, отпечатки браузера
├── scheduler/          # Планировщик, аналитика
├── sources/            # Источники метаданных (Excel, watcher, transcriber)
├── storage/            # SQLite история загрузок
├── ui/                 # UI-компоненты (чат, настройки)
├── uploaders/          # Загрузчики платформ
│   ├── youtube_uploader.py    # Data API v3 (resumable upload)
│   ├── youtube_browser.py    # Playwright fallback
│   ├── youtube_cdp.py        # Chrome DevTools Protocol
│   ├── vk_uploader.py        # VK Video API
│   ├── vk_wall_manager.py    # VK стена
│   ├── vk_channel_browser.py # VK каналы (браузер)
│   ├── vk_donation.py        # VK Donut
│   ├── tiktok_uploader.py    # TikTok (браузер)
│   ├── x_uploader.py         # X/Twitter (API + браузер)
│   └── telegram_uploader.py  # Telegram (Telethon)
├── utils/              # Утилиты (YouTube токены)
├── run_uploader.py     # CLI точка входа
├── run_queue.py        # Логика очереди
├── daemon_mode.py      # Фоновый режим
└── healthcheck.py      # Проверка целостности
```

## Установка

```bash
# 1. Клонировать репозиторий
git clone <repo_url>
cd 03_OmniUploader

# 2. Создать виртуальное окружение
python -m venv .venv
source .venv/bin/activate  # Linux/Mac
# или
.venv\Scripts\activate     # Windows

# 3. Установить зависимости
pip install -r requirements.txt

# 4. Установить браузеры Playwright
playwright install chromium

# 5. Создать конфигурацию
cp configs/profiles.example.json configs/profiles.json
# Отредактировать configs/profiles.json — добавить свои профили и токены
```

## Конфигурация

### profiles.json

Основной конфиг с профилями. Скопируйте из `profiles.example.json`:

```bash
cp configs/profiles.example.json configs/profiles.json
```

Структура:
```json
{
  "version": 3,
  "proxies_source": "путь_к_proxies.json",
  "profiles": {
    "profile_1": {
      "id": "profile_1",
      "proxy_id": "proxy-1",
      "platforms": {
        "youtube": { "enabled": true, "token_file": "token_yt_main.json" },
        "vk": { "enabled": true, "group_id": "...", "vk_community_token": "..." }
      }
    }
  }
}
```

### proxies.json

Файл с прокси (внешний, путь указывается в profiles.json):
```json
[
  {
    "id": "proxy-1",
    "label": "Резервный прокси",
    "url": "http://user:pass@host:port"
  }
]
```

### Токены

- **YouTube**: `yt_oauth_setup.py --profile <id>` — OAuth flow
- **VK**: получить токен сообщества через VK API
- **TikTok/X**: браузерная авторизация (`run_uploader.py --auth`)
- **Telegram**: bot_token от @BotFather

## Использование

### Авторизация

```bash
python run_uploader.py --auth --profile profile_1 --platform youtube
```

### Очередь публикаций

```bash
#Dry-run
python run_uploader.py --queue --profile profile_1 --manifest metadata.xlsx --dry-run

# Реальная очередь
python run_uploader.py --queue --profile profile_1 --manifest metadata.xlsx
```

### Фоновый режим

```bash
python run_uploader.py --run-daemon
```

### Проверка целостности

```bash
python healthcheck.py
```

## Платформы

### YouTube

- **API режим**: Data API v3, resumable upload (10 МБ чанки)
- **Browser fallback**: Playwright (headed режим для обхода限制)
- **CDP режим**: Chrome DevTools Protocol (для обхода лимитов)

Лимиты:
- Бесплатный аккаунт: ~10-20 видео/день
- Запросить повышение квоты: [YouTube API Form](https://support.google.com/youtube/contact/yt_api_form)

### VK

- **Видеотека**: video.save → upload_url → POST multipart
- **Стена**: wall.post (текст + вложения)
- **Клипы**: clips.add (fallback на video если недоступно)
- **Донат**: VK Donut уровни

Ограничения:
- Каналы VK недоступны через публичный API (только браузер)
- shortVideo.* может быть заблокировано для user-токенов

### TikTok

- Только браузерный режим (Playwright)
- Лимиты: 512 МБ, 10 минут

### X (Twitter)

- API режим: tweepy (chunked upload)
- Browser fallback: Playwright
- Лимиты: 512 МБ, 140 секунд

### Telegram

- Telethon (userbot) или Bot API
- Поддержка каналов и групп

## Безопасность

⚠️ **ВАЖНО**:
- Никогда не коммитьте токены в git
- `configs/profiles.json` добавлен в `.gitignore`
- Используйте `profiles.example.json` как шаблон
- Храните токены в переменных окружения или зашифрованных хранилищах

## Зависимости

- Python 3.9+
- PySide6 (UI)
- Playwright (браузерная автоматизация)
- tweepy, telethon (соцсети)
- openpyxl, gspread (Excel/Google Таблицы)

## Лицензия

MIT

## Вклад

1. Fork репозитория
2. Create feature branch (`git checkout -b feature/amazing-feature`)
3. Commit changes (`git commit -m 'Add amazing feature'`)
4. Push to branch (`git push origin feature/amazing-feature`)
5. Open Pull Request
