# -*- coding: utf-8 -*-
"""
yt_oauth_setup.py — OAuth2 авторизация YouTube для OmniUploader.

Использует client_id/secret из StreaMix (найдены в exe) и локальный
HTTP-сервер на порту 6823 для получения authorization code.

Запуск:
    .venv/Scripts/python.exe yt_oauth_setup.py --profile dukhovny_main

После успешной авторизации токен сохраняется в:
    profiles/<profile_id>/token_yt_main.json
"""
from __future__ import annotations

import argparse
import http.server
import json
import logging
import os
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import requests

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger("yt_oauth")

# --- Конфигурация OAuth ---
# client_id/client_secret читаются из secrets/client_secret_*.json (файл в .gitignore,
# в репозиторий не попадает). Файл создаётся вручную: Google Cloud Console →
# APIs & Services → Credentials → Download OAuth Client ID (Desktop app).
OMNI_DIR = Path(__file__).resolve().parent
SECRETS_DIR = OMNI_DIR / "secrets"

def _load_oauth_secrets() -> tuple[str, str]:
    """Возвращает (client_id, client_secret) из secrets/client_secret_*.json."""
    candidates = sorted(SECRETS_DIR.glob("client_secret_*.json"))
    if not candidates:
        raise FileNotFoundError(
            f"Нет файла secrets/client_secret_*.json в {SECRETS_DIR}. "
            "Скачайте OAuth Client ID (Desktop app) из Google Cloud Console "
            "и положите файл в secrets/."
        )
    data = json.loads(candidates[0].read_text(encoding="utf-8"))
    inst = data.get("installed") or data.get("web") or {}
    client_id = inst.get("client_id", "")
    client_secret = inst.get("client_secret", "")
    if not client_id or not client_secret:
        raise ValueError(f"В {candidates[0].name} нет client_id/client_secret")
    return client_id, client_secret

CLIENT_ID, CLIENT_SECRET = _load_oauth_secrets()
REDIRECT_PORT = 6823
REDIRECT_URI = "http://localhost"  # должен точно совпадать с записанным в Console (без порта и без пути)
SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
]
TOKEN_URL = "https://oauth2.googleapis.com/token"
AUTH_URL = "https://accounts.google.com/o/oauth2/auth"


PROFILES_DIR = OMNI_DIR / "profiles"


def get_token_filename(profile_id: str) -> str:
    """Имя файла токена из configs/profiles.json (youtube.token_file), fallback token_yt_main.json."""
    try:
        cfg = json.loads((OMNI_DIR / "configs" / "profiles.json").read_text(encoding="utf-8"))
        profiles = cfg.get("profiles", cfg)
        prof = profiles.get(profile_id) if isinstance(profiles, dict) else None
        if prof:
            yt = prof.get("platforms", {}).get("youtube", {})
            return yt.get("token_file", "token_yt_main.json")
    except Exception:
        pass
    return "token_yt_main.json"


class OAuthHandler(http.server.BaseHTTPRequestHandler):
    """Обработчик callback-запроса от Google."""

    auth_code: str | None = None
    error: str | None = None

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)

        if "code" in params:
            OAuthHandler.auth_code = params["code"][0]
            self._respond(200, "<h1>✅ Авторизация успешна!</h1><p>Можете закрыть эту вкладку.</p>")
        elif "error" in params:
            OAuthHandler.error = params["error"][0]
            error_desc = params.get("error_description", [""])[0]
            self._respond(400, f"<h1>❌ Ошибка: {OAuthHandler.error}</h1><p>{error_desc}</p>")
            logger.error("OAuth error: %s — %s", OAuthHandler.error, error_desc)
        else:
            self._respond(400, "<h1>Ожидание авторизации...</h1><p>Откройте страницу авторизации Google.</p>")

    def _respond(self, code: int, body: str):
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))

    def log_message(self, format, *args):
        pass  # тихий режим


def build_auth_url() -> str:
    params = {
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "access_type": "offline",
        "scope": " ".join(SCOPES),
        "prompt": "consent",
    }
    return f"{AUTH_URL}?{urllib.parse.urlencode(params)}"


def exchange_code(code: str) -> dict:
    """Обмен authorization code на токены."""
    resp = requests.post(TOKEN_URL, data={
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": REDIRECT_URI,
    }, timeout=30)
    if resp.status_code != 200:
        raise RuntimeError(f"Token exchange failed: {resp.status_code} {resp.text[:300]}")
    return resp.json()


def save_token(profile_id: str, token_data: dict, token_filename: str) -> Path:
    """Сохраняет токен в profiles/<profile_id>/<token_filename>."""
    profile_dir = PROFILES_DIR / profile_id
    profile_dir.mkdir(parents=True, exist_ok=True)
    token_path = profile_dir / token_filename

    # Формат совместим с youtube_uploader._load_credentials
    data = {
        "token": token_data.get("access_token", ""),
        "access_token": token_data.get("access_token", ""),
        "refresh_token": token_data.get("refresh_token", ""),
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "expires_in": token_data.get("expires_in", 3599),
        "scope": token_data.get("scope", ""),
        "token_type": token_data.get("token_type", "Bearer"),
    }
    token_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    logger.info("Token saved: %s", token_path)
    return token_path


def verify_token(token: str) -> dict:
    """Проверяет токен через YouTube API channels().list(mine=true)."""
    resp = requests.get(
        "https://www.googleapis.com/youtube/v3/channels",
        params={"part": "snippet,statistics", "mine": "true"},
        headers={"Authorization": f"Bearer {token}"},
        timeout=15,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Token verification failed: {resp.status_code} {resp.text[:200]}")
    return resp.json()


def main():
    parser = argparse.ArgumentParser(description="YouTube OAuth2 setup для OmniUploader")
    parser.add_argument("--profile", default="my_profile", help="ID профиля")
    parser.add_argument("--no-browser", action="store_true", help="Не открывать браузер автоматически")
    args = parser.parse_args()

    # Запускаем локальный HTTP-сервер
    server = http.server.HTTPServer(("127.0.0.1", REDIRECT_PORT), OAuthHandler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    logger.info("Callback server started on %s", REDIRECT_URI)

    # Формируем URL авторизации
    auth_url = build_auth_url()
    logger.info("Opening browser: %s", auth_url[:100] + "...")

    if not args.no_browser:
        # Только Chrome (правило AGENT_RULES). URL обязательно в кавычках,
        # иначе cmd.exe режет его по символу '&' (каждая пара key=... станет отдельной командой).
        subprocess.Popen(f'start "" "chrome" "{auth_url}"', shell=True)
    else:
        print(f"\nОткройте эту ссылку в браузере:\n{auth_url}\n")

    # Ждём callback (таймаут 300 сек)
    logger.info("Waiting for authorization (timeout 300s)...")
    for _ in range(300):
        if OAuthHandler.auth_code or OAuthHandler.error:
            break
        time.sleep(1)
    server.shutdown()

    if OAuthHandler.error:
        logger.error("Authorization error: %s", OAuthHandler.error)
        return 1
    if not OAuthHandler.auth_code:
        logger.error("Timeout: no authorization code received")
        return 1

    # Обмен code на токены
    logger.info("Exchanging code for tokens...")
    try:
        token_data = exchange_code(OAuthHandler.auth_code)
    except RuntimeError as e:
        logger.error("%s", e)
        return 1

    if not token_data.get("access_token"):
        logger.error("No access_token in response: %s", token_data)
        return 1

    # Сохраняем
    token_filename = get_token_filename(args.profile)
    token_path = save_token(args.profile, token_data, token_filename)

    # Проверяем
    logger.info("Verifying token...")
    try:
        channels = verify_token(token_data["access_token"])
        items = channels.get("items", [])
        if items:
            ch = items[0]
            logger.info("Authorized channel: %s (%s)",
                        ch["snippet"]["title"], ch["snippet"]["customUrl"] or ch["id"])
        else:
            logger.info("Token valid, but no channels found")
    except RuntimeError as e:
        logger.warning("Verification failed (token saved anyway): %s", e)

    logger.info("✅ YouTube OAuth setup complete for profile '%s'", args.profile)
    return 0


if __name__ == "__main__":
    sys.exit(main())
