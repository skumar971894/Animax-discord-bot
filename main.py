import os, json, time, random, hashlib, subprocess, requests

ROUTES = json.loads(os.environ["ROUTES"])
LOGIN = os.environ.get("DANBOORU_LOGIN")
API_KEY = os.environ.get("DANBOORU_API_KEY")
AUTH = (LOGIN, API_KEY) if LOGIN and API_KEY else None
SEEN_FILE = "seen.json"
HEADERS = {"User-Agent": "github-actions:booru-to-discord:v1.0 (by skumar971894)"}
IMAGE_EXT = {"jpg", "jpeg", "png", "gif", "webp"}

# ---- settings you can change ----
MIN_SCORE = 20            # default; a route can override with "min_score"
MIN_SIDE = 900
MIN_GAP, MAX_GAP = 300, 600   # seconds between posts in one channel
MAX_UPLOAD = 8_000_000
WEBHOOK_NAME = ""
BLOCKED = {"loli", "shota", "lolicon", "shotacon", "child", "toddler",
           "infant", "baby", "underage", "aged_down"}
LOW_QUALITY = {"lowres", "jpeg_artifacts", "sketch", "unfinished",
               "ai-generated", "ai-assisted", "bad_anatomy",
               "bad_proportions", "bad_hands", "bad_feet"}
# ---------------------------------

RUN_SECONDS = int(os.environ.get("RUN_SECONDS", "280"))
FETCH_EVERY = 60
REFILL_BELOW = 10
TICK = 10
POSTED_MAX = 20000
HOOK_POSTED_MAX = 5000

def log(*a):
    print(*a, flush=True)

def load_state():
    try:
        with open(SEEN_FILE) as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except Exception:
        return {}

def save_state(state):
    with open(SEEN_FILE, "w") as f:
        json.dump(state, f)

def checkpoint(state):
    """Save locally and push to GitHub right away, so the next run is never stale."""
    save_state(state)
    if not os.environ.get("GITHUB_ACTIONS"):
        return
    def git(*args):
        return subprocess.run(["git", *args], capture_output=True,
                              text=True, timeout=90)
    try:
        git("config", "user.name", "bot")
        git("config", "user.email", "bot@users.noreply.github.com")
        git("add", SEEN_FILE)
        if git("diff", "--cached", "--quiet").returncode != 0:
            git("commit", "-m", "update seen")
            git("pull", "--rebase")
            r = git("push")
            if r.returncode != 0:
                log("push failed:", r.stderr[:200])
    except Exception as e:
        log("checkpoint error:", e)

def get_rs(state, tags):
    rs = state.get(tags)
    if not isinstance(rs, dict):
        rs = {}
    rs.setdefault("queue", [])
    rs.setdefault("next", 0)
    rs.setdefault("posted", list(rs.get("known", [])))
    rs.pop("known", None)
    rs.pop("started", None)
    state[tags] = rs
    return rs

def get_hook(state, url):
    key = hashlib.sha256(url.encode()).hexdigest()[:16]   # hash, not the URL
    hooks = state.setdefault("_hooks", {})
    return hooks.setdefault(key, {"next": 0, "posted": []})

def fetch_posts(tags, min_score):
    query = f"{tags} score:>={min_score} order:random"
    r = requests.get("https://danbooru.donmai.us/posts.json",
                     params={"tags": query, "limit": 100},
                     headers=HEADERS, auth=AUTH, timeout=30)
    if r.status_code != 200:
        log(f"[{tags}] HTTP {r.status_code}: {r.text[:200]}")
        return None
    try:
        data = r.json()
    except Exception:
        log("Not JSON:", r.text[:200])
        return None
    if not isinstance(data, list):
        log("Unexpected reply:", str(data)[:200])
        return None
    return data

def good(p):
    if p.get("is_pending") or p.get("is_flagged"):
        return False
    if p.get("is_deleted") or p.get("is_banned"):
        return False
    if p.get("file_ext") not in IMAGE_EXT or not p.get("file_url"):
        return False
    if min(p.get("image_width", 0), p.get("image_height", 0)) < MIN_SIDE:
        return False
    if set(p.get("tag_string", "").split()) & (BLOCKED | LOW_QUALITY):
        return False
    return True

def refill(route, rs):
    tags = route["tags"]
    posts = fetch_posts(tags, route.get("min_score", MIN_SCORE))
    if posts is None:
        return
    skip = set(rs["posted"]) | {q["id"] for q in rs["queue"]}
    added = 0
    for p in posts:
        if p["id"] in skip or not good(p):
            continue
        rs["queue"].append({
            "id": p["id"], "score": p.get("score", 0),
            "file_url": p["file_url"],
            "large_file_url": p.get("large_file_url"),
            "file_size": p.get("file_size", 0),
        })
        added += 1
    log(f"[{tags}] fetched {len(posts)}, +{added} queued, queue={len(rs['queue'])}")

def download(url):
    r = requests.get(url, headers=HEADERS, timeout=60)
    r.raise_for_status()
    return r.content

def send(webhook, item):
    url = item["file_url"]
    small = item.get("large_file_url")
    if item.get("file_size", 0) > MAX_UPLOAD and small:
        url = small
    data = download(url)
    if len(data) > MAX_UPLOAD and small and url != small:
        url = small
        data = download(url)
    ext = url.rsplit(".", 1)[-1].split("?")[0]
    form = {"username": WEBHOOK_NAME} if WEBHOOK_NAME else {}
    r = None
    for _ in range(3):
        r = requests.post(webhook, data=form,
                          files={"file": (f"{item['id']}.{ext}", data)}, timeout=60)
        if r.status_code == 429:
            time.sleep(r.json().get("retry_after", 2))
            continue
        break
    r.raise_for_status()

def maybe_post(route, rs, state, now):
    """Returns True if something was posted."""
    if not rs["queue"] or now < rs.get("next", 0):
        return False
    hooks = list(dict.fromkeys(route["webhooks"]))      # drop duplicate URLs
    hstates = [get_hook(state, h) for h in hooks]
    if any(now < hs["next"] for hs in hstates):
        return False                                    # channel was just used
    item = None
    while rs["queue"]:
        cand = rs["queue"].pop(0)
        if any(cand["id"] in hs["posted"] for hs in hstates):
            continue                                    # already sent to that channel
        item = cand
        break
    if item is None:
        return False
    gap = random.uniform(MIN_GAP, MAX_GAP)
    sent = False
    for hook, hs in zip(hooks, hstates):
        try:
            send(hook, item)
            hs["posted"].append(item["id"])
            hs["posted"] = hs["posted"][-HOOK_POSTED_MAX:]
            hs["next"] = now + gap
            sent = True
            log(f"[{route['tags']}] posted {item['id']} (score {item['score']})")
        except Exception as e:
            log(f"[{route['tags']}] webhook failed: {e}")
        time.sleep(1)
    if sent:
        rs["posted"].append(item["id"])
        rs["posted"] = rs["posted"][-POSTED_MAX:]
        rs["next"] = now + gap
        log(f"next post in this channel in about {int(gap)}s")
    else:
        rs["next"] = now + 60
    return sent

def main():
    log("Using Danbooru", "with login" if AUTH else "anonymously")
    state = load_state()
    last_fetch = {}
    end = time.time() + RUN_SECONDS
    while True:
        for route in ROUTES:
            tags = route["tags"]
            rs = get_rs(state, tags)
            now = time.time()
            try:
                if (len(rs["queue"]) < REFILL_BELOW
                        and now - last_fetch.get(tags, 0) >= FETCH_EVERY):
                    refill(route, rs)
                    last_fetch[tags] = now
                if maybe_post(route, rs, state, time.time()):
                    checkpoint(state)
            except Exception as e:
                log(f"[{tags}] error: {e}")
        save_state(state)
        if time.time() + TICK >= end:
            break
        time.sleep(TICK)

if __name__ == "__main__":
    main()
