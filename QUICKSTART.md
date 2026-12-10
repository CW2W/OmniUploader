# Быстрый старт

## 1. Установка

```bash
cd 03_OmniUploader
python -m venv .venv
.venv\Scripts\activate  # Windows
pip install -r requirements.txt
playwright install chromium
```

## 2. Конфигурация

```bash
cp configs/profiles.example.json configs/profiles.json
```

Отредактируйте `configs/profiles.json`:
- Добавьте свои профили
- Укажите прокси (или оставьте пустым для direct)
- Настройте платформы

## 3. Авторизация

### YouTube
```bash
python yt_oauth_setup.py --profile profile_1
```

### VK
Получите токен сообщества через [VK API](https://vk.com/dev) и добавьте в `configs/profiles.json`.

### TikTok / X
```bash
python run_uploader.py --auth --profile profile_1 --platform tiktok
```

## 4. Первый запуск

```bash
# Проверка
python healthcheck.py

# Dry-run очереди
python run_uploader.py --queue --profile profile_1 --manifest test.xlsx --dry-run

# Реальная загрузка
python run_uploader.py --queue --profile profile_1 --manifest test.xlsx
```

## 5. Фоновый режим

```bash
python run_uploader.py --run-daemon
```

## Пример metadata.xlsx

| filename | title | description | tags | publish_at |
|----------|-------|-------------|------|------------|
| video1.mp4 | Заголовок | Описание | tag1,tag2 | 2024-12-31 10:00 |
| video2.mp4 | Другой заголовок | Другое описание | tag3 | |
