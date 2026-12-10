"""
Analytics tracker — hybrid activity signals per profile.
Sources:
  1) local telemetry: uploads from upload_history.db + view counters fetched
     from platform APIs where available (YouTube videos.list, VK video.get);
  2) cold-start fallback: default hour weight profiles from the profile
     config (schedule.<short|long>.default_hours) or built-in defaults.
All API errors are swallowed: analytics must never break the upload cycle.
"""
import json
import re
from datetime import datetime
from pathlib import Path
import requests
PROJECT_ROOT = Path(__file__).resolve().parent.parent
STORAGE_DIR = PROJECT_ROOT / "storage"
PROFILES_PATH = PROJECT_ROOT / "configs" / "profiles.json"
CUTTERSTUDIO_PROXIES = PROJECT_ROOT.parent / "01_CutterStudio" / "configs" / "proxies.json"
ANALYTICS_CACHE = {}
DEFAULT_SHORT_HOURS = {9: 0.5, 10: 0.7, 11: 0.8, 12: 0.9, 13: 0.8, 14: 0.7, 15: 0.6, 16: 0.6, 17: 0.7, 18: 0.9, 19: 1.0, 20: 0.9, 21: 0.8, 22: 0.6}
DEFAULT_LONG_HOURS = {10: 0.6, 12: 0.5, 14: 0.7, 17: 0.8, 18: 0.9, 19: 1.0, 20: 0.9, 21: 0.8}
SHORT_PLATFORMS = {"tiktok", "x", "vk_clips"}
HISTORY_LIMIT = 200
STRICT_PROXY_PLATFORMS = {"youtube", "tiktok", "x"}
def _cache_file(profile_id):
    return STORAGE_DIR / ("analytics_%s.json" % profile_id)
def load_analytics(profile_id: str) -> dict:
    """Load cached analytics for a profile (24h TTL)."""
    if profile_id in ANALYTICS_CACHE:
        return ANALYTICS_CACHE[profile_id]
    cache_file = _cache_file(profile_id)
    try:
        with open(cache_file, "r", encoding="utf-8") as f:
            data = json.load(f)
            if data.get("last_updated"):
                updated = datetime.fromisoformat(data["last_updated"])
                age_hours = (datetime.now() - updated).total_seconds() / 3600
                if age_hours < 24:
                    data.setdefault("hour_scores", {"short": {}, "long": {}})
                    data.setdefault("telemetry", {})
                    data.setdefault("samples", 0)
                    ANALYTICS_CACHE[profile_id] = data
                    return data
    except Exception:
        pass
    default = {
        "profile_id": profile_id,
        "best_slot": None,
        "peak_hours": [10, 14, 19],
        "avg_views_per_hour": {},
        "hour_scores": {"short": {}, "long": {}},
        "telemetry": {},
        "samples": 0,
        "last_updated": datetime.now().isoformat(),
    }
    ANALYTICS_CACHE[profile_id] = default
    return default
def save_analytics(profile_id: str, data: dict):
    """Save analytics data to cache file."""
    data["last_updated"] = datetime.now().isoformat()
    try:
        STORAGE_DIR.mkdir(parents=True, exist_ok=True)
        with open(_cache_file(profile_id), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        ANALYTICS_CACHE[profile_id] = data
    except Exception as e:
        print("[analytics] save failed: %s" % e)
def _load_profile(profile_id: str):
    """Load a single profile dict from configs/profiles.json (list or dict format)."""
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
        print("[analytics] profiles.json read failed: %s" % e)
        return None
def _find_proxy_url(proxy_id: str):
    """Resolve proxy URL by id from 01_CutterStudio/configs/proxies.json."""
    try:
        with open(CUTTERSTUDIO_PROXIES, "r", encoding="utf-8") as f:
            data = json.load(f)
        for p in data.get("proxies", []):
            if p.get("id") == proxy_id and p.get("enabled", True):
                return p.get("url", "")
    except Exception:
        pass
    return None
def _profile_session(profile: dict, platform: str):
    """
    Isolated requests session for a profile.
    VK / Telegram: direct (trust_env=False) unless profile explicitly opts in.
    YouTube / TikTok / X: strict profile proxy; returns None if proxy missing
    so the caller skips the fetch instead of leaking traffic.
    """
    session = requests.Session()
    session.trust_env = False
    plat_cfg = (profile.get("platforms") or {}).get(platform, {}) or {}
    if platform == "vk":
        use_proxy = bool(plat_cfg.get("vk_use_proxy", plat_cfg.get("use_proxy", False)))
    elif platform == "telegram":
        use_proxy = bool(plat_cfg.get("use_proxy", False))
    else:
        use_proxy = True
    if not use_proxy:
        session.proxies = {"http": None, "https": None}
        return session
    proxy_url = _find_proxy_url(profile.get("proxy_id", ""))
    if not proxy_url:
        if platform in STRICT_PROXY_PLATFORMS:
            print("[analytics] strict proxy missing for %s/%s (skip fetch)"
                  % (profile.get("id", "?"), platform))
            return None
        session.proxies = {"http": None, "https": None}
        return session
    session.proxies = {"http": proxy_url, "https": proxy_url}
    return session
def _first_vk_token(plat_cfg: dict):
    for key in ("vk_tokens", "tokens"):
        val = plat_cfg.get(key)
        if isinstance(val, list):
            for t in val:
                t = str(t or "")
                if t and not t.startswith(("TG_", "VK_API_TOKEN")):
                    return t
    val = plat_cfg.get("vk_access_token")
    return str(val) if val else None
def _hour_from_iso(iso_str):
    try:
        dt = datetime.fromisoformat(str(iso_str).replace("Z", "+00:00"))
        return dt.astimezone().hour
    except Exception:
        return None
def _is_short(filename: str, platform: str) -> bool:
    if platform in SHORT_PLATFORMS:
        return True
    name = (filename or "").lower()
    return any(tag in name for tag in ("short", "clip", "teaser", "vert"))
def _parse_vk_video_id(url: str):
    m = re.search(r"video-(\d+)-(\d+)", url or "")
    if m:
        return "-%s-%s" % (m.group(1), m.group(2))
    m = re.search(r"/clip/(\d+)", url or "")
    if m:
        return "-%s" % m.group(1)
    m = re.search(r"/video/(\d+)/(\d+)", url or "")
    if m:
        return "-%s-%s" % (m.group(1), m.group(2))
    return None
def _fetch_youtube_stats(profile: dict, video_ids: list) -> dict:
    """Fetch view counts via YouTube Data API v3 through the profile proxy."""
    if not video_ids:
        return {}
    profile_id = profile.get("id", "")
    plat_cfg = (profile.get("platforms") or {}).get("youtube", {}) or {}
    token_file = plat_cfg.get("token_file") or "token_yt.json"
    token_path = PROJECT_ROOT / "profiles" / profile_id / token_file
    if not token_path.exists():
        return {}
    try:
        from google.oauth2.credentials import Credentials
        creds = Credentials.from_authorized_user_file(str(token_path))
    except Exception as e:
        print("[analytics] YT token load failed: %s" % e)
        return {}
    session = _profile_session(profile, "youtube")
    if session is None:
        return {}
    try:
        ids = ",".join(video_ids[:50])
        r = session.get(
            "https://www.youtube.com/youtube/v3/videos",
            params={"part": "statistics", "id": ids},
            headers={"Authorization": "Bearer %s" % creds.token},
            timeout=15,
        )
        if r.status_code != 200:
            print("[analytics] YT videos.list HTTP %s" % r.status_code)
            return {}
        out = {}
        for item in r.json().get("items", []):
            vid = item.get("id", "")
            out[vid] = int(item.get("statistics", {}).get("viewCount", 0))
        return out
    except Exception as e:
        print("[analytics] YT fetch failed: %s" % e)
        return {}
def _fetch_vk_stats(profile: dict, video_ids: list) -> dict:
    """Fetch view counts via VK video.get (direct or profile proxy per config)."""
    if not video_ids:
        return {}
    plat_cfg = (profile.get("platforms") or {}).get("vk", {}) or {}
    token = _first_vk_token(plat_cfg)
    if not token:
        return {}
    session = _profile_session(profile, "vk")
    if session is None:
        return {}
    try:
        r = session.get(
            "https://api.vk.com/method/video.get",
            params={"videos": ",".join(video_ids[:100]), "fields": "views",
                    "access_token": token, "v": "5.199"},
            timeout=15,
        )
        data = r.json()
        if data.get("error"):
            print("[analytics] VK video.get error: %s" % data["error"].get("error_msg"))
            return {}
        out = {}
        for item in data.get("response", {}).get("items", []):
            out[str(item.get("id"))] = int(item.get("views", 0))
        return out
    except Exception as e:
        print("[analytics] VK fetch failed: %s" % e)
        return {}
def _recompute_hour_scores(profile_id: str, analytics: dict):
    """Recompute hour_scores (per short/long) from telemetry with smoothing."""
    telemetry = analytics.get("telemetry", {})
    buckets = {"short": {}, "long": {}}
    for rec in telemetry.values():
        hour = rec.get("hour")
        views = rec.get("views")
        if hour is None or views is None:
            continue
        ct = rec.get("type", "long")
        if ct not in buckets:
            ct = "long"
        buckets[ct].setdefault(hour, []).append(views)
    scores = analytics.setdefault("hour_scores", {})
    for ct in ("short", "long"):
        raw = buckets.get(ct, {})
        if not raw:
            continue
        avg = {h: sum(v) / len(v) for h, v in raw.items()}
        top = max(avg.values())
        new = {h: round(v / top, 3) for h, v in avg.items() if top > 0}
        old = scores.get(ct, {}) or {}
        merged = dict(old)
        for h, w in new.items():
            merged[h] = round(0.7 * w + 0.3 * old.get(h, w), 3)
        scores[ct] = merged
        best = max(merged.keys(), key=lambda h: merged[h])
        analytics["best_slot"] = "%02d:00" % best
        analytics["peak_hours"] = sorted(merged.keys(), key=lambda h: -merged[h])[:3]
        analytics["avg_views_per_hour"] = {str(h): int(v) for h, v in avg.items()}
def get_hour_scores(profile_id: str, content_type: str = "short") -> dict:
    """
    Hour -> weight (0..1) map.
    Real telemetry if available, otherwise config defaults
    (schedule.<content_type>.default_hours) or built-in defaults.
    """
    analytics = load_analytics(profile_id)
    hs = (analytics.get("hour_scores") or {}).get(content_type) or {}
    if hs:
        return {int(k): float(v) for k, v in hs.items()}
    profile = _load_profile(profile_id) or {}
    sched = (profile.get("schedule") or {}).get(content_type) or {}
    defaults = sched.get("default_hours")
    if isinstance(defaults, dict) and defaults:
        try:
            return {int(k): float(v) for k, v in defaults.items()}
        except Exception:
            pass
    return dict(DEFAULT_SHORT_HOURS if content_type == "short" else DEFAULT_LONG_HOURS)
def update_from_youtube(profile_id: str, video_data: list):
    """Update analytics from a pre-fetched YouTube API response (list of items)."""
    try:
        analytics = load_analytics(profile_id)
        telemetry = analytics.setdefault("telemetry", {})
        for item in video_data:
            published_at = item.get("publishedAt", "")
            if not published_at:
                continue
            try:
                views = int(item.get("viewCount", item.get("statistics", {}).get("viewCount", 0)))
            except (TypeError, ValueError):
                views = 0
            pub_dt = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
            vid = item.get("id", "")
            if vid:
                telemetry["yt_%s" % vid] = {
                    "hour": pub_dt.astimezone().hour, "type": "long", "views": views,
                }
        analytics["samples"] = len(telemetry)
        _recompute_hour_scores(profile_id, analytics)
        save_analytics(profile_id, analytics)
    except Exception as e:
        print("[analytics] YouTube update failed: %s" % e)
def collect_metrics_background(profile_id: str, profile_cfg: dict = None) -> bool:
    """
    Refresh metrics for a profile: read published uploads from history_db,
    poll platform APIs for view counters (proxy-isolated), recompute
    hour_scores. Never raises; returns True on success.
    """
    try:
        profile = profile_cfg or _load_profile(profile_id)
        if not profile:
            print("[analytics] profile not found: %s" % profile_id)
            return False
        analytics = load_analytics(profile_id)
        telemetry = analytics.setdefault("telemetry", {})
        try:
            from storage.history_db import HistoryDB
            db = HistoryDB()
            uploads = db.get_uploads_for_profile(profile_id, limit=HISTORY_LIMIT)
            db.close()
        except Exception as e:
            print("[analytics] history_db read failed: %s" % e)
            uploads = []
        yt_ids, vk_ids = [], []
        for u in uploads:
            status = str(u.get("status", "")).lower()
            if status in ("failed", "error", "pending"):
                continue
            url = u.get("url") or ""
            hour = _hour_from_iso(u.get("uploaded_at"))
            ct = "short" if _is_short(u.get("filename", ""), u.get("platform", "")) else "long"
            if u.get("platform") == "youtube" and "/watch?v=" in url:
                vid = url.split("/watch?v=")[1].split("&")[0]
                if vid:
                    yt_ids.append(vid)
                    rec = telemetry.get("yt_%s" % vid) or {}
                    rec.update({"hour": hour if hour is not None else rec.get("hour"),
                                "type": ct, "views": rec.get("views", 0)})
                    telemetry["yt_%s" % vid] = rec
            elif u.get("platform") == "vk" and url:
                vid = _parse_vk_video_id(url)
                if vid:
                    vk_ids.append(vid)
                    rec = telemetry.get("vk_%s" % vid) or {}
                    rec.update({"hour": hour if hour is not None else rec.get("hour"),
                                "type": ct, "views": rec.get("views", 0)})
                    telemetry["vk_%s" % vid] = rec
        for vid, views in _fetch_youtube_stats(profile, yt_ids).items():
            if "yt_%s" % vid in telemetry:
                telemetry["yt_%s" % vid]["views"] = views
        for vid, views in _fetch_vk_stats(profile, vk_ids).items():
            if "vk_%s" % vid in telemetry:
                telemetry["vk_%s" % vid]["views"] = views
        analytics["samples"] = len(telemetry)
        _recompute_hour_scores(profile_id, analytics)
        save_analytics(profile_id, analytics)
        return True
    except Exception as e:
        print("[analytics] collect failed for %s: %s" % (profile_id, e))
        return False
def refresh_profile_signals(profile_id: str) -> bool:
    """Daemon entry point: refresh signals if cache is stale (safe, non-fatal)."""
    if not should_refresh_analytics(profile_id):
        return False
    return collect_metrics_background(profile_id)
def get_best_time_slot(profile_id: str) -> dict:
    """Return optimal upload time info based on analytics."""
    data = load_analytics(profile_id)
    return {
        "best_slot": data.get("best_slot"),
        "peak_hours": data.get("peak_hours", []),
        "last_updated": data.get("last_updated"),
    }
def should_refresh_analytics(profile_id: str, hours=24) -> bool:
    """Check if analytics cache needs refreshing."""
    try:
        data = load_analytics(profile_id)
        updated = datetime.fromisoformat(data["last_updated"])
        age_hours = (datetime.now() - updated).total_seconds() / 3600
        return age_hours > hours
    except Exception:
        return True
