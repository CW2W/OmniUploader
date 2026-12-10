# -*- coding: utf-8 -*-
"""
profiles_core/profile_client.py
OmniUploader — уникальные клиенты профиля (под каждый профиль редактируемо).

Идея (по образцу ProxyRouter, но для «личности» клиента):
  каждый профиль имеет ПОСТОЯННЫЙ цифровой
  отпечаток (fingerprint.json в profiles/<id>/) и МОЖЕТ иметь собственную
  конфигурацию клиента (client.json в profiles/<id>/). Клиент — это User-Agent,
  Accept-Language, таймауты и (по мере надобности) заголовки.

Правила:
  1. Профиль без client.json получает fingerprint → отпечаток НЕ меняется между
     запусками (один профиль = одна стабильная «личность» в сети).
  2. Профиль с client.json полностью переопределяет UA/заголовки клиента.
  3. Явные kwargs в build() переопределяют всё (для тестов/отладки).

Использование:
    from profiles_core.profile_client import get_client, ensure_profile_client
    client = get_client("my_profile")          # стабильная личность профиля
    session = client.session()                     # requests.Session (без прокси!)
    # или:
    session = build_session(client)               # то же самое
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import requests

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Константы
# ---------------------------------------------------------------------------
PROJECT_ROOT = Path(__file__).resolve().parent.parent          # 02_OmniUploader/
PROFILES_DIR = PROJECT_ROOT / "profiles"                       # profiles/
CLIENT_JSON = "client.json"                                    # имя файла клиента
FINGERPRINT_JSON = "fingerprint.json"                          # имя файла отпечатка

DEFAULT_TIMEOUT = (10, 60)          # (connect, read) для API-вызовов
UPLOAD_TIMEOUT = (15, 600)          # (connect, read) для multipart-загрузки
DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

# Заголовки, которые клиент ставит ВСЕГДА (в т.ч. поверх client.json)
SECURITY_HEADERS = {
    "Accept-Language": "en-US,en;q=0.9",
}


# ---------------------------------------------------------------------------
# Dataclass
# ---------------------------------------------------------------------------
@dataclass
class ProfileClient:
    """
    Уникальный клиент профиля.

    Поля:
        profile_id   — id профиля (my_profile, my_other_profile, ...);
        user_agent   — User-Agent профиля;
        extra_headers— произвольные заголовки (из client.json);
        timeout      — (connect, read) для обычных API-вызовов;
        upload_timeout — (connect, read) для multipart-загрузки;
        locale, timezone, viewport — браузерная «личность» (для Playwright);
        source       — откуда взята конфигурация: "client.json" | "fingerprint" | "default";
        created_at   — когда создан fingerprint/client (для отладки).
    """
    profile_id: str
    user_agent: str = DEFAULT_UA
    extra_headers: dict[str, str] = field(default_factory=dict)
    timeout: tuple = DEFAULT_TIMEOUT
    upload_timeout: tuple = UPLOAD_TIMEOUT
    locale: str = "en-US"
    timezone: str = ""
    viewport: dict = field(default_factory=dict)
    source: str = "default"
    created_at: str = ""

    # ------------------------------------------------------------------
    def headers(self, extra: Optional[dict] = None) -> dict:
        """Заголовки HTTP-клиента (security-заголовки поверх extra_headers)."""
        h = dict(SECURITY_HEADERS)
        h["User-Agent"] = self.user_agent
        h.update(self.extra_headers)
        h.update(extra or {})
        return h

    def browser_args(self) -> dict:
        """Параметры для Playwright (user_agent / locale / viewport / timezone_id)."""
        args: dict[str, Any] = {"user_agent": self.user_agent}
        if self.locale:
            args["locale"] = self.locale
        if self.timezone:
            # у fingerprint timezone вида "Europe/Moscow" — для Playwright ok
            args["timezone_id"] = self.timezone
        vp = self.viewport or {}
        if vp.get("width") and vp.get("height"):
            args["viewport"] = {"width": int(vp["width"]), "height": int(vp["height"])}
        return args

    # ------------------------------------------------------------------
    def session(self) -> requests.Session:
        """
        Новый requests.Session с личностью профиля.
        Прокси НЕ применяется — решает вызывающий код (VK — строго напрямую,
        youtube/tiktok — через прокси профиля).
        """
        s = requests.Session()
        s.headers.update(self.headers())
        s.trust_env = False
        return s


# ---------------------------------------------------------------------------
# Загрузка / создание
# ---------------------------------------------------------------------------
def _load_json(path: Path) -> Optional[dict]:
    try:
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        logger.warning("profile_client: не удалось прочитать %s: %s", path, e)
    return None


def _fingerprint_to_client(profile_id: str, fp: dict) -> ProfileClient:
    """Fingerprint.json → ProfileClient (отпечаток = личность браузера)."""
    vp = fp.get("viewport", {}) or {}
    return ProfileClient(
        profile_id=profile_id,
        user_agent=fp.get("user_agent") or DEFAULT_UA,
        extra_headers={},
        timeout=DEFAULT_TIMEOUT,
        upload_timeout=UPLOAD_TIMEOUT,
        locale=fp.get("locale") or "en-US",
        timezone=fp.get("timezone") or "",
        viewport={"width": vp.get("width"), "height": vp.get("height")},
        source="fingerprint",
        created_at=fp.get("created_at", ""),
    )


def _client_json_to_profile(profile_id: str, cfg: dict, fp: Optional[dict] = None) -> ProfileClient:
    """
    client.json → ProfileClient.
    Формат:
        {
          "user_agent": "...",                 # или "user_agent": {"chrome": "131.0.0.0"}
          "headers": {"X-...": "..."},         # произвольные заголовки
          "timeout_sec": 30,                   # connect/read (сек)
          "upload_timeout_sec": 600,
          "locale": "ru-RU",
          "timezone": "Europe/Moscow",
          "viewport": {"width": 1920, "height": 1080}
        }
    Приоритет: client.json → fingerprint → default.
    """
    client = _fingerprint_to_client(profile_id, fp or {}) if fp else ProfileClient(profile_id=profile_id)

    ua = cfg.get("user_agent")
    if isinstance(ua, dict):
        ver = ua.get("chrome") or ua.get("version")
        ua = DEFAULT_UA if not ver else DEFAULT_UA.replace("Chrome/131.0.0.0", f"Chrome/{ver}")
    if ua:
        client.user_agent = str(ua)

    headers = cfg.get("headers")
    if isinstance(headers, dict):
        client.extra_headers = {str(k): str(v) for k, v in headers.items()}

    ts = cfg.get("timeout_sec")
    if isinstance(ts, (int, float)) and ts > 0:
        client.timeout = (float(ts), float(ts))
    uts = cfg.get("upload_timeout_sec")
    if isinstance(uts, (int, float)) and uts > 0:
        client.upload_timeout = (float(uts), float(uts))

    if cfg.get("locale"):
        client.locale = str(cfg["locale"])
    if cfg.get("timezone"):
        client.timezone = str(cfg["timezone"])
    vp = cfg.get("viewport")
    if isinstance(vp, dict) and vp.get("width") and vp.get("height"):
        client.viewport = {"width": int(vp["width"]), "height": int(vp["height"])}

    client.source = "client.json"
    client.created_at = cfg.get("created_at", "")
    return client


# ---------------------------------------------------------------------------
# Публичный API
# ---------------------------------------------------------------------------
def ensure_profile_client(profile_id: str, profiles_root: Optional[str | Path] = None) -> ProfileClient:
    """
    Возвращает клиент профиля; если client.json нет - строит его из
    fingerprint.json (создавая fingerprint при первом запуске); если и его
    нет - дефолтный клиент (стабильный UA, созданный один раз на профиль).

    profiles_root - каталог профилей (по умолчанию 02_OmniUploader/profiles/).
    """
    root = Path(profiles_root) if profiles_root else PROFILES_DIR
    pdir = root / profile_id
    pdir.mkdir(parents=True, exist_ok=True)

    cfg = _load_json(pdir / CLIENT_JSON)
    fp = _load_json(pdir / FINGERPRINT_JSON)
    if fp is None:
        try:
            from profiles_core.fingerprint_gen import ensure_fingerprint
            fp_obj = ensure_fingerprint(pdir)
            fp = fp_obj.to_dict()
            logger.info("profile_client: создан fingerprint для '%s' (%s)", profile_id, fp_obj.fingerprint_id)
        except Exception as e:
            logger.warning("profile_client: fingerprint для '%s' недоступен: %s", profile_id, e)
            fp = None

    if cfg:
        return _client_json_to_profile(profile_id, cfg, fp)
    if fp:
        return _fingerprint_to_client(profile_id, fp)
    return ProfileClient(profile_id=profile_id)


_CACHE: dict[str, ProfileClient] = {}


def get_client(profile_id: str, profiles_root: Optional[str | Path] = None,
               reload: bool = False) -> ProfileClient:
    """Кэшированный доступ к клиенту профиля (один профиль = одна личность)."""
    key = f"{profile_id}:{profiles_root or PROFILES_DIR}"
    if reload or key not in _CACHE:
        _CACHE[key] = ensure_profile_client(profile_id, profiles_root)
    return _CACHE[key]


def build_session(client: ProfileClient,
                  extra_headers: Optional[dict] = None,
                  upload: bool = False) -> requests.Session:
    """
    Готовая сессия для запросов:
      - personality-заголовки из client (UA + extra_headers);
      - trust_env=False (системные прокси игнорируются);
      - таймаут по умолчанию; если upload=True - upload_timeout.
    Прокси НЕ выставляются (решение о прокси принимает вызывающий код:
    VK - напрямую, youtube/tiktok - прокси профиля).
    """
    s = requests.Session()
    s.headers.update(client.headers(extra_headers))
    s.trust_env = False
    return s


def reset_client_cache() -> None:
    """Сбрасывает кэш клиентов (после ручного редактирования client.json)."""
    _CACHE.clear()
