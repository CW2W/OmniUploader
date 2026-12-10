# -*- coding: utf-8 -*-
"""
sources/transcriber.py — транскрибация аудио видео + AI-резюме.

Цепочка: видео -> ffmpeg (16kHz mono wav) -> whisper (ru) -> текст
-> LM Studio (localhost:1234) -> 1 предложение «сюжет».
Кэш: AD_WORKBENCH/transcripts/<stem>.json (совместимо с meta_parser).

Использует системный Python с whisper через subprocess,
т.к. в .venv OmniUploader whisper/torch не установлены.
"""
from __future__ import annotations
import json
import logging
import subprocess
import sys
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parent.parent
WORKBENCH = Path(r"C:\path	o\workbench")
TRANSCRIPT_DIR = WORKBENCH / "transcripts"
WHISPER_PY = Path(r"C:\path	o\whisper.exe")
WHISPER_MODEL = "base"          # base — баланс скорость/качество для ru
LM_BASE_URL = "http://localhost:1234/v1"
LM_MODEL = "local-model"


def _ensure_dirs() -> None:
    TRANSCRIPT_DIR.mkdir(parents=True, exist_ok=True)


def extract_audio(video_path: Path, out_wav: Path) -> bool:
    """Извлекает аудио из видео в 16kHz mono wav через ffmpeg."""
    cmd = ["ffmpeg", "-y", "-i", str(video_path), "-vn", "-ac", "1",
           "-ar", "16000", "-c:a", "pcm_s16le", str(out_wav)]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=120)
        return r.returncode == 0 and out_wav.is_file()
    except (subprocess.TimeoutExpired, OSError) as e:
        logger.error("transcriber: ffmpeg failed: %s", e)
        return False


def transcribe(video_path: Path, language: str = "ru") -> Optional[str]:
    """
    Транскрибирует аудио видео через whisper (системный Python).
    Возвращает полный текст или None при ошибке.
    """
    _ensure_dirs()
    stem = video_path.stem
    # Кэш: уже транскрибировано?
    cache = TRANSCRIPT_DIR / f"{stem}.json"
    if cache.is_file():
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
            if data.get("text"):
                logger.info("transcriber: cache hit %s", stem)
                return data["text"]
        except (OSError, json.JSONDecodeError):
            pass
    if not WHISPER_PY.is_file():
        logger.error("transcriber: whisper not found at %s", WHISPER_PY)
        return None
    # Временный wav
    wav = TRANSCRIPT_DIR / f"{stem}.wav"
    if not extract_audio(video_path, wav):
        return None
    # Whisper: вывод JSON в stdout
    out_dir = TRANSCRIPT_DIR / f"{stem}_whisper"
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [str(WHISPER_PY), str(wav), "--model", WHISPER_MODEL, "--language", language,
           "--output_format", "json", "--output_dir", str(out_dir),
           "--fp16", "False", "--device", "cpu"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        logger.error("transcriber: whisper timeout")
        return None
    finally:
        wav.unlink(missing_ok=True)
    # Whisper пишет <stem>.json в out_dir
    wjson = out_dir / f"{stem}.json"
    if not wjson.is_file():
        logger.error("transcriber: whisper output not found: %s", wjson)
        return None
    try:
        data = json.loads(wjson.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    text = data.get("text", "").strip()
    if not text:
        return None
    # Сохраняем в общий кэш (формат meta_parser: segments + text)
    cache.write_text(json.dumps({"text": text, "segments": data.get("segments", []),
                                 "language": language}, ensure_ascii=False), encoding="utf-8")
    logger.info("transcriber: %s -> %d chars", stem, len(text))
    return text


def summarize(text: str, max_sentences: int = 1) -> str:
    """
    Сжимает текст в 1 предложение «сюжет» через LM Studio.
    Fallback: первое предложение текста.
    """
    if not text:
        return ""
    # Пытаемся LM Studio
    try:
        import requests
        resp = requests.post(f"{LM_BASE_URL}/chat/completions", json={
            "model": LM_MODEL,
            "messages": [
                {"role": "system", "content": (
                    "Ты — редактор коротких описаний для шортсов аниме-озвучки. "
                    "Сожми транскрипт в ОДНО предложение (до 120 символов), передающее суть момента. "
                    "Без кавычек, без эмодзи, на русском языке.")},
                {"role": "user", "content": text[:3000]},
            ],
            "max_tokens": 120, "temperature": 0.4,
        }, timeout=30)
        if resp.status_code == 200:
            data = resp.json()
            summary = data["choices"][0]["message"]["content"].strip()
            if summary:
                return summary[:200]
    except Exception as e:
        logger.warning("transcriber: LM Studio failed (%s), fallback to first sentence", e)
    # Fallback: первое предложение
    first = text.split(".")[0].strip()
    return (first + ".")[:200] if first else text[:200]


def get_storyline(video_path: Path, language: str = "ru") -> str:
    """Полный цикл: транскрибация -> резюме. Возвращает 1 предложение."""
    text = transcribe(video_path, language)
    if not text:
        return ""
    return summarize(text)


if __name__ == "__main__":
    # CLI: python transcriber.py <video_path>
    import argparse
    logging.basicConfig(level=logging.INFO)
    ap = argparse.ArgumentParser()
    ap.add_argument("video", help="путь к видео")
    ap.add_argument("--lang", default="ru")
    args = ap.parse_args()
    storyline = get_storyline(Path(args.video), args.lang)
    print("STORYLINE:", storyline)
