"""
bootstrap/app.py
Спринт 3 — OmniUploader

Точка сборки приложения:
  - Загружает прокси из 01_CutterStudio/configs/profiles.json
  - Создаёт ProxyRouter, ProfileManager, HistoryDB
  - Регистрирует загрузчики (uploaders registry)
  - Обеспечивает единый доступ через get_app()
"""

from __future__ import annotations

import json
import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# Пути
OMNI_DIR = Path(__file__).resolve().parent.parent          # 02_OmniUploader/
CUTTER_DIR = OMNI_DIR.parent / "01_CutterStudio"           # 01_CutterStudio/
PROFILES_JSON = OMNI_DIR / "configs" / "profiles.json"
PROXIES_JSON = CUTTER_DIR / "configs" / "proxies.json"
HISTORY_DB = OMNI_DIR / "upload_history.db"


# ======================================================================
# Прокси из 01_CutterStudio
# ======================================================================

@dataclass
class RawProxy:
    """Прокси из proxies.json."""
    id: str
    label: str
    url: str
    enabled: bool = True


def load_raw_proxies() -> list[RawProxy]:
    """Читает proxies.json из 01_CutterStudio."""
    if not PROXIES_JSON.exists():
        logger.warning("bootstrap: proxies.json not found at %s", PROXIES_JSON)
        return []

    data = json.loads(PROXIES_JSON.read_text(encoding="utf-8"))
    # Формат: {"proxies": [...], "active_proxy_id": ...} или просто [...]
    items = data.get("proxies", data) if isinstance(data, dict) else data
    proxies = []
    for item in items:
        proxies.append(RawProxy(
            id=item.get("id", ""),
            label=item.get("label", ""),
            url=item.get("url", ""),
            enabled=item.get("enabled", True),
        ))
    return [p for p in proxies if p.enabled]


def parse_proxy_url(url: str) -> dict:
    """
    Разбирает URL прокси "socks5://user:pass@host:port" → dict.
    """
    from urllib.parse import urlparse

    parsed = urlparse(url)
    return {
        "scheme": parsed.scheme or "socks5",
        "host": parsed.hostname or "",
        "port": parsed.port or 1080,
        "username": parsed.username or "",
        "password": parsed.password or "",
    }


# ======================================================================
# Профили из configs/profiles.json
# ======================================================================

def load_profiles() -> list[dict]:
    """Читает profiles.json из 02_OmniUploader/configs/."""
    if not PROFILES_JSON.exists():
        logger.warning("bootstrap: profiles.json not found at %s", PROFILES_JSON)
        return []

    data = json.loads(PROFILES_JSON.read_text(encoding="utf-8"))
    profiles = data.get("profiles", data) if isinstance(data, dict) else data
    if isinstance(profiles, dict):
        return list(profiles.values())
    return profiles if isinstance(profiles, list) else []


def get_profile(profile_id: str) -> Optional[dict]:
    """Находит профиль по ID."""
    for p in load_profiles():
        if p.get("id") == profile_id:
            return p
    return None


# ======================================================================
# Application container
# ======================================================================

@dataclass
class App:
    """Контейнер приложения — единая точка доступа."""
    profiles: list[dict] = field(default_factory=list)
    proxies: list[RawProxy] = field(default_factory=list)
    proxy_router: Optional[object] = None
    profile_manager: Optional[object] = None
    history_db: Optional[object] = None
    uploaders: dict[str, object] = field(default_factory=dict)


def create_app() -> App:
    """Создаёт и инициализирует приложение."""
    app = App()

    # 1. Прокси
    app.proxies = load_raw_proxies()
    logger.info("bootstrap: loaded %d proxies", len(app.proxies))

    # 2. Профили
    app.profiles = load_profiles()
    logger.info("bootstrap: loaded %d profiles", len(app.profiles))

    # 3. ProxyRouter (общий пул)
    try:
        sys.path.insert(0, str(OMNI_DIR))
        from profiles_core.proxy_router import ProxyRouter, ProxyConfig

        app.proxy_router = ProxyRouter()
        for raw in app.proxies:
            cfg = parse_proxy_url(raw.url)
            app.proxy_router.add_proxy(ProxyConfig(
                scheme=cfg["scheme"],
                host=cfg["host"],
                port=cfg["port"],
                username=cfg["username"],
                password=cfg["password"],
                label=raw.label,
                id=raw.id,
            ))
        logger.info("bootstrap: ProxyRouter ready (%d proxies)", len(app.proxies))
    except ImportError as e:
        logger.warning("bootstrap: ProxyRouter unavailable: %s", e)

    # 3a. ЖЁСТКАЯ привязка профиль -> его прокси (profile.proxy_id).
    #     Профиль работает ТОЛЬКО через свою прокси: никакой пула,
    #     никакого случайного выбора (правило 2026-12).
    if app.proxy_router:
        from profiles_core.proxy_router import ProxyConfig
        for profile in app.profiles:
            pid = profile.get("id", "")
            proxy_id = profile.get("proxy_id", "")
            if not pid or not proxy_id:
                continue
            raw = next((p for p in app.proxies if p.id == proxy_id), None)
            if raw is None:
                logger.warning("bootstrap: профиль '%s' ссылается на неизвестную прокси '%s'", pid, proxy_id)
                continue
            cfg = parse_proxy_url(raw.url)
            app.proxy_router.set_profile_proxy(pid, ProxyConfig(
                scheme=cfg["scheme"],
                host=cfg["host"],
                port=cfg["port"],
                username=cfg["username"],
                password=cfg["password"],
                label=raw.label,
                id=raw.id,
            ))
            app.proxy_router.bind(pid, proxy_id)
        logger.info("bootstrap: жёсткие привязки профиль→прокси зарегистрированы")

    # 3b. Профильные роутеры (изоляция: каждый профиль → только его прокси)
    app.profile_routers: dict[str, object] = {}
    if app.proxy_router:
        for profile in app.profiles:
            pid = profile.get("id", "")
            proxy_id = profile.get("proxy_id", "")
            if not proxy_id:
                continue
            # Находим прокси по ID
            target = next((p for p in app.proxies if p.id == proxy_id), None)
            if target is None:
                logger.warning("bootstrap: profile '%s' references unknown proxy '%s'", pid, proxy_id)
                continue
            try:
                from profiles_core.proxy_router import ProxyConfig
                pr = ProxyRouter()
                cfg = parse_proxy_url(target.url)
                pr.add_proxy(ProxyConfig(
                    scheme=cfg["scheme"],
                    host=cfg["host"],
                    port=cfg["port"],
                    username=cfg["username"],
                    password=cfg["password"],
                    label=target.label,
                ))
                # ЖЁСТКАЯ привязка: профиль работает ТОЛЬКО через свою прокси.
                # Без этого session_for_profile(pid, ...) бросает ProxyRequiredError.
                pr.set_profile_proxy(pid, ProxyConfig(
                    scheme=cfg["scheme"],
                    host=cfg["host"],
                    port=cfg["port"],
                    username=cfg["username"],
                    password=cfg["password"],
                    label=target.label,
                    id=target.id,
                ))
                app.profile_routers[pid] = pr
            except Exception as e:
                logger.warning("bootstrap: profile router for '%s' failed: %s", pid, e)
        logger.info("bootstrap: %d profile-specific routers created", len(app.profile_routers))

    # 4. ProfileManager
    try:
        from profiles_core.profile_manager import ProfileManager
        app.profile_manager = ProfileManager(profiles_root=OMNI_DIR / "profiles")
        logger.info("bootstrap: ProfileManager ready")
    except Exception as e:
        logger.warning("bootstrap: ProfileManager unavailable: %s", e)

    # 5. HistoryDB
    try:
        from storage.history_db import HistoryDB
        app.history_db = HistoryDB(db_path=HISTORY_DB)
        logger.info("bootstrap: HistoryDB ready (%s)", HISTORY_DB)
    except ImportError as e:
        logger.warning("bootstrap: HistoryDB unavailable: %s", e)

    # 6. Загрузчики (общие — с общим пулом прокси)
    try:
        from uploaders import UPLOADER_REGISTRY, get_uploader
        for platform in UPLOADER_REGISTRY:
            try:
                app.uploaders[platform] = get_uploader(platform, proxy_router=app.proxy_router)
            except Exception as e:
                logger.warning("bootstrap: uploader %s failed: %s", platform, e)
        logger.info("bootstrap: %d uploaders registered: %s", len(app.uploaders), list(app.uploaders))
    except ImportError as e:
        logger.warning("bootstrap: uploaders unavailable: %s", e)

    # 7. Загрузчики по профилям (изоляция прокси)
    app.profile_uploaders: dict[str, dict[str, object]] = {}
    if app.profile_routers:
        try:
            from uploaders import UPLOADER_REGISTRY, get_uploader
            for pid, prouter in app.profile_routers.items():
                app.profile_uploaders[pid] = {}
                for platform in UPLOADER_REGISTRY:
                    try:
                        app.profile_uploaders[pid][platform] = get_uploader(platform, proxy_router=prouter)
                    except Exception:
                        pass
        except ImportError:
            pass
        logger.info("bootstrap: profile uploaders created for %s", list(app.profile_uploaders))

    return app


def get_profile_uploader(app: App, profile_id: str, platform: str):
    """
    Возвращает загрузчик с привязанной к профилю прокси.
    Если профильного роутера нет — возвращает общий.
    """
    if profile_id in app.profile_uploaders:
        up = app.profile_uploaders[profile_id].get(platform)
        if up:
            return up
    return app.uploaders.get(platform)


# ======================================================================
# Singleton
# ======================================================================

_app: Optional[App] = None


def get_app() -> App:
    """Возвращает singleton App."""
    global _app
    if _app is None:
        _app = create_app()
    return _app
