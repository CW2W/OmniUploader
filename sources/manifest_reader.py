"""
sources/manifest_reader.py
Спринт 3 — OmniUploader

Читает задания из выгрузки CutterStudio:
  - clips_manifest.xlsx (столбцы: filename, title, description, tags, targets, approved, publish_at)
  - Парные *_meta.json рядом с .mp4

Фильтрует только одобренные строки (approved == true / 1).
Возвращает список TaskPayload.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"}


@dataclass
class ManifestTask:
    """Задача из манифеста CutterStudio."""
    file_path: str
    filename: str
    title: str = ""
    description: str = ""
    tags: list[str] = field(default_factory=list)
    targets: list[str] = field(default_factory=list)
    approved: bool = False
    publish_at: Optional[str] = None
    meta_source: str = "manifest"
    bonus_type: str = "none"
    exclusive_platform: str = "public"
    exclusive_only: bool = False


class ManifestReader:
    """
    Читает clips_manifest.xlsx + *_meta.json из папки CutterStudio.
    """

    def __init__(self, source_dir: str | Path):
        self.source_dir = Path(source_dir)

    def read_manifest(
        self,
        xlsx_path: Optional[str | Path] = None,
        include_bonus: bool = False,
    ) -> list[ManifestTask]:
        """
        Читает манифест и возвращает список одобренных задач.

        Args:
            xlsx_path: путь к clips_manifest.xlsx. Если None — ищем в source_dir.
            include_bonus: если False (по умолчанию) — эксклюзивные/бонусные
                строки (exclusive_only=True) ПРОПУСКАЮТСЯ из открытой очереди.
                Передайте True, чтобы включить бонусный режим явно.
        """
        if xlsx_path is None:
            xlsx_path = self.source_dir / "clips_manifest.xlsx"
        xlsx_path = Path(xlsx_path)

        if not xlsx_path.exists():
            logger.warning("ManifestReader: %s not found", xlsx_path)
            return []

        rows = self._read_xlsx(xlsx_path)
        tasks = []
        skipped_exclusive = 0

        for row in rows:
            approved = self._parse_approved(row.get("approved", False))
            if not approved:
                continue

            filename = str(row.get("filename", "")).strip()
            if not filename:
                continue

            # --- Бонус/эксклюзив фильтр ---
            bonus_type = str(row.get("bonus_type", "none") or "none").strip()
            excl_platform = str(row.get("exclusive_platform", "public") or "public").strip()
            excl_only_raw = row.get("exclusive_only", None)
            if excl_only_raw is None:
                exclusive_only = excl_platform != "public"
            else:
                exclusive_only = self._parse_bool(excl_only_raw)
            if bonus_type == "none" and excl_platform == "public":
                exclusive_only = False
            if exclusive_only and not include_bonus:
                skipped_exclusive += 1
                logger.debug("ManifestReader: SKIP exclusive %s (excl=%s)", filename, excl_platform)
                continue

            # Ищем файл в source_dir
            file_path = self.source_dir / filename
            if not file_path.exists():
                # Пробуем с расширением
                found = list(self.source_dir.glob(f"{filename}.*"))
                if found:
                    file_path = found[0]
                else:
                    logger.debug("ManifestReader: file not found: %s", filename)
                    continue

            tags = self._parse_tags(row.get("tags", ""))
            targets = self._parse_targets(row.get("targets", ""))

            task = ManifestTask(
                file_path=str(file_path),
                filename=file_path.name,
                title=str(row.get("title", "")).strip(),
                description=str(row.get("description", "")).strip(),
                tags=tags,
                targets=targets,
                approved=True,
                publish_at=row.get("publish_at"),
                bonus_type=bonus_type,
                exclusive_platform=excl_platform,
                exclusive_only=exclusive_only,
            )
            tasks.append(task)

        logger.info(
            "ManifestReader: %d approved tasks from %s (%d exclusive skipped)",
            len(tasks), xlsx_path.name, skipped_exclusive,
        )
        return tasks

    def read_meta_json(self, video_path: str | Path) -> dict:
        """
        Читает парный *_meta.json рядом с видеофайлом.
        Пример: "my_video.mp4" → "my_video_meta.json"
        """
        video_path = Path(video_path)
        meta_path = video_path.parent / f"{video_path.stem}_meta.json"

        if not meta_path.exists():
            # Пробуем без _meta
            alt_path = video_path.parent / f"{video_path.stem}.json"
            if alt_path.exists():
                meta_path = alt_path
            else:
                return {}

        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
            logger.debug("ManifestReader: loaded meta from %s", meta_path.name)
            return data
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("ManifestReader: failed to read %s: %s", meta_path, e)
            return {}

    # ------------------------------------------------------------------
    # Утилиты парсинга
    # ------------------------------------------------------------------
    @staticmethod
    def _read_xlsx(xlsx_path: Path) -> list[dict]:
        """Читает xlsx и возвращает список словарей (строки → dict)."""
        try:
            import openpyxl
        except ImportError:
            logger.error("ManifestReader: openpyxl not installed")
            return []

        wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
        ws = wb.active

        rows = []
        headers = []
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i == 0:
                headers = [str(c).strip().lower() if c else f"col_{j}" for j, c in enumerate(row)]
                continue
            if all(c is None for c in row):
                continue
            d = {}
            for j, val in enumerate(row):
                if j < len(headers):
                    d[headers[j]] = val
            rows.append(d)

        wb.close()
        return rows

    @staticmethod
    def _parse_bool(val) -> bool:
        """Универсальный парсинг bool (bool, int, str)."""
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            return val == 1
        if isinstance(val, str):
            return val.strip().lower() in ("true", "1", "yes", "да", "yes")
        return False

    @staticmethod
    def _parse_approved(val) -> bool:
        """Парсит значение approved (bool, int, str)."""
        return ManifestReader._parse_bool(val)

    @staticmethod
    def _parse_tags(val) -> list[str]:
        """Парсит теги: "tag1,tag2" или "tag1 tag2" → ["tag1", "tag2"]."""
        if isinstance(val, list):
            return [str(t).strip() for t in val if str(t).strip()]
        if isinstance(val, str):
            val = val.strip()
            if not val:
                return []
            # Пробуем по запятой
            if "," in val:
                return [t.strip() for t in val.split(",") if t.strip()]
            # Иначе по пробелу
            return val.split()
        return []

    @staticmethod
    def _parse_targets(val) -> list[str]:
        """Парсит targets: "youtube,tiktok" → ["youtube", "tiktok"]."""
        if isinstance(val, list):
            return [str(t).strip().lower() for t in val if str(t).strip()]
        if isinstance(val, str):
            val = val.strip()
            if not val:
                return []
            if "," in val:
                return [t.strip().lower() for t in val.split(",") if t.strip()]
            return val.split()
        return []
