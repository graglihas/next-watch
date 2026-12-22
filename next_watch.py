"""
Next Watch - recommends your next movie/show using your Trakt data and an AI model.

Setup:
  1. pip install -r requirements.txt
  2. python next_watch.py  (first run creates config.json - fill in your Trakt
     client id and AI url/key/model, then run again). The AI api key can be
     supplied via the AI_API_KEY environment variable instead of config.json.
  3. A browser opens for Trakt login (OAuth 2.0 + PKCE). Tokens are cached in
     tokens.json and refreshed automatically on later runs.

What it does:
  - Fetches your watch history (with timestamps), your watchlist ("start
    watching"), and your Trakt recommendations.
  - Fetches recently released media (trending + weekend box office), checks
    where each item streams in your configured region, and attaches real Trakt user reviews
    for the top candidates.
  - Asks the AI for a few short questions (mood, genre, language, ...).
    Press Enter to skip any question and the AI decides on its own.
  - Produces 5 ranked next-watch recommendations, prioritizing your
    subscribed OTT platforms. Reject them to get another round with all-new
    picks (previously shown titles are excluded).
  - Stores every round in recommendation_history.json: past recommendations
    are fed to the AI as taste context, with rejected titles weighted low
    (a rejection may just mean wrong timing, not bad taste).
  - Prints a separate NOW IN THEATRES section (English / Hindi / Japanese).

Run with VERBOSE=1 environment variable for per-request debug logging.
"""

import base64
import hashlib
import json
import os
import secrets
import sys
import time
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import requests

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
TOKENS_PATH = os.path.join(BASE_DIR, "tokens.json")
HISTORY_PATH = os.path.join(BASE_DIR, "recommendation_history.json")

TRAKT_API = "https://api.trakt.tv"
TRAKT_AUTHORIZE = "https://auth.trakt.tv/oauth/authorize"
TRAKT_TOKEN_URL = "https://auth.trakt.tv/oauth/token"
TMDB_API = "https://api.themoviedb.org/3"
REDIRECT_URI = "http://localhost:8123/callback"
TRAKT_TIMEOUT = 30
AI_TIMEOUT = 300
AI_RETRIES = 3
VERBOSE = bool(os.environ.get("VERBOSE", "").strip())
THEATRE_LANGUAGES = {"en": "English", "hi": "Hindi", "ja": "Japanese"}
REVIEW_TOP_N = 10

DEFAULT_CONFIG = {
    "trakt_client_id": "PASTE_TRAKT_CLIENT_ID",
    "trakt_client_secret": "",
    "ai_url": "https://api.openai.com/v1/chat/completions",
    "ai_api_key": "PASTE_AI_API_KEY",
    "ai_model": "gpt-4o-mini",
    "tmdb_api_key": "",
    "region": "US",
    "location": "",
    "ott_subscriptions": [],
    "recent_days": 180,
    "theatre_window_days": 60,
    "max_history_items": 200,
    "max_candidates": 30,
    "question_limit": 4,
}


def log(msg=""):
    stamp = datetime.now().strftime("%H:%M:%S")
    print(f"[{stamp}] {msg}", flush=True)


def debug(msg):
    if VERBOSE:
        log(f"  [debug] {msg}")


def open_browser(url):
    try:
        if webbrowser.open(url):
            return
    except Exception:
        pass
    try:
        import subprocess
        subprocess.run(["termux-open-url", url], check=False, timeout=10)
    except Exception:
        pass


def stage(n, total, title):
    log("")
    log(f"===== Stage {n}/{total}: {title} ".ljust(75, "="))


def log_duration(start, prefix):
    log(f"{prefix} (took {time.time() - start:.1f}s)")


def load_json(path, default=None):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def load_config():
    log("[CONFIG] Loading configuration...")
    if not os.path.exists(CONFIG_PATH):
        save_json(CONFIG_PATH, DEFAULT_CONFIG)
        log(f"[CONFIG] Created {CONFIG_PATH} with placeholder values.")
        log("Fill in trakt_client_id, ai_url, ai_api_key, ai_model")
        log("(ai_api_key may also be set as the AI_API_KEY environment variable)")
        log("(and optionally ott_subscriptions / tmdb_api_key), then run again.")
        sys.exit(1)
    cfg = dict(DEFAULT_CONFIG)
    cfg.update(load_json(CONFIG_PATH) or {})
    env_key = os.environ.get("AI_API_KEY", "").strip()
    if env_key:
        cfg["ai_api_key"] = env_key
    missing = []
    for key in ("trakt_client_id", "ai_api_key"):
        value = str(cfg.get(key, "")).strip()
        if not value or "PASTE" in value:
            missing.append(key)
    if missing:
        log(f"[CONFIG] Incomplete - please edit {CONFIG_PATH} and fill in: "
            f"{', '.join(missing)}")
        log("[CONFIG] (ai_api_key may also be set as the AI_API_KEY environment variable)")
        sys.exit(1)
    if not isinstance(cfg.get("ott_subscriptions"), list):
        cfg["ott_subscriptions"] = []
    key_source = "AI_API_KEY environment variable" if env_key else "config.json"
    try:
        ai_host = urlparse(str(cfg["ai_url"])).netloc
    except Exception:
        ai_host = str(cfg["ai_url"])
    log(f"[CONFIG] OK - config from {CONFIG_PATH}")
    log(f"[CONFIG] AI endpoint: {ai_host} | model: {cfg['ai_model']} | "
        f"api key from: {key_source}")
    log(f"[CONFIG] Region: {cfg['region']} | Location: {cfg['location']}")
    log(f"[CONFIG] OTT subscriptions: {', '.join(cfg['ott_subscriptions']) or 'none'}")
    log(f"[CONFIG] Window: last {cfg['recent_days']} days, theatre window "
        f"{cfg['theatre_window_days']} days, max {cfg['max_candidates']} candidates")
    return cfg


def trakt_headers(cfg, token=None):
    h = {"Content-Type": "application/json",
         "trakt-api-version": "2",
         "trakt-api-key": cfg["trakt_client_id"],
         "User-Agent": "next-watch"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def trakt_get(cfg, token, path, params=None, optional=False, *, timeout=TRAKT_TIMEOUT):
    debug(f"GET {path} {params or ''}")
    r = requests.get(TRAKT_API + path, headers=trakt_headers(cfg, token),
                     params=params or {}, timeout=timeout)
    debug(f"GET {path} -> {r.status_code}")
    if optional and r.status_code in (403, 404, 405, 410):
        return None
    if r.status_code == 401:
        raise RuntimeError("Trakt rejected the access token (401). "
                           "Delete tokens.json and run again.")
    r.raise_for_status()
    return r.json() if r.content else None


def trakt_get_pages(cfg, token, path, params, max_items, label):
    items = []
    params = dict(params)
    params["limit"] = 1000
    for page in range(1, 11):
        params["page"] = page
        data = trakt_get(cfg, token, path, params, optional=True)
        if not data:
            if page == 1:
                log(f"[{label}] No rows returned")
            break
        items.extend(data)
        log(f"[{label}] page {page}: {len(data)} rows (total {len(items)})")
        if len(data) < 1000 or len(items) >= max_items:
            break
    return items[:max_items]


def pkce_login(cfg):
    has_secret = bool(cfg.get("trakt_client_secret"))
    log(f"[AUTH] Starting OAuth 2.0 + PKCE browser login "
        f"({'with' if has_secret else 'without'} client secret)...")
    verifier = secrets.token_urlsafe(96)[:128]
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    code = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            q = parse_qs(urlparse(self.path).query)
            code["v"] = q.get("code", [None])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<html><body><h3>Trakt login received. "
                             b"You can close this tab.</h3></body></html>")

        def log_message(self, *args):
            pass

    server = HTTPServer(("localhost", 8123), Handler)
    server.timeout = 5
    url = (f"{TRAKT_AUTHORIZE}?response_type=code&client_id={cfg['trakt_client_id']}"
           f"&redirect_uri={REDIRECT_URI}"
           f"&code_challenge={challenge}&code_challenge_method=S256")
    log("[AUTH] ONE-TIME LOGIN - a browser window is opening at trakt.tv:")
    log("[AUTH]   1. Sign in with your EXISTING Trakt account (ignore any 'create")
    log("[AUTH]      profile/sign up' prompts - do NOT create a new account)")
    log("[AUTH]   2. Click 'Authorize' on the permission page")
    log("[AUTH]   3. The browser redirects to localhost and the script continues")
    log(f"[AUTH] This browser step happens only once - the token is cached in "
        f"{os.path.basename(TOKENS_PATH)} and reused/refreshed automatically afterwards.")
    log(f"[AUTH] If the browser does not open, visit:\n       {url}")
    open_browser(url)
    log(f"[AUTH] Waiting for the login callback on {REDIRECT_URI} (5 min timeout)...")
    deadline = time.time() + 300
    next_note = time.time() + 30
    while time.time() < deadline:
        server.handle_request()
        if code.get("v"):
            break
        if time.time() >= next_note:
            remaining = int(deadline - time.time())
            log(f"[AUTH] Still waiting for you to finish the Trakt login in the "
                f"browser ({remaining}s left)...")
            next_note = time.time() + 30
    server.server_close()
    if not code.get("v"):
        sys.exit("[AUTH] Timed out waiting for the Trakt login. Run the script "
                 "again and complete the login in the browser.\n"
                 f"[AUTH] If Trakt shows an error page there, verify your app's "
                 f"redirect URI at app.trakt.tv/settings/apps is exactly "
                 f"'{REDIRECT_URI}'.")
    log("[AUTH] Authorization code received; exchanging it for an access token...")
    body = {
        "grant_type": "authorization_code",
        "code": code["v"],
        "client_id": cfg["trakt_client_id"],
        "redirect_uri": REDIRECT_URI,
        "code_verifier": verifier,
    }
    if has_secret:
        body["client_secret"] = cfg["trakt_client_secret"]
    r = requests.post(TRAKT_TOKEN_URL, json=body, timeout=TRAKT_TIMEOUT)
    if not r.ok:
        sys.exit(f"[AUTH] Token exchange failed ({r.status_code}): {r.text[:300]}\n"
                 f"[AUTH] Hint: verify the redirect URI in your Trakt app settings "
                 f"(app.trakt.tv/settings/apps) is exactly '{REDIRECT_URI}'.")
    tok = r.json()
    tok["saved_at"] = int(time.time())
    save_json(TOKENS_PATH, tok)
    days = int(tok.get("expires_in", 0)) // 86400
    log(f"[AUTH] Success - access token cached to tokens.json (valid ~{days} days)")
    return tok.get("access_token")


def refresh_access_token(cfg, refresh_token):
    body = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": cfg["trakt_client_id"],
    }
    if cfg.get("trakt_client_secret"):
        body["client_secret"] = cfg["trakt_client_secret"]
    try:
        r = requests.post(TRAKT_TOKEN_URL, json=body, timeout=TRAKT_TIMEOUT)
    except requests.RequestException as e:
        log(f"[AUTH] Refresh request failed: {e}")
        return None
    if not r.ok:
        log(f"[AUTH] Refresh rejected ({r.status_code})")
        return None
    tok = r.json()
    tok.setdefault("refresh_token", refresh_token)
    tok["saved_at"] = int(time.time())
    save_json(TOKENS_PATH, tok)
    log("[AUTH] Token refreshed and saved")
    return tok.get("access_token")


def trakt_settings(cfg, token, *, strict=False):
    try:
        r = requests.get(f"{TRAKT_API}/users/settings",
                         headers=trakt_headers(cfg, token), timeout=TRAKT_TIMEOUT)
        if strict and r.status_code != 401:
            r.raise_for_status()
        return r.json() if r.status_code == 200 else None
    except requests.RequestException:
        if strict:
            raise
        return None


def get_access_token(cfg):
    tok = load_json(TOKENS_PATH) or {}
    access = tok.get("access_token")
    if access:
        log("[AUTH] Cached token found in tokens.json; validating...")
        profile = trakt_settings(cfg, access)
        if profile:
            log("[AUTH] Cached token is valid")
            return access, profile
        log("[AUTH] Cached token is expired or invalid")
    else:
        log("[AUTH] No cached token in tokens.json")
    refresh = tok.get("refresh_token")
    if refresh:
        log("[AUTH] Trying token refresh...")
        access = refresh_access_token(cfg, refresh)
        if access:
            profile = trakt_settings(cfg, access)
            if profile:
                return access, profile
        log("[AUTH] Refresh failed; falling back to browser login")
    access = pkce_login(cfg)
    profile = trakt_settings(cfg, access) or {}
    return access, profile


def compact_history_entry(h):
    watched = (h.get("watched_at") or "")[:10]
    if h.get("movie"):
        m = h["movie"]
        return {"what": m.get("title"), "year": m.get("year"),
                "kind": "movie", "watched_at": watched}
    if h.get("episode"):
        e = h["episode"]
        s = h.get("show") or {}
        return {"what": s.get("title"), "year": s.get("year"), "kind": "show",
                "episode": f"S{e.get('season')}E{e.get('number')} {e.get('title') or ''}".strip(),
                "watched_at": watched}
    return None


def fetch_history(cfg, token, slug):
    log(f"[HISTORY] GET /users/{slug}/history (up to {cfg['max_history_items']} entries)...")
    rows = trakt_get_pages(cfg, token, f"/users/{slug}/history",
                           {}, int(cfg["max_history_items"]), "HISTORY")
    history = [compact_history_entry(h) for h in rows]
    history = [h for h in history if h]
    movies = sum(1 for h in history if h["kind"] == "movie")
    log(f"[HISTORY] {len(history)} usable entries ({movies} movies, "
        f"{len(history) - movies} episodes)")
    return history


def fetch_watchlist(cfg, token, slug):
    items = []
    for kind in ("movies", "shows"):
        log(f"[WATCHLIST] GET /users/{slug}/watchlist/{kind}/rank ...")
        data = trakt_get(cfg, token, f"/users/{slug}/watchlist/{kind}/rank",
                         {"limit": 100, "extended": "full"}, optional=True)
        if data is None:
            log(f"[WATCHLIST] {kind} endpoint unavailable")
            continue
        for w in data or []:
            d = w.get(kind[:-1]) or {}
            items.append({"title": d.get("title"), "year": d.get("year"),
                          "kind": kind[:-1],
                          "listed_at": (w.get("listed_at") or "")[:10]})
    if not items:
        log(f"[WATCHLIST] Falling back to GET /users/{slug}/watchlist ...")
        data = trakt_get(cfg, token, f"/users/{slug}/watchlist",
                         {"limit": 200}, optional=True)
        for w in data or []:
            for t in ("movie", "show", "season", "episode"):
                if t in w:
                    items.append({"title": w[t].get("title"), "year": w[t].get("year"),
                                  "kind": t,
                                  "listed_at": (w.get("listed_at") or "")[:10]})
    items = [i for i in items if i.get("title")]
    log(f"[WATCHLIST] {len(items)} items on your 'start watching' list")
    return items


def fetch_recommendations(cfg, token):
    items = []
    for kind in ("movies", "shows"):
        log(f"[RECS] GET /recommendations/{kind} (ignore collected/watchlisted)...")
        data = trakt_get(cfg, token, f"/recommendations/{kind}",
                         {"limit": 20, "ignore_collected": "true",
                          "ignore_watchlisted": "true"},
                         optional=True)
        if data is None:
            log(f"[RECS] {kind} recommendations unavailable")
            continue
        for d in data:
            items.append({"title": d.get("title"), "year": d.get("year"),
                          "kind": kind[:-1], "rating": d.get("rating"),
                          "overview": (d.get("overview") or "")[:160]})
    items = [i for i in items if i.get("title")]
    log(f"[RECS] {len(items)} personal recommendations")
    return items


def parse_date(date_str):
    if not date_str:
        return None
    try:
        return datetime.strptime(date_str[:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def fetch_new_releases(cfg, token):
    cutoff = datetime.now(timezone.utc) - timedelta(days=int(cfg["recent_days"]))
    seen = set()
    out = []

    def add(d, kind, extra):
        title = (d.get("title") or "").strip()
        key = title.lower()
        if not title or key in seen:
            return False
        date_str = d.get("released") if kind == "movie" else d.get("first_aired")
        dt = parse_date(date_str)
        if dt and dt >= cutoff:
            ids = d.get("ids") or {}
            item = {"title": title, "year": d.get("year"), "kind": kind,
                    "trakt_id": ids.get("trakt"), "trakt_slug": ids.get("slug"),
                    "tmdb_id": ids.get("tmdb"),
                    "released": date_str[:10],
                    "rating": d.get("rating"),
                    "language": d.get("language"),
                    "watchers": extra.get("watchers"),
                    "overview": (d.get("overview") or "")[:160]}
            item.update({k: v for k, v in extra.items() if k != "watchers"})
            seen.add(key)
            out.append(item)
            return True
        return False

    for kind in ("movie", "show"):
        log(f"[NEW] GET /{kind}s/trending (extended=full, limit 100)...")
        data = trakt_get(cfg, token, f"/{kind}s/trending",
                         {"limit": 100, "extended": "full"}, optional=True)
        fetched = len(data or [])
        kept = 0
        for w in data or []:
            d = w.get(kind) if isinstance(w, dict) and kind in w else w
            if isinstance(d, dict) and add(d, kind,
                                           {"watchers": w.get("watchers") if isinstance(w, dict) else None}):
                kept += 1
        log(f"[NEW] Trending {kind}s: {fetched} fetched, {kept} released "
            f"within the last {cfg['recent_days']} days")

    log("[NEW] GET /movies/boxoffice (in theatres now)...")
    data = trakt_get(cfg, token, "/movies/boxoffice",
                     {"extended": "full"}, optional=True)
    box = 0
    for b in data or []:
        m = b.get("movie") or {}
        extra = {"watchers": None, "boxoffice_revenue": b.get("revenue"),
                 "in_theatre_boxoffice": True}
        if add(m, "movie", extra):
            box += 1
    log(f"[NEW] Box office: {box} in-theatre movies added "
        f"({'unavailable' if data is None else 'top ' + str(len(data or []))})")

    out.sort(key=lambda x: (bool(x.get("in_theatre_boxoffice")),
                            x.get("watchers") or 0), reverse=True)
    out = out[:int(cfg["max_candidates"])]
    log(f"[NEW] {len(out)} unique candidates after sorting "
        f"(box-office first, then watchers) and capping")
    return out


def parse_watchnow(data, region):
    if not isinstance(data, dict):
        return None
    node = None
    for key in (region.lower(), region.upper()):
        if isinstance(data.get(key), dict):
            node = data[key]
            break
    if node is None:
        for v in data.values():
            if isinstance(v, dict) and any(k in v for k in ("subscription", "purchase", "free")):
                node = v
                break
    if node is None:
        return None
    out = {}
    for key in ("subscription", "purchase", "free"):
        names = set()
        for s in node.get(key) or []:
            if isinstance(s, dict):
                name = s.get("source") or s.get("name") or s.get("title")
                if name:
                    names.add(str(name))
            elif isinstance(s, str):
                names.add(s)
        out[key] = sorted(names)
    if not any(out.values()):
        return None
    return out


def tmdb_providers(cfg, kind, tmdb_id):
    api_key = cfg.get("tmdb_api_key")
    if not api_key or not tmdb_id:
        return None
    path = "movie" if kind == "movie" else "tv"
    try:
        r = requests.get(f"{TMDB_API}/{path}/{tmdb_id}/watch/providers",
                         params={"api_key": api_key}, timeout=20)
    except requests.RequestException:
        return None
    if not r.ok:
        return None
    node = (r.json().get("results") or {}).get(str(cfg["region"]).upper()) or {}
    out = {"subscription": [p.get("provider_name") for p in node.get("flatrate") or [] if p.get("provider_name")],
           "purchase": [p.get("provider_name") for p in (node.get("rent") or []) + (node.get("buy") or []) if p.get("provider_name")],
           "free": [p.get("provider_name") for p in node.get("free") or [] if p.get("provider_name")]}
    out = {k: sorted(set(v)) for k, v in out.items()}
    if not any(out.values()):
        return None
    return out


def normalize_name(s):
    return "".join(ch for ch in str(s).lower() if ch.isalnum())


def matches_subscription(source, subs):
    s = normalize_name(source)
    if not s:
        return False
    for sub in subs:
        t = normalize_name(sub)
        if t and (t in s or s in t):
            return True
    return False


def fetch_availability(cfg, token, item):
    region = str(cfg["region"]).lower()
    if item.get("trakt_id"):
        data = trakt_get(cfg, token,
                         f"/{item['kind']}s/{item['trakt_id']}/watchnow/{region}",
                         {"extended": "streaming_ranks"}, optional=True)
        providers = parse_watchnow(data, region)
        if providers is not None:
            return providers, "trakt-watchnow"
    providers = tmdb_providers(cfg, item["kind"], item.get("tmdb_id"))
    if providers is not None:
        return providers, "tmdb"
    return None, None


def theatre_status(cfg, token, item):
    if item["kind"] != "movie" or not item.get("trakt_id"):
        return None
    region = str(cfg["region"]).lower()
    data = trakt_get(cfg, token, f"/movies/{item['trakt_id']}/releases/{region}",
                     optional=True)
    dates = []
    for rel in data or []:
        if (rel.get("release_type") or "") in ("theatrical", "premiere") and rel.get("release_date"):
            dates.append(rel["release_date"][:10])
    if not dates:
        return None
    first = min(dates)
    dt = parse_date(first)
    if dt is None:
        return None
    age = (datetime.now(timezone.utc) - dt).days
    if 0 <= age <= int(cfg["theatre_window_days"]):
        return f"in theatres in {cfg['location'] or cfg['region']} since {first}"
    return None


def build_theatre_list(cfg, token, new_releases):
    log("[THEATRE] Building 'now in theatres' list "
        f"({', '.join(THEATRE_LANGUAGES.values())})...")
    entries = []
    seen = set()
    for item in new_releases:
        if item.get("in_theatre_boxoffice"):
            detail = "weekend box office top 10"
        else:
            try:
                status = theatre_status(cfg, token, item)
            except Exception:
                status = None
            if not status:
                continue
            detail = status
        lang = (item.get("language") or "").lower()
        label = THEATRE_LANGUAGES.get(lang)
        if not label:
            continue
        key = item["title"].lower()
        if key in seen:
            continue
        seen.add(key)
        entries.append({"title": item["title"], "year": item.get("year"),
                        "language": label, "lang": lang,
                        "trakt_id": item.get("trakt_id"), "trakt_slug": item.get("trakt_slug"),
                        "released": item.get("released"),
                        "rating": item.get("rating"), "detail": detail,
                        "boxoffice": bool(item.get("in_theatre_boxoffice"))})
    lang_order = {lang: i for i, lang in enumerate(THEATRE_LANGUAGES)}
    entries.sort(key=lambda e: (lang_order.get(e["lang"], 99),
                                not e["boxoffice"],
                                e.get("released") or ""))
    log(f"[THEATRE] {len(entries)} movies currently in theatres")
    return entries


def print_theatre(entries):
    line = "=" * 64
    print("\n" + line)
    print("  NOW IN THEATRES (English / Hindi / Japanese)")
    print(line)
    if not entries:
        print("  (none found)")
    for e in entries:
        rating = ""
        if isinstance(e.get("rating"), (int, float)) and e["rating"]:
            rating = f" | Trakt rating {e['rating']:.1f}"
        print(f"  [{e['language']}] {e['title']} ({e.get('year')}) - "
              f"{e['detail']}{rating}")
    print(line)


def describe_availability(cfg, item, providers):
    parts = []
    subs = cfg["ott_subscriptions"]
    if providers:
        sub_sources = providers.get("subscription") or []
        on = [s for s in sub_sources if matches_subscription(s, subs)]
        other = [s for s in sub_sources if s not in on]
        if on:
            parts.append("on your OTT subscriptions: " + ", ".join(on))
        if other:
            parts.append("streaming on: " + ", ".join(other[:6]))
        buy = providers.get("purchase") or []
        if buy:
            parts.append("rent/buy: " + ", ".join(buy[:5]))
        free = providers.get("free") or []
        if free:
            parts.append("free on: " + ", ".join(free[:3]))
    if not parts:
        parts.append("availability unknown")
    return "; ".join(parts)


def fetch_user_reviews(cfg, token, kind, trakt_id, max_reviews=3):
    if not trakt_id:
        return []
    data = trakt_get(cfg, token, f"/{kind}s/{trakt_id}/comments/likes",
                     {"limit": 10}, optional=True)
    out = []
    for c in data or []:
        if not isinstance(c, dict) or not c.get("review") or c.get("spoiler"):
            continue
        text = (c.get("comment") or "").strip()
        if not text:
            continue
        out.append({"user": (c.get("user") or {}).get("username") or "user",
                    "user_rating": (c.get("user_ratings") or {}).get("rating"),
                    "likes": c.get("likes") or 0,
                    "text": text[:300]})
        if len(out) >= max_reviews:
            break
    return out


def build_candidates(cfg, token, new_releases, history, watchlist):
    watched = {h["what"].lower() for h in history if h.get("what")}
    planned = {w["title"].lower() for w in watchlist if w.get("title")}
    candidates = []
    total = len(new_releases)
    skipped = 0
    known = 0
    reviews_found = 0
    log(f"[AVAIL] Checking streaming availability for {total} candidates "
        f"in region {cfg['region']}...")
    t0 = time.time()
    for i, item in enumerate(new_releases, 1):
        title = item["title"]
        if title.lower() in watched:
            skipped += 1
            debug(f"skip (already watched): {title}")
            continue
        providers, source = fetch_availability(cfg, token, item)
        if providers:
            known += 1
        availability = describe_availability(cfg, item, providers)
        candidate = {"title": title, "year": item["year"],
                     "kind": item["kind"], "released": item.get("released"),
                     "trakt_rating": item.get("rating"),
                     "availability": availability,
                     "overview": item.get("overview", ""),
                     "trakt_id": item.get("trakt_id")}
        if title.lower() in planned:
            candidate["on_watchlist"] = True
        if len(candidates) < REVIEW_TOP_N:
            reviews = fetch_user_reviews(cfg, token, item["kind"],
                                         item.get("trakt_id"))
            if reviews:
                candidate["reviews"] = reviews
                reviews_found += 1
                log(f"[REVIEWS] {len(reviews)} Trakt user reviews for {title}")
        candidates.append(candidate)
        tag = f"[{source}]" if source else "[no source]"
        watch_tag = " (on your watchlist)" if "on_watchlist" in candidate else ""
        log(f"[AVAIL {i}/{total}] {title} ({item.get('year')}) {tag} "
            f"{availability}{watch_tag}")
    log(f"[AVAIL] Done: {len(candidates)} candidates "
        f"({known} with streaming data, {skipped} skipped as already watched, "
        f"user reviews attached for {reviews_found})")
    log_duration(t0, "[AVAIL] Availability stage complete")
    return candidates


def ai_chat(cfg, system, user, temperature=0.4):
    url = str(cfg["ai_url"]).strip()
    if not url.endswith("/chat/completions"):
        url = url.rstrip("/") + "/chat/completions"
    debug(f"AI POST {url} (model={cfg['ai_model']}, "
          f"user payload {len(user) / 1024:.1f} KB)")
    last_error = None
    for attempt in range(1, AI_RETRIES + 1):
        try:
            r = requests.post(url,
                              headers={"Authorization": f"Bearer {cfg['ai_api_key']}",
                                       "Content-Type": "application/json"},
                              json={"model": cfg["ai_model"],
                                    "temperature": temperature,
                                    "messages": [{"role": "system", "content": system},
                                                 {"role": "user", "content": user}]},
                              timeout=AI_TIMEOUT)
        except requests.RequestException as e:
            last_error = e
            log(f"[AI] Attempt {attempt}/{AI_RETRIES} failed: {e}")
            if attempt < AI_RETRIES:
                wait = 10 * attempt
                log(f"[AI] Retrying in {wait}s...")
                time.sleep(wait)
            continue
        if r.ok:
            content = r.json()["choices"][0]["message"]["content"]
            debug(f"AI response length: {len(content)} chars")
            return content
        last_error = RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}")
        if r.status_code in (429, 500, 502, 503, 504) and attempt < AI_RETRIES:
            wait = 10 * attempt
            log(f"[AI] Attempt {attempt}/{AI_RETRIES} got HTTP {r.status_code}; "
                f"retrying in {wait}s...")
            time.sleep(wait)
            continue
        raise RuntimeError(f"AI request failed ({r.status_code}): {r.text[:400]}")
    raise RuntimeError(f"AI request failed after {AI_RETRIES} attempts: {last_error}")


def extract_json(text):
    if not text:
        return None
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:]
        cleaned = cleaned.strip()
    try:
        return json.loads(cleaned)
    except ValueError:
        pass
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(cleaned[start:end + 1])
        except ValueError:
            return None
    return None


def build_questionnaire(cfg, history):
    titles = []
    seen = set()
    for h in history:
        t = h.get("what")
        if t and t.lower() not in seen:
            seen.add(t.lower())
            titles.append(f"{t} ({h.get('year')})")
    titles = titles[:60]
    schema = {"questions": [{"id": "mood",
                             "question": "What is your mood right now?",
                             "options": ["option 1", "option 2"]}]}
    system = ("You are a concise watch-recommendation assistant. "
              "Respond only with valid JSON, no markdown.")
    user = ("Based on the user's recent watch history below, generate at most "
            f"{cfg['question_limit']} short questions to understand what they should "
            "watch tonight (for example mood, genre, language, format movie vs show, "
            "time available). Give each question 2-5 short options.\n"
            f"Recent watch history (most recent first): {json.dumps(titles)}\n"
            "Respond ONLY with JSON matching exactly this structure: "
            f"{json.dumps(schema)}")
    log(f"[AI] Requesting questionnaire from {cfg['ai_model']} "
        f"({len(titles)} history titles sent)...")
    t0 = time.time()
    try:
        text = ai_chat(cfg, system, user, temperature=0.3)
    except RuntimeError as e:
        log(f"[AI] Questionnaire request failed: {e}")
        log("[AI] Continuing without questions (AI will decide everything)")
        return []
    data = extract_json(text) or {}
    questions = [q for q in (data.get("questions") or []) if q.get("question")]
    questions = questions[:int(cfg["question_limit"])]
    log_duration(t0, f"[AI] Questionnaire ready: {len(questions)} questions")
    return questions


def ask_questions(questions):
    answers = {}
    if not questions:
        log("[QUESTIONS] No questions to ask (AI will decide everything)")
        return answers
    print("\nA few quick questions - press Enter on any of them to skip "
          "and let the AI decide. Multiple choices can be comma-separated "
          "(e.g. 1,3):")
    for q in questions:
        opts = [str(o) for o in (q.get("options") or []) if str(o).strip()][:5]
        print(f"\n{q.get('question')}")
        for i, o in enumerate(opts, 1):
            print(f"  {i}. {o}")
        try:
            raw = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            raw = ""
        key = q.get("id") or q.get("question")
        if not raw:
            answers[key] = None
            continue
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        selected = []
        for p in parts:
            if p.isdigit() and 0 < int(p) <= len(opts):
                selected.append(opts[int(p) - 1])
            else:
                selected.append(p)
        answers[key] = selected[0] if len(selected) == 1 else selected
    answered = sum(1 for v in answers.values() if v)
    log(f"[QUESTIONS] {answered} answered, "
        f"{len(answers) - answered} left blank for the AI to decide")
    return answers


def load_recommendation_history():
    data = load_json(HISTORY_PATH) or {}
    if not isinstance(data.get("rejected"), list):
        data["rejected"] = []
    if not isinstance(data.get("recommended"), list):
        data["recommended"] = []
    return data


def record_round(hist, recs, outcome):
    today = datetime.now(timezone.utc).date().isoformat()
    for r in recs or []:
        title = r.get("title")
        if not title:
            continue
        low = title.lower()
        hist["recommended"] = [e for e in hist["recommended"]
                               if not (e.get("title", "").lower() == low
                                       and e.get("date") == today
                                       and e.get("outcome") == outcome)]
        hist["recommended"].append({"title": title, "year": r.get("year"),
                                    "kind": r.get("kind"), "date": today,
                                    "outcome": outcome})
        if outcome == "rejected":
            hist["rejected"] = [e for e in hist["rejected"]
                                if (e.get("title") or "").lower() != low]
            hist["rejected"].append({"title": title, "year": r.get("year"),
                                     "kind": r.get("kind"), "date": today})
    save_json(HISTORY_PATH, hist)


def build_recommendation(cfg, history, watchlist, recs, candidates, answers,
                         excluded=None, round_no=1, past_recs=None,
                         questions=None):
    excluded = list(excluded or [])
    past_recs = list(past_recs or [])[-50:]
    payload_candidates = [{k: v for k, v in c.items() if k != "trakt_id"}
                          for c in candidates]
    payload = {
        "today": datetime.now(timezone.utc).date().isoformat(),
        "user_location": cfg["location"],
        "user_ott_subscriptions": cfg["ott_subscriptions"],
        "user_preference_answers": answers,
        "preference_questions_asked": [
            {"id": q.get("id"), "question": q.get("question"),
             "options": q.get("options")} for q in (questions or [])
        ],
        "watch_history_with_timestamps": history,
        "watchlist_start_watching": watchlist,
        "trakt_recommendations": recs,
        "recent_release_candidates_with_availability": payload_candidates,
        "excluded_titles_previously_rejected": excluded,
        "past_recommendation_history": past_recs,
    }
    schema = {"recommendations": [
        {"rank": 1, "title": "", "year": "", "kind": "",
         "where_to_watch": "", "why": ""}]}
    system = (
        "You are an expert personal watch advisor. From the provided data, "
        "pick the 5 best next watches for the user, ranked best first.\n"
        "Rules:\n"
        "- Never pick something already fully watched in their history.\n"
        "- Never pick any title listed in 'excluded_titles_previously_rejected' "
        "(those were rejected earlier in THIS run).\n"
        "- 'past_recommendation_history' lists titles recommended in PREVIOUS "
        "runs with their outcome. WEIGHT titles with outcome 'rejected' LOW: "
        "the user may simply not have been in the mood at the time, so they "
        "are still allowed, but rank them behind equally fitting fresh "
        "options and prefer different styles. Do not repeat titles with "
        "outcome 'accepted' from recent runs unless the next season/episode "
        "is the natural next step.\n"
        "- User preference answers may be null (skipped), a single value, or a "
        "list of comma-separated choices; interpret them against the matching "
        "question and options in 'preference_questions_asked'. For null "
        "answers, decide on your own based on their watch history and Trakt "
        "recommendations.\n"
        "- STRONGLY prioritize items that stream on one of the user's OTT "
        "subscriptions. Streaming source names may be slugs like 'netflix', "
        "'prime', 'jiocinema'.\n"
        "- Candidates may include 'reviews': real Trakt user reviews with "
        "ratings and likes - use them to judge how well received a title is.\n"
        "- Balance novelty (recent releases) with their taste; taste fit "
        "matters more than novelty.\n"
        "- Items marked on_watchlist are ones the user already plans to watch.\n"
        "- Keep each 'why' to 2 sentences maximum.\n"
        "- Return EXACTLY 5 recommendations, ranked 1 to 5.\n"
        "Respond ONLY with JSON matching exactly this structure:\n"
        + json.dumps(schema, indent=2)
    )
    user = json.dumps(payload, ensure_ascii=False, indent=1)
    log(f"[AI] Round {round_no}: requesting 5 ranked recommendations from "
        f"{cfg['ai_model']} (payload {len(user) / 1024:.1f} KB; "
        f"history={len(history)}, watchlist={len(watchlist)}, "
        f"recs={len(recs)}, candidates={len(candidates)}, "
        f"excluded={len(excluded)})...")
    log("[AI] Waiting for the model (this can take a few minutes; "
        "retries automatically on timeout)...")
    t0 = time.time()
    text = ai_chat(cfg, system, user, temperature=0.4)
    log_duration(t0, "[AI] Response received")
    result = extract_json(text)
    if result and result.get("recommendations"):
        log("[AI] Parsed recommendation JSON successfully")
    else:
        log("[AI] WARNING: could not parse JSON from the response")
    return result, text


def print_recommendations(result):
    recs = result.get("recommendations") or []
    line = "=" * 64
    print("\n" + line)
    print("  YOUR NEXT WATCH - TOP 5 RECOMMENDATIONS")
    print(line)
    for i, r in enumerate(recs[:5], 1):
        print(f"\n  {i}. {r.get('title')} ({r.get('year')}) "
              f"[{str(r.get('kind') or '').strip().lower()}]")
        if r.get("where_to_watch"):
            print(f"     Watch on: {r['where_to_watch']}")
        if r.get("why"):
            print(f"     Why: {r['why']}")
    print("\n" + line)


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    started = time.time()
    log("Next Watch started")

    stage(1, 5, "Configuration and Trakt authentication")
    cfg = load_config()
    token, profile = get_access_token(cfg)
    user = (profile.get("user") or {}) if isinstance(profile, dict) else {}
    slug = (user.get("ids") or {}).get("slug") or "me"
    log(f"[AUTH] Signed in as: {user.get('name') or user.get('username') or slug}")

    stage(2, 5, "Fetching your Trakt data")
    t0 = time.time()
    history = fetch_history(cfg, token, slug)
    watchlist = fetch_watchlist(cfg, token, slug)
    recs = fetch_recommendations(cfg, token)
    log_duration(t0, f"[TRAKT] Data fetched: history={len(history)}, "
                     f"watchlist={len(watchlist)}, recommendations={len(recs)}")

    stage(3, 5, "Recent releases, availability and reviews")
    t0 = time.time()
    new_releases = fetch_new_releases(cfg, token)
    candidates = build_candidates(cfg, token, new_releases, history, watchlist)
    theatre_entries = build_theatre_list(cfg, token, new_releases)
    if not candidates:
        log("[NEW] No new-release candidates; the AI will rely on "
            "watchlist/recommendations only")
    log_duration(t0, "[NEW] Release, availability, review and theatre stage complete")

    stage(4, 5, "Preference questions")
    questions = build_questionnaire(cfg, history)
    answers = ask_questions(questions)

    stage(5, 5, "AI recommendation")
    hist = load_recommendation_history()
    past_recs = hist.get("recommended") or []
    log(f"[HISTORY] {len(past_recs)} past recommendations loaded as taste "
        f"context (rejected titles weighted low, not excluded)")
    excluded = []
    round_no = 1
    while True:
        log(f"[AI] --- Recommendation round {round_no} ---")
        try:
            result, raw = build_recommendation(cfg, history, watchlist, recs,
                                               candidates, answers,
                                               excluded, round_no, past_recs,
                                               questions)
        except RuntimeError as e:
            sys.exit(f"\n[AI] Final call failed: {e}")
        if not (result and result.get("recommendations")):
            print("\nAI response (could not parse as JSON):\n")
            print(raw)
            break
        print_recommendations(result)
        titles = [r.get("title") for r in result["recommendations"]
                  if r.get("title")]
        try:
            ans = input("\nApprove? [y = accept / n = another round with new "
                        "picks / q = quit]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            ans = "q"
        if ans.startswith("y"):
            record_round(hist, result["recommendations"], "accepted")
            log("[HISTORY] Accepted round saved to recommendation_history.json")
            log("[AI] Recommendation approved - done")
            break
        record_round(hist, result["recommendations"], "rejected")
        if ans.startswith("q"):
            log("[HISTORY] Round recorded as rejected; saved to "
                "recommendation_history.json")
            log("[AI] Quit without accepting a recommendation")
            break
        excluded.extend(titles)
        log(f"[AI] Round {round_no} rejected - excluding: {', '.join(titles)}")
        round_no += 1

    print_theatre(theatre_entries)
    log(f"Total run time: {time.time() - started:.1f}s")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nCancelled.")
    except requests.RequestException as e:
        sys.exit(f"\nNetwork error: {e}")
