"""
profiles_core/proxy_router.py
Спринт 2 — OmniUploader

Класс ProxyRouter: управление списком прокси,
маршрутизация сессий по платформам (youtube/tiktok — строго через прокси,
vk — принудительно без прокси).

Проверки живости прокси (check_proxy / _resolve_country / get_working_proxies)
вынесены в profiles_core/proxy_checks.py (лимит 1000 строк на модуль) —
миксин ProxyRouterChecks подмешан в ProxyRouter в конце модуля.
"""

from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass, field
from typing import Optional

import requests

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Исключения
# ---------------------------------------------------------------------------
class ProxyRequiredError(Exception):
    """Бросается когда платформа требует прокси, но он недоступен."""

    def __init__(self, platform: str, reason: str = ""):
        self.platform = platform
        self.reason = reason
        super().__init__(f"Proxy required for '{platform}': {reason or 'no working proxy available'}")


# ---------------------------------------------------------------------------
# Dataclass для конфигурации прокси
# ---------------------------------------------------------------------------
@dataclass
class ProxyConfig:
    """Одна прокси-адресация."""
    scheme: str          # "socks5" | "http"
    host: str
    port: int
    username: Optional[str] = None
    password: Optional[str] = None
    country: Optional[str] = None   # ISO alpha-2, если известно
    label: Optional[str] = None     # человекочитаемое имя
    id: Optional[str] = None        # ключ в configs/proxies.json (для привязки)
    enabled: bool = True

    @property
    def url(self) -> str:
        """Возвращает URL прокси в формате, пригодном для requests."""
        auth = ""
        if self.username and self.password:
            auth = f"{self.username}:{self.password}@"
        return f"{self.scheme}://{auth}{self.host}:{self.port}"

    def __str__(self) -> str:
        host_part = f"{self.host}:{self.port}"
        if self.username:
            host_part = f"{self.username}@{host_part}"
        return f"[{self.scheme}] {host_part}"


# ---------------------------------------------------------------------------
# Парсинг URL прокси (общий для proxy_router и bootstrap)
# ---------------------------------------------------------------------------
def parse_proxy_url(url: str) -> dict:
    """
    Разбирает строку прокси в dict-поля ProxyConfig.

    Поддерживаемые форматы:
      "socks5://user:pass@host:port"   — стандартный URL
      "socks5://host:port:user:pass"   — формат поставщика (двоеточия вместо @:/)
      "http://host:port"               — без авторизации
    """
    from urllib.parse import urlparse

    url = url.strip()
    scheme, _, body = url.partition("://")
    scheme = (scheme or "socks5").lower()
    host = username = password = ""
    port_num = 0

    if "@" in body or body.count(":") <= 1:
        # Стандартный URL "scheme://user:pass@host:port" или "scheme://host:port"
        parsed = urlparse(url)
        host = parsed.hostname or ""
        port_num = parsed.port or 0
        username = parsed.username or ""
        password = parsed.password or ""
    else:
        # Формат поставщика "scheme://host:port:user:pass"
        parts = body.split(":")
        host = parts[0]
        try:
            port_num = int(parts[1])
        except (ValueError, IndexError):
            port_num = 1080
        if len(parts) >= 4:
            username = parts[2]
            password = parts[3]

    if not port_num:
        port_num = 1080

    return {
        "scheme": scheme,
        "host": host,
        "port": port_num,
        "username": username,
        "password": password,
    }


def proxy_from_dict(data: dict) -> ProxyConfig:
    """ProxyConfig из dict (поля: id, url/cheme, host, port, username, ...)."""
    if data.get("url"):
        fields = parse_proxy_url(data["url"])
    else:
        fields = {
            "scheme": data.get("scheme", "socks5"),
            "host": data.get("host", ""),
            "port": int(data.get("port", 0) or 0),
            "username": data.get("username") or None,
            "password": data.get("password") or None,
        }
    return ProxyConfig(
        scheme=fields["scheme"],
        host=fields["host"],
        port=fields["port"],
        username=fields.get("username") or None,
        password=fields.get("password") or None,
        country=data.get("country"),
        label=data.get("label"),
        id=data.get("id"),
        enabled=bool(data.get("enabled", True)),
    )


# ---------------------------------------------------------------------------
# Результат проверки прокси
# ---------------------------------------------------------------------------
@dataclass
class ProxyCheckResult:
    """Результат проверки одной прокси."""
    proxy: ProxyConfig
    is_alive: bool
    resolved_ip: Optional[str] = None
    resolved_country: Optional[str] = None
    ping_ms: Optional[float] = None
    error: Optional[str] = None


# ---------------------------------------------------------------------------
# ProxyRouterChecks (миксин проверок живости прокси — proxy_checks.py).
# Импорт в конце модуля: proxy_checks импортирует ProxyConfig/ProxyCheckResult
# из proxy_router — прямой импорт в начале дал бы циклическую зависимость.
# ---------------------------------------------------------------------------
from .proxy_checks import ProxyRouterChecks as _ProxyRouterChecks  # noqa: E402


class ProxyRouter(_ProxyRouterChecks):
    """
    Хранит список прокси, проверяет их и возвращает сессии
    в зависимости от целевой платформы.

    Правила:
      - youtube, tiktok  → сессия ОБЯЗАТЕЛЬНО с рабочей прокси.
                           Если прокси нет / мёртва → ProxyRequiredError.
      - vk               → сессия БЕЗ прокси (trust_env=False,
                           proxies={"http": None, "https": None}).
      - остальные        → сессия с прокси если есть рабочая, иначе plain.
    """

    # Платформы, для которых прокси строго обязательна
    PROXY_REQUIRED_PLATFORMS = {"youtube", "tiktok"}
    # Платформы, для которых прокси запрещена
    PROXY_FORBIDDEN_PLATFORMS = {"vk"}

    def __init__(self, proxies: Optional[list[ProxyConfig]] = None):
        self._proxies: list[ProxyConfig] = list(proxies or [])
        # Кэш результатов проверки: url -> (timestamp, ProxyCheckResult)
        self._check_cache: dict[str, tuple[float, ProxyCheckResult]] = {}
        self._cache_ttl: float = 300.0  # 5 минут
        # Привязка "профиль:платформа" -> id прокси из configs/proxies.json.
        # Заполняется bootstrap-ом из профилей (profile.proxy_id, platforms.*.proxy_id).
        self.bindings: dict[str, str] = {}
        # ЖЁСТКАЯ привязка "профиль" -> конкретный ProxyConfig (profile.proxy_id).
        # Заполняется bootstrap-ом. Профиль работает ТОЛЬКО через свою прокси:
        # никакого пула и никакого случайного выбора.
        self._profile_proxies: dict[str, ProxyConfig] = {}

    # ------------------------------------------------------------------
    # Жёсткая привязка профиль -> прокси
    # ------------------------------------------------------------------
    def set_profile_proxy(self, profile_id: str, proxy: ProxyConfig) -> None:
        """Регистрирует единственный прокси профиля (жёсткая привязка)."""
        if not profile_id:
            return
        self._profile_proxies[profile_id] = proxy

    def get_profile_proxy(self, profile_id: str) -> Optional[ProxyConfig]:
        """Прокси, жёстко привязанная к профилю (или None)."""
        if not profile_id:
            return None
        return self._profile_proxies.get(profile_id)

    # ------------------------------------------------------------------
    # Управление списком
    # ------------------------------------------------------------------
    def add_proxy(self, proxy: ProxyConfig) -> None:
        """Добавляет прокси в список (без дубликатов по URL или id)."""
        existing = {p.url for p in self._proxies}
        ids = {p.id for p in self._proxies if p.id}
        if proxy.url in existing or (proxy.id and proxy.id in ids):
            return
        self._proxies.append(proxy)
        logger.debug("ProxyRouter: added %s", proxy)

    def add_bindings(self, bindings: dict[str, str]) -> None:
        """Регистрирует привязки "профиль[:платформа]" -> id прокси."""
        self.bindings.update(bindings)

    def bind(self, profile_id: str, proxy_id: str, platform: Optional[str] = None) -> None:
        """Привязывает прокси к профилю (и опционально к платформе профиля)."""
        key = f"{profile_id}:{platform}" if platform else profile_id
        self.bindings[key] = proxy_id

    def resolve_proxy_id(self, profile_id: str = "", platform: str = "") -> Optional[str]:
        """
        Ищет id прокси по привязкам. Приоритет:
          1. точная привязка "{profile}:{platform}"
          2. привязка профиля "{profile}"
          3. привязка платформы ":{platform}"
        """
        for key in (f"{profile_id}:{platform}", profile_id, f":{platform}"):
            if key and key in self.bindings:
                return self.bindings[key]
        return None

    def resolve(self,
                profile_id: str = "",
                platform: str = "",
                proxy_id: Optional[str] = None,
                proxy_cfg: Optional[ProxyConfig] = None) -> Optional[ProxyConfig]:
        """
        Разрешает конкретную прокси (без проверки живучести).

        Приоритет:
          1. явный proxy_cfg / proxy_id в вызове;
          2. привязка "{profile}:{platform}" из configs/proxies.json;
          3. привязка профиля (proxy_id профиля);
          4. привязка платформы;
          5. None — вызывающий решает сам (пул / direct).
        """
        if proxy_cfg is not None:
            return proxy_cfg
        target_id = proxy_id or self.resolve_proxy_id(profile_id, platform)
        if target_id:
            for p in self._proxies:
                if p.id == target_id:
                    return p
            logger.warning("ProxyRouter: привязка на неизвестный proxy_id=%s", target_id)
        return None

    def check_all(self) -> list[ProxyCheckResult]:
        """Проверяет все прокси пула, возвращает результаты (одновременно)."""
        return [self.check_proxy(p) for p in self._proxies]

    def remove_proxy(self, proxy_url: str) -> bool:
        """Удаляет прокси по URL. Возвращает True если удалена."""
        before = len(self._proxies)
        self._proxies = [p for p in self._proxies if p.url != proxy_url]
        self._check_cache.pop(proxy_url, None)
        return len(self._proxies) < before

    @property
    def proxies(self) -> list[ProxyConfig]:
        return list(self._proxies)

    def get_random_proxy(self) -> Optional[ProxyConfig]:
        """Возвращает случайную прокси из списка или None."""
        if not self._proxies:
            return None
        return random.choice(self._proxies)

    # ------------------------------------------------------------------
    # Проверка прокси
    # ------------------------------------------------------------------

    def get_session(self,
                    platform: str,
                    proxy_cfg: Optional[ProxyConfig] = None,
                    profile_id: str = "") -> requests.Session:
        """
        Возвращает requests.Session, настроенную под платформу.

        Правила (2026-12): никакого пула и никакой случайной прокси.
        Профиль работает ТОЛЬКО через СВОЮ жёстко привязанную прокси:

        1. VK (PROXY_FORBIDDEN) — ВСЕГДА напрямую, даже если у профиля
           привязана прокси (исключение: явный proxy_cfg в вызове).
        2. YouTube/TikTok/X (PROXY_REQUIRED) — только прокси профиля;
           если привязки нет или прокси мёртва → ProxyRequiredError.
        3. Прочие (telegram и пр.) — прокси профиля, если она жива,
           иначе прямой выход.

        Args:
            platform: имя платформы ("youtube", "tiktok", "vk", ...).
            proxy_cfg: явная прокси (переопределяет привязку профиля).
            profile_id: id профиля — ключ жёсткой привязки к его прокси.

        Returns:
            Настроенный requests.Session.

        Raises:
            ProxyRequiredError: если платформа требует прокси, но прокси
                                профиля не привязана или мёртва.
        """
        platform = platform.lower().strip()
        session = requests.Session()
        session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
        })

        # VK — строго напрямую (профильная прокси игнорируется)
        if platform in self.PROXY_FORBIDDEN_PLATFORMS and proxy_cfg is None:
            session.trust_env = False
            session.proxies = {"http": None, "https": None}
            logger.debug("get_session: %s → no proxy (direct, профильная прокси игнорируется)", platform)
            return session

        # profile_id может не передаваться (legacy-вызовы) — тогда
        # резолвим прокси по bindings платформы / первая из списка.
        if not profile_id:
            pid = self.resolve_proxy_id("", platform) or ""
            if pid:
                profile_id = pid

        # Прокси профиля (жёсткая привязка) / явная прокси / привязка по id
        explicit = proxy_cfg or self._profile_proxy(profile_id)

        # --- Платформы С прокси (youtube, tiktok, x) ----------------------
        if platform in self.PROXY_REQUIRED_PLATFORMS:
            if explicit is None:
                raise ProxyRequiredError(
                    platform,
                    f"профиль '{profile_id}' не привязан к прокси "
                    "(задайте proxy_id в configs/profiles.json)",
                )
            result = self.check_proxy(explicit)
            if not result.is_alive:
                raise ProxyRequiredError(
                    platform,
                    f"прокси профиля '{profile_id}' ({result.proxy}) DEAD: {result.error}",
                )
            self._apply_proxy(session, explicit)
            logger.debug("get_session: %s (profile=%s) → proxy %s", platform, profile_id, explicit)
            return session

        # --- Прочие платформы: прокси профиля, если жива, иначе plain ----
        if explicit is not None:
            result = self.check_proxy(explicit)
            if result.is_alive:
                self._apply_proxy(session, explicit)
                logger.debug("get_session: %s (profile=%s) → proxy %s", platform, profile_id, explicit)
                return session
            logger.warning(
                "get_session: %s — прокси профиля '%s' DEAD (%s), прямой выход",
                platform, profile_id, result.error,
            )
        session.trust_env = False
        session.proxies = {"http": None, "https": None}
        return session

    @staticmethod
    def _apply_proxy(session: requests.Session, proxy: ProxyConfig) -> None:
        """Применяет прокси к сессии.

        socks5 -> socks5h: DNS-резолв через прокси (локальный DNS не может
        зарезолвить целевой хост в прокси-сети, сервер отклоняет handshake).
        """
        url = proxy.url.replace("socks5://", "socks5h://", 1)
        session.proxies = {
            "http": url,
            "https": url,
        }
        session.trust_env = False  # игнорируем системные прокси

    # ------------------------------------------------------------------
    # Сессия «личность профиля + прокси профиля» — единая точка
    # ------------------------------------------------------------------
    def session_for_profile(self,
                            profile_id: str,
                            platform: str,
                            client=None,
                            upload: bool = False) -> requests.Session:
        """
        Сессия «личность профиля + прокси профиля» — единая точка.

        Порядок:
          1. Заголовки (User-Agent и пр.) — из уникального клиента профиля
             (profiles_core.profile_client.ProfileClient: client.json →
             fingerprint.json → default). Если client=None — стандартный UA.
          2. Прокси — правило платформы (VK — строго напрямую; youtube/tiktok —
             прокси профиля, иначе ProxyRequiredError).

        upload=True → таймаут (client.upload_timeout), иначе client.timeout.
        """
        platform = platform.lower().strip()

        if client is not None:
            session = requests.Session()
            session.headers.update(client.headers())
            tt = client.upload_timeout if upload else client.timeout
            session.timeout = tt
        else:
            session = requests.Session()
            session.headers.update({
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "en-US,en;q=0.9",
            })

        if platform in self.PROXY_FORBIDDEN_PLATFORMS:
            session.trust_env = False
            session.proxies = {"http": None, "https": None}
            logger.debug("session_for_profile: %s (%s) → no proxy (direct)", platform, profile_id)
            return session

        # profile_id может не передаваться (legacy-вызовы) — резолвим
        # прокси по bindings платформы.
        if not profile_id:
            pid = self.resolve_proxy_id("", platform) or ""
            if pid:
                profile_id = pid

        proxy = self._profile_proxy(profile_id)
        if platform in self.PROXY_REQUIRED_PLATFORMS:
            if proxy is None:
                raise ProxyRequiredError(
                    platform,
                    f"профиль '{profile_id}' не привязан к прокси "
                    "(задайте proxy_id в configs/profiles.json)",
                )
            result = self.check_proxy(proxy)
            if not result.is_alive:
                raise ProxyRequiredError(
                    platform,
                    f"прокси профиля '{profile_id}' ({result.proxy}) DEAD: {result.error}",
                )
            self._apply_proxy(session, proxy)
            logger.debug("session_for_profile: %s (%s) → proxy %s", platform, profile_id, proxy)
            return session

        if proxy is not None:
            result = self.check_proxy(proxy)
            if result.is_alive:
                self._apply_proxy(session, proxy)
                logger.debug("session_for_profile: %s (%s) → proxy %s", platform, profile_id, proxy)
                return session
            logger.warning(
                "session_for_profile: %s (%s) — прокси DEAD (%s), прямой выход",
                platform, profile_id, result.error,
            )
        session.trust_env = False
        session.proxies = {"http": None, "https": None}
        return session

    def _profile_proxy(self, profile_id: str) -> Optional[ProxyConfig]:
        """Прокси профиля: жёсткая привязка, затем binding-реестр (id → ProxyConfig)."""
        if not profile_id:
            return None
        direct = self._profile_proxies.get(profile_id)
        if direct is not None:
            return direct
        bind_id = self.resolve_proxy_id(profile_id)
        if bind_id:
            for p in self._proxies:
                if p.id == bind_id:
                    return p
        return None

    # ------------------------------------------------------------------
    # Сериализация
    # ------------------------------------------------------------------
    def to_dict(self) -> dict:
        return {
            "proxies": [
                {
                    "scheme": p.scheme,
                    "host": p.host,
                    "port": p.port,
                    "username": p.username,
                    "password": p.password,
                    "country": p.country,
                    "label": p.label,
                }
                for p in self._proxies
            ]
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ProxyRouter":
        proxies = [
            ProxyConfig(
                scheme=p["scheme"],
                host=p["host"],
                port=int(p["port"]),
                username=p.get("username"),
                password=p.get("password"),
                country=p.get("country"),
                label=p.get("label"),
            )
            for p in data.get("proxies", [])
        ]
        return cls(proxies=proxies)

