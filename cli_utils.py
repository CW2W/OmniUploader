"""
cli_utils.py
OmniUploader — общие утилиты CLI: пути, логирование, хэш файла, профиль-дир,
команда --auth (браузерный вход через Playwright с прокси профиля).
Вынесено из run_uploader.py (лимит 1000 строк на модуль).
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
import time
from pathlib import Path

# ---------------------------------------------------------------------------
# Пути
# ---------------------------------------------------------------------------
OMNI_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(OMNI_DIR))

from bootstrap import get_app, get_profile  # noqa: E402
from uploaders import UPLOADER_REGISTRY  # noqa: E402

logger = logging.getLogger("run_uploader")

VALID_PLATFORMS = list(UPLOADER_REGISTRY.keys())  # ["youtube", "tiktok", "vk", "telegram", "x"]


# ======================================================================
# Утилиты
# ======================================================================

def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)-7s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def file_hash(path: Path) -> str:
    """SHA-256 хэш файла."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def profile_dir(profile_id: str) -> Path:
    return OMNI_DIR / "profiles" / profile_id


# ======================================================================
# --auth: Авторизация / Прогрев
# ======================================================================

def cmd_auth(args: argparse.Namespace) -> int:
    """Открывает изолированный браузер профиля для первичного входа."""
    profile = get_profile(args.profile)
    if profile is None:
        logger.error("Профиль '%s' не найден в configs/profiles.json", args.profile)
        return 1

    platform = args.platform
    if platform not in VALID_PLATFORMS:
        logger.error("Неизвестная платформа: %s. Доступны: %s", platform, VALID_PLATFORMS)
        return 1

    app = get_app()
    uploader = app.uploaders.get(platform)
    if uploader is None:
        logger.error("Загрузчик '%s' не зарегистрирован", platform)
        return 1

    # Проверяем аутентификацию
    logger.info("=== АВТОРИЗАЦИЯ: профиль=%s платформа=%s ===", args.profile, platform)
    if uploader.validate_auth(profile):
        logger.info("Авторизация уже валидна.")
        return 0

    # Для браузерных платформ — открываем браузер
    browser_platforms = {"tiktok", "x", "youtube"}
    if platform in browser_platforms:
        logger.info("Запускаю браузер для ручного входа...")
        _open_browser_for_auth(platform, profile, app)
        return 0

    # Для API-платформ — показываем инструкции
    logger.info("Для платформы '%s' требуется API-токен. См. документацию.", platform)
    return 0


def _open_browser_for_auth(platform: str, profile: dict, app) -> None:
    """Открывает Playwright браузер с прокси для ручного входа."""
    from playwright.sync_api import sync_playwright

    profile_id = profile.get("id", "default")
    data_dir = profile_dir(profile_id) / f"browser_data_{platform}"
    data_dir.mkdir(parents=True, exist_ok=True)

    # Прокси: ТОЛЬКО прокси профиля (жёсткая привязка; никакого пула)
    proxy = None
    if app.proxy_router:
        proxy_cfg = app.proxy_router.get_profile_proxy(profile_id)
        if proxy_cfg:
            proxy = {
                "server": f"{proxy_cfg.scheme}://{proxy_cfg.host}:{proxy_cfg.port}",
                "username": proxy_cfg.username or "",
                "password": proxy_cfg.password or "",
            }
        else:
            logger.warning("Профиль '%s' не привязан к прокси — вход без прокси", profile_id)

    # Fingerprint
    fp_path = profile_dir(profile_id) / "fingerprint.json"
    fingerprint = {}
    if fp_path.exists():
        try:
            fingerprint = json.loads(fp_path.read_text(encoding="utf-8"))
        except Exception:
            pass

    urls = {
        "tiktok": "https://www.tiktok.com/login",
        "youtube": "https://accounts.google.com/signin",
        "x": "https://x.com/login",
    }
    url = urls.get(platform, "https://www.google.com")

    logger.info("URL: %s | DataDir: %s | Proxy: %s", url, data_dir, "yes" if proxy else "no")

    with sync_playwright() as p:
        kwargs = {
            "user_data_dir": str(data_dir),
            "headless": False,
            "args": ["--disable-blink-features=AutomationControlled"],
        }
        if proxy:
            kwargs["proxy"] = proxy
        if fingerprint.get("user_agent"):
            kwargs["user_agent"] = fingerprint["user_agent"]
        if fingerprint.get("viewport"):
            kwargs["viewport"] = fingerprint["viewport"]

        context = p.chromium.launch_persistent_context(**kwargs)
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(url, wait_until="networkidle", timeout=60000)

        logger.info("Браузер открыт. Выполните вход вручную и закройте окно.")
        logger.info("Ожидание 180 секунд...")
        time.sleep(180)

        context.close()
        logger.info("Сессия сохранена в %s", data_dir)


# ======================================================================
# --queue: Формирование очереди
# ======================================================================

