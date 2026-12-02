import os, json, time, requests

ROUTES = json.loads(os.environ["ROUTES"])
LOGIN = os.environ.get("DANBOORU_LOGIN")
API_KEY = os.environ.get("DANBOORU_API_KEY")
AUTH = (LOGIN, API_KEY) if LOGIN and API_KEY else None
SEEN_FILE = "seen.json"
HEADERS = {"User-Agent": "github-actions:booru-to-discord:v1.0 (by Skumar886099)"}
IMAGE_EXT = {"jpg", "jpeg", "png", "gif", "webp"}
# posts with any of these tags are skipped (underage-character content)
BLOCKED = {"loli", "shota", "lolicon", "shotacon", "child", "toddler",
           "infant", "baby", "underage", "aged_down"}
RUN_SECONDS = int(os.environ.get("RUN_SECONDS", "280"))
INTERVAL = 30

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
    if r.status_code != 200:
        print(f"[{tags}] Danbooru returned {r.status_code}")
        return None
    data = r.json()
    return data if isinstance(data, list) else None

def ok(p):
    if p.get("file_ext") not in IMAGE_EXT or not p.get("file_url"):
        return False
    return not (set(p.get("tag_string", "").split()) & BLOCKED)

def send(webhook, p):
    chars = p.get("tag_string_character", "").split()
    artists = p.get("tag_string_artist", "").split()
    title = (chars[0].replace("_", " ") if chars else "New post")[:256]
    artist = artists[0].replace("_", " ") if artists else "unknown"
    url = p["file_url"]
    if p.get("file_size", 0) > 8_000_000 and p.get("large_file_url"):
        url = p["large_file_url"]
    payload = {"embeds": [{
        "title": title,
        "url": f"https://danbooru.donmai.us/posts/{p['id']}",
        "image": {"url": url},
        "footer": {"text": f"Artist: {artist}"},
    }]}
    r = requests.post(webhook, json=payload, timeout=15)
    if r.status_code == 429:
        time.sleep(r.json().get("retry_after", 2))
        r = requests.post(webhook, json=payload, timeout=15)
    r.raise_for_status()

def check_route(route, seen):
    tags = route["tags"]
    posts = fetch_posts(tags)
    if not posts:
        return
    if tags not in seen:  # first run: remember newest post, send nothing
        seen[tags] = max(p["id"] for p in posts)
        print(f"[{tags}] first run, saved starting point")
        return
    new = sorted((p for p in posts if p["id"] > seen[tags]), key=lambda p: p["id"])
    for p in new:
        if ok(p):
            for hook in route["webhooks"]:
                try:
                    send(hook, p)
                    print(f"[{tags}] posted {p['id']}")
                except Exception as e:
                    print(f"[{tags}] webhook failed: {e}")
                time.sleep(1)
        seen[tags] = p["id"]

def main():
    print("Using Danbooru", "with login" if AUTH else "anonymously")
    seen = load_seen()
    end = time.time() + RUN_SECONDS
    while True:
        for route in ROUTES:
            try:
                check_route(route, seen)
            except Exception as e:
                print(f"error: {e}")
            time.sleep(1)
        save_seen(seen)
        if time.time() + INTERVAL >= end:
            break
        time.sleep(INTERVAL)

if __name__ == "__main__":
    main()
