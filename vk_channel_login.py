"""Одноразовый логин в VK для браузерной автоматизации каналов.

Открывает окно браузера: войдите в VK вручную (логин/пароль/2FA). После входа
сессия сохраняется в browser_data_vk/, а дамп страницы канала - в _vk_channel_dom/.
"""
import sys

sys.path.insert(0, ".")
from uploaders.vk_channel_browser import login_session  # noqa: E402

if __name__ == "__main__":
    ok = login_session(timeout_s=900)
    print("LOGIN_OK" if ok else "LOGIN_FAILED")
    sys.exit(0 if ok else 1)