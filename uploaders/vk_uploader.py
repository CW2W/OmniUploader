"""
uploaders/vk_uploader.py
Спринт 3 — OmniUploader (финальная версия)

VK: видео в видеотеку (новый поток video.save -> POST video_file, 2025/2026;
при недоступности — старый поток getUploadUrl -> save), клипы (shortVideo.create
с fallback на video.save при отсутствии прав), стена (wall.post, гарантированно
непустой message, publish_date — отложенная публикация, donut_paid_duration +
donut_level_id — донат-запись), донат-видео в видеотеке (privacy_view="donut").
Донат-видео (vk_donation.py): метка meta["donation"] / конфиг vk_donation ->
wall.post donut_paid_duration (только донаты; таймер 1..7 дней, после которого
запись автоматически открывается для всех) и/или privacy_view="donut" у видео
в видеотеке; wall.edit — смена таймера; wall.getById(fields="donut") — статус.
Пул токенов (vk_tokens) с fallback на следующий живой токен.
Сессия: по умолчанию прямой выход (vk_use_proxy=false, trust_env=False,
proxies=None); при vk_use_proxy=true — только прокси данного профиля.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

import requests

from .base_uploader import BaseUploader, UploadResult, UploadError
from .vk_api import (
    VK_API_BASE,
    VK_API_VERSION,
    VK_AUTH_ERROR_CODES,
    API_TIMEOUT,
    UPLOAD_TIMEOUT,
    MAX_WALL_MESSAGE,
    MAX_CLIP_DURATION_SEC,
    CLIP_ENCODE_POLL_SEC,
    _vk_error,
)
from .vk_wall_manager import VKWallManager
from .vk_donation import (
    DonationPolicyError,
    normalize_duration,
    resolve_donation_policy,
)

logger = logging.getLogger(__name__)

class VKUploader(BaseUploader, VKWallManager):
    """VK видео/клипы/стена. PLATFORM="vk" — ключ в profiles.json и в истории.
    Управление записями стены/донат-операции — mixin VKWallManager."""

    PLATFORM = "vk"
    API_BASE = VK_API_BASE
    MAX_FILE_SIZE_MB = 4096
    MAX_DURATION_SEC = 12 * 3600
    PROXY_STRICT = False

    # ------------------------------------------------------------------
    # Сессия
    # ------------------------------------------------------------------
    def _get_vk_session(self, profile_config: dict) -> requests.Session:
        """
        vk_use_proxy: false (по умолчанию) — прямой выход: trust_env=False,
        proxies=None (ни окружение, ни чужие прокси).
        vk_use_proxy: true — ТОЛЬКО прокси данного профиля (жёсткая привязка
        profile.proxy_id; никакой пула); мёртвая/отсутствует — UploadError.
        Личность профиля (UA/заголовки) — из уникального клиента профиля.
        """
        vk_cfg = self._get_platform_config(profile_config)
        use_proxy = vk_cfg.get("vk_use_proxy", vk_cfg.get("use_proxy", False))
        pid = str(profile_config.get("id", ""))
        client = self._get_profile_client(profile_config)
        session = requests.Session()
        session.headers.update(client.headers() if client else {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
        })
        if use_proxy and self.proxy_router is not None:
            proxy_cfg = self.proxy_router.get_profile_proxy(pid)
            if proxy_cfg is None:
                raise UploadError(
                    f"vk_use_proxy=true, но профиль '{pid}' не привязан к прокси "
                    "(proxy_id в configs/profiles.json)",
                    platform=self.PLATFORM,
                )
            result = self.proxy_router.check_proxy(proxy_cfg)
            if not result.is_alive:
                raise UploadError(
                    f"vk_use_proxy=true, но прокси профиля '{pid}' ({proxy_cfg}) DEAD: {result.error}",
                    platform=self.PLATFORM,
                )
            session.trust_env = False
            session.proxies = {"http": proxy_cfg.url, "https": proxy_cfg.url}
            logger.info("VK: профиль '%s' — прокси %s", pid, proxy_cfg.url)
        else:
            session.trust_env = False
            session.proxies = {"http": None, "https": None}
        return session

    # ------------------------------------------------------------------
    # Токены (пул)
    # ------------------------------------------------------------------
    def _get_tokens(self, vk_cfg: dict) -> list:
        for key in ("vk_tokens", "tokens", "vk_token_list"):
            val = vk_cfg.get(key)
            if isinstance(val, list) and val:
                return [str(t) for t in val if t]
        for key in ("vk_access_token", "token"):
            val = vk_cfg.get(key)
            if val:
                return [str(val)]
        return []

    @staticmethod
    def _get_group_id(vk_cfg: dict) -> int:
        val = vk_cfg.get("vk_group_id", vk_cfg.get("group_id", 0))
        try:
            return int(val)
        except (TypeError, ValueError):
            return 0

    # ------------------------------------------------------------------
    # HTTP-обёртки (params/data вместо f-string — кириллица кодируется)
    # ------------------------------------------------------------------
    def _vk_get(self, session, method: str, params: dict, token: str) -> dict:
        return session.get(
            f"{VK_API_BASE}/{method}",
            params={"access_token": token, "v": VK_API_VERSION, **params},
            timeout=API_TIMEOUT,
        ).json()

    def _vk_post(self, session, method: str, data: dict, token: str) -> dict:
        return session.post(
            f"{VK_API_BASE}/{method}",
            data={"access_token": token, "v": VK_API_VERSION, **data},
            timeout=API_TIMEOUT,
        ).json()

    def _live_token(self, session, vk_cfg: dict) -> str:
        """Первый живой токен пула (users.get); пустая строка, если все мертвы."""
        for tok in self._get_tokens(vk_cfg):
            try:
                data = self._vk_get(session, "users.get", {"user_ids": 0}, tok)
                if _vk_error(data)[0]:
                    return tok
            except Exception:
                continue
        return ""

    # ------------------------------------------------------------------
    # validate_auth
    # ------------------------------------------------------------------
    def validate_auth(self, profile_config: dict) -> bool:
        """users.get + groups.getById (is_admin) по каждому токену пула."""
        vk_cfg = self._get_platform_config(profile_config)
        tokens = self._get_tokens(vk_cfg)
        group_id = self._get_group_id(vk_cfg)
        if not tokens:
            logger.warning("VK: no tokens in profile config")
            return False
        try:
            session = self._get_vk_session(profile_config)
        except UploadError as e:
            logger.warning("VK: session error: %s", e)
            return False
        for i, tok in enumerate(tokens):
            try:
                data = self._vk_get(session, "users.get", {"user_ids": 0}, tok)
                ok, err, _code = _vk_error(data)
                if not ok:
                    logger.warning("VK: token %d invalid: %s", i, err)
                    continue
                first_name = data["response"][0].get("first_name", "?")
                if group_id:
                    gdata = self._vk_get(session, "groups.getById", {"group_ids": group_id}, tok)
                    gok, gerr, _ = _vk_error(gdata)
                    if not gok or not gdata.get("response"):
                        logger.warning("VK: token %d: no access to group %d: %s", i, group_id, gerr)
                        continue
                    _resp = gdata["response"]
                    groups = _resp.get("groups", []) if isinstance(_resp, dict) else _resp
                    if not groups:
                        logger.warning("VK: token %d: group %d not found in response", i, group_id)
                        continue
                    is_admin = groups[0].get("is_admin", False)
                    if not is_admin:
                        logger.warning("VK: token %d (%s) is NOT admin of group %d", i, first_name, group_id)
                        continue
                logger.info("VK: auth OK — token %d (%s), group %d admin=%s",
                            i, first_name, group_id, bool(is_admin))
                return True
            except Exception as e:
                logger.warning("VK: token %d check error: %s", i, e)
        return False

    # ------------------------------------------------------------------
    # upload_file
    # ------------------------------------------------------------------
    def upload_file(self, video_path, meta, profile_config) -> UploadResult:
        start = time.monotonic()
        path = Path(video_path)
        self._check_file_size(path)
        meta = self._apply_style(meta, profile_config)
        vk_cfg = self._get_platform_config(profile_config)
        group_id = self._get_group_id(vk_cfg)
        if not group_id:
            return self._build_result(False, error="No VK group_id in profile config")
        mode = vk_cfg.get("vk_publish_mode", vk_cfg.get("publish_mode", "video_library"))
        try:
            if mode == "clips":
                return self._upload_clip(path, meta, vk_cfg, group_id, profile_config, start)
            if mode == "wall_post":
                return self._upload_video_with_wall(path, meta, vk_cfg, group_id, profile_config, start)
            return self._upload_video(path, meta, vk_cfg, group_id, profile_config, start)
        except UploadError as e:
            return self._build_result(False, error=f"{self.classify_error(str(e))}: {e}")
        except Exception as e:
            status = self.classify_error(str(e))
            logger.error("VK upload failed (%s): %s", status, e)
            return self._build_result(False, error=f"{status}: {e}")

    # ------------------------------------------------------------------
    # video.save (видеотека) — новый поток 2025/2026
    # ------------------------------------------------------------------
    def _upload_video(self, path, meta, vk_cfg, group_id, profile_config, start) -> UploadResult:
        """
        Актуальный поток VK (dev.vk.ru/api/upload/video-in-profile):
          video.save (name/description/group_id) -> upload_url ->
          POST video_file (multipart) -> видео обрабатывается автоматически.
        Если video.save не вернул upload_url — fallback на старый поток
        (getUploadUrl -> POST -> video.save c server/video_id/guid).
        """
        session = self._get_vk_session(profile_config)
        token = self._live_token(session, vk_cfg)
        if not token:
            return self._build_result(False, error="needs_auth: all VK tokens dead")
        title = str(meta.get("title") or path.stem)[:128]
        description = str(meta.get("description") or "")[:5000]
        save_params = {
            "group_id": group_id,
            "name": title,
            "description": description,
            "wallpost": 0,
        }
        album_id = vk_cfg.get("album_id") or meta.get("album_id")
        if album_id:
            try:
                save_params["album_id"] = int(album_id)
            except (TypeError, ValueError):
                pass
        # Донат-видео: privacy_view="donut" в видеотеке (видео только для донатов).
        # Таймер «откроется для всех» живёт не здесь, а на записи стены
        # (wall.post donut_paid_duration) — см. _wall_post.
        policy = resolve_donation_policy(meta, vk_cfg)
        if policy.enabled and policy.library_privacy_donut:
            save_params["privacy_view"] = "donut"
            logger.info("VK: видео %r — приватность видеотеки «donut» (только донаты)", title)
        save = self._vk_post(session, "video.save", save_params, token)
        ok, err, code = _vk_error(save)
        resp = save.get("response") if ok else None
        if ok and isinstance(resp, dict) and resp.get("upload_url"):
            return self._post_video_file(session, path, resp, group_id, start)
        if not ok:
            logger.warning(
                "VK video.save (new flow) failed: %s (code %s) — пробую старый поток", err, code
            )
        else:
            logger.warning("VK video.save без upload_url в ответе — пробую старый поток")
        return self._upload_video_legacy(session, token, path, meta, vk_cfg, group_id, start)

    def _post_video_file(self, session, path, resp: dict, group_id, start) -> UploadResult:
        """POST файла на upload_url из нового video.save. Обработка — автоматом."""
        upload_url = resp["upload_url"]
        video_id = resp.get("video_id")
        owner_id = resp.get("owner_id") or -group_id
        with open(path, "rb") as f:
            r = session.post(
                upload_url,
                files={"video_file": (path.name, f, "video/mp4")},
                timeout=UPLOAD_TIMEOUT,
            )
        if r.status_code != 200:
            return self._build_result(False, error=f"upload HTTP {r.status_code}")
        try:
            up = r.json()
        except ValueError:
            return self._build_result(False, error=f"upload non-JSON: {r.text[:200]}")
        if isinstance(up, dict) and up.get("error"):
            return self._build_result(False, error=f"upload error: {str(up['error'])[:200]}")
        # Новый формат: {video_hash, size, direct_link, owner_id, video_id}
        # Старый формат upload-сервера: [video_id, owner_id, ...]
        if isinstance(up, list) and len(up) >= 2:
            video_id, owner_id = up[0], up[1]
        elif isinstance(up, dict):
            video_id = up.get("video_id", video_id)
            owner_id = up.get("owner_id", owner_id)
        if not video_id:
            return self._build_result(False, error=f"upload: нет video_id в ответе {str(up)[:200]}")
        elapsed = time.monotonic() - start
        raw = up if isinstance(up, dict) else {"upload_response": up}
        return self._build_result(
            True,
            url=f"https://vk.com/video{owner_id}_{video_id}",
            video_id=str(video_id),
            elapsed=elapsed,
            raw=raw,
        )

    def _upload_video_legacy(self, session, token, path, meta, vk_cfg, group_id, start) -> UploadResult:
        """Старый поток: video.getUploadUrl -> POST файла -> video.save(server/video_id/guid)."""
        data = self._vk_get(session, "video.getUploadUrl",
                            {"group_id": group_id, "name": meta.get("title", path.stem)}, token)
        ok, err, _ = _vk_error(data)
        if not ok:
            return self._build_result(False, error=f"getUploadUrl failed: {err}")
        upload_url = data["response"]["upload_url"]
        with open(path, "rb") as f:
            files = {"file": (path.name, f, "video/mp4")}
            resp = session.post(upload_url, files=files, timeout=UPLOAD_TIMEOUT)
        if resp.status_code != 200:
            return self._build_result(False, error=f"upload_url HTTP {resp.status_code}")
        try:
            up = resp.json()
        except ValueError:
            return self._build_result(False, error="upload_url returned non-JSON")
        if not up.get("server") or not up.get("video_id"):
            return self._build_result(False, error=f"upload_url bad response: {str(up)[:200]}")
        save = self._vk_post(session, "video.save", {
            "group_id": group_id,
            "name": meta.get("title", path.stem),
            "description": meta.get("description", ""),
            "server": up["server"],
            "video_id": up["video_id"],
            "guid": up.get("guid", ""),
            "wallpost": 0,
            "privacy_view": vk_cfg.get("privacy_view", "all"),
        }, token)
        ok, err, code = _vk_error(save)
        if not ok:
            return self._build_result(False, error=f"video.save failed: {err} (code {code})")
        r = save["response"][0]
        elapsed = time.monotonic() - start
        return self._build_result(True,
                                  url=f"https://vk.com/video{r.get('owner_id', -group_id)}_{r.get('id')}",
                                  video_id=str(r.get("id", "")), elapsed=elapsed, raw=r)

    # ------------------------------------------------------------------
    # wall.post
    # ------------------------------------------------------------------
    def _wall_post(self, session, token, vk_cfg, group_id, meta, attachment=None):
        """
        Пост на стену: гарантированно непустой message (описание -> заголовок ->
        дефолт), publish_date, donut_paid_duration, from_group=1.
        Возвращает UploadResult или None (нет поста).
        """
        message = (meta.get("description") or meta.get("title") or "").strip()
        if not message:
            message = meta.get("fallback_wall_text", "Новый выпуск — смотреть в видео").strip()
        message = message[:MAX_WALL_MESSAGE]
        params = {
            "owner_id": -group_id,
            "from_group": 1,
            "message": message,
            "access_token": token,
            "v": VK_API_VERSION,
        }
        if attachment:
            params["attachments"] = attachment
        publish_date = vk_cfg.get("publish_date") or meta.get("publish_date")
        if publish_date:
            try:
                params["publish_date"] = int(publish_date)
            except (TypeError, ValueError):
                pass
        # Донат-запись: только для донатов на период donut_paid_duration, после
        # чего запись автоматически становится бесплатной для всех (-1 — никогда).
        # Хук политики: vk_donation.resolve_donation_policy (логика выбора видео
        # будет пропиана позже). Требуется включённый VK Donut в сообществе,
        # иначе wall.post вернёт ошибку 225 "Donut is disabled".
        # ВАЖНО (live 2026-12-09): donut_level_id ОБЯЗАТЕЛЕН — без него VK
        # отвечает error 100 "invalid donut level"; id уровней API не отдаёт,
        # поэтому соответствие имя->id берётся из vk_donation.levels профиля.
        # Отложенная запись (publish_date) с донатом — валидна: VK создаёт её
        # как отложенную донат-запись, которая после publish_date откроется
        # донерам на period, затем автоматически для всех (live-проверка:
        # publish_date+donut params проходят валидацию, спотыкается только level).
        policy = resolve_donation_policy(meta, vk_cfg)
        if policy.enabled:
            if policy.level_error:
                logger.error("VK wall.post: донат-публикация отклонена — %s", policy.level_error)
                return self._build_result(False, error=f"donation level: {policy.level_error}")
            params["donut_paid_duration"] = policy.duration_sec
            if policy.level_id:
                params["donut_level_id"] = policy.level_id
            logger.info("VK wall.post: запись для донатов уровня %s (id=%s) на %s (%s сек), "
                        "источник: %s", policy.level, policy.level_id,
                        policy.duration_label, policy.duration_sec, policy.source)
        resp = session.post(f"{VK_API_BASE}/wall.post", data=params, timeout=API_TIMEOUT)
        try:
            data = resp.json()
        except ValueError:
            return self._build_result(False, error=f"wall.post HTTP {resp.status_code}")
        ok, err, code = _vk_error(data)
        if not ok:
            low = err.lower()
            if code == 100 and "donut level" in low:
                if policy.enabled and policy.level_id:
                    # уровень передан, но VK его не принял — неверный id уровня
                    return self._build_result(
                        False,
                        error=(f"VK Donut: уровень {policy.level_id} не принят сообщением "
                               f"(error 100: {err}). Проверьте id уровня в "
                               f"configs/profiles.json -> vk.vk_donation.levels"))
                return self._build_result(
                    False,
                    error=("VK Donut: не указан уровень доната. Укажите уровень в метке "
                           "(meta['donation']={'duration':'3d','level':'Путник'}) или id "
                           "уровня; id уровней API не отдаёт — задайте их в "
                           "configs/profiles.json -> vk.vk_donation.levels"))
            if code == 225:
                return self._build_result(False, error="VK Donut не включён в сообществе (error 225)")
            return self._build_result(False, error=f"wall.post failed: {err}")
        post_id = data["response"].get("post_id", "")
        return {"post_id": post_id, "url": f"https://vk.com/wall-{group_id}_{post_id}"}

    # ------------------------------------------------------------------
    # VK Donut: чтение статуса, смена таймера, отложенная публикация
    # ------------------------------------------------------------------
    def post_wall(self, profile_config, meta) -> UploadResult:
        """
        Публичная публикация поста на стену группы (текст/вложения/отложка/донат).

        meta: title/description (текст поста), publish_at или publish_date
        (отложенная публикация, unix ts), donation (метка VK Donut: true/"3d"/
        "Путник"/id), attachments ("video-000000000_123" или список),
        fallback_wall_text. Донат-запись требует level (см. _wall_post).
        """
        vk_cfg = self._get_platform_config(profile_config)
        group_id = self._get_group_id(vk_cfg)
        if not group_id:
            return self._build_result(False, error="No VK group_id in profile config")
        session = self._get_vk_session(profile_config)
        token = self._live_token(session, vk_cfg)
        if not token:
            return self._build_result(False, error="needs_auth: all VK tokens dead")
        wall = self._wall_post(session, token, vk_cfg, group_id, meta,
                              attachment=meta.get("attachments"))
        if wall is None:
            return self._build_result(False, error="wall.post: post not created")
        if isinstance(wall, UploadResult) and not wall.success:
            return wall
        if not isinstance(wall, dict):
            return self._build_result(False, error=f"wall.post: неожиданный ответ {type(wall)}")
        return self._build_result(True, url=wall["url"], post_id=wall["post_id"],
                                  raw={"donation": resolve_donation_policy(meta, vk_cfg).as_dict()})

    def _upload_video_with_wall(self, path, meta, vk_cfg, group_id, profile_config, start) -> UploadResult:
        """video.save (wallpost=0) + wall.post с приложением видео."""
        video_result = self._upload_video(path, meta, vk_cfg, group_id, profile_config, start)
        if not video_result.success:
            return video_result
        session = self._get_vk_session(profile_config)
        token = self._live_token(session, vk_cfg)
        if not token:
            return self._build_result(False, error="needs_auth: token dead after video.save")
        wall = self._wall_post(session, token, vk_cfg, group_id, meta,
                               attachment=f"video{-group_id}_{video_result.video_id}")
        if wall is None:
            return video_result
        elapsed = time.monotonic() - start
        policy = resolve_donation_policy(meta, vk_cfg)
        return self._build_result(True, url=video_result.url or wall["url"],
                                  post_id=wall["post_id"], video_id=video_result.video_id,
                                  elapsed=elapsed,
                                  raw={"donation": policy.as_dict()} if policy.enabled else {})

    # ------------------------------------------------------------------
    # Клипы (shortVideo.create, fallback на video.save)
    # ------------------------------------------------------------------
    def _upload_clip(self, path, meta, vk_cfg, group_id, profile_config, start) -> UploadResult:
        """
        shortVideo.create -> POST видео_file -> shortVideo.encodeProgress ->
        shortVideo.edit (описание) -> shortVideo.publish.
        При ошибке прав/доступа — fallback на _upload_video + wall (если флаг).
        """
        duration = 0
        try:
            duration = float(meta.get("duration_sec", 0))
        except (TypeError, ValueError):
            duration = 0
        if duration and duration > MAX_CLIP_DURATION_SEC:
            logger.warning("VK clips: duration %ss exceeds clip limit, using video.save", duration)
            return self._fallback_clip_to_video(path, meta, vk_cfg, group_id, profile_config, start)
        session = self._get_vk_session(profile_config)
        token = self._live_token(session, vk_cfg)
        if not token:
            return self._build_result(False, error="needs_auth: all VK tokens dead")
        try:
            file_size = path.stat().st_size
            create = self._vk_post(session, "shortVideo.create", {
                "group_id": group_id,
                "file_size_bytes": file_size,
                "wallpost": 0,
                "title": (meta.get("title") or path.stem)[:100],
            }, token)
        except Exception as e:
            return self._fallback_clip_to_video(path, meta, vk_cfg, group_id, profile_config, start)
        ok, err, code = _vk_error(create)
        if not ok:
            logger.warning("VK shortVideo.create failed (%s), fallback to video.save", err)
            return self._fallback_clip_to_video(path, meta, vk_cfg, group_id, profile_config, start)
        cv = create["response"]
        try:
            with open(path, "rb") as f:
                resp = session.post(cv["upload_url"],
                                    files={"video_file": (path.name, f, "video/mp4")},
                                    timeout=UPLOAD_TIMEOUT)
            if resp.status_code != 200:
                raise ValueError(f"clip upload HTTP {resp.status_code}")
            up = resp.json()
        except Exception as e:
            return self._build_result(False, error=f"clip upload failed: {e}")
        try:
            for _ in range(60):
                prog = self._vk_get(session, "shortVideo.encodeProgress", {
                    "video_id": cv["video_id"], "owner_id": cv.get("owner_id", -group_id),
                    "hash": up.get("video_hash", ""),
                }, token)
                pok, perr, _ = _vk_error(prog)
                if not pok:
                    return self._build_result(False, error=f"encodeProgress: {perr}")
                status = prog["response"].get("status", "unknown")
                if status == "ready":
                    break
                if status == "error":
                    return self._build_result(False, error="clip encode error on VK side")
                time.sleep(CLIP_ENCODE_POLL_SEC)
            else:
                return self._build_result(False, error="clip encode timed out")
            desc = meta.get("description", "")[:MAX_WALL_MESSAGE]
            edit = self._vk_post(session, "shortVideo.edit", {
                "video_id": cv["video_id"], "owner_id": cv.get("owner_id", -group_id),
                "description": desc,
            }, token)
            if not _vk_error(edit)[0]:
                logger.warning("VK shortVideo.edit failed: %s (continue)", _vk_error(edit)[1])
            wallpost = 1 if vk_cfg.get("duplicate_to_wall", vk_cfg.get("vk_duplicate_to_wall", False)) else 0
            pub = self._vk_post(session, "shortVideo.publish", {
                "video_id": cv["video_id"], "owner_id": cv.get("owner_id", -group_id),
                "wallpost": wallpost, "license_agree": 1,
            }, token)
            pok, perr, _ = _vk_error(pub)
            if not pok:
                return self._build_result(False, error=f"shortVideo.publish: {perr}")
            elapsed = time.monotonic() - start
            url = f"https://vk.com/video{cv.get('owner_id', -group_id)}_{cv['video_id']}"
            return self._build_result(True, url=url, video_id=str(cv["video_id"]),
                                      elapsed=elapsed, raw=pub.get("response"))
        except UploadError:
            raise
        except Exception as e:
            logger.warning("VK clip flow error: %s, fallback to video.save", e)
            return self._fallback_clip_to_video(path, meta, vk_cfg, group_id, profile_config, start)

    def _fallback_clip_to_video(self, path, meta, vk_cfg, group_id, profile_config, start) -> UploadResult:
        """Вертикальный клип через video.save + wall.post при флаге дублирования."""
        result = self._upload_video(path, meta, vk_cfg, group_id, profile_config, start)
        if not result.success:
            return result
        if vk_cfg.get("duplicate_to_wall", vk_cfg.get("vk_duplicate_to_wall", False)):
            session = self._get_vk_session(profile_config)
            token = self._live_token(session, vk_cfg)
            if token:
                wall = self._wall_post(session, token, vk_cfg, group_id, meta,
                                       attachment=f"video{-group_id}_{result.video_id}")
                if wall and not result.success is False:
                    elapsed = time.monotonic() - start
                    return self._build_result(True, url=result.url,
                                              post_id=wall["post_id"],
                                              video_id=result.video_id, elapsed=elapsed)
        return result
