"""
profiles_core/profile_manager.py
Спринт 2 — OmniUploader

CRUD для профилей OmniUploader.
Каждый профиль хранится в .\\profiles\\<name>\\:
  - config.json       — основная конфигурация
  - fingerprint.json  — цифровой отпечаток (см. fingerprint_gen.py)
  - browser_data\\     — данные браузера (cookies, localStorage и т.д.)
"""

from __future__ import annotations

import json
import logging
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Константы
# ---------------------------------------------------------------------------
PROFILES_ROOT = Path(__file__).resolve().parent.parent / "profiles"
VALID_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_\-]{1,63}$")

# ---------------------------------------------------------------------------
# Исключения
# ---------------------------------------------------------------------------
class ProfileError(Exception):
    """Базовое исключение для профилей."""


class ProfileNotFoundError(ProfileError):
    pass


class ProfileExistsError(ProfileError):
    pass


class InvalidProfileNameError(ProfileError):
    pass


# ---------------------------------------------------------------------------
# Dataclass
# ---------------------------------------------------------------------------
@dataclass
class ProfileConfig:
    """Конфигурация одного профиля."""
    name: str
    description: str = ""
    platforms: list[str] = field(default_factory=lambda: ["youtube", "tiktok", "vk"])
    proxy_scheme: str = "socks5"
    proxy_host: str = ""
    proxy_port: int = 0
    proxy_username: str = ""
    proxy_password: str = ""
    proxy_country: str = ""
    auto_upload: bool = False
    upload_delay_min_sec: int = 5
    upload_delay_max_sec: int = 30
    created_at: str = field(default_factory=lambda: datetime.utcnow().isoformat())
    updated_at: str = field(default_factory=lambda: datetime.utcnow().isoformat())

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "platforms": self.platforms,
            "proxy": {
                "scheme": self.proxy_scheme,
                "host": self.proxy_host,
                "port": self.proxy_port,
                "username": self.proxy_username,
                "password": self.proxy_password,
                "country": self.proxy_country,
            },
            "auto_upload": self.auto_upload,
            "upload_delay": {"min_sec": self.upload_delay_min_sec, "max_sec": self.upload_delay_max_sec},
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ProfileConfig":
        proxy = data.get("proxy", {})
        delay = data.get("upload_delay", {})
        return cls(
            name=data["name"],
            description=data.get("description", ""),
            platforms=data.get("platforms", ["youtube", "tiktok", "vk"]),
            proxy_scheme=proxy.get("scheme", "socks5"),
            proxy_host=proxy.get("host", ""),
            proxy_port=int(proxy.get("port", 0)),
            proxy_username=proxy.get("username", ""),
            proxy_password=proxy.get("password", ""),
            proxy_country=proxy.get("country", ""),
            auto_upload=data.get("auto_upload", False),
            upload_delay_min_sec=int(delay.get("min_sec", 5)),
            upload_delay_max_sec=int(delay.get("max_sec", 30)),
            created_at=data.get("created_at", ""),
            updated_at=data.get("updated_at", ""),
        )


# ---------------------------------------------------------------------------
# ProfileManager
# ---------------------------------------------------------------------------
class ProfileManager:
    """
    CRUD-менеджер профилей OmniUploader.

    Структура на диске:
        profiles/
            AD_Archive/
                config.json
                fingerprint.json
                browser_data/
            BC_Archive/
                ...
    """

    def __init__(self, profiles_root: str | Path | None = None):
        self.root = Path(profiles_root) if profiles_root else PROFILES_ROOT
        self.root.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # CREATE
    # ------------------------------------------------------------------
    def create(
        self,
        name: str,
        description: str = "",
        platforms: Optional[list[str]] = None,
        proxy_scheme: str = "socks5",
        proxy_host: str = "",
        proxy_port: int = 0,
        proxy_username: str = "",
        proxy_password: str = "",
        proxy_country: str = "",
    ) -> Path:
        """
        Создаёт новый профиль.

        Returns:
            Path к каталогу профиля.

        Raises:
            InvalidProfileNameError, ProfileExistsError
        """
        self._validate_name(name)
        profile_dir = self.root / name

        if profile_dir.exists():
            raise ProfileExistsError(f"Profile '{name}' already exists at {profile_dir}")

        # Создаём структуру
        profile_dir.mkdir(parents=True, exist_ok=True)
        (profile_dir / "browser_data").mkdir(exist_ok=True)

        cfg = ProfileConfig(
            name=name,
            description=description,
            platforms=platforms or ["youtube", "tiktok", "vk"],
            proxy_scheme=proxy_scheme,
            proxy_host=proxy_host,
            proxy_port=proxy_port,
            proxy_username=proxy_username,
            proxy_password=proxy_password,
            proxy_country=proxy_country,
        )

        self._write_config(profile_dir, cfg)

        # Генерируем fingerprint (подбираем страну из прокси если задана)
        from .fingerprint_gen import ensure_fingerprint
        ensure_fingerprint(profile_dir, country=proxy_country or None)

        logger.info("ProfileManager: created profile '%s' at %s", name, profile_dir)
        return profile_dir

    # ------------------------------------------------------------------
    # READ
    # ------------------------------------------------------------------
    def list_profiles(self) -> list[str]:
        """Возвращает список имён профилей (только валидные каталоги)."""
        names = []
        for entry in sorted(self.root.iterdir()):
            if entry.is_dir() and (entry / "config.json").exists():
                names.append(entry.name)
        return names

    def get(self, name: str) -> dict:
        """
        Возвращает полный словарь профиля: config + fingerprint + метаданные.

        Raises:
            ProfileNotFoundError
        """
        profile_dir = self._resolve_dir(name)
        cfg_data = self._read_config(profile_dir)

        # Fingerprint
        fp_path = profile_dir / "fingerprint.json"
        fingerprint = None
        if fp_path.exists():
            try:
                fingerprint = json.loads(fp_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                fingerprint = None

        # Статистика browser_data
        bd = profile_dir / "browser_data"
        bd_size = 0
        bd_files = 0
        if bd.is_dir():
            for f in bd.rglob("*"):
                if f.is_file():
                    bd_files += 1
                    bd_size += f.stat().st_size

        return {
            "config": cfg_data,
            "fingerprint": fingerprint,
            "path": str(profile_dir),
            "browser_data": {"files": bd_files, "size_bytes": bd_size},
        }

    def get_config(self, name: str) -> ProfileConfig:
        """Возвращает ProfileConfig объекта."""
        profile_dir = self._resolve_dir(name)
        data = self._read_config(profile_dir)
        return ProfileConfig.from_dict(data)

    # ------------------------------------------------------------------
    # UPDATE
    # ------------------------------------------------------------------
    def update(self, name: str, **kwargs) -> ProfileConfig:
        """
        Обновляет поля конфигурации профиля.
        Поддерживаемые kwargs: description, platforms, proxy_scheme, proxy_host,
        proxy_port, proxy_username, proxy_password, proxy_country,
        auto_upload, upload_delay_min_sec, upload_delay_max_sec
        """
        profile_dir = self._resolve_dir(name)
        cfg = ProfileConfig.from_dict(self._read_config(profile_dir))

        # Применяем изменения
        mapping = {
            "description": "description",
            "platforms": "platforms",
            "proxy_scheme": "proxy_scheme",
            "proxy_host": "proxy_host",
            "proxy_port": "proxy_port",
            "proxy_username": "proxy_username",
            "proxy_password": "proxy_password",
            "proxy_country": "proxy_country",
            "auto_upload": "auto_upload",
            "upload_delay_min_sec": "upload_delay_min_sec",
            "upload_delay_max_sec": "upload_delay_max_sec",
        }
        for key, attr in mapping.items():
            if key in kwargs and kwargs[key] is not None:
                setattr(cfg, attr, kwargs[key])

        cfg.updated_at = datetime.utcnow().isoformat()
        self._write_config(profile_dir, cfg)
        logger.info("ProfileManager: updated profile '%s'", name)
        return cfg

    # ------------------------------------------------------------------
    # DELETE
    # ------------------------------------------------------------------
    def delete(self, name: str, force: bool = False) -> bool:
        """
        Удаляет профиль (каталог со всем содержимым).

        Args:
            name: имя профиля.
            force: если False — бросает ошибку если профиль содержит browser_data
                   с файлами (защита от случайного удаления).

        Raises:
            ProfileNotFoundError
        """
        profile_dir = self._resolve_dir(name)

        if not force:
            bd = profile_dir / "browser_data"
            if bd.is_dir() and any(bd.rglob("*")):
                raise ProfileError(
                    f"Profile '{name}' has browser_data. Use force=True to delete."
                )

        shutil.rmtree(profile_dir)
        logger.info("ProfileManager: deleted profile '%s'", name)
        return True

    # ------------------------------------------------------------------
    # Утилиты
    # ------------------------------------------------------------------
    def profile_dir(self, name: str) -> Path:
        """Возвращает Path каталога профиля (без проверки существования)."""
        return self.root / name

    def browser_data_dir(self, name: str) -> Path:
        """Возвращает Path к browser_data каталогу."""
        return self.root / name / "browser_data"

    @staticmethod
    def _validate_name(name: str) -> None:
        if not VALID_NAME_RE.match(name):
            raise InvalidProfileNameError(
                f"Invalid profile name '{name}'. "
                "Must start with a letter, contain only [A-Za-z0-9_-], 2-64 chars."
            )

    def _resolve_dir(self, name: str) -> Path:
        d = self.root / name
        if not d.is_dir():
            raise ProfileNotFoundError(f"Profile '{name}' not found at {d}")
        return d

    @staticmethod
    def _read_config(profile_dir: Path) -> dict:
        cfg_path = profile_dir / "config.json"
        if not cfg_path.exists():
            raise ProfileNotFoundError(f"config.json missing in {profile_dir}")
        try:
            return json.loads(cfg_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise ProfileError(f"Corrupt config.json in {profile_dir}: {e}") from e

    @staticmethod
    def _write_config(profile_dir: Path, cfg: ProfileConfig) -> None:
        cfg_path = profile_dir / "config.json"
        cfg_path.write_text(
            json.dumps(cfg.to_dict(), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    # ------------------------------------------------------------------
    # Быстрое создание типовых профилей
    # ------------------------------------------------------------------
    @classmethod
    def create_default_profiles(
        cls,
        profiles_root: str | Path | None = None,
        proxy_scheme: str = "socks5",
        proxy_host: str = "",
        proxy_port: int = 0,
        proxy_username: str = "",
        proxy_password: str = "",
        proxy_country: str = "US",
    ) -> "ProfileManager":
        """
        Создаёт менеджер и три стандартных профиля:
        AD_Archive, BC_Archive, LH_Archive.
        Существующие не перезаписываются.
        """
        mgr = cls(profiles_root=profiles_root)
        defaults = [
            ("AD_Archive", "Archive — AD platform uploads"),
            ("BC_Archive", "Archive — BC platform uploads"),
            ("LH_Archive", "Archive — LH platform uploads"),
        ]
        for name, desc in defaults:
            try:
                mgr.create(
                    name=name,
                    description=desc,
                    proxy_scheme=proxy_scheme,
                    proxy_host=proxy_host,
                    proxy_port=proxy_port,
                    proxy_username=proxy_username,
                    proxy_password=proxy_password,
                    proxy_country=proxy_country,
                )
            except (ProfileExistsError, InvalidProfileNameError):
                pass
        return mgr
