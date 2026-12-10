"""
run_queue.py
OmniUploader — формирование очереди публикаций: чтение манифеста, разбор
метаданных (MetaParser/xlsx), dry-run и исполнение очереди по расписанию.
Вынесено из run_uploader.py (лимит 1000 строк на модуль).
"""

from __future__ import annotations

import argparse
import logging
from datetime import datetime, timedelta
from pathlib import Path

from bootstrap import get_app, get_profile, get_profile_uploader  # noqa: E402
from cli_utils import file_hash, OMNI_DIR  # noqa: E402
from sources.manifest_reader import ManifestReader  # noqa: E402
from sources.meta_parser import MetaParser  # noqa: E402

logger = logging.getLogger("run_queue")

def cmd_queue(args: argparse.Namespace) -> int:
    """Формирует очередь публикаций, проверяет валидность."""
    profile = get_profile(args.profile)
    if profile is None:
        logger.error("Профиль '%s' не найден", args.profile)
        return 1

    app = get_app()
    source_dir = Path(args.manifest).parent if args.manifest else OMNI_DIR / "watch"
    manifest_path = args.manifest

    # Читаем задачи (с фильтром эксклюзивов/бонусов)
    reader = ManifestReader(source_dir)
    tasks = reader.read_manifest(manifest_path, include_bonus=getattr(args, "bonus", False))
    logger.info("Загружено задач из манифеста: %d (bonus=%s)",
                len(tasks), getattr(args, "bonus", False))

    # Если нет манифеста — сканируем папку
    if not tasks:
        watch_dir = profile.get("watch_dir", "")
        if watch_dir and Path(watch_dir).exists():
            watcher = LocalWatcher(
                watch_dir,
                profile_name=profile.get("id", ""),
                include_bonus=getattr(args, "bonus", False),
            )
            tasks = watcher.scan(app.history_db)
            logger.info("Найдено задач из папки: %d (bonus=%s)",
                        len(tasks), getattr(args, "bonus", False))

    if not tasks:
        logger.warning("Нет задач для обработки.")
        return 0

    # Обогащение метаданных: Excel/Google Таблица + LM Studio (уникальные описания)
    meta_parser = _build_meta_parser(source_dir, getattr(args, "meta_table", ""), profile)
    # filename -> {"duration": метка таймера, "level": уровень VK Donut}
    donation_map: dict[str, dict] = {}
    # Кастомный парсер метаданных из Excel: если рядом с манифестом есть custom_meta.xlsx
    custom_parser = None
    custom_xlsx = source_dir / "custom_meta.xlsx"
    if custom_xlsx.is_file():
        try:
            from sources.bc_meta import BCMetaParser
            custom_parser = BCMetaParser(custom_xlsx).load()
            logger.info("Custom-парсер активен: %d тайтлов", len(custom_parser.list_titles()))
        except Exception as e:
            logger.warning("Custom-парсер недоступен: %s", e)
    if meta_parser is not None:
        for task in tasks:
            # Метка доната ищется ВСЕГДА (дешёвый lookup в таблице, без LM)
            try:
                d = meta_parser.get_donation(task.filename)
                if d and (d.get("duration") or d.get("level")):
                    donation_map[task.filename] = d
                    logger.info("Donation-метка %s: %s", task.filename, d)
            except Exception as e:
                logger.warning("Donation-метка для %s не получена: %s", task.filename, e)
            if not task.title or not task.description:
                try:
                    vm = meta_parser.get_meta(task.filename)
                    if not task.title and vm.title:
                        task.title = vm.title
                    if not task.description and vm.description:
                        task.description = vm.description
                    if not task.tags and vm.tags:
                        task.tags = vm.tags
                    logger.info("Meta %s: %s (%s)", task.filename, vm.source, vm.title[:40])
                except Exception as e:
                    logger.warning("Meta для %s не получена: %s", task.filename, e)

    # Определяем целевые платформы
    platforms = list(UPLOADER_REGISTRY.keys())
    targets_set = set()
    for t in tasks:
        if hasattr(t, "targets") and t.targets:
            targets_set.update(t.targets)
    if targets_set:
        platforms = [p for p in platforms if p in targets_set]

    # Формируем очередь
    queue = []
    for task in tasks:
        meta = {
            "title": task.title,
            "description": task.description,
            "tags": task.tags,
            "publish_at": task.publish_at,
        }
        # Обoгащение из кастомного Excel-парсера + storyline из транскрипта
        if custom_parser is not None:
            try:
                bcm = bc_parser.get_meta(task.filename)
                if bcm.title and not task.title:
                    meta["title"] = bcm.title
                if bcm.description_vk and not task.description:
                    meta["description"] = bcm.description_vk
                if bcm.comment:
                    meta["comment"] = bcm.comment
                if bcm.tags_template:
                    meta["tags_template"] = bcm.tags_template
                # Определение шортса: вертикальное видео ≤180 сек
                try:
                    import subprocess
                    r = subprocess.run(
                        ["ffprobe", "-v", "error", "-select_streams", "v:0",
                         "-show_entries", "stream=width,height,duration", "-of", "csv=p=0",
                         str(task.file_path)],
                        capture_output=True, text=True, timeout=10)
                    if r.returncode == 0:
                        parts = r.stdout.strip().split(",")
                        w, h = int(parts[0]), int(parts[1])
                        dur = float(parts[2]) if len(parts) > 2 else 0
                        if h > w and dur <= 180:
                            meta["is_shorts"] = True
                            logger.info("Shorts detected: %s (%dx%d, %.0fs)", task.filename, w, h, dur)
                except Exception:
                    pass
                # Storyline из транскрипта (замена «СЮЖЕТ» в шаблоне)
                if bcm.tags_template and "СЮЖЕТ" in bcm.tags_template:
                    try:
                        from sources.transcriber import get_storyline
                        storyline = get_storyline(Path(task.file_path))
                        if storyline:
                            meta["tags_template"] = bcm.tags_template.replace("СЮЖЕТ", storyline, 1)
                            logger.info("Storyline %s: %s", task.filename, storyline[:60])
                    except Exception as e:
                        logger.warning("Storyline failed %s: %s", task.filename, e)
            except Exception as e:
                logger.warning("Custom meta failed %s: %s", task.filename, e)
        if task.filename in donation_map:
            d = donation_map[task.filename]
            meta["donation"] = {"duration": d.get("duration", ""), "level": d.get("level", "")}
        for platform in platforms:
            queue.append({
                "task": task,
                "meta": meta,
                "platform": platform,
                "profile": profile,
            })

    logger.info("Очередь: %d задач × %d платформ = %d публикаций",
                len(tasks), len(platforms), len(queue))

    # ДRY-RUN
    if args.dry_run:
        return _dry_run(queue, app)

    # Реальная отправка
    from run_uploader import execute_queue
    return execute_queue(queue, app)


def _build_meta_parser(source_dir: Path, explicit_table: str, profile: dict):
    """Создаёт MetaParser: явная таблица > metadata.xlsx/meta.xlsx рядом с манифестом > configs/meta_table.xlsx."""
    candidates: list[Path] = []
    if explicit_table:
        candidates.append(Path(explicit_table))
    else:
        candidates.append(source_dir / "metadata.xlsx")
        candidates.append(source_dir / "meta.xlsx")
        candidates.append(OMNI_DIR / "configs" / "meta_table.xlsx")
    excel_path = next((p for p in candidates if p.is_file()), None)
    table_url = explicit_table if (explicit_table and explicit_table.startswith("http")) else ""
    try:
        mp = MetaParser(
            excel_path=excel_path,
            google_sheet_url=table_url or None,
            gspread_token=profile.get("gspread_token") or None,
            profile_id=profile.get("id", ""),
        )
        return mp.load()
    except Exception as e:
        logger.warning("MetaParser недоступен (%s), работаю без таблицы", e)
        return None


def _dry_run(queue: list[dict], app) -> int:
    """Сухой прогон с детальными карточками публикации."""
    from scheduler.schedule_manager import should_upload_now

    logger.info("=== DRY RUN ===")
    ok = 0
    fail = 0
    now = datetime.now()

    for item in queue:
        task = item["task"]
        platform = item["platform"]
        profile = item["profile"]
        pid = profile.get("id", "")

        logger.info("\n  --- %s / %s ---", pid, platform)

        # 1. Файл существует?
        fpath = Path(task.file_path)
        if not fpath.exists():
            logger.warning("    [FAIL] файл не найден: %s", task.filename)
            fail += 1
            continue

        size_mb = fpath.stat().st_size / (1024 * 1024)
        logger.info("    file:   %s (%.1f MB)", task.filename, size_mb)

        # Профильные данные
        schedule_mode = profile.get("schedule_mode", "slots")
        proxy_id = profile.get("proxy_id", "none")
        logger.info("    profile:  %s (proxy=%s, schedule=%s)", pid, proxy_id, schedule_mode)

        # Метаданные после применения стиля
        uploader = app.uploaders.get(platform)
        styled_title = task.title
        styled_desc = task.description
        if uploader and hasattr(uploader, "_apply_style"):
            styled_meta = uploader._apply_style(profile, {"title": task.title, "description": task.description})
            styled_title = styled_meta.get("title", task.title)
            styled_desc = styled_meta.get("description", task.description)
        logger.info("    title:  %s", styled_title[:60] + ("..." if len(styled_title) > 60 else ""))
        logger.info("    desc:   %s", styled_desc[:80] + ("..." if len(styled_desc) > 80 else ""))

        # Прокси: профильная (жёсткая привязка) — проверяем её живучесть
        proxy_ok = "N/A"
        if uploader and hasattr(uploader, "proxy_router") and uploader.proxy_router:
            proxy_cfg = uploader.proxy_router.get_profile_proxy(pid)
            if proxy_cfg is None:
                proxy_ok = "NO PROXY (профиль не привязан)"
            else:
                alive = uploader.proxy_router.check_proxy(proxy_cfg).is_alive
                proxy_ok = f"OK ({proxy_cfg.url})" if alive else f"DEAD ({proxy_cfg.url})"
        logger.info("    proxy:  %s", proxy_ok)

        # Auth
        auth_ok = "N/A"
        if uploader:
            try:
                auth_ok = "OK" if uploader.validate_auth(profile) else "MISSING"
            except Exception as e:
                auth_ok = f"ERROR: {str(e)[:40]}"
        logger.info("    auth:   %s", auth_ok)

        # Расписание
        schedule_status = "N/A"
        if profile.get("analytics_enabled") and platform in ("youtube", "tiktok"):
            from scheduler.analytics_tracker import load_analytics
            analytics = load_analytics(pid)
            if should_upload_now(pid, analytics):
                schedule_status = "NOW (slot open)"
            else:
                slot_info = get_optimal_slot(pid, analytics)
                schedule_status = f"WAIT until {slot_info.strftime('%H:%M')}"
        else:
            publish_at = task.publish_at
            if publish_at:
                try:
                    pub_time = datetime.fromisoformat(publish_at)
                    if pub_time > now:
                        schedule_status = f"SCHEDULED for {pub_time.strftime('%d.%m %H:%M')}"
                    else:
                        schedule_status = "READY (publish_at passed)"
                except ValueError:
                    schedule_status = "READY"
            else:
                schedule_status = "READY"
        logger.info("    schedule: %s", schedule_status)

        # Итог проверки
        is_ready = proxy_ok != "DEAD" and auth_ok == "OK" and fpath.exists()
        icon = "[OK]" if is_ready else "[!] "
        logger.info("  %s status: %s", icon, schedule_status)
        if is_ready:
            ok += 1
        else:
            fail += 1

    logger.info("\n=== DRY RUN SUMMARY: %d OK / %d NEED ATTENTION ===", ok, fail)
    return 0 if fail == 0 else 1


