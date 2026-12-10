"""Smart upload scheduler per profile based on audience analytics.
Supports profile-level schedule blocks (short/long) with daily targets,
active hours, min gap and jitter. Falls back to legacy per-platform
publish_slots when the schedule block is absent.
"""
import json
import random
from datetime import datetime, timedelta
from pathlib import Path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROFILES_PATH = PROJECT_ROOT / "configs" / "profiles.json"
DEFAULTS = {
    "short": {
        "daily_target": 3,
        "active_hours": ["09:00", "23:00"],
        "min_gap_minutes": 120,
        "jitter_min": 10,
        "jitter_max": 30,
    },
    "long": {
        "daily_target": 1,
        "active_hours": ["10:00", "22:00"],
        "min_gap_minutes": 360,
        "jitter_min": 15,
        "jitter_max": 30,
    },
}
def _get_profile(profile_id: str):
    try:
        with open(PROFILES_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        profs = data.get("profiles", {})
        if isinstance(profs, list):
            for p in profs:
                if p.get("id") == profile_id:
                    return p
            return None
        return profs.get(profile_id)
    except Exception as e:
        print("[scheduler] profiles.json read failed: %s" % e)
        return None
def _get_content_config(profile_id: str, content_type: str) -> dict:
    """Merge built-in defaults with profile schedule.<content_type> block."""
    cfg = dict(DEFAULTS.get(content_type, DEFAULTS["long"]))
    profile = _get_profile(profile_id) or {}
    sched = profile.get("schedule") or {}
    block = sched.get(content_type) or {}
    if isinstance(block, dict):
        for key in ("daily_target", "active_hours", "min_gap_minutes", "jitter_min", "jitter_max", "default_hours"):
            if key in block:
                cfg[key] = block[key]
    cfg["schedule_mode"] = sched.get("schedule_mode", profile.get("schedule_mode", "slots"))
    return cfg
def load_profile_schedule(profile_id: str) -> dict:
    """Load schedule config for profile from profiles.json (legacy shape)."""
    profile = _get_profile(profile_id) or {}
    if isinstance(profile.get("schedule"), dict) and profile["schedule"]:
        return {
            "timezone": profile.get("timezone", "Europe/Minsk"),
            "time_slots": (profile["schedule"].get("short") or {}).get("active_hours", ["09:00", "14:00", "19:00"]),
            "jitter_minutes": (profile["schedule"].get("short") or {}).get("jitter_max", 30),
            "mode": profile["schedule"].get("schedule_mode", profile.get("schedule_mode", "slots")),
        }
    for plat_name, plat_cfg in (profile.get("platforms") or {}).items():
        if plat_cfg.get("enabled"):
            return {
                "timezone": profile.get("timezone", "Europe/Minsk"),
                "time_slots": plat_cfg.get("publish_slots", []),
                "jitter_minutes": plat_cfg.get("jitter_max", 30),
            }
    return {"timezone": "Europe/Minsk", "time_slots": ["09:00", "14:00", "19:00"], "jitter_minutes": 30}
def _hours_in_range(active_hours: list) -> list:
    """Expand active_hours window [start, end] into a list of hour ints."""
    try:
        sh, sm = map(int, (active_hours[0] or "09:00").split(":"))
        eh, em = map(int, (active_hours[1] or "23:00").split(":"))
    except Exception:
        return list(range(9, 23))
    start, end = sh * 60 + sm, eh * 60 + em
    if end <= start:
        end += 24 * 60
    hours = []
    t = start
    while t <= end:
        hours.append((t // 60) % 24)
        t += 60
    return hours
def _deterministic_jitter(profile_id: str, day_key: str, hour: int, jmin: int, jmax: int) -> int:
    rng = random.Random("%s:%s:%d" % (profile_id, day_key, hour))
    return rng.randint(jmin, max(jmin, jmax))
def build_daily_schedule(profile_id: str, count: int, content_type: str = "short") -> list:
    """
    Pick N publish slots for today: highest-weight hours from analytics
    hour_scores (uniform across active_hours on cold start), enforcing
    min_gap_minutes between slots and adding deterministic per-day jitter.
    Returns list of {hour, slot: datetime, weight, content_type} sorted by time.
    """
    cfg = _get_content_config(profile_id, content_type)
    try:
        from scheduler.analytics_tracker import get_hour_scores
        scores = get_hour_scores(profile_id, content_type)
    except Exception:
        scores = {}
    now = datetime.now()
    day_key = now.strftime("%Y%m%d")
    jmin = int(cfg.get("jitter_min", 10))
    jmax = int(cfg.get("jitter_max", 30))
    gap = int(cfg.get("min_gap_minutes", 120))
    hours = _hours_in_range(cfg.get("active_hours", ["09:00", "23:00"]))
    if not hours:
        return []
    weighted = [(h, float(scores.get(h, 0.5))) for h in hours]
    weighted.sort(key=lambda x: (-x[1], x[0]))
    picked = []
    for h, w in weighted:
        if len(picked) >= int(count):
            break
        if all(abs(h - p[0]) * 60 >= gap for p in picked):
            picked.append((h, w))
    if len(picked) < int(count):
        for h, w in weighted:
            if len(picked) >= int(count):
                break
            if h not in [p[0] for p in picked]:
                picked.append((h, w))
    picked.sort(key=lambda x: x[0])
    result = []
    for h, w in picked:
        base = now.replace(hour=h, minute=0, second=0, microsecond=0)
        jitter = _deterministic_jitter(profile_id, day_key, h, jmin, jmax)
        result.append({
            "hour": h,
            "slot": base + timedelta(minutes=jitter),
            "weight": w,
            "content_type": content_type,
        })
    return result
def get_optimal_slot(profile_id: str, analytics_data: dict = None, content_type: str = "short") -> datetime:
    """Return next optimal upload time for profile."""
    cfg = _get_content_config(profile_id, content_type)
    now = datetime.now()
    if cfg.get("schedule_mode") == "immediate":
        return now
    slots = build_daily_schedule(profile_id, cfg.get("daily_target", 3), content_type)
    future = [s["slot"] for s in slots if s["slot"] > now]
    if future:
        return min(future)
    if slots:
        return slots[0]["slot"] + timedelta(days=1)
    sched = load_profile_schedule(profile_id)
    slots_raw = sched.get("time_slots", ["09:00", "14:00", "19:00"])
    jitter_min = sched.get("jitter_minutes", 30)
    parsed = []
    for slot_str in slots_raw:
        try:
            h, m = map(int, slot_str.split(":"))
            candidate = now.replace(hour=h, minute=m, second=0, microsecond=0)
            if candidate <= now:
                candidate += timedelta(days=1)
            parsed.append(candidate)
        except Exception:
            pass
    if not parsed:
        return now + timedelta(hours=2)
    return min(parsed) + timedelta(seconds=random.randint(0, jitter_min * 60))
def should_upload_now(profile_id: str, analytics_data: dict = None, content_type: str = "short") -> bool:
    """True if current time is inside a publish window for this profile."""
    cfg = _get_content_config(profile_id, content_type)
    now = datetime.now()
    if cfg.get("schedule_mode") == "immediate":
        return True
    slots = build_daily_schedule(profile_id, cfg.get("daily_target", 3), content_type)
    if slots:
        jmax = int(cfg.get("jitter_max", 30))
        for s in slots:
            window_start = s["slot"] - timedelta(minutes=jmax)
            window_end = s["slot"] + timedelta(minutes=jmax * 2)
            if window_start <= now <= window_end:
                return True
        return False
    sched = load_profile_schedule(profile_id)
    slots_raw = sched.get("time_slots", ["09:00", "14:00", "19:00"])
    jitter_min = sched.get("jitter_minutes", 30)
    for slot_str in slots_raw:
        try:
            h, m = map(int, slot_str.split(":"))
            slot_dt = now.replace(hour=h, minute=m, second=0)
            window_start = slot_dt - timedelta(minutes=jitter_min)
            window_end = slot_dt + timedelta(minutes=jitter_min * 2)
            if window_start <= now <= window_end:
                return True
        except Exception:
            pass
    return False
def build_schedule(profile_id: str, task_count: int, analytics_data: dict = None) -> list:
    """Build upload schedule for multiple tasks (legacy 3-hour spacing)."""
    schedule = []
    base_time = get_optimal_slot(profile_id, analytics_data)
    for i in range(task_count):
        slot_time = base_time + timedelta(hours=i * 3)
        jitter_seconds = random.randint(0, 900)
        final_time = slot_time + timedelta(seconds=jitter_seconds)
        schedule.append({
            "task_index": i,
            "scheduled_at": final_time.strftime("%Y-%m-%d %H:%M:%S"),
            "profile_id": profile_id,
        })
    return schedule
