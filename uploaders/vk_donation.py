"""
uploaders/vk_donation.py
OmniUploader — VK «видео за донат» (VK Donut) + таймер автооткрытия для всех.

Как это работает в VK (dev.vk.ru, изучено 2026-12-09):
  * wall.post + donut_paid_duration — запись (например, с видео) доступна
    только донам (платным подписчикам VK Donut) заданный период, после чего
    АВТОМАТИЧЕСКИ становится бесплатной для всех:
        -1     — исключительно для донатов (не открывается никогда);
        86400  — 1 день;   172800 — 2 дня;  259200 — 3 дня;
        345600 — 4 дня;   432000 — 5 дней; 518400 — 6 дней; 604800 — 7 дней.
    Требуется включённый VK Donut в сообществе, иначе wall.post -> ошибка 225
    "Donut is disabled".
  * wall.edit + donut_paid_duration — изменить таймер (открыть раньше).
    У записи donut.edit_mode показывает, что можно менять (all|duration).
  * Объект записи → donut: {is_donut, paid_duration, placeholder,
    can_publish_free_copy, edit_mode}; postponed_id — идентификатор отложенной
    записи. wall.getById(fields="donut") — чтение статуса.
  * УРОВЕНЬ ДОНА обязателен: live-проверка (группа 000000000, уровни
    "Базовая поддержка"/"Путник" созданы) — wall.post с валидным
    donut_paid_duration без donut_level_id отвечает error 100 "invalid donut
    level"; с donut_level_id=1..6 — "wrong donut level"; donut_level_id требует
    integer (dict/строка — error 100). Список уровней сообщества API НЕ отдаёт
    (donut.getLevels не работает ни с одним combination параметров), поэтому id
    уровней задаются вручную: profiles.json -> vk.vk_donation.levels.
  * Токен сообщества (group auth) донат-записи НЕ позволяет: wall.post,
    wall.get, photos.getWallUploadServer → error 27 "unavailable with group
    auth"; donut.* → error 5. Значит донат-посты — только user-токеном.
  * video.save + privacy_view="donut" (5) — видео в видеотеке сообщества
    доступно только донам. Таймера для видеоотеки API НЕ даёт — таймер живёт
    на стороне записи на стене (donut_paid_duration).
  * FAQ VK: уже опубликованную платную запись напрямую сделать бесплатной
    нельзя — создаётся ЕДИНСТВЕННАЯ бесплатная копия (can_publish_free_copy);
    отложенную (ещё не опубликованную) запись можно менять.
  * Методы VK Donut: donut.isDon, donut.getSubscription, donut.getSubscriptions,
    donut.getFriends, groups.getMembers (список донов). Уровней доната
    (donut_level_id у video.save) API для чтения не имеет — уровни настраиваются
    в интерфейсе сообщества.

ПОЛИТИКА: какое видео «только для донатов», а какое «откроется для всех через
N дней» — логика будет пропиана позже (решение пользователя). Сейчас
resolve_donation_policy() — явный hook: явная метка задачи > конфиг профиля >
выключено. Будущая логика добавляется сюда.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, asdict
from typing import Any, Optional

logger = logging.getLogger(__name__)

VK_API_BASE = "https://api.vk.com/method"
VK_API_VERSION = "5.199"

# Допустимые значения donut_paid_duration (wall.post / wall.edit).
DONUT_DURATIONS = {
    -1: "donut_only",   # исключительно для донатов
    86400: "1d",
    172800: "2d",
    259200: "3d",
    345600: "4d",
    432000: "5d",
    518400: "6d",
    604800: "7d",
}

# Метка уровня доната: имя уровня из интерфейса сообщества ("Базовая поддержка",
# "Путник", "50 руб. и выше"...) -> его id. VK API список уровней НЕ отдаёт
# (donut.getLevels не возвращает уровни сообщества, live-проверка 2026-12-09),
# поэтому соответствие заполняется вручную из настроек сообщества (profiles.json ->
# vk.vk_donation.levels) и подставляется в wall.post donut_level_id.
# Без уровня VK отвечает error 100 "invalid donut level" даже при валидном
# donut_paid_duration — уровень обязателен для донат-записи.
DEFAULT_LEVEL_ALIASES: dict = {}

# Алиасы для табличных/ручных значений (метка видео в metadata-таблице и т.п.).
DURATION_ALIASES = {
    # «только для донатов»
    "donut_only": -1, "donators_only": -1, "only_donut": -1, "donut": -1,
    "донат": -1, "донаты": -1, "только донаты": -1, "только для донатов": -1,
    "для донатов": -1, "только донат": -1,
    # дни
    "1d": 86400, "2d": 172800, "3d": 259200, "4d": 345600,
    "5d": 432000, "6d": 518400, "7d": 604800,
    "1 день": 86400, "2 дня": 172800, "3 дня": 259200, "4 дня": 345600,
    "5 дней": 432000, "6 дней": 518400, "7 дней": 604800,
    "1 day": 86400, "2 days": 172800, "3 days": 259200, "4 days": 345600,
    "5 days": 432000, "6 days": 518400, "7 days": 604800,
    "24h": 86400, "48h": 172800, "72h": 259200,
    "96h": 345600, "120h": 432000, "144h": 518400, "168h": 604800,
    # «бесплатно/выключено»
    "none": 0, "off": 0, "нет": 0, "free": 0, "бесплатно": 0,
}


class DonationPolicyError(ValueError):
    """Недопустимое значение таймера доната."""


def normalize_duration(value: Any) -> int:
    """
    Привести значение таймера к допустимому donut_paid_duration.

    Принимает: int (только из DONUT_DURATIONS), строку-алиас ("3d", "донат",
    "-1", "86400", "259200"...), bool (True -> -1 «только донаты»).
    Значение 0/«none» означает «не донат» — возвращается 0.
    Бросает DonationPolicyError для недопустимых значений.
    """
    if isinstance(value, bool):
        return -1 if value else 0
    if isinstance(value, int):
        if value in DONUT_DURATIONS:
            return value
        if value == 0:
            return 0
        raise DonationPolicyError(
            f"donut_paid_duration={value!r}: допустимы только "
            f"{sorted(DONUT_DURATIONS)} (секунды: -1=донаты, 86400..604800=1..7 дней)"
        )
    if isinstance(value, str):
        raw = value.strip().lower()
        if not raw:
            return 0
        if raw in DURATION_ALIASES:
            return DURATION_ALIASES[raw]
        try:
            num = int(raw)
        except ValueError:
            raise DonationPolicyError(
                f"donut_paid_duration={value!r}: не алиас и не число; допустимы "
                f"секунды {sorted(DONUT_DURATIONS)} или алиасы {sorted(DURATION_ALIASES)}"
            ) from None
        return normalize_duration(num)
    raise DonationPolicyError(f"donut_paid_duration={value!r}: недопустимый тип")


@dataclass
class DonationPolicy:
    """
    Решение по донату для одной публикации.

    enabled             — видео публикуется как донат-контент;
    duration_sec        — таймер: -1 (только донаты) или 86400..604800 (1..7 дней);
    library_privacy_donut — ставить ли видео в видеотеке privacy_view="donut"
                          (видео доступно только донам; таймер при этом не действует —
                          таймер живёт на записи стены);
    level               — метка уровня доната ("Путник"/"50"/id как число);
    level_id            — разрешённый id уровня для wall.post donut_level_id;
    level_error         — текст ошибки разбора уровня (пусто, если всё ок);
    source              — откуда решение (meta / vk_cfg / legacy), для логов.
    """
    enabled: bool = False
    duration_sec: int = -1
    library_privacy_donut: bool = False
    level: Any = None
    level_id: Optional[int] = None
    level_error: str = ""
    source: str = ""

    @property
    def duration_label(self) -> str:
        return DONUT_DURATIONS.get(self.duration_sec, "?")

    def as_dict(self) -> dict:
        return {
            "enabled": self.enabled,
            "duration_sec": self.duration_sec,
            "duration_label": self.duration_label,
            "library_privacy_donut": self.library_privacy_donut,
            "level": self.level,
            "level_id": self.level_id,
            "level_error": self.level_error,
            "source": self.source,
        }


def resolve_level_id(level, vk_cfg: dict) -> tuple:
    """
    (level_id, error_msg) из метки уровня доната.

    Метка: int (id уровня как есть) или строка — сначала пробуем int, затем
    словарь vk_donation.levels (имя уровня -> id, заполняется пользователем
    из настроек сообщества, т.к. API список уровней не отдаёт). None -> (None, "").
    """
    if level is None:
        return None, ""
    if isinstance(level, bool):
        return None, "уровень доната: булево значение недопустимо (укажите имя уровня или id)"
    if isinstance(level, int):
        if level > 0:
            return level, ""
        return None, f"уровень доната: id должен быть > 0, получено {level}"
    raw = str(level).strip()
    if not raw:
        return None, ""
    try:
        num = int(raw)
    except ValueError:
        num = None
    if num is not None:
        if num > 0:
            return num, ""
        return None, f"уровень доната: id должен быть > 0, получено {raw}"
    levels = (vk_cfg or {}).get("vk_donation", {}).get("levels") or DEFAULT_LEVEL_ALIASES
    norm = {str(k).strip().lower(): v for k, v in levels.items()}
    if raw.lower() in norm:
        try:
            return int(norm[raw.lower()]), ""
        except (TypeError, ValueError):
            return None, f"уровень доната: в vk_donation.levels для {raw!r} невалидный id"
    known = ", ".join(sorted(norm)) or "пусто"
    return None, (f"уровень доната {raw!r}: нет соответствия в vk_donation.levels "
                  f"(известные: {known}). API список уровней не отдаёт — добавьте "
                  f"имя уровня и его id в configs/profiles.json -> vk.vk_donation.levels")


def _build_policy(duration: int, library: bool, level_raw, source: str,
                  level_id_raw, vk_cfg: dict) -> DonationPolicy:
    """Политика «донат включён»: таймер + уровень (+ его разрешение)."""
    level_id, level_error = resolve_level_id(level_id_raw, vk_cfg)
    if level_id is None and level_raw is not None:
        lvl_id, lvl_err = resolve_level_id(level_raw, vk_cfg)
        level_id, level_error = lvl_id, lvl_err
    return DonationPolicy(enabled=True, duration_sec=duration, library_privacy_donut=library,
                          level=level_raw, level_id=level_id, level_error=level_error, source=source)


def _policy_from_explicit(raw: Any, library_default: bool, source: str,
                          vk_cfg: dict) -> DonationPolicy:
    """Собрать политику из явной метки (bool/str/int/dict в meta['donation'])."""
    if isinstance(raw, dict):
        dur_raw = raw.get("duration", raw.get("donut_paid_duration", -1))
        duration = normalize_duration(dur_raw)
        library = bool(raw.get("library_privacy", raw.get("library_privacy_donut", library_default)))
        level_raw = raw.get("level", raw.get("donut_level", raw.get("уровень")))
        # Пустая строка уровня = «не указан» (метка из таблицы без уровня).
        if isinstance(level_raw, str) and not level_raw.strip():
            level_raw = None
        return _build_policy(duration, library, level_raw, source,
                             raw.get("level_id", raw.get("donut_level_id")), vk_cfg)
    duration = normalize_duration(raw)
    if duration == 0:
        return DonationPolicy(enabled=False, duration_sec=0,
                              library_privacy_donut=False, source=source)
    return _build_policy(duration, library_default, None, source, None, vk_cfg)


def resolve_donation_policy(meta: dict, vk_cfg: dict) -> DonationPolicy:
    """
    ЕДИНАЯ ТОЧКА решения «донат или нет» для одной публикации — hook для
    будущей логики (какое видео только для донатов, какое откроется для всех).

    Приоритет (от высшего к низшему):
      1. meta["donation"] — явная метка задачи: True/False, "3d"/"донат"/-1,
         или dict {"duration": "3d", "library_privacy": true};
      2. meta["donut_paid_duration"] — прямое значение таймера (обратная
         совместимость с ранними версиями меты);
      3. vk_cfg["donut_paid_duration"] — legacy-ключ прямо в vk-секции профиля;
      4. vk_cfg["vk_donation"]: enabled + apply_to_all + default_duration —
         дефолт конфига (срабатывает только при enabled=true И apply_to_all=true,
         чтобы донат не включился сам по себе у всех видео).

    Явные метки (1–3) учитываются всегда (это осознанное действие);
    при выключенном vk_donation.enabled в лог пишется предупреждение.
    Ничего не найдено → политика выключена (обычная публикация).
    """
    meta = meta or {}
    vk_cfg = vk_cfg or {}
    donation_cfg = vk_cfg.get("vk_donation") or {}
    feature_on = bool(donation_cfg.get("enabled", False))
    library_default = bool(donation_cfg.get("library_privacy_donut", False))

    # 1. Явная метка в метах задачи
    if "donation" in meta and meta["donation"] is not None:
        policy = _policy_from_explicit(meta["donation"], library_default, "meta.donation", vk_cfg)
        if policy.enabled and not feature_on:
            logger.warning("VK donation: явная метка задачи учтена, но vk_donation.enabled=false "
                           "в профиле (источник: %s)", policy.source)
        return policy

    # 2. Прямой таймер в метах задачи (legacy-поле меты)
    if meta.get("donut_paid_duration") is not None:
        duration = normalize_duration(meta["donut_paid_duration"])
        if duration != 0:
            return _build_policy(duration, library_default,
                                 meta.get("donation_level", meta.get("donut_level")),
                                 "meta.donut_paid_duration",
                                 meta.get("donut_level_id"), vk_cfg)
        return DonationPolicy(source="meta.donut_paid_duration=0")

    # 3. Legacy-ключ прямо в vk-секции
    if vk_cfg.get("donut_paid_duration") is not None:
        duration = normalize_duration(vk_cfg["donut_paid_duration"])
        if duration != 0:
            return _build_policy(duration, library_default,
                                 vk_cfg.get("donation_level", donation_cfg.get("level")),
                                 "vk_cfg.donut_paid_duration",
                                 vk_cfg.get("donut_level_id", donation_cfg.get("level_id")), vk_cfg)
        return DonationPolicy(source="vk_cfg.donut_paid_duration=0")

    # 4. Дефолт конфига — только при enabled + apply_to_all
    if feature_on and bool(donation_cfg.get("apply_to_all", False)):
        duration = normalize_duration(donation_cfg.get("default_duration", "3d"))
        if duration != 0:
            return _build_policy(duration, library_default,
                                 donation_cfg.get("level", donation_cfg.get("default_level")),
                                 "vk_donation.default_duration",
                                 donation_cfg.get("level_id", donation_cfg.get("default_level_id")), vk_cfg)
        return DonationPolicy(source="vk_donation.default_duration=0")

    # БУДУЩАЯ ЛОГИКА (пропишется позже): правила вида
    #   vk_donation.rules = [{"match": "...", "duration": "...", "library_privacy": ...}]
    # или эвристики по имени/типу видео — добавляются здесь.

    return DonationPolicy(source="no_mark")