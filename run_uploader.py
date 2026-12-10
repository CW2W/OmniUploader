"""
run_uploader.py
Спринт 3 — OmniUploader

CLI-точка входа мультиканального автозагрузчика.

Команды:
  --auth --profile <id> --platform <tiktok|youtube|vk|x|telegram>
      Открывает изолированный браузер профиля с его прокси для первичного входа.

  --queue --profile <id> --manifest <path_to_xlsx> --dry-run
      Формирует очередь отложенных публикаций по расписанию профиля
      (логика — run_queue.py).

  --run-daemon
      Фоновый планировщик: публикует запланированные ролики в нужные временные окна.
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# Пути
# ---------------------------------------------------------------------------
sys.path.insert(0, str(Path(__file__).resolve().parent))

from bootstrap import get_app, get_profile_uploader  # noqa: E402
from cli_utils import (  # noqa: E402
    VALID_PLATFORMS, setup_logging, file_hash, cmd_auth,
)
from run_queue import cmd_queue  # noqa: E402
from daemon_mode import cmd_daemon  # noqa: E402

logger = logging.getLogger("run_uploader")


def execute_queue(queue: list[dict], app) -> int:
    """Реальное выполнение очереди (используется и run_queue.py)."""
    ok = 0
    fail = 0

    for item in queue:
        task = item["task"]
        platform = item["platform"]
        profile = item["profile"]
        meta = item["meta"]

        # ЖЁСТКАЯ привязка: профиль → его прокси (profile_uploaders).
        # app.uploaders — общий пул прокси, для strict-платформ не годится.
        uploader = get_profile_uploader(app, profile.get("id", ""), platform)
        if uploader is None:
            logger.error("  [SKIP] %s: нет загрузчика", platform)
            fail += 1
            continue

        try:
            result = uploader.upload_file(task.file_path, meta, profile)
            if result.success:
                logger.info("  [OK] %s: %s → %s", platform, task.filename, result.url)
                ok += 1
            else:
                logger.error("  [FAIL] %s: %s — %s", platform, task.filename, result.error)
                fail += 1
        except Exception as e:
            logger.error("  [ERROR] %s: %s", platform, e)
            fail += 1

        # Записываем в history
        if app.history_db:
            try:
                fh = file_hash(Path(task.file_path))
                app.history_db.record_upload(
                    file_hash=fh,
                    filename=task.filename,
                    profile_name=profile.get("id", ""),
                    platform=platform,
                    status="success" if result.success else "failed",
                    url=result.url,
                )
            except Exception as e:
                logger.warning("  [DB] Не удалось записать: %s", e)

    logger.info("=== QUEUE: %d OK, %d FAIL ===", ok, fail)
    return 0 if fail == 0 else 1


# ======================================================================
# Main
# ======================================================================

def main() -> int:
    parser = argparse.ArgumentParser(
        prog="run_uploader.py",
        description="OmniUploader — мультиканальный автозагрузчик контента",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="Подробный лог")

    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--auth", action="store_true", help="Авторизация / прогрев")
    mode.add_argument("--queue", action="store_true", help="Формирование очереди")
    mode.add_argument("--run-daemon", action="store_true", help="Фоновый планировщик")

    parser.add_argument("--profile", type=str, help="ID профиля")
    parser.add_argument("--platform", type=str, choices=VALID_PLATFORMS, help="Платформа")
    parser.add_argument("--manifest", type=str, help="Путь к clips_manifest.xlsx")
    parser.add_argument("--dry-run", action="store_true", help="Проверка без отправки")
    parser.add_argument("--bonus", action="store_true",
                        help="Включить бонусный/эксклюзивный контент в очередь")
    parser.add_argument("--meta-table", type=str, default="",
                        help="Путь к .xlsx или URL Google Таблицы для метаданных")

    args = parser.parse_args()
    setup_logging(args.verbose)

    if args.auth:
        if not args.profile:
            logger.error("--auth требует --profile")
            return 1
        if not args.platform:
            logger.error("--auth требует --platform")
            return 1
        return cmd_auth(args)

    if args.queue:
        if not args.profile:
            logger.error("--queue требует --profile")
            return 1
        if not args.manifest:
            logger.error("--queue требует --manifest")
            return 1
        return cmd_queue(args)

    if args.run_daemon:
        return cmd_daemon(args)

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
