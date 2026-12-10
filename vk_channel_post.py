"""CLI: публикация поста в канал VK через браузерную автоматизацию.

Примеры:
  .venv\Scripts\python.exe vk_channel_post.py --channel -000000000 --text "привет"
  .venv\Scripts\python.exe vk_channel_post.py --channel -000000000 --text "отложка" --publish "2026-12-10 12:00"
"""
import argparse
import json
import sys

sys.path.insert(0, ".")
from uploaders.vk_channel_browser import publish_to_channel  # noqa: E402

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--channel", default="-000000000")
    ap.add_argument("--text", required=True)
    ap.add_argument("--publish", default=None, help="YYYY-MM-DD HH:MM (отложка)")
    ap.add_argument("--headless", action="store_true")
    args = ap.parse_args()
    res = publish_to_channel(
        args.channel, args.text, publish_local=args.publish, headless=args.headless
    )
    print(json.dumps(res, ensure_ascii=False))
    sys.exit(0 if res["ok"] else 1)