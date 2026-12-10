"""
profiles_core/fingerprint_gen.py
Спринт 2 — OmniUploader

Генерация и сохранение постоянного цифрового отпечатка профиля (fingerprint.json).
Отпечаток привязан к профилю и не меняется между запусками,
чтобы браузер выглядел как стабильный "реальный" клиент.
"""

from __future__ import annotations

import json
import os
import random
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Статические словари: страна -> (timezone, locale)
# ---------------------------------------------------------------------------
_COUNTRY_PROFILES: dict[str, dict] = {
    "US":  {"timezone": "America/New_York",  "locale": "en-US"},
    "GB":  {"timezone": "Europe/London",     "locale": "en-GB"},
    "DE":  {"timezone": "Europe/Berlin",     "locale": "de-DE"},
    "FR":  {"timezone": "Europe/Paris",      "locale": "fr-FR"},
    "NL":  {"timezone": "Europe/Amsterdam",  "locale": "nl-NL"},
    "PL":  {"timezone": "Europe/Warsaw",     "locale": "pl-PL"},
    "SE":  {"timezone": "Europe/Stockholm",  "locale": "sv-SE"},
    "NO":  {"timezone": "Europe/Oslo",       "locale": "nb-NO"},
    "DK":  {"timezone": "Europe/Copenhagen", "locale": "da-DK"},
    "FI":  {"timezone": "Europe/Helsinki",   "locale": "fi-FI"},
    "ES":  {"timezone": "Europe/Madrid",     "locale": "es-ES"},
    "IT":  {"timezone": "Europe/Rome",       "locale": "it-IT"},
    "CH":  {"timezone": "Europe/Zurich",     "locale": "de-CH"},
    "AT":  {"timezone": "Europe/Vienna",     "locale": "de-AT"},
    "BE":  {"timezone": "Europe/Brussels",   "locale": "nl-BE"},
    "IE":  {"timezone": "Europe/Dublin",     "locale": "en-IE"},
    "CA":  {"timezone": "America/Toronto",   "locale": "en-CA"},
    "AU":  {"timezone": "Australia/Sydney",  "locale": "en-AU"},
    "JP":  {"timezone": "Asia/Tokyo",        "locale": "ja-JP"},
    "KR":  {"timezone": "Asia/Seoul",        "locale": "ko-KR"},
    "CN":  {"timezone": "Asia/Shanghai",     "locale": "zh-CN"},
    "RU":  {"timezone": "Europe/Moscow",     "locale": "ru-RU"},
    "UA":  {"timezone": "Europe/Kyiv",       "locale": "uk-UA"},
    "BR":  {"timezone": "America/Sao_Paulo", "locale": "pt-BR"},
    "IN":  {"timezone": "Asia/Kolkata",      "locale": "hi-IN"},
    "TR":  {"timezone": "Europe/Istanbul",   "locale": "tr-TR"},
    "IL":  {"timezone": "Asia/Jerusalem",    "locale": "he-IL"},
    "ZA":  {"timezone": "Africa/Johannesburg", "locale": "en-ZA"},
    "SG":  {"timezone": "Asia/Singapore",    "locale": "en-SG"},
    "MY":  {"timezone": "Asia/Kuala_Lumpur", "locale": "ms-MY"},
}

# Реалистичные версии Chrome на Windows (2024-2025)
_CHROME_VERSIONS = [
    "131.0.0.0",
    "130.0.0.0",
    "129.0.0.0",
    "128.0.0.0",
]

# Реалистичные viewport-размеры (ширина x высота)
_VIEWPORTS = [
    (1920, 1080),
    (1536, 864),
    (1440, 900),
    (1366, 768),
    (1280, 720),
    (2560, 1440),
    (1680, 1050),
]

# Реалистичные значения hardware_concurrency (CPU cores)
_HW_CONCURRENCY = [4, 8, 8, 12, 16, 16, 24, 32]

# Реалистичные значения device_memory (GB)
_DEVICE_MEMORY = [8, 8, 16, 16, 32]


# ---------------------------------------------------------------------------
# Dataclass
# ---------------------------------------------------------------------------
@dataclass
class Fingerprint:
    """Постоянный цифровой отпечаток профиля."""
    fingerprint_id: str
    country: str
    user_agent: str
    viewport_width: int
    viewport_height: int
    timezone: str
    locale: str
    hardware_concurrency: int
    device_memory: int
    platform: str = "Win32"
    language: str = "en-US"
    created_at: str = field(default_factory=lambda: datetime.utcnow().isoformat())

    def to_dict(self) -> dict:
        return {
            "fingerprint_id": self.fingerprint_id,
            "country": self.country,
            "user_agent": self.user_agent,
            "viewport": {"width": self.viewport_width, "height": self.viewport_height},
            "timezone": self.timezone,
            "locale": self.locale,
            "hardware_concurrency": self.hardware_concurrency,
            "device_memory": self.device_memory,
            "platform": self.platform,
            "language": self.language,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Fingerprint":
        vp = data.get("viewport", {})
        return cls(
            fingerprint_id=data["fingerprint_id"],
            country=data["country"],
            user_agent=data["user_agent"],
            viewport_width=vp.get("width", 1920),
            viewport_height=vp.get("height", 1080),
            timezone=data.get("timezone", "America/New_York"),
            locale=data.get("locale", "en-US"),
            hardware_concurrency=data.get("hardware_concurrency", 8),
            device_memory=data.get("device_memory", 16),
            platform=data.get("platform", "Win32"),
            language=data.get("language", "en-US"),
            created_at=data.get("created_at", ""),
        )


# ---------------------------------------------------------------------------
# Генератор
# ---------------------------------------------------------------------------
def _build_user_agent(chrome_version: str) -> str:
    """Строит реалистичный Windows Chrome User-Agent."""
    return (
        f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        f"AppleWebKit/537.36 (KHTML, like Gecko) "
        f"Chrome/{chrome_version} Safari/537.36"
    )


def generate_fingerprint(country: Optional[str] = None) -> Fingerprint:
    """
    Генерирует новый Fingerprint.

    Args:
        country: ISO-3166 alpha-2 код страны (например "US", "DE").
                 Если None — выбирается случайная из словаря.
    """
    if country is None:
        country = random.choice(list(_COUNTRY_PROFILES.keys()))

    country = country.upper()
    if country not in _COUNTRY_PROFILES:
        # Fallback: ближайший профиль или US
        country = "US"

    cp = _COUNTRY_PROFILES[country]
    chrome_ver = random.choice(_CHROME_VERSIONS)
    vw, vh = random.choice(_VIEWPORTS)

    return Fingerprint(
        fingerprint_id=f"fp_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}_{random.randint(1000,9999)}",
        country=country,
        user_agent=_build_user_agent(chrome_ver),
        viewport_width=vw,
        viewport_height=vh,
        timezone=cp["timezone"],
        locale=cp["locale"],
        hardware_concurrency=random.choice(_HW_CONCURRENCY),
        device_memory=random.choice(_DEVICE_MEMORY),
        language=cp["locale"],
    )


# ---------------------------------------------------------------------------
# Персистентность
# ---------------------------------------------------------------------------
def save_fingerprint(fp: Fingerprint, profile_dir: str | Path) -> Path:
    """Сохраняет fingerprint.json в каталог профиля."""
    profile_dir = Path(profile_dir)
    profile_dir.mkdir(parents=True, exist_ok=True)
    fp_path = profile_dir / "fingerprint.json"
    fp_path.write_text(json.dumps(fp.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
    return fp_path


def load_fingerprint(profile_dir: str | Path) -> Optional[Fingerprint]:
    """Загружает fingerprint.json из каталога профиля, или None если нет."""
    fp_path = Path(profile_dir) / "fingerprint.json"
    if not fp_path.exists():
        return None
    try:
        data = json.loads(fp_path.read_text(encoding="utf-8"))
        return Fingerprint.from_dict(data)
    except (json.JSONDecodeError, KeyError, TypeError):
        return None


def ensure_fingerprint(profile_dir: str | Path, country: Optional[str] = None) -> Fingerprint:
    """
    Возвращает существующий fingerprint или создаёт новый и сохраняет.
    Гарантирует, что fingerprint.json существует в каталоге профиля.
    """
    existing = load_fingerprint(profile_dir)
    if existing:
        return existing
    fp = generate_fingerprint(country=country)
    save_fingerprint(fp, profile_dir)
    return fp
