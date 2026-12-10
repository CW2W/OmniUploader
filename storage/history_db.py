"""
storage/history_db.py
Спринт 2 — OmniUploader

Лёгкая SQLite-база upload_history.db для отслеживания загрузок.
Таблица `uploads` предотвращает повторную загрузку одного и того же файла
(по file_hash + platform).

Использование:
    from storage.history_db import HistoryDB
    db = HistoryDB()
    if db.is_uploaded("abc123hash", "youtube"):
        print("Already uploaded, skip.")
    else:
        db.record_upload("abc123hash", "video.mp4", "AD_Archive", "youtube", "success", "https://youtu.be/...")
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Путь к БД
# ---------------------------------------------------------------------------
DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "upload_history.db"

# ---------------------------------------------------------------------------
# SQL
# ---------------------------------------------------------------------------
_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS uploads (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    file_hash    TEXT    NOT NULL,
    filename     TEXT    NOT NULL,
    profile_name TEXT    NOT NULL,
    platform     TEXT    NOT NULL,
    status       TEXT    NOT NULL DEFAULT 'pending',
    url          TEXT,
    uploaded_at  TEXT    NOT NULL,
    error        TEXT,
    UNIQUE (file_hash, profile_name, platform)
);
"""

_CREATE_INDEX = """
CREATE INDEX IF NOT EXISTS idx_uploads_hash_profile_platform
    ON uploads (file_hash, profile_name, platform);
"""

_CREATE_INDEX2 = """
CREATE INDEX IF NOT EXISTS idx_uploads_profile
    ON uploads (profile_name);
"""

_CREATE_INDEX3 = """
CREATE INDEX IF NOT EXISTS idx_uploads_uploaded_at
    ON uploads (uploaded_at);
"""


# ---------------------------------------------------------------------------
# HistoryDB
# ---------------------------------------------------------------------------
class HistoryDB:
    """
    Тред-безопасная SQLite-база истории загрузок.

    Поддерживаемые статусы:
      - pending   — загрузка начата
      - success   — успешно загружено
      - failed    — ошибка загрузки
      - skipped   — пропущено (уже загружено ранее)
    """

    def __init__(self, db_path: str | Path | None = None):
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._init_schema()

    # ------------------------------------------------------------------
    # Подключение (thread-local)
    # ------------------------------------------------------------------
    @property
    def _conn(self) -> sqlite3.Connection:
        """Возвращает thread-local соединение."""
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            self._local.conn = conn
        return conn

    def _init_schema(self) -> None:
        """Создаёт таблицы и индексы если их ещё нет."""
        with self._transaction() as cur:
            cur.execute(_CREATE_TABLE)
            cur.execute(_CREATE_INDEX)
            cur.execute(_CREATE_INDEX2)
            cur.execute(_CREATE_INDEX3)

    @contextmanager
    def _transaction(self):
        """Контекстный менеджер для транзакции."""
        cur = self._conn.cursor()
        try:
            yield cur
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        finally:
            cur.close()

    # ------------------------------------------------------------------
    # Проверка
    # ------------------------------------------------------------------
    def is_uploaded(self, file_hash: str, platform: str, profile_name: str = "") -> bool:
        """
        Возвращает True если файл с данным хешем уже успешно загружен
        на указанную платформу (опционально для конкретного профиля).

        Если profile_name указан — проверяет только для этого профиля.
        Если не указан — проверяет для ЛЮБОГО профиля (совместимость).
        """
        cur = self._conn.cursor()
        if profile_name:
            cur.execute(
                "SELECT 1 FROM uploads WHERE file_hash = ? AND platform = ? AND profile_name = ? AND status = 'success' LIMIT 1",
                (file_hash, platform.lower(), profile_name),
            )
        else:
            cur.execute(
                "SELECT 1 FROM uploads WHERE file_hash = ? AND platform = ? AND status = 'success' LIMIT 1",
                (file_hash, platform.lower()),
            )
        row = cur.fetchone()
        cur.close()
        return row is not None

    def can_retry(self, file_hash: str, platform: str, profile_name: str) -> bool:
        """
        Возвращает True если задачу можно повторно выполнить:
        либо записи нет, либо последняя попытка была неудачной (failed/retry).
        """
        cur = self._conn.cursor()
        cur.execute(
            "SELECT status FROM uploads WHERE file_hash = ? AND platform = ? AND profile_name = ? ORDER BY uploaded_at DESC LIMIT 1",
            (file_hash, platform.lower(), profile_name),
        )
        row = cur.fetchone()
        cur.close()
        if row is None:
            return True  # никогда не загружался — можно
        status = row["status"]
        return status in ("failed", "retry", "pending")  # можно ретраить неуспешные

    def get_upload(self, file_hash: str, platform: str, profile_name: str = "") -> Optional[dict]:
        """Возвращает запись о последней загрузке файла на платформе (опционально для профиля)."""
        cur = self._conn.cursor()
        if profile_name:
            cur.execute(
                "SELECT * FROM uploads WHERE file_hash = ? AND platform = ? AND profile_name = ? ORDER BY uploaded_at DESC LIMIT 1",
                (file_hash, platform.lower(), profile_name),
            )
        else:
            cur.execute(
                "SELECT * FROM uploads WHERE file_hash = ? AND platform = ? ORDER BY uploaded_at DESC LIMIT 1",
                (file_hash, platform.lower()),
            )
        row = cur.fetchone()
        cur.close()
        if row is None:
            return None
        return dict(row)

    # ------------------------------------------------------------------
    # Запись
    # ------------------------------------------------------------------
    def record_upload(
        self,
        file_hash: str,
        filename: str,
        profile_name: str,
        platform: str,
        status: str = "success",
        url: Optional[str] = None,
        error: Optional[str] = None,
    ) -> int:
        """
        Записывает результат загрузки. Использует INSERT OR REPLACE
        для тройки (file_hash, profile_name, platform).
        Разные профили могут загружать один и тот же файл на одну платформу.

        Returns:
            rowid записи.
        """
        now = datetime.utcnow().isoformat()
        with self._transaction() as cur:
            cur.execute(
                """
                INSERT OR REPLACE INTO uploads
                    (file_hash, filename, profile_name, platform, status, url, uploaded_at, error)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (file_hash, filename, profile_name, platform.lower(), status, url, now, error),
            )
            rowid = cur.lastrowid

        logger.debug(
            "HistoryDB: recorded upload hash=%s profile=%s platform=%s status=%s rowid=%d",
            file_hash[:12], profile_name, platform, status, rowid,
        )
        return rowid

    # ------------------------------------------------------------------
    # Запросы
    # ------------------------------------------------------------------
    def get_uploads_for_profile(self, profile_name: str, limit: int = 100) -> list[dict]:
        """Возвращает последние загрузки для профиля."""
        cur = self._conn.cursor()
        cur.execute(
            "SELECT * FROM uploads WHERE profile_name = ? ORDER BY uploaded_at DESC LIMIT ?",
            (profile_name, limit),
        )
        rows = [dict(r) for r in cur.fetchall()]
        cur.close()
        return rows

    def get_uploads_for_platform(self, platform: str, limit: int = 100) -> list[dict]:
        """Возвращает последние загрузки для платформы."""
        cur = self._conn.cursor()
        cur.execute(
            "SELECT * FROM uploads WHERE platform = ? ORDER BY uploaded_at DESC LIMIT ?",
            (platform.lower(), limit),
        )
        rows = [dict(r) for r in cur.fetchall()]
        cur.close()
        return rows

    def get_stats(self) -> dict:
        """Возвращает статистику по загрузкам."""
        cur = self._conn.cursor()

        cur.execute("SELECT COUNT(*) as total FROM uploads")
        total = cur.fetchone()["total"]

        cur.execute("SELECT status, COUNT(*) as cnt FROM uploads GROUP BY status")
        by_status = {row["status"]: row["cnt"] for row in cur.fetchall()}

        cur.execute("SELECT platform, COUNT(*) as cnt FROM uploads GROUP BY platform")
        by_platform = {row["platform"]: row["cnt"] for row in cur.fetchall()}

        cur.execute("SELECT profile_name, COUNT(*) as cnt FROM uploads GROUP BY profile_name")
        by_profile = {row["profile_name"]: row["cnt"] for row in cur.fetchall()}

        cur.execute("SELECT MIN(uploaded_at) as first, MAX(uploaded_at) as last FROM uploads")
        range_row = cur.fetchone()

        cur.close()

        return {
            "total": total,
            "by_status": by_status,
            "by_platform": by_platform,
            "by_profile": by_profile,
            "first_upload": range_row["first"],
            "last_upload": range_row["last"],
        }

    # ------------------------------------------------------------------
    # Очистка
    # ------------------------------------------------------------------
    def clear_profile(self, profile_name: str) -> int:
        """Удаляет все записи для профиля. Возвращает число удалённых строк."""
        with self._transaction() as cur:
            cur.execute("DELETE FROM uploads WHERE profile_name = ?", (profile_name,))
            deleted = cur.rowcount
        logger.info("HistoryDB: cleared %d records for profile '%s'", deleted, profile_name)
        return deleted

    def clear_all(self) -> int:
        """Удаляет ВСЕ записи. Осторожно!"""
        with self._transaction() as cur:
            cur.execute("DELETE FROM uploads")
            deleted = cur.rowcount
        logger.warning("HistoryDB: cleared ALL records (%d rows)", deleted)
        return deleted

    # ------------------------------------------------------------------
    # Утилиты
    # ------------------------------------------------------------------
    @staticmethod
    def compute_file_hash(filepath: str | Path, chunk_size: int = 1024 * 1024) -> str:
        """
        Вычисляет SHA-256 хеш файла (поблочно, для больших файлов).
        """
        sha256 = hashlib.sha256()
        filepath = Path(filepath)
        with open(filepath, "rb") as f:
            while chunk := f.read(chunk_size):
                sha256.update(chunk)
        return sha256.hexdigest()

    def close(self) -> None:
        """Закрывает текущее thread-local соединение."""
        conn = getattr(self._local, "conn", None)
        if conn:
            conn.close()
            self._local.conn = None

    def __enter__(self) -> "HistoryDB":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"HistoryDB(path={self.db_path!r})"
