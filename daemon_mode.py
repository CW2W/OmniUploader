"""
daemon_mode.py
OmniUploader — фоновый планировщик публикаций (--run-daemon).
Вынесено из run_uploader.py (лимит 1000 строк на модуль).

Цикл: каждую poll_interval секунду проверяет окна публикации каждого профиля
по аналитике (scheduler/analytics_tracker + schedule_manager), сканирует
watch-папку профиля (sources/local_watcher), фильтрует задачи по publish_at
и публикует через загрузчик профиля (жёсткая привязка профиль→прокси).
"""

from __future__ import annotations

import argparse
import logging
import time
from datetime import datetime
from pathlib import Path

from bootstrap import get_app, load_profiles, get_profile_uploader  # noqa: E402
from cli_utils import OMNI_DIR, VALID_PLATFORMS  # noqa: E402
from sources.local_watcher import LocalWatcher  # noqa: E402

logger = logging.getLogger("run_uploader")

def cmd_daemon(args: argparse.Namespace) -> int:
    """Фоновый планировщик публикаций с учётом аналитики и расписания."""
    from scheduler.schedule_manager import should_upload_now, get_optimal_slot
    from scheduler.analytics_tracker import load_analytics, should_refresh_analytics

    logger.info("=== SMART DAEMON MODE ===")

    # Быстрая проверка здоровья системы перед запуском демона
    logger.info("Проверка конфигурации...")
    config_ok = True
    profiles_json = OMNI_DIR / "configs" / "profiles.json"
    proxies_json = OMNI_DIR.parent / "01_CutterStudio" / "configs" / "proxies.json"
    if not profiles_json.exists():
        logger.error("Отсутствует configs/profiles.json")
        config_ok = False
    if not proxies_json.exists():
        logger.warning("Отсутствует 01_CutterStudio/configs/proxies.json (прокси не будут работать)")

    profiles_list = load_profiles()
    if not profiles_list:
        logger.error("Нет профилей в configs/profiles.json")
        config_ok = False
    else:
        logger.info("Профили: %s", [p.get("id") for p in profiles_list])

    # Проверка LM Studio (не фатально)
    try:
        import requests as req_lib
        r = req_lib.get("http://localhost:1234/v1/models", timeout=5)
        if r.status_code == 200:
            logger.info("LM Studio доступна для обогащения описаний")
        else:
            logger.warning("LM Studio не отвечает (описания будут без LLM)")
    except Exception:
        logger.warning("LM Studio недоступна — fallback на шаблоны профилей")

    if not config_ok:
        logger.error("Конфигурация не готова для демона. Запустите healthcheck.py.")
        return 1

    logger.info("Платформы: %s", VALID_PLATFORMS)
    logger.info("Ожидание задач (Ctrl+C для остановки)...")

    app = get_app()
    poll_interval = 60  # секунд между проверками

    try:
        while True:
            now = datetime.now()
            profiles = load_profiles()

            for profile in profiles:
                pid = profile.get("id", "")
                watch_dir = profile.get("watch_dir", "")
                if not watch_dir or not Path(watch_dir).exists():
                    continue

                # Проверяем, открыто ли окно для публикации по аналитике
                analytics = load_analytics(pid)
                if should_refresh_analytics(pid):
                    logger.info("[%s] Кэш аналитики устарел (>24ч)", pid)

                if not should_upload_now(pid, analytics):
                    next_slot = get_optimal_slot(pid, analytics)
                    logger.debug(
                        "[%s] Не время для публикации. Следующий слот: %s",
                        pid,
                        next_slot.strftime("%H:%M"),
                    )
                    continue

                logger.info("[%s] Окно публикации открыто", pid)

                # Профиль может иметь свой bonus-режим
                profile_bonus = profile.get("bonus_enabled", False)
                include_bonus = profile_bonus or getattr(args, "bonus", False)
                watcher = LocalWatcher(
                    watch_dir,
                    profile_name=pid,
                    include_bonus=include_bonus,
                )
                tasks = watcher.scan(app.history_db)
                if not tasks:
                    continue

                # Фильтруем по publish_at
                ready_tasks = []
                for task in tasks:
                    publish_at = task.publish_at
                    if publish_at:
                        try:
                            pub_time = datetime.fromisoformat(publish_at)
                            if pub_time > now:
                                continue
                        except ValueError:
                            pass
                    ready_tasks.append(task)

                if not ready_tasks:
                    logger.info("[%s] Нет задач, готовых к публикации", pid)
                    continue

                logger.info(
                    "[%s] Публикую %d задачу(ч) через прокси: %s",
                    pid,
                    len(ready_tasks),
                    profile.get("proxy_id", "none"),
                )

                for task in ready_tasks:
                    try:
                        uploader = get_profile_uploader(
                            app, pid, task.targets[0] if task.targets else "youtube"
                        )
                        result = uploader.upload(task, profile)
                        if isinstance(result, list):
                            for r in result:
                                status = "OK" if r.get("success") else "FAIL"
                                logger.info("  [%s/%s] %s", pid, r["platform"], status)
                        elif hasattr(result, "url") and not result.error:
                            logger.info("  [%s] OK: %s", pid, result.url)
                    except Exception as e:
                        logger.error("  [%s] Ошибка загрузки: %s", pid, e)

            time.sleep(poll_interval)
    except KeyboardInterrupt:
        logger.info("Daemon остановлен.")
    return 0


