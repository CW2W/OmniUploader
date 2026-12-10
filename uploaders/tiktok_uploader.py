"""
uploaders/tiktok_uploader.py
Спринт 3 — OmniUploader

Загрузчик TikTok через Playwright (sync_api).
Persistent context в .\\profiles\\<name>\\browser_data\\tiktok\\.
Применяет fingerprint.json (user_agent, viewport, timezone_id, locale).
Строго через прокси профиля.

Режимы:
  1. --auth: ручной логин (открывает браузер, ждёт входа)
  2. upload: автоматическая загрузка вертикального видео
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

TIKTOK_MAX_MB = 4 * 1024  # 4 ГБ
TIKTOK_MAX_DURATION_SEC = 10 * 60  # 10 минут


class TikTokUploader(BaseUploader):
    """
    Загрузчик TikTok (Playwright).

    profile_config:
      tiktok: {
        enabled: true,
        handle: "@username",
        mode: "browser",
        browser_data_dir: "browser_data_tiktok",
        publish_slots: ["12:00", "20:00"],
        jitter_min: 10,
        jitter_max: 25
      }
    """

    PLATFORM = "tiktok"
    API_BASE = ""
    MAX_FILE_SIZE_MB = TIKTOK_MAX_MB
    PROXY_STRICT = True  # весь трафик строго через прокси

    # ------------------------------------------------------------------
    # validate_auth
    # ------------------------------------------------------------------
    def validate_auth(self, profile_config: dict) -> bool:
        """Проверяет наличие сохранённой сессии (cookie-файл)."""
        profile_name = profile_config.get("id", "default")
        tk_cfg = self._get_platform_config(profile_config)
        bd_dir = tk_cfg.get("browser_data_dir", "browser_data_tiktok")

        data_dir = (
            Path(__file__).resolve().parent.parent / "profiles" / profile_name / bd_dir
        )

        # Проверяем наличие storage_state.json или cookies
        if data_dir.exists():
            # Если есть хотя бы один файл — сессия могла быть сохранена
            files = list(data_dir.rglob("*"))
            if files:
                logger.info("TikTok: browser data exists at %s (%d files)", data_dir, len(files))
                return True

        logger.warning("TikTok: no browser data at %s — run --auth first", data_dir)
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
        Загружает вертикальное видео на TikTok через Playwright.
        """
        start = time.monotonic()
        path = Path(video_path)
        self._check_file_size(path)

        # Применяем стиль профиля к метаданным
        meta = self._apply_style(meta, profile_config)

        profile_name = profile_config.get("id", "default")
        tk_cfg = self._get_platform_config(profile_config)
        bd_dir_name = tk_cfg.get("browser_data_dir", "browser_data_tiktok")

        data_dir = (
            Path(__file__).resolve().parent.parent / "profiles" / profile_name / bd_dir_name
        )
        data_dir.mkdir(parents=True, exist_ok=True)

        # Загружаем fingerprint
        fingerprint = self._load_fingerprint(profile_name)

        # Прокси (строгий режим: бросает ProxyRequiredError если нет)
        proxy = self._get_proxy_strict(profile_config)

        # Запускаем Playwright
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            return self._build_result(
                False,
                error="Playwright not installed. Run: pip install playwright && playwright install chromium",
                elapsed=time.monotonic() - start,
            )

        with sync_playwright() as p:
            launch_kwargs = {
                "user_data_dir": str(data_dir),
                "headless": False,
                "args": [
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                ],
            }

            # Fingerprint
            if fingerprint:
                ua = fingerprint.get("user_agent", "")
                if ua:
                    launch_kwargs["user_agent"] = ua
                vp = fingerprint.get("viewport", {})
                if vp:
                    launch_kwargs["viewport"] = vp
                tz = fingerprint.get("timezone_id", "")
                if tz:
                    launch_kwargs["timezone_id"] = tz
                locale = fingerprint.get("locale", "en-US")
                launch_kwargs["locale"] = locale

            # Прокси
            if proxy:
                launch_kwargs["proxy"] = proxy

            context = p.chromium.launch_persistent_context(**launch_kwargs)
            page = context.pages[0] if context.pages else context.new_page()

            try:
                # Проверяем авторизацию
                if not self._check_logged_in(page):
                    return self._build_result(
                        False,
                        error="Not logged in. Run --auth --profile <id> --platform tiktok first.",
                        elapsed=time.monotonic() - start,
                    )

                # Переходим на страницу загрузки
                self._human_delay(1.5, 4.0)
                page.goto("https://www.tiktok.com/upload", wait_until="networkidle", timeout=30000)
                self._human_delay(2.0, 4.0)

                # Находим input[type=file] и загружаем
                file_input = page.locator("input[type='file']").first
                file_input.set_input_files(str(path))
                self._human_delay(2.0, 4.0)

                # Заполняем описание
                title = meta.get("title", "")
                description = meta.get("description", "")
                tags = meta.get("tags", [])
                full_desc = description
                if tags:
                    full_desc += " " + " ".join(f"#{t}" for t in tags)

                if full_desc:
                    # Ищем textarea для описания
                    desc_el = page.locator("textarea, [contenteditable='true']").first
                    if desc_el.count() > 0:
                        desc_el.click()
                        desc_el.fill(full_desc[:299])
                        self._human_delay(1.5, 3.0)

                # Публикуем
                self._human_delay(1.5, 3.0)
                publish_btn = page.locator(
                    "button:has-text('Post'), button:has-text('Опубликовать'), "
                    "[data-e2e='post-button'], button[type='submit']"
                ).first
                if publish_btn.count() > 0:
                    publish_btn.click()
                    self._human_delay(3.0, 5.0)
                else:
                    logger.warning("TikTok: publish button not found")
                    return self._build_result(
                        False,
                        error="Publish button not found (page layout may have changed)",
                        elapsed=time.monotonic() - start,
                    )

                # Ждём завершения
                self._human_delay(3.0, 8.0)
                elapsed = time.monotonic() - start

                # Пытаемся извлечь URL из адресной строки
                current_url = page.url
                logger.info("TikTok: upload complete, url=%s (%.1fs)", current_url, elapsed)

                return self._build_result(
                    True,
                    url=current_url,
                    elapsed=elapsed,
                    raw={"method": "playwright"},
                )

            finally:
                context.close()

    # ------------------------------------------------------------------
    # Auth (ручной логин)
    # ------------------------------------------------------------------
    def run_auth(self, profile_config: dict) -> bool:
        """
        Открывает браузер для ручного логина в TikTok.
        Ждёт пока пользователь залогинится (до 120 сек).
        """
        profile_name = profile_config.get("id", "default")
        tk_cfg = self._get_platform_config(profile_config)
        bd_dir_name = tk_cfg.get("browser_data_dir", "browser_data_tiktok")

        data_dir = (
            Path(__file__).resolve().parent.parent / "profiles" / profile_name / bd_dir_name
        )
        data_dir.mkdir(parents=True, exist_ok=True)

        fingerprint = self._load_fingerprint(profile_name)
        proxy = self._get_proxy(profile_config)

        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            print("ERROR: Playwright not installed.")
            return False

        print(f"TikTok Auth: opening browser for profile '{profile_name}'...")
        print("Please log in manually. Waiting up to 120 seconds...")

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
                if fingerprint.get("timezone_id"):
                    launch_kwargs["timezone_id"] = fingerprint["timezone_id"]
                if fingerprint.get("locale"):
                    launch_kwargs["locale"] = fingerprint["locale"]
            if proxy:
                launch_kwargs["proxy"] = proxy

            context = p.chromium.launch_persistent_context(**launch_kwargs)
            page = context.pages[0] if context.pages else context.new_page()
            page.goto("https://www.tiktok.com/login", wait_until="networkidle", timeout=30000)

            # Ждём логина (проверяем cookie)
            deadline = time.monotonic() + 120
            logged_in = False
            while time.monotonic() < deadline:
                if self._check_logged_in(page):
                    logged_in = True
                    break
                time.sleep(3)

            context.close()

        if logged_in:
            print("TikTok Auth: SUCCESS — session saved.")
        else:
            print("TikTok Auth: TIMEOUT — no login detected.")
        return logged_in

    # ------------------------------------------------------------------
    # Утилиты
    # ------------------------------------------------------------------
    @staticmethod
    def _check_logged_in(page) -> bool:
        """Проверяет залогинен ли пользователь."""
        try:
            # Проверяем наличие элемента который виден только авторизованным
            if page.locator("[data-e2e='upload-button'], [class*='upload']").count() > 0:
                return True
            # Или cookie
            cookies = page.context.cookies()
            return any("sessionid" in c.get("name", "") for c in cookies)
        except Exception:
            return False

    @staticmethod
    def _human_delay(min_sec: float = 1.5, max_sec: float = 4.0) -> None:
        """Случайная человеческая задержка."""
        delay = random.uniform(min_sec, max_sec)
        time.sleep(delay)

    def _load_fingerprint(self, profile_name: str) -> dict:
        """Загружает fingerprint.json профиля."""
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
