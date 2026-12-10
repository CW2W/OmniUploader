"""Live-тест vk_longpoll: connect -> poll -> wall.post (community token) -> poll -> cleanup."""
import json, sys, time, threading
sys.path.insert(0, ".")
from uploaders.vk_longpoll import VKLongPoll

profiles = json.load(open("configs/profiles.json", encoding="utf-8"))
vk = profiles["profiles"]["my_profile"]["platforms"]["vk"]
gid = int(vk["group_id"])
token = vk["vk_tokens"][0]  # user token
comm = vk["vk_community_token"]

import requests
s = requests.Session(); s.trust_env=False; s.proxies={"http":None,"https":None}

# 1) Start LP listener
events_caught = []
def on_event(ev):
    events_caught.append(ev)
    print(f"  EVENT: {ev.type} | {json.dumps(ev.object, ensure_ascii=False)[:120]}")

lp = VKLongPoll(token, gid, on_event=on_event, wait=10)
assert lp.connect(), "connect failed"
print("LP connected:", lp)

# 2) Run listener in background thread
def lp_thread():
    for _ in lp.listen():
        pass
t = threading.Thread(target=lp_thread, daemon=True)
t.start()
time.sleep(2)

# 3) Post to wall with community token
w = s.post("https://api.vk.com/method/wall.post", data={
    "access_token": comm, "v": "5.199",
    "owner_id": -gid, "message": "_lp_module_test_delete", "from_group": 1,
}, timeout=30).json()
print("wall.post:", json.dumps(w, ensure_ascii=False)[:100])
time.sleep(12)  # wait for LP to catch it

# 4) Stop listener
lp.stop()
t.join(timeout=5)
print(f"\nCaught {len(events_caught)} events: {[e.type for e in events_caught]}")

# 5) Cleanup
if "response" in w:
    pid = w["response"]["post_id"]
    time.sleep(0.5)
    d = s.post("https://api.vk.com/method/wall.delete", data={
        "access_token": token, "v": "5.199",
        "owner_id": -gid, "post_id": pid, "delete_confirm": 1,
    }, timeout=30).json()
    print("cleanup:", "OK" if "response" in d else json.dumps(d, ensure_ascii=False)[:100])

# 6) Settings check
settings = lp.get_settings()
ev_on = [k for k, v in settings.get("events", {}).items() if v == 1]
print(f"\nLP settings: {len(ev_on)} events enabled (wall_post_new={'wall_post_new' in ev_on})")
