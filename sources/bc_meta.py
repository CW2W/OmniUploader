# -*- coding: utf-8 -*-
"""
sources/bc_meta.py — Парсер метаданных видео из Excel-таблицы (custom_meta.xlsx).

Извлекает title/description/tags из Excel-таблицы по названию файла.
Шаблон: замените BC_XLSX на свой путь и TITLE_ALIASES на свои маппинги.

Имя файла: <Тайтл>_<номер>.mp4
Примеры: «Example_1.mp4», «Example_2_3.mp4».
"""
from __future__ import annotations
import logging
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from openpyxl import load_workbook

logger = logging.getLogger(__name__)
BC_XLSX = Path(r"C:\path\to\custom_meta.xlsx")
# Маппинг сокращений/англ. имён в文件名 → русский тайтл из xlsx
TITLE_ALIASES = {
    "Example": "Пример тайтла",
    "example1": "Пример тайтла 1",
}


@dataclass
class BCMeta:
    """Метаданные видео."""
    filename: str
    title: str = ""            # полный тайтл из xlsx
    episode: str = ""          # «серия N» / «шортс N»
    description_vk: str = ""   # описание для ВК/YouTube
    description_tg: str = ""   # описание для ТГ
    comment: str = ""          # короткий комментарий (шортсы)
    tags_template: str = ""    # шаблон тегов с «СЮЖЕТ»
    playlist_vk: str = ""
    video_url: str = ""
    tg_url: str = ""
    source: str = "bc_xlsx"

    def to_dict(self) -> dict:
        return {
            "filename": self.filename, "title": self.title, "episode": self.episode,
            "description": self.description_vk or self.description_tg,
            "comment": self.comment, "tags_template": self.tags_template,
            "playlist": self.playlist_vk, "url": self.video_url, "source": self.source,
        }


def _norm(s: str) -> str:
    """Нормализация строки для сравнения."""
    s = unicodedata.normalize("NFKC", str(s or "")).lower().strip()
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s)


def _parse_filename(filename: str) -> tuple[str, str, str]:
    """
    Разбирает имя файла -> (base_title, season_or_series, episode_number).
    «Example_1_6.mp4» -> ("Example", "1", "6")
    «Example1.mp4» -> ("Example", "", "1")
    «Example - 8_1.mp4» -> ("Example - 8", "", ...)
    """
    stem = Path(filename).stem
    # Убираем суффиксы и .hevc
    stem = re.sub(r"_?Example\s*$", "", stem).strip()
    stem = re.sub(r"\.hevc$", "", stem).strip()
    # Разбиваем по _
    parts = [p.strip() for p in stem.split("_") if p.strip()]
    if len(parts) >= 3:
        # <Тайтл>_<сезон>_<номер>
        base = "_".join(parts[:-2])
        season = parts[-2]
        episode = parts[-1]
    elif len(parts) == 2:
        # <Тайтл><номер> (РафикКоты1)
        base = parts[0]
        episode = parts[1]
        season = ""
    else:
        base = stem
        episode = ""
        season = ""
    return base, season, episode


def _resolve_title(base: str) -> str:
    """Сопоставляет base из имени файла с тайтлом из xlsx."""
    nb = _norm(base)
    # Точное совпадение с алиасом
    for alias, title in TITLE_ALIASES.items():
        if _norm(alias) == nb:
            return title
    # Частичное: base содержит алиас или алиас содержит base
    for alias, title in TITLE_ALIASES.items():
        na = _norm(alias)
        if na in nb or nb in na:
            return title
    # Fallback: base как есть
    return base.strip()


class BCMetaParser:
    """Парсер кастомной Excel-таблицы с метаданными."""

    def __init__(self, xlsx_path: Path = BC_XLSX):
        self.xlsx_path = Path(xlsx_path)
        self._series: dict[str, dict[str, str]] = {}   # title -> {metric: value}
        self._shorts: dict[str, dict[str, str]] = {}   # title -> {metric: value}
        self._loaded = False

    def load(self) -> "BCMetaParser":
        if self._loaded or not self.xlsx_path.is_file():
            return self
        wb = load_workbook(self.xlsx_path, read_only=True, data_only=True)
        try:
            self._parse_series_sheet(wb["Публикации серий"])
            self._parse_shorts_sheet(wb["Публикации шортсы"])
        finally:
            wb.close()
        self._loaded = True
        logger.info("BCMetaParser: загружено %d серий, %d шортсов",
                    len(self._series), len(self._shorts))
        return self

    def _parse_series_sheet(self, ws) -> None:
        """«Публикации серий»: кол.0 = метрика, кол.1+ = тайтлы."""
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            return
        # Находим строку с названиями (первая непустая в кол.0)
        title_row = None
        for r in rows:
            if r[0] and str(r[0]).strip():
                title_row = r
                break
        if title_row is None:
            return
        # Собираем метрики: {metric_name: {title: value}}
        metrics: dict[str, dict[str, str]] = {}
        for r in rows:
            metric = str(r[0]).strip() if r[0] else ""
            if not metric:
                continue
            metrics[metric] = {}
            for j, val in enumerate(r[1:], start=1):
                if val is not None and str(val).strip():
                    # Тайтл из title_row
                    title = str(title_row[j]).strip() if j < len(title_row) and title_row[j] else ""
                    if title:
                        metrics[metric][title] = str(val).strip()
        # Структурируем: title -> {metric: value}
        all_titles = set()
        for m in metrics.values():
            all_titles.update(m.keys())
        for title in all_titles:
            self._series[title] = {m: mv.get(title, "") for m, mv in metrics.items()}

    def _parse_shorts_sheet(self, ws) -> None:
        """«Публикации шортсы»: кол.0 = метрика, кол.1+ = тайтлы."""
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            return
        # Первая строка — тайтлы (emoji + название)
        title_row = rows[0]
        metrics: dict[str, dict[str, str]] = {}
        for r in rows[1:]:
            metric = str(r[0]).strip() if r[0] else ""
            if not metric:
                continue
            metrics[metric] = {}
            for j, val in enumerate(r[1:], start=1):
                if val is not None and str(val).strip():
                    title = str(title_row[j]).strip() if j < len(title_row) and title_row[j] else ""
                    if title:
                        metrics[metric][title] = str(val).strip()
        all_titles = set()
        for m in metrics.values():
            all_titles.update(m.keys())
        for title in all_titles:
            self._shorts[title] = {m: mv.get(title, "") for m, mv in metrics.items()}

    def get_meta(self, filename: str, prefer_shorts: bool = True) -> BCMeta:
        """
        Возвращает BCMeta для файла.
        prefer_shorts=True: если тайтл есть в «шортсах» — берём оттуда (вертикальные).
        """
        self.load()
        base, season, episode = _parse_filename(filename)
        title = _resolve_title(base)
        meta = BCMeta(filename=filename, title=title, episode=f"серия {episode}" if episode else "")
        # Ищем в шортсах
        shorts = self._shorts.get(title)
        series = self._series.get(title)
        if prefer_shorts and shorts:
            meta.comment = shorts.get("комментарии", "")
            meta.tags_template = shorts.get("пример тегов", "")
            meta.description_tg = meta.tags_template
            meta.description_vk = meta.tags_template
            meta.source = "bc_xlsx_shorts"
        elif series:
            meta.description_vk = series.get("Описание/канал ВК", "")
            meta.description_tg = series.get("Описание ТГ С ВИДЕО", "")
            meta.comment = series.get("коммента", "")
            meta.playlist_vk = series.get("плейлист ВК", "")
            meta.video_url = series.get("ссылка ВК ", "") or series.get("ссылка ВК", "")
            meta.tg_url = series.get("ссылка ТГ", "")
            if series.get("номер серии"):
                meta.episode = series["номер серии"]
            meta.source = "bc_xlsx_series"
        else:
            meta.source = "bc_xlsx_not_found"
            logger.warning("BCMetaParser: тайтл %r (base=%r) не найден в xlsx", title, base)
        return meta

    def list_titles(self) -> list[str]:
        self.load()
        return sorted(set(self._series.keys()) | set(self._shorts.keys()))
