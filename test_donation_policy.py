"""Офлайн-тест vk_donation: нормализация таймеров и resolve_donation_policy. Без сети."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))

from uploaders.vk_donation import (
    DonationPolicyError, normalize_duration, resolve_donation_policy, DONUT_DURATIONS,
)

failures = []

def check(name, cond):
    if cond:
        print(f"  OK  {name}")
    else:
        failures.append(name)
        print(f"  FAIL {name}")

print("== normalize_duration ==")
check("-1 -> -1", normalize_duration(-1) == -1)
check("86400 -> 86400", normalize_duration(86400) == 86400)
check("604800 -> 604800", normalize_duration(604800) == 604800)
check("'3d' -> 259200", normalize_duration("3d") == 259200)
check("'3 Дня' -> 259200", normalize_duration("3 дня") == 259200)
check("'донат' -> -1", normalize_duration("донат") == -1)
check("'только для донатов' -> -1", normalize_duration("только для донатов") == -1)
check("'-1' -> -1", normalize_duration("-1") == -1)
check("'259200' -> 259200", normalize_duration("259200") == 259200)
check("True -> -1", normalize_duration(True) == -1)
check("False -> 0", normalize_duration(False) == 0)
check("'none' -> 0", normalize_duration("none") == 0)
check("0 -> 0", normalize_duration(0) == 0)
try:
    normalize_duration(123456)
    check("123456 -> error", False)
except DonationPolicyError:
    check("123456 -> error", True)
try:
    normalize_duration("кашу сюсю")
    check("мусор -> error", False)
except DonationPolicyError:
    check("мусор -> error", True)

print("== resolve_donation_policy ==")
cfg_off = {"vk_donation": {"enabled": True, "apply_to_all": False, "default_duration": "3d"}}
cfg_on_all = {"vk_donation": {"enabled": True, "apply_to_all": True, "default_duration": "2d"}}
cfg_disabled = {"vk_donation": {"enabled": False}}
empty = {}

p = resolve_donation_policy({}, cfg_off)
check("нет метки + apply_to_all=false -> выкл", not p.enabled)
p = resolve_donation_policy({}, cfg_disabled)
check("нет метки + enabled=false -> выкл", not p.enabled)
p = resolve_donation_policy({}, empty)
check("нет метки + пустой конфиг -> выкл", not p.enabled)
p = resolve_donation_policy({}, cfg_on_all)
check("apply_to_all=true -> 2d", p.enabled and p.duration_sec == 172800 and p.source == "vk_donation.default_duration")

p = resolve_donation_policy({"donation": True}, cfg_off)
check("meta donation=True -> донат -1 (конфиг-дефолт не подмешан)",
      p.enabled and p.duration_sec == -1 and p.source == "meta.donation")
p = resolve_donation_policy({"donation": "3d"}, cfg_off)
check("meta donation='3d' -> 259200", p.enabled and p.duration_sec == 259200)
p = resolve_donation_policy({"donation": {"duration": "7d", "library_privacy": True}}, cfg_off)
check("meta dict -> 604800 + library_privacy",
      p.enabled and p.duration_sec == 604800 and p.library_privacy_donut)
p = resolve_donation_policy({"donation": False}, cfg_on_all)
check("meta donation=False перебивает apply_to_all", not p.enabled)
p = resolve_donation_policy({"donut_paid_duration": 86400}, cfg_off)
check("meta donut_paid_duration=86400 -> 1d", p.enabled and p.duration_sec == 86400)
p = resolve_donation_policy({}, {"donut_paid_duration": "5d"})
check("legacy vk_cfg donut_paid_duration='5d' -> 432000", p.enabled and p.duration_sec == 432000)
try:
    resolve_donation_policy({"donation": "9d"}, cfg_off)
    check("недопустимый таймер -> DonationPolicyError", False)
except DonationPolicyError:
    check("недопустимый таймер -> DonationPolicyError", True)

print("== profiles.json ==")
import json
prof = json.loads(open("configs/profiles.json", encoding="utf-8").read())
vk = prof["profiles"]["my_profile"]["platforms"]["vk"]
check("vk_donation в profiles.json", vk.get("vk_donation", {}).get("enabled") is True)
check("apply_to_all=false", vk["vk_donation"]["apply_to_all"] is False)
p = resolve_donation_policy({}, vk)
check("реальный конфиг: без метки -> выкл", not p.enabled)

print()
if failures:
    print(f"ПРОВАЛЕНО: {len(failures)}: {failures}")
    sys.exit(1)
print("ВСЕ ТЕСТЫ ПРОЙДЕНЫ")