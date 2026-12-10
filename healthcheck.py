"""
healthcheck.py — OmniUploader
Проверка импортов (profiles_core/, sources/, uploaders/, storage/),
инициализации SQLite upload_history.db и правил ProxyRouter.

Запуск:  python healthcheck.py
Exit code: 0 — всё OK, 1 — есть FAIL.
"""
from __future__ import annotations

import importlib
import os
import subprocess
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent

# Модули, которые должны импортироваться (относительно PROJECT_ROOT)
CHECK_MODULES = [
    "profiles_core.proxy_router",
    "profiles_core.profile_manager",
    "profiles_core.fingerprint_gen",
    "sources.local_watcher",
    "sources.meta_parser",
    "uploaders.base_uploader",
    "uploaders.youtube_uploader",
    "uploaders.youtube_browser",
    "uploaders.youtube_cdp",
    "uploaders.tiktok_uploader",
    "uploaders.vk_uploader",
    "uploaders.telegram_uploader",
    "uploaders.x_uploader",
    "storage.history_db",
    "scheduler.schedule_manager",
    "scheduler.analytics_tracker",
    "run_uploader",
    "run_queue",
    "daemon_mode",
    "cli_utils",
]

RUNTIME_PACKAGES = [
    ("PySide6", "PySide6"),
    ("openpyxl", "openpyxl"),
    ("gspread", "gspread"),
    ("tweepy", "tweepy"),
    ("telethon", "telethon"),
    ("playwright", "playwright"),
]

RESULTS: list[tuple[str, bool, str]] = []


def _use_color() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    try:
        return sys.stdout.isatty()
    except Exception:
        return False


def ok(label: str, detail: str = "") -> None:
    RESULTS.append((label, True, detail))
    if _use_color():
        print(f"\033[92m[OK]\033[0m   {label}" + (f" — {detail}" if detail else ""))
    else:
        print(f"[OK]   {label}" + (f" — {detail}" if detail else ""))


def fail(label: str, detail: str = "") -> None:
    RESULTS.append((label, False, detail))
    if _use_color():
        print(f"\033[91m[FAIL]\033[0m {label}" + (f" — {detail}" if detail else ""))
    else:
        print(f"[FAIL] {label}" + (f" — {detail}" if detail else ""))


def check_module(name: str) -> None:
    """Импортирует модуль в subprocess с cwd=PROJECT_ROOT (изолированно)."""
    code = (
        "import importlib; "
        f"importlib.import_module({name!r}); print('IMPORT_OK')"
    )
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=60,
        )
        if proc.returncode == 0 and "IMPORT_OK" in proc.stdout:
            ok(name)
        else:
            lines = (proc.stderr or proc.stdout).strip().splitlines()
            reason = lines[-1] if lines else f"exit code {proc.returncode}"
            fail(name, reason[:160])
    except subprocess.TimeoutExpired:
        fail(name, "timeout (60s)")
    except Exception as e:
        fail(name, str(e)[:160])


def check_sqlite() -> None:
    """Инициализация HistoryDB на временном файле + запись/чтение."""
    try:
        sys.path.insert(0, str(PROJECT_ROOT))
        from storage.history_db import HistoryDB
    except Exception as e:
        fail("SQLite upload_history.db", f"import HistoryDB: {e}")
        return

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test_upload_history.db"
        try:
            db = HistoryDB(db_path=str(db_path))
            h = "test_hash_" + "a" * 16
            db.record_upload(h, "test.mp4", "AD_Archive", "youtube", "success", "https://x")
            assert db.is_uploaded(h, "youtube"), "is_uploaded returned False"
            assert not db.is_uploaded(h, "tiktok"), "tiktok should be not uploaded"
            stats = db.get_stats()
            db.close()
            ok("SQLite upload_history.db",
               f"init + record + query OK (stats: {stats})")
        except Exception as e:
            fail("SQLite upload_history.db", f"{type(e).__name__}: {e}")


def check_proxy_router() -> None:
    """Правила ProxyRouter: vk — без прокси; youtube/tiktok — ProxyRequiredError."""
    try:
        sys.path.insert(0, str(PROJECT_ROOT))
        from profiles_core.proxy_router import (
            ProxyRouter, ProxyRequiredError,
        )
    except Exception as e:
        fail("ProxyRouter", f"import: {e}")
        return

    # vk — строго без прокси
    try:
        router = ProxyRouter()  # без прокси — не должно влиять на vk
        s = router.get_session("vk")
        if s.trust_env is False and s.proxies.get("http") is None \
                and s.proxies.get("https") is None:
            ok("ProxyRouter: vk → direct (no proxy)",
               "trust_env=False, proxies={'http': None, 'https': None}")
        else:
            fail("ProxyRouter: vk → direct (no proxy)",
                 f"trust_env={s.trust_env}, proxies={s.proxies}")
    except Exception as e:
        fail("ProxyRouter: vk → direct (no proxy)", f"{type(e).__name__}: {e}")

    # youtube / tiktok — без прокси → ProxyRequiredError
    for platform in ("youtube", "tiktok"):
        label = f"ProxyRouter: {platform} → ProxyRequiredError (no proxy)"
        try:
            router = ProxyRouter()  # пустой список прокси
            router.get_session(platform)
            fail(label, "no exception raised — IP leak risk!")
        except ProxyRequiredError:
            ok(label)
        except Exception as e:
            fail(label, f"wrong exception: {type(e).__name__}: {e}")

    # Жёсткая привязка профиль→прокси: профиль работает ТОЛЬКО через свою прокси
    try:
        from profiles_core.proxy_router import ProxyConfig
        router = ProxyRouter()
        p1 = ProxyConfig(scheme="socks5", host="1.2.3.4", port=1080, id="px-1")
        router.set_profile_proxy("prof_a", p1)
        # youtube без привязки → ProxyRequiredError
        try:
            router.get_session("youtube", profile_id="prof_b")
            fail("ProxyRouter: profile binding → ProxyRequiredError (no binding)",
                 "no exception — случайная прокси использована?!")
        except ProxyRequiredError:
            ok("ProxyRouter: profile binding → ProxyRequiredError (no binding)")
        # VK с привязанной прокси профиля → всё равно напрямую
        s = router.session_for_profile("prof_a", "vk")
        if s.trust_env is False and s.proxies.get("http") is None:
            ok("ProxyRouter: VK profile proxy ignored → direct")
        else:
            fail("ProxyRouter: VK profile proxy ignored → direct",
                 f"trust_env={s.trust_env}, proxies={s.proxies}")
    except Exception as e:
        fail("ProxyRouter: profile binding", f"{type(e).__name__}: {e}")

    # Уникальный клиент профиля: клиент + прокси профиля (session_for_profile)
    # (живучесть не проверяем — проверяем маршрут: UA клиента + прокси профиля)
    try:
        from profiles_core.proxy_router import ProxyConfig
        from profiles_core.profile_client import ProfileClient
        router = ProxyRouter()
        router.set_profile_proxy("prof_x", ProxyConfig(scheme="socks5", host="5.6.7.8", port=1080, id="px-2"))
        client = ProfileClient(profile_id="prof_x", user_agent="TestAgent/1.0",
                               timeout=(5, 15), upload_timeout=(9, 99))
        # VK с клиентом — UA клиента, прокси нет (vk — напрямую, даже с привязкой)
        s2 = router.session_for_profile("prof_x", "vk", client=client)
        if s2.headers.get("User-Agent") == "TestAgent/1.0" and s2.proxies.get("http") is None:
            ok("ProxyRouter: session_for_profile VK → client UA, direct")
        else:
            fail("ProxyRouter: session_for_profile VK → client UA, direct",
                 f"UA={s2.headers.get('User-Agent')}, proxies={s2.proxies}")
        # youtube с клиентом — UA клиента; прокси профиля применяется, только
        # если жива (фейковый IP → DEAD → ProxyRequiredError — это ОК)
        try:
            s = router.session_for_profile("prof_x", "youtube", client=client)
            ua_ok = s.headers.get("User-Agent") == "TestAgent/1.0"
            px_ok = "socks5h" in str(s.proxies.get("http"))
            if ua_ok and px_ok:
                ok("ProxyRouter: session_for_profile YT → client UA + profile proxy")
            else:
                fail("ProxyRouter: session_for_profile YT → client UA + profile proxy",
                     f"UA={s.headers.get('User-Agent')}, proxies={s.proxies}")
        except ProxyRequiredError:
            ok("ProxyRouter: session_for_profile YT → ProxyRequiredError (dead proxy)")
        except Exception as e:
            fail("ProxyRouter: session_for_profile YT", f"{type(e).__name__}: {e}")
    except Exception as e:
        fail("ProxyRouter: session_for_profile", f"{type(e).__name__}: {e}")


def check_runtime_packages() -> None:
    """Проверяет, что все runtime-пакеты импортируются."""
    for label, mod in RUNTIME_PACKAGES:
        code = (
            "import importlib; "
            f"importlib.import_module({mod!r}); print('PKG_OK')"
        )
        try:
            proc = subprocess.run(
                [sys.executable, "-c", code],
                capture_output=True, text=True, timeout=30,
            )
            if proc.returncode == 0 and "PKG_OK" in proc.stdout:
                ok(f"pkg: {label}")
            else:
                err = (proc.stderr or proc.stdout).strip().splitlines()
                reason = err[-1] if err else f"exit {proc.returncode}"
                fail(f"pkg: {label}", reason[:160])
        except Exception as e:
            fail(f"pkg: {label}", str(e)[:160])


def main() -> int:
    print("=" * 62)
    print("OmniUploader — healthcheck")
    print("=" * 62)

    print("\n--- module imports ---")
    for m in CHECK_MODULES:
        check_module(m)

    print("\n--- SQLite ---")
    check_sqlite()

    print("\n--- ProxyRouter rules ---")
    check_proxy_router()

    print("\n--- Runtime packages ---")
    check_runtime_packages()

    failed = [r for r in RESULTS if not r[1]]
    print("\n" + "=" * 62)
    if failed:
        print(f"RESULT: {len(RESULTS) - len(failed)} OK, {len(failed)} FAIL")
        for label, _, detail in failed:
            print(f"  ✗ {label}: {detail}")
        print("=" * 62)
        return 1
    print("RESULT: all checks passed ✔")
    print("=" * 62)
    return 0


if __name__ == "__main__":
    sys.exit(main())
