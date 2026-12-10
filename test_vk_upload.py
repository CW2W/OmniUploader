"""E2E: VKUploader.upload_file в видеотеку сообщества + чистка за собой."""
import json, os, subprocess, sys, time
sys.path.insert(0, ".")
if not os.path.exists("_e2e_test.mp4"):
    subprocess.run(["ffmpeg","-y","-f","lavfi","-i","testsrc=size=640x360:rate=15:duration=6",
                    "-f","lavfi","-i","sine=frequency=440:duration=6",
                    "-c:v","h264_mf","-pix_fmt","yuv420p","-c:a","aac","-shortest",
                    "_e2e_test.mp4"], check=True, capture_output=True)
from bootstrap.app import get_app
from uploaders import get_uploader

app = get_app()
prof = json.load(open("configs/profiles.json", encoding="utf-8"))["profiles"]["my_profile"]
vk = prof["platforms"]["vk"]
up = get_uploader("vk")
print("auth:", up.validate_auth(prof))

meta = {"title": "E2EUploaderTest", "description": "autotest upload", "tags": []}
r = up.upload_file("_e2e_test.mp4", meta, prof)
print("success:", r.success, "| video_id:", r.video_id, "| url:", r.url,
      "| err:", r.error, "| %.1fs" % (r.elapsed_sec or 0))
print("raw:", json.dumps(r.raw_response, ensure_ascii=False)[:600])

if r.video_id:
    time.sleep(3)
    from uploaders.vk_uploader import VKUploader, _vk_error
    s = up._get_vk_session(prof)
    tok = up._live_token(s, vk)
    d = s.get(VKUploader.API_BASE + "/video.get",
              params={"access_token": tok, "v": "5.199", "videos": f"-{vk['group_id']}_{r.video_id}"}).json()
    print("video.get ok:", _vk_error(d)[0])
    items = (d.get("response") or {}).get("items") or []
    if items:
        v = items[0]
        print("  ", v.get("id"), v.get("title"), "| ready:", v.get("is_ready"), "| dur:", v.get("duration"))
        time.sleep(1)
        dele = s.get(VKUploader.API_BASE + "/video.delete",
                     params={"access_token": tok, "v": "5.199", "video_id": r.video_id,
                             "owner_id": f"-{vk['group_id']}", "delete_confirm": 1}).json()
        print("cleanup:", _vk_error(dele))
