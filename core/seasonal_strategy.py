# -*- coding: utf-8 -*-
"""
core/seasonal_strategy.py — Сезонная стратегия публикаций для OmniUploader.

Уникальный подход: контент распределяется не просто по датам, а по связке
  сезон -> тематический срез -> тон подачи -> окно публикации.

Слои стратегии:
  1. Астрономический сезон (зима/весна/лето/осень) — базовый тон и палитра.
  2. Календарное окно (праздник/событие) — тематический срез + хештеги.
  3. Профиль (тематика: тематика) — какие темы контента
     «звучат» в сезоне у этого профиля.
  4. Платформа — пики активности и рекомендованные частоты.

apply_seasonal_meta(meta, profile_id, platform) добавляет к метаданным видео
сезонные хештеги/префикс описания, не ломая существующие поля.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date
from typing import Optional

logger = logging.getLogger(__name__)

SEASONS = ("winter", "spring", "summer", "autumn")

SEASON_RANGES = {
    "winter": ((12, 21), (3, 19)),
    "spring": ((3, 20), (6, 20)),
    "summer": ((6, 21), (9, 21)),
    "autumn": ((9, 22), (12, 20)),
}


def get_season(on: Optional[date] = None) -> str:
    """Сезон по дате (по умолчанию сегодня). Северное полушарие."""
    d = on or date.today()
    md = (d.month, d.day)
    for season, ((m1, d1), (m2, d2)) in SEASON_RANGES.items():
        if (m1, d1) <= md <= (m2, d2):
            return season
    return "winter"


@dataclass
class SeasonProfile:
    season: str
    tone: str
    themes: list
    hashtag_base: list
    frequency_note: str


SEASON_PROFILES = {
    "winter": SeasonProfile(
        season="winter",
        tone="уютный, вдумчивый, тёплый",
        themes=["итоги", "подведение черт", "дом и семья", "внутренняя тишина",
                "классика и традиции", "загадочные и мистические истории"],
        hashtag_base=["#зима", "#уют", "#итоги"],
        frequency_note="зимой зритель дольше сидит дома — выше частота коротких "
                       "форматов (1-2 шортса/день), длинные видео лучше ставить на вечер",
    ),
    "spring": SeasonProfile(
        season="spring",
        tone="лёгкий, ободряющий, динамичный",
        themes=["обновление", "новые начала", "приключения", "рост и развитие",
                "весенние премьеры (сезоны аниме/сериалов)"],
        hashtag_base=["#весна", "#обновление", "#новинки"],
        frequency_note="весной аудитория активнее днём — ставить слоты на 12:00-15:00 "
                       "и 19:00-22:00, чередовать тайтлы каждые 2-3 дня",
    ),
    "summer": SeasonProfile(
        season="summer",
        tone="лёгкий, авантюрный, энергичный",
        themes=["приключения", "путешествия", "летние сериалы/манга", "комедия",
                "лёгкое потребление (шортсы заходят лучше длинных)"],
        hashtag_base=["#лето", "#приключения", "#лёгкость"],
        frequency_note="летом пик вечером (после 20:00) и днём в отпусках; "
                       "длинные видео лучше переносить на осень",
    ),
    "autumn": SeasonProfile(
        season="autumn",
        tone="вдумчивый, насыщенный, сезон сериалов",
        themes=["сериальный марафон", "завершение историй", "глубокие сюжеты",
                "ностальгия", "подготовка к новогоднему марафону"],
        hashtag_base=["#осень", "#сериалы", "#марафон"],
        frequency_note="осенью лучший сезон для длинных серий (1 серия/день, "
                       "чередование по тайтлам), шортсы как анонсы перед сериалом",
    ),
}


def seasonal_profile(season: Optional[str] = None) -> SeasonProfile:
    """Сезонный профиль по сезону (по умолчанию текущий)."""
    return SEASON_PROFILES.get(season or get_season(), SEASON_PROFILES["winter"])


@dataclass
class CalendarWindow:
    name: str
    dates: list
    theme: str
    tone: str
    hashtags: list = field(default_factory=list)
    priority: int = 0


CALENDAR_WINDOWS = [
    CalendarWindow("Новый год", [(12, 25), (12, 31), (1, 1), (1, 7)],
                   "итоги года, праздничное настроение, тёплые воспоминания",
                   "тёплый, праздничный, ностальгический",
                   ["#новыйгод", "#итогигода", "#праздник", "#зима"], priority=10),
    CalendarWindow("Рождество", [(1, 7)],
                   "светлый праздник, семья, добро",
                   "светлый, душевный",
                   ["#рождество", "#свет", "#добро"], priority=8),
    CalendarWindow("Старый Новый год", [(1, 14)],
                   "второе дыхание праздника, традиции",
                   "тёплый, с юмором",
                   ["#старыйновыйгод", "#традиции"], priority=6),
    CalendarWindow("23 февраля", [(2, 23)],
                   "сила, защита, мужские истории",
                   "энергичный, уверенный",
                   ["#23февраля", "#сила"], priority=5),
    CalendarWindow("8 марта", [(3, 8)],
                   "весна, красота, внимание к женщинам",
                   "лёгкий, весенний",
                   ["#8марта", "#весна", "#красота"], priority=6),
    CalendarWindow("Пасха", [(4, 20)],
                   "свет, обновление, традиции",
                   "светлый, добрый",
                   ["#пасха", "#обновление"], priority=7),
    CalendarWindow("Летнее открытие", [(6, 1), (6, 15)],
                   "лето, приключения, свобода",
                   "лёгкий, авантюрный",
                   ["#лето", "#приключения"], priority=4),
    CalendarWindow("Осенний уют", [(9, 15), (10, 15)],
                   "уют, дожди, тёплые истории",
                   "уютный, медитативный",
                   ["#осень", "#уют", "#тепло"], priority=4),
    CalendarWindow("Хэллоуин", [(10, 31)],
                   "мистика, тайны, тёмные истории",
                   "загадочный",
                   ["#хэллоуин", "#мистика", "#тайны"], priority=7),
]


def get_calendar_window(on: Optional[date] = None):
    """Календарное окно на дату (или None). При пересечении — по priority."""
    d = on or date.today()
    md = (d.month, d.day)
    matches = [w for w in CALENDAR_WINDOWS if md in w.dates]
    if not matches:
        return None
    return max(matches, key=lambda w: w.priority)


PROFILE_SEASON_FOCUS = {
    "profile_1": {
        "winter": ["Тема зимы 1", "Тема зимы 2", "Тема зимы 3"],
        "spring": ["Тема весны 1", "Тема весны 2", "Тема весны 3"],
        "summer": ["Тема лета 1", "Тема лета 2", "Тема лета 3"],
        "autumn": ["Тема осени 1", "Тема осени 2", "Тема осени 3"],
    },
    "profile_2": {
        "winter": ["Тема зимы 1", "Тема зимы 2", "Тема зимы 3"],
        "spring": ["Тема весны 1", "Тема весны 2", "Тема весны 3"],
        "summer": ["Тема лета 1", "Тема лета 2", "Тема лета 3"],
        "autumn": ["Тема осени 1", "Тема осени 2", "Тема осени 3"],
    },
    "profile_3": {
        "winter": ["Тема зимы 1", "Тема зимы 2", "Тема зимы 3"],
        "spring": ["Тема весны 1", "Тема весны 2", "Тема весны 3"],
        "summer": ["Тема лета 1", "Тема лета 2", "Тема лета 3"],
        "autumn": ["Тема осени 1", "Тема осени 2", "Тема осени 3"],
    },
}


def profile_season_focus(profile_id: str, season: Optional[str] = None) -> list:
    """Приоритетные темы/тайтлы профиля для сезона."""
    season = season or get_season()
    return PROFILE_SEASON_FOCUS.get(profile_id, {}).get(season, [])


PLATFORM_PEAKS = {
    "vk": {"hours": ["11:00", "19:00"], "note": "VK: пик днём и вечером; стена — 1 пост/день"},
    "youtube": {"hours": ["14:00", "20:00"], "note": "YT: premier/evening; шортсы — 1-2/день"},
    "tiktok": {"hours": ["13:00", "19:00"], "note": "TikTok: после 13:00 и после 19:00"},
    "telegram": {"hours": ["10:00", "18:00"], "note": "TG: утренние и вечерние посты"},
    "x": {"hours": ["12:00", "21:00"], "note": "X: дневной и вечерний пики"},
}


def platform_peaks(platform: str) -> dict:
    return PLATFORM_PEAKS.get(platform.lower(), {"hours": [], "note": ""})


def apply_seasonal_meta(meta: dict, profile_id: str = "",
                        platform: str = "", on: Optional[date] = None) -> dict:
    """
    Добавляет к meta сезонные хештеги и сезонный префикс описания.
    Не затирает существующие title/description/tags_template — только
    дополняет: tags + seasonal hashtags, description + seasonal prefix.
    Возвращает новую копию meta (исходная не мутируется).
    """
    meta = dict(meta)
    season = get_season(on)
    sp = seasonal_profile(season)
    window = get_calendar_window(on)

    tags = list(meta.get("tags") or [])
    for ht in sp.hashtag_base:
        if ht.lstrip("#") not in [t.lstrip("#") for t in tags]:
            tags.append(ht)
    if window:
        for ht in window.hashtags:
            if ht.lstrip("#") not in [t.lstrip("#") for t in tags]:
                tags.append(ht)
    meta["tags"] = tags[:15]

    desc = meta.get("description") or meta.get("tags_template") or ""
    season_line = "\U0001F310 " + sp.season.capitalize() + ": " + sp.tone
    if window:
        season_line += " | " + window.name + ": " + window.theme
    focus = profile_season_focus(profile_id, season)
    if focus:
        season_line += " | В фокусе: " + ", ".join(focus[:3])
    if season_line not in desc:
        meta["description"] = season_line + "\n\n" + desc
        if "tags_template" in meta:
            meta["tags_template"] = season_line + "\n\n" + meta["tags_template"]

    meta["season"] = season
    meta["season_window"] = window.name if window else ""
    return meta
