"""
sources/local_watcher.py
Спринт 2 — OmniUploader

Сканирует локальную папку профиля, находит новые .mp4/.mov файлы,
которых ещё нет в history_db для нужных площадок, и собирает список
задач TaskPayload.

Использование:
    from sources.local_watcher import LocalWatcher, TaskPayload
    from storage.history_db import HistoryDB

    db = HistoryDB()
    watcher = LocalWatcher(watch_dir=r"C:\path\to\watch_folder",
                           profile_name="my_profile",
                           targets=["youtube", "tiktok"])
    tasks = watcher.scan(db)
    for t in tasks:
        print(t.file_path, t.targets)
"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Поддерживаемые расширения
# ---------------------------------------------------------------------------
VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"}

# ---------------------------------------------------------------------------
# TaskPayload
# ---------------------------------------------------------------------------
@dataclass
class TaskPayload:
    """
    Задача на загрузку одного видео на одну или несколько площадок.
    Передаётся в upload-пайплайн.
    """
    task_id: str
    file_path: str
    file_hash: str
    filename: str
    profile_name: str
    targets: list[str]                    # ["youtube", "tiktok", ...]
    title: str = ""
    description: str = ""
    tags: list[str] = field(default_factory=list)
    publish_at: Optional[str] = None
    file_size_bytes: int = 0
    created_at: str = field(default_factory=lambda: datetime.utcnow().isoformat())
    meta_source: str = "inferred"         # "table" | "lm_generated" | "inferred"

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "file_path": self.file_path,
            "file_hash": self.file_hash,
            "filename": self.filename,
            "profile_name": self.profile_name,
            "targets": self.targets,
            "title": self.title,
            "description": self.description,
            "tags": self.tags,
            "publish_at": self.publish_at,
            "file_size_bytes": self.file_size_bytes,
            "created_at": self.created_at,
            "meta_source": self.meta_source,
        }


# ---------------------------------------------------------------------------
# LocalWatcher
# ---------------------------------------------------------------------------
class LocalWatcher:
    """
    Сканирует папку с готовыми к загрузке видео,
    фильтрует уже загруженные (через HistoryDB)
    и формирует TaskPayload для каждого нового файла.
    """

    def __init__(
        self,
        watch_dir: str | Path,
        profile_name: str = "my_profile",
        targets: Optional[list[str]] = None,
        extensions: Optional[set[str]] = None,
        use_meta_parser: bool = True,
        include_bonus: bool = False,
    ):
        """
        Args:
            watch_dir: путь к папке с видео.
            profile_name: имя профиля OmniUploader.
            targets: список площадок. Если None — берётся из MetaParser.
            extensions: набор расширений (по умолчанию VIDEO_EXTENSIONS).
            use_meta_parser: использовать MetaParser для метаданных.
            include_bonus: если False — эксклюзивные/бонусные файлы
                (exclusive_only=True в *_meta.json) пропускаются.
        """
        self.watch_dir = Path(watch_dir)
        self.profile_name = profile_name
        self.targets = targets or ["youtube", "tiktok"]
        self.extensions = extensions or VIDEO_EXTENSIONS
        self.use_meta_parser = use_meta_parser
        self.include_bonus = include_bonus
        self._meta_parser = None  # ленивая инициализация

    # ------------------------------------------------------------------
    # Скан
    # ------------------------------------------------------------------
    def scan(self, history_db=None) -> list[TaskPayload]:
        """
        Сканирует watch_dir, возвращает список TaskPayload
        для файлов, ещё НЕ загруженных на ЦЕЛЕВЫЕ площадки.

        Args:
            history_db: экземпляр HistoryDB (или None — тогда все файлы считаются новыми).

        Returns:
            Список TaskPayload, отсортированный по дате изменения (новые первыми).
        """
        if not self.watch_dir.is_dir():
            logger.warning("LocalWatcher: watch_dir does not exist: %s", self.watch_dir)
            return []

        video_files = self._find_videos()
        logger.info("LocalWatcher: found %d video files in %s", len(video_files), self.watch_dir)

        tasks: list[TaskPayload] = []
        skipped = 0
        skipped_exclusive = 0

        for vf in video_files:
            file_hash = self._compute_hash(vf)

            # --- Бонус/эксклюзив фильтр (через парный *_meta.json) ---
            if not self.include_bonus and self._is_exclusive(vf):
                skipped_exclusive += 1
                logger.debug("LocalWatcher: SKIP exclusive: %s", vf.name)
                continue

            # Проверяем: загружен ли на ЛЮБУЮ из целевых площадок (для ЭТОГО профиля)?
            if history_db is not None:
                all_uploaded = all(
                    history_db.is_uploaded(file_hash, target, self.profile_name)
                    for target in self.targets
                )
                if all_uploaded:
                    skipped += 1
                    logger.debug("LocalWatcher: SKIP (all targets done): %s", vf.name)
                    continue

            # Собираем только те targets, на которые ЕЩЁ не загружено (для ЭТОГО профиля)
            pending_targets = self.targets
            if history_db is not None:
                pending_targets = [
                    t for t in self.targets
                    if not history_db.is_uploaded(file_hash, t, self.profile_name)
                ]
                if not pending_targets:
                    skipped += 1
                    continue

            # Метаданные (общие профили)
            meta = self._get_meta(vf)

            task = TaskPayload(
                task_id=f"task_{int(time.time())}_{file_hash[:8]}",
                file_path=str(vf),
                file_hash=file_hash,
                filename=vf.name,
                profile_name=self.profile_name,
                targets=pending_targets,
                title=meta.title,
                description=meta.description,
                tags=meta.tags,
                publish_at=meta.publish_at,
                file_size_bytes=vf.stat().st_size if vf.exists() else 0,
                meta_source=meta.source,
            )
            tasks.append(task)

        # Сортировка: новые файлы первыми
        tasks.sort(key=lambda t: t.file_path, reverse=True)

        logger.info(
            "LocalWatcher: %d new tasks, %d skipped (uploaded), %d exclusive skipped",
            len(tasks), skipped, skipped_exclusive,
        )
        return tasks

    # ------------------------------------------------------------------
    # Утилиты
    # ------------------------------------------------------------------
    def _find_videos(self) -> list[Path]:
        """Находит все видеофайлы в watch_dir (рекурсивно)."""
        results: list[Path] = []
        for f in self.watch_dir.rglob("*"):
            if f.is_file() and f.suffix.lower() in self.extensions:
                results.append(f)
        return results

    def _is_exclusive(self, video_path: Path) -> bool:
        """
        Проверяет, является ли файл эксклюзивным/бонусным
        по парному *_meta.json (поле exclusive_only или exclusive_platform).
        """
        meta_path = video_path.parent / f"{video_path.stem}_meta.json"
        if not meta_path.exists():
            alt = video_path.parent / f"{video_path.stem}.json"
            if alt.exists():
                meta_path = alt
            else:
                return False
        try:
            import json as _json
            data = _json.loads(meta_path.read_text(encoding="utf-8"))
            excl_only = data.get("exclusive_only", False)
            excl_plat = str(data.get("exclusive_platform", "public") or "public")
            return bool(excl_only) or (excl_plat != "public")
        except Exception:
            return False

    @staticmethod
    def _compute_hash(filepath: Path, chunk_size: int = 1024 * 1024) -> str:
        """SHA-256 хеш файла (поблочно)."""
        sha256 = hashlib.sha256()
        try:
            with open(filepath, "rb") as f:
                while chunk := f.read(chunk_size):
                    sha256.update(chunk)
        except OSError as e:
            logger.error("LocalWatcher: cannot read %s: %s", filepath, e)
            return f"error_{filepath.name}"
        return sha256.hexdigest()

    def _get_meta(self, filepath: Path):
        """
        Возвращает VideoMeta через MetaParser (если доступен)
        или создаёт базовый VideoMeta с title = filename.
        """
        # Lazy import чтобы не тянуть openpyxl/gspread если не нужны
        try:
            from sources.meta_parser import MetaParser, VideoMeta
        except ImportError:
            return _FallbackMeta(filepath)

        if self._meta_parser is None:
            # Ищем .xlsx рядом с watch_dir или в parent
            excel_candidates = [
                self.watch_dir / "metadata.xlsx",
                self.watch_dir / "meta.xlsx",
                self.watch_dir.parent / "metadata.xlsx",
                self.watch_dir.parent / "meta.xlsx",
            ]
            excel_path = next((p for p in excel_candidates if p.exists()), None)

            self._meta_parser = MetaParser(
                excel_path=excel_path,
                use_lm=True,
            )
            self._meta_parser.load()

        return self._meta_parser.get_meta(filepath.name)

    # ------------------------------------------------------------------
    # Мониторинг (polling)
    # ------------------------------------------------------------------
    def watch(self, history_db=None, interval: float = 10.0, max_iterations: int = 0):
        """
        Генератор: периодически сканирует папку.
        max_iterations=0 — бесконечно (пока не break).

        Yields:
            list[TaskPayload] — новые задачи за итерацию.
        """
        iteration = 0
        while True:
            tasks = self.scan(history_db)
            if tasks:
                yield tasks
            iteration += 1
            if max_iterations and iteration >= max_iterations:
                break
            time.sleep(interval)

    # ------------------------------------------------------------------
    # Статистика папки
    # ------------------------------------------------------------------
    def get_folder_stats(self) -> dict:
        """Возвращает статистику по папке: количество файлов, размер, расширения."""
        if not self.watch_dir.is_dir():
            return {"exists": False}

        total_files = 0
        total_size = 0
        by_ext: dict[str, int] = {}

        for f in self.watch_dir.rglob("*"):
            if f.is_file() and f.suffix.lower() in self.extensions:
                total_files += 1
                total_size += f.stat().st_size
                ext = f.suffix.lower()
                by_ext[ext] = by_ext.get(ext, 0) + 1

        return {
            "exists": True,
            "path": str(self.watch_dir),
            "total_video_files": total_files,
            "total_size_bytes": total_size,
            "by_extension": by_ext,
        }

    def __repr__(self) -> str:
        return (
            f"LocalWatcher(watch_dir={self.watch_dir!r}, "
            f"profile={self.profile_name!r}, targets={self.targets})"
        )


# ---------------------------------------------------------------------------
# Fallback meta (когда MetaParser недоступен)
# ---------------------------------------------------------------------------
class _FallbackMeta:
    """Минимальный объект метаданных без LM Studio."""
    def __init__(self, filepath: Path):
        self.filename = filepath.name
        self.title = filepath.stem
        self.description = ""
        self.tags: list[str] = []
        self.targets: list[str] = []
        self.publish_at: Optional[str] = None
        self.source = "inferred"
