"""
uploaders/__init__.py
Спринт 3 — OmniUploader

Пакет uploaders: гибридные адаптеры площадок.
Ре-экспортирует BaseUploader и все конкретные загрузчики.
"""

from .base_uploader import BaseUploader, UploadResult, UploadError
from .youtube_uploader import YouTubeUploader
from .tiktok_uploader import TikTokUploader
from .vk_uploader import VKUploader
from .telegram_uploader import TelegramUploader
from .x_uploader import XUploader
from .vk_longpoll import VKLongPoll, LPEvent

__all__ = [
    "BaseUploader",
    "UploadResult",
    "UploadError",
    "YouTubeUploader",
    "TikTokUploader",
    "VKUploader",
    "TelegramUploader",
    "XUploader",
    "VKLongPoll",
    "LPEvent",
]

# Реестр: platform_name → класс
UPLOADER_REGISTRY: dict[str, type[BaseUploader]] = {
    "youtube": YouTubeUploader,
    "tiktok": TikTokUploader,
    "vk": VKUploader,
    "telegram": TelegramUploader,
    "x": XUploader,
}


def get_uploader(platform: str, proxy_router=None) -> BaseUploader:
    """Возвращает экземпляр загрузчика по имени платформы."""
    cls = UPLOADER_REGISTRY.get(platform.lower())
    if cls is None:
        raise ValueError(f"Unknown platform: {platform!r}. Available: {list(UPLOADER_REGISTRY)}")
    return cls(proxy_router=proxy_router)
