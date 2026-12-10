"""YouTube token helpers — вынесено из youtube_uploader.py (лимит 500 строк).

Функции:
  - load_credentials(token_path) → dict
  - ensure_fresh_token(token, refresh_token, client_id, client_secret, token_path) → str
  - refresh_token(refresh_token, client_id, client_secret) → str
  - build_httplib2(proxy_router=None, profile_config=None) → httplib2.Http
  - authorized_http(credentials, http) → AuthorizedHttp
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

CHUNK_SIZE = 10 * 1024 * 1024  # 10 МБ
YOUTUBE_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
]


def authorized_http(credentials, http):
    """Объединяет credentials + httplib2-with-proxy в AuthorizedHttp."""
    import google_auth_httplib2
    return google_auth_httplib2.AuthorizedHttp(credentials, http=http)


def load_credentials(token_path: Path) -> dict:
    """Загружает credentials из token_yt.json."""
    if not token_path.exists():
        return {}
    try:
        return json.loads(token_path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning("youtube_token: не удалось загрузить %s: %s", token_path, e)
        return {}


def _token_expired(tok: str) -> bool:
    """Проверяет истёк ли access_token."""
    try:
        import google.oauth2.credentials
        creds = google.oauth2.credentials.Credentials(token=tok)
        if creds.expired:
            return True
        if creds.expiry and (creds.expiry - google.oauth2.credentials.datetime.datetime.now(
                google.oauth2.credentials.datetime.timezone.utc)).total_seconds() < 300:
            return True
    except Exception:
        pass
    return False


def ensure_fresh_token(token: str, refresh_token: str, client_id: str,
                       client_secret: str, token_path: Path) -> str:
    """Обновляет токен если истёк. Возвращает актуальный access_token или ''."""
    if not token:
        token = ""
    if token and not _token_expired(token):
        return token
    if not refresh_token:
        return ""
    new_token = refresh_token(refresh_token, client_id, client_secret)
    if new_token:
        # Сохраняем обновлённый токен
        try:
            creds = load_credentials(token_path)
            creds["token"] = new_token
            creds["token_updated"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            token_path.write_text(json.dumps(creds, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:
            logger.warning("youtube_token: не удалось сохранить токен: %s", e)
        return new_token
    return ""


def refresh_token(refresh_token: str, client_id: str, client_secret: str) -> str:
    """Обновляет access_token через refresh_token. Возвращает новый token или ''."""
    try:
        from google.oauth2.credentials import Credentials
        from google.auth.transport.requests import Request
        creds = Credentials(
            token=None,
            refresh_token=refresh_token,
            client_id=client_id,
            client_secret=client_secret,
            token_uri="https://oauth2.googleapis.com/token",
        )
        creds.refresh(Request())
        return creds.token or ""
    except Exception as e:
        logger.warning("youtube_token: refresh failed: %s", e)
        return ""


def build_httplib2(proxy_router=None, profile_config: Optional[dict] = None):
    """Создаёт httplib2.Http с прокси профиля (если есть)."""
    try:
        import httplib2
    except ImportError:
        return None

    proxy_info = None
    if proxy_router and profile_config:
        try:
            profile_id = profile_config.get("id", "")
            p = proxy_router.get_profile_proxy(profile_id)
            if p:
                proxy_info = httplib2.ProxyInfo(
                    proxy_type=httplib2.socks.PROXY_TYPE_SOCKS5 if p.scheme == "socks5" else httplib2.socks.PROXY_TYPE_HTTP,
                    proxy_host=p.host,
                    proxy_port=p.port,
                    proxy_user=p.username,
                    proxy_pass=p.password,
                )
        except Exception as e:
            logger.warning("youtube_token: proxy error: %s", e)

    return httplib2.Http(proxy_info=proxy_info)
