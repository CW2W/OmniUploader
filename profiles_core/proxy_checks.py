"""
profiles_core/proxy_checks.py
OmniUploader — проверки живости прокси для ProxyRouter
(check_proxy: подключение через прокси к api.ipify.org, реальный IP, страна,
пинг; get_working_proxies: проверка ВСЕГО пула с кэшем).

Вынесено из proxy_router.py (лимит 1000 строк на модуль). ProxyRouterChecks —
миксин, подмешанный в ProxyRouter в конце proxy_router.py (ленивый импорт):
использует списки _proxies / _check_cache и dataclass ProxyCheckResult.
"""

from __future__ import annotations

import logging
import time
from typing import Optional

import requests

from .proxy_router import ProxyConfig, ProxyCheckResult

logger = logging.getLogger(__name__)

# Кэш проверок живёт, пока жив процесс. TTL — секунд.
CHECK_CACHE_TTL = 60.0


class ProxyRouterChecks:
    """Миксин: проверки живости прокси (используется внутри ProxyRouter)."""

    def check_proxy(self, proxy_cfg: ProxyConfig, timeout: float = 5.0) -> ProxyCheckResult:
        """
        Проверяет прокси: подключается через неё к api.ipify.org / ipinfo.io,
        определяет реальный IP, страну и пинг.

        Args:
            proxy_cfg: конфигурация прокси.
            timeout: таймаут подключения в секундах (по умолчанию 5).

        Returns:
            ProxyCheckResult с результатом проверки.
        """
        # Проверить кэш
        now = time.monotonic()
        cached = self._check_cache.get(proxy_cfg.url)
        if cached and (now - cached[0]) < self._cache_ttl:
            logger.debug("check_proxy: cache hit for %s", proxy_cfg)
            return cached[1]

        result = ProxyCheckResult(proxy=proxy_cfg, is_alive=False)
        start = time.monotonic()

        try:
            # Сначала проверяем, что прокси отвечает вообще
            test_url = "https://api.ipify.org?format=json"
            # socks5 -> socks5h: DNS-резолв через прокси (иначе сервер отклоняет
            # handshake: локальный DNS не резолвит целевой хост через прокси-сеть)
            check_url = proxy_cfg.url.replace("socks5://", "socks5h://", 1)
            proxies = {"http": check_url, "https": check_url}

            resp = requests.get(
                test_url,
                proxies=proxies,
                timeout=timeout,
                verify=True,
            )
            ping_ms = (time.monotonic() - start) * 1000.0

            if resp.status_code == 200:
                data = resp.json()
                result.is_alive = True
                result.resolved_ip = data.get("ip")
                result.ping_ms = round(ping_ms, 1)
                # Страна определяется отдельно (см. ниже)
                self._resolve_country(proxy_cfg, result)
            else:
                result.error = f"HTTP {resp.status_code}"

        except requests.exceptions.SSLError as e:
            result.error = f"SSL error: {e}"
        except requests.exceptions.ProxyError as e:
            result.error = f"Proxy error: {e}"
        except requests.exceptions.ConnectTimeout:
            result.error = "Connection timeout"
        except requests.exceptions.ReadTimeout:
            result.error = "Read timeout"
        except requests.exceptions.RequestException as e:
            result.error = str(e)
        except Exception as e:
            result.error = f"Unexpected: {e}"

        if result.is_alive:
            logger.info(
                "ProxyRouter: %s ALIVE ip=%s country=%s ping=%.0fms",
                proxy_cfg, result.resolved_ip, result.resolved_country, result.ping_ms or 0,
            )
        else:
            logger.warning("ProxyRouter: %s DEAD (%s)", proxy_cfg, result.error)

        # Кэшируем
        self._check_cache[proxy_cfg.url] = (now, result)
        return result

    def _resolve_country(self, proxy_cfg: ProxyConfig, result: ProxyCheckResult) -> None:
        """Определяет страну по IP через ipinfo.io (best-effort)."""
        try:
            ip = result.resolved_ip
            if not ip:
                return
            resp = requests.get(
                f"https://ipinfo.io/{ip}/json",
                timeout=3.0,
            )
            if resp.status_code == 200:
                data = resp.json()
                result.resolved_country = data.get("country")
        except Exception:
            # Не критично — используем country из конфигуркации если задана
            if proxy_cfg.country:
                result.resolved_country = proxy_cfg.country


    def get_working_proxies(self) -> list[ProxyCheckResult]:
        """
        Проверяет ВСЕ прокси и возвращает список работающих.
        Использует кэш где возможно.
        """
        results = []
        for p in self._proxies:
            r = self.check_proxy(p)
            if r.is_alive:
                results.append(r)
        return results

    # ------------------------------------------------------------------
    # Маршрутизация сессий
    # ------------------------------------------------------------------
