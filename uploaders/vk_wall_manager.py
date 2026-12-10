"""
uploaders/vk_wall_manager.py
OmniUploader — управление записями стены VK-сообщества: wall.delete,
донат-статус (wall.getById) и смена донат-таймера (wall.edit).

Вынесено из vk_uploader.py (лимит 1000 строк на модуль). VKWallManager — mixin
для VKUploader: использует его сессии/токены/_vk_get/_vk_post, поэтому
подмешивается в VKUploader первым базовым классом.
Политика доната (таймеры, уровни) — vk_donation.py.
"""

from __future__ import annotations

import logging

from .base_uploader import UploadResult
from .vk_donation import DonationPolicyError, normalize_duration
from .vk_api import _vk_error

logger = logging.getLogger(__name__)


class VKWallManager:
    """Миксин: удаление записей стены и донат-операции (используется внутри VKUploader)."""

    def delete_wall_post(self, profile_config, post_id: int) -> UploadResult:
        """Удаление записи со стены группы (wall.delete)."""
        vk_cfg = self._get_platform_config(profile_config)
        group_id = self._get_group_id(vk_cfg)
        session = self._get_vk_session(profile_config)
        token = self._live_token(session, vk_cfg)
        if not token:
            return self._build_result(False, error="needs_auth: all VK tokens dead")
        data = self._vk_post(session, "wall.delete",
                             {"owner_id": -group_id, "post_id": post_id}, token)
        ok, err, code = _vk_error(data)
        if not ok:
            if code == 210:
                return self._build_result(False, error="wall.delete: нет доступа к записи (210)")
            return self._build_result(False, error=f"wall.delete: {err}")
        logger.info("VK wall.delete %s_%s OK", group_id, post_id)
        return self._build_result(True, url=f"https://vk.com/wall-{group_id}_{post_id}",
                                  post_id=str(post_id), raw=data.get("response"))

    def get_donut_status(self, profile_config, owner_id: int, post_id: int) -> UploadResult:
        """
        Донат-статус записи на стене (wall.getById, posts="owner_post"):
        donut.is_donut, donut.paid_duration, donut.can_publish_free_copy,
        donut.edit_mode; postponed_id — если запись отложенная.
        """
        vk_cfg = self._get_platform_config(profile_config)
        session = self._get_vk_session(profile_config)
        token = self._live_token(session, vk_cfg)
        if not token:
            return self._build_result(False, error="needs_auth: all VK tokens dead")
        data = self._vk_get(session, "wall.getById",
                            {"posts": f"{owner_id}_{post_id}"}, token)
        ok, err, _code = _vk_error(data)
        if not ok:
            return self._build_result(False, error=f"wall.getById: {err}")
        posts = data.get("response") or []
        post = posts[0] if posts else {}
        donut = post.get("donut") or {}
        logger.info("VK donut status %s_%s: is_donut=%s paid_duration=%s "
                    "can_publish_free_copy=%s edit_mode=%s postponed_id=%s",
                    owner_id, post_id, donut.get("is_donut"), donut.get("paid_duration"),
                    donut.get("can_publish_free_copy"), donut.get("edit_mode"),
                    post.get("postponed_id"))
        return self._build_result(True, url=f"https://vk.com/wall{owner_id}_{post_id}",
                                  post_id=str(post_id),
                                  raw={"post": post, "donut": donut})

    def set_donut_timer(self, profile_config, owner_id: int, post_id: int, duration) -> UploadResult:
        """
        Смена донат-таймера записи (wall.edit, donut_paid_duration) — например,
        открыть для всех раньше срока. duration: -1 (только донаты) или
        86400..604800 секунд, либо алиас ("3d", "донат").
        Примечание (FAQ VK): когда время уже истекло, создаётся бесплатная копия
        платной записи; для отложенной (ещё не опубликованной) записи таймер
        просто меняется. Ошибка 225 — VK Donut не включён в сообществе.
        """
        try:
            duration_sec = normalize_duration(duration)
        except DonationPolicyError as e:
            return self._build_result(False, error=f"donation: {e}")
        vk_cfg = self._get_platform_config(profile_config)
        session = self._get_vk_session(profile_config)
        token = self._live_token(session, vk_cfg)
        if not token:
            return self._build_result(False, error="needs_auth: all VK tokens dead")
        data = self._vk_post(session, "wall.edit", {
            "owner_id": owner_id,
            "post_id": post_id,
            "donut_paid_duration": duration_sec,
        }, token)
        ok, err, code = _vk_error(data)
        if not ok:
            if code == 225:
                return self._build_result(
                    False, error="VK Donut не включён в сообществе (error 225)")
            return self._build_result(False, error=f"wall.edit: {err}")
        logger.info("VK donut timer %s_%s -> %s сек", owner_id, post_id, duration_sec)
        return self._build_result(True, url=f"https://vk.com/wall{owner_id}_{post_id}",
                                  post_id=str(post_id), raw=data.get("response") or {})
