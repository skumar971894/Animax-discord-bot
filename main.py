import os, json, time, requests

ROUTES = json.loads(os.environ["ROUTES"])
LOGIN = os.environ.get("DANBOORU_LOGIN")
API_KEY = os.environ.get("DANBOORU_API_KEY")
AUTH = (LOGIN, API_KEY) if LOGIN and API_KEY else None
SEEN_FILE = "seen.json"
HEADERS = {"User-Agent": "github-actions:booru-to-discord:v1.0 (by skumar971894)"}
IMAGE_EXT = {"jpg", "jpeg", "png", "gif", "webp"}
BLOCKED = {"loli", "shota", "lolicon", "shotacon", "child", "toddler",
           "infant", "baby", "underage", "aged_down"}
MAX_UPLOAD = 8_000_000   # bytes; bigger files use the smaller preview version
WEBHOOK_NAME = ""        # optional: text here overrides the webhook's name
RUN_SECONDS = int(os.environ.get("RUN_SECONDS", "280"))
INTERVAL = 30

def log(*a):
    print(*a, flush=True)

def load_seen():
    try:
        with open(SEEN_FILE) as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}

def save_seen(seen):
    with open(SEEN_FILE, "w") as f:
        json.dump(seen, f)

def fetch_posts(tags):
    r = requests.get("https://danbooru.donmai.us/posts.json",
                     params={"tags": tags, "limit": 50},
                     headers=HEADERS, auth=AUTH, timeout=20)
    log(f"[{tags}] HTTP {r.status_code}, {len(r.content)} bytes")
    if r.status_code != 200:
        log("Reply:", r.text[:300])
        return None
    try:
        data = r.json()
    except Exception:
        log("Not JSON:", r.text[:300])
        return None
    if not isinstance(data, list):
        log("Unexpected reply:", str(data)[:300])
        return None
    log(f"[{tags}] got {len(data)} posts")
    return data

def ok(p):
    if p.get("file_ext") not in IMAGE_EXT or not p.get("file_url"):
        return False
    return not (set(p.get("tag_string", "").split()) & BLOCKED)

def download(url):
    r = requests.get(url, headers=HEADERS, timeout=60)
    r.raise_for_status()
    return r.content

def send(webhook, p):
    url = p["file_url"]
    small = p.get("large_file_url")
    if p.get("file_size", 0) > MAX_UPLOAD and small:
        url = small
    data = download(url)
    if len(data) > MAX_UPLOAD and small and url != small:
        url = small
        data = download(url)
    ext = url.rsplit(".", 1)[-1].split("?")[0]
    filename = f"{p['id']}.{ext}"
    form = {"username": WEBHOOK_NAME} if WEBHOOK_NAME else {}
    for _ in range(3):
        r = requests.post(webhook, data=form,
                          files={"file": (filename, data)}, timeout=60)
        if r.status_code == 429:
            time.sleep(r.json().get("retry_after", 2))
            continue
        break
    r.raise_for_status()

def check_route(route, seen):
    tags = route["tags"]
    posts = fetch_posts(tags)
    if not posts:
        log(f"[{tags}] no posts returned")
        return
    if tags not in seen:
        seen[tags] = max(p["id"] for p in posts)
        log(f"[{tags}] first run, saved starting point {seen[tags]}")
        return
    new = sorted((p for p in posts if p["id"] > seen[tags]), key=lambda p: p["id"])
    log(f"[{tags}] {len(new)} new posts")
    for p in new:
        if ok(p):
            for hook in route["webhooks"]:
                try:
                    send(hook, p)
                    log(f"[{tags}] posted {p['id']}")
                except Exception as e:
                    log(f"[{tags}] webhook failed: {e}")
                time.sleep(1)
        else:
            log(f"[{tags}] skipped {p['id']} (not an image or filtered)")
        seen[tags] = p["id"]

def main():
    log("Using Danbooru", "with login" if AUTH else "anonymously")
    seen = load_seen()
    end = time.time() + RUN_SECONDS
    while True:
        for route in ROUTES:
            try:
                check_route(route, seen)
            except Exception as e:
                log(f"error: {e}")
            time.sleep(1)
        save_seen(seen)
        if time.time() + INTERVAL >= end:
            break
        time.sleep(INTERVAL)

if __name__ == "__main__":
    main()
