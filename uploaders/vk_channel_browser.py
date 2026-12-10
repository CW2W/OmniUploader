"""Публикация в каналы VK через браузерную автоматизацию (Playwright).

Публичный API VK каналы не покрывает (см. PLAN_VK_TEST.md, P12.2): канал - закрытое
хранилище мессенджера, ни чтения, ни записи через api.vk.com нет. Поэтому посты в
каналы (обычные и отложенные) делаются через веб-версию VK.

Сессия хранится в постоянном профиле браузера (browser_data_vk): пользователь
логинится вручную один раз (vk_channel_login.py), дальше cookie переживают рестарты.

Селекторы UI VK нестабильны: все они собраны в SELECTORS и подобраны по факту
дампа DOM (_vk_channel_dom/). При неудаче publish_to_channel сохраняет дамп страницы.

ВАЖНО - ЛОГИН: работа с каналами требует активной браузерной сессии VK. Автоматического
API-пути к каналам нет (PLAN_VK_TEST.md P12.2), поэтому:
  1) сессия создаётся вручную: vk_channel_login.py (headed-окно); вход по QR-коду из
     приложения VK ИЛИ по телефону/паролю, после чего VK запрашивает 6 цифр из пуш-
     уведомления на телефоне (2FA);
  2) сессия хранится в browser_data_vk/ (cookies remixdauth/remixluid);
  3) если сессия истекла/сброшена, publish_to_channel возвращает ok=False с указанием
     запустить vk_channel_login.py; загрузчик обязан проверять это до публикации в канал.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Optional

from playwright.sync_api import sync_playwright

PROJECT_ROOT = Path(__file__).resolve().parent.parent
USER_DATA_DIR = PROJECT_ROOT / "browser_data_vk"
DUMP_DIR = PROJECT_ROOT / "_vk_channel_dom"

CHANNEL_URL = "https://vk.ru/im/channels/{channel_id}"
HOME_URL = "https://vk.ru/"

# Селекторы UI VK: подтверждены живым дампом канала (_vk_channel_dom/channel_live.html).
SELECTORS = {
    # поле ввода поста в канале (composer)
    "composer": [
        '[contenteditable="true"][aria-label="Новый пост"]',
        'div[contenteditable="true"][role="textbox"]',
        'div[contenteditable="true"]',
    ],
    # кнопка отправки
    "send": [
        'button[aria-label="Отправить сообщение"]',
        'button[aria-label*="Отправить"]',
    ],
    # кнопка/пункт отложенной публикации
    "schedule": [
        'button[aria-label*="Отлож"]',
        'button[aria-label*="schedule"]',
        '[data-testid*="schedule"]',
        'button:has-text("Отложить")',
    ],
    # поток отложки (подтверждён дампом probe4): композер -> Настройки -> "сейчас"
    # -> диалог "Когда отправить?" (календарь + часы/минуты) -> Сохранить
    "settings_btn": ['button[aria-label="Настройки"]'],
    "timing_now": ['button:has-text("сейчас")'],
    "timing_dialog": [
        'div[class*="Dialog"]:has-text("Когда отправить?")',
        '[role="dialog"]:has-text("Когда отправить?")',
    ],
    "timing_save": ['button:has-text("Сохранить")'],
    "year_input": ['input[aria-label="Изменить год"]'],
    "month_input": ['input[aria-label="Изменить месяц"]'],
    "hour_input": ['input[aria-label="Изменить час"]'],
    "minute_input": ['input[aria-label="Изменить минуту"]'],
    # признак успешной публикации (тост/подтверждение)
    "posted_toast": [
        '[data-testid*="toast"]',
        'div[class*="toast"]',
        'div[class*="Snackbar"]',
    ],
}


def _first(page, names):
    """Первый видимый селектор из списка."""
    for sel in SELECTORS.get(names, [names]):
        loc = page.locator(sel).first
        try:
            if loc.count() > 0 and loc.is_visible():
                return loc, sel
        except Exception:  # noqa: BLE001
            continue
    return None, None


def logged_in(page) -> bool:
    """Логин подтверждён cookies сессии VK и отсутствием карточки входа.

    QR-страница входа НЕ содержит input[type=password], а URL может оставаться
    vk.ru/ - поэтому одна лишь проверка URL/пароля даёт ложноположительный результат.
    """
    try:
        if page.locator(
            '[data-testid="qr_container"], [data-testid="signup"], '
            'input[type="password"]'
        ).count() > 0:
            return False
        if page.get_by_text("Вход ВКонтакте").count() > 0:
            return False
    except Exception:  # noqa: BLE001
        pass
    try:
        cookies = page.context.cookies()
        names = {c["name"]: (c.get("value") or "") for c in cookies}
        # cookies сессии VK: remixsid (новый клиент) либо remixdauth/remixluid;
        # без них считаем сессии нет, даже если URL выглядит нормально.
        if (names.get("remixsid") or names.get("remixdauth")
                or names.get("remixluid")):
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _context(pw, headless: bool):
    USER_DATA_DIR.mkdir(parents=True, exist_ok=True)
    return pw.chromium.launch_persistent_context(
        user_data_dir=str(USER_DATA_DIR),
        headless=headless,
        viewport={"width": 1440, "height": 900},
        locale="ru-RU",
        args=["--disable-blink-features=AutomationControlled"],
    )


def dump_page(page, tag: str) -> Path:
    """Сохраняем HTML + скриншот для подбора селекторов."""
    DUMP_DIR.mkdir(parents=True, exist_ok=True)
    html_path = DUMP_DIR / f"{tag}.html"
    html_path.write_text(page.content(), encoding="utf-8")
    try:
        page.screenshot(path=str(DUMP_DIR / f"{tag}.png"), full_page=False)
    except Exception:  # noqa: BLE001
        pass
    return html_path


def login_session(timeout_s: int = 600, tag: str = "after_login") -> bool:
    """Открывает headed-браузер для ручного логина; после входа дампит канал."""
    with sync_playwright() as pw:
        ctx = _context(pw, headless=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(HOME_URL, wait_until="domcontentloaded")
        time.sleep(5)
        deadline = time.time() + timeout_s
        while time.time() < deadline and not logged_in(page):
            time.sleep(3)
        time.sleep(3)
        ok = logged_in(page)
        print("login state:", ok, "| url:", page.url, flush=True)
        if ok:
            # дампим страницу канала, чтобы подобрать селекторы composer/send
            try:
                page.goto(CHANNEL_URL.format(channel_id="-000000000"),
                            wait_until="domcontentloaded")
                time.sleep(6)
                dump_page(page, tag)
            except Exception:  # noqa: BLE001
                pass
        ctx.close()
        return ok


MONTHS_RU = ["январь", "февраль", "март", "апрель", "май", "июнь",
             "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь"]


def _set_option(page, input_sel: str, value, dlg) -> bool:
    """Ставит значение в VK-комбобокс: клик -> печать -> Enter -> закрытие списка."""
    loc = dlg.locator(input_sel).first
    if loc.count() == 0:
        return False
    loc.click()
    time.sleep(0.4)
    opt = page.locator(f'[role="option"]:text-is("{value}")').first
    if opt.count() > 0 and opt.is_visible():
        opt.click()
    else:
        page.keyboard.type(str(value))
        page.keyboard.press("Enter")
    time.sleep(0.4)
    # если список остался открытым - закрываем кликом по заголовку диалога
    if page.locator('[role="listbox"]:visible, [role="option"]:visible').count() > 0:
        head = dlg.get_by_text("Когда отправить?")
        if head.count() > 0:
            head.first.click(force=True)
        time.sleep(0.3)
    return True


def _combobox_value(dlg, input_sel: str) -> str:
    loc = dlg.locator(input_sel).first
    if loc.count() == 0:
        return ""
    try:
        return (loc.input_value() or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _set_schedule(page, publish_local: str, result: dict) -> bool:
    """Открывает диалог 'Когда отправить?' и ставит дату/время из publish_local."""
    st, _ = _first(page, "settings_btn")
    if st is None:
        result["detail"] = "не найдена кнопка 'Настройки' композера"
        result["dump"] = str(dump_page(page, "sched_no_settings"))
        return False
    st.click()
    time.sleep(1.0)
    now, _ = _first(page, "timing_now")
    if now is None:
        result["detail"] = "не найден контроль времени 'сейчас' в настройках композера"
        result["dump"] = str(dump_page(page, "sched_no_timing"))
        return False
    now.click()
    time.sleep(1.0)
    dlg = None
    for sel in SELECTORS["timing_dialog"]:
        loc = page.locator(sel).first
        if loc.count() > 0 and loc.is_visible():
            dlg = loc
            break
    if dlg is None:
        result["detail"] = "диалог 'Когда отправить?' не открылся"
        result["dump"] = str(dump_page(page, "sched_no_dialog"))
        return False
    try:
        date_part, time_part = publish_local.split()
        y, mo, d = date_part.split("-")
        hh, mm = time_part.split(":")
        if _combobox_value(dlg, SELECTORS["year_input"][0]) != str(y):
            _set_option(page, SELECTORS["year_input"][0], int(y), dlg)
            time.sleep(0.4)
        cur_month = _combobox_value(dlg, SELECTORS["month_input"][0]).lower()
        if cur_month != MONTHS_RU[int(mo) - 1].lower():
            _set_option(page, SELECTORS["month_input"][0], MONTHS_RU[int(mo) - 1], dlg)
            time.sleep(0.4)
        dlg.get_by_text(str(int(d)), exact=True).first.click()
        time.sleep(0.3)
        _set_option(page, SELECTORS["hour_input"][0], f"{int(hh):02d}", dlg)
        time.sleep(0.3)
        _set_option(page, SELECTORS["minute_input"][0], f"{int(mm):02d}", dlg)
        time.sleep(0.3)
        dlg.locator(SELECTORS["timing_save"][0]).first.click()
        time.sleep(1.0)
        result["detail"] = f"время публикации установлено: {publish_local}"
        return True
    except Exception as exc:  # noqa: BLE001
        result["detail"] = f"ошибка установки времени: {exc}"
        result["dump"] = str(dump_page(page, "sched_fail"))
        return False


def publish_to_channel(
    channel_id: str,
    text: str,
    publish_local: Optional[str] = None,
    headless: bool = True,
    dump_tag: str = "fail",
) -> dict:
    """Публикует пост в канал. publish_local='YYYY-MM-DD HH:MM' - отложенная публикация.

    Возвращает {"ok": bool, "detail": str, "dump": str|None}.
    """
    with sync_playwright() as pw:
        ctx = _context(pw, headless=headless)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        result = {"ok": False, "detail": "", "dump": None}
        try:
            page.goto(CHANNEL_URL.format(channel_id=channel_id),
                      wait_until="domcontentloaded")
            time.sleep(5)
            if not logged_in(page):
                result["detail"] = (
                    "ЛОГИН ТРЕБУЕТСЯ: нет активной сессии VK для каналов. "
                    "Запустите vk_channel_login.py и войдите (QR-код из приложения VK "
                    "или телефон/пароль + 6 цифр из пуш-уведомления на телефоне)."
                )
                return result

            try:
                page.wait_for_selector(SELECTORS["composer"][0], timeout=25000)
            except Exception:  # noqa: BLE001
                result["dump"] = str(dump_page(page, dump_tag))
                result["detail"] = "composer не появился на странице канала"
                return result
            composer, _ = _first(page, "composer")
            if composer is None:
                result["dump"] = str(dump_page(page, dump_tag))
                result["detail"] = "composer не найден"
                return result
            composer.click()
            # вычищаем возможный черновик от прошлых проб
            page.keyboard.press("Control+A")
            page.keyboard.press("Backspace")
            time.sleep(0.5)
            composer.type(text, delay=15)
            time.sleep(1)

            if publish_local:
                if not _set_schedule(page, publish_local, result):
                    return result

            send, _ = _first(page, "send")
            if send is None:
                result["dump"] = str(dump_page(page, dump_tag + "_send"))
                result["detail"] = "кнопка отправки не найдена"
                return result
            send.click()
            time.sleep(3)
            result["ok"] = True
            result["detail"] = "пост отправлен" + (
                f" (отложка {publish_local})" if publish_local else "")
            return result
        except Exception as exc:  # noqa: BLE001
            result["detail"] = f"исключение: {exc}"
            try:
                result["dump"] = str(dump_page(page, dump_tag))
            except Exception:  # noqa: BLE001
                pass
            return result
        finally:
            ctx.close()