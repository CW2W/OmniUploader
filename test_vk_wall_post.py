import json, os, subprocess, sys, time
sys.path.insert(0, ".")
if not os.path.exists("_e2e_test.mp4"):
    subprocess.run(["ffmpeg","-y","-f","lavfi","-i","testsrc=size=640x360:rate=15:duration=6",
                    "-f","lavfi","-i","sine=frequency=440:duration=6",
                    "-c:v","h264_mf","-pix_fmt","yuv420p","-c:a","aac","-shortest",
                    "_e2e_test.mp4"], check=True, capture_output=True)
from uploaders import get_uploader
from uploaders.vk_uploader import _vk_error

app_up = get_uploader("vk")
prof = json.load(open("configs/profiles.json", encoding="utf-8"))["profiles"]["my_profile"]
vk = dict(prof["platforms"]["vk"]); vk["publish_mode"] = "wall_post"
p2 = json.loads(json.dumps(prof)); p2["platforms"]["vk"] = vk

meta = {"title": "E2E WallPost Test", "description": "проверка постинга на стену", "tags": []}
r = app_up.upload_file("_e2e_test.mp4", meta, p2)
print("wall_post mode -> success:", r.success, "| video_id:", r.video_id, "| post_id:", r.post_id, "| err:", r.error)
print("url:", r.url)

s = app_up._get_vk_session(prof)
tok = app_up._live_token(s, vk)
if r.video_id:
    time.sleep(1)
    print("delete:", _vk_error(s.get("https://api.vk.com/method/video.delete",
        params={"access_token": tok, "v": "5.199", "video_id": r.video_id,
                "owner_id": -000000000, "delete_confirm": 1}).json()))
if r.post_id:
    time.sleep(1)
    print("wall.delete:", _vk_error(s.get("https://api.vk.com/method/wall.delete",
        params={"access_token": tok, "v": "5.199", "post_id": r.post_id,
                "owner_id": -000000000, "delete_confirm": 1}).json()))
