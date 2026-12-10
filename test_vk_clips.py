import json, os, subprocess, sys, time
sys.path.insert(0, ".")
if not os.path.exists("_e2e_test.mp4"):
    subprocess.run(["ffmpeg","-y","-f","lavfi","-i","testsrc=size=640x360:rate=15:duration=6",
                    "-f","lavfi","-i","sine=frequency=440:duration=6",
                    "-c:v","h264_mf","-pix_fmt","yuv420p","-c:a","aac","-shortest",
                    "_e2e_test.mp4"], check=True, capture_output=True)
from uploaders import get_uploader
from uploaders.vk_uploader import _vk_error
up = get_uploader("vk")
prof = json.load(open("configs/profiles.json", encoding="utf-8"))["profiles"]["my_profile"]
vk = prof["platforms"]["vk"]
p2 = json.loads(json.dumps(prof))
p2["platforms"]["vk"].update({"publish_mode": "clips", "duplicate_to_wall": True})
r = up.upload_file("_e2e_test.mp4", {"title": "E2E ClipsTest", "description": "clip mode"}, p2)
print("clips ->", r.success, r.video_id, r.post_id, "|", r.error, "| %.1fs" % (r.elapsed_sec or 0))
s = up._get_vk_session(prof); tok = up._live_token(s, vk)
if r.video_id:
    time.sleep(1)
    print("video.delete:", _vk_error(s.get("https://api.vk.com/method/video.delete",
        params={"access_token": tok, "v": "5.199", "video_id": r.video_id,
                "owner_id": -000000000, "delete_confirm": 1}).json()))
for pid in [r.post_id] + [i["id"] for i in ((s.get("https://api.vk.com/method/wall.get",
      params={"access_token": tok, "v": "5.199", "owner_id": -000000000, "count": 5}).get("response") or {}).get("items", []))]:
    if not pid: continue
    for owner in (000000000, -000000000):
        res = s.get("https://api.vk.com/method/wall.delete", params={"access_token": tok, "v": "5.199",
              "post_id": pid, "owner_id": owner, "delete_confirm": 1}).json()
        if "response" in res: print("wall.delete", pid, "ok"); break
d = s.get("https://api.vk.com/method/wall.get", params={"access_token": tok, "v": "5.199",
      "owner_id": -000000000, "count": 5}).json()
print("wall count:", (d.get("response") or {}).get("count"))
