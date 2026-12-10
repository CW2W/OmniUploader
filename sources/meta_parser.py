r"""
sources/meta_parser.py — OmniUploader: парсер метаданных видео.
Источники (по приоритету):
  1. Строка таблицы: локальный .xlsx (openpyxl, либо stdlib zipfile+XML fallback)
     или Google Таблица (gspread / публичный CSV-экспорт).
  2. LM Studio (локальная LLM, OpenAI-совместимый API): заголовок и описание
     "что в видео" по имени файла + транскрипции + соседним .txt/.json.
  3. Fallback: заголовок = имя файла без расширения.
Транскрипция: <transcript_dir>\<stream_id>*.json (stream_id = самая длинная
последовательность >= 8 цифр в имени файла). Уникальность сгенерированных
описаний: кэш storage/meta_cache.json (bigram Dice + регенерация с вариацией) —
защита от бана за повторяющийся текст.
Столбцы таблицы: filename, title, description, tags, targets, publish_at
"""
from __future__ import annotations
import csv
import io
import json
import logging
import re
import urllib.request
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional
logger = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TRANSCRIPT_DIR = r"C:\path\to\transcripts"
DEFAULT_META_CACHE = PROJECT_ROOT / "storage" / "meta_cache.json"
XLSX_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
XLSX_REL_NS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
VALID_TARGETS = {"youtube", "tiktok", "vk", "instagram", "twitch", "vimeo"}
SIMILARITY_LIMIT = 0.6
CACHE_MAX_ENTRIES = 200
@dataclass
class VideoMeta:
    """Структурированные метаданные одного видео."""
    filename: str
    title: str = ""
    description: str = ""
    tags: list[str] = field(default_factory=list)
    targets: list[str] = field(default_factory=list)
    publish_at: str = ""
    donation: str = ""  # метка VK Donut: "донат"/"3d"/"-1"/"" (колонка таблицы)
    donut_level: str = ""  # уровень VK Donut: "Путник"/"Базовая поддержка"/id (колонка таблицы)
    source: str = "inferred"
    def to_dict(self) -> dict:
        return {"filename": self.filename, "title": self.title, "description": self.description,
                "tags": self.tags, "targets": self.targets, "publish_at": self.publish_at,
                "donation": self.donation, "donut_level": self.donut_level,
                "source": self.source}
def _normalize(name: str) -> str:
    """Нормализация имени файла для поиска в таблице (lowercase, без расширения)."""
    return Path(name).stem.strip().lower()
def _parse_tags(raw: str) -> list[str]:
    """Разбор тегов из строки: через запятую / точку с запятой / пайп."""
    raw = str(raw or "").strip()
    if not raw:
        return []
    parts = re.split(r"[,;|/]", raw)
    return [p.strip() for p in parts if p.strip()]
def _parse_targets(raw: str) -> list[str]:
    """Разбор площадок из строки, оставляем только валидные."""
    raw = str(raw or "").strip().lower()
    if not raw:
        return ["youtube"]
    parts = re.split(r"[,;|/ ]+", raw)
    result = [p for p in parts if p in VALID_TARGETS]
    return result or ["youtube"]
def _parse_publish_at(raw: str) -> str:
    """Нормализация publish_at в ISO; пусто если не распознано."""
    raw = str(raw or "").strip()
    if not raw:
        return ""
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt).isoformat()
        except ValueError:
            continue
    return raw
def _norm_text(s: str) -> str:
    """Нормализация текста для сравнения: нижний регистр, только буквы/цифры."""
    return re.sub(r"[^a-zа-яё0-9]+", "", (s or "").lower())
def _bigrams(s: str) -> set[str]:
    """Множество bigram нормализованного текста."""
    if len(s) < 2:
        return {s} if s else set()
    return {s[i:i + 2] for i in range(len(s) - 1)}
def _similarity(a: str, b: str) -> float:
    """Коэффициент Dice по bigram, 0.0..1.0."""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ba, bb = _bigrams(a), _bigrams(b)
    union = ba | bb
    return len(ba & bb) / len(union) if union else 0.0
def _load_meta_cache(path: Path) -> list[dict]:
    """Читает кэш сгенерированных описаний (пустой список при ошибке)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        entries = data.get("entries", [])
        return entries if isinstance(entries, list) else []
    except (OSError, json.JSONDecodeError):
        return []
def _save_meta_cache(path: Path, entries: list[dict]) -> None:
    """Сохраняет кэш (последние CACHE_MAX_ENTRIES записей)."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"entries": entries[-CACHE_MAX_ENTRIES:]}, ensure_ascii=False, indent=1)
        path.write_text(payload, encoding="utf-8")
    except OSError as e:
        logger.warning("MetaParser: не удалось сохранить meta cache: %s", e)
def _scope_entries(entries: list[dict], profile_id: str) -> list[dict]:
    """Фильтр кэша по профилю (уникальность считается внутри профиля)."""
    if profile_id:
        return [e for e in entries if e.get("profile_id") == profile_id]
    return entries
def _extract_stream_id(stem: str) -> str:
    """Самая длинная последовательность >= 8 цифр в имени (id стрима)."""
    matches = re.findall(r"\d{8,}", stem)
    return max(matches, key=len) if matches else ""
def _read_transcript_digest(stem: str, transcript_dir: str = DEFAULT_TRANSCRIPT_DIR, max_chars: int = 1600) -> str:
    """Компактный дайджест транскрипции: до 24 сегментов, равномерная выборка."""
    sid = _extract_stream_id(stem)
    if not sid:
        return ""
    tdir = Path(transcript_dir)
    if not tdir.is_dir():
        return ""
    candidates = sorted(tdir.glob(sid + "*.json"))
    if not candidates:
        return ""
    try:
        data = json.loads(candidates[0].read_text(encoding="utf-8", errors="replace"))
        segments = data.get("segments") or []
        texts = [str(s.get("text", "")).strip() for s in segments if str(s.get("text", "")).strip()]
        if not texts:
            return ""
        step = max(1, len(texts) // 24)
        return " ".join(texts[::step][:24])[:max_chars]
    except (OSError, json.JSONDecodeError, TypeError) as e:
        logger.warning("MetaParser: не удалось прочитать транскрипцию %s: %s", sid, e)
        return ""
def _read_sidecar_text(video_path: Path) -> str:
    """Соседний .txt/.json файл рядом с видео (первые 800 символов)."""
    for ext in (".txt", ".json"):
        sidecar = video_path.with_suffix(ext)
        if sidecar.is_file():
            try:
                return sidecar.read_text(encoding="utf-8", errors="replace")[:800]
            except OSError:
                return ""
    return ""
def _load_xlsx_stdlib(xlsx_path: Path) -> list[list[str]]:
    """Чтение первого листа .xlsx только stdlib (zipfile + XML), без openpyxl."""
    shared: list[str] = []
    sheet_name = "xl/worksheets/sheet1.xml"
    with zipfile.ZipFile(xlsx_path) as z:
        names = set(z.namelist())
        if "xl/sharedStrings.xml" in names:
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in root.iter(XLSX_NS + "si"):
                shared.append("".join(t.text or "" for t in si.iter(XLSX_NS + "t")))
        if "xl/workbook.xml" in names and "xl/_rels/workbook.xml.rels" in names:
            try:
                wb = ET.fromstring(z.read("xl/workbook.xml"))
                rels = ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
                rel_map = {r.get("Id"): r.get("Target", "") for r in rels.iter() if r.get("Id")}
                first_sheet = wb.find(XLSX_NS + "sheets/" + XLSX_NS + "sheet")
                if first_sheet is not None:
                    target = rel_map.get(first_sheet.get(XLSX_REL_NS + "id"), "")
                    if target and not target.startswith("xl/"):
                        target = "xl/" + target.lstrip("/")
                    if target and target in names:
                        sheet_name = target
            except ET.ParseError:
                pass
        if sheet_name not in names:
            return []
        root = ET.fromstring(z.read(sheet_name))
        rows: list[list[str]] = []
        for row_el in root.iter(XLSX_NS + "row"):
            cells: list[str] = []
            for c in row_el.findall(XLSX_NS + "c"):
                ctype = c.get("t", "n")
                v_el = c.find(XLSX_NS + "v")
                if ctype == "s" and v_el is not None and v_el.text is not None:
                    try:
                        idx = int(v_el.text)
                        cells.append(shared[idx] if idx < len(shared) else "")
                    except ValueError:
                        cells.append("")
                elif ctype == "inlineStr":
                    cells.append("".join(t.text or "" for t in c.iter(XLSX_NS + "t")))
                else:
                    cells.append(v_el.text if v_el is not None and v_el.text is not None else "")
            rows.append(cells)
    return rows
def _generate_with_lm(filename: str, context_text: str = "", base_url: str = "http://localhost:1234/v1",
                      model: str = "local-model", max_tokens: int = 220, timeout: int = 60,
                      base_title: str = "", avoid_texts: Optional[list[str]] = None,
                      variation: bool = False) -> tuple[str, str]:
    """Запрос к локальной LM Studio (OpenAI-совместимый API).
    Возвращает (title, description); ("", "") при любой ошибке (безопасный fallback)."""
    if base_title:
        task = ("Заголовок уже задан: \"%s\". Не меняй его, напиши только описание "
                "(до 300 символов) на русском: что происходит в видео, кто участвует, "
                "что интересного. " % base_title)
    else:
        task = ("Напиши короткий заголовок (до 60 символов) и краткое описание "
                "(до 300 символов) на русском: что происходит в видео, кто участвует, "
                "что интересного. ")
    prompt = ("Ты - копирайтер социальных сетей. По имени файла и контексту (фрагментам "
              "транскрибации) " + task
              + "Будь конкретен, не выдумывай факты, которых нет в контексте. "
              "Текст должен быть уникальным, своими словами, без копирования формулировок "
              "из ранее использованных описаний. "
              "Формат ответа: строго JSON: {\"title\": \"...\", \"description\": \"...\"}\n\n"
              "Имя файла: " + filename + "\n")
    if context_text:
        prompt += "\nКонтекст (фрагменты транскрибации / заметки из файла):\n" + context_text[:1800] + "\n"
    if avoid_texts:
        prompt += "\nРанее использованные описания (повторять не надо):\n"
        prompt += "\n".join("- " + t[:120] for t in avoid_texts[:3]) + "\n"
    if variation:
        prompt += "\nВажно: измени формулировки, начни с другого угла, не повторяй фразы из примеров выше.\n"
    payload = json.dumps({"model": model, "messages": [{"role": "user", "content": prompt}],
                          "max_tokens": max_tokens, "temperature": 0.8}).encode("utf-8")
    req = urllib.request.Request(base_url + "/chat/completions", data=payload,
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            content = data["choices"][0]["message"]["content"].strip()
            json_match = re.search(r"\{.*\}", content, re.DOTALL)
            if json_match:
                parsed = json.loads(json_match.group())
                title = "" if base_title else str(parsed.get("title", "")).strip()
                desc = str(parsed.get("description", "")).strip()
                return title, desc
            if base_title:
                return "", content[:300]
            lines = content.split("\n", 1)
            return lines[0].strip(), (lines[1].strip() if len(lines) > 1 else "")
    except Exception as e:
        logger.warning("LM Studio: генерация не удалась: %s", e)
        return "", ""
class MetaParser:
    """Парсер метаданных видео: Excel/Google Таблица + LM Studio + кэш уникальности."""
    def __init__(self, excel_path: Optional[str | Path] = None, google_sheet_url: Optional[str] = None,
                 google_sheet_id: Optional[str] = None, gspread_token: Optional[str] = None,
                 lm_base_url: str = "http://localhost:1234/v1", lm_model: str = "local-model",
                 use_lm: bool = True, transcript_dir: str = DEFAULT_TRANSCRIPT_DIR,
                 profile_id: str = "", meta_cache_path: Optional[str | Path] = None):
        self.excel_path = Path(excel_path) if excel_path else None
        self.google_sheet_url = google_sheet_url
        self.google_sheet_id = google_sheet_id
        self.gspread_token = gspread_token
        self.lm_base_url = lm_base_url
        self.lm_model = lm_model
        self.use_lm = use_lm
        self.transcript_dir = transcript_dir
        self.profile_id = profile_id
        self.meta_cache_path = Path(meta_cache_path) if meta_cache_path else DEFAULT_META_CACHE
        self._table: dict[str, dict] = {}
    def load(self) -> "MetaParser":
        """Загружает таблицу из Excel или Google Таблицы (возвращает self)."""
        if self.excel_path and self.excel_path.is_file():
            self._load_excel()
            logger.info("MetaParser: загружено %d строк из %s", len(self._table), self.excel_path.name)
        elif self.google_sheet_url or self.google_sheet_id:
            self._load_google_sheet()
            logger.info("MetaParser: загружено %d строк из Google Таблицы", len(self._table))
        else:
            logger.info("MetaParser: таблица не задана, только генерация через LM Studio")
        return self
    def _load_excel(self) -> None:
        """Читает .xlsx: openpyxl (если установлен) либо stdlib-fallback."""
        rows: list[list] = []
        try:
            from openpyxl import load_workbook
            wb = load_workbook(self.excel_path, read_only=True, data_only=True)
            ws = wb.active
            rows = list(ws.iter_rows(values_only=True))
            wb.close()
        except ImportError:
            logger.info("MetaParser: openpyxl не установлен, использую stdlib xlsx reader")
            rows = _load_xlsx_stdlib(self.excel_path)
        except Exception as e:
            logger.warning("MetaParser: openpyxl не справился (%s), пробую stdlib reader", e)
            rows = _load_xlsx_stdlib(self.excel_path)
        if not rows:
            return
        headers = [str(h).strip().lower() if h is not None else "" for h in rows[0]]
        for row in rows[1:]:
            record = {}
            for i, val in enumerate(row):
                if i < len(headers) and headers[i]:
                    record[headers[i]] = val if val is not None else ""
            filename = str(record.get("filename", "")).strip()
            if filename:
                self._table[_normalize(filename)] = record
    def _extract_sheet_id(self) -> str:
        """Извлекает ID листа из URL Google Таблицы."""
        match = re.search(r"/d/([a-zA-Z0-9_-]+)", self.google_sheet_url or "")
        if match:
            return match.group(1)
        return self.google_sheet_id or ""
    def _load_google_sheet(self) -> None:
        """Читает Google Таблицу: gspread (с авторизацией) или публичный CSV-экспорт."""
        sheet_id = self._extract_sheet_id()
        if not sheet_id:
            logger.warning("MetaParser: не удалось определить ID Google Таблицы")
            return
        if self.gspread_token:
            self._load_gspread(sheet_id)
        else:
            self._load_csv_export(sheet_id)
    def _load_gspread(self, sheet_id: str) -> None:
        """Читает Google Таблицу через gspread (service account или токен-файл)."""
        try:
            import gspread
        except ImportError:
            raise ImportError("gspread не установлен: uv pip install gspread")
        if Path(self.gspread_token).is_file():
            gc = gspread.service_account(filename=self.gspread_token)
        else:
            gc = gspread.service_account()
        rows = gc.open_by_key(sheet_id).first_worksheet().get_all_records()
        for row in rows:
            filename = str(row.get("filename", "")).strip()
            if filename:
                self._table[_normalize(filename)] = row
    def _load_csv_export(self, sheet_id: str) -> None:
        """Читает публичную Google Таблицу через CSV-экспорт (без авторизации)."""
        url = "https://docs.google.com/spreadsheets/d/%s/export?format=csv" % sheet_id
        try:
            with urllib.request.urlopen(url, timeout=30) as resp:
                text = resp.read().decode("utf-8-sig", errors="replace")
        except Exception as e:
            logger.warning("MetaParser: CSV-экспорт Google Таблицы не удался: %s", e)
            return
        rows = list(csv.reader(io.StringIO(text)))
        if len(rows) < 2:
            return
        headers = [h.strip().lower() for h in rows[0]]
        for row in rows[1:]:
            record = {}
            for i, val in enumerate(row):
                if i < len(headers) and headers[i]:
                    record[headers[i]] = val
            filename = str(record.get("filename", "")).strip()
            if filename:
                self._table[_normalize(filename)] = record
    def get_meta(self, filename: str) -> VideoMeta:
        """VideoMeta для файла: точное совпадение -> частичное -> LM -> fallback."""
        norm = _normalize(filename)
        stem = Path(filename).stem
        if norm in self._table:
            return self._enrich_missing(self._row_to_meta(filename, self._table[norm]), filename, stem)
        best = ""
        for key in self._table:
            if (norm in key or key in norm) and len(key) > len(best):
                best = key
        if best:
            return self._enrich_missing(self._row_to_meta(filename, self._table[best]), filename, stem)
        logger.info("MetaParser: строка для '%s' не найдена, пробую генерацию через LM", filename)
        if self.use_lm:
            generated = self._generate_unique(filename, stem)
            if generated:
                title, desc = generated
                return VideoMeta(filename=filename, title=title or stem, description=desc,
                                 tags=[], targets=["youtube"], source="lm_generated")
        return VideoMeta(filename=filename, title=stem, description="", source="inferred")
    def _enrich_missing(self, meta: VideoMeta, filename: str, stem: str) -> VideoMeta:
        """Если в строке таблицы нет заголовка или описания - добирает через LM."""
        if (meta.title and meta.description) or not self.use_lm:
            return meta
        generated = self._generate_unique(filename, stem, base_title=meta.title)
        if generated:
            title, desc = generated
            meta.title = meta.title or title or stem
            meta.description = meta.description or desc
            meta.source = "table+lm"
        return meta
    def _generate_unique(self, filename: str, stem: str, base_title: str = "") -> Optional[tuple[str, str]]:
        """Генерация через LM с проверкой уникальности: до 2 попыток (вторая с вариацией)."""
        context = self._build_context(stem)
        entries = _scope_entries(_load_meta_cache(self.meta_cache_path), self.profile_id)
        avoid = [e.get("description", "") for e in reversed(entries) if e.get("description")][:3]
        for attempt in range(2):
            title, desc = _generate_with_lm(filename, context, base_url=self.lm_base_url,
                                            model=self.lm_model, base_title=base_title,
                                            avoid_texts=avoid, variation=attempt == 1)
            if not title and not desc:
                return None
            desc_norm = _norm_text(desc)
            too_similar = bool(desc_norm) and any(
                _similarity(desc_norm, _norm_text(e.get("description", ""))) >= SIMILARITY_LIMIT
                for e in entries if e.get("description"))
            if too_similar and attempt == 0:
                logger.info("MetaParser: описание слишком похоже на прошлое (%s), регенерация", filename)
                continue
            if too_similar:
                logger.warning("MetaParser: описание всё ещё похоже (%s), публикуем как есть", filename)
            self._record_meta(filename, base_title or title, desc)
            return title, desc
        return None
    def _build_context(self, stem: str) -> str:
        """Контекст для LLM: фрагменты транскрипции + sidecar .txt/.json."""
        parts: list[str] = []
        transcript = _read_transcript_digest(stem, self.transcript_dir)
        if transcript:
            parts.append("Транскрибация (фрагменты речи): " + transcript)
        sidecar = _read_sidecar_text(Path(stem))
        if sidecar:
            parts.append("Заметки из файла: " + sidecar[:500])
        return "\n".join(parts)
    def _record_meta(self, filename: str, title: str, desc: str) -> None:
        """Записывает сгенерированный текст в кэш для будущих проверок уникальности."""
        if not desc:
            return
        entries = _load_meta_cache(self.meta_cache_path)
        entries.append({"filename": filename, "profile_id": self.profile_id, "title": title,
                        "description": desc, "created_at": datetime.now().isoformat(timespec="seconds")})
        _save_meta_cache(self.meta_cache_path, entries)
    def get_meta_batch(self, filenames: list[str]) -> list[VideoMeta]:
        """Список VideoMeta для нескольких файлов."""
        return [self.get_meta(fn) for fn in filenames]
    def get_donation(self, filename: str) -> dict:
        """
        Метка доната для файла из таблицы, без LM.
        Возвращает {"duration": <метка таймера>, "level": <уровень доната>} —
        колонки 'donation'/'донат' и 'donut_level'/'уровень'/'уровень доната'.
        Пустые значения — "" (обычная публикация).
        """
        norm = _normalize(filename)
        row = self._table.get(norm)
        if row is None:
            best = ""
            for key in self._table:
                if (norm in key or key in norm) and len(key) > len(best):
                    best = key
            row = self._table.get(best)
        if not row:
            return {"duration": "", "level": ""}
        raw = row.get("donation", "")
        if not str(raw).strip():
            raw = row.get("донат", "")
        level = row.get("donut_level", row.get("уровень", row.get("уровень доната", "")))
        return {"duration": str(raw or "").strip(), "level": str(level or "").strip()}
    @staticmethod
    def _row_to_meta(filename: str, row: dict) -> VideoMeta:
        """Преобразует сырую строку таблицы (dict) в VideoMeta."""
        donation_raw = row.get("donation", row.get("донат", ""))
        level_raw = row.get("donut_level", row.get("уровень", row.get("уровень доната", "")))
        return VideoMeta(filename=filename, title=str(row.get("title", "")).strip(),
                         description=str(row.get("description", "")).strip(),
                         tags=_parse_tags(row.get("tags", "")),
                         targets=_parse_targets(row.get("targets", "")),
                         publish_at=_parse_publish_at(row.get("publish_at", "")),
                         donation=str(donation_raw or "").strip(),
                         donut_level=str(level_raw or "").strip(),
                         source="table")
