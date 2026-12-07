import os, sys, json, time, random, hashlib, subprocess, requests

# ---------------- settings you can change ----------------
MIN_SCORE = 20                 # default quality; a route can set "min_score"
SCORE_FLOOR = 8                # lowest score used if a category runs dry
AUTO_RELAX = True              # lower the score if nothing usable is found
MIN_SIDE = 900                 # skip images smaller than this (pixels)
MIN_GAP, MAX_GAP = 300, 600    # seconds between posts in one channel
STAGGER_START = True           # spread first posts over MAX_GAP seconds
MAX_UPLOAD = 8_000_000         # bigger files use the smaller version
WEBHOOK_NAME = ""              # optional webhook name override
WINDOW_SIZE = 500_000          # id range searched for very large tags
BLOCKED = {"loli", "shota", "lolicon", "shotacon", "child", "toddler",
           "infant", "baby", "underage", "aged_down"}
LOW_QUALITY = {"lowres", "jpeg_artifacts", "sketch", "unfinished",
               "ai-generated", "ai-assisted", "bad_anatomy",
               "bad_proportions", "bad_hands", "bad_feet"}
# ----------------------------------------------------------

RUN_SECONDS = int(os.environ.get("RUN_SECONDS", "280"))
TICK = 5
FETCH_LIMIT = 30
QUEUE_MAX = 25
API_SPACING = 0.7              # seconds between Danbooru requests
HOOK_POSTED_MAX = 2500         # images remembered per channel
CHECKPOINT_EVERY = 180         # seconds between saves to GitHub
SEEN_FILE = "seen.json"
BRANCH = os.environ.get("GITHUB_REF_NAME") or "main"
ON_GITHUB = bool(os.environ.get("GITHUB_ACTIONS"))
API_URL = "https://danbooru.donmai.us/posts.json"
FIELDS = ("id,file_url,large_file_url,file_ext,file_size,image_width,"
          "image_height,score,tag_string,is_pending,is_flagged,"
          "is_deleted,is_banned")
IMAGE_EXT = {"jpg", "jpeg", "png", "gif", "webp"}

LOGIN = os.environ.get("DANBOORU_LOGIN")
API_KEY = os.environ.get("DANBOORU_API_KEY")
AUTH = (LOGIN, API_KEY) if LOGIN and API_KEY else None

SESSION = requests.Session()
SESSION.headers["User-Agent"] = (
    "github-actions:booru-to-discord:v2.1 (by skumar971894)")
_api = {"last": 0.0, "block": 0.0, "only": True, "max": 0}
HEAVY = set()                  # tags too big for the random search


def log(*a):
    print(*a, flush=True)


# ---------------- saved state ----------------
def git(*args):
    return subprocess.run(["git", *args], capture_output=True,
                          text=True, timeout=90)


def sync_state():
    """Pull the newest seen.json so a queued run never starts stale."""
    if not ON_GITHUB:
        return
    try:
        if git("fetch", "--depth=1", "origin", BRANCH).returncode == 0:
            git("checkout", "FETCH_HEAD", "--", SEEN_FILE)
    except Exception as e:
        log("sync error:", type(e).__name__)


def load_state():
    try:
        with open(SEEN_FILE) as f:
            d = json.load(f)
    except Exception:
        d = {}
    if not isinstance(d, dict):
        d = {}
    h = d.get("h") or d.get("_hooks") or {}
    h = {k: v for k, v in h.items() if isinstance(v, dict)}
    for v in h.values():
        v.setdefault("next", 0)
        v.setdefault("posted", [])
    heavy = d.get("heavy") if isinstance(d.get("heavy"), list) else []
    return {"h": h, "heavy": heavy}


def save_state(state):
    state["heavy"] = sorted(HEAVY)
    with open(SEEN_FILE, "w") as f:
        json.dump(state, f, separators=(",", ":"))


def checkpoint(state):
    save_state(state)
    if not ON_GITHUB:
        return
    for _ in range(3):
        try:
            git("config", "user.name", "bot")
            git("config", "user.email", "bot@users.noreply.github.com")
            if git("fetch", "--depth=1", "origin", BRANCH).returncode != 0:
                time.sleep(3)
                continue
            git("reset", "--mixed", "FETCH_HEAD")
            git("add", SEEN_FILE)
            if git("diff", "--cached", "--quiet").returncode == 0:
                return
            git("commit", "-m", "update seen")
            r = git("push", "origin", f"HEAD:{BRANCH}")
            if r.returncode == 0:
                return
            log("push failed, retrying:", r.stderr[:150])
        except Exception as e:
            log("checkpoint error:", type(e).__name__)
        time.sleep(3)
    log("could not save state to GitHub")


def hook_key(url):
    return hashlib.sha256(url.encode()).hexdigest()[:16]


def hook_state(state, url, delay):
    k = hook_key(url)
    if k not in state["h"]:
        state["h"][k] = {"next": time.time() + delay, "posted": []}
    return state["h"][k]


# ---------------- routes ----------------
def load_routes():
    text = os.environ.get("ROUTES", "")
    for bad, fixed in (("\u00a0", " "), ("\u200b", ""), ("\ufeff", ""),
                       ("\u2018", "'"), ("\u2019", "'"),
                       ("\u201c", '"'), ("\u201d", '"')):
        text = text.replace(bad, fixed)
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as e:
        lines = text.splitlines()
        bad_line = lines[e.lineno - 1] if 0 < e.lineno <= len(lines) else ""
        log(f"ROUTES is not valid JSON: {e.msg} at line {e.lineno}, "
            f"column {e.colno}")
        log("That line starts with:", ascii(bad_line[:12]))
        sys.exit(1)
    routes = []
    for i, r in enumerate(raw):
        tags = str(r.get("tags", "")).strip().lower()
        hooks = [h.strip() for h in r.get("webhooks", [])
                 if isinstance(h, str) and h.strip().startswith("https://")]
        hooks = list(dict.fromkeys(hooks))
        if not tags or not hooks:
            log(f"route #{i + 1} skipped (needs tags and a webhook)")
            continue
        routes.append({"tags": tags, "hooks": hooks,
                       "min_score": int(r.get("min_score", MIN_SCORE))})
    return routes


# ---------------- Danbooru ----------------
def _fetch(query, limit, use_only):
    """One request. Returns (code, data). code 0 = network error,
    -1 = bad reply, -2 = paused for rate limit."""
    if time.time() < _api["block"]:
        return -2, None
    wait = _api["last"] + API_SPACING - time.time()
    if wait > 0:
        time.sleep(wait)
    params = {"tags": query, "limit": limit}
    if use_only:
        params["only"] = FIELDS
    try:
        r = SESSION.get(API_URL, params=params, auth=AUTH, timeout=40)
    except Exception as e:
        _api["last"] = time.time()
        return 0, type(e).__name__
    _api["last"] = time.time()
    if r.status_code == 429:
        try:
            wait = float(r.headers.get("Retry-After", 30))
        except ValueError:
            wait = 30.0
        _api["block"] = time.time() + wait
        log(f"Danbooru rate limit, pausing {int(wait)}s")
        return 429, None
    if r.status_code != 200:
        return r.status_code, r.text[:150]
    try:
        data = r.json()
    except Exception:
        return -1, "reply was not JSON"
    if not isinstance(data, list):
        return -1, str(data)[:150]
    return 200, data


def _search(query, limit):
    code, data = _fetch(query, limit, _api["only"])
    if _api["only"] and (code == 400 or
                         (code == 200 and data and "file_url" not in data[0])):
        _api["only"] = False
        code, data = _fetch(query, limit, False)
    return code, data


def get_max_id():
    if _api["max"]:
        return _api["max"]
    code, data = _search("", 1)
    if code == 200 and data and data[0].get("id"):
        _api["max"] = int(data[0]["id"])
    else:
        _api["max"] = 12_800_000
    return _api["max"]


def window_search(tags, min_score):
    """For huge tags: search a random slice of post ids (much lighter)."""
    top = get_max_id()
    for size in (WINDOW_SIZE, WINDOW_SIZE * 5, top):
        start = random.randint(1, max(1, top - size))
        code, data = _search(
            f"{tags} score:>={min_score} id:{start}..{start + size}", 100)
        if code != 200:
            return code, data
        if data:
            random.shuffle(data)
            return 200, data
    return 200, []


def api_get(tags, min_score):
    """List of posts ([] if none), or None on an error."""
    if tags not in HEAVY:
        code, data = _search(f"{tags} score:>={min_score} order:random",
                             FETCH_LIMIT)
        if code == 200:
            return data
        if code in (429, -2):
            return None
        if code in (0, 422, 500, 502, 503, 504):
            HEAVY.add(tags)
            log(f"[{tags}] random search failed (HTTP {code}: {data}); "
                f"switching to id-window search")
        else:
            log(f"[{tags}] Danbooru HTTP {code}: {data}")
            return None
    code, data = window_search(tags, min_score)
    if code == 200:
        return data
    if code not in (429, -2):
        log(f"[{tags}] Danbooru HTTP {code}: {data}")
    return None


def good(p):
    if (p.get("is_pending") or p.get("is_flagged")
            or p.get("is_deleted") or p.get("is_banned")):
        return False
    if p.get("file_ext") not in IMAGE_EXT or not p.get("file_url"):
        return False
    if min(p.get("image_width") or 0, p.get("image_height") or 0) < MIN_SIDE:
        return False
    tags = set((p.get("tag_string") or "").split())
    return not (tags & (BLOCKED | LOW_QUALITY))


def make_item(p):
    return {"id": p["id"], "score": p.get("score", 0), "url": p["file_url"],
            "small": p.get("large_file_url"), "size": p.get("file_size") or 0}


def refill(route, rt, hs):
    tags = route["tags"]
    skip = set()
    for h in hs:
        skip.update(h["posted"])
    score = rt["score"]
    for _ in range(3):
        posts = api_get(tags, score)
        if posts is None:
            rt["retry"] = time.time() + 60
            return
        fresh = [p for p in posts if p.get("id") not in skip and good(p)]
        if fresh:
            rt["queue"] = [make_item(p) for p in fresh[:QUEUE_MAX]]
            rt["score"] = score
            log(f"[{tags}] queued {len(rt['queue'])} posts (min score {score})")
            return
        if not AUTO_RELAX or score <= SCORE_FLOOR:
            break
        score = max(SCORE_FLOOR, score // 2)
        log(f"[{tags}] nothing usable, trying min score {score}")
    rt["score"] = score
    rt["retry"] = time.time() + 120
    log(f"[{tags}] no usable posts right now")


# ---------------- Discord ----------------
def ext_of(url):
    return url.rsplit(".", 1)[-1].split("?")[0]


def download(url):
    r = SESSION.get(url, timeout=60)
    r.raise_for_status()
    return r.content


def upload(hook, item_id, data, ext):
    form = {"username": WEBHOOK_NAME} if WEBHOOK_NAME else None
    for _ in range(3):
        try:
            r = SESSION.post(hook, data=form,
                             files={"file": (f"{item_id}.{ext}", data)},
                             timeout=60)
        except Exception as e:
            log("upload error:", type(e).__name__)
            return -1
        if r.status_code == 429:
            try:
                wait = float(r.json().get("retry_after", 2))
            except Exception:
                wait = 2.0
            time.sleep(min(wait, 20))
            continue
        return r.status_code
    return 429


def step_route(route, rt, state, now, stats):
    """Posts at most one image per channel. True if saved state changed."""
    tags = route["tags"]
    hs = [hook_state(state, u, 0) for u in route["hooks"]]
    if any(h["next"] > now for h in hs):
        return False
    if not rt["queue"]:
        if now < rt["retry"]:
            return False
        refill(route, rt, hs)
        if not rt["queue"]:
            return False
    skip = set()
    for h in hs:
        skip.update(h["posted"])
    item = None
    while rt["queue"]:
        c = rt["queue"].pop(0)
        if c["id"] not in skip:
            item = c
            break
    if item is None:
        return False

    # book the slot BEFORE any network work, so nothing can post twice
    gap = random.uniform(MIN_GAP, MAX_GAP)
    for h in hs:
        h["posted"].append(item["id"])
        del h["posted"][:-HOOK_POSTED_MAX]
        h["next"] = now + gap

    small = item["small"]
    try:
        url = small if (item["size"] > MAX_UPLOAD and small) else item["url"]
        data = download(url)
        if len(data) > MAX_UPLOAD and small and url != small:
            url = small
            data = download(url)
    except Exception as e:
        stats["errors"] += 1
        log(f"[{tags}] download failed for {item['id']}: {type(e).__name__}")
        for h in hs:
            h["next"] = now + 30
        return True

    sent = 0
    for hook, h in zip(route["hooks"], hs):
        code = upload(hook, item["id"], data, ext_of(url))
        if code == 413 and small and url != small:
            try:
                code = upload(hook, item["id"], download(small), ext_of(small))
            except Exception:
                pass
        if code in (200, 204):
            sent += 1
        elif code in (401, 403, 404):
            h["next"] = now + 3600
            stats["errors"] += 1
            log(f"[{tags}] webhook rejected (HTTP {code}); pausing this "
                f"channel for 1 hour - check its URL")
        else:
            h["next"] = now + 60
            stats["errors"] += 1
            log(f"[{tags}] upload failed (HTTP {code})")
        time.sleep(0.3)
    if sent:
        stats["posted"] += sent
        log(f"[{tags}] posted {item['id']} (score {item['score']}) to "
            f"{sent} channel(s), next in about {int(gap)}s")
    return True


def main():
    routes = load_routes()
    if not routes:
        log("No valid routes in ROUTES")
        return
    log("Using Danbooru", "with login" if AUTH else "anonymously",
        f"| {len(routes)} categories")
    sync_state()
    state = load_state()
    HEAVY.update(t for t in state.get("heavy", []) if isinstance(t, str))

    n = len(routes)
    keep = set()
    before = dict(state["h"])
    for i, r in enumerate(routes):
        delay = (i / n) * MAX_GAP if (STAGGER_START and n > 1) else 0
        for u in r["hooks"]:
            keep.add(hook_key(u))
            hook_state(state, u, delay)
    state["h"] = {k: v for k, v in state["h"].items() if k in keep}
    dirty = set(state["h"]) != set(before)

    rts = [{"queue": [], "score": r["min_score"], "retry": 0} for r in routes]
    stats = {"posted": 0, "errors": 0}
    last_ckpt = time.time()
    end = time.time() + RUN_SECONDS
    try:
        while time.time() < end:
            for route, rt in zip(routes, rts):
                if time.time() >= end:
                    break
                try:
                    if step_route(route, rt, state, time.time(), stats):
                        dirty = True
                except Exception as e:
                    stats["errors"] += 1
                    log(f"[{route['tags']}] error: "
                        f"{type(e).__name__}: {str(e)[:150]}")
            if dirty and time.time() - last_ckpt >= CHECKPOINT_EVERY:
                checkpoint(state)
                last_ckpt = time.time()
                dirty = False
            time.sleep(TICK)
    finally:
        checkpoint(state)
        log(f"Run finished: {stats['posted']} posted, "
            f"{stats['errors']} errors")


if __name__ == "__main__":
    main()
