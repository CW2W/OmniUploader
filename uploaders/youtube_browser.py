"""Публикация на YouTube через браузерную автоматизацию (Playwright).

Фолбэк для случаев, когда YouTube Data API отказывает: лимит загрузок
(uploadLimitExceeded/dailyUploadsExceeded — новый/непроверенный канал) или
ошибка авторизации. Работает по образцу vk_channel_browser.py:
постоянный браузерный профиль browser_data_youtube (headed-окно, ручной вход
один раз, cookie переживают рестарты), автозагрузка через UI studio.youtube.com.

ВАЖНО - ЛОГИН: первая загрузка требует активной браузерной сессии Google.
  1) если сессии нет, upload_via_browser открывает headed-окно и ждёт ручного
     входа (до LOGIN_TIMEOUT сек); сессия сохраняется в browser_data_youtube/;
  2) если вход не выполнен — возвращает ok=False с указанием запустить логин;
  3) прокси обязательна (PROXY_STRICT youtube): браузер запускается через
     рабочую прокси пула, иначе YouTube может показать капчу/бан.

Селекторы UI YouTube Studio нестабильны: все собраны в SELECTORS и подобраны
по факту; при неудаче сохраняется дамп страницы (_yt_browser_dom/).
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Optional

from playwright.sync_api import sync_playwright

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROFILES_DIR = PROJECT_ROOT / "profiles"
DUMP_DIR = PROJECT_ROOT / "_yt_browser_dom"

STUDIO_URL = "https://studio.youtube.com/"
# точка входа = корень Студии (без ID канала; /channel/UC/ даёт "Канал не найден")
UPLOAD_PAGE_URL = STUDIO_URL
LOGIN_TIMEOUT_S = 600       # сколько ждём ручного входа
UPLOAD_SETTLE_S = 3         # пауза после клика по файлу
STEP_TIMEOUT_MS = 30000     # таймаут ожидания шагов UI

# Селекторы UI YouTube Studio (подбор по факту, как в vk_channel_browser.SELECTORS)
SELECTORS = {
    # поле выбора видео на странице загрузки
    "file_input": ['input[type="file"]', 'input[accept*="video"]'],
    # кнопка Next на шаге "Вводная информация" (есть на всех шагах мастера)
    "next": [
        'button[aria-label="Далее"]',
        'button[aria-label="Next"]',
        'yt-formatted-string#title-label + div button',
    ],
    # кнопки мастера (show me / дальше)
    "show_me": [
        'button[aria-label="Показать мне"]',
        'button[aria-label="Show me"]',
    ],
    # поле названия видео
    "title": ['div#title-label textarea', 'textarea[aria-label*="названи"]',
              'textarea[aria-label*="title" i]'],
    # поле описания
    "description": ['div#descriptionlabel textarea', 'textarea[aria-label*="описани" i]',
                    'textarea[aria-label*="description" i]'],
    # переключатель "Да, видео для детей" (children)
    "kids_radio_no": ['label:has-text("Нет")', '[role="radio"][aria-label*="ет" i]'],
    "kids_radio_yes": ['label:has-text("Да")', '[role="radio"][aria-label*="а" i]'],
    # публикация: опции приватности
    "public_radio": ['label:has-text("Открытый доступ")',
                     '[aria-label="Открытый доступ"]'],
    "private_radio": ['label:has-text("Ограниченный доступ")',
                      '[aria-label="Ограниченный доступ"]'],
    "unlisted_radio": ['label:has-text("Доступ по ссылке")',
                       '[aria-label="Доступ по ссылке"]'],
    # кнопка публикации/сохранения
    # Только публикация. 'Сохранить'/'Save' — это save-draft, не publish.
    "publish": [
        'button[aria-label="Опубликовать"]',
        'button[aria-label="Publish"]',
    ],
    # элемент, появляющийся после успеха (ссылка на видео / "Готово")
    "video_link": ['a[href*="watch?v="]', 'a[href*="youtu.be/"]',
                   'ytcp-video-link', '[data-testid="video-link"]'],
    "done_text": ['text=Готово', 'text=Done', 'text=Опубликовано'],
}


def _browser_data_dir(profile_id: str) -> Path:
    return PROFILES_DIR / profile_id / "browser_data_youtube"


def _dump_page(page, tag: str) -> str:
    """Сохраняем HTML + скриншот для подбора селекторов."""
    DUMP_DIR.mkdir(parents=True, exist_ok=True)
    html_path = DUMP_DIR / f"{tag}.html"
    try:
        html_path.write_text(page.content(), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    try:
        page.screenshot(path=str(DUMP_DIR / f"{tag}.png"), full_page=False)
    except Exception:  # noqa: BLE001
        pass
    return str(html_path)


def _context(pw, profile_id: str, headless: bool, proxy: Optional[dict]):
    """
    Persistent context: браузерный профиль + прокси youtube.
    Личность (viewport/locale/user_agent) — из уникального клиента профиля.
    """
    user_data_dir = _browser_data_dir(profile_id)
    user_data_dir.mkdir(parents=True, exist_ok=True)
    kwargs = {
        "user_data_dir": str(user_data_dir),
        "headless": headless,
        "args": ["--disable-blink-features=AutomationControlled"],
    }
    try:
        from profiles_core.profile_client import get_client
        client = get_client(profile_id)
        kwargs.update(client.browser_args())
    except Exception:  # noqa: BLE001
        kwargs["viewport"] = {"width": 1440, "height": 900}
        kwargs["locale"] = "ru-RU"
    if proxy:
        # Chromium НЕ поддерживает socks5 с username/password в proxy=...
        # (launch_persistent_context бросает "Browser does not support socks5
        # proxy authentication"). Для socks5+auth браузер запускаем БЕЗ прокси:
        # headed-режим нужен для ручного входа, а основной API-путь (requests
        # через прокси) уже отработал до фолбэка.
        scheme = str(proxy.get("server", ""))
        if scheme.startswith("socks5") and (proxy.get("username") or proxy.get("password")):
            logger.warning(
                "YouTube browser: socks5-прокси с auth не поддерживается Chromium — "
                "браузер запускается БЕЗ прокси (API-путь уже отработал через requests)")
        else:
            kwargs["proxy"] = proxy
    return pw.chromium.launch_persistent_context(**kwargs)


def _proxy_dict_from_profile(profile_config: dict, proxy_router=None) -> Optional[dict]:
    """
    Прокси для браузерного YouTube: ТОЛЬКО прокси профиля (жёсткая привязка
    profile.proxy_id; никакого пула/случайного выбора).

    Формат возврата: {"server": "scheme://host:port"} — только ключ 'server',
    который поддерживает Playwright launch_persistent_context(proxy={...}).
    socks5 с username/password НЕ поддерживается Chromium → возвращает None
    (браузер запускается без прокси; API-путь уже отработал через requests).
    """
    if proxy_router is None:
        return None
    pid = str((profile_config or {}).get("id", ""))
    try:
        p = proxy_router.get_profile_proxy(pid)
        if p is None:
            return None
        if not proxy_router.check_proxy(p).is_alive:
            return None
        # socks5 с auth не поддерживается Chromium — возвращаем None
        if p.scheme == "socks5" and (p.username or p.password):
            logger.warning(
                "YouTube browser: socks5-прокси с auth не поддерживается Chromium — "
                "браузер запускается БЕЗ прокси (API-путь уже отработал через requests)")
            return None
        return {"server": f"{p.scheme}://{p.host}:{p.port}"}
    except Exception:  # noqa: BLE001
        return None


def _first(page, key: str):
    """Первый видимый селектор из SELECTORS[key]."""
    for sel in SELECTORS.get(key, [key]):
        loc = page.locator(sel).first
        try:
            if loc.count() > 0 and loc.is_visible():
                return loc, sel
        except Exception:  # noqa: BLE001
            continue
    return None, None


def _wait_and_click(page, key: str, timeout_ms: int = STEP_TIMEOUT_MS):
    """Ждёт появления селектора и кликает. Возвращает True при успехе."""
    deadline = time.time() + timeout_ms / 1000
    while time.time() < deadline:
        loc, _ = _first(page, key)
        if loc is not None:
            try:
                loc.click()
                return True
            except Exception:  # noqa: BLE001
                pass
        time.sleep(0.5)
    return False


def logged_in(page) -> bool:
    """
    Признак активной сессии: мы в студии или в мастере загрузки.
    Любой youtube.com НЕ считаем сессией — иначе без входа получаем ложный
    «логин есть» и загрузка падает на пустой странице.
    """
    url = page.url.lower()
    if "accounts.google.com" in url or "signin" in url or "servicelogin" in url:
        return False
    if "studio.youtube.com" in url:
        return True
    return "youtube.com/upload" in url or "youtube.com/create" in url


def ensure_login(ctx, headless: bool = False, timeout_s: int = LOGIN_TIMEOUT_S) -> bool:
    """Открывает точку входа и ждёт активной сессии Google (headed).

    Точка входа — https://studio.youtube.com/ (корень Студии, без ID канала:
    /channel/UC/ даёт "Канал не найден" и кривой редирект на
    accounts.google.com, который ломал ручной вход). Если сессия уже есть
    (cookies в browser_data_youtube) — возвращает сразу.
    """
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    page.goto(UPLOAD_PAGE_URL, wait_until="domcontentloaded", timeout=60000)
    time.sleep(5)
    if logged_in(page):
        return True
    logger.info(
        "YouTube browser: открылась страница входа (%s) — войдите в этом окне, "
        "ждём сессию до %d c", page.url[:120], timeout_s)
    # headed-окно: даём время на ручной вход
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        time.sleep(3)
        if logged_in(page):
            return True
    return False


def _fill_metadata(page, meta: dict, result: dict) -> None:
    """Заполняет название/описание на шаге 2 мастера загрузки."""
    title = str(meta.get("title") or "").strip()
    if title:
        loc, sel = _first(page, "title")
        if loc is not None:
            try:
                loc.click()
                page.keyboard.press("Control+A")
                page.keyboard.press("Backspace")
                loc.type(title[:100], delay=10)
            except Exception as exc:  # noqa: BLE001
                result["detail"] = f"название не заполнено: {exc}"
    desc = str(meta.get("description") or "").strip()
    if desc:
        loc, sel = _first(page, "description")
        if loc is not None:
            try:
                loc.click()
                page.keyboard.press("Control+A")
                page.keyboard.press("Backspace")
                loc.type(desc[:4800], delay=5)
            except Exception as exc:  # noqa: BLE001
                result["detail"] = f"описание не заполнено: {exc}"


def _pick_privacy(page, privacy: str, result: dict) -> None:
    """Ставит приватность: public (по умолчанию) / private / unlisted."""
    key = {"public": "public_radio", "private": "private_radio",
           "unlisted": "unlisted_radio"}.get(privacy)
    if not key:
        return
    if _wait_and_click(page, key, timeout_ms=8000):
        result["privacy_set"] = privacy


def upload_via_browser(
    profile_config: dict,
    video_path: Path,
    meta: dict,
    reason: str = "",
    headless: bool = False,
    login_timeout_s: int = LOGIN_TIMEOUT_S,
    proxy_router=None,
) -> dict:
    """Загружает видео через YouTube Studio UI (headed, ручной вход при необходимости).

    meta: title, description, privacy (public|private|unlisted, по умолчанию public).
    reason — причина срабатывания фолбэка (пишется в лог и detail при неудаче).

    Возвращает {"ok": bool, "url": str, "video_id": str, "detail": str, "dump": str|None}.
    """
    profile_id = profile_config.get("id", "default")
    result = {"ok": False, "url": "", "video_id": "", "detail": "", "dump": None}
    if reason:
        logger.info("YouTube browser fallback: %s", reason)

    proxy = _proxy_dict_from_profile(profile_config, proxy_router)
    with sync_playwright() as pw:
        ctx = _context(pw, profile_id, headless=headless, proxy=proxy)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()

            # 1. Сессия: headed-окно + ручной вход, если нет cookies
            if not ensure_login(ctx, headless=False, timeout_s=login_timeout_s):
                result["detail"] = (
                    "ЛОГИН ТРЕБУЕТСЯ: нет активной сессии Google в browser_data_youtube. "
                    "В открытом headed-окне (точка входа studio.youtube.com) войдите в "
                    "аккаунт канала вручную — сессия сохранится и больше не понадобится. "
                    "Для API-токена — yt_oauth_setup.py."
                )
                result["dump"] = _dump_page(page, "no_login")
                return result

            # 2. Страница загрузки: корень Студии (STUDIO_ENTRY_URL) сам
            # подхватит канал; ждём появления скрытого input[type=file]
            # (иначе race: input появляется через несколько секунд после goto).
            page.goto(UPLOAD_PAGE_URL, wait_until="domcontentloaded", timeout=60000)
            try:
                page.wait_for_selector('input[type="file"]', state="attached",
                                       timeout=20000)
            except Exception:  # noqa: BLE001
                pass
            # _first требует is_visible(), а file input скрыт → ищем напрямую
            # по первому селектору без проверки видимости (set_input_files
            # работает на скрытых элементах).
            file_loc = page.locator(SELECTORS["file_input"][0]).first
            if file_loc.count() == 0:
                result["detail"] = "поле выбора файла не найдено в Студии"
                result["dump"] = _dump_page(page, "no_file_input")
                return result

            # 3. Выбор файла (скрытый input — set_input_files работает без клика)
            file_loc.set_input_files(str(video_path))
            time.sleep(UPLOAD_SETTLE_S)
            logger.info("YouTube browser: файл выбран %s", video_path.name)

            # 4. Шаг 1: Next (или Show me)
            if not _wait_and_click(page, "next", timeout_ms=20000):
                if not _wait_and_click(page, "show_me", timeout_ms=8000):
                    result["detail"] = "шаг 1 (выбор файла) не продвинулся: кнопка Next не найдена"
                    result["dump"] = _dump_page(page, "step1_no_next")
                    return result
            time.sleep(2)

            # 5. Шаг 2: название + описание
            _fill_metadata(page, meta, result)
            time.sleep(1)

            # 6. Приватность: public по умолчанию, иначе как в meta
            privacy = str(meta.get("privacy") or profile_config.get(
                "platforms", {}).get("youtube", {}).get("default_privacy", "public"))
            _pick_privacy(page, privacy, result)
            time.sleep(1)

            # 7. Кликаем 'Далее' до последнего шага (мастерYT: 2-3 Next),
            # затем 'Опубликовать'. Не трогаем 'Сохранить' (это draft).
            published = False
            for _ in range(5):
                if _wait_and_click(page, "publish", timeout_ms=8000):
                    published = True
                    break
                if not _wait_and_click(page, "next", timeout_ms=8000):
                    break
            if not published:
                result["detail"] = (
                    "кнопка 'Опубликовать' не найдена на финальном шаге — "
                    "видео возможно сохранено как черновик. Проверьте studio.youtube.com"
                )
                result["dump"] = _dump_page(page, "publish_not_found")
                return result
            time.sleep(5)

            # 8. Успех: ссылка на видео / текст "Готово"
            link, _ = _first(page, "video_link")
            if link is not None:
                href = link.get_attribute("href") or ""
                result["url"] = href
                vid = href.split("v=")[-1].split("&")[0] if "v=" in href else ""
                result["video_id"] = vid
                result["ok"] = True
                result["detail"] = "видео опубликовано через браузер"
                return result
            if _wait_and_click(page, "done_text", timeout_ms=10000):
                result["ok"] = True
                result["detail"] = "видео загружено (текст 'Готово' найден)"
                return result

            result["detail"] = (
                "загрузка не подтвердилась: не найдены ссылка на видео или 'Готово'. "
                "Проверьте studio.youtube.com — видео могло загрузиться с задержкой."
            )
            result["dump"] = _dump_page(page, "upload_unconfirmed")
            return result
        except Exception as exc:  # noqa: BLE001
            result["detail"] = f"исключение: {exc}"
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                result["dump"] = _dump_page(page, "fail")
            except Exception:  # noqa: BLE001
                pass
            return result
        finally:
            try:
                ctx.close()
            except Exception:  # noqa: BLE001
                pass
