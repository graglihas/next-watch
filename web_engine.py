"""Application state for the Next Watch browser interface."""

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import threading
import time
from urllib.parse import urlencode, urlsplit

import requests

import next_watch as engine
from trakt_media import recommendation_reference, release_reference


class AppError(Exception):
    """An error that can be shown in the dashboard."""


SECRETS = ("trakt_client_secret", "ai_api_key", "tmdb_api_key")
EDITABLE = ("trakt_client_id", "ai_url", "ai_model", "region", "location",
            "ott_subscriptions", "recent_days", "theatre_window_days",
            "max_history_items", "max_candidates", "question_limit")
LIMITS = {
    "recent_days": (1, 3650), "theatre_window_days": (1, 365),
    "max_history_items": (1, 10000), "max_candidates": (1, 100),
    "question_limit": (0, 10),
}
DEMO_QUESTIONS = [
    {"question": "What are you in the mood for?", "options": ["A slow burn", "Something funny", "A big adventure", "A good mystery"]},
    {"question": "Movie or series?", "options": ["Movie", "Series", "Either"]},
    {"question": "How much time do you have?", "options": ["Under an hour", "A full evening", "All weekend"]},
]
DEMO_TITLES = [
    ("Signal at Dusk", 2025, "movie", "A thoughtful mystery set inside a remote observatory.", "Example Stream"),
    ("The Sunday Table", 2024, "show", "A warm ensemble comedy about a family restaurant.", "Example Plus"),
    ("A Map of the Sea", 2025, "movie", "A windswept adventure with a quietly moving ending.", "Example Cinema"),
    ("Night Shift Radio", 2025, "show", "A late-night radio host follows a trail of strange calls.", "Example Series"),
    ("The Long Way Home", 2024, "movie", "An easygoing road movie about two old friends.", "Example Classics"),
    ("Stillwater Station", 2025, "show", "A compact mystery with a new lead in every episode.", "Example Plus"),
    ("Cloud Atlas Café", 2025, "movie", "A gentle comedy set in one tiny hillside café.", "Example Stream"),
    ("Silver Current", 2024, "movie", "An adventure about two sisters sailing an uncharted route.", "Example Cinema"),
    ("The Last Tram", 2025, "show", "An atmospheric drama that unfolds across one night.", "Example Series"),
    ("Firefly Valley", 2025, "movie", "A low-key family mystery with a playful sense of place.", "Example Classics"),
]
DEMO_THEATRES = [
    {"title": "The Quiet Orbit", "year": 2025, "language": "English", "detail": "Weekend box office", "rating": 7.8},
    {"title": "Paper Monsoon", "year": 2025, "language": "Hindi", "detail": "Recent theatrical release", "rating": 8.1},
    {"title": "Snow Over Nara", "year": 2025, "language": "Japanese", "detail": "Recent theatrical release", "rating": 7.6},
]


def write_json(path, contents):
    """Keep the prior file intact if a write is interrupted."""
    path = Path(path)
    fd, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(contents, file, ensure_ascii=False, indent=2)
            file.write("\n")
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def read_settings():
    path = Path(engine.CONFIG_PATH)
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
        if not isinstance(data, dict):
            raise ValueError
    except (OSError, ValueError):
        raise AppError("config.json could not be read. Check that it contains a JSON object.") from None
    return {**engine.DEFAULT_CONFIG, **data}


def configured(value):
    value = str(value or "").strip()
    return bool(value and not value.startswith("PASTE_"))


def runtime_config():
    cfg = read_settings()
    cfg["ai_api_key"] = os.environ.get("AI_API_KEY", "").strip() or cfg["ai_api_key"]
    if not isinstance(cfg["ott_subscriptions"], list):
        cfg["ott_subscriptions"] = []
    return cfg


def theatre_entries(cfg, token, releases):
    entries = engine.build_theatre_list(cfg, token, releases)
    return [{**entry, "media": release_reference(entry)} for entry in entries]


def history_rows():
    rows = engine.load_recommendation_history()["recommended"]
    return [row for row in reversed(rows) if isinstance(row, dict) and row.get("title")]


def user_name(profile):
    user = (profile or {}).get("user") or {}
    return user.get("name") or user.get("username") or ""


def clean_error(error):
    if isinstance(error, AppError):
        return str(error)
    if isinstance(error, requests.HTTPError):
        status = error.response.status_code
        if status == 401:
            return "Trakt rejected the saved sign-in. Connect Trakt again in Settings."
        if status == 403:
            return "Trakt denied access (HTTP 403). Check your Trakt application permissions."
        if status == 429:
            return "Trakt is limiting requests. Wait a moment and try again."
        return f"Trakt returned an error (HTTP {status}). Try again in a moment."
    if isinstance(error, requests.RequestException):
        return "Could not reach an external service. Check your connection and try again."
    if isinstance(error, RuntimeError):
        if "401" in str(error) and "Trakt" in str(error):
            return "Trakt rejected the saved sign-in. Connect Trakt again in Settings."
        match = re.match(r"AI request failed \((\d+)\)", str(error))
        if match:
            return f"The AI provider returned HTTP {match[1]}. Check your AI settings and try again."
        if str(error).startswith("AI request failed"):
            return "The AI provider did not respond. Check the endpoint and try again."
    return "Next Watch could not complete this action. Check your settings and try again."


class WatchApp:
    def __init__(self, directory):
        engine.CONFIG_PATH = directory / "config.json"
        engine.TOKENS_PATH = directory / "tokens.json"
        engine.HISTORY_PATH = directory / "recommendation_history.json"
        engine.save_json = write_json
        self.lock = threading.RLock()
        self.job = None
        self.session = None
        self.theatres = None
        self.error = ""
        self.notice = ""
        self.profile = ""
        self.oauth = None

    def settings(self):
        cfg = read_settings()
        return {
            "values": {key: cfg[key] for key in EDITABLE},
            "saved": {key: configured(cfg[key]) for key in SECRETS},
            "environment_key": bool(os.environ.get("AI_API_KEY", "").strip()),
        }

    def state(self):
        try:
            cfg = runtime_config()
            setup_error = ""
        except AppError as error:
            cfg = engine.DEFAULT_CONFIG
            setup_error = str(error)
        tokens = engine.load_json(engine.TOKENS_PATH) or {}
        return {
            "missing": [label for key, label in [
                ("trakt_client_id", "Trakt client ID"), ("ai_api_key", "AI API key"),
                ("ai_url", "AI endpoint"), ("ai_model", "AI model")
            ] if not configured(cfg[key])],
            "trakt_saved": isinstance(tokens, dict) and bool(tokens.get("access_token") or tokens.get("refresh_token")),
            "profile": self.profile,
            "location": cfg["location"],
            "region": cfg["region"],
            "subscriptions": cfg["ott_subscriptions"],
            "session": self.session["view"] if self.session else None,
            "theatres": DEMO_THEATRES if self.session and self.session["demo"] else self.theatres,
            "job": self.job,
            "error": self.error or setup_error,
            "notice": self.notice,
        }

    def save_settings(self, body):
        self.ensure_idle()
        cfg = read_settings()
        old_client_id = cfg["trakt_client_id"]
        for key in EDITABLE:
            if key not in body:
                continue
            value = body[key]
            if key in LIMITS:
                low, high = LIMITS[key]
                if type(value) is not int or not low <= value <= high:
                    raise AppError(f"{key.replace('_', ' ').capitalize()} must be between {low} and {high}.")
            elif key == "ott_subscriptions":
                if not isinstance(value, list) or len(value) > 50 or any(not isinstance(item, str) or len(item) > 90 for item in value):
                    raise AppError("Enter up to 50 streaming services, one per line.")
                value = list(dict.fromkeys(item.strip() for item in value if item.strip()))
            elif not isinstance(value, str) or len(value) > 1000:
                raise AppError("A settings field is too long or invalid.")
            else:
                value = value.strip()
            cfg[key] = value
        cfg["region"] = str(cfg["region"]).upper()
        try:
            endpoint = urlsplit(cfg["ai_url"])
            valid_endpoint = (
                endpoint.scheme in ("http", "https") and endpoint.hostname and
                not (endpoint.username or endpoint.password or endpoint.query or endpoint.fragment)
            )
            _ = endpoint.port
        except ValueError:
            valid_endpoint = False
        if not valid_endpoint:
            raise AppError("Enter a valid HTTP or HTTPS AI endpoint.")
        if not re.fullmatch(r"[A-Z]{2}", cfg["region"]):
            raise AppError("Enter a two-letter country code, such as US.")
        clear = body.get("clear", [])
        if not isinstance(clear, list):
            raise AppError("Invalid credentials request.")
        for key in SECRETS:
            value = body.get(key)
            if key in clear:
                cfg[key] = ""
            elif value:
                if not isinstance(value, str) or len(value) > 2048:
                    raise AppError("A credential is too long or invalid.")
                cfg[key] = value.strip()
        write_json(engine.CONFIG_PATH, cfg)
        if cfg["trakt_client_id"] != old_client_id:
            self.profile = ""
            self.oauth = None
            if Path(engine.TOKENS_PATH).exists():
                write_json(engine.TOKENS_PATH, {})
        self.error, self.notice = "", "Settings saved."

    def begin_trakt(self):
        self.ensure_idle()
        cfg = runtime_config()
        if not configured(cfg["trakt_client_id"]):
            raise AppError("Save your Trakt client ID in Settings first.")
        verifier = secrets.token_urlsafe(72)
        state = secrets.token_urlsafe(32)
        self.oauth = (state, verifier, cfg, time.monotonic() + 300)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        return engine.TRAKT_AUTHORIZE + "?" + urlencode({
            "response_type": "code", "client_id": cfg["trakt_client_id"],
            "redirect_uri": engine.REDIRECT_URI, "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256",
        })

    def finish_trakt(self, query):
        self.ensure_idle()
        if not self.oauth:
            raise AppError("Start the Trakt sign-in again from Settings.")
        state, verifier, cfg, deadline = self.oauth
        if time.monotonic() > deadline or not secrets.compare_digest(query.get("state", "").encode(), state.encode()):
            raise AppError("The Trakt sign-in link expired or was invalid. Try again from Settings.")
        self.oauth = None
        if not query.get("code"):
            raise AppError("Trakt sign-in was cancelled.")
        body = {
            "grant_type": "authorization_code", "code": query["code"],
            "client_id": cfg["trakt_client_id"], "redirect_uri": engine.REDIRECT_URI,
            "code_verifier": verifier,
        }
        if cfg["trakt_client_secret"]:
            body["client_secret"] = cfg["trakt_client_secret"]

        def connect():
            response = requests.post(engine.TRAKT_TOKEN_URL, json=body, timeout=engine.TRAKT_TIMEOUT)
            if not response.ok:
                raise AppError(f"Trakt sign-in failed (HTTP {response.status_code}). Check the client ID and redirect URI in Settings.")
            tokens = response.json()
            if not tokens.get("access_token"):
                raise AppError("Trakt did not return an access token. Try connecting again.")
            tokens["saved_at"] = int(time.time())
            write_json(engine.TOKENS_PATH, tokens)
            profile = engine.trakt_settings(cfg, tokens["access_token"], strict=True)
            if not profile:
                raise AppError("Trakt rejected the new sign-in. Reconnect Trakt in Settings.")
            with self.lock:
                self.profile = user_name(profile)
                self.notice = "Trakt connected."
        self.queue("Connecting to Trakt", connect)

    def auth(self, cfg):
        if not configured(cfg["trakt_client_id"]):
            raise AppError("Save your Trakt client ID in Settings first.")
        tokens = engine.load_json(engine.TOKENS_PATH) or {}
        token = tokens.get("access_token")
        profile = engine.trakt_settings(cfg, token, strict=True) if token else None
        if not profile and tokens.get("refresh_token"):
            token = engine.refresh_access_token(cfg, tokens["refresh_token"])
            profile = engine.trakt_settings(cfg, token, strict=True) if token else None
        with self.lock:
            self.profile = user_name(profile)
        if not profile:
            if tokens.get("access_token") or tokens.get("refresh_token"):
                raise AppError("Trakt rejected the saved sign-in. Reconnect Trakt in Settings.")
            raise AppError("Connect your Trakt account in Settings to continue.")
        user = profile.get("user") or {}
        return token, (user.get("ids") or {}).get("slug") or "me"

    def ensure_idle(self):
        if self.job:
            raise AppError("Wait for the current operation to finish.")

    def queue(self, message, action):
        self.ensure_idle()
        self.error, self.notice = "", ""
        self.job = message

        def worker():
            try:
                action()
            except Exception as error:
                with self.lock:
                    self.error = clean_error(error)
            finally:
                with self.lock:
                    self.job = None

        threading.Thread(target=worker, daemon=True).start()

    def progress(self, message):
        with self.lock:
            self.job = message

    def set_error(self, error):
        with self.lock:
            self.error, self.notice = clean_error(error), ""

    def start(self, demo):
        self.ensure_idle()
        if self.session and self.session["view"]["phase"] == "results":
            raise AppError("Save or end the current round before starting a new session.")
        cfg = runtime_config() if not demo else {}
        if not demo:
            missing = self.state()["missing"]
            if missing:
                raise AppError("Complete your Trakt and AI settings to get personalized picks.")
        session = {
            "demo": demo, "cfg": cfg, "excluded": [], "round": 1,
            "data": None, "questions": [], "answers": {},
            "view": {"phase": "preparing", "demo": demo, "round": 1},
        }
        self.session = session

        def prepare():
            if demo:
                history, watchlist, personal, candidates, releases = [], [], [], [], []
                questions = DEMO_QUESTIONS
            else:
                token, slug = self.auth(cfg)
                self.progress("Syncing your Trakt history and watchlist")
                history = engine.fetch_history(cfg, token, slug)
                watchlist = engine.fetch_watchlist(cfg, token, slug)
                personal = engine.fetch_recommendations(cfg, token)
                self.progress("Checking recent releases, streaming and reviews")
                releases = engine.fetch_new_releases(cfg, token)
                candidates = engine.build_candidates(cfg, token, releases, history, watchlist)
                theatres = theatre_entries(cfg, token, releases)
                with self.lock:
                    self.theatres = theatres
                self.progress("Putting together your preference questions")
                try:
                    questions = engine.build_questionnaire(cfg, history)
                except (AttributeError, TypeError, ValueError):
                    questions = []
            cleaned = []
            for question in questions:
                if not isinstance(question, dict) or not question.get("question"):
                    continue
                label = str(question["question"]).strip()
                options = question.get("options")
                cleaned.append({"id": f"q{len(cleaned) + 1}", "question": label,
                                "options": [str(option) for option in options[:5]] if isinstance(options, list) else []})
            with self.lock:
                session["questions"] = cleaned
                session["releases"] = releases
                session["data"] = (history, watchlist, personal, candidates)
                session["view"].update(phase="questions", questions=cleaned)
        self.queue("Opening your demo session" if demo else "Connecting to Trakt", prepare)

    def recommend(self, body):
        self.ensure_idle()
        if not self.session or self.session["view"]["phase"] not in ("questions", "retry"):
            raise AppError("Start a recommendation session first.")
        session = self.session
        if session["view"]["phase"] == "questions":
            incoming = body.get("answers")
            if not isinstance(incoming, dict):
                raise AppError("Invalid preference answers.")
            for question in session["questions"]:
                key = question["id"]
                values = incoming.get(key) or []
                if not isinstance(values, list) or len(values) > 6 or any(not isinstance(value, str) or len(value) > 180 for value in values):
                    raise AppError("Keep each preference answer under 180 characters.")
                values = [value.strip() for value in values if value.strip()]
                session["answers"][key] = values if len(values) > 1 else next(iter(values), None)
        self.generate(session)

    def generate(self, session):
        session["view"].update(phase="retry", round=session["round"], picks=[])

        def rank():
            demo = session["demo"]
            excluded = {title.casefold() for title in session["excluded"]}
            history, watchlist, personal, candidates = session["data"]
            if demo:
                options = (" ".join(str(value) for value in session["answers"].values())).casefold()
                series = "series" in options and "movie" not in options
                movie = "movie" in options and "series" not in options
                titles = sorted(DEMO_TITLES, key=lambda item: -int((series and item[2] == "show") or (movie and item[2] == "movie")))
                proposals = [{"title": title, "year": year, "kind": kind, "why": why, "where_to_watch": service}
                             for title, year, kind, why, service in titles]
            else:
                # Exclusion is enforced below as well as included in the model prompt.
                result, _raw = engine.build_recommendation(
                    session["cfg"], history, watchlist, personal, candidates,
                    session["answers"], session["excluded"], session["round"],
                    [row for row in reversed(history_rows())], session["questions"],
                )
                proposals = result.get("recommendations") if isinstance(result, dict) else None
            if not isinstance(proposals, list):
                raise AppError("The AI provider returned an unreadable lineup. Try again.")
            annotations = {row["title"].casefold(): row for row in candidates}
            picks = []
            for row in proposals:
                if not isinstance(row, dict) or not isinstance(row.get("title"), str):
                    continue
                title = row["title"].strip()
                if not title or title.casefold() in excluded:
                    continue
                excluded.add(title.casefold())
                known = annotations.get(title.casefold(), {})
                picks.append({
                    "title": title, "year": str(row.get("year") or ""), "kind": str(row.get("kind") or ""),
                    "why": str(row.get("why") or ""), "where_to_watch": str(row.get("where_to_watch") or ""),
                    "availability": known.get("availability"), "reviews": known.get("reviews") or [],
                })
                if len(picks) == 5:
                    break
            if not picks:
                message = "You’ve seen all the demo picks. Start a new session to try again." if demo else "The AI returned no new picks. Try again."
                raise AppError(message)
            if not demo:
                self.progress("Finding your picks on Trakt")
                client_id = session["cfg"]["trakt_client_id"]
                with ThreadPoolExecutor(max_workers=3) as workers:
                    references = workers.map(
                        lambda pick: recommendation_reference(client_id, pick, session["releases"]), picks
                    )
                    for pick, media in zip(picks, references):
                        pick["media"] = media
            with self.lock:
                session["view"].update(phase="results", picks=picks, round_id=secrets.token_urlsafe(12))
        self.queue("Ranking your next watches", rank)

    def feedback(self, body):
        self.ensure_idle()
        session = self.session
        decision = body.get("decision")
        if decision not in ("accept", "another", "end"):
            raise AppError("Invalid feedback action.")
        if not session or session["view"]["phase"] != "results" or body.get("round_id") != session["view"].get("round_id"):
            raise AppError("This round has changed. Review the current picks and try again.")
        picks = session["view"]["picks"]
        if not session["demo"]:
            engine.record_round(engine.load_recommendation_history(), picks,
                                "accepted" if decision == "accept" else "rejected")
        self.error, self.notice = "", ""
        if decision == "accept":
            session["view"]["phase"] = "accepted"
            self.notice = "Demo lineup accepted." if session["demo"] else "Lineup saved to your recommendation history."
        elif decision == "end":
            self.session = None
            self.notice = "Session ended."
        else:
            session["excluded"].extend(pick["title"] for pick in picks)
            session["round"] += 1
            self.generate(session)

    def reset(self):
        self.ensure_idle()
        if self.session and self.session["view"]["phase"] == "results":
            raise AppError("Save or end the current round before resetting.")
        self.session = None
        self.error, self.notice = "", ""

    def load_theatres(self):
        cfg = runtime_config()

        def load():
            token, _slug = self.auth(cfg)
            self.progress("Checking recent theatrical releases")
            entries = theatre_entries(cfg, token, engine.fetch_new_releases(cfg, token))
            with self.lock:
                self.theatres = entries
        self.queue("Connecting to Trakt", load)

