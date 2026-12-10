"""
uploaders/x_uploader.py
Спринт 3 — OmniUploader

Загрузчик X.com (Twitter): видео-тизеры до 2 мин 20 сек, картинки, анонсы.
Строго через прокси профиля.

Два режима:
  1. API (tweepy): chunked media upload + твит с текстом/хэштегами/ссылкой
  2. Browser (Playwright): резервный, если нет API ключей
"""

from __future__ import annotations

import json
import logging
import random
import time
from pathlib import Path
from typing import Optional

from .base_uploader import BaseUploader, UploadResult, UploadError

logger = logging.getLogger(__name__)

X_MAX_VIDEO_MB = 512
X_MAX_DURATION_SEC = 140  # 2 мин 20 сек
X_MAX_IMAGE_MB = 5


class XUploader(BaseUploader):
    """
    Загрузчик X.com.

    profile_config:
      x: {
        enabled: true,
        mode: "api" | "browser",
        x_api_key: "...",
        x_api_secret: "...",
        x_access_token: "...",
        x_access_secret: "...",
        publish_slots: ["10:00", "16:00"],
        jitter_min: 15,
        jitter_max: 30
      }
    """

    PLATFORM = "x"
    API_BASE = "https://api.twitter.com/2"
    MAX_FILE_SIZE_MB = X_MAX_VIDEO_MB
    PROXY_STRICT = True  # весь трафик строго через прокси

    # ------------------------------------------------------------------
    # validate_auth
    # ------------------------------------------------------------------
    def validate_auth(self, profile_config: dict) -> bool:
        """Проверяет наличие API ключей или browser сессии."""
        x_cfg = self._get_platform_config(profile_config)
        mode = x_cfg.get("mode", "api")

        if mode == "api":
            has_keys = all([
                x_cfg.get("x_api_key"),
                x_cfg.get("x_api_secret"),
                x_cfg.get("x_access_token"),
                x_cfg.get("x_access_secret"),
            ])
            if has_keys:
                logger.info("X: API keys present")
                return True
            logger.warning("X: API mode but no keys configured")
            return False

        # Browser mode: проверяем browser_data
        profile_name = profile_config.get("id", "default")
        bd_dir = (
            Path(__file__).resolve().parent.parent / "profiles" / profile_name / "browser_data_x"
        )
        if bd_dir.exists() and any(bd_dir.rglob("*")):
            logger.info("X: browser session exists at %s", bd_dir)
            return True
        logger.warning("X: browser mode but no session at %s", bd_dir)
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
        Публикует на X.com: видео, картинку или анонс.
        Выбор режима: API (tweepy) или Browser (Playwright).
        """
        start = time.monotonic()
        path = Path(video_path)
        self._check_file_size(path)

        # Применяем стиль профиля к метаданным
        meta = self._apply_style(meta, profile_config)

        x_cfg = self._get_platform_config(profile_config)
        mode = x_cfg.get("mode", "api")

        # Определяем тип контента
        suffix = path.suffix.lower()
        is_video = suffix in (".mp4", ".mov", ".m4v", ".webm")
        is_image = suffix in (".jpg", ".jpeg", ".png", ".webp")

        if mode == "api" and self._has_api_keys(x_cfg):
            if is_video:
                return self._upload_api_video(path, meta, x_cfg, profile_config, start)
            elif is_image:
                return self._upload_api_image(path, meta, x_cfg, profile_config, start)
            else:
                return self._upload_api_text(meta, x_cfg, profile_config, start)
        else:
            return self._upload_browser(path, meta, profile_config, start)

    # ------------------------------------------------------------------
    # API: видео (chunked upload)
    # ------------------------------------------------------------------
    def _upload_api_video(
        self,
        path: Path,
        meta: dict,
        x_cfg: dict,
        profile_config: Optional[dict] = None,
        start: float = 0.0,
    ) -> UploadResult:
        """Загрузка видео через X API v2 (chunked upload)."""
        try:
            import tweepy
        except ImportError:
            return self._build_result(False, error="tweepy not installed", elapsed=time.monotonic() - start)

        client = self._build_tweepy_client(x_cfg, profile_config)
        if not client:
            return self._build_result(False, error="Cannot build tweepy client", elapsed=time.monotonic() - start)

        # Chunked upload
        logger.info("X API: uploading video %s (%.1f MB)", path.name, path.stat().st_size / (1024*1024))
        upload = client.upload_video(str(path), file_name=path.name)
        video_id = upload.id

        # Ждём обработки
        self._human_delay(2.0, 4.0)
        status = client.get_media_upload_status(upload.id)
        while status and status.state in ("IN_PROGRESS", "PENDING"):
            self._human_delay(2.0, 4.0)
            status = client.get_media_upload_status(upload.id)

        if not status or status.state != "SUCCEEDED":
            return self._build_result(
                False,
                error=f"Video processing failed: {getattr(status, 'state', 'unknown')}",
                elapsed=time.monotonic() - start,
            )

        # Публикуем твит
        text = self._build_tweet_text(meta)
        tweet = client.create_tweet(text=text, media_ids=[video_id])
        elapsed = time.monotonic() - start

        url = f"https://x.com/i/status/{tweet.id}"
        logger.info("X API: video tweet published: %s (%.1fs)", url, elapsed)
        return self._build_result(True, url=url, post_id=str(tweet.id), elapsed=elapsed)

    # ------------------------------------------------------------------
    # API: картинка
    # ------------------------------------------------------------------
    def _upload_api_image(
        self,
        path: Path,
        meta: dict,
        x_cfg: dict,
        profile_config: Optional[dict] = None,
        start: float = 0.0,
    ) -> UploadResult:
        """Загрузка картинки через X API v2."""
        try:
            import tweepy
        except ImportError:
            return self._build_result(False, error="tweepy not installed", elapsed=time.monotonic() - start)

        client = self._build_tweepy_client(x_cfg, profile_config)
        if not client:
            return self._build_result(False, error="Cannot build tweepy client", elapsed=time.monotonic() - start)

        media = client.upload_media(str(path), file_name=path.name)
        text = self._build_tweet_text(meta)
        tweet = client.create_tweet(text=text, media_ids=[media.id])
        elapsed = time.monotonic() - start

        url = f"https://x.com/i/status/{tweet.id}"
        logger.info("X API: image tweet published: %s (%.1fs)", url, elapsed)
        return self._build_result(True, url=url, post_id=str(tweet.id), elapsed=elapsed)

    # ------------------------------------------------------------------
    # API: текст (анонс)
    # ------------------------------------------------------------------
    def _upload_api_text(
        self,
        meta: dict,
        x_cfg: dict,
        profile_config: Optional[dict] = None,
        start: float = 0.0,
    ) -> UploadResult:
        """Публикация текстового анонса."""
        try:
            import tweepy
        except ImportError:
            return self._build_result(False, error="tweepy not installed", elapsed=time.monotonic() - start)

        client = self._build_tweepy_client(x_cfg, profile_config)
        if not client:
            return self._build_result(False, error="Cannot build tweepy client", elapsed=time.monotonic() - start)

        text = self._build_tweet_text(meta)
        tweet = client.create_tweet(text=text)
        elapsed = time.monotonic() - start

        url = f"https://x.com/i/status/{tweet.id}"
        logger.info("X API: text tweet published: %s (%.1fs)", url, elapsed)
        return self._build_result(True, url=url, post_id=str(tweet.id), elapsed=elapsed)

    # ------------------------------------------------------------------
    # Browser (Playwright)
    # ------------------------------------------------------------------
    def _upload_browser(
        self,
        path: Path,
        meta: dict,
        profile_config: dict,
        start: float,
    ) -> UploadResult:
        """Публикация через Playwright (browser mode)."""
        profile_name = profile_config.get("id", "default")
        data_dir = (
            Path(__file__).resolve().parent.parent / "profiles" / profile_name / "browser_data_x"
        )
        data_dir.mkdir(parents=True, exist_ok=True)

        fingerprint = self._load_fingerprint(profile_name)
        proxy = self._get_proxy_strict(profile_config)

        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return self._build_result(False, error="Playwright not installed", elapsed=time.monotonic() - start)

        with sync_playwright() as p:
            launch_kwargs = {
                "user_data_dir": str(data_dir),
                "headless": False,
                "args": ["--disable-blink-features=AutomationControlled"],
            }
            if fingerprint:
                if fingerprint.get("user_agent"):
                    launch_kwargs["user_agent"] = fingerprint["user_agent"]
                if fingerprint.get("viewport"):
                    launch_kwargs["viewport"] = fingerprint["viewport"]
            if proxy:
                launch_kwargs["proxy"] = proxy

            context = p.chromium.launch_persistent_context(**launch_kwargs)
            page = context.pages[0] if context.pages else context.new_page()

            try:
                self._human_delay(2.0, 4.0)
                page.goto("https://x.com/compose/post", wait_until="networkidle", timeout=30000)
                self._human_delay(2.0, 4.0)

                # Загружаем файл если есть
                if path.exists() and path.suffix.lower() in (".mp4", ".mov", ".jpg", ".png", ".jpeg", ".webp"):
                    file_input = page.locator("input[type='file']").first
                    if file_input.count() > 0:
                        file_input.set_input_files(str(path))
                        self._human_delay(3.0, 5.0)

                # Вводим текст
                text = self._build_tweet_text(meta)
                editor = page.locator("[contenteditable='true'], div[role='textbox']").first
                if editor.count() > 0:
                    editor.click()
                    editor.type(text, delay=50)
                    self._human_delay(1.5, 3.0)

                # Публикуем
                post_btn = page.locator("button:has-text('Post'), [data-testid='tweetButton']").first
                if post_btn.count() > 0:
                    post_btn.click()
                    self._human_delay(3.0, 5.0)

                elapsed = time.monotonic() - start
                url = page.url
                logger.info("X Browser: post published (%.1fs)", elapsed)
                return self._build_result(True, url=url, elapsed=elapsed, raw={"method": "playwright"})

            finally:
                context.close()

    # ------------------------------------------------------------------
    # Утилиты
    # ------------------------------------------------------------------
    def _build_tweepy_client(self, x_cfg: dict, profile_config: Optional[dict] = None):
        """Строит tweepy.Client с прокси ПРОФИЛЯ (жёсткая привязка)."""
        try:
            import tweepy
        except ImportError:
            return None

        api_key = x_cfg.get("x_api_key", "")
        api_secret = x_cfg.get("x_api_secret", "")
        access_token = x_cfg.get("x_access_token", "")
        access_secret = x_cfg.get("x_access_secret", "")

        if not all([api_key, api_secret, access_token, access_secret]):
            return None

        # Прокси для tweepy: ТОЛЬКО прокси профиля (никакого пула)
        proxy_url = None
        pid = str((profile_config or {}).get("id", ""))
        if self.proxy_router:
            proxy_cfg = self.proxy_router.get_profile_proxy(pid)
            if proxy_cfg is None and self.PROXY_STRICT:
                from profiles_core.proxy_router import ProxyRequiredError
                raise ProxyRequiredError(
                    "x",
                    f"профиль '{pid}' не привязан к прокси (proxy_id в configs/profiles.json)",
                )
            if proxy_cfg is not None:
                result = self.proxy_router.check_proxy(proxy_cfg)
                if result.is_alive:
                    proxy_url = proxy_cfg.url
                elif self.PROXY_STRICT:
                    from profiles_core.proxy_router import ProxyRequiredError
                    raise ProxyRequiredError(
                        "x",
                        f"прокси профиля '{pid}' ({proxy_cfg}) DEAD: {result.error}",
                    )

        return tweepy.Client(
            consumer_key=api_key,
            consumer_secret=api_secret,
            access_token=access_token,
            access_token_secret=access_secret,
            proxy=proxy_url,
        )

    @staticmethod
    def _has_api_keys(x_cfg: dict) -> bool:
        return all([
            x_cfg.get("x_api_key"),
            x_cfg.get("x_api_secret"),
            x_cfg.get("x_access_token"),
            x_cfg.get("x_access_secret"),
        ])

    @staticmethod
    def _build_tweet_text(meta: dict) -> str:
        """Формирует текст твита."""
        parts = []
        title = meta.get("title", "")
        desc = meta.get("description", "")
        tags = meta.get("tags", [])
        yt_link = meta.get("youtube_url", "")

        if title:
            parts.append(title)
        if desc:
            parts.append(desc)
        if yt_link:
            parts.append(yt_link)
        if tags:
            parts.append(" ".join(f"#{t}" for t in tags))

        text = "\n".join(parts)
        # Лимит 280 символов (без учёта ссылок)
        return text[:280]

    @staticmethod
    def _human_delay(min_sec: float = 1.5, max_sec: float = 4.0) -> None:
        time.sleep(random.uniform(min_sec, max_sec))

    def _load_fingerprint(self, profile_name: str) -> dict:
        fp_path = (
            Path(__file__).resolve().parent.parent / "profiles" / profile_name / "fingerprint.json"
        )
        if fp_path.exists():
            try:
                return json.loads(fp_path.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {}

    def _get_proxy(self, profile_config: dict) -> Optional[dict]:
        """Прокси для Playwright: ТОЛЬКО прокси профиля (жёсткая привязка)."""
        if not self.proxy_router:
            return None
        proxy_cfg = self.proxy_router.get_profile_proxy(str(profile_config.get("id", "")))
        if not proxy_cfg:
            return None
        return {
            "server": f"{proxy_cfg.scheme}://{proxy_cfg.host}:{proxy_cfg.port}",
            "username": proxy_cfg.username or "",
            "password": proxy_cfg.password or "",
        }
