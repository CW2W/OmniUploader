"""
uploaders/youtube_cdp.py
Sprint 5 — OmniUploader

Загрузка YouTube через Chrome CDP (DevTools Protocol) — обход лимитов
YouTube Data API v3 (uploadLimitExceeded / 400 "exceeded number of videos")
без OAuth-проекта и без браузерной автоматизации UI (Playwright).

Источник подхода: github.com/cympotekdev/youtube-uploader-skill
(Chrome CDP + innertube API + SAPISIDHASH) — адаптирован под Windows,
прокси-правила проекта и архитектуру OmniUploader.

Принцип работы:
  1. Chrome запускается с --remote-debugging-port=9222 и отдельным
     user-data-dir (профиль с активной сессией Google).
  2. По CDP находим/открываем страницу studio.youtube.com.
  3. Загружаем файл через скрытый <input type=file> (DOM.setFileInputFiles).
  4. Ждём появления encrypted_video_id (инъекция в window).
  5. innertube video_manager/metadata_update — privacy + madeForKids
     через SAPISIDHASH-авторизацию из cookie сессии.
  6. Возвращаем video_id / URL.

ВАЖНО: браузер запускается БЕЗ прокси — это локальный CDP-канал, а сессия
Google живёт в user-data-dir. Прокси-правило проекта (youtube strict)
применяется на уровне API-запросов (YouTubeUploader), а не CDP-канала.
Если прокси обязателен даже для браузера — используйте youtube_browser.py
(Playwright) или запускайте Chrome с --proxy-server извне.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

from .ws_client import WebSocketClient, WebSocketError

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CDP_PORT = 9222
CHROME_PATH = r"C:\Program Files\Google\Chrome\Application\chrome.exe"

# Вход и загрузка — через https://studio.youtube.com/ : корневой адрес Студии
# без ID канала (плейсхолдер "/channel/UC/" давал "Канал не найден" и кривой
# редирект на accounts.google.com). Google сам подставит канал/войдёт в аккаунт.
STUDIO_ENTRY_URL = "https://studio.youtube.com/"
STUDIO_DASHBOARD_URL = STUDIO_ENTRY_URL
# обратно совместимость
STUDIO_UPLOAD_URL = STUDIO_ENTRY_URL
LOGIN_TIMEOUT_S = 600
UPLOAD_TIMEOUT_S = 900


# ---------------------------------------------------------------------------
# Chrome lifecycle
# ---------------------------------------------------------------------------
def find_chrome() -> Optional[str]:
    """Ищет установленный Chrome (программа / x86 / локальный)."""
    candidates = [
        CHROME_PATH,
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"),
    ]
    for c in candidates:
        if Path(c).exists():
            return c
    return None


def chrome_user_data_dir(profile_id: str) -> Path:
    """Отдельный user-data-dir для CDP-сессии профиля."""
    d = PROJECT_ROOT / "profiles" / profile_id / "cdp_data"
    d.mkdir(parents=True, exist_ok=True)
    return d


def launch_chrome(profile_id: str, port: int = DEFAULT_CDP_PORT,
                  headless: bool = False, extra_args: Optional[list] = None,
                  proxy: Optional[dict] = None) -> subprocess.Popen:
    """Запускает Chrome с --remote-debugging-port. Возвращает процесс."""
    chrome = find_chrome()
    if chrome is None:
        raise RuntimeError("Chrome не найден. Установите Google Chrome или укажите путь.")
    user_data = chrome_user_data_dir(profile_id)
    args = [
        chrome,
        f"--remote-debugging-port={port}",
        "--remote-allow-origins=*",
        f"--user-data-dir={user_data}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-blink-features=AutomationControlled",
    ]
    if proxy:
        # Прокси для YouTube (HTTP/SOCKS5). Chromium поддерживает socks5 без auth.
        server = proxy.get("server", "")
        if server:
            args.append(f"--proxy-server={server}")
    if headless:
        args.append("--headless=new")
    if extra_args:
        args.extend(extra_args)
    logger.info("CDP: launching Chrome port=%d user_data=%s", port, user_data)
    return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ---------------------------------------------------------------------------
# CDP helpers
# ---------------------------------------------------------------------------
def _cdp_version(port: int) -> bool:
    """Проверяет, жив ли CDP на порту."""
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=3)
        return True
    except Exception:
        return False


def get_tabs(port: int) -> list:
    """Список вкладок через CDP /json/list."""
    return json.loads(urllib.request.urlopen(
        f"http://127.0.0.1:{port}/json/list", timeout=5).read())


def new_tab(port: int, url: str) -> Optional[dict]:
    """
    Открывает новую вкладку через CDP /json/new.
    Chrome 111+ требует метод PUT (GET -> 405). Возвращает dict вкладки
    или None, если открыть не удалось.
    """
    target = urllib.parse.quote(url, safe="")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/json/new?{target}", method="PUT")
    try:
        return json.loads(urllib.request.urlopen(req, timeout=5).read())
    except Exception as e:
        logger.warning("CDP: new_tab(%s) failed: %s", url, e)
        return None


def connect_ws(port: int, tab: dict, timeout: float = 30.0) -> WebSocketClient:
    """WebSocket-клиент к вкладке по webSocketDebuggerUrl."""
    ws_url = tab["webSocketDebuggerUrl"]
    path = ws_url.split(f"127.0.0.1:{port}")[1]
    ws = WebSocketClient("127.0.0.1", port, path, timeout=timeout)
    ws.connect()
    return ws


def _cdp_eval(ws: WebSocketClient, expression: str, msg_id: int,
              timeout: float = 30.0, await_promise: bool = False):
    """Runtime.evaluate с ожиданием ответа по id."""
    params: dict = {"expression": expression}
    if await_promise:
        params["awaitPromise"] = True
    ws.send(json.dumps({"id": msg_id, "method": "Runtime.evaluate", "params": params}))
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            r = ws.recv(timeout=max(1.0, deadline - time.time()))
        except WebSocketError:
            break
        if isinstance(r, dict) and r.get("id") == msg_id:
            return r.get("result", {}).get("result", {}).get("value")
    return None


def _cdp_send(ws: WebSocketClient, method: str, params: dict, msg_id: int,
              timeout: float = 30.0):
    """Отправка произвольной CDP-команды и ожидание ответа."""
    ws.send(json.dumps({"id": msg_id, "method": method, "params": params}))
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            r = ws.recv(timeout=max(1.0, deadline - time.time()))
        except WebSocketError:
            break
        if isinstance(r, dict) and r.get("id") == msg_id:
            return r
    return None


# ---------------------------------------------------------------------------
# Сессия Google
# ---------------------------------------------------------------------------
def _current_url(ws: WebSocketClient) -> str:
    return str(_cdp_eval(ws, "location.href", 1, timeout=5) or "").lower()


def _is_logged_in(ws: WebSocketClient) -> bool:
    """
    Активная сессия Google = мы в студии (или в мастере загрузки YouTube).
    Любой youtube.com сессией НЕ считаем: на youtube.com без входа тоже
    открывается страница, и прежняя проверка давала ложный «логин есть».
    """
    loc = _current_url(ws)
    if not loc:
        return False
    if "accounts.google.com" in loc or "signin" in loc or "ServiceLogin" in loc:
        return False
    if "studio.youtube.com" in loc:
        return True
    return "youtube.com/upload" in loc or "youtube.com/create" in loc

def ensure_login(port: int, tab: dict, headless: bool = False,
                 timeout_s: int = LOGIN_TIMEOUT_S) -> bool:
    """
    Открывает точку входа и ждёт активной сессии (headed — для ручного входа).

    Порядок: https://studio.youtube.com/ (корень Студии, не требует ID канала) →
    если Google всё же выкинул на accounts.google.com, пишем это в лог и
    продолжаем ждать: вход completes в этом же окне, cookies пишутся в cdp_data.
    """
    ws = connect_ws(port, tab)
    try:
        _cdp_send(ws, "Page.navigate", {"url": STUDIO_ENTRY_URL}, 10)
        time.sleep(5)
        loc = _current_url(ws)
        if "accounts.google.com" in loc or "signin" in loc:
            logger.info(
                "CDP: Google открыл страницу входа — войдите в этом окне Chrome, "
                "ждём сессию до %d c", timeout_s)
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            time.sleep(3)
            if _is_logged_in(ws):
                return True
        return False
    finally:
        ws.close()


# ---------------------------------------------------------------------------
# Загрузка файла
# ---------------------------------------------------------------------------
def upload_file_via_cdp(ws: WebSocketClient, video_path: str,
                        timeout_s: int = UPLOAD_TIMEOUT_S) -> Optional[str]:
    """
    Вставляет файл в скрытый <input type=file> и ждёт появления
    encrypted_video_id в window. Возвращает video_id или None.
    """
    doc = _cdp_send(ws, "DOM.getDocument", {"depth": -1}, 100)
    if not doc:
        return None
    node_id = doc.get("result", {}).get("root", {}).get("nodeId")
    if not node_id:
        return None
    q = _cdp_send(ws, "DOM.querySelector",
                  {"nodeId": node_id, "selector": 'input[type="file"]'}, 101)
    if not q:
        return None
    file_node = q.get("result", {}).get("nodeId")
    if not file_node:
        return None
    r = _cdp_send(ws, "DOM.setFileInputFiles",
                  {"nodeId": file_node, "files": [video_path]}, 102)
    if not r:
        return None
    # Ждём encrypted_video_id (появляется после инициализации upload)
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        time.sleep(2)
        vid = _cdp_eval(
            ws,
            "window.ytcfg && ytcfg.get('ENCRYPTED_VIDEO_ID') ? ytcfg.get('ENCRYPTED_VIDEO_ID') : null",
            103, timeout=10)
        if vid:
            return str(vid)
        # иногда вместо ytcfg появляется ссылка на видео
        href = _cdp_eval(ws, "document.querySelector('#video-link')?.href || ''", 104, timeout=10)
        if href:
            m = re.search(r"(?:v=|shorts/|youtu\.be/)([A-Za-z0-9_-]{11})", str(href))
            if m:
                return m.group(1)
    return None


# ---------------------------------------------------------------------------
# innertube: privacy / madeForKids / publish
# ---------------------------------------------------------------------------
_JS_METADATA_UPDATE = """
(async () => {
    try {
        const apiKey = ytcfg.get('INNERTUBE_API_KEY');
        const clientVersion = ytcfg.get('INNERTUBE_CLIENT_VERSION');
        const sessionToken = ytcfg.get('SESSION_TOKEN');
        const delegatedSessionId = ytcfg.get('DELEGATED_SESSION_ID');
        const sapisid = document.cookie.match(/(?:^|; )(?:SAPISID|__Secure-3PAPISID)=([^;]*)/)?.[1];
        const origin = 'https://studio.youtube.com';
        const ts = Math.floor(Date.now()/1000);
        const msg = ts + ' ' + sapisid + ' ' + origin;
        const buf = await crypto.subtle.digest('SHA-1', new TextEncoder().encode(msg));
        const hash = Array.from(new Uint8Array(buf)).map(b=>b.toString(16).padStart(2,'0')).join('');
        const body = {
            encryptedVideoId: '%s',
            privacy: { privacyStatus: '%s' },
            status: { privacyStatus: '%s', selfDeclaredMadeForKids: %s },
            context: {
                client: { clientName: 62, clientVersion: clientVersion },
                request: { sessionInfo: { token: sessionToken } },
                user: {}
            }
        };
        if (delegatedSessionId) body.context.user.onBehalfOfUser = delegatedSessionId;
        const r = await fetch('/youtubei/v1/video_manager/metadata_update?alt=json&key='+apiKey, {
            method: 'POST',
            headers: {
                'Content-Type': 'application/json',
                'Authorization': 'SAPISIDHASH '+ts+'_'+hash,
                'X-Goog-AuthUser': '0',
                'X-Origin': origin
            },
            credentials: 'include',
            body: JSON.stringify(body)
        });
        return r.status + ':' + (await r.text()).slice(0, 300);
    } catch (e) { return 'ERR:' + e.message; }
})()
"""


def set_metadata_via_innertube(ws: WebSocketClient, video_id: str,
                                privacy: str = "PRIVATE",
                                made_for_kids: bool = False) -> bool:
    """
    innertube video_manager/metadata_update: privacy + madeForKids.
    privacy: PUBLIC | PRIVATE | UNLISTED. Возвращает True при успехе.
    """
    js = _JS_METADATA_UPDATE % (video_id, privacy, privacy,
                                "true" if made_for_kids else "false")
    result = _cdp_eval(ws, js, 200, timeout=30, await_promise=True)
    logger.info("CDP innertube metadata_update(%s): %s", privacy, str(result)[:200])
    return bool(result) and str(result).startswith("200")


# ---------------------------------------------------------------------------
# Публичная функция
# ---------------------------------------------------------------------------
def upload_via_cdp(
    profile_config: dict,
    video_path: Path,
    meta: dict,
    port: int = DEFAULT_CDP_PORT,
    privacy: str = "private",
    launch_if_needed: bool = True,
    proxy: Optional[dict] = None,
) -> dict:
    """
    Загружает видео через Chrome CDP + innertube.

    meta: title, description, tags, publish_at (ISO), made_for_kids.
    privacy: public | private | unlisted (по умолчанию private — безопасно).

    Возвращает {"ok": bool, "url": str, "video_id": str, "detail": str}.
    """
    profile_id = str(profile_config.get("id", "default"))
    result = {"ok": False, "url": "", "video_id": "", "detail": ""}

    # 1. Chrome: запускаем или подключаемся
    proc: Optional[subprocess.Popen] = None
    if not _cdp_version(port):
        if not launch_if_needed:
            result["detail"] = (
                f"CDP недоступен на порту {port}. Запустите Chrome с "
                f"--remote-debugging-port={port} и user-data-dir профиля, "
                f"или mode=cdp_auto для автостарта."
            )
            return result
        try:
            proc = launch_chrome(profile_id, port=port, headless=False, proxy=proxy)
            deadline = time.time() + 30
            while time.time() < deadline:
                if _cdp_version(port):
                    break
                time.sleep(1)
        except RuntimeError as e:
            result["detail"] = str(e)
            return result
    else:
        logger.info("CDP: подключаемся к существующему Chrome на порту %d", port)

    try:
        # 2. Вкладка: ищем youtube, иначе открываем новую
        tabs = get_tabs(port)
        studio_tab = None
        for t in tabs:
            if t.get("type") != "page":
                continue
            url = str(t.get("url", "")).lower()
            # приоритет: студия / мастер загрузки, иначе просто youtube.com
            if "studio.youtube.com" in url or "/upload" in url:
                studio_tab = t
                break
            if studio_tab is None and "youtube.com" in url:
                studio_tab = t
        if studio_tab is None:
            studio_tab = new_tab(port, STUDIO_ENTRY_URL)
        if studio_tab is None:
            result["detail"] = "не удалось получить вкладку YouTube"
            return result

        ws = connect_ws(port, studio_tab)
        try:
            # 3. Логин
            if not _is_logged_in(ws):
                logger.info("CDP: сессии нет — ждём ручной вход (до %d c)", LOGIN_TIMEOUT_S)
                if not ensure_login(port, studio_tab, timeout_s=LOGIN_TIMEOUT_S):
                    result["detail"] = (
                        "ЛОГИН ТРЕБУЕТСЯ: откройте окно Chrome, войдите в аккаунт канала. "
                        "Сессия сохранится в cdp_data/ и больше не понадобится."
                    )
                    return result

            # 4. Навигация на страницу загрузки (корень Студии, entry)
            _cdp_send(ws, "Page.navigate", {"url": STUDIO_ENTRY_URL}, 10)
            time.sleep(8)
            loc = _current_url(ws)
            logger.info("CDP: страница загрузки = %s", loc[:120])
            if "accounts.google.com" in loc or "signin" in loc:
                if not ensure_login(port, studio_tab, timeout_s=LOGIN_TIMEOUT_S):
                    result["detail"] = (
                        "ЛОГИН ТРЕБУЕТСЯ: откройте окно Chrome (вкладка входа), "
                        "войдите в аккаунт канала — сессия сохранится в cdp_data/.")
                    return result

            # 5. Загрузка файла + ожидание video_id
            logger.info("CDP: загрузка файла %s", video_path)
            video_id = upload_file_via_cdp(ws, str(video_path))
            if not video_id:
                result["detail"] = (
                    "видео не получено: encrypted_video_id не появился. "
                    "Проверьте studio.youtube.com — загрузка могла не стартовать."
                )
                return result
            result["video_id"] = video_id
            result["url"] = f"https://www.youtube.com/watch?v={video_id}"

            # 6. innertube: privacy + madeForKids
            privacy_map = {"public": "PUBLIC", "private": "PRIVATE", "unlisted": "UNLISTED"}
            p = privacy_map.get(str(privacy).lower(), "PRIVATE")
            made_for_kids = bool(meta.get("made_for_kids", False))
            if not set_metadata_via_innertube(ws, video_id, p, made_for_kids):
                result["detail"] = (
                    f"видео загружено (id={video_id}), но metadata_update не подтверждён. "
                    "Проверьте studio.youtube.com."
                )
                return result

            result["ok"] = True
            result["detail"] = f"видео загружено через CDP (id={video_id}, privacy={p})"
            return result
        finally:
            ws.close()
    finally:
        if proc is not None:
            # Chrome оставляем жить (сессия сохраняется)
            logger.info("CDP: Chrome остаётся запущен (профиль %s)", profile_id)


def resolve_proxy_for_cdp(profile_id: str, proxy_router=None) -> Optional[dict]:
    """
    Прокси для CDP-фолбэка YouTube: жёсткая привязка к профилю.
    Возвращает {"server": "scheme://host:port"} или None.
    socks5 с auth не поддерживается Chromium — возвращает None с предупреждением.
    """
    if proxy_router is None:
        return None
    try:
        p = proxy_router.get_profile_proxy(profile_id)
        if p is None:
            return None
        result = proxy_router.check_proxy(p)
        if not result.is_alive:
            logger.warning("CDP: proxy %s dead", p.url)
            return None
        if p.scheme == "socks5" and (p.username or p.password):
            logger.warning(
                "CDP: socks5 с auth не поддерживается Chromium — "
                "запускаем без прокси")
            return None
        server = f"{p.scheme}://{p.host}:{p.port}"
        logger.info("CDP: using profile proxy %s", server)
        return {"server": server}
    except Exception as e:
        logger.warning("CDP: proxy error: %s", e)
        return None


def ensure_cdp_chrome(profile_id: str, port: int = DEFAULT_CDP_PORT) -> Optional[subprocess.Popen]:
    """Запускает Chrome, если CDP ещё не поднят. Возвращает процесс или None."""
    if _cdp_version(port):
        return None
    try:
        return launch_chrome(profile_id, port=port, headless=False)
    except RuntimeError:
        return None
