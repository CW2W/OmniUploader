"""
uploaders/youtube_uploader.py
Спринт 3 — OmniUploader

Загрузчик YouTube Data API v3.
OAuth2 токен на каждый профиль (token_yt_<name>.json).
Resumable upload (чанки 10 МБ), thumbnails().set, publishAt.
Весь трафик СТРОГО через прокси (proxy_router).
Если API отвечает ошибкой авторизации (401/403/invalid token) или лимитом
загрузок (uploadLimitExceeded / dailyUploadsExceeded) — browser-фолбэк
uploaders/youtube_browser.py: headed-окно Playwright с ручным входом (как
run_uploader cmd_auth и vk_channel_login.py). Сессия живёт в
profiles/<id>/browser_data_youtube/, токен в token_yt_<name>.json.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Optional

from .base_uploader import BaseUploader, UploadResult, UploadError


from utils.youtube_token import authorized_http as _authorized_http, load_credentials as _load_credentials, ensure_fresh_token as _ensure_fresh_token

logger = logging.getLogger(__name__)

CHUNK_SIZE = 10 * 1024 * 1024  # 10 МБ
YOUTUBE_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
]


class YouTubeUploader(BaseUploader):
    """
    Загрузчик YouTube (Data API v3).

    profile_config:
      youtube: {
        enabled: true,
        channel_id: "UC...",
        token_file: "token_yt_main.json",
        mode: "api",
        publish_slots: ["10:00", "18:00"],
        jitter_min: 15,
        jitter_max: 30
      }
    """

    PLATFORM = "youtube"
    API_BASE = "https://www.googleapis.com/youtube/v3"
    MAX_FILE_SIZE_MB = 256
    MAX_DURATION_SEC = 12 * 3600  # 12 часов (лимит YT)
    PROXY_STRICT = True  # весь трафик строго через прокси

    # Текущий профиль (ставится в upload_file) — нужен для
    # _refresh_token, который вызывается без profile_config.
    _profile_config: Optional[dict] = None

    # ------------------------------------------------------------------
    # validate_auth
    # ------------------------------------------------------------------
    def validate_auth(self, profile_config: dict) -> bool:
        """OAuth2-токен ИЛИ браузерная сессия browser_data_youtube (browser-фолбэк)."""
        yt_cfg = self._get_platform_config(profile_config)
        token_file = yt_cfg.get("token_file", "token_yt.json")

        profile_name = profile_config.get("id", "default")
        token_path = (
            Path(__file__).resolve().parent.parent / "profiles" / profile_name / token_file
        )

        if not token_path.exists():
            # Нет токена — проверяем браузерную сессию (browser-фолбэк)
            bd = (Path(__file__).resolve().parent.parent
                  / "profiles" / profile_name / "browser_data_youtube")
            if bd.exists() and any(bd.rglob("*")):
                logger.info("YouTube: браузерная сессия есть (%s)", bd)
                return True
            logger.warning("YouTube: token file not found: %s", token_path)
            return False

        try:
            creds = _load_credentials(token_path)
            # Проверяем что токен не истёк
            token = creds.get("token", "")
            if not token:
                logger.warning("YouTube: empty token in %s", token_path)
                return False
            logger.info("YouTube: token found at %s", token_path)
            return True
        except Exception as e:
            logger.warning("YouTube: credential error: %s", e)
            return False

    # ------------------------------------------------------------------
    # upload_file
    # ------------------------------------------------------------------
    def upload_file(
        self,
        video_path: str | Path,
        meta: dict,
        profile_config: dict,
    ) -> UploadResult:
        """
        Загружает видео на YouTube через Data API v3.
        Resumable upload с чанками по 10 МБ.
        """
        start = time.monotonic()
        path = Path(video_path)
        self._check_file_size(path)
        self._profile_config = profile_config

        # Применяем стиль профиля к метаданным
        meta = self._apply_style(meta, profile_config)

        yt_cfg = self._get_platform_config(profile_config)
        profile_name = profile_config.get("id", "default")
        token_file = yt_cfg.get("token_file", "token_yt.json")
        token_path = (
            Path(__file__).resolve().parent.parent / "profiles" / profile_name / token_file
        )

        # Режим: api (по умолчанию) / browser / cdp / auto
        # auto: API → CDP → browser; cdp: только CDP; browser: только browser
        mode = (yt_cfg.get("mode") or "api").lower()

        if not token_path.exists():
            # Нет файла токена → fallback chain: CDP → browser
            return self._fallback_chain(
                path, meta, profile_config, start,
                reason=f"YouTube: файл токена не найден ({token_path})",
                mode=mode,
            )

        # Загружаем credentials
        creds = _load_credentials(token_path)
        token = creds.get("token", "")
        refresh_token = creds.get("refresh_token", "")
        client_id = creds.get("client_id", "")
        client_secret = creds.get("client_secret", "")

        # Обновляем токен если истёк
        token = _ensure_fresh_token(token, refresh_token, client_id, client_secret, token_path)
        if not token:
            return self._fallback_chain(
                path, meta, profile_config, start,
                reason="API токен не получен (refresh_token отсутствует или истёк)",
                mode=mode,
            )

        # Формируем body
        body = self._build_video_body(meta, yt_cfg)

        # Resumable upload: googleapiclient несовместим с прокси-редиректами
        # Google Upload (RedirectMissingLocation в google_auth_httplib2),
        # поэтому основной путь — raw resumable через requests (проксируется
        # через _get_session). googleapiclient остаётся как fallback без прокси.
        result = self._raw_resumable_upload(path, body, token, start,
                                            profile_config=profile_config)
        if result.success:
            return result
        # Ошибка авторизации/лимита → fallback chain: CDP → browser
        return self._handle_api_failure(result, path, meta, profile_config, start, mode=mode)

    # ------------------------------------------------------------------
    # Resumable upload
    # ------------------------------------------------------------------
    def _resumable_upload(
        self,
        path: Path,
        body: dict,
        token: str,
        start: float,
        profile_name: str,
    ) -> UploadResult:
        """Resumable upload через googleapiclient или raw HTTP."""
        try:
            from googleapiclient.discovery import build
            from googleapiclient.http import MediaFileUpload
            from google.oauth2.credentials import Credentials
        except ImportError:
            # Фолбэк: raw HTTP resumable upload
            return self._raw_resumable_upload(path, body, token, start)

        creds = Credentials(token)
        # build() не принимает одновременно credentials и http (googleapiclient>=2).
        # Прокси+авторизация объединяются в AuthorizedHttp(credentials, http=...)
        # и передаются как http (credentials=None) — так googleapiclient и сам делает.
        http = build_httplib2(proxy_router=self.proxy_router, profile_config=profile_config)
        if http is not None:
            service = build("youtube", "v3", http=_authorized_http(creds, http))
        else:
            service = build("youtube", "v3", credentials=creds)

        media = MediaFileUpload(
            str(path),
            mimetype="video/mp4",
            chunksize=CHUNK_SIZE,
            resumable=True,
        )

        request = service.videos().insert(
            part="snippet,status",
            body=body,
            media_body=media,
        )

        # Прогресс
        progress = {"done": 0, "total": path.stat().st_size}

        def progress_callback(response):
            status = response.get("status", "")
            if status == "in_progress":
                progress["done"] = response.get("resumableProgress", 0)
                pct = progress["done"] / max(progress["total"], 1) * 100
                logger.info("YouTube upload: %.1f%%", pct)

        response = request.execute(num_retries=3)
        elapsed = time.monotonic() - start
        video_id = response.get("id", "")

        logger.info("YouTube: uploaded %s → video_id=%s (%.1fs)", path.name, video_id, elapsed)

        # Загружаем обложку если есть
        thumb_path = path.with_suffix(".jpg")
        if thumb_path.exists() and video_id:
            self._set_thumbnail(service, video_id, thumb_path)

        url = f"https://www.youtube.com/watch?v={video_id}"
        return self._build_result(True, url=url, video_id=video_id, elapsed=elapsed, raw=response)

    def _raw_resumable_upload(
        self,
        path: Path,
        body: dict,
        token: str,
        start: float,
        profile_config: Optional[dict] = None,
    ) -> UploadResult:
        """Raw HTTP resumable upload (без googleapiclient)."""
        import requests

        # profile_config обязателен: без него роутер не привяжет прокси профиля
        # (ProxyRequiredError для strict-платформ).
        session = self._get_session("youtube", profile_config=profile_config)
        session.headers["Authorization"] = f"Bearer {token}"

        # Инициализация resumable upload
        init_url = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status"
        resp = session.post(
            init_url,
            json=body,
            headers={
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Length": str(path.stat().st_size),
                "X-Upload-Content-Type": "video/mp4",
            },
            timeout=30,
        )

        if resp.status_code != 200:
            # Полный текст ошибки (до 600 симв.) — в нём reason/limit-маркеры
            # (uploadLimitExceeded и т.п.), которые нужны для browser-фолбэка.
            return self._build_result(
                False, error=f"Init failed: {resp.status_code} {resp.text[:600]}")

        upload_url = resp.headers.get("Location", "")
        if not upload_url:
            return self._build_result(False, error="No Location header in init response")

        # Отправка чанками
        file_size = path.stat().st_size
        sent = 0
        with path.open("rb") as f:
            while sent < file_size:
                chunk = f.read(CHUNK_SIZE)
                end = sent + len(chunk) - 1
                resp = session.put(
                    upload_url,
                    data=chunk,
                    headers={"Content-Range": f"bytes {sent}-{end}/{file_size}"},
                    timeout=60,
                )
                if resp.status_code == 308:  # resume needed
                    continue
                if resp.status_code != 200:
                    return self._build_result(False, error=f"Chunk upload failed: {resp.status_code}")
                sent += len(chunk)
                logger.info("YouTube raw upload: %d/%d bytes", sent, file_size)

        elapsed = time.monotonic() - start
        result = resp.json()
        video_id = result.get("id", "")
        url = f"https://www.youtube.com/watch?v={video_id}"

        logger.info("YouTube raw: uploaded %s → %s (%.1fs)", path.name, video_id, elapsed)
        return self._build_result(True, url=url, video_id=video_id, elapsed=elapsed, raw=result)

    # ------------------------------------------------------------------
    # Browser-фолбэк (лимиты API / ошибка авторизации) — как в VK-каналах
    # ------------------------------------------------------------------
    _API_LIMIT_MARKERS = ("uploadlimitexceeded", "dailyuploadsexceeded", "quota")
    _API_AUTH_MARKERS = ("invalid credentials", "invalid_grant", "unauthorized",
                         "forbidden", "token expired", "access token")

    def _handle_api_failure(self, result, path, meta, profile_config, start, mode="auto"):
        """При ошибке авторизации/лимита YouTube API → fallback chain: CDP → browser."""
        err = (result.error or "").lower()
        if not any(m in err for m in self._API_LIMIT_MARKERS + self._API_AUTH_MARKERS):
            return result
        reason = (
            "YouTube API: лимит загрузок (uploadLimitExceeded/dailyUploadsExceeded) — "
            "канал новый/непроверенный" if any(m in err for m in self._API_LIMIT_MARKERS)
            else f"YouTube API: ошибка авторизации — {result.error[:120]}"
        )
        logger.warning("YouTube: %s → fallback chain (mode=%s)", reason, mode)
        return self._fallback_chain(path, meta, profile_config, start, reason=reason,
                                     mode=mode, api_error=result.error)

    # ------------------------------------------------------------------
    # Fallback chain: CDP → browser
    # ------------------------------------------------------------------
    def _fallback_chain(self, path, meta, profile_config, start, reason: str,
                        mode: str = "auto", api_error: str = "") -> UploadResult:
        """
        Цепочка фолбэков:
          mode=cdp     → только CDP
          mode=browser → только browser (Playwright)
          mode=auto    → CDP → browser (если CDP не сработал)
        """
        if mode == "browser":
            return self._browser_fallback(path, meta, profile_config, start,
                                          reason=reason, api_error=api_error)

        if mode == "cdp":
            res = self._cdp_fallback(path, meta, profile_config, start, reason=reason)
            if res.success:
                return res
            err = res.error or "CDP upload failed"
            if api_error:
                err = f"{err} (API: {api_error[:150]})"
            status = "needs_auth" if "вход" in err or "login" in err.lower() else "paused"
            return self._build_result(False, error=f"{status}: {err}")

        # auto: CDP → browser
        res = self._cdp_fallback(path, meta, profile_config, start, reason=reason)
        if res.success:
            return res
        # CDP не сработал → browser
        logger.info("YouTube: CDP не сработал → browser-фолбэк (Playwright)")
        return self._browser_fallback(path, meta, profile_config, start,
                                      reason=reason, api_error=api_error)

    def _cdp_fallback(self, path: Path, meta: dict, profile_config: dict,
                      start: float, reason: str = "") -> UploadResult:
        """
        CDP-фолбэк YouTube: запуск Chrome с CDP-портом, подключение через
        WebSocket, загрузка через YouTube Studio UI.
        Профиль браузера: profiles/<id>/cdp_data_youtube/.
        Прокси: через прокси профиля (если есть и жива).
        """
        from .youtube_cdp import upload_via_cdp, resolve_proxy_for_cdp

        profile_id = profile_config.get("id", "default")
        if reason:
            logger.info("YouTube CDP fallback: %s", reason)

        proxy = resolve_proxy_for_cdp(profile_id, self.proxy_router)

        # privacy из meta (по умолчанию private — безопасно)
        privacy = meta.get("privacy", "private")
        res = upload_via_cdp(
            profile_config=profile_config,
            video_path=path,
            meta=meta,
            proxy=proxy,
            privacy=privacy,
        )

        elapsed = time.monotonic() - start
        if res.get("ok"):
            logger.info("YouTube CDP: uploaded %s → %s (%.1fs)", path.name, res.get("url"), elapsed)
            return self._build_result(True, url=res.get("url", ""),
                                      video_id=res.get("video_id", ""),
                                      elapsed=elapsed, raw={"mode": "cdp"})
        err = res.get("detail") or "CDP upload failed"
        if api_error:
            err = f"{err} (API: {api_error[:150]})"
        return self._build_result(False, error=err, elapsed=elapsed, raw={"mode": "cdp"})

    def _browser_fallback(self, path, meta, profile_config, start, reason: str,
                          api_error: str = "") -> UploadResult:
        """
        Browser-режим YouTube: headed-окно Playwright, ручной вход один раз,
        дальше автозагрузка через UI studio.youtube.com. Сессия — в
        profiles/<id>/browser_data_youtube/.
        """
        from .youtube_browser import upload_via_browser

        # proxy_router: из app-роутера (если uploader создан без него)
        proxy_router = self.proxy_router
        if proxy_router is None:
            try:
                from bootstrap.app import get_app
                proxy_router = get_app().proxy_router
            except Exception:  # noqa: BLE001
                proxy_router = None

        res = upload_via_browser(
            profile_config,
            video_path=path,
            meta=meta,
            reason=reason,
            proxy_router=proxy_router,
        )
        if res["ok"]:
            elapsed = time.monotonic() - start
            logger.info("YouTube browser: загружено %s → %s", path.name, res.get("url"))
            return self._build_result(True, url=res.get("url", ""),
                                      video_id=res.get("video_id", ""),
                                      elapsed=elapsed, raw={"mode": "browser"})
        err = res.get("detail") or "browser upload failed"
        if api_error:
            err = f"{err} (API: {api_error[:150]})"
        status = "needs_auth" if "вход" in err or "login" in err.lower() else "paused"
        return self._build_result(False, error=f"{status}: {err}")

    # ------------------------------------------------------------------
    # Thumbnail
    # ------------------------------------------------------------------
    def _set_thumbnail(self, service, video_id: str, thumb_path: Path) -> None:
        """Загружает обложку через thumbnails().set."""
        try:
            from googleapiclient.http import MediaFileUpload
            media = MediaFileUpload(str(thumb_path), mimetype="image/jpeg")
            service.thumbnails().set(videoId=video_id, media_body=media).execute()
            logger.info("YouTube: thumbnail set for %s", video_id)
        except Exception as e:
            logger.warning("YouTube: thumbnail upload failed: %s", e)

    # ------------------------------------------------------------------
    # OAuth2
    # ------------------------------------------------------------------




    def _build_video_body(self, meta: dict, yt_cfg: dict) -> dict:
        """Формирует body для videos().insert."""
        title = meta.get("title", "Untitled")
        description = meta.get("description", "")
        tags = meta.get("tags", [])
        publish_at = meta.get("publish_at")
        # BC-шаблон: если есть tags_template (с заменённым «СЮЖЕТ») — используем его
        # как описание + теги из хештегов шаблона
        tags_template = meta.get("tags_template", "")
        if tags_template:
            description = tags_template[:5000]
            # Извлекаем хештеги из шаблона как теги
            import re
            hash_tags = re.findall(r"#\w+", tags_template)
            if hash_tags and not tags:
                tags = [h.lstrip("#") for h in hash_tags][:15]
            # Для шортсов: добавляем #Shorts в название если вертикальное видео
            if meta.get("is_shorts") and "#Shorts" not in title:
                title = f"{title} #Shorts"

        privacy = "private"
        if publish_at:
            privacy = "private"  # scheduled
        elif yt_cfg.get("default_privacy", "public") == "public":
            privacy = "public"

        body = {
            "snippet": {
                "title": title[:100],
                "description": description[:5000],
                "tags": tags[:30],
                "categoryId": "22",  # People & Blogs
            },
            "status": {
                "privacyStatus": privacy,
                "selfDeclaredMadeForKids": False,
            },
        }

        if publish_at:
            body["status"]["publishAt"] = publish_at

        return body
