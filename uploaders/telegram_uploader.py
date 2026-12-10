"""
uploaders/telegram_uploader.py
Спринт 3 — OmniUploader

Загрузчик Telegram: Bot API (до 45 МБ) + Telethon (45 МБ – 2 ГБ).
Поддерживает public_channel_id и donor_channel_id.
Прокси опциональна (флаг use_proxy в профиле).
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Optional

from .base_uploader import BaseUploader, UploadResult, UploadError

logger = logging.getLogger(__name__)

TELEGRAM_BOT_MAX_MB = 45  # лимит Bot API
TELEGRAM_MT_MAX_MB = 2048  # лимит MTProto


class TelegramUploader(BaseUploader):
    """
    Загрузчик Telegram-каналов.

    Два режима:
      1. Bot API (до 45 МБ) — быстро, без авторизации аккаунта.
      2. Telethon (45 МБ – 2 ГБ) — MTProto user-session, хранится в
         .\\profiles\\<name>\\tg_session.session

    profile_config:
      telegram: {
        public_channel_id: "@channel",
        donor_channel_id: "@donor_channel",
        bot_token: "123456:ABC...",
        use_proxy: false,
        publish_slots: [...],
        jitter_min: 15,
        jitter_max: 30
      }
    """

    PLATFORM = "telegram"
    API_BASE = "https://api.telegram.org"
    MAX_FILE_SIZE_MB = TELEGRAM_MT_MAX_MB

    # ------------------------------------------------------------------
    # validate_auth
    # ------------------------------------------------------------------
    def validate_auth(self, profile_config: dict) -> bool:
        """Проверяет валидность bot_token через getMe."""
        tg_cfg = self._get_platform_config(profile_config)
        token = tg_cfg.get("bot_token", "")
        if not token:
            logger.warning("Telegram: no bot_token in profile")
            return False

        session = self._get_session("telegram")
        try:
            resp = session.get(
                f"{self.API_BASE}/bot{token}/getMe",
                timeout=10,
            )
            data = resp.json()
            if data.get("ok"):
                me = data.get("result", {})
                logger.info("Telegram: auth OK, bot=@%s", me.get("username"))
                return True
            logger.warning("Telegram: getMe failed: %s", data.get("description"))
            return False
        except Exception as e:
            logger.warning("Telegram: auth check error: %s", e)
            return False

    # ------------------------------------------------------------------
    # upload_file
    # ------------------------------------------------------------------
    def upload_file(
        self,
        video_path: str | Path,
        meta: dict,
        profile_config: dict,
    ) -> UploadResult:
        """
        Загружает видео/файл в Telegram-канал.
        Выбор канала: donor_channel_id если meta.donut_paid_duration > 0,
        иначе public_channel_id.
        """
        start = time.monotonic()
        path = Path(video_path)
        self._check_file_size(path)

        # Применяем стиль профиля к метаданным
        meta = self._apply_style(meta, profile_config)

        tg_cfg = self._get_platform_config(profile_config)
        token = tg_cfg.get("bot_token", "")
        if not token:
            return self._build_result(False, error="No bot_token configured")

        # Выбор канала
        channel = self._select_channel(meta, tg_cfg)
        if not channel:
            return self._build_result(False, error="No channel configured")

        # Выбор режима
        size_mb = path.stat().st_size / (1024 * 1024)
        if size_mb <= TELEGRAM_BOT_MAX_MB:
            return self._upload_bot_api(path, meta, token, channel, start)
        else:
            return self._upload_telethon(path, meta, profile_config, channel, start)

    # ------------------------------------------------------------------
    # Bot API (до 45 МБ)
    # ------------------------------------------------------------------
    def _upload_bot_api(
        self,
        path: Path,
        meta: dict,
        token: str,
        channel: str,
        start: float,
    ) -> UploadResult:
        """Загрузка через Bot API (sendVideo / sendDocument)."""
        session = self._get_session("telegram")
        url = f"{self.API_BASE}/bot{token}/sendVideo"

        caption = self._build_caption(meta, profile_config=None)
        # Для Bot API caption ограничен 1024 символами
        if len(caption) > 1024:
            caption = caption[:1021] + "..."

        files = {"video": (path.name, path.open("rb"), "video/mp4")}
        data = {
            "chat_id": channel,
            "caption": caption,
            "parse_mode": "HTML",
            "supports_streaming": "true",
        }

        try:
            resp = session.post(url, files=files, data=data, timeout=300)
            elapsed = time.monotonic() - start
            result = resp.json()

            if result.get("ok"):
                msg = result.get("result", {})
                msg_id = msg.get("message_id", "")
                logger.info(
                    "Telegram Bot API: uploaded %s to %s (msg_id=%s, %.1fs)",
                    path.name, channel, msg_id, elapsed,
                )
                return self._build_result(
                    True,
                    post_id=str(msg_id),
                    elapsed=elapsed,
                    raw=result,
                )
            else:
                desc = result.get("description", "unknown error")
                logger.error("Telegram Bot API: %s", desc)
                return self._build_result(False, error=desc, elapsed=elapsed, raw=result)

        except Exception as e:
            elapsed = time.monotonic() - start
            logger.error("Telegram Bot API: exception: %s", e)
            return self._build_result(False, error=str(e), elapsed=elapsed)

    # ------------------------------------------------------------------
    # Telethon (45 МБ – 2 ГБ)
    # ------------------------------------------------------------------
    def _upload_telethon(
        self,
        path: Path,
        meta: dict,
        profile_config: dict,
        channel: str,
        start: float,
    ) -> UploadResult:
        """Загрузка через Telethon (MTProto)."""
        try:
            from telethon import TelegramClient
        except ImportError:
            elapsed = time.monotonic() - start
            return self._build_result(
                False,
                error="Telethon not installed. Run: pip install telethon",
                elapsed=elapsed,
            )

        # Путь к сессии
        profile_name = profile_config.get("id", "default")
        session_path = (
            Path(__file__).resolve().parent.parent / "profiles" / profile_name / "tg_session.session"
        )
        session_path.parent.mkdir(parents=True, exist_ok=True)

        # API ID/Hash из профиля (обязательно для Telethon)
        tg_cfg = self._get_platform_config(profile_config)
        api_id = tg_cfg.get("api_id", 0)
        api_hash = tg_cfg.get("api_hash", "")

        if not api_id or not api_hash:
            return self._build_result(
                False,
                error="Telethon requires api_id and api_hash in profile config",
                elapsed=time.monotonic() - start,
            )

        # Прокси (опционально): ТОЛЬКО прокси профиля (жёсткая привязка)
        proxy = None
        if tg_cfg.get("use_proxy", False) and self.proxy_router:
            try:
                proxy_cfg = self.proxy_router.get_profile_proxy(
                    str(profile_config.get("id", ""))
                )
                if proxy_cfg:
                    proxy = (1, proxy_cfg.host, proxy_cfg.port)
            except Exception:
                pass

        try:
            client = TelegramClient(
                str(session_path),
                api_id=api_id,
                api_hash=api_hash,
                proxy=proxy,
            )
            with client:
                # Если нет сессии — бросаем (нужен ручной логин)
                if not client.is_user_authorized():
                    return self._build_result(
                        False,
                        error="No active Telethon session. Run --auth first.",
                        elapsed=time.monotonic() - start,
                    )

                caption = self._build_caption(meta, profile_config=None)
                if len(caption) > 1024:
                    caption = caption[:1021] + "..."

                # Отправляем файл
                msg = client.send_file(
                    channel,
                    str(path),
                    caption=caption,
                    parse_mode="html",
                )
                elapsed = time.monotonic() - start
                msg_id = msg.id if msg else ""
                logger.info(
                    "Telegram Telethon: uploaded %s to %s (msg_id=%s, %.1fs)",
                    path.name, channel, msg_id, elapsed,
                )
                return self._build_result(
                    True,
                    post_id=str(msg_id),
                    elapsed=elapsed,
                    raw={"msg_id": msg_id},
                )

        except Exception as e:
            elapsed = time.monotonic() - start
            logger.error("Telegram Telethon: exception: %s", e)
            return self._build_result(False, error=str(e), elapsed=elapsed)

    # ------------------------------------------------------------------
    # Утилиты
    # ------------------------------------------------------------------
    @staticmethod
    def _select_channel(meta: dict, tg_cfg: dict) -> str:
        """Выбирает канал: donor если donut_paid_duration > 0, иначе public."""
        donut = meta.get("donut_paid_duration", 0)
        if donut > 0 and tg_cfg.get("donor_channel_id"):
            return tg_cfg["donor_channel_id"]
        return tg_cfg.get("public_channel_id", "")

    @staticmethod
    def _build_caption(meta: dict, profile_config: dict | None) -> str:
        """Формирует caption для Telegram (HTML)."""
        parts = []
        title = meta.get("title", "")
        desc = meta.get("description", "")
        tags = meta.get("tags", [])

        if title:
            parts.append(f"<b>{title}</b>")
        if desc:
            parts.append(desc)
        if tags:
            tag_str = " ".join(f"#{t}" for t in tags)
            parts.append(tag_str)

        return "\n\n".join(parts)
