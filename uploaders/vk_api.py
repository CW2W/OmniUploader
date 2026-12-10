"""
uploaders/vk_api.py
OmniUploader — общие константы и разбор ошибок VK API
(общее место для vk_uploader.py / vk_wall_manager.py, разделение без циклов).
"""

from __future__ import annotations

VK_API_BASE = "https://api.vk.com/method"
VK_API_VERSION = "5.199"
VK_AUTH_ERROR_CODES = {5, 6, 7, 14, 15}
API_TIMEOUT = 30
UPLOAD_TIMEOUT = 600
MAX_WALL_MESSAGE = 5000
MAX_CLIP_DURATION_SEC = 600
CLIP_ENCODE_POLL_SEC = 3


def _vk_error(data: dict) -> tuple:
    """(is_ok, error_msg, error_code) из ответа VK API."""
    if "response" in data:
        return True, "", 0
    err = data.get("error", {}) or {}
    return False, f"{err.get('error_code', '?')}: {err.get('error_msg', 'unknown')}", err.get("error_code", 0)
