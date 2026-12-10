"""
uploaders/base_uploader.py
Спринт 3 — OmniUploader (мульти-профильная архитектура)

Расширенный базовый класс для всех платформ-загрузчиков.
Поддерживает оба интерфейса:
  - upload(task: TaskPayload, profile: dict)          — legacy (Sprint 2)
  - upload_file(video_path, meta, profile_config)     — новый (Sprint 3)

profile_config — словарь из configs/profiles.json:
  { id, label, type, region, language, proxy_id, platforms, style, watch_dir }
"""

from __future__ import annotations

import abc
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Результат загрузки (общий для обоих интерфейсов)
# ---------------------------------------------------------------------------
@dataclass
class UploadResult:
    """Результат одной операции загрузки."""
    success: bool
    platform: str
    task_id: str = ""
    url: str = ""
    post_id: str = ""
    video_id: str = ""
    error: str = ""
    elapsed_sec: float = 0.0
    raw_response: dict = field(default_factory=dict, repr=False)

    def to_dict(self) -> dict:
        return {
            "success": self.success,
            "platform": self.platform,
            "task_id": self.task_id,
            "url": self.url,
            "post_id": self.post_id,
            "video_id": self.video_id,
            "error": self.error,
            "elapsed_sec": round(self.elapsed_sec, 2),
        }


# ---------------------------------------------------------------------------
# Исключение
# ---------------------------------------------------------------------------
class UploadError(Exception):
    """Ошибка загрузки на платформу."""
    def __init__(self, message: str, platform: str = "", status_code: int = 0):
        self.platform = platform
        self.status_code = status_code
        super().__init__(f"[{platform}] {message}" if platform else message)


# ---------------------------------------------------------------------------
# BaseUploader (расширенный)
# ---------------------------------------------------------------------------
class BaseUploader(abc.ABC):
    """
    Абстрактный базовый класс загрузчика (Sprint 3).

    Подклассы ДОЛЖНЫ определить:
      - PLATFORM: str  (например "vk_video", "youtube", "telegram")
      - upload_file(video_path, meta, profile_config) → UploadResult
      - validate_auth(profile_config) → bool

    profile_config — словарь из configs/profiles.json:
      { id, label, type, region, language, proxy_id, platforms, style, watch_dir }

    meta — словарь метаданных:
      { title, description, tags, publish_at, donut_paid_duration, approved }
    """

    PLATFORM: str = "base"
    API_BASE: str = ""
    DEFAULT_TIMEOUT: int = 60
    MAX_FILE_SIZE_MB: int = 2048  # 2 ГБ по умолчанию

    # Платформы, где прокси строго обязательна (не должны падать на прямой IP)
    PROXY_STRICT: bool = False

    def __init__(self, proxy_router=None):
        """
        Args:
            proxy_router: экземпляр ProxyRouter (или None для прямого подключения).
                         Для платформ с PROXY_STRICT=True — ОБЯЗАТЕЛЕН.
        """
        self.proxy_router = proxy_router

    # ------------------------------------------------------------------
    # Новый интерфейс (Sprint 3)
    # ------------------------------------------------------------------
    @abc.abstractmethod
    def upload_file(
        self,
        video_path: str | Path,
        meta: dict,
        profile_config: dict,
    ) -> UploadResult:
        """
        Загружает файл на платформу.

        Args:
            video_path: путь к видеофайлу.
            meta: метаданные { title, description, tags, publish_at, ... }.
            profile_config: словарь профиля из configs/profiles.json.

        Returns:
            UploadResult.
        """
        ...

    @abc.abstractmethod
    def validate_auth(self, profile_config: dict) -> bool:
        """
        Проверяет валидность токена / доступов.

        Args:
            profile_config: словарь профиля.

        Returns:
            True если аутентификация успешна, False иначе.
        """
        ...

    # ------------------------------------------------------------------
    # Legacy интерфейс (Sprint 2) — адаптер
    # ------------------------------------------------------------------
    def upload(self, task, profile: dict) -> UploadResult:
        """
        Legacy: upload(task: TaskPayload, profile: dict) → UploadResult.
        Делегирует в upload_file() с конвертацией аргументов.
        """
        video_path = task.file_path
        meta = {
            "title": task.title,
            "description": task.description,
            "tags": task.tags,
            "publish_at": task.publish_at,
        }
        return self.upload_file(video_path, meta, profile)

    # ------------------------------------------------------------------
    # Классификация ошибок
    # ------------------------------------------------------------------
    @staticmethod
    def classify_error(error_msg: str) -> str:
        """
        Классифицирует ошибку в контролируемый статус.

        Returns:
            "needs_auth" — протухшая авторизация, требуется ручной вход
            "paused"     — капча / бан / временный блок
            "retry"      — транз. ошибка сети (таймаут, разрыв)
            "failed"     — необратимая ошибка
        """
        msg = (error_msg or "").lower()
        auth_keywords = ("401", "403", "unauthorized", "invalid token", "token expired",
                         "not logged in", "access denied", "no active session",
                         "auth", "login", "credentials")
        pause_keywords = ("captcha", "blocked", "banned", "rate limit", "too many requests",
                         "429", "suspended", "flood")
        retry_keywords = ("timeout", "timed out", "connection", "temporarily",
                         "503", "502", "504", "network", "socket", "econnreset")

        for kw in auth_keywords:
            if kw in msg:
                return "needs_auth"
        for kw in pause_keywords:
            if kw in msg:
                return "paused"
        for kw in retry_keywords:
            if kw in msg:
                return "retry"
        return "failed"

    # ------------------------------------------------------------------
    # Утилиты для подклассов
    # ------------------------------------------------------------------
    def _get_session(self, platform: Optional[str] = None, profile_config: Optional[dict] = None):
        """
        Возвращает requests.Session.
        Если proxy_router задан — через него (учитывает правила платформы);
        если передан profile_config — личность+прокси профиля (session_for_profile).
        Для PROXY_STRICT платформ без proxy_router бросает ProxyRequiredError.
        """
        import requests
        platform = platform or self.PLATFORM

        if self.proxy_router is not None:
            if profile_config:
                return self.proxy_router.session_for_profile(
                    str(profile_config.get("id", "")), platform,
                    client=self._get_profile_client(profile_config),
                )
            return self.proxy_router.get_session(platform)

        # Нет proxy_router
        if self.PROXY_STRICT:
            from profiles_core.proxy_router import ProxyRequiredError
            raise ProxyRequiredError(platform, "proxy_router is None — strict-proxy platform cannot use direct IP")

        session = requests.Session()
        session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        })
        return session

    def _get_profile_client(self, profile_config: dict):
        """Уникальный клиент профиля (client.json → fingerprint → default)."""
        pid = str(profile_config.get("id", ""))
        if not pid:
            return None
        try:
            from profiles_core.profile_client import get_client
            return get_client(pid)
        except Exception:  # noqa: BLE001
            return None

    def _get_proxy_strict(self, profile_config: dict) -> Optional[dict]:
        """
        Возвращает прокси для Playwright (строгий режим) — ТОЛЬКО прокси
        профиля (жёсткая привязка; никакой пула/случайного выбора).
        Бросает ProxyRequiredError если прокси профиля недоступна.
        """
        if not self.proxy_router:
            if self.PROXY_STRICT:
                from profiles_core.proxy_router import ProxyRequiredError
                raise ProxyRequiredError(self.PLATFORM, "proxy_router is None")
            return None

        pid = str(profile_config.get("id", ""))
        proxy_cfg = self.proxy_router.get_profile_proxy(pid)

        if proxy_cfg is None:
            if self.PROXY_STRICT:
                from profiles_core.proxy_router import ProxyRequiredError
                raise ProxyRequiredError(
                    self.PLATFORM,
                    f"профиль '{pid}' не привязан к прокси (proxy_id в configs/profiles.json)",
                )
            return None

        result = self.proxy_router.check_proxy(proxy_cfg)
        if not result.is_alive:
            if self.PROXY_STRICT:
                from profiles_core.proxy_router import ProxyRequiredError
                raise ProxyRequiredError(
                    self.PLATFORM,
                    f"прокси профиля '{pid}' ({result.proxy}) DEAD: {result.error}",
                )
            return None

        return {
            "server": f"{proxy_cfg.scheme}://{proxy_cfg.host}:{proxy_cfg.port}",
            "username": proxy_cfg.username or "",
            "password": proxy_cfg.password or "",
        }

    def _get_platform_config(self, profile_config: dict) -> dict:
        """Возвращает конфигурацию конкретной платформы из profile_config."""
        platforms = profile_config.get("platforms", {})
        return platforms.get(self.PLATFORM, {})

    def _build_result(
        self,
        success: bool,
        url: str = "",
        post_id: str = "",
        video_id: str = "",
        error: str = "",
        elapsed: float = 0.0,
        raw: Optional[dict] = None,
        task_id: str = "",
    ) -> UploadResult:
        """Фабрика UploadResult."""
        return UploadResult(
            success=success,
            platform=self.PLATFORM,
            task_id=task_id,
            url=url,
            post_id=post_id,
            video_id=video_id,
            error=error,
            elapsed_sec=elapsed,
            raw_response=raw or {},
        )

    def _check_file_size(self, video_path: str | Path) -> None:
        """Проверяет размер файла. Бросает UploadError если превышает лимит."""
        path = Path(video_path)
        if not path.exists():
            raise UploadError(f"File not found: {path}", platform=self.PLATFORM)
        size_mb = path.stat().st_size / (1024 * 1024)
        if size_mb > self.MAX_FILE_SIZE_MB:
            raise UploadError(
                f"File size {size_mb:.1f} MB exceeds limit {self.MAX_FILE_SIZE_MB} MB",
                platform=self.PLATFORM,
            )

    def _apply_style(self, meta: dict, profile_config: dict) -> dict:
        """Применяет стиль подписи профиля к метаданным."""
        style = profile_config.get("style", {})
        title_tpl = style.get("title_template", "{title}")
        desc_tpl = style.get("description_template", "{description}")
        hashtags = style.get("hashtags", [])

        title = meta.get("title", "")
        description = meta.get("description", "")

        # Подставляем переменные в шаблон
        try:
            title = title_tpl.format(title=title) if "{title}" in title_tpl else title
        except (KeyError, IndexError):
            pass
        try:
            description = desc_tpl.format(description=description) if "{description}" in desc_tpl else description
        except (KeyError, IndexError):
            pass

        # Добавляем хэштеги из стиля (если в meta их нет)
        tags = meta.get("tags", [])
        if not tags and hashtags:
            tags = hashtags

        return {
            **meta,
            "title": title,
            "description": description,
            "tags": tags,
        }

    def __repr__(self) -> str:
        return f"<{self.__class__.__name__} platform={self.PLATFORM!r}>"
