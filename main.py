import os, json, time, requests

ROUTES = json.loads(os.environ["ROUTES"])
SEEN_FILE = "seen.json"
UA = "github-actions:reddit-to-discord:v1.0 (by u/Skumar886099)"
HEADERS = {"User-Agent": UA}
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".gif", ".webp")
RUN_SECONDS = int(os.environ.get("RUN_SECONDS", "280"))
INTERVAL = 30

def load_seen():
    try:
        with open(SEEN_FILE) as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def save_seen(seen):
    with open(SEEN_FILE, "w") as f:
        json.dump({k: v[-300:] for k, v in seen.items()}, f)

def is_image(d):
    if d.get("is_video") or d.get("is_gallery"):
        return False
    return d.get("post_hint") == "image" or d.get("url", "").lower().endswith(IMAGE_EXT)

def send(webhook, d, sub):
    payload = {"embeds": [{
        "title": d["title"][:256],
        "url": "https://reddit.com" + d["permalink"],
        "image": {"url": d["url"]},
        "footer": {"text": f"r/{sub} • u/{d['author']}"},
    }]}
    r = requests.post(webhook, json=payload, timeout=15)
    if r.status_code == 429:
        time.sleep(r.json().get("retry_after", 2))
        r = requests.post(webhook, json=payload, timeout=15)
    r.raise_for_status()

def fetch_posts(sub):
    url = f"https://www.reddit.com/r/{sub}/new.json?limit=25&raw_json=1"
    r = requests.get(url, headers=HEADERS, timeout=15)
    if r.status_code != 200:
        print(f"r/{sub}: Reddit returned {r.status_code}")
        return None
    return [c["data"] for c in r.json()["data"]["children"]]

def check_route(route, seen):
    sub = route["subreddit"]
    posts = fetch_posts(sub)
    if posts is None:
        return
    if sub not in seen:
        seen[sub] = [p["id"] for p in posts]
        print(f"r/{sub}: first run, saved existing posts")
        return
    for p in reversed(posts):
        if p["id"] in seen[sub]:
            continue
        if is_image(p):  # NSFW included
            for hook in route["webhooks"]:
                try:
                    send(hook, p, sub)
                except Exception as e:
                    print(f"r/{sub}: webhook failed: {e}")
                time.sleep(1)
        seen[sub].append(p["id"])

def main():
    print("Using public JSON (no Reddit credentials)")
    seen = load_seen()
    end = time.time() + RUN_SECONDS
    while True:
        for route in ROUTES:
            try:
                check_route(route, seen)
            except Exception as e:
                print(f"r/{route.get('subreddit')}: error: {e}")
            time.sleep(1)
        save_seen(seen)
        if time.time() + INTERVAL >= end:
            break
        time.sleep(INTERVAL)

if __name__ == "__main__":
    main()
