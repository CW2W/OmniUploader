"""
uploaders/vk_longpoll.py
OmniUploader — Bots Long Poll API для сообщества VK.

Получает события сообщества (видео, стена, донат, сообщения) в реальном времени
через groups.getLongPollServer + act=a_check цикл.

Использование:
    from uploaders.vk_longpoll import VKLongPoll, LPEvent

    lp = VKLongPoll(access_token="YOUR_TOKEN_HERE", group_id=000000000)
    for event in lp.listen():
        print(event.type, event.object)

    # или с коллбэком:
    lp = VKLongPoll(token, group_id, on_event=my_handler)
    lp.run()  # бесконечный цикл

Провайдер сессии: VK всегда напрямую (proxies=None, trust_env=False).
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import requests

logger = logging.getLogger(__name__)

VK_API_BASE = "https://api.vk.com/method"
VK_API_VERSION = "5.199"
LP_WAIT = 25          # рекомендация VK: wait=25 (макс 90, прокси обрывают после 30)
LP_MAX_RETRIES = 5    # подряд failed=2/3 -> переподключение
LP_RECONNECT_DELAY = 2.0


@dataclass
class LPEvent:
    """Одно событие Bots Long Poll."""
    type: str                          # wall_post_new, video_new, donut_subscription_create, ...
    object: dict                       # тело события
    group_id: int = 0
    event_id: str = ""
    api_version: str = ""
    raw: dict = field(default_factory=dict, repr=False)

    def to_dict(self) -> dict:
        return {
            "type": self.type,
            "object": self.object,
            "group_id": self.group_id,
            "event_id": self.event_id,
            "api_version": self.api_version,
        }


class VKLongPoll:
    """
    Цикл Bots Long Poll API для одного сообщества.

    Args:
        access_token: токен (user или community — оба работают с groups.getLongPollServer).
        group_id: ID сообщества (положительный, как в profiles.json).
        on_event: опциональный коллбэк(event: LPEvent) — вызывается на каждое событие.
        wait: время ожидания long-запроса (сек, по умолчанию 25).
        api_version: версия VK API.
    """

    def __init__(
        self,
        access_token: str,
        group_id: int,
        on_event: Optional[Callable[[LPEvent], None]] = None,
        wait: int = LP_WAIT,
        api_version: str = VK_API_VERSION,
    ):
        self.token = access_token
        self.group_id = int(group_id)
        self.on_event = on_event
        self.wait = wait
        self.api_version = api_version
        self._session = requests.Session()
        self._session.trust_env = False
        self._session.proxies = {"http": None, "https": None}
        self._server = ""
        self._key = ""
        self._ts = "0"
        self._running = False
        self._fail_count = 0

    # ------------------------------------------------------------------
    # Публичный API
    # ------------------------------------------------------------------

    def connect(self) -> bool:
        """Получить server/key/ts через groups.getLongPollServer. True при успехе."""
        try:
            r = self._session.get(
                f"{VK_API_BASE}/groups.getLongPollServer",
                params={
                    "access_token": self.token,
                    "v": self.api_version,
                    "group_id": self.group_id,
                },
                timeout=30,
            )
            data = r.json()
        except Exception as e:
            logger.error("VKLongPoll: connect request error: %s", e)
            return False

        if "response" not in data:
            err = data.get("error", {})
            logger.error("VKLongPoll: getLongPollServer error %s: %s",
                         err.get("error_code"), err.get("error_msg"))
            return False

        resp = data["response"]
        self._server = resp["server"]
        self._key = resp["key"]
        self._ts = str(resp.get("ts", "0"))
        self._fail_count = 0
        logger.info("VKLongPoll: connected to %s (ts=%s, group=%d)",
                    self._server, self._ts, self.group_id)
        return True

    def poll_once(self) -> list[LPEvent]:
        """
        Один long-запрос (a_check). Возвращает список событий (может быть пустым).
        При failed=1 — автоматически подхватывает новый ts.
        При failed=2/3 — переподключается (до LP_MAX_RETRIES подряд).
        """
        if not self._server:
            if not self.connect():
                return []

        try:
            r = self._session.get(
                self._server,
                params={
                    "act": "a_check",
                    "key": self._key,
                    "ts": self._ts,
                    "wait": self.wait,
                },
                timeout=self.wait + 10,
            )
            data = r.json()
        except Exception as e:
            logger.warning("VKLongPoll: poll error: %s", e)
            time.sleep(LP_RECONNECT_DELAY)
            return []

        # --- ошибка ключа/истёкшая история ---
        if "failed" in data:
            failed = data["failed"]
            if failed == 1:
                # история устарела — новый ts
                self._ts = str(data.get("ts", self._ts))
                logger.info("VKLongPoll: failed=1 (stale), new ts=%s", self._ts)
                return []
            elif failed in (2, 3):
                # ключ истёк / информация утрачена — переподключение
                self._fail_count += 1
                logger.warning("VKLongPoll: failed=%d (attempt %d/%d)",
                               failed, self._fail_count, LP_MAX_RETRIES)
                if self._fail_count >= LP_MAX_RETRIES:
                    logger.error("VKLongPoll: too many reconnects, giving up")
                    self._running = False
                    return []
                self._server = ""
                time.sleep(LP_RECONNECT_DELAY)
                return []
            else:
                logger.error("VKLongPoll: unknown failed=%d: %s", failed, data)
                return []

        self._fail_count = 0
        self._ts = str(data.get("ts", self._ts))

        # --- события ---
        events = []
        for u in data.get("updates", []):
            ev = LPEvent(
                type=u.get("type", ""),
                object=u.get("object", {}),
                group_id=u.get("group_id", self.group_id),
                event_id=u.get("event_id", ""),
                api_version=u.get("v", ""),
                raw=u,
            )
            events.append(ev)
            if self.on_event:
                try:
                    self.on_event(ev)
                except Exception as e:
                    logger.error("VKLongPoll: on_event error: %s", e)

        return events

    def listen(self):
        """
        Генератор событий: бесконечный цикл poll_once.
        Останавливается при stop() или исчерпании рекомнектов.
        """
        self._running = True
        while self._running:
            events = self.poll_once()
            yield from events

    def run(self):
        """Блокирующий цикл: listen() + on_event коллбэки (если задан)."""
        for _ in self.listen():
            pass  # on_event уже вызван внутри poll_once

    def stop(self):
        """Остановить цикл (для run()/listen())."""
        self._running = False

    # ------------------------------------------------------------------
    # Утилиты
    # ------------------------------------------------------------------

    def get_settings(self) -> dict:
        """groups.getLongPollSettings — какие события включены (read-only)."""
        try:
            r = self._session.get(
                f"{VK_API_BASE}/groups.getLongPollSettings",
                params={
                    "access_token": self.token,
                    "v": self.api_version,
                    "group_id": self.group_id,
                },
                timeout=30,
            )
            data = r.json()
            if "response" in data:
                return data["response"]
            return {"error": data.get("error")}
        except Exception as e:
            return {"error": str(e)}

    def set_event(self, event_name: str, enabled: bool) -> bool:
        """groups.setLongPollSettings — включить/выключить одно событие."""
        try:
            r = self._session.post(
                f"{VK_API_BASE}/groups.setLongPollSettings",
                data={
                    "access_token": self.token,
                    "v": self.api_version,
                    "group_id": self.group_id,
                    "event_name": event_name,
                    "enabled": 1 if enabled else 0,
                },
                timeout=30,
            )
            data = r.json()
            return "response" in data
        except Exception:
            return False

    def __repr__(self) -> str:
        return (f"VKLongPoll(group_id={self.group_id}, "
                f"server={self._server!r}, ts={self._ts!r})")
